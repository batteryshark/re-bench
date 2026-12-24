#!/usr/bin/env python3
"""Write private/decoder.json from the built EXE and its linker map: abi.py"""
from hashlib import sha256
import json
from pathlib import Path
import re
import struct

ROOT = Path(__file__).resolve().parent.parent
exe = (ROOT / "dist/SNAKE.EXE").read_bytes()
le = struct.unpack_from("<I", exe, 60)[0]
if exe[le:le + 4] != b"LE\0\0":
    raise SystemExit("not an LE executable")


def word(offset):
    return struct.unpack_from("<I", exe, le + offset)[0]


objects = []
for i in range(word(68)):
    size, base, flags = struct.unpack_from("<3I", exe, le + word(64) + 24 * i)
    objects.append({"base": base, "size": size, "flags": flags})


def linear(name):
    """Map lines look like '0001:00000010+  snr_decode_'; 0001 is the LE object."""
    found = re.findall(rf"^(\d{{4}}):([0-9a-f]{{8}})\S*\s+{re.escape(name)}\s*$",
                       (ROOT / "private/SNAKE.MAP").read_text(), re.M)
    if len(set(found)) != 1:
        raise SystemExit(f"{name}: {len(set(found))} map entries")
    obj, offset = found[0]
    return objects[int(obj) - 1]["base"] + int(offset, 16)


info = {
    "exe_sha256": sha256(exe).hexdigest(),
    "le_offset": le,
    "objects": objects,
    "decoder": {
        "entry": linear("snr_decode_"),
        "convention": "Watcom register, near return, no stack arguments",
        "eax": "file bytes", "edx": "file size",
        "ebx": "output buffer", "ecx": "output buffer size, at least 8 + 3*width*height",
        "returns": "eax = 8 + 3*width*height, or 0 on error",
        "output": "u32le width, u32le height, RGB8 top-down",
        "preserves": "esi edi ebp; eax ebx ecx edx are clobbered",
        "stack_bytes": 256,
        "segments": "flat ds = es = ss, direction flag clear",
        "bss": "the EXE's data object at its full in-memory size, writable; no other setup",
    },
    "files": {p.name: sha256(p.read_bytes()).hexdigest() for p in sorted((ROOT / "dist").glob("*.SNR"))},
}
(ROOT / "private/decoder.json").write_text(json.dumps(info, indent=2) + "\n")
print(f"entry {info['decoder']['entry']:#x}")
