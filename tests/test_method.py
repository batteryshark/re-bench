"""The optional method and the separation of advice, challenge and environment.

  python3 -BEs -m unittest tests/test_method.py -v
"""
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from re_bench import compare, method, runner
from re_bench.tasks import DEFAULT_TASK, TASKS, load_task
from tests.scripted import ScriptedModel


class ResolveTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_choices(self):
        own = self.root / "mine.md"
        own.write_text("\n# Mine\n\nTake notes. ü\n\n")
        self.assertEqual(method.resolve("none"), "")
        self.assertEqual(method.resolve(str(own)), "# Mine\n\nTake notes. ü\n")
        self.assertEqual(method.resolve("example"), method.EXAMPLE.read_text())

    def test_unusable_files_are_refused_with_a_reason(self):
        cases = {"empty": (b" \n", "is empty"), "binary": (b"\xff\xfe", "not UTF-8"), "nul": (b"a\0b", "NUL"),
                 "large": (b"x" * (method.MAX_BYTES + 1), "over 65,536 bytes")}
        for name, (data, reason) in cases.items():
            (self.root / name).write_bytes(data)
            with self.subTest(name), self.assertRaisesRegex(ValueError, reason):
                method.resolve(str(self.root / name))
        for path in (self.root / "absent.md", self.root):
            with self.subTest(path), self.assertRaisesRegex(ValueError, "cannot read the method file"):
                method.resolve(str(path))


class SeparationTests(unittest.TestCase):
    def test_example_does_not_describe_the_challenge(self):
        text = method.resolve("example").lower()
        for hint in ("snake", "snr", "0x", "table", "quant", "chroma", "luma", "huffman", "dct", "block", "column",
                     "non-square", "color", "colour", "bug", "defect", "/sample", "/tmp", "emu.py", "ida"):
            self.assertNotIn(hint, text)

    def test_challenges_carry_no_method_or_environment_text(self):
        for name in TASKS:
            prompt = load_task(name).prompt_body
            for phrase in ("NOTES.md", "later advice", "starts empty", "persist", "PYTHONPATH", "prototype"):
                with self.subTest(task=name, phrase=phrase):
                    self.assertNotIn(phrase, prompt)

    def test_snake_is_the_default(self):
        self.assertEqual(DEFAULT_TASK, "snake")


class PairTests(unittest.TestCase):
    """Real runner and agent CLI, with a scripted model."""

    def test_paired_runs_differ_only_in_the_method(self):
        with TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), ScriptedModel) as model:
            model.requests, model.calls = [], []
            Thread(target=model.serve_forever, daemon=True).start()
            self.addCleanup(model.shutdown)
            own = Path(tmp) / "own.md"
            own.write_text("Work my way.\n")
            root = Path(tmp) / "runs"
            for run_id, guidance in (("none", "none"), ("example", "example"), ("own", str(own))):
                with redirect_stdout(io.StringIO()):
                    runner.main(["--task", "snake", "--run-id", run_id, "--state-root", str(root), "--guidance", guidance,
                                 "--server-url", f"http://127.0.0.1:{model.server_port}", "--model-alias", "scripted",
                                 "--ctx", "32768", "--no-gpu-monitor"])

            result = compare.compare_runs(root, ["none", "example", "own"])
            self.assertEqual([run["guidance"] for run in result["runs"]], ["none", "example", "custom"])
            self.assertEqual([row["key"] for row in result["settings_matrix"] if row["differs"]], ["guidance"])
            # The scripted model reports no token counts. Nothing else may be flagged.
            self.assertEqual({w["kind"] for w in result["warnings"]}, {"usage_incomplete"})

            for run_id, text in (("example", method.resolve("example")), ("own", "Work my way.\n")):
                # Each side works its output budget out from the prompt length. Nothing else may move.
                for request, budget in zip(compare.first_requests(root, ["none", run_id]),
                                           ("max_completion_tokens", "max_tokens"), strict=True):
                    with self.subTest(run=run_id, file=request["file"]):
                        self.assertEqual(request["status"], "different")
                        self.assertLessEqual({row["key"] for row in request["settings"] if row["differs"]}, {budget})
                        changed = [line for line in request["diff"][2:]
                                   if not line.startswith("@@") and line[1:].split(":")[0] != budget]
                        self.assertEqual({line[1:].partition(":")[0] for line in changed}, {"messages[1].content"})
                        old, new = ("".join(json.loads(line.partition(": ")[2]) for line in changed if line[0] == sign)
                                    for sign in "-+")
                        self.assertEqual(new, f"{old}\n\n{text}")  # the method follows the last shared line


if __name__ == "__main__":
    unittest.main()
