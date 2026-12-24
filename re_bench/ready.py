"""Offline preflight. Only a throwaway task and a fixed script enter this session."""
from contextlib import ExitStack
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import platform
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread

from . import sandbox
from .le import Object
from .server import ModelServer, ServerConfig
from .tasks.base import TaskSpec
from .tools.emu_broker import Emulator, pack_image
from .tools.ida_runtime import open_objdump_worker
from .tools.preview import encode_png


def _stat(path: Path):
    info = path.stat()
    return [info.st_ino, info.st_size, info.st_mtime_ns]


def _promised_files(brokers):
    files = [Path("/usr/bin", name) for name in ("python3", "gcc", "as", "ld", "objdump")]
    files.extend((Path("/usr/include/stdio.h"), Path("/usr/include/math.h")))
    for lib in ("libc.a", "libm.a"):
        path = subprocess.check_output(["/usr/bin/gcc", f"-print-file-name={lib}"],
                                       text=True, timeout=5, env={"PATH": "/usr/bin"}).strip()
        if path == lib:
            raise RuntimeError(f"static compiler library missing: {lib}")
        files.append(Path(path).resolve())
    stamps = {str(p): _stat(p) for p in files}
    # Record relative client names, so metadata doesn't reveal the checkout location.
    for name in ("bash_shim", "preview.py", *(f"{b}_client.py" for b in sorted(brokers))):
        stamps[name] = _stat(sandbox.TOOLS_DIR / name)
    return stamps


def tools_changed(environment):
    try:
        return any(_stat(sandbox.TOOLS_DIR / path) != previous for path, previous in environment["files"].items())
    except OSError:
        return True


def _facts(task, versions, timeout):
    mib = 1 << 20
    sample = "\n- /sample is read-only and available to shell commands." if task.visible_sample else ""
    return f"""## Environment
- Private Linux sandbox, no network. Files persist between commands for this attempt.
- /work ({sandbox.WORK_BYTES // mib} MiB) holds work and submissions. /tmp ({sandbox.TMP_BYTES // mib} MiB) and /tmp/opencode ({sandbox.SCRATCH_BYTES // mib} MiB separately) are scratch.{sample}
- File tools can use /work and /tmp/opencode. Files are copied before and after each shell command (up to {sandbox.MAX_WORK_FILES} entries per tree). Links, special files, names starting with a dot and agent configuration names such as AGENTS.md are excluded from copies. [gym] messages report environment limits and faults.
- Each command starts a fresh bash process in /work. You can set workdir to an existing directory in /work or /tmp/opencode. OpenCode refuses workdir=/tmp. Shell variables, cd and processes do not carry over.
- Shell commands run one at a time. File tools can still run during a background command. If both change the same file, the file tool's version wins. The shell change is lost and [gym] reports a warning.
- Per command: {timeout:g} s wall time, 60 s CPU, {sandbox.ADDRESS_SPACE_BYTES // mib} MiB address space (no AddressSanitizer), {sandbox.MAX_FILE_BYTES // mib} MiB per file, {sandbox.MAX_STREAM_BYTES // 1024} KiB shown per output stream.
- /tools is on PATH and PYTHONPATH. Provided: Python {versions['python']} standard library, gcc {versions['gcc']}, GNU objdump {versions['objdump']}."""


