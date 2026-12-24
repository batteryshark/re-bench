"""One Bubblewrap sandbox per attempt, holding the candidate's files, the agent CLI and its commands.

  attempt sandbox   runs only `sleep` and holds the tmpfs folders
    agent CLI       private /tmp and home; its own copy of /work and /tmp/opencode; model and shell sockets
    command         /work, /tmp and /sample; tool sockets; fresh processes every time

The CLI and commands share no writable mount, so a command cannot reach the CLI's sockets,
libraries or configuration. `Attempt` passes files between them as checked copies.
"""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import re
import secrets
import select
import signal
import socket
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from tempfile import TemporaryFile
from threading import Lock
from typing import TYPE_CHECKING

from .box import system_binds

if TYPE_CHECKING:
    from .harness import Launch

TOOLS_DIR = Path(__file__).resolve().parent / "tools"

WORK_BYTES = 64 << 20
SCRATCH_BYTES = 64 << 20  # /tmp/opencode, the part of /tmp that file tools can use
TMP_BYTES = 256 << 20  # the rest of /tmp
MAX_WORK_FILES = 4096  # files and folders copied to the file tools, for each of the two folders
ADDRESS_SPACE_BYTES = 1 << 30
MAX_FILE_BYTES = 32 << 20
MAX_STREAM_BYTES = 65536

# Names an agent CLI may read as configuration. They never pass from commands to the CLI; compare in lower case.
RESERVED_NAMES = frozenset({
    "agents.md", "claude.md", "opencode.json", "opencode.jsonc", "opencode.toml", "package.json", "bunfig.toml",
    ".opencode", ".git", ".claude",
})
SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_+.-]{0,126}$")
FAULT_NOTE = "[gym] Environment fault. Your command did not cause it. It was recorded and this attempt is ending.\n"

ISOLATED = ["--unshare-all", "--unshare-user", "--new-session", "--die-with-parent", "--cap-drop", "ALL", "--clearenv"]


class WorkspacePolicyError(ValueError):
    """A task's initial files break the workspace rules."""


def write_tree(root: Path, snapshot: dict[str, tuple[bytes, bool]]) -> None:
    for rel_str, (data, executable) in snapshot.items():
        target = root / rel_str
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o700 if executable else 0o600)


def seed_workspace(root: Path, files: tuple[tuple[str, bytes], ...]) -> None:
    """Write a task's initial files, or nothing at all if any path is unsafe."""
    for name, _ in files:
        parts = name.split("/")
        if not all(SAFE_SEGMENT.match(part) and not _refused_name(part) for part in parts):
            raise WorkspacePolicyError(f"unsafe initial file path: {name!r}")
    write_tree(root, {name: (data, False) for name, data in files})


