#!/usr/bin/env python3
"""Run the decoder inside dist/SNAKE.EXE under libx86emu and check it: check.py [PNG_DIR]

1. Every dist/*.SNR: the EXE's output equals src/snr.c compiled by the host compiler.
2. The unused chroma table: it is built in memory, differs from the one in use, and
   changing it in the EXE changes no output; fixing the bug in source changes output.
3. Malformed files return 0. Stack depth is reported.
Needs gcc and libx86emu (uses re_bench/tools/emu_core.c)."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import zlib

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT.parent.parent / "re_bench/tools/emu_core.c"
FILE, OUT, ROOM = 0x900000, 0x920000, 8 + 65536 * 3
STACK, TOP = 0x800000, 0x81F000

HOST = r"""
#include <stdio.h>
#include "SNR_C"
static uint8_t in[65536]; static union { struct picture p; uint8_t b[8+65536*3]; } out;
int main(void) { uint32_t n = fread(in,1,sizeof in,stdin); n = snr_decode(in,n,&out.p,sizeof out);
  return !n || fwrite(out.b,1,n,stdout) != n; }
"""


def load(raw):
    """Relocated LE objects as [base, bytes, memory size, flags], plus fixup counts."""
    le = struct.unpack_from("<I", raw, 60)[0]
    def w(at): return struct.unpack_from("<I", raw, le + at)[0]
    page, objs, kinds = w(40), [], Counter()
    for i in range(w(68)):
        size, base, flags, first, pages, _ = struct.unpack_from("<6I", raw, le + w(64) + 24 * i)
        data = bytearray()
        for p in range(first, first + pages):
            at = w(128) + (p - 1) * page
            data += raw[at:at + (w(44) if p == w(20) else page)]
        objs.append([base, data[:size], size, flags, first, pages])
    recs = le + w(108)
    for base, data, _, _, first, pages in objs:
        for n in range(pages):
            p, end = struct.unpack_from("<2I", raw, le + w(104) + 4 * (first + n - 1))
            while p < end:
                kind, flags, src, obj = struct.unpack_from("<BBhB", raw, recs + p)
                wide = flags & 0x10
                if kind != 7 or flags & ~0x10:
                    raise SystemExit(f"unexpected fixup {kind:#x}/{flags:#x}")
                off = struct.unpack_from("<I" if wide else "<H", raw, recs + p + 5)[0]
                p += 9 if wide else 7
                kinds[(kind, flags)] += 1
                patch = struct.pack("<I", objs[obj - 1][0] + off)
                at = n * page + src       # negative or overhanging at a page edge
                for k in range(4):
                    if 0 <= at + k < len(data):
                        data[at + k] = patch[k]
    return [o[:4] for o in objs], kinds


class Machine:
    def __init__(self, tmp, objects, entry):
        self.exe, self.img, self.objects, self.entry = tmp / "emu", tmp / "image", objects, entry
        subprocess.run(["gcc", "-O2", "-o", self.exe, CORE, "-lx86emu"], check=True)

    def decode(self, data, objects=None, reads=()):
        objects = objects or self.objects
        self.img.write_bytes(b"REMG" + struct.pack("<I", len(objects)) + b"".join(
            struct.pack("<4I", b, len(d), n, f & 7) for b, d, n, f in objects) + b"".join(o[1] for o in objects))
        want = 8 + 192 * int.from_bytes(data[4:6], "little") * int.from_bytes(data[6:8], "little")
        want = min(want, ROOM)
        cmds = [f"MEM {STACK:x} {'a5' * (TOP - STACK)}", f"MEM {FILE:x} {data.hex() or '00'}",
                f"REG eax {FILE:x}", f"REG edx {len(data):x}", f"REG ebx {OUT:x}", f"REG ecx {ROOM:x}",
                "REG esi 11111111", "REG edi 22222222", "REG ebp 33333333",
                f"CALL {self.entry:x} 100000000 0", f"READ {OUT:x} {want}", f"READ {STACK:x} {TOP - STACK}"]
        cmds += [f"READ {a:x} {n}" for a, n in reads]
        r = json.loads(subprocess.run([self.exe, self.img], input="\n".join(cmds) + "\n",
                                      text=True, capture_output=True, check=True).stdout)
        if r["stop"] != "returned":
            raise SystemExit(f"emulator stopped: {r['stop']} at {r['eip']}")
        g = r["regs"]
        assert (g["esi"], g["edi"], g["ebp"], g["esp"]) == (0x11111111, 0x22222222, 0x33333333, TOP)
        mem = [bytes.fromhex(v) for v in r["reads"].values()]
        depth = len(mem[1].lstrip(b"\xa5"))
        return mem[0][:g["eax"]] if g["eax"] else b"", r["steps"], depth, mem[2:]


def host(tmp, name, source):
    (tmp / f"{name}.c").write_text(HOST.replace("SNR_C", str(source)))
    subprocess.run(["gcc", "-std=c17", "-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    f"-I{ROOT}/src", "-o", tmp / name, tmp / f"{name}.c"], check=True)
    return lambda data: subprocess.run([tmp / name], input=data, capture_output=True).stdout


def png(path, out):
    w, h = struct.unpack_from("<2I", out)
    rows = b"".join(b"\0" + out[8 + y * w * 3:8 + (y + 1) * w * 3] for y in range(h))
    def chunk(k, d): return struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">2I5B", w, h, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def tables(name):
    text = (ROOT / "src/snrtab.h").read_text().split(f" {name}[64] = {{")[1].split("}")[0]
    return [int(x) for x in text.replace("\n", " ").split(",") if x.strip()]


def main():
    info = json.loads((ROOT / "private/decoder.json").read_text())
    raw = (ROOT / "dist/SNAKE.EXE").read_bytes()
    assert sha256(raw).hexdigest() == info["exe_sha256"]
    objects, kinds = load(raw)
    print("objects", [(hex(b), len(d), n, hex(f)) for b, d, n, f in objects], "fixups", dict(kinds))
    base_y, base_c = tables("base_y"), tables("base_c")
    with tempfile.TemporaryDirectory(dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None) as t:
        tmp = Path(t)
        emu = Machine(tmp, objects, info["decoder"]["entry"])
        native = host(tmp, "native", ROOT / "src/snr.c")
        fixed_c = (ROOT / "src/snr.c").read_text().replace("*step = dequant[0];", "*step = dequant[cls];")
        (tmp / "fixed_snr.c").write_text(fixed_c)
        fixed = host(tmp, "fixed", tmp / "fixed_snr.c")

        def patched(table):
            """The same program with one 64-byte matrix changed."""
            image = [[b, bytearray(d), n, f] for b, d, n, f in objects]
            hits = [(o, o[1].find(bytes(table))) for o in image if bytes(table) in o[1]]
            assert len(hits) == 1 and hits[0][0][1].count(bytes(table)) == 1
            o, at = hits[0]
            o[1][at:at + 64] = bytes(255 - x for x in table)
            return image

        no_c, no_y = patched(base_c), patched(base_y)
        dbase, _, dsize, _ = objects[-1]
        whole = [(dbase + i, min(262144, dsize - i)) for i in range(0, dsize, 262144)]
        deepest, expected = 0, {}
        for path in sorted((ROOT / "dist").glob("*.SNR")):
            data = path.read_bytes()
            out, steps, depth, mem = emu.decode(data, reads=whole)
            deepest = max(deepest, depth)
            assert out and out == native(data), path.name
            q = data[9]
            memory = b"".join(mem)
            step = [struct.pack("<64i", *[max(1, (b * 64 + q // 2) // q) for b in m]) for m in (base_y, base_c)]
            assert step[0] != step[1] and all(memory.count(s) == 1 for s in step), "tables not both built"
            assert emu.decode(data, no_c)[0] == out, "chroma matrix is read"
            assert emu.decode(data, no_y)[0] != out
            other = fixed(data)
            wrong = sum(out[i:i+3] != other[i:i+3] for i in range(8, len(out), 3))
            assert wrong, "fixture cannot see the bug"
            w, h = struct.unpack_from("<2I", out)
            expected[path.name] = sha256(out).hexdigest()
            print(f"{path.name:11} {w}x{h} q{q} {len(data)} bytes, {steps} steps, exact; "
                  f"with the bug fixed {100 * wrong / (w * h):.1f}% of pixels differ")
            if len(sys.argv) > 1:
                png(Path(sys.argv[1]) / f"{path.stem}.png", out)
        good = (ROOT / "dist/BLOCKS.SNR").read_bytes()
        bad = [b"", good[:15], good[:-1], b"X" + good[1:], good[:9] + b"\0" + good[10:],
               good[:4] + b"\0\1\0\1" + good[8:],                              # 256x256 blocks
               good[:12] + struct.pack("<I", 8) + good[16:24],                 # truncated stream
               good[:12] + struct.pack("<I", 400) + b"\xff" * 400]
        for data in bad:
            assert emu.decode(data)[0] == b"" == native(data), data[:16]
        print(f"{len(bad)} malformed files rejected; deepest stack use {deepest} bytes")
        assert deepest <= info["decoder"]["stack_bytes"]
        (ROOT / "private/expected.json").write_text(json.dumps(expected, indent=2) + "\n")


main()
