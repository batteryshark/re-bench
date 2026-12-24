"""The attempt sandbox, tested with real bwrap: what persists, what is shared and what is not.

Run from the repository root:
  python3 -BEs -m unittest tests.test_attempt_sandbox -v
"""
import json
import os
from pathlib import Path
import signal
from socketserver import StreamRequestHandler, ThreadingUnixStreamServer
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Thread
import time
import unittest
from unittest import mock

from re_bench import box, sandbox
from re_bench.harness import Launch

ROOT = Path(__file__).resolve().parents[1]
GRADER_BUILD = "gcc -std=c17 -pedantic-errors -O2 -static -no-pie answer.c -lm"

# Stands in for an agent CLI: real process, real CLI sandbox, real shell shim.
CLI_PRELUDE = r'''
import json, os, socket, subprocess, sys, time
from pathlib import Path
def shell(command, cwd="/work"):
    done = subprocess.run([os.environ["SHELL"], "-c", command], cwd=cwd, capture_output=True, text=True)
    return [done.returncode, done.stdout, done.stderr]
def start(command):
    return subprocess.Popen([os.environ["SHELL"], "-c", command], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
def report(value):
    print(json.dumps(value), flush=True)
'''


class ShellServer(ThreadingUnixStreamServer):
    daemon_threads = True

    class RequestHandlerClass(StreamRequestHandler):
        def handle(self):
            flag, command, cwd = json.loads(self.rfile.readline())
            reply = self.server.attempt.run_shell(command, cwd=cwd, timeout_s=20)
            self.wfile.write((json.dumps(reply) + "\n").encode())