PROGRAM = bytes.fromhex("8d444005c3")  # lea eax,[eax+eax*2+5]; ret
PIXELS = bytes(range(12))
BUILD = r"""set -e
test "$(pwd)" = /work
test -d /tmp/opencode
for path in /model.sock /shell.sock /home/test/.config/opencode/opencode.json /work/.git /gym/ipc; do
    test ! -e "$path" || { echo "private path visible: $path"; exit 1; }
done
diff <(printf test) <(printf test)
cat > hello.c <<'C'
#include <stdio.h>
#include <math.h>
int main(void) { volatile double x=4; return sqrt(x)!=2 || puts("compiled")<0; }
C
gcc -std=c17 -pedantic-errors -O2 -static -no-pie hello.c -lm
./a.out
cp a.out /tmp/check
/tmp/check
mkdir sub
touch sub/AGENTS.md
ln -s /sample link
python3 - <<'PY'
from pathlib import Path
import platform, subprocess, json, struct
assert Path('/sample').read_bytes() == b'probe'
print('versions:', json.dumps(dict(
    python=platform.python_version(),
    gcc=subprocess.check_output(['gcc','-dumpfullversion'],text=True).strip(),
    objdump=subprocess.check_output(['objdump','--version'],text=True).splitlines()[0].split()[-1])))
Path('pixels').write_bytes(struct.pack('<II',2,2)+bytes(range(12)))
Path('/tmp/opencode/shell.txt').write_text('scratch from shell')
PY
preview.py pixels sub/preview.png
"""
STATIC = """
from ida import read
assert read('map')['entry'] == '0x10000', 'static map'
assert read('sample', at='0', n=5) == b'probe'.hex(), 'sample'
lines = read('code', at='0x10000', n=2)['lines']
assert [(a, op.split()[0]) for a, op in lines] == [('0x10000','lea'), ('0x10004','ret')], 'objdump known answer'
"""
EMULATION = """
from emu import info, run, request
assert 'error' in request([]), 'malformed emulator input'
assert info()['arch'] == 'x86-32', 'emulator info'
for x, expected in [(7,26), (100,305)]:
    r = run(0x10000, regs={'eax':x})
    assert r.get('stop') == 'returned' and r['regs']['eax'] == expected, 'emulator known answer'
"""
PERSIST = """set -e
test "$(pwd)" = /work/sub
test "$(../a.out)" = compiled
test "$(/tmp/check)" = compiled
test "$(cat '../my notes.md')" = work
test "$(cat /tmp/opencode/file.txt)" = scratch
printf 'files persisted'
"""


def _script(tools, brokers):
    """One call at a time so both directions of the file exchange are observable."""
    if "patch" in tools:
        yield "patch", {"patchText": "*** Begin Patch\n*** Add File: /work/my notes.md\n+work\n"
                                     "*** Add File: /tmp/opencode/file.txt\n+scratch\n*** End Patch"}
    else:
        yield "write", {"path": "/work/my notes.md", "content": "work\n"}
        yield "write", {"path": "/tmp/opencode/file.txt", "content": "before\n"}
        yield "edit", {"path": "/tmp/opencode/file.txt", "oldString": "before", "newString": "scratch"}
    tests = (STATIC if "ida" in brokers else "") + (EMULATION if "emu" in brokers else "")
    yield "shell", {"command": BUILD + "python3 - <<'PY'\n" + tests + "\nPY"}
    yield "shell", {"command": PERSIST, "workdir": "/work/sub"}
    yield "shell", {"command": 'test "$(pwd)" = /tmp/opencode && echo "files persisted"', "workdir": "/tmp/opencode"}
    yield "read", {"path": "/work"}
    yield "read", {"path": "/tmp/opencode/shell.txt"}
    yield "read", {"path": "/work/sub/preview.png"}


