"""What a run's journal says about time, tokens and incidents, and how grading treats faults and reviews.

  python3 -BEs -m unittest tests/test_run_accounting.py -v
"""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest import mock

from re_bench import box, compare, grader, proctor, runner
from re_bench.server import ModelServer, ServerConfig
from re_bench.tasks import load_task, snake
from re_bench.tasks.base import BUG_REPAIR

REPORT = {"path": "", "format": "", "technique": "", "arithmetic": "", "claims": []}
WRONG_C = "int main(void) { return 0; }\n"


class RunFiles(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_dir = self.root / "run"
        (self.run_dir / "work").mkdir(parents=True, mode=0o700)

    def write(self, *events, status=None, **meta):
        (self.run_dir / "meta.json").write_text(json.dumps({"task": "snake", **meta}))
        (self.run_dir / "events.jsonl").write_text(
            "".join(json.dumps({"t": t, "kind": kind, "data": data}) + "\n" for t, kind, data in events))
        if status:
            (self.run_dir / "status.json").write_text(json.dumps(status))
        return proctor.analyze_run(self.run_dir)


class JournalTests(RunFiles):
    def test_time_and_tokens_are_added_up(self):
        (self.run_dir / "gpu.jsonl").write_text('{"temp_c": 60, "mem_used_mib": 1, "busy_pct": 2}\n')
        snap = self.write(
            (1, "request", {"call": 1}),
            (3, "usage", {"call": 1, "elapsed_s": 2, "usage": {"prompt_tokens": 100, "completion_tokens": 10}}),
            (4, "shell_end", {"status": 0, "elapsed_s": 0.5}),
            (5, "cooling", {}), (6, "cooling", {}), (8, "request", {"call": 2}),
            (12, "usage", {"call": 2, "elapsed_s": 4, "usage": {"prompt_tokens": 200, "completion_tokens": 20}}),
        )
        self.assertEqual((snap["prompt_tokens"], snap["completion_tokens"], snap["total_tokens"]), (300, 30, 330))
        self.assertEqual(snap["timing"], {"model_s": 6, "shell_s": 0.5, "cooling_s": 3})
        self.assertEqual(snap["calls_without_usage"], 0)

    def test_unrecorded_is_none_but_a_measured_zero_is_zero(self):
        snap = self.write((1, "request", {"call": 1}), (3, "usage", {"call": 1, "usage": {"completion_tokens": 0}}))
        self.assertEqual((snap["prompt_tokens"], snap["completion_tokens"], snap["total_tokens"]), (None, 0, None))
        self.assertEqual((snap["calls_without_usage"], snap["context_pct"], snap["context_limit"]), (1, None, None))
        self.assertEqual(snap["timing"], {"model_s": None, "shell_s": 0.0, "cooling_s": None})
        self.assertIn("n/a", proctor.format_dashboard(snap))
        empty = self.write()
        self.assertEqual((empty["status"], empty["elapsed_s"], empty["timing"]["shell_s"]), ("empty", None, None))
        proctor.format_dashboard(empty)

    def test_reply_cut_off_at_the_token_limit_is_visible(self):
        def reply(t, call, finish, elapsed, tokens):
            return (t, "usage", {"call": call, "elapsed_s": elapsed, "finish": finish,
                                 "usage": {"prompt_tokens": 100, "completion_tokens": tokens}})

        journal = [
            (1, "request", {"call": 1}), reply(5, 1, "tool_calls", 4, 10),
            (6, "request", {"call": 2}), (3600, "tool_calls", {"call": 2, "calls": [{"arguments": "RAW ARGS"}]}),
            reply(3606, 2, "length", 3600.5, 120000),
            # The CLI's answer to the cut-off call arrives while call 3 is open.
            (3607, "request", {"call": 3}),
            (3608, "tool_result", {"call": 3, "tool": "write", "status": "error", "output": "not executed"}),
            reply(3610, 3, "stop", 3, 5),
        ]
        stop = {"t": 3606, "call": 2, "elapsed_s": 3600.5, "completion_tokens": 120000, "finish_reason": "length"}
        snap = self.write(*journal, status={"status": "complete", "elapsed_s": 3610})
        self.assertEqual((snap["length_stops"], snap["calls_without_finish"]), ([stop], 0))
        self.assertEqual([alert.split(":")[0] for alert in snap["alerts"]], ["TOKEN_LIMIT"])
        # Not a fault or an intervention, and its cost still counts.
        self.assertEqual((snap["env_faults"], snap["interventions"], snap["status"]), ([], [], "complete"))
        self.assertEqual((snap["completion_tokens"], snap["timing"]["model_s"]), (120015, 3607.5))

        result = compare.compare_runs(self.root, ["run"])
        self.assertEqual(result["runs"][0]["length_stops"], [stop])
        self.assertEqual([w["kind"] for w in result["warnings"]], ["length_stop"])
        text = compare.format_text(result)
        self.assertIn("call 2: 3,600.5 s, 120,000 output tokens", text)
        self.assertRegex(text, r"run +2 +3,600\.5s +120,000 +length")
        self.assertNotIn("RAW ARGS", json.dumps(result) + text)

    def test_decode_speed_is_total_tokens_over_total_time(self):
        def timed(call, **timings):
            return (call, "usage", {"call": call, "usage": {"completion_tokens": 1}, "timings": timings})

        short = timed(1, predicted_n=10, predicted_ms=100, predicted_per_second=100)
        long = timed(2, predicted_n=9990, predicted_ms=999900, predicted_per_second=9.991)
        snap = self.write(short, long, timed(3))
        self.assertEqual(snap["avg_decode_tps"], 10.0)  # the mean of the two rates would be 55
        # A rate without its tokens and time cannot be added up.
        self.assertIsNone(self.write(timed(1, predicted_per_second=100))["avg_decode_tps"])

    def test_unknown_finish_is_not_none(self):
        old = [(1, "request", {"call": 1}), (2, "usage", {"call": 1, "usage": {"completion_tokens": 9}})]
        cases = {
            "not recorded": (old, None, 1),
            "none (1 call(s) unknown)": ([*old, (3, "request", {"call": 2}), (4, "usage", {"call": 2, "finish": "stop"})], [], 1),
            "none": ([(1, "request", {"call": 1}), (2, "usage", {"call": 1, "finish": "stop"})], [], 0),
        }
        for text, (journal, stops, unknown) in cases.items():
            with self.subTest(text):
                snap = self.write(*journal)
                self.assertEqual((snap["length_stops"], snap["calls_without_finish"]), (stops, unknown))
                result = compare.compare_runs(self.root, ["run"])
                self.assertIn(f"run  0                   {text}  ", compare.format_text(result))
                self.assertNotIn("length_stop", [w["kind"] for w in result["warnings"]])
        # A cut-off reply that recorded nothing else is still reported.
        [stop] = self.write((1, "request", {"call": 1}), (2, "usage", {"finish": "length"}))["length_stops"]
        self.assertEqual(stop, {"t": 2, "call": None, "elapsed_s": None, "completion_tokens": None, "finish_reason": "length"})
        self.assertIn("call n/a: n/a, n/a output tokens", compare.format_text(compare.compare_runs(self.root, ["run"])))

    def test_faults_and_interventions(self):
        snap = self.write(
            (1, "retry_jitter", {"call": 3, "retry": 1, "temperature": 0.15, "seed": 43}),
            (2, "request", {"call": 4, "purpose": "candidate", "assignment_restored": True}),
            (3, "request", {"call": 5, "purpose": "candidate", "assignment_restored": False}),
            (4, "env_fault", {"component": "emu", "error": "broker died"}),
            (5, "stop", {"reason": "max_calls", "calls": 5}),
            status={"status": "infrastructure", "elapsed_s": 5, "error": "emu: broker died"},
            retry_of="run-0", reason="gcc was missing",
        )
        self.assertEqual([(i["kind"], i["call"]) for i in snap["interventions"]],
                         [("retry_jitter", 3), ("assignment_restored", 4), ("call_limit", None)])
        self.assertIn("seed 43", snap["interventions"][0]["detail"])
        self.assertEqual(snap["env_faults"], [{"t": 4, "component": "emu", "error": "broker died"}])
        text = proctor.format_dashboard(snap)
        for expected in ("says nothing about the model", "Retry of run-0: gcc was missing", "ENVIRONMENT: 1 fault"):
            self.assertIn(expected, text)


class MissingUsageTests(RunFiles):
    """A total that lacks the counts of a call must not give an exact change."""

    KNOWN = {"prompt_tokens": 100, "completion_tokens": 100}

    def make(self, run_id, *usages, record=True):
        """A finished run with one call per usage. `record=False` drops the event of an unanswered count, as older runs did."""
        self.run_dir = self.root / run_id
        self.run_dir.mkdir()
        rows = []
        for call, usage in enumerate(usages, 1):
            rows.append((call, "request", {"call": call}))
            if usage is not None or record:
                rows.append((call, "usage", {"call": call, "elapsed_s": 2, "finish": "length", "usage": usage, "timings": None}))
        return self.write(*rows, status={"status": "complete", "elapsed_s": 9})

    def report(self, style, *ids):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(compare.main(["--state-root", str(self.root), "--format", style, *ids]), 0)
        return out.getvalue()

    def cells(self, run_id, heading, style, *ids):
        """The row of `run_id` in the table that starts with `heading`."""
        block = self.report(style, *ids).split(heading)[1]
        line = next(line for line in block.splitlines() if line.lstrip("| ").startswith(run_id + " "))
        return re.split(r"\s*\|\s*", line.strip("| ")) if style == "markdown" else re.split(r"\s{2,}", line)

    def test_every_report_withholds_token_changes_in_both_directions(self):
        nulls = {"prompt_tokens": None, "completion_tokens": None}
        partial = {"prompt_tokens": 100, "completion_tokens": 10}
        self.make("full", self.KNOWN)
        cases = {  # run -> its usages, whether missing ones left an event, and its printed prompt, output and total
            "partial": ((partial, nulls), True, ["≥ 100", "≥ 10", "≥ 110"]),
            "nousage": ((partial, None), True, ["≥ 100", "≥ 10", "≥ 110"]),
            "legacy": ((partial, None), False, ["≥ 100", "≥ 10", "≥ 110"]),
            "unknown": ((nulls,), True, ["n/a", "n/a", "n/a"]),
            "nooutput": ((partial, {"prompt_tokens": 5}), True, ["105", "≥ 10", "≥ 115"]),
            "noprompt": (({"completion_tokens": 7},), True, ["n/a", "7", "n/a"]),
            "junk": (({"prompt_tokens": "9", "completion_tokens": True},), True, ["n/a", "n/a", "n/a"]),
        }
        for run_id, (usages, record, printed) in cases.items():
            self.make(run_id, *usages, record=record)
            for pair in (("full", run_id), (run_id, "full")):
                with self.subTest(pair):
                    [change] = json.loads(self.report("json", *pair))["deltas"]
                    self.assertEqual((change["completion_tokens"], change["total_tokens"], change["elapsed_s"]), (None, None, 0))
                    for style, cost, delta in (("text", "=== Cost ===", "=== Change from"), ("markdown", "## Cost", "## Change from")):
                        self.assertEqual(self.cells(run_id, cost, style, *pair)[6:9], printed)
                        self.assertEqual(self.cells(pair[1], delta, style, *pair)[2:4], ["n/a", "n/a"])
                        self.assertIn("no token change is given", self.report(style, *pair))

    def test_complete_counts_still_give_exact_changes(self):
        self.make("full", self.KNOWN)
        self.make("zero", {"prompt_tokens": 0, "completion_tokens": 0})
        for pair, change in ((("full", "zero"), (-100, -200)), (("zero", "full"), (100, 200)), (("zero", "zero2"), (0, 0))):
            if pair[1] == "zero2":
                self.make("zero2", {"prompt_tokens": 0, "completion_tokens": 0})
            [delta] = compare.compare_runs(self.root, list(pair))["deltas"]
            self.assertEqual((delta["completion_tokens"], delta["total_tokens"]), change)
        self.assertEqual(self.cells("zero", "=== Cost ===", "text", "full", "zero")[6:9], ["0", "0", "0"])

    def test_record_without_counts_keeps_its_time_and_finish(self):
        snap = self.make("partial", self.KNOWN, {"prompt_tokens": None, "completion_tokens": None})
        self.assertEqual((snap["timing"]["model_s"], snap["calls_without_finish"], snap["calls_without_usage"]), (4, 0, 1))
        self.assertEqual(snap["missing_usage"], {"prompt_tokens": 1, "completion_tokens": 1})
        self.assertEqual([stop["completion_tokens"] for stop in snap["length_stops"]], [100, None])
        self.assertIsNone(snap["last_prompt_tokens"])  # that of the latest call, which is unknown
        self.assertIn("Generated: ≥ 100 tok", proctor.format_dashboard(snap))

    def test_real_proxy_journal(self):
        """Server-sent events through the runner's own proxy: the second reply reports no usage."""
        replies = {"full": [{"usage": self.KNOWN}], "partial": [{"usage": {"prompt_tokens": 100, "completion_tokens": 10}}, {}]}

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.endswith("/input_tokens"):
                    return self.send_error(404)
                packet = {"choices": [{"delta": {"content": "x"}, "finish_reason": "length"}], **self.server.queue.pop(0)}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"data: " + json.dumps(packet).encode() + b"\n\ndata: [DONE]\n\n")

        model = HTTPServer(("127.0.0.1", 0), Model)
        self.addCleanup(model.server_close)
        self.addCleanup(model.shutdown)
        Thread(target=model.serve_forever, args=(0.05,), daemon=True).start()
        body = json.dumps({"model": "local", "messages": [{"role": "user", "content": "hi"}]}).encode()
        for run_id, queue in replies.items():
            run_dir = self.root / run_id
            model.queue = list(queue)
            server = ModelServer(ServerConfig(server_url=f"http://127.0.0.1:{model.server_port}", monitor_gpu=False), run_dir)
            session = runner.Session(run_dir=run_dir, run_id=run_id, task=load_task("snake"), server=server)
            with (run_dir / "events.jsonl").open("w") as session._log:
                for _ in queue:
                    session.handle_completion(mock.Mock(headers={"Content-Length": str(len(body))}, rfile=io.BytesIO(body)))
            (run_dir / "status.json").write_text('{"status": "complete", "elapsed_s": 1}')
        for pair in (["full", "partial"], ["partial", "full"]):
            result = compare.compare_runs(self.root, pair)
            [change] = result["deltas"]
            self.assertEqual((change["completion_tokens"], change["total_tokens"]), (None, None))
        run = result["runs"][0]
        self.assertEqual((run["completion_tokens"], run["calls_without_usage"]), (10, 1))
        self.assertEqual(([stop["call"] for stop in run["length_stops"]], run["calls_without_finish"]), ([1, 2], 0))


