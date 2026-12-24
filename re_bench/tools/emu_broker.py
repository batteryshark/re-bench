"""Host-side isolated x86-32 CPU emulator broker backed by libx86emu.

Builds `emu_core` once, packs the mapped binary segments into a flat `.remg`
image, and executes candidate emulation requests in a fresh bounded subprocess
(no host filesystem or network access).
"""
from hashlib import sha256
import json
from pathlib import Path
from socketserver import StreamRequestHandler
import struct
import subprocess
from tempfile import TemporaryDirectory

from ..box import library_binds

HERE = Path(__file__).resolve().parent
CORE_SRC = HERE / "emu_core.c"
BUILD_DIR = Path("/tmp/re_bench_build")
MAX_REQ_BYTES = 262144
MAX_MEM_HEX = 262144  # up to 128 KiB of injected memory per request
MAX_STEPS = 100_000_000
MAX_READ_LEN = 262144
VALID_REGS = ("eax", "ebx", "ecx", "edx", "esi", "edi", "ebp", "esp", "eflags")

SCRATCH_BASE = 0x00900000
SCRATCH_SIZE = 0x00100000
STACK_BASE = 0x00800000
STACK_SIZE = 0x00020000
STACK_INIT = 0x0081F000
SENTINEL_RET = 0x00F00000


def ensure_binary() -> Path:
    """Compile emu_core.c against libx86emu if not already up to date."""
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    digest = sha256(CORE_SRC.read_bytes()).hexdigest()[:16]
    binary = BUILD_DIR / f"emu_core_{digest}"
    if binary.is_file():
        return binary
    tmp = BUILD_DIR / f".emu_core_{digest}.tmp"
    subprocess.run(
        ["/usr/bin/gcc", "-std=c17", "-O2", "-Wall", "-Wextra", "-Werror",
         str(CORE_SRC), "-lx86emu", "-o", str(tmp)],
        check=True,
        capture_output=True,
        text=True,
    )
    tmp.chmod(0o755)
    tmp.replace(binary)
    return binary


def pack_image(segments: list[tuple[int, bytes, int, int]]) -> bytes:
    """Pack [(base, init_bytes, mem_size, flags)] into REMG format.

    flags: bit 0 = R, bit 1 = W, bit 2 = X.
    """
    out = bytearray()
    out.extend(b"REMG")
    out.extend(struct.pack("<I", len(segments)))
    for base, data, mem_size, flags in segments:
        out.extend(struct.pack("<4I", base, len(data), mem_size, flags))
    for _, data, _, _ in segments:
        out.extend(data)
    return bytes(out)


def _u32(val) -> int:
    if isinstance(val, bool):
        raise ValueError("expected integer or hex string, not bool")
    if isinstance(val, int):
        v = val
    elif isinstance(val, str):
        v = int(val, 0)
    else:
        raise ValueError("expected integer or hex string")
    if not -(1 << 31) <= v < (1 << 32):
        raise ValueError("value out of 32-bit range")
    return v & 0xFFFFFFFF


def _compile_script(req: dict) -> str:
    """Validate a candidate JSON request and compile it to emu_core commands."""
    if not isinstance(req, dict):
        raise ValueError("request must be a JSON object")
    lines: list[str] = []

    def emit_writes(mem_list):
        total_hex = 0
        for item in mem_list:
            if not isinstance(item, dict) or "at" not in item or "hex" not in item:
                raise ValueError("each mem item needs 'at' and 'hex'")
            addr = _u32(item["at"])
            hx = item["hex"]
            if not isinstance(hx, str) or len(hx) % 2 != 0:
                raise ValueError("mem hex must be even-length hex string")
            bytes.fromhex(hx)  # validate hex
            total_hex += len(hx)
            if total_hex > MAX_MEM_HEX:
                raise ValueError("mem payload too large (max 64 KiB)")
            if hx:
                lines.append(f"MEM {addr:x} {hx}")

    def emit_regs(regs):
        if not isinstance(regs, dict):
            raise ValueError("regs must be a dict")
        for k, v in regs.items():
            name = k.lower()
            if name not in VALID_REGS:
                raise ValueError(f"unknown register: {k}")
            lines.append(f"REG {name} {_u32(v):x}")

    def emit_step(step: dict):
        if not isinstance(step, dict):
            raise ValueError("each step must be an object")
        if "mem" in step:
            emit_writes(step["mem"])
        if "regs" in step:
            emit_regs(step["regs"])
        if "stack" in step:
            vals = step["stack"]
            if not isinstance(vals, list) or len(vals) > 64:
                raise ValueError("stack must be a list of up to 64 u32 values")
            for v in reversed(vals):
                lines.append(f"STACK_PUSH {_u32(v):x}")
        lines.append("CLEAR_STOPS")
        for s in step.get("stop", []):
            lines.append(f"STOP {_u32(s):x}")
        start = _u32(step["start"])
        max_steps = int(step.get("max_steps", 200_000))
        if not 1 <= max_steps <= MAX_STEPS:
            raise ValueError(f"max_steps must be in 1..{MAX_STEPS}")
        trace = int(step.get("trace", 0))
        if not 0 <= trace <= 128:
            raise ValueError("trace must be in 0..128")
        mode = "CALL" if step.get("call", True) else "RUN"
        lines.append(f"{mode} {start:x} {max_steps} {trace}")

    # Support either a single call or a sequence of setup/init + main call
    if "mem" in req and "steps" in req:
        emit_writes(req["mem"])
    if "init" in req:
        init_steps = req["init"]
        if not isinstance(init_steps, list) or len(init_steps) > 64:
            raise ValueError("init must be a list of up to 64 calls")
        for item in init_steps:
            emit_step(item)
    if "steps" in req:
        steps = req["steps"]
        if not isinstance(steps, list) or not 1 <= len(steps) <= 64:
            raise ValueError("steps must be a list of 1..64 calls")
        for item in steps:
            emit_step(item)
    elif "start" in req:
        emit_step(req)
    else:
        raise ValueError("request must provide 'start' or 'steps'")

    reads = req.get("reads", [])
    if not isinstance(reads, list) or len(reads) > 64:
        raise ValueError("reads must be a list of up to 64 {at, n} items")
    for r in reads:
        if not isinstance(r, dict) or "at" not in r or "n" not in r:
            raise ValueError("each read item needs 'at' and 'n'")
        addr = _u32(r["at"])
        n = int(r["n"])
        if not 1 <= n <= MAX_READ_LEN:
            raise ValueError(f"read length n must be in 1..{MAX_READ_LEN}")
        lines.append(f"READ {addr:x} {n}")

    return "\n".join(lines) + "\n"