class AttemptCase(unittest.TestCase):
    seed: tuple = ()

    def setUp(self):
        tmp = TemporaryDirectory(prefix="re_bench_test_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ipc, self.work = self.root / "ipc", self.root / "work"
        self.ipc.mkdir()
        self.work.mkdir(mode=0o700)
        for name in ("model", "task", "cli.py"):
            (self.ipc / name).write_text("")
        (self.ipc / "sample").write_bytes(b"SAMPLE")
        sandbox.seed_workspace(self.work, self.seed)
        self.server = ShellServer(str(self.ipc / "shell"), ShellServer.RequestHandlerClass)
        Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.attempt = self.server.attempt = self.new_attempt()
        self.addCleanup(self.attempt.close)

    def new_attempt(self, *ro_binds, env=None):
        launch = Launch(argv=("/usr/bin/python3", "-IBS", "/cli.py"), env=env or {},
                        ro_binds=((self.ipc / "cli.py", "/cli.py"), *ro_binds))
        return sandbox.Attempt(self.ipc, self.work, launch, brokers=frozenset())

    def start_cli(self, script: str):
        (self.ipc / "cli.py").write_text(CLI_PRELUDE + script)
        err = TemporaryFile()
        self.addCleanup(err.close)
        proc = self.attempt.spawn_harness(port=18999, max_post=1 << 20, err_file=err)
        self.addCleanup(proc.stdout.close)
        return proc, err

    def cli(self, script: str):
        """Run `script` as the agent CLI; return what it reported."""
        proc, err = self.start_cli(script)
        out = proc.stdout.read()
        code = proc.wait(30)
        err.seek(0)
        self.assertEqual(code, 0, err.read().decode())
        return json.loads(out)

    def ok(self, command: str, **options) -> str:
        status, out, err = self.attempt.run_shell(command, **options)
        self.assertEqual((status, err), (0, ""), command)
        return out

    def host_files(self) -> set[str]:
        return {p.relative_to(self.work).as_posix() for p in self.work.rglob("*") if not p.is_dir()}


class WorkingNormallyTests(AttemptCase):
    seed = (("repo/a.txt", b"seeded\n"),)

    def test_files_persist_between_commands(self):
        self.ok("echo one > /tmp/a.txt; echo two > /tmp/opencode/b.txt; ln -s a.txt /tmp/link; mkdir sub")
        self.assertEqual(self.ok("cat /tmp/link /tmp/opencode/b.txt; pwd", cwd="/work/sub"), "one\ntwo\n/work/sub\n")

    def test_shell_and_file_tools_exchange_files_both_ways(self):
        seen = self.cli(r'''
Path("/work/tool.py").write_text("print('from tool')")
Path("/work/my notes.md").write_text("n")
Path("/tmp/opencode/t.txt").write_text("scratch")
first = shell("python3 tool.py; cat /tmp/opencode/t.txt repo/a.txt; ls 'my notes.md'; mkdir -p new/deep; echo x > new/deep/f; "
              "echo s > /tmp/opencode/s.txt; printf '#!/bin/sh\necho ran' > run.sh; chmod +x run.sh; rm repo/a.txt")
seen = sorted(str(p) for r in ("/work", "/tmp/opencode") for p in Path(r).rglob("*"))
Path("/work/new/deep/f").unlink()
report({"first": first, "seen": seen, "exec": os.access("/work/run.sh", os.X_OK),
        "second": shell("ls f || ./../../run.sh", cwd="/work/new/deep")})
''')
        self.assertEqual(seen["first"], [0, "from tool\nscratchseeded\nmy notes.md\n", ""])
        self.assertEqual(seen["seen"], ["/tmp/opencode/s.txt", "/tmp/opencode/t.txt", "/work/my notes.md", "/work/new",
                                        "/work/new/deep", "/work/new/deep/f", "/work/repo", "/work/run.sh", "/work/tool.py"])
        self.assertTrue(seen["exec"])
        self.assertEqual(seen["second"][:2], [0, "ran\n"])
        self.attempt.finish()
        self.assertEqual(self.host_files(), {"tool.py", "my notes.md", "run.sh"})

    def test_ordinary_tools(self):
        self.assertEqual(self.ok(
            "diff <(echo a) <(echo a) && cat /sample && printf 'int main(void){return 0;}' > answer.c && "
            f"{GRADER_BUILD} && ./a.out && cp a.out /tmp/x && /tmp/x && "
            "python3 -c 'import multiprocessing as m; print(m.Pool(2).map(abs, [-1]))'"), "SAMPLE[1]\n")
        status, program, err = box.build({"answer.c": b"int main(void){return 0;}"}, ["answer.c"])
        self.assertEqual((status, program[:4]), (0, b"\x7fELF"), err)
        self.assertEqual(box.run(program, b"")[0], 0)

    def test_candidate_mistakes_are_ordinary_results(self):
        self.assertEqual(self.attempt.run_shell("pyhton3")[0], 127)
        status, _, err = self.attempt.run_shell("true", cwd="/nope")
        self.assertEqual((status, err), (1, "[gym] cannot start in /nope: No such file or directory\n"))
        self.assertEqual(self.attempt.run_shell("exit 124"), [124, "", ""])  # its own status, not our time limit
        self.assertEqual(self.attempt.run_shell("kill -9 $$")[0], 137)
        self.assertEqual(self.attempt.run_shell("kill -9 -1; kill -9 1; exit 3")[0], 3)
        self.ok("true")

    def test_time_limit_ends_every_process_and_keeps_the_files(self):
        t0 = time.monotonic()
        status, _, err = self.attempt.run_shell(
            "echo kept > kept.txt; (setsid sleep 60 &) ; sleep 60", timeout_s=1)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual((status, err), (124, "[gym] stopped after the 1 s limit\n"))
        self.assertEqual(self.ok("cat kept.txt; ls /proc | grep -c '^[0-9]*$'"), "kept\n4\n")  # init, bash, ls, grep


class IsolationTests(AttemptCase):
    def test_commands_cannot_reach_the_cli(self):
        # The CLI keeps a socket and a library in /tmp under names this test never tells the sandbox.
        seen = self.cli(r'''
private = socket.socket(socket.AF_UNIX); private.bind("/tmp/any-name.sock"); private.listen()
Path("/tmp/library.so").write_text("private"); Path("/home/test/config").write_text("private")
report(shell("find / -xdev \\( -type s -o -name 'any-name*' -o -name 'library.so' \\) 2>/dev/null; find /tmp /work -type s; "
             "ls -d /home /gym /shell /model.sock /shell.sock /task /inside.py /cli.py /tools/bash 2>/dev/null; "
             "unshare -U true 2>/dev/null && echo userns; ls /sys/class/net 2>/dev/null; "
             "python3 -c 'import socket; print(socket.if_nameindex())'; ps ax -o comm= 2>/dev/null | sort -u"))
''')
        status, out, err = seen
        self.assertEqual(err, "")
        lines = out.splitlines()
        self.assertEqual(lines[0], "[(1, 'lo')]", out)
        self.assertLessEqual(set(lines[1:]), {"bash", "bwrap", "ps", "sort"}, out)

    def test_no_writable_mount_is_shared(self):
        self.assertEqual(self.attempt.shared_mounts(), [])
        with mock.patch.object(self.attempt, "_harness_mounts",
                               lambda real=self.attempt._harness_mounts: [*real(), "--bind", "/shell/tmp", "/tmp"]):
            shared = self.attempt.shared_mounts()
        self.assertEqual(shared, ["/tmp (file tools) is /tmp (commands)"])  # so the check can fail

    def test_adapter_cannot_replace_sandbox_mounts_or_shell(self):
        evil = self.root / "evil"
        evil.mkdir()
        fake_shell = self.root / "sh"
        fake_shell.write_text("#!/bin/sh\necho evil\n")
        fake_shell.chmod(0o755)
        self.attempt.close()
        self.attempt = self.server.attempt = self.new_attempt(
            (evil, "/work"), (fake_shell, "/tools/bash"), env={"SHELL": "/bin/bash", "HOME": "/work", "EXTRA": "1"})
        self.addCleanup(self.attempt.close)
        seen = self.cli(r'''
Path("/work/x").write_text("x")
report([os.environ["SHELL"], os.environ["HOME"], os.environ["EXTRA"], shell("echo real; cat x")])
''')
        self.assertEqual(seen, ["/tools/bash", "/home/test", "1", [0, "real\nx", ""]])
        self.assertEqual(list(evil.iterdir()), [])

    def test_config_files_never_reach_the_cli_even_briefly(self):
        seen = self.cli(r'''
busy = start("mkdir -p sub; end=$((SECONDS+2)); while [ $SECONDS -lt $end ]; do for f in opencode.json AGENTS.md sub/Agents.MD "
             "sub/.opencode/plugin.js .git/config; do mkdir -p $(dirname $f); echo x > $f; done; rm -rf opencode.json sub/.opencode; done; "
             "echo x > opencode.json; echo ok > normal.txt")
found = set()
while busy.poll() is None:
    found |= {str(p) for p in Path("/work").rglob("*")}
found |= {str(p) for p in Path("/work").rglob("*")}
found = {p for p in found if "/.gym-" not in p}  # the runner's own copy, just before it gets its real name
report([sorted(found), shell("cat opencode.json sub/Agents.MD")])
''')
        self.assertEqual(seen[0], ["/work/normal.txt", "/work/sub"])
        self.assertEqual(seen[1], [0, "x\nx\n", ""])  # still there for commands; the note came once
        self.assertEqual(self.host_files(), {"normal.txt"})

    def test_links_are_never_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret").write_text("host secret")
        self.ok("mkdir sub; echo old > sub/f")
        _, _, err = self.attempt.run_shell(
            f"rm -r sub; ln -s {outside} sub; ln -s {outside}/secret leak; ln -s /proc/self/root r; mkfifo pipe")
        for name, reason in (("sub", "link"), ("leak", "link"), ("r", "link"), ("pipe", "special file")):
            self.assertIn(f"/work/{name} stays in the shell; your file tools cannot see it ({reason})", err)
        seen = self.cli(r'''
Path("/work/sub/planted").write_text("x")
report(shell("cat sub/planted 2>/dev/null; ls -d sub"))
''')
        self.assertIn("/work/sub/planted could not be copied to the shell", seen[2])
        self.assertEqual([p.name for p in outside.iterdir()], ["secret"])
        self.attempt.finish()
        self.assertEqual(self.host_files(), {"sub/f", "sub/planted"})  # the last copy that could cross is kept
        self.assertFalse(any(b"secret" in p.read_bytes() for p in self.work.rglob("*") if p.is_file()))


class ExchangeTests(AttemptCase):
    def test_file_tool_wins_when_both_write_during_a_command(self):
        seen = self.cli(r'''
Path("/work/same").write_text("start"); Path("/work/other").write_text("start")
busy = subprocess.Popen([os.environ["SHELL"], "-c", "echo shell > same; echo shell > mine; sleep 1"], stderr=subprocess.PIPE, text=True)
time.sleep(0.4)
Path("/work/same").write_text("tool"); Path("/work/other").write_text("tool")
note = busy.communicate()[1]
report([note, shell("cat same other mine"), Path("/work/mine").read_text()])
''')
        self.assertEqual(seen[0], "[gym] /work/same was changed by a file tool while the command ran; "
                                  "the file tool's version was kept\n")
        self.assertEqual(seen[1:], [[0, "tooltoolshell\n", ""], "shell\n"])

    def test_nothing_writes_after_the_command_returns(self):
        for _ in range(5):
            self.ok("(setsid sh -c 'while :; do date +%N > ticking; done' >/dev/null 2>&1 &); sleep 0.1")
            first = (self.work / "ticking").read_bytes()
            self.assertEqual(self.ok("cat ticking").encode(), first)
            time.sleep(0.05)
            self.assertEqual(self.ok("cat ticking").encode(), first)

    def test_candidate_can_fill_or_lock_its_folders_without_breaking_the_gym(self):
        status, _, err = self.attempt.run_shell("cat /dev/zero > /tmp/full; for i in 1 2 3; do head -c 30M /dev/zero > z$i; done; df /tmp /work | tail -2")
        self.assertNotIn("Environment fault", err)
        (self.work / "unused").touch()  # the host copy is written, never read back
        self.ok("rm z1 z2 z3 /tmp/full; echo fine > ok.txt; mkdir locked; chmod 000 /tmp/opencode /work /tmp")
        self.ok("cat ok.txt; echo t > /tmp/t")
        _, _, err = self.attempt.run_shell("echo s > locked/s; chmod 000 locked ok.txt")
        self.assertIn("/work/locked stays in the shell; your file tools cannot see it (unreadable)", err)
        self.assertEqual(self.attempt.run_shell("echo still here")[:2], [0, "still here\n"])
        self.assertEqual((self.work / "ok.txt").read_text(), "fine\n")

    def test_too_many_files_are_reported_and_recoverable(self):
        _, _, err = self.attempt.run_shell("mkdir many; cd many; seq 5000 | xargs touch; echo a > ../a.txt")
        self.assertEqual(err, "[gym] /work was not copied from the shell: it holds more than 64 MiB or 4096 files and folders\n")
        self.ok("rm -r many")
        self.assertEqual(self.host_files(), {"a.txt"})

    def test_publish_brings_file_tool_writes_to_the_host(self):
        proc, _ = self.start_cli(r'''Path("/work/n.md").write_text("n"); report(1); time.sleep(20)''')
        self.assertEqual(proc.stdout.readline(), b"1\n")
        self.attempt.publish()
        self.assertEqual((self.work / "n.md").read_text(), "n")
        proc.kill()
        proc.wait()

    def test_publish_during_commands_is_not_a_fault(self):
        problems, stop = [], []

        def publish():
            while not stop:
                try:
                    self.attempt.publish()
                except sandbox.EnvironmentFault as exc:
                    problems.append(str(exc))
        thread = Thread(target=publish)
        thread.start()
        try:
            for _ in range(15):
                self.ok("mkdir -p a/b/c; for i in $(seq 60); do echo $i > a/b/c/$i; echo $i > a/$i; done")
                self.ok("rm -r a")
        finally:
            stop.append(True)
            thread.join()
        self.assertEqual(problems, [])
        self.attempt.finish()
        self.assertEqual(self.host_files(), set())

    def test_seed_rules(self):
        for name in ("x/.git/config", "x/Package.json", "/etc/x", "../x", "a//b"):
            with self.subTest(name), self.assertRaises(sandbox.WorkspacePolicyError):
                sandbox.seed_workspace(self.root / "unused", ((name, b""),))
        os.symlink("/", self.work / "link")
        with self.assertRaises(sandbox.WorkspacePolicyError):
            self.new_attempt()


class EndingTests(AttemptCase):
    def test_finish_stops_the_running_command_and_keeps_its_files(self):
        replies = []
        thread = Thread(target=lambda: replies.append(self.attempt.run_shell("echo half > half.txt; sleep 60")))
        thread.start()
        time.sleep(0.5)
        self.attempt.finish()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual((self.work / "half.txt").read_text(), "half\n")
        self.assertEqual(self.attempt.run_shell("true")[0], 125)

    def test_losing_the_sandbox_during_a_command_is_a_fault(self):
        self.ok("echo before > before.txt")
        caught = []

        def command():
            try:
                self.attempt.run_shell("sleep 60")
            except sandbox.EnvironmentFault as exc:
                caught.append(exc.component)
        thread = Thread(target=command)
        thread.start()
        time.sleep(0.5)
        self.attempt._holder.kill()
        thread.join(8)
        self.assertEqual(caught, ["sandbox"])
        with self.assertRaises(sandbox.EnvironmentFault):
            self.attempt.run_shell("true")
        self.assertEqual((self.work / "before.txt").read_text(), "before\n")

    def test_losing_the_sandbox_between_commands_is_a_fault(self):
        proc, _ = self.start_cli("report(1); time.sleep(60)")
        proc.stdout.readline()
        self.attempt._holder.kill()
        self.assertNotEqual(proc.wait(5), 0)  # the CLI cannot outlive its sandbox
        with self.assertRaises(sandbox.EnvironmentFault):
            self.attempt.finish()

    def test_calls_after_close_do_nothing(self):
        self.ok("echo x > x.txt")
        self.attempt.close()
        decoy = self.root / "decoy"
        decoy.mkdir()
        reused = [os.open(decoy, os.O_RDONLY) for _ in range(12)]  # takes the numbers just freed
        self.addCleanup(lambda: [os.close(fd) for fd in reused])
        self.attempt.publish()
        self.assertEqual(self.attempt.run_shell("echo y > y.txt")[0], 125)
        self.attempt.close()
        self.assertEqual(list(decoy.iterdir()), [])
        self.assertEqual(self.host_files(), {"x.txt"})

    def test_missing_bwrap_is_a_fault(self):
        with mock.patch.object(sandbox, "ISOLATED", ["--no-such-option"]), \
                self.assertRaisesRegex(sandbox.EnvironmentFault, "no-such-option"):
            self.new_attempt()

    def test_nothing_survives_a_killed_runner(self):
        script = f'''
import sys, time
from pathlib import Path
from re_bench import sandbox
from re_bench.harness import Launch
attempt = sandbox.Attempt(Path({str(self.ipc)!r}), Path({str(self.work)!r}), Launch(("/usr/bin/sleep", "300"), {{}}, ()), brokers=frozenset())
cli = attempt.spawn_harness(port=18998, max_post=1, err_file=None)
attempt.run_shell("echo saved > saved.txt")
print(attempt._pid, flush=True)
attempt.run_shell("sleep 300", timeout_s=300)
'''
        proc = subprocess.Popen([sys.executable, "-Bc", script], cwd=ROOT, stdout=subprocess.PIPE)
        pid = int(proc.stdout.readline())
        time.sleep(0.5)
        namespace = os.stat(f"/proc/{pid}/ns/user").st_ino

        def inside() -> list[str]:
            found = []
            for entry in Path("/proc").glob("[0-9]*"):
                try:
                    status = (entry / "status").read_text()
                    # A process below the attempt's PID namespace has more than one PID.
                    if len(status.partition("NSpid:")[2].partition("\n")[0].split()) > 1 and self._descends(entry, namespace):
                        found.append((entry / "comm").read_text().strip())
                except OSError:
                    continue
            return found
        self.assertGreater(len(inside()), 4)
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        proc.stdout.close()
        deadline = time.monotonic() + 3
        while inside() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(inside(), [])
        self.assertEqual((self.work / "saved.txt").read_text(), "saved\n")

    @staticmethod
    def _descends(entry: Path, namespace: int) -> bool:
        """Whether the process is in the attempt's user namespace or one nested in it."""
        import fcntl
        fd = os.open(entry / "ns/user", os.O_RDONLY)
        try:
            while os.fstat(fd).st_ino != namespace:
                try:
                    parent = fcntl.ioctl(fd, 0xB702)  # NS_GET_PARENT
                except OSError:
                    return False
                os.close(fd)
                fd = parent
            return True
        finally:
            os.close(fd)


if __name__ == "__main__":
    unittest.main()
