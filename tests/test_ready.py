"""End-to-end checks with stock OpenCode, real sandboxes and a loopback script. No inference."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest import mock

from re_bench import compare, method, ready, runner, sandbox, web
from re_bench.harness import OpenCodeAdapter
from re_bench.tools.emu_broker import Emulator, pack_image
from tests.scripted import ScriptedModel


class Endpoint(ScriptedModel):
    """Count all contact, including server health and token-count probes."""

    def do_GET(self):
        self.server.paths.append(self.path)
        super().do_GET()

    def do_POST(self):
        self.server.paths.append(self.path)
        if self.server.streams and not self.path.endswith("/input_tokens"):
            self.server.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for packet in self.server.streams.pop(0):
                self.wfile.write(b"data: " + json.dumps(packet).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            return
        if not self.server.compact or self.path.endswith("/input_tokens"):
            return super().do_POST()
        # Exercise OpenCode's real retry, summary validation and checkpoint handling.
        turn = len(self.server.requests)
        if turn in (1, 2):
            return super().do_POST()
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        if turn == 3:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": {
                "code": "context_length_exceeded", "type": "invalid_request_error",
                "message": "This model's maximum context length is 131072 tokens. "
                           "However, your messages resulted in 131073 tokens."}}).encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if turn == 0:
            self.wfile.write(b'data: {"error":{"code":500,"message":"transient failure"}}\n\n')
            return
        text = "Incomplete." if turn == 4 else "Done."
        if turn == 5:
            text = "\n".join(f"{h}\n- Fixture checkpoint" for h in (
                "## Objective", "## Requirements", "## Decisions", "## Work State", "### Completed",
                "### Active", "### Blocked", "## Next Move", "## Relevant Files", "## Important Context"))
        for delta, finish in (({"role": "assistant", "content": text}, None), ({}, "stop")):
            packet = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(b"data: " + json.dumps(packet).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        self.server.paths, self.server.calls, self.server.requests = [], [], []
        self.server.streams = []
        self.server.compact = False
        Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def invoke(self, *flags, code=0, name="test"):
        args = ["--state-root", str(self.root), "--no-gpu-monitor", "--model-alias", "server-alias",
                "--server-url", f"http://127.0.0.1:{self.server.server_port}", "--max-calls", "12"]
        if "--doctor" not in flags:
            args += ["--run-id", name]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            if code:
                with self.assertRaises(SystemExit) as stop:
                    runner.main([*args, *flags])
                self.assertEqual(stop.exception.code, code, err.getvalue())
            else:
                runner.main([*args, *flags])
        return out.getvalue() + err.getvalue()

    def events(self, kind, name="test"):
        return [row["data"] for row in map(json.loads, (self.root / name / "events.jsonl").read_text().splitlines())
                if row["kind"] == kind]

    def test_doctor_never_contacts_server_or_creates_run(self):
        for model in ("muse-glimmer", "gpt-5"):
            output = self.invoke("--doctor", "--native-model-id", model)
            self.assertIn("READY  task=snake", output)
            self.assertIn("/tmp/opencode", output)
            self.assertIn("Shell commands run one at a time. File tools can still run during a background command.", output)
            self.assertIn("If both change the same file, the file tool's version wins.", output)
            self.assertIn("The shell change is lost and [gym] reports a warning.", output)
        self.assertEqual(self.server.paths, [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_emulator_has_only_host_library_layout_and_its_inputs(self):
        image = pack_image([(0x10000, ready.PROGRAM, len(ready.PROGRAM), 5)])
        with Emulator(image) as emu, mock.patch.object(subprocess, "run", wraps=subprocess.run) as execute:
            result = emu.execute({"start": 0x10000, "regs": {"eax": 7}})
        self.assertEqual((result["stop"], result["regs"]["eax"]), ("returned", 26))
        cmd = execute.call_args.args[0]
        self.assertNotIn("--bind", cmd)
        mounts = {cmd[i + 2]: (flag, cmd[i + 1]) for i, flag in enumerate(cmd) if flag in ("--ro-bind", "--symlink")}
        self.assertEqual(mounts.pop("/emu_core")[0], "--ro-bind")
        self.assertEqual(mounts.pop("/image.remg")[0], "--ro-bind")
        expected = {}
        for name in ("/usr/lib", "/usr/lib64", "/lib", "/lib64"):
            path = Path(name)
            if path.is_symlink():
                expected[name] = ("--symlink", str(path.readlink()))
            elif path.is_dir():
                expected[name] = ("--ro-bind", name)
        self.assertEqual(mounts, expected)

    def test_hidden_static_library_stops_doctor_and_attempt(self):
        lib = next(p for p in ready._promised_files([]) if Path(p).name == "libm.a")
        mounts = sandbox.Attempt._command_mounts
        # Mask only the guest library. Host checks of the real compiler must still succeed.
        def masked(attempt):
            return [*mounts(attempt), "--ro-bind", "/gym/ipc/sample", lib]

        with mock.patch.object(sandbox.Attempt, "_command_mounts", masked):
            for args in (("--doctor",), ()):
                message = self.invoke(*args, code=3)
                self.assertIn("NOT READY", message)
                self.assertIn("libm.a", message)
        self.assertEqual(self.server.paths, [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_wrong_answer_and_shared_mount_stop_before_inference(self):
        original = Emulator.execute
        def wrong(self, req):
            reply = original(self, req)
            if req.get("regs") == {"eax": 100}:
                reply["regs"]["eax"] = 26
            return reply

        with mock.patch.object(Emulator, "execute", wrong):
            self.assertIn("emulator known answer", self.invoke(code=3))
        with mock.patch.object(sandbox.Attempt, "shared_mounts", return_value=["/work"]):
            self.assertIn("shared writable mounts", self.invoke(code=3))
        with mock.patch.object(OpenCodeAdapter, "version", return_value="1.0.0"):
            self.assertIn("untested opencode", self.invoke(code=3))
        self.assertEqual(self.server.paths, [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_finish_and_elapsed_survive_missing_stream_usage(self):
        def reply(delta, finish):
            return {"choices": [{"index": 0, "delta": {"role": "assistant", **delta}, "finish_reason": finish}]}

        counts = {"prompt_tokens": 100, "completion_tokens": 10}
        read = {"index": 0, "id": "check", "type": "function",
                "function": {"name": "read", "arguments": '{"path":"/work"}'}}
        self.server.streams = [
            [reply({"tool_calls": [read]}, "tool_calls"), {"choices": [], "usage": counts}],
            [reply({"content": "partial"}, "length")],
            # OpenCode continues after a cut-off reply.
            [reply({"content": "Done."}, "stop") | {"usage": counts}],
        ]
        self.invoke("--gym")
        run = self.root / "test"
        result = json.loads((run / "calls/2/result.json").read_text())
        self.assertEqual(result["finish_reason"], "length")
        events = self.events("usage")
        self.assertEqual([(e["call"], e["finish"], e["usage"]) for e in events],
                         [(1, "tool_calls", counts), (2, "length", None), (3, "stop", counts)])
        self.assertEqual(events[1]["elapsed_s"], result["elapsed_s"])
        status = json.loads((run / "status.json").read_text())
        self.assertEqual((status["usage_calls"], status["prompt_tokens"], status["completion_tokens"]),
                         (2, None, None))
        snap = compare.load_run(run)
        self.assertEqual((snap["calls_without_usage"], snap["calls_without_finish"]), (1, 0))
        stop, = snap["length_stops"]
        self.assertEqual((stop["call"], stop["elapsed_s"], stop["completion_tokens"]), (2, result["elapsed_s"], None))
        timeline = web.build_live_state(run)["timeline"]
        self.assertEqual([e["call"] for e in timeline if e["status"] == "length"], [2])
        mirror = map(json.loads, (run / "gym/candidate.jsonl").read_text().splitlines())
        self.assertEqual([(e["call"], e["usage"]) for e in mirror if e["kind"] == "metrics"],
                         [(1, counts), (2, None), (3, counts)])

    def test_normal_stop_with_and_without_usage(self):
        measured = {"prompt_tokens": 100, "completion_tokens": 0}
        for name, usage, expected in (
            ("unknown", None, None),
            ("measured", measured, measured),
            ("partial", {"prompt_tokens": 8}, {"prompt_tokens": 8, "completion_tokens": None}),
        ):
            with self.subTest(name=name):
                packet = {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "Done."},
                                       "finish_reason": "stop"}]}
                if usage is not None:
                    packet["usage"] = usage
                self.server.streams = [[packet]]
                self.invoke(name=name)
                run = self.root / name
                event, = self.events("usage", name)
                self.assertEqual((event["finish"], event["usage"]), ("stop", expected))
                self.assertGreaterEqual(event["elapsed_s"], 0)
                status = json.loads((run / "status.json").read_text())
                self.assertEqual((status["usage_calls"], status["prompt_tokens"], status["completion_tokens"]),
                                 (1, 100, 0) if name == "measured" else (0, None, None))
                self.assertEqual(compare.load_run(run)["length_stops"], [])

    def test_compaction_retry_and_stock_prompt(self):
        self.server.compact = True
        self.server.calls = [None, ("shell", {"command": "echo one"}), ("shell", {"command": "echo two"})]
        self.invoke("--native-model-id", "muse-glimmer", "--guidance", "example", "--seed", "87")
        run = self.root / "test"
        meta = json.loads((run / "meta.json").read_text())
        status = json.loads((run / "status.json").read_text())
        self.assertEqual(status["status"], "complete")
        requests = self.server.requests
        self.assertEqual([e["purpose"] for e in self.events("request")],
                         ["candidate"] * 4 + ["compaction", "compaction", "candidate"])
        # The first stream reported an error without a finish. Call 4 was an HTTP 400, with no stream.
        self.assertEqual([(e["call"], e["finish"]) for e in self.events("usage")],
                         [(1, None), (2, "tool_calls"), (3, "tool_calls"), (5, "stop"), (6, "stop"), (7, "stop")])
        self.assertEqual([(r["id"], r["call"]) for r in self.events("tool_result")],
                         [("call_1", 2), ("call_2", 3)])
        self.assertEqual((status["compaction_calls"], status["assignment_restorations"]), (2, 1))
        self.assertEqual(len(requests), 7)
        self.assertEqual([r["seed"] for r in requests], [87, 88, 87, 87, 87, 87, 87])
        self.assertEqual(self.events("retry_jitter"), [{"call": 2, "retry": 1, "seed": 88, "temperature": 0.15}])
        self.assertEqual((status["prompt_tokens"], status["completion_tokens"]), (None, None))
        self.assertEqual(meta["native_model_id"], "muse-glimmer")
        self.assertEqual(meta["model_alias"], "server-alias")
        self.assertIsNone(meta["ubatch"])
        self.assertEqual(meta["guidance_text"], method.resolve("example"))
        self.assertTrue(meta["assignment"].endswith("\n\n" + meta["guidance_text"]))
        for i, (req, event) in enumerate(zip(requests, self.events("request")), 1):
            client = json.loads((run / "calls" / str(i) / "client.json").read_text())
            self.assertEqual(client["model"], "muse-glimmer")
            self.assertEqual(req["model"], "server-alias")
            self.assertEqual(req, json.loads((run / "calls" / str(i) / "effective.json").read_text()))
            self.assertEqual(client["messages"][0], req["messages"][0])
            self.assertEqual(client.get("tools"), req.get("tools"))
            system = req["messages"][0]["content"]
            self.assertIn("/tmp/opencode", system)
            self.assertEqual(event["system_sha256"], sha256(system.encode()).hexdigest())
            tools = json.dumps(req.get("tools", []), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            self.assertEqual(event["tools_sha256"], sha256(tools.encode()).hexdigest())
            if i == 1:
                self.assertEqual(event["tools_sha256"], meta["tools_sha256"])
                self.assertEqual(event["system_sha256"], meta["system_sha256"])
                self.assertEqual(meta["tools"], [t["function"]["name"] for t in req["tools"]])
            if i == 7:
                self.assertNotIn(meta["assignment"], [m["content"] for m in client["messages"]])
                self.assertIn("Fixture checkpoint", str(req["messages"]))
                self.assertTrue(event["assignment_restored"])
            if event["purpose"] == "candidate":
                self.assertEqual(req["messages"][1], {"role": "user", "content": meta["assignment"]})

    def test_late_native_results_keep_origin_and_receipt_calls(self):
        self.server.calls = [("read", {"path": "/work"}), ("read", {"path": "/work/.secret"})]
        read_events = runner.Session._read_events

        def deliver_after_last_request(session):
            if session.doctor:
                return read_events(session)
            # Buffer real CLI stdout to reproduce late delivery without relying on thread timing.
            lines = list(session.proc.stdout)
            with mock.patch.object(session.proc, "stdout", lines):
                read_events(session)

        with mock.patch.object(runner.Session, "_read_events", deliver_after_last_request):
            self.invoke("--native-model-id", "muse-glimmer", "--gym")
        results = self.events("tool_result")
        self.assertEqual([(r["id"], r["status"], r["call"], r["received_at_call"]) for r in results],
                         [("call_0", "completed", 1, 3), ("call_1", "error", 2, 3)])
        mirror = map(json.loads, (self.root / "test/gym/candidate.jsonl").read_text().splitlines())
        self.assertEqual([(r["call"], r["received_at_call"]) for r in mirror if r["kind"] == "result"],
                         [(1, 3), (2, 3)])

    def test_ambiguous_and_unmatched_tool_ids_stay_unknown(self):
        session = mock.Mock(tool_origins={}, calls=7, harness=OpenCodeAdapter(), gym=None)
        for call in (1, 1, 3, 4):
            runner.Session._note_tool_id(session, "reused", call)
        session.proc.stdout = [
            json.dumps({"type": "tool_use", "part": {"id": tool_id, "tool": "read",
                        "state": {"input": {}, "status": "completed", "output": "ok"}}}).encode()
            for tool_id in ("reused", "unknown", None)
        ]
        runner.Session._read_events(session)
        results = [call.args[1] for call in session.record.call_args_list]
        self.assertEqual([(r["call"], r["received_at_call"]) for r in results], [(None, 7)] * 3)

    def test_bad_request_and_typo_leave_tools_usable(self):
        self.server.calls = [
            ("shell", {"command": "pyhton3 x.py"}),
            ("shell", {"command": "python3 -c 'import emu; assert \"error\" in emu.request([]); "
                                  "assert emu.info()[\"arch\"] == \"x86-32\"'"}),
        ]
        self.invoke()
        self.assertEqual([e["status"] for e in self.events("shell_end")], [127, 0])
        self.assertEqual(len(self.events("env_check")), 2)
        self.assertEqual(self.events("env_fault"), [])
        self.assertEqual(self.events("closed")[0]["status"], "complete")
        first = self.server.requests[0]["messages"]
        self.assertNotIn("Check the environment.", str(first))
        self.assertNotIn(method.resolve("example").strip(), first[1]["content"])
        self.assertNotIn(str(Path.cwd()), str(first))

    def test_emulator_loss_ends_attempt_without_losing_submission(self):
        self.server.calls = [
            ("write", {"path": "/work/answer.c", "content": "int main(void){}\n"}),
            ("shell", {"command": "emu.py '{\"start\":65536}'"}),
        ]
        execute = Emulator.execute
        def disconnect(emu, request):
            if len(self.server.requests) == 2:
                emu.binary = self.root / "missing-emulator"
            return execute(emu, request)

        with mock.patch.object(Emulator, "execute", disconnect):
            self.invoke(code=3)
        self.assertEqual(self.events("closed")[0]["status"], "infrastructure")
        fault, = self.events("env_fault")
        self.assertEqual(fault["component"], "emu")
        self.assertIn("emu_core exited", fault["error"])
        self.assertEqual((self.root / "test/work/answer.c").read_text(), "int main(void){}\n")

    def test_transient_subprocess_failure_is_an_infrastructure_fault(self):
        run = subprocess.run
        for component, program, probe in (
            ("ida", "objdump", "from ida import read; read('code', at=read('map')['entry'], n=2)"),
            ("emu", "emu_core", "from emu import run; run(65536, max_steps=1)"),
        ):
            with self.subTest(program=program):
                injected = False

                def once(cmd, *args, **kwargs):
                    nonlocal injected
                    target = (cmd[0] == "/usr/bin/objdump" if program == "objdump"
                              else cmd[-2:] == ["/emu_core", "/image.remg"])
                    if len(self.server.requests) == 1 and not injected and target:
                        injected = True
                        return subprocess.CompletedProcess(cmd, 1, b"", b"transient")
                    return run(cmd, *args, **kwargs)

                self.server.requests.clear()
                self.server.calls = [("shell", {"command": f'python3 -c "{probe}"'})]
                with mock.patch.object(subprocess, "run", once):
                    self.invoke(name=component, code=3)
                self.assertTrue(injected)
                self.assertEqual(len(self.server.requests), 1)
                path = self.root / component
                self.assertEqual(json.loads((path / "status.json").read_text())["status"], "infrastructure")
                events = map(json.loads, (path / "events.jsonl").read_text().splitlines())
                fault, = [e["data"] for e in events if e["kind"] == "env_fault"]
                self.assertEqual(fault, {"component": component, "error": f"{program} exited 1: transient"})

    def test_workdir_and_reserved_paths_in_real_opencode(self):
        self.server.calls = [
            ("write", {"path": "/work/sub/Agents.md", "content": "denied"}),
            ("write", {"path": "/work/sub/Agent notes.md", "content": "ok"}),
            ("shell", {"command": "pwd", "workdir": "/tmp"}),
            ("shell", {"command": "pwd", "workdir": "/work/sub"}),
            ("shell", {"command": "pwd", "workdir": "/tmp/opencode"}),
        ]
        self.invoke()
        self.assertEqual([e["status"] for e in self.events("tool_result")],
                         ["error", "completed", "error", "completed", "completed"])
        self.assertEqual([e["cwd"] for e in self.events("shell_start")], ["/work/sub", "/tmp/opencode"])

    def test_native_workspace_inventory_and_isolation(self):
        self.server.calls = [("write", {"path": "/work/previous.txt", "content": "first attempt"})]
        self.invoke("--native-model-id", "muse-glimmer", name="previous")
        self.assertEqual((self.root / "previous/work/previous.txt").read_text(), "first attempt")
        self.server.requests.clear()
        roots = ["/work", ".", "/work/", "/work/sub/.."]
        protected = ["/work/.secret", "/work/sub/AGENTS.md", "/home/test/.config/opencode/opencode.json"]
        self.server.calls = [
            ("shell", {"command": "mkdir sub; echo sample > sub/notes.txt; touch visible.txt .secret sub/AGENTS.md"}),
            *(("read", {"path": p}) for p in [*roots, "sub", "/work/sub", "sub/notes.txt", "previous.txt", *protected]),
            *(("write", {"path": p, "content": "denied"}) for p in protected),
        ]
        self.invoke("--native-model-id", "muse-glimmer", "--max-calls", "20")
        results = self.events("tool_result")
        self.assertEqual(len(results), len(self.server.calls))
        for item in results[1:5]:
            self.assertEqual(item["status"], "completed")
            self.assertIn("visible.txt", item["output"])
            self.assertNotIn("previous.txt", item["output"])
            self.assertNotIn(".secret", item["output"])
        for item in results[5:7]:
            self.assertIn("notes.txt", item["output"])
            self.assertNotIn("AGENTS.md", item["output"])
        self.assertIn("sample", results[7]["output"])
        self.assertEqual(results[8]["status"], "error")
        for item in results[9:]:
            self.assertEqual(item["status"], "error")
            self.assertIn("permission", item["output"].lower())

    def test_only_this_attempts_shell_outputs_are_readable(self):
        prefix = "/home/test/.local/share/opencode/shell/"
        endpoint = self.server
        previous = []

        class OutputCalls(list):
            def __getitem__(self, index):
                if index == 2:
                    # The CLI chooses the names. Send back exactly what it showed the model.
                    messages = endpoint.requests[-1]["messages"]
                    paths = [re.search(re.escape(prefix) + r"[\w-]+/sh_\w+\.out", m["content"])[0]
                             for m in messages if m["role"] == "tool"]
                    bg, fg = paths
                    self[2:] = [
                        ("read", {"path": bg}),
                        ("read", {"path": fg, "offset": 2100, "limit": 3}),
                        ("write", {"path": bg, "content": "overwrite"}),
                        ("edit", {"path": bg, "oldString": "native-output-marker", "newString": "edited"}),
                        ("read", {"path": str(Path(bg).with_name("other.out"))}),
                        ("read", {"path": "/home/test/.config/opencode/opencode.json"}),
                        ("read", {"path": "/work/.secret"}),
                        ("shell", {"command": f"python3 -c 'import os; assert not os.path.exists(\"{bg}\")'"}),
                    ]
                    if previous:
                        self.append(("read", {"path": previous[0]}))
                    previous.append(bg)
                return super().__getitem__(index)

        config = OpenCodeAdapter.config

        def baseline(*args):
            settings = config(*args)
            settings["permissions"] = [r for r in settings["permissions"] if prefix not in r["resource"]]
            return settings

        hashes = []
        for name, make_config in (("before", baseline), ("after", config)):
            endpoint.requests.clear()
            endpoint.calls = OutputCalls([
                ("shell", {"command": "echo native-output-marker", "background": True}),
                ("shell", {"command": "seq 1 3100"}),
                None,  # replaced as soon as both advertised filenames arrive
            ])
            with mock.patch.object(OpenCodeAdapter, "config", staticmethod(make_config)):
                self.invoke("--native-model-id", "muse-glimmer", name=name)
            run = self.root / name
            meta = json.loads((run / "meta.json").read_text())
            hashes.append((meta["system_sha256"], meta["tools_sha256"]))
            events = list(map(json.loads, (run / "events.jsonl").read_text().splitlines()))
            results = [e["data"] for e in events if e["kind"] == "tool_result"]
            self.assertEqual([e["data"]["status"] for e in events if e["kind"] == "shell_end"], [0, 0, 0])
            for item in results[4:9]:
                self.assertEqual(item["status"], "error")
                self.assertIn("permission", item["output"].lower())
            if name == "before":
                self.assertEqual([r["status"] for r in results[2:4]], ["error", "error"])
            else:
                self.assertEqual([r["status"] for r in results[2:4]], ["completed", "completed"])
                self.assertIn("native-output-marker", results[2]["output"])
                self.assertIn("2100: 2100", results[3]["output"])
                self.assertEqual(results[10]["status"], "error")  # first attempt's actual path
        self.assertEqual(hashes[0], hashes[1])

    def test_final_check_failure_retains_files_and_records_intervention(self):
        self.server.calls = [("shell", {"command": "echo saved > answer.c"})]
        check = ready.check
        def remove_tool(*args):
            if self.server.requests:
                raise RuntimeError("compiler missing")
            return check(*args)

        path = self.root / "recipe.md"
        path.write_text("Keep notes.")
        with mock.patch.object(ready, "check", remove_tool):
            self.invoke("--guidance", str(path), "--retry-of", "first", "--reason", "library fixed", code=3)
        meta = json.loads((self.root / "test/meta.json").read_text())
        self.assertEqual((meta["retry_of"], meta["reason"], meta["guidance"]), ("first", "library fixed", "custom"))
        self.assertEqual(meta["guidance_sha256"], sha256(b"Keep notes.\n").hexdigest())
        self.assertNotIn("library fixed", str(self.server.requests))
        self.assertEqual((self.root / "test/work/answer.c").read_text(), "saved\n")
        self.assertEqual(self.events("env_fault"), [{"component": "readiness", "error": "compiler missing"}])
        self.assertEqual(self.events("closed")[0]["status"], "infrastructure")