class Emulator:
    """Runs isolated x86-32 emulation against a fixed mapped binary image."""

    def __init__(self, image_bytes: bytes, *, cpu_seconds: int = 10):
        self.binary = ensure_binary()
        self.image_bytes = image_bytes
        self.image_sha256 = sha256(image_bytes).hexdigest()
        self.cpu_seconds = cpu_seconds
        self._dir = TemporaryDirectory(prefix="re_bench_emu_")
        self.image_path = Path(self._dir.name) / "image.remg"
        self.image_path.write_bytes(image_bytes)
        self.image_path.chmod(0o444)

    def close(self):
        self._dir.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def execute(self, req: dict) -> dict:
        if not isinstance(req, dict):
            return {"error": "request must be a JSON object"}
        if req.get("op") == "info":
            return {
                "arch": "x86-32",
                "mode": "flat32",
                "image_sha256": self.image_sha256,
                "stack": [hex(STACK_BASE), STACK_SIZE, hex(STACK_INIT)],
                "scratch": [hex(SCRATCH_BASE), SCRATCH_SIZE],
                "sentinel_ret": hex(SENTINEL_RET),
                "max_steps": MAX_STEPS,
                "max_read_bytes": MAX_READ_LEN,
            }
        try:
            script = _compile_script(req)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            return {"error": str(exc)}

        cmd = [
            "/usr/bin/prlimit", "--core=0", f"--cpu={self.cpu_seconds}",
            "--as=536870912", "--nofile=32", "--fsize=1048576",
            "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
            "--new-session", "--die-with-parent", "--cap-drop", "ALL", "--clearenv",
            *library_binds(),
            "--ro-bind", str(self.binary), "/emu_core",
            "--ro-bind", str(self.image_path), "/image.remg",
            "--remount-ro", "/",
            "/emu_core", "/image.remg",
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=script.encode(),
                capture_output=True,
                timeout=self.cpu_seconds + 2,
                env={"PATH": "/usr/bin"},
            )
        except subprocess.TimeoutExpired:
            return {"error": "emulation timed out"}
        if proc.returncode != 0:
            err = proc.stderr.decode(errors="replace").strip()[:300]
            # The interpreter reports candidate faults in JSON with a successful exit.
            raise RuntimeError(f"emu_core exited {proc.returncode}: {err}")
        try:
            return json.loads(proc.stdout.decode())
        except ValueError as exc:
            raise RuntimeError(f"malformed emu_core output: {exc}") from exc


class EmuHandler(StreamRequestHandler):
    """Unix socket handler for `/emu.sock`."""

    def handle(self):
        session = self.server.session
        self.request.settimeout(20)
        try:
            raw = self.rfile.readline(MAX_REQ_BYTES + 2)
        except OSError:
            return
        if not raw.endswith(b"\n") or len(raw) > MAX_REQ_BYTES + 1:
            reply = {"error": f"request must be one JSON line <= {MAX_REQ_BYTES} bytes"}
        else:
            try:
                req = json.loads(raw.decode())
            except (ValueError, RecursionError) as exc:
                reply = {"error": f"invalid JSON: {exc}"}
            else:
                if isinstance(req, dict):
                    reply = session.emulator.execute(req)
                    session.record_emu(req, reply)
                else:
                    reply = {"error": "request must be a JSON object"}
        try:
            self.wfile.write((json.dumps(reply, separators=(",", ":")) + "\n").encode())
        except OSError:
            pass