class GradingTests(RunFiles):
    def submit(self, source=WRONG_C):
        (self.run_dir / "work/answer.c").write_text(source)
        (self.run_dir / "work/submit.json").write_text(json.dumps(REPORT))

    def cli(self, *args):
        with redirect_stdout(io.StringIO()):
            grader.main(["--run-id", "run", "--state-root", str(self.root), *args])

    def test_broken_compiler_is_not_a_failed_submission(self):
        self.write()
        self.submit()
        with mock.patch.object(box, "build", return_value=(1, b"", b"ld: cannot find -lm")):
            with self.assertRaisesRegex(SystemExit, "grader fault.*nothing was graded.*cannot find -lm"):
                self.cli()
        self.assertFalse((self.run_dir / "grade.json").exists())
        self.submit("int main(void) { syntax error }\n")
        self.assertEqual(grader.grade_run(self.run_dir)["summary"]["build"], "failed")

    def test_review_is_separate_from_the_score_and_survives_regrading(self):
        self.write(guidance="custom", guidance_text="SECRET METHOD", seed=1)
        self.submit()
        with self.assertRaisesRegex(SystemExit, "before reviewing"):
            self.cli("--defect", "no")
        self.cli()
        before = compare.load_run(self.run_dir)
        self.assertIsNone(before["review"])
        with self.assertRaisesRegex(SystemExit, "needs --evidence"):
            self.cli("--defect", "yes")
        self.cli("--defect", "yes", "--explanation", "no", "--evidence", "probe at 0x10000")
        after = compare.load_run(self.run_dir)
        self.assertEqual(after["review"], {"explanation": "no", "defect": "yes", "evidence": "probe at 0x10000"})
        self.assertEqual((after["grade"], after["outcome"]), (before["grade"], "not_solved"))
        self.cli()
        self.assertEqual(compare.load_run(self.run_dir)["review"], after["review"])
        self.submit(WRONG_C + "/* changed */\n")
        self.cli()
        self.assertIsNone(compare.load_run(self.run_dir)["review"])

    def test_handed_out_packet_does_not_give_away_the_run(self):
        run_id = "example-s1-muse-guided"
        self.run_dir = self.run_dir.rename(self.root / run_id)
        (self.run_dir / "previews").mkdir()
        (self.run_dir / "previews/seen.png").write_bytes(b"png")
        self.write((1, "request", {"call": 1}), (9, "shell_end", {"status": 0, "elapsed_s": 7.125}),
                   status={"status": "complete", "elapsed_s": 987.5}, guidance="example", guidance_text="SECRET METHOD",
                   model="muse-model", native_model_id="muse-native", seed=31337)
        self.submit()
        (self.run_dir / "work/NOTES.md").write_text("I was told to keep notes.\n")
        (self.run_dir / "work/fix.patch").write_text("not what this task submits\n")

        def cli(*args):
            with redirect_stdout(io.StringIO()):
                grader.main(["--run-id", run_id, "--state-root", str(self.root), *args])

        cli()
        cli("--defect", "no", "--evidence", "EARLIER REVIEW of the guided run")
        work = {path.name: path.read_bytes() for path in (self.run_dir / "work").iterdir()}
        grade = (self.run_dir / "grade.json").read_text()
        out = self.root / "handed-out/packet-a"
        out.parent.mkdir()
        cli("--out", str(out))

        names = {path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file()}
        images = {name for case in json.loads(grade)["images"].values() for name in case["review_images"].values()}
        self.assertTrue(images)
        self.assertEqual(names, {"REVIEW.md", "grade.json", "answer.c", "submit.json"} | images)
        # The copy kept inside the run says no more than the one handed out.
        for packet in (out, self.run_dir / "review_packet"):
            text = "".join((packet / name).read_text() for name in ("REVIEW.md", "grade.json")).lower()
            for clue in (run_id, "example", "muse", "guided", "secret method", "31337", "987.5", "earlier review",
                         "manual_review", str(self.root).lower(), "notes", "telemetry"):
                self.assertNotIn(clue, text)
        oldest = min(path.stat().st_mtime for path in out.rglob("*"))
        self.assertGreater(oldest, (self.run_dir / "work/answer.c").stat().st_mtime)

        # Nothing about the run changed: same files, same score, same recorded review.
        self.assertEqual({path.name: path.read_bytes() for path in (self.run_dir / "work").iterdir()}, work)
        self.assertEqual((self.run_dir / "grade.json").read_text(), grade)

        for bad, reason in ((self.root / f"{run_id}-review", "gives away"), (self.root / run_id.upper(), "gives away"),
                            (self.run_dir / "a", "gives away"), (out, "not an empty")):
            with self.subTest(bad), self.assertRaisesRegex(SystemExit, reason):
                cli("--out", str(bad))
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            cli("--defect", "no", "--out", str(self.root / "b"))

    def test_identical_submissions_give_identical_packets(self):
        packets = []
        for run_id, guidance in (("plain", "none"), ("guided", "example")):
            self.run_dir = self.root / run_id
            (self.run_dir / "work").mkdir(parents=True, mode=0o700)
            self.write((1, "request", {"call": 1}), guidance=guidance, seed=len(packets), model=run_id)
            self.submit()
            if guidance == "example":
                for stray in ("NOTES.md", "fix.patch"):
                    (self.run_dir / "work" / stray).write_text("stray\n")
            out = self.root / f"packet-{len(packets)}"
            with redirect_stdout(io.StringIO()):
                grader.main([str(self.run_dir), "--out", str(out)])
            packets.append({path.relative_to(out).as_posix(): path.read_bytes() for path in out.rglob("*") if path.is_file()})
        self.assertEqual(*packets)

    def test_packet_says_what_address_tracking_cannot_show(self):
        code = {"call": 1, "request": {"op": "code"}, "pages": [[{}, {"lines": [["0x11010", "push ebx"]]}]]}
        self.write((1, "ida", code), (2, "shell_start", {"call": 2, "command": "objdump -d /tmp/code.bin"}))
        self.submit()
        claims = [{"at": at, "observation": "x"} for at in ("0x11010", "0x1101f")]
        (self.run_dir / "work/submit.json").write_text(json.dumps({**REPORT, "claims": claims}))
        coverage = grader.grade_run(self.run_dir)["citation_coverage"]
        self.assertEqual((coverage["evidence"], coverage["claims_unobserved"]), ("unobserved", ["0x1101f"]))  # stored as before
        text = (self.run_dir / "review_packet/REVIEW.md").read_text()
        for expected in ("returned 1 of 2 cited addresses", "Not returned by it: `['0x1101f']`", "`0x11010`: `push ebx`",
                         "Disassembly made in a shell, such as with `objdump`, is not tracked"):
            self.assertIn(expected, text)
        for misleading in ("Evidence status", "Unobserved", "seen by the static tool"):
            self.assertNotIn(misleading, text)

    def test_patch_task_packet_holds_the_patch(self):
        patch = b"--- a/README.md\n+++ b/README.md\n@@ -0,0 +1 @@\n+x\n"
        self.write(status={"status": "complete", "elapsed_s": 1})
        (self.run_dir / "work/fix.patch").write_bytes(patch)
        (self.run_dir / "work/submit.json").write_text(json.dumps(REPORT))
        for stray in ("answer.c", "NOTES.md"):
            (self.run_dir / "work" / stray).write_text("stray\n")
        repair = replace(load_task("snake"), kind=BUG_REPAIR, build_oracle=lambda **_: {},
                         initial_files=(("repo/README.md", b""),))
        out = self.root / "packet"
        result = grader.grade_run(self.run_dir, task=repair)
        self.assertEqual((result["summary"]["submission"], result["summary"]["build"]), ("submitted", "ok"))
        grader.hand_out_packet(self.run_dir, result, out)
        self.assertEqual({path.name for path in out.iterdir()}, {"REVIEW.md", "grade.json", "fix.patch", "submit.json"})
        self.assertEqual((out / "fix.patch").read_bytes(), patch)

    def test_standalone_packet_does_not_ask_for_a_run(self):
        self.submit()
        work, out = self.run_dir / "work", self.root / "packet"
        (work / "NOTES.md").write_text("private notes")
        with redirect_stdout(io.StringIO()):
            grader.main(["--task", "snake", "--work", str(work), "--out", str(out)])
        text = (out / "REVIEW.md").read_text()
        self.assertIn("there is no run to record them in", text)
        for wrong in ("--run-id", "records them with the run", str(self.root)):
            self.assertNotIn(wrong, text)
        self.assertFalse((out / "NOTES.md").exists())
        with self.assertRaises(SystemExit) as stop, redirect_stderr(io.StringIO()) as err:
            grader.main(["--task", "snake", "--work", str(work), "--explanation", "no"])
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("keep your yes or no and its evidence in a file of your own", err.getvalue())

    def test_reference_solves_and_packet_flags_a_broken_environment(self):
        self.write(status={"status": "infrastructure", "elapsed_s": 1, "error": "shell: gone"})
        self.submit((snake.DIST.parent / "reference/answer.c").read_text())
        self.assertTrue(grader.grade_run(self.run_dir)["summary"]["all_exact"])
        self.assertEqual(compare.load_run(self.run_dir)["outcome"], "infrastructure")
        self.assertIn("The environment failed", (self.run_dir / "review_packet/REVIEW.md").read_text())


if __name__ == "__main__":
    unittest.main()