class _Responder(BaseHTTPRequestHandler):
    """A local OpenAI-compatible fixture. No inbound requests reach a real model."""

    def log_message(self, *_):
        pass

    def do_POST(self):
        self.connection.settimeout(5)
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/input_tokens"):
            self.send_response(404)
            self.end_headers()
            return
        if self.server.script is None:
            tools = {item["function"]["name"] for item in request["tools"]}
            self.server.script = _script(tools, self.server.brokers)
        action = next(self.server.script, None)
        if action:
            name, args = action
            self.server.actions += 1
            delta = {"tool_calls": [{"id": f"probe_{self.server.actions}", "index": 0, "type": "function",
                                     "function": {"name": name, "arguments": json.dumps(args)}}]}
        else:
            delta = {"content": "Done."}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for data, finish in (({"role": "assistant", **delta}, None), ({}, "tool_calls" if action else "stop")):
            packet = {"choices": [{"index": 0, "delta": data, "finish_reason": finish}]}
            self.wfile.write(b"data: " + json.dumps(packet).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


def _verify(session, actions, result):
    if result["status"] != "complete":
        raise RuntimeError(result["error"] or "OpenCode did not finish its offline test")
    events = [json.loads(line) for line in (session.run_dir / "events.jsonl").read_text().splitlines()]
    tools = [e["data"] for e in events if e["kind"] == "tool_result"]
    if not tools or len(tools) != actions:
        raise RuntimeError("OpenCode did not return all scripted tool results")
    exits = iter(e["data"]["status"] for e in events if e["kind"] == "shell_end")
    versions = None
    for tool in tools:
        name, output = tool["tool"], tool["output"]
        if tool["status"] != "completed":
            raise RuntimeError(f"OpenCode {name} failed: {output[:350]}")
        if name == "read" and tool["input"]["path"] == "/work" and "my notes.md" not in output:
            raise RuntimeError("OpenCode could not list the files in /work")
        if name == "shell":
            status = next(exits, None)
            if status != 0:
                step = "build with grader flags and check tools" if versions is None else "workdir and file persistence"
                raise RuntimeError(f"{step}: exit {status}\n{output[-600:]}")
            if versions is None:
                if "[gym]" not in output or "AGENTS.md" not in output or "link" not in output:
                    raise RuntimeError("missing refusal for reserved name or link")
                versions = json.loads(output.split("versions: ", 1)[-1].splitlines()[0])
            elif "files persisted" not in output:
                raise RuntimeError("could not confirm workdir and file persistence")
    if not versions or "scratch from shell" not in tools[-2]["output"]:
        raise RuntimeError("shell to file-tool exchange failed for /tmp/opencode")
    if sha256(encode_png(PIXELS, 2, 2)).hexdigest() not in session.seen_previews:
        raise RuntimeError("preview.py image did not reach the model request")
    if set(result["work_files"]) & {"link", "sub/AGENTS.md"}:
        raise RuntimeError("reserved name or link crossed the shell boundary")
    return versions


def check(task, harness, native_id, context, timeout):
    from .runner import Session

    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise RuntimeError("run the workbench on Linux x86-64 (or inside a Linux x86-64 VM)")
    version = harness.version()
    if version not in harness.tested_versions:
        raise RuntimeError(f"untested {harness.name} {version}; verified versions: {', '.join(harness.tested_versions)}")
    brokers = task.kind.brokers
    files = _promised_files(brokers)
    obj = Object(len(PROGRAM), 0x10000, 0x2005, 1, 1, bytearray(PROGRAM))
    image = pack_image([(obj.base, PROGRAM, obj.size, 5)])
    probe = TaskSpec("probe", "Offline test", b"probe", "", image, "Check the environment.",
                     None, lambda: {}, kind=task.kind)
    with ExitStack() as stack:
        root = Path(stack.enter_context(TemporaryDirectory(prefix="re_bench_check_")))
        ask = emulator = None
        if "ida" in brokers:
            ask = stack.enter_context(open_objdump_worker(b"", [obj], obj.base, {}, probe.visible_sample))
        if "emu" in brokers:
            try:
                emulator = stack.enter_context(Emulator(image))
            except subprocess.CalledProcessError as exc:
                raise RuntimeError(f"building emulator (libx86emu): {exc.stderr[:350]}") from exc
        fixture = stack.enter_context(HTTPServer(("127.0.0.1", 0), _Responder))
        fixture.brokers, fixture.script, fixture.actions = brokers, None, 0
        Thread(target=fixture.serve_forever, args=(0.05,), daemon=True).start()
        stack.callback(fixture.shutdown)
        cfg = ServerConfig(server_url=f"http://127.0.0.1:{fixture.server_port}", ctx_size=context, monitor_gpu=False)
        session = Session(run_dir=root, run_id="probe", task=probe, harness=harness, server=ModelServer(cfg, root),
                          native_model_id=native_id, ida_ask=ask, ida_layout=ask({"op": "map"}) if ask else None,
                          emulator=emulator, doctor=True, shell_timeout_s=timeout, max_calls=12)
        result = session.run()
        versions = _verify(session, fixture.actions, result)
    return {"harness_version": version, "versions": versions, "files": files, "text": _facts(task, versions, timeout)}
