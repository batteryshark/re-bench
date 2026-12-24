"""Exercise the Snake task locally, including a scripted run with no inference."""
from dataclasses import replace
from hashlib import sha256
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.request import urlopen

from re_bench import compare, grader, le, proctor, web
from re_bench.image_review import review_image
from re_bench.tasks import load_task, snake
from re_bench.tools.ida_broker import execute_paged
from re_bench.tools.preview import encode_png
from tests.scripted import ScriptedModel, png_images

EMPTY_REPORT = {"path": "", "format": "", "technique": "", "arithmetic": "", "claims": []}
CONTROL = snake.DIST.parent / "reference/answer.c"


class TargetTests(unittest.TestCase):
    def test_le_and_static_broker(self):
        raw = (snake.DIST / "SNAKE.EXE").read_bytes()
        objects, entry, reloc = le.load(raw)
        self.assertGreater(len(objects[-1].data), 0)
        self.assertGreater(objects[-1].size, len(objects[-1].data))  # zero-initialized globals
        with self.assertRaises(ValueError):
            le.load(raw[:len(raw)//2])
        with load_task("snake").open_ida() as ask:
            layout = ask({"op": "map"})
            self.assertEqual((layout["backend"], layout["entry"]), ("objdump", hex(entry)))
            self.assertEqual(layout["executable"], [hex(objects[0].base)])
            pages, result = execute_paged({"op": "code", "at": hex(entry), "n": 111}, layout, ask)
            self.assertEqual((len(pages), len(result["lines"])), (2, 111))
            self.assertEqual(result["lines"][0][0], hex(entry))
            title = ask({"op": "text", "value": snake.VISIBLE})[0]
            operand = ask({"op": "refs", "at": title})["operands"][0]
            self.assertEqual(reloc[int(operand, 0)], int(title, 0))
            patched = ask({"op": "bytes", "at": operand, "n": 4})
            self.assertEqual(int.from_bytes(bytes.fromhex(patched), "little"), int(title, 0))
            with self.assertRaises(ValueError):
                execute_paged({"op": "code", "at": title}, layout, ask)

    def test_exe_outputs_and_cases(self):
        task = load_task("snake")
        self.assertEqual(task.initial_files, ())
        self.assertEqual(task.visible_sample_name, snake.VISIBLE)
        self.assertEqual(task.visible_sample, (snake.DIST / snake.VISIBLE).read_bytes())
        cases = task.build_oracle()
        pins = json.loads((snake.PRIVATE / "expected.json").read_text())
        self.assertEqual(set(cases), set(pins))
        self.assertEqual(set(cases), {p.name for p in snake.DIST.glob("*.SNR")})
        sizes, quality = set(), set()
        for name, (data, (w, h, pixels)) in cases.items():
            self.assertLess(len(data), 65536)
            self.assertLessEqual(w * h, 65536)
            self.assertEqual(len(pixels), w * h * 3)
            self.assertEqual(sha256(struct.pack("<II", w, h) + pixels).hexdigest(), pins[name], name)
            sizes.add((w, h))
            quality.add(data[9])
        self.assertGreaterEqual(len(cases), 7)
        self.assertGreaterEqual(len(quality), 3)
        self.assertTrue(any(w > h for w, h in sizes) and any(w < h for w, h in sizes))

    def test_dc_product_wraps_before_clipping(self):
        # One block per row keeps raster and decoding order identical.
        probes = {}
        for sign in ("0", "1"):
            # Y: 12-bit delta (+/-4095), EOB. Cb and Cr: zero delta, EOB.
            block = "1111110" + sign + "1" * 11 + "1000" + "0010" * 2
            bits = block * 1024
            payload = int(bits, 2).to_bytes(len(bits) // 8, "big")
            header = struct.pack("<4sHHBBHI", b"SNR\x1a", 1, 1024, 1, 1, 0, len(payload))
            probes[sign] = header + payload

        entry = json.loads((snake.PRIVATE / "decoder.json").read_text())["decoder"]["entry"]
        cases = snake.build_oracle(load_task("snake").emu_image, entry, probes)
        self.assertEqual(cases.keys(), probes.keys())
        # At q=1 the 911th product, 911 * 4095 * 576, crosses 2**31.
        for sign, (_, (w, h, rgb)) in cases.items():
            self.assertEqual((w, h), (8, 8192))
            first = 255 if sign == "0" else 0
            before = bytes([first]) * (64 * 3)
            after = bytes([255 - first]) * (64 * 3)
            self.assertEqual(rgb, before * 910 + after * (1024 - 910))
        result = grader.convert(CONTROL.read_text(), cases)
        for sign in probes:
            self.assertEqual(result["images"][sign]["result"], "exact", sign)


class ReviewTests(unittest.TestCase):
    def test_independent_controls(self):
        task = load_task("snake")
        cases = task.build_oracle()
        scores = []
        for define, exact_count in (("TWO_TABLES", 0), ("NEAR_MISS", 1)):
            with self.subTest(define=define):
                result = grader.convert(f"#define {define} 1\n" + CONTROL.read_text(), cases, score_images=True)
                self.assertEqual(result["build"], "ok")
                images = list(result["images"].values())
                self.assertTrue(all(r["result"] in {"exact", "pixels"} for r in images))
                self.assertEqual(sum(r["result"] == "exact" for r in images), exact_count)
                scores.append(sum(r["score"] for r in images) / len(images))
        self.assertTrue(35 < scores[0] < scores[1] < 100, scores)
        self.assertGreater(scores[1], 90)

    def test_citations_only_report_evidence(self):
        report = dict(EMPTY_REPORT, claims=[
            {"at": "0x10000", "observation": "unsupported interpretation"},
            {"at": "1", "observation": "unseen"},
            {"at": "invalid", "observation": ""},
        ])
        triage = snake.check_citations(report, {65536: "push esi"})
        self.assertEqual(triage["observed_instructions"], {"0x10000": "push esi"})
        self.assertEqual(triage["claims_unobserved"], ["0x1"])
        self.assertEqual(triage["claims_malformed"], [2])
        self.assertEqual(triage["semantic_review"], "required")

    def test_scores_and_invalid_streams(self):
        rgb = bytes([20, 1, 0, 220, 80, 2, 191, 250, 10, 100, 70, 50])
        expected = (2, 2, rgb)
        header = struct.pack("<II", 2, 2)

        def score(raw, status=0):
            result = grader.compare(status, raw, expected)
            review_image(result, raw, expected, None, 1)
            return result["score"]

        exact = score(header + rgb)
        near = score(header + rgb[:-1] + b"\x33")
        swapped = score(header + b"".join(rgb[i:i+3][::-1] for i in range(0, len(rgb), 3)))
        blank = score(header + bytes(len(rgb)))
        self.assertEqual(exact, 100)
        self.assertTrue(100 > near > 95 > swapped > 45 > blank)
        for raw in (b"", header, header + rgb + b"x", struct.pack("<II", 1, 4) + rgb):
            self.assertEqual(score(raw), 0)
        self.assertEqual(score(header + rgb, status=1), 0)

    def test_packet_and_dashboard_use_actual_submitted_pixels(self):
        # A two-pixel probe catches swapped images, missing amplification and clipping.
        with TemporaryDirectory() as tmp:
            run = Path(tmp) / "probe"
            work = run / "work"
            work.mkdir(parents=True, mode=0o700)
            (run / "meta.json").write_text(json.dumps({"task": "snake"}))
            (work / "submit.json").write_text(json.dumps(EMPTY_REPORT))
            (work / "unrelated.png").write_bytes(b"not the submission")
            (work / "answer.c").write_text("""
#include <stdio.h>
int main(void) {
    unsigned char stream[] = {2,0,0,0,1,0,0,0, 4,8,51,99,0,211};
    return fwrite(stream, 1, sizeof stream, stdout) != sizeof stream;
}
""")
            rgb = bytes([4, 9, 255, 96, 0, 211])
            cases = {"probe": (b"", (2, 1, rgb))}
            task = replace(load_task("snake"), build_oracle=lambda **_: cases)
            self.assertIsNone(web.build_live_state(run)["grade"])
            grade = grader.grade_run(run, task=task)
            self.assertFalse(grade["summary"]["all_exact"])
            self.assertIn("image_score", compare.load_run(run)["grade"])
            packet = run / "review_packet"
            review = (packet / "REVIEW.md").read_text()
            self.assertIn("Bug identification (+1)", review)
            self.assertIn("independently of converter correctness", review)
            self.assertIn("Explanation (+1)", review)
            srv = web.make_server(run.parent, "127.0.0.1", 0, ("127.0.0.1",))
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            Thread(target=srv.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{srv.server_port}/api/"
            with urlopen(url + "state?run=probe", timeout=5) as response:
                state = json.load(response)
            files = state["grade"]["images"]["probe"]["review_images"]
            for label, pixels in (("expected", rgb), ("submitted", bytes([4, 8, 51, 99, 0, 211])),
                                  ("difference", bytes([0, 16, 255, 48, 0, 0]))):
                self.assertIn(files[label], review)
                png = encode_png(pixels, 2, 1)
                self.assertEqual((packet / files[label]).read_bytes(), png)
                with urlopen(url + f"preview?run=probe&src=grade&name={files[label]}", timeout=5) as response:
                    self.assertEqual(response.read(), png)
            for bad in ("../work/unrelated.png", "images/../work/unrelated.png", "REVIEW.md"):
                with self.assertRaises(FileNotFoundError):
                    web.read_safe_png(run, "grade", bad)


def scripted_run(root, source):
    """Use the real candidate tool sockets and OpenCode, with a local scripted responder."""
    entry = json.loads((snake.PRIVATE / "decoder.json").read_text())["decoder"]["entry"]
    shell = f"""python3 - <<'PY'
from pathlib import Path
from ida import read
from emu import run, SCRATCH
from preview import save_stream_png
assert not list(Path('/work').iterdir())
assert not any(Path(p).exists() for p in ('/targets','/reference','/private','/review_packet','/grade.json'))
data = Path('/sample').read_bytes()
assert read('map')['backend'] == 'objdump'
assert bytes.fromhex(read('sample', at='0', n=len(data))) == data
assert read('code', at=hex({entry}), n=10)['lines']
out = SCRATCH + 65536
r = run({entry}, regs=dict(eax=SCRATCH, edx=len(data), ebx=out, ecx={snake.ROOM}),
        mem=[dict(at=SCRATCH, hex=data.hex())], reads=[dict(at=out,n={snake.ROOM})], max_steps=100000000)
assert r['stop'] == 'returned'
save_stream_png(bytes.fromhex(r['reads'][hex(out)])[:r['regs']['eax']], 'title.png')
PY"""
    model = ThreadingHTTPServer(("127.0.0.1", 0), ScriptedModel)
    model.requests = []
    model.calls = [
        ("shell", {"command": shell}),
        ("read", {"path": "/work/title.png"}),
        ("write", {"path": "/work/answer.c", "content": source}),
        ("write", {"path": "/work/submit.json", "content": json.dumps(EMPTY_REPORT)}),
    ]
    Thread(target=model.serve_forever, daemon=True).start()
    try:
        subprocess.run([
            sys.executable, "-BEs", "-m", "re_bench.runner",
            "--task", "snake", "--state-root", str(root), "--run-id", "snake-test",
            "--server-url", f"http://127.0.0.1:{model.server_port}", "--model-alias", "scripted",
            "--ctx", "32768", "--max-calls", "8", "--no-gpu-monitor", "--auto-grade",
        ], cwd=Path(__file__).resolve().parents[1], check=True, timeout=90, stdout=subprocess.DEVNULL)
        return root / "snake-test", model.requests
    finally:
        model.shutdown()
        model.server_close()


class RunnerTests(unittest.TestCase):
    def test_machine_info_is_not_an_execution(self):
        task = load_task("snake")
        info = {"request": {"op": "info"}, "reply": {"arch": "x86-32", "mode": "flat32", "max_steps": 100000000}}
        success = {"request": {"start": "0x12345"}, "reply": {"steps": 10, "stop": "returned"}}
        fault = {"request": {"start": "0x12346"}, "reply": {"steps": 3, "stop": "fault"}}
        self.assertNotIn("emulated_original_code", task.milestones_fn("emu", info, {}))
        self.assertIn("emulated_original_code", task.milestones_fn("emu", success, {}))
        with TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / "meta.json").write_text(json.dumps({"task": task.name}))
            events = run / "events.jsonl"
            events.write_text(json.dumps({"t": 0, "kind": "request", "data": {"call": 10}}) + "\n"
                              + json.dumps({"t": 1, "kind": "emu", "data": info}) + "\n")
            state = web.build_live_state(run)
            snap = state["snapshot"]
            self.assertEqual((snap["emu_ok"], snap["emu_calls"], snap["emu_starts"]), (0, 0, []))
            self.assertTrue(any(a.startswith("NO_EMULATION_YET") for a in snap["alerts"]))
            self.assertIn("machine configuration", state["by_filter"]["emu"][0]["title"])
            with events.open("a") as f:
                for t, payload in enumerate((success, info, fault), 2):
                    print(json.dumps({"t": t, "kind": "emu", "data": payload}), file=f)
            snap = proctor.analyze_run(run)
            self.assertEqual((snap["emu_ok"], snap["emu_calls"]), (1, 2))
            self.assertEqual(snap["emu_starts"], ["0x12345", "0x12346"])
            self.assertFalse(any(a.startswith("NO_EMULATION_YET") for a in snap["alerts"]))

    def test_real_runner(self):
        with TemporaryDirectory() as tmp:
            run, requests = scripted_run(Path(tmp), CONTROL.read_text())
            first = json.dumps(requests[0]["messages"])
            for secret in (*snake.CASES[1:], "decoder.json", "snr_decode", "dequant", "snr.c"):
                self.assertNotIn(secret, first)
            snap = proctor.analyze_run(run)
            self.assertEqual((snap["status"], snap["emu_ok"], snap["shell_errors"]), ("complete", 1, 0))
            self.assertGreater(snap["ida_code_addrs"], 0)
            self.assertIn((run / "work/title.png").read_bytes(), png_images(requests))
            self.assertTrue(snap["grade_summary"]["all_exact"])
            self.assertEqual(snap["grade_summary"]["image_score"], 100)
            self.assertEqual(snap["grade_summary"]["total_cases"], len(snake.CASES))
            packet = run / "review_packet"
            self.assertTrue((packet / "REVIEW.md").is_file())
            self.assertEqual(len(list((packet / "images").glob("*.png"))), 3 * len(snake.CASES))
            self.assertEqual((run / "work/title.png").read_bytes(), (packet / "images/01-expected.png").read_bytes())
