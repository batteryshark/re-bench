"""Static analysis workers. Snake always uses GNU objdump.

The optional IDALib backend requires a separate worker supplied only in the
development checkout. Both use the same JSON protocol: map, refs, text,
find, code, bytes, sample.
"""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import select
import subprocess
from tempfile import TemporaryDirectory

from ..box import BASE, TMP

HERE = Path(__file__).resolve().parent
WORKER = HERE / "ida_worker.py"  # IDALib only; omitted from the Snake release.


def _find_ida_runtime() -> tuple[Path, Path] | None:
    """Locate an unpacked IDALib 9.4 runtime and its matching Python 3.13 directory."""
    env_ida = os.environ.get("RE_BENCH_IDA_RUNTIME")
    env_py = os.environ.get("RE_BENCH_IDA_PYTHON")
    if env_ida and env_py:
        ida_dir, py_dir = Path(env_ida), Path(env_py)
        if ida_dir.is_dir() and (py_dir / "bin/python3.13").is_file():
            return ida_dir, py_dir
    return None


@contextmanager
def open_objdump_worker(image: bytes, objects: list, entry: int, reloc: dict, sample: bytes):
    """Portable zero-license x86-32 static backend using GNU `objdump` + relocation map."""
    regions = [(o.base, bytes(o.data), 32 if o.flags & 0x2000 else 16) for o in objects]
    segments = [(o.base, len(o.data), o.size, 32 if o.flags & 0x2000 else 16) for o in objects]
    refs: dict[int, list[str]] = {}
    for at, target in reloc.items():
        refs.setdefault(target, []).append(hex(int(at)))
    layout = {
        "entry": hex(entry),
        "objects": [[hex(b), init_sz, mem_sz, bits] for b, init_sz, mem_sz, bits in segments],
        "executable": [hex(o.base) for o in objects if o.flags & 4],
        "sample_size": len(sample),
        "backend": "objdump",
    }

    with TemporaryDirectory(dir=TMP) as wd:
        slice_path = Path(wd) / "slice.bin"

        def disasm(addr: int, n: int) -> dict:
            reg = next(((b, d, bits) for b, d, bits in regions if b <= addr < b + len(d)), None)
            if reg is None:
                return {"error": "address outside initialized bytes"}
            base, data, bits = reg
            off = addr - base
            window = min(len(data) - off, min(n, 96) * 15 + 32)
            slice_path.write_bytes(data[off:off + window])
            arch = "i386" if bits == 32 else "i8086"
            proc = subprocess.run(
                [
                    "/usr/bin/objdump", "-D", "-z", "-b", "binary",
                    "-m", arch, "-M", "intel",
                    f"--adjust-vma={hex(addr)}",
                    str(slice_path),
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode:
                err = proc.stderr.decode(errors="replace") if isinstance(proc.stderr, bytes) else proc.stderr
                raise RuntimeError(f"objdump exited {proc.returncode}: {err.strip()[:300]}")
            lines = []
            last_end = addr
            for raw in proc.stdout.splitlines():
                parts = raw.split("\t")
                if len(parts) < 2:
                    continue
                addr_col = parts[0].strip()
                if not addr_col.endswith(":"):
                    continue
                try:
                    ea = int(addr_col[:-1], 16)
                except ValueError:
                    continue
                if ea < addr:
                    continue
                insn_bytes = len(parts[1].strip().split())
                mnemonic = " ".join(parts[2].split())[:150] if len(parts) >= 3 else ""
                if not mnemonic:
                    # Continuation bytes of a >7-byte instruction
                    if lines:
                        last_end = max(last_end, ea + insn_bytes)
                    continue
                if len(lines) < n:
                    lines.append([hex(ea), mnemonic])
                    last_end = ea + max(1, insn_bytes)
                else:
                    last_end = ea
                    break
            return {"function": None, "lines": lines, "next": hex(last_end)}

        def ask(q: dict):
            try:
                op = q["op"]
                if op == "map":
                    return layout
                if op in ("text", "find"):
                    s = q["value"]
                    if not isinstance(s, str) or not 1 <= len(s) <= 128:
                        return {"error": "invalid value"}
                    pat = s.encode("ascii").lower() if op == "text" else bytes.fromhex(s)
                    if not pat:
                        return {"error": "empty pattern"}
                    hits = []
                    for base, data, _ in regions:
                        hay = data.lower() if op == "text" else data
                        for hit in re.finditer(re.escape(pat), hay):
                            hits.append(hex(base + hit.start()))
                            if len(hits) == 32:
                                return hits
                    return hits
                addr = int(q["at"], 0)
                n = q.get("n", 32)
                if type(n) is not int or not 1 <= n <= 512:
                    return {"error": "invalid n"}
                if op == "sample":
                    if not 0 <= addr < len(sample):
                        return {"error": "offset outside sample"}
                    return sample[addr:addr + n].hex()
                if op == "refs":
                    if not any(b <= addr < b + sz for b, _, sz, _ in segments):
                        return {"error": "address outside mapped memory"}
                    return {"ida": [], "operands": refs.get(addr, [])[:64]}
                reg = next(((b, d) for b, d, _ in regions if b <= addr < b + len(d)), None)
                if reg is None:
                    return {"error": "address outside initialized bytes"}
                if op == "bytes":
                    base, data = reg
                    off = addr - base
                    return data[off:off + n].hex()
                if op == "code":
                    return disasm(addr, min(n, 96))
                return {"error": f"unsupported op: {op}"}
            except (ValueError, KeyError, TypeError) as exc:
                return {"error": str(exc)}

        yield ask


@contextmanager
def open_idalib_worker(image: bytes, objects: list, entry: int, reloc: dict, sample: bytes,
                       ida_dir: Path, py_dir: Path):
    """Run IDALib 9.4 inside a disposable bwrap namespace."""
    with TemporaryDirectory(dir=TMP) as wd:
        stage = Path(wd)
        (stage / "image").write_bytes(image)
        (stage / "sample").write_bytes(sample)
        segments = [(o.base, len(o.data), o.size, 32 if o.flags & 0x2000 else 16) for o in objects]
        hashes = [sha256(o.data).hexdigest() for o in objects]
        (stage / "map").write_text(json.dumps([segments, reloc, entry, hashes]))
        cmd = [
            "prlimit", "--core=0", "--cpu=100", "--fsize=268435456", *BASE,
            "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/lib", "/lib64", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/bin", "/bin",
            "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--tmpfs", "/work", "--tmpfs", "/state",
            "--chdir", "/work",
            "--ro-bind", str(ida_dir), "/ida",
            "--ro-bind", str(py_dir), "/py",
            "--ro-bind", str(stage / "image"), "/work/image",
            "--ro-bind", str(stage / "map"), "/map",
            "--ro-bind", str(stage / "sample"), "/sample",
            "--ro-bind", str(WORKER), "/worker.py",
        ]
        lic_dir = ida_dir / "license"
        if lic_dir.is_dir():
            for path in lic_dir.iterdir():
                if path.is_file() and path.suffix != ".reg":
                    cmd.extend(["--ro-bind", str(path), "/state/" + path.name])
        for key, value in dict(
            PATH="/py/bin:/usr/bin", HOME="/tmp", LC_ALL="C.UTF-8",
            LD_LIBRARY_PATH="/py/lib", IDADIR="/ida", IDAUSR="/state",
        ).items():
            cmd.extend(["--setenv", key, value])
        cmd += ["/py/bin/python3.13", "-IB", "/worker.py"]

        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            def read_reply(timeout: float):
                if not select.select([proc.stdout], [], [], timeout)[0]:
                    raise RuntimeError("IDA worker timeout")
                response = proc.stdout.readline((1 << 20) + 1)
                if not response.endswith(b"\n"):
                    raise RuntimeError("IDA worker stopped or exceeded output limit")
                return json.loads(response)

            def ask(request: dict):
                data = json.dumps(request).encode()
                if len(data) > 512 or type(request) is not dict:
                    return {"error": "expected one small JSON object"}
                proc.stdin.write(data + b"\n")
                proc.stdin.flush()
                return read_reply(5)

            try:
                status = read_reply(75)
                if not status.get("version", "").startswith("9.4"):
                    raise RuntimeError(f"unexpected IDA version: {status}")
                yield ask
                proc.stdin.close()
                proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()


@contextmanager
def open_static_worker(image: bytes, objects: list, entry: int, reloc: dict, sample: bytes,
                       backend: str = "auto"):
    """Open IDALib 9.4 if configured, else GNU objdump."""
    backend = os.environ.get("RE_BENCH_STATIC_BACKEND", backend)
    if backend in ("auto", "ida"):
        found = _find_ida_runtime()
        if found is not None:
            with open_idalib_worker(image, objects, entry, reloc, sample, *found) as ask:
                yield ask
            return
        if backend == "ida":
            raise RuntimeError("IDALib requested but RE_BENCH_IDA_RUNTIME / RE_BENCH_IDA_PYTHON not set")
    with open_objdump_worker(image, objects, entry, reloc, sample) as ask:
        yield ask