def workspace_summary(host_work: Path) -> dict[str, int]:
    """Fast file->size map of host `work/` (for events/proctor)."""
    out = {}
    if not host_work.is_dir():
        return out
    for p in sorted(host_work.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[p.relative_to(host_work).as_posix()] = p.stat().st_size
    return out


def ensure_tool_permissions():
    for name in ("bash_shim", "ida_client.py", "emu_client.py", "preview.py"):
        p = TOOLS_DIR / name
        if p.exists() and not os.access(p, os.X_OK):
            p.chmod(0o755)


DEVICES = {f"/dev/{name}" for name in ("null", "zero", "full", "random", "urandom", "tty")}  # bwrap's own, no storage
GONE = object()  # stands for a path that does not exist
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# Failures a candidate can cause in its own tree, such as a full disk or a file where a folder was.
CANDIDATE_ERRNOS = {errno.ENOSPC, errno.EACCES, errno.EPERM, errno.ENOENT, errno.ENOTDIR, errno.EISDIR,
                    errno.ELOOP, errno.EEXIST, errno.ENAMETOOLONG}


class EnvironmentFault(RuntimeError):
    """The gym failed, not the candidate. The attempt cannot continue."""

    def __init__(self, component: str, message: str):
        super().__init__(message)
        self.component = component  # "sandbox", "command" or "copy"


@contextmanager
def _faults(component: str):
    """Report a system error in the gym's own work as an environment fault."""
    try:
        yield
    except OSError as exc:
        raise EnvironmentFault(component, str(exc)) from exc


class TreeTooLarge(Exception):
    """A tree holds more than the runner is willing to read."""


def _open_dir(root: int, parts: list[str]) -> int:
    """Open a folder below `root` one name at a time, so that no link is ever followed."""
    fd = os.open(".", DIR_FLAGS, dir_fd=root)
    for part in parts:
        try:
            below = os.open(part, DIR_FLAGS, dir_fd=fd)
        finally:
            os.close(fd)
        fd = below
    return fd


def _refused_name(name: str) -> bool:
    return name.startswith(".") or name.lower() in RESERVED_NAMES


def _refusal(item: os.DirEntry) -> str | None:
    """Why this entry may not pass between commands and the file tools; None if it may."""
    if _refused_name(item.name):
        return "reserved name"
    if not item.name.isprintable():
        return "unprintable name"
    if item.is_symlink():
        return "link"
    if not item.is_dir(follow_symlinks=False) and not item.is_file(follow_symlinks=False):
        return "special file"
    return None


def _read_file(name: str, folder: int, room: int) -> tuple[bytes, bool] | None:
    """Read a regular file, or return None if it keeps changing meanwhile."""
    with open(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder), "rb", buffering=0) as f:
        for _ in range(3):
            before = os.fstat(f.fileno())
            if before.st_size > room:
                raise TreeTooLarge
            f.seek(0)
            data = f.read(before.st_size + 1)
            after = os.fstat(f.fileno())
            if len(data) == before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns:
                return data, bool(before.st_mode & 0o100)
    return None


def _read_tree(root: int, max_bytes: int, max_files: int = MAX_WORK_FILES) -> tuple[dict, dict[str, str]]:
    """Read everything that may cross. Returns ({path: (data, executable), or None for a folder}, {path: refusal})."""
    entries, refused = {}, {}
    room = max_bytes
    pending = [""]
    while pending:
        prefix = pending.pop()
        try:
            folder = _open_dir(root, prefix.split("/") if prefix else [])
        except OSError as exc:
            if not prefix or exc.errno not in CANDIDATE_ERRNOS:
                raise
            refused[prefix] = "unreadable"  # locked, or removed since it was listed
            continue
        try:
            with os.scandir(folder) as listing:
                for item in listing:
                    if len(entries) + len(refused) >= max_files:
                        raise TreeTooLarge
                    path = f"{prefix}/{item.name}" if prefix else item.name
                    if reason := _refusal(item):
                        refused[path] = reason
                        continue
                    try:
                        if item.is_dir(follow_symlinks=False):
                            entries[path] = None
                            pending.append(path)
                            continue
                        content = _read_file(item.name, folder, room)
                    except OSError as exc:
                        if exc.errno not in CANDIDATE_ERRNOS:
                            raise
                        refused[path] = "unreadable"
                        continue
                    if content is None:
                        refused[path] = "still being written"
                        continue
                    entries[path] = content
                    room -= len(content[0])
        finally:
            os.close(folder)
    return entries, refused


def _changes(now: dict, refused: dict, before: dict) -> dict:
    """What differs from `before`. A refused path, and anything below it, counts as unchanged."""
    changed = {path: entry for path, entry in now.items() if before.get(path, GONE) != entry}
    for path in before.keys() - now.keys():
        parts = path.split("/")
        if not any("/".join(parts[:n]) in refused for n in range(1, len(parts) + 1)):
            changed[path] = GONE
    return changed


def _write_entry(root: int, path: str, old, new) -> None:
    """Replace `old` by `new` at `path`. Files appear complete or not at all."""
    *parents, name = path.split("/")
    folder = _open_dir(root, parents)
    try:
        if old is not GONE and (new is GONE or (old is None) != (new is None)):
            try:
                os.rmdir(name, dir_fd=folder) if old is None else os.unlink(name, dir_fd=folder)
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY or new is not GONE:  # a folder may still hold refused files
                    raise
        if new is None:
            try:
                os.mkdir(name, 0o700, dir_fd=folder)
            except FileExistsError:
                os.close(_open_dir(folder, [name]))  # fine if it is a real folder
        elif new is not GONE:
            data, executable = new
            temp = f".gym-{secrets.token_hex(8)}"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700 if executable else 0o600,
                         dir_fd=folder)
            try:
                with open(fd, "wb") as f:
                    f.write(data)
                os.replace(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
            except OSError:
                os.unlink(temp, dir_fd=folder)
                raise
    finally:
        os.close(folder)


def _apply(root: int, changes: dict, before: dict) -> dict[str, str]:
    """Write `changes` below `root` and record them in `before`. Returns {path: reason} for the rest."""
    removals = sorted((p for p in changes if changes[p] is GONE), reverse=True)  # contents before their folder
    failed = {}
    for path in removals + sorted(changes.keys() - set(removals)):  # folders before their contents
        try:
            _write_entry(root, path, before.get(path, GONE), changes[path])
        except OSError as exc:
            if exc.errno not in CANDIDATE_ERRNOS:
                raise
            if changes[path] is not GONE or exc.errno not in (errno.ENOENT, errno.ENOTDIR):  # else already gone
                failed[path] = os.strerror(exc.errno)
                continue
        if changes[path] is GONE:
            del before[path]
        else:
            before[path] = changes[path]
    return failed


class _Exchange:
    """Keeps the commands' and the file tools' copy of one folder in step."""

    def __init__(self, guest_path: str, tools: int, commands: int, max_bytes: int):
        self.guest_path = guest_path
        self.tools = tools  # folder descriptor of the file tools' copy
        self.commands = commands
        self.max_bytes = max_bytes
        self.agreed: dict = {}  # last content both sides had
        self.reported: set[tuple[str, str]] = set()

    def _read(self, root: int, whose: str, notes: list[str]) -> tuple[dict, dict] | None:
        os.fchmod(root, 0o700)  # a command may have locked everyone out
        try:
            return _read_tree(root, self.max_bytes)
        except TreeTooLarge:
            notes.append(f"{self.guest_path} was not copied from {whose}: it holds more than "
                         f"{self.max_bytes >> 20} MiB or {MAX_WORK_FILES} files and folders")
            return None

    def _note(self, notes: list[str], problems: dict[str, str], text: str):
        new = sorted(set(problems.items()) - self.reported)
        self.reported.update(new)
        notes.extend(f"{self.guest_path}/{path} {text} ({reason})" for path, reason in new)

    def before_command(self, notes: list[str]):
        read = self._read(self.tools, "your file tools", notes)
        if read:
            now, refused = read
            self._note(notes, refused, "was not copied to the shell")
            failed = _apply(self.commands, _changes(now, refused, self.agreed), self.agreed)
            self._note(notes, failed, "could not be copied to the shell")

    def after_command(self, notes: list[str]):
        read = self._read(self.commands, "the shell", notes)
        tools = read and self._read(self.tools, "your file tools", notes)
        if not tools:
            return
        now, refused = read
        self._note(notes, refused, "stays in the shell; your file tools cannot see it")
        changes = _changes(now, refused, self.agreed)
        for path in list(changes):
            if tools[0].get(path, GONE) != self.agreed.get(path, GONE):  # a file tool wrote it during the command
                if tools[0].get(path, GONE) != changes[path]:
                    notes.append(f"{self.guest_path}/{path} was changed by a file tool while the command ran; "
                                 "the file tool's version was kept")
                del changes[path]
        failed = _apply(self.tools, changes, self.agreed)
        self._note(notes, failed, "could not be copied to your file tools")


class Attempt:
    """The sandbox of one attempt. It owns every file the candidate can write.

    One long-lived bwrap runs only `sleep` and holds the tmpfs folders. The agent CLI and each
    command enter it and start their own bwrap there, with their own processes and network. They
    share no writable mount: this class copies checked files between them, and to `work` on the
    host for the proctor and grader.

    Create it in a thread that outlives the attempt: the sandbox dies with that thread.
    """

    def __init__(self, ipc: Path, work: Path, launch: "Launch", *, brokers: frozenset[str]):
        ensure_tool_permissions()
        self.launch = launch
        self.brokers = brokers
        self._descriptors: list[int] = []
        self._command_lock = Lock()  # one command at a time, including its copies
        self._publish_lock = Lock()
        self._running_lock = Lock()
        self._running: int | None = None  # pidfd of the current command's PID 1
        self._finished = False
        self._published: dict = {}  # content of the host copy
        # The host's /dev is only for the sandboxes started inside, which each build their own from it. With a
        # private /dev here, nsenter fails on Ubuntu 24.04 (bwrap 0.9, util-linux 2.39): "ns/pid: not permitted".
        cmd = ["/usr/bin/bwrap", *ISOLATED, *system_binds(), "--ro-bind", "/usr/include", "/usr/include",
               "--dev-bind", "/dev", "/dev", "--proc", "/proc", "--dir", "/tmp",
               "--ro-bind", str(ipc), "/gym/ipc", "--ro-bind", str(TOOLS_DIR), "/gym/tools"]
        for i, (host_path, _) in enumerate(launch.ro_binds):
            cmd += ["--ro-bind", str(host_path), f"/gym/harness/{i}"]
        for folder, size in (("/tools/work", WORK_BYTES), ("/tools/scratch", SCRATCH_BYTES),
                             ("/shell/work", WORK_BYTES), ("/shell/scratch", SCRATCH_BYTES), ("/shell/tmp", TMP_BYTES)):
            cmd += ["--size", str(size), "--tmpfs", folder]
        info, child_info = os.pipe()
        try:
            self._holder = Popen(
                [*cmd, "--info-fd", str(child_info), "--remount-ro", "/",
                 "/usr/bin/sh", "-c", "echo ready; exec sleep infinity"],
                env={"PATH": "/usr/bin"}, pass_fds=(child_info,), stdin=DEVNULL, stdout=PIPE, stderr=PIPE)
        except OSError as exc:
            os.close(info)
            raise EnvironmentFault("sandbox", f"cannot start bwrap: {exc}") from exc
        finally:
            os.close(child_info)
        try:
            with open(info) as f:
                details = f.read()
            if self._holder.stdout.readline() != b"ready\n":
                raise EnvironmentFault("sandbox", "the attempt sandbox did not start: "
                                       + self._holder.stderr.read(2000).decode(errors="replace").strip())
            self._pid = json.loads(details)["child-pid"]
            root = f"/proc/{self._pid}/root"
            self._work, self._scratch = (
                _Exchange(guest, self._open(f"{root}/tools/{name}"), self._open(f"{root}/shell/{name}"), size)
                for guest, name, size in (("/work", "work", WORK_BYTES), ("/tmp/opencode", "scratch", SCRATCH_BYTES)))
            self._tmp = self._open(f"{root}/shell/tmp")
            os.mkdir("opencode", 0o700, dir_fd=self._tmp)  # where the scratch folder is mounted
            self._host = self._open(work)
            seed, refused = _read_tree(self._host, WORK_BYTES)
            if refused:
                raise WorkspacePolicyError(f"unsafe files in the task's workspace: {refused}")
            self._published = dict(seed)
            if failed := _apply(self._work.tools, seed, {}) or _apply(self._work.commands, seed, self._work.agreed):
                raise EnvironmentFault("copy", f"cannot seed the workspace: {failed}")
        except OSError as exc:
            self.close()
            raise EnvironmentFault("sandbox", f"cannot prepare the attempt sandbox: {exc}") from exc
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _open(self, path) -> int:
        self._descriptors.append(os.open(path, DIR_FLAGS))
        return self._descriptors[-1]

    def close(self):
        """Kill the sandbox. Every process in it dies and its files are gone. Later calls do nothing."""
        with self._running_lock:
            self._finished = True
        self._holder.kill()
        self._holder.wait()
        self._holder.stdout.close()
        self._holder.stderr.close()
        with self._command_lock, self._publish_lock:
            while self._descriptors:
                os.close(self._descriptors.pop())

    def _enter(self, args: list[str], limits: tuple[str, ...] = ()) -> list[str]:
        """Command line that enters the attempt sandbox and starts an isolated bwrap there."""
        return [
            "/usr/bin/nsenter", "--preserve-credentials", "-U", "-m", "-p", "-t", str(self._pid), "--",
            "/usr/bin/prlimit", "--core=0", *limits, "/usr/bin/bwrap", *ISOLATED, "--disable-userns", *system_binds(),
            "--dev", "/dev", "--proc", "/proc",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/tools:/usr/bin",
            *args,
        ]

    def _harness_mounts(self) -> list[str]:
        args = ["--dir", "/run", "--tmpfs", "/home", "--dir", "/home/test", "--tmpfs", "/tmp"]
        # The adapter's files come first, so the sandbox's own always win.
        for i, (_, guest_path) in enumerate(self.launch.ro_binds):
            args += ["--ro-bind", f"/gym/harness/{i}", guest_path]
        return [
            *args,
            "--bind", "/tools/work", "/work",
            "--bind", "/tools/scratch", "/tmp/opencode",
            "--ro-bind", "/gym/tools/bash_shim", "/tools/bash",
            "--ro-bind", "/gym/tools/inside.py", "/inside.py",
            "--ro-bind", "/gym/ipc/model", "/model.sock",
            "--ro-bind", "/gym/ipc/shell", "/shell.sock",
            "--ro-bind", "/gym/ipc/task", "/task",
            "--chdir", "/work", "--remount-ro", "/",
        ]

    def _command_mounts(self) -> list[str]:
        args = ["--ro-bind", "/usr/include", "/usr/include"]
        for name in sorted(self.brokers):
            args += ["--ro-bind", f"/gym/ipc/{name}", f"/{name}.sock",
                     "--ro-bind", f"/gym/tools/{name}_client.py", f"/tools/{name}.py"]
        return [
            *args,
            "--bind", "/shell/work", "/work",
            "--bind", "/shell/tmp", "/tmp",
            "--bind", "/shell/scratch", "/tmp/opencode",
            "--ro-bind", "/gym/ipc/sample", "/sample",
            "--ro-bind", "/gym/tools/preview.py", "/tools/preview.py",
            "--ro-bind", "/gym/tools/enter.py", "/enter.py",
            "--setenv", "HOME", "/tmp",
            "--setenv", "PYTHONPATH", "/tools",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--chdir", "/", "--remount-ro", "/",
        ]

    def spawn_harness(self, *, port: int, max_post: int, err_file) -> Popen:
        """Start the agent CLI. Its only ways out are the model and shell sockets."""
        args = self._harness_mounts()
        for key, value in {**self.launch.env, "HOME": "/home/test", "USER": "test", "SHELL": "/tools/bash"}.items():
            args += ["--setenv", key, value]
        args += ["/usr/bin/python3", "-IBS", "/inside.py", str(max_post), str(port), *self.launch.argv]
        return Popen(self._enter(args), env={"PATH": "/usr/bin"}, stdin=DEVNULL, stdout=PIPE, stderr=err_file)

    def shared_mounts(self) -> list[str]:
        """Writable file systems visible to both the CLI and commands, read from inside each. Must be empty."""
        # Both sandboxes stay alive until both tables are read, because the kernel reuses device numbers.
        show = ["/usr/bin/sh", "-c", "cat /proc/self/mountinfo; echo; read _"]
        with _faults("sandbox"):
            probes = [Popen(self._enter([*args, *show]), env={"PATH": "/usr/bin"}, stdin=PIPE, stdout=PIPE, text=True)
                      for args in (self._harness_mounts(), self._command_mounts())]
        devices = []
        for probe in probes:
            found = {}
            while line := probe.stdout.readline().strip():
                _, _, device, _, path, options = line.split()[:6]
                if "rw" in options.split(",") and path not in DEVICES:
                    found[device] = path
            devices.append(found)
        for probe in probes:
            probe.communicate()
        tools, commands = devices
        if "/work" not in tools.values() or "/work" not in commands.values():
            raise EnvironmentFault("sandbox", "cannot read the mount tables")
        return [f"{tools[d]} (file tools) is {commands[d]} (commands)" for d in sorted(tools.keys() & commands.keys())]

    def run_shell(self, command: str, *, cwd: str = "/work", timeout_s: float = 60.0, cpu_s: int = 30) -> list:
        """Run one command and return [status, stdout, stderr]. Raises EnvironmentFault if the gym failed."""
        with self._command_lock:
            if self._finished:
                return [125, "", "[gym] The attempt has ended; the command was not run.\n"]
            notes: list[str] = []
            with _faults("copy"):
                os.fchmod(self._tmp, 0o700)
                self._work.before_command(notes)
                self._scratch.before_command(notes)
            with _faults("command"):
                status, out, err = self._execute(command, cwd, timeout_s, cpu_s, notes)
            with _faults("copy"):
                self._work.after_command(notes)
                self._scratch.after_command(notes)
            self.publish()
        if len(notes) > 8:
            notes[8:] = [f"{len(notes) - 8} more files were not copied"]
        if notes and err and not err.endswith("\n"):
            err += "\n"
        return [status, out, err + "".join(f"[gym] {note}\n" for note in notes)]

    def _execute(self, command: str, cwd: str, timeout_s: float, cpu_s: int, notes: list[str]) -> tuple[int, str, str]:
        """Run `command` in its own bwrap and return once none of its processes is left."""
        cmd = self._enter(
            [*self._command_mounts(), "/usr/bin/python3", "-IBS", "/enter.py", command, cwd],
            (f"--cpu={cpu_s}", f"--as={ADDRESS_SPACE_BYTES}", "--nofile=256", f"--fsize={MAX_FILE_BYTES}"))
        parent, child = socket.socketpair()
        with TemporaryFile() as out, TemporaryFile() as err, parent:
            with child:
                proc = Popen(cmd, env={"PATH": "/usr/bin"}, stdin=child, stdout=out, stderr=err)
            init = None
            try:
                parent.settimeout(10)
                try:
                    message, fds, _, _ = socket.recv_fds(parent, 4, 1)
                except OSError:
                    message, fds = b"", []
                if message != b"init" or len(fds) != 1:
                    proc.kill()
                    err.seek(0)
                    raise EnvironmentFault("command", "the command sandbox did not start: "
                                           + err.read(2000).decode(errors="replace").strip())
                init = fds[0]
                with self._running_lock:
                    self._running = init
                    if self._finished:
                        signal.pidfd_send_signal(init, signal.SIGKILL)
                parent.sendall(b"+")
                try:
                    status = proc.wait(timeout_s)
                except TimeoutExpired:
                    status = 124  # as `timeout` does; a command may also exit 124 itself, so only the note is proof
                    notes.insert(0, f"stopped after the {timeout_s:g} s limit")
                    self._stop_running()
                    proc.wait(5)
                # PID 1 is gone only after the kernel has ended every process of the command.
                if not select.select([init], [], [], 5)[0]:
                    raise EnvironmentFault("command", "the command's processes did not end")
                if status < 0:  # not the command's own exit: its sandbox was killed from outside
                    raise EnvironmentFault("sandbox", f"the command sandbox was killed by signal {-status}")
            except TimeoutExpired:
                raise EnvironmentFault("command", "the command sandbox did not stop") from None
            finally:
                with self._running_lock:
                    self._running = None
                if init is not None:
                    os.close(init)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            return status, self._output(out), self._output(err)

    @staticmethod
    def _output(stream) -> str:
        stream.seek(0)
        blob = stream.read(MAX_STREAM_BYTES + 1)
        text = blob[:MAX_STREAM_BYTES].decode(errors="replace")
        return text + "\n[output truncated at 64 KiB]" if len(blob) > MAX_STREAM_BYTES else text

    def _stop_running(self):
        with self._running_lock:
            if self._running is not None:
                try:
                    signal.pidfd_send_signal(self._running, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def publish(self):
        """Bring `work` on the host up to date with the file tools' copy."""
        with self._publish_lock, _faults("copy"):
            if not self._descriptors:  # closed; the numbers may belong to other files by now
                return
            try:
                now, refused = _read_tree(self._work.tools, WORK_BYTES, 2 * MAX_WORK_FILES)
                failed = _apply(self._host, _changes(now, refused, self._published), self._published)
            except TreeTooLarge:
                failed = {"/work": "too many files"}
            if failed:
                raise EnvironmentFault("copy", f"cannot update the host copy of /work: {failed}")

    def finish(self):
        """After the CLI has exited: stop a running command, refuse new ones and make the last copy."""
        with self._running_lock:
            self._finished = True
        self._stop_running()
        with self._command_lock:
            self.publish()
        if self._holder.poll() is not None:
            raise EnvironmentFault("sandbox", f"the attempt sandbox ended early with status {self._holder.returncode}")
