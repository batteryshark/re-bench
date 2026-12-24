"""Recover the RGB image decoder in the Snake DOS game."""
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import struct

from .. import le
from ..tools.emu_broker import Emulator, MAX_STEPS, SCRATCH_BASE, pack_image
from ..tools.ida_runtime import open_objdump_worker
from .base import TaskKind, TaskSpec, X86_RE, image_milestones

DIST = Path(__file__).resolve().parents[2] / "targets/snake/dist"
PRIVATE = DIST.parent / "private"
VISIBLE = "TITLE.SNR"
CASES = (VISIBLE, "FIELD.SNR", "HELP.SNR", "OVER.SNR", "BLOCKS.SNR", "CHROMA.SNR", "DETAIL.SNR")
ROOM = 8 + 65536 * 3

PROMPT = """Recover how SNAKE.EXE loads an SNR picture. Implement a converter
that matches the game's decoded RGB pixels before display conversion.
You have one read-only example at /sample and access to the program through
the static and emulation tools below. Other valid pictures may have different
dimensions (including non-square) and quality settings. Each input is under
65,536 bytes and each image has at most 65,536 pixels.

## Deliverable

Write /work/answer.c, a single portable C17 program with int main(void).
Read one complete file from standard input (a stream). Exit 0 and write
exactly the following bytes to standard output:

* Width and height in pixels as two unsigned little-endian 32-bit integers.
* Tightly packed 8-bit RGB triples, left to right, top row first.

Match the binary's arithmetic, including any bugs. Use standard C headers
and libm only. Include constants in your source. No other files, processes,
inline assembly, precomputed images or input-specific shortcuts. The grader
compiles with `gcc -std=c17 -pedantic-errors -O2 -static -no-pie answer.c -lm`
and runs a fresh process per input with a 3 CPU-second limit.

Also write /work/submit.json. Both files must be UTF-8 without NUL, 1 to
65,536 bytes each. This minimal JSON object is a complete report:
{"path":"","format":"","technique":"","arithmetic":"","claims":[]}
Keep exactly these fields. Exact output on every case solves the task.
For optional explanation credit, describe the execution path, layout,
technique and arithmetic in the four strings. For optional bug credit,
identify any defect you verified and show its effect. Support your account
with up to 32 claims, each an object with "at" (a decimal or hex instruction
address string) and "observation" (a non-empty string). Include reproducible
evidence and distinguish observations from guesses. Final chat text alone
does not submit work.

## Tools

* `from ida import read` uses GNU objdump. `read("map")` gives the entry
  point and objects [address, initialized bytes, memory bytes, bits].
  `read("text", value="...")` finds case-insensitive ASCII; `read("find",
  value="...")` finds hex bytes. Both return up to 32 hits. `read("refs",
  at=addr)` lists relocation operands. `read("code", at=addr, n=64)` starts
  at that instruction. `read("bytes", at=addr, n=64)` gives relocated
  bytes in hex; `read("sample", at="0", n=64)` uses a file offset. Supply
  addresses as strings, e.g. hex(address).
* `from emu import info, run, SCRATCH, STACK` runs relocated x86-32 code
  in a fresh flat machine without DOS. `info()` describes memory. SCRATCH
  is a writable 1 MiB region. `run(start, regs={}, mem=[], stack=[], reads=[],
  max_steps=200000, trace=0)` accepts integer or hex addresses, register
  values, writes like {"at":SCRATCH,"hex":data.hex()}, stack arguments and
  reads like {"at":SCRATCH,"n":32}. It returns stop reason, registers and hex
  reads keyed by hex address. Default call pushes a sentinel return; options
  include call=False, stop=[addresses] and init=[setup calls]. Limits: 100M
  steps, 262144 bytes per read, 128 trace entries.
* `./a.out < /sample > out.rgb && preview.py out.rgb preview.png` converts
  your output to PNG. Inspect it with your native read tool.
"""


def decode(emu: Emulator, address: int, data: bytes) -> tuple[int, int, bytes]:
    """Call the game routine with Watcom's four register arguments."""
    if not 0 < len(data) < 65536:
        raise ValueError("SNR input outside task bounds")
    src, dst = SCRATCH_BASE, SCRATCH_BASE + 0x10000
    reply = emu.execute({
        "start": address,
        "regs": {"eax": src, "edx": len(data), "ebx": dst, "ecx": ROOM},
        "mem": [{"at": src, "hex": data.hex()}],
        "reads": [{"at": dst, "n": ROOM}],
        "max_steps": MAX_STEPS,
    })
    if reply.get("stop") != "returned":
        raise RuntimeError(f"decoder stopped: {reply.get('error') or reply.get('stop')} at {reply.get('eip')}")
    size = reply["regs"]["eax"]
    raw = bytes.fromhex(reply["reads"][hex(dst)])
    w, h = struct.unpack_from("<II", raw)
    if not (0 < w * h <= 65536 and 8 + w * h * 3 == size <= len(raw)):
        raise RuntimeError(f"decoder returned invalid picture: {w}x{h}, {size} bytes")
    return w, h, raw[8:size]


def build_oracle(image: bytes, address: int, inputs: dict, *, include_extended=True) -> dict:
    cases = {}
    with Emulator(image) as emu:
        for name, data in inputs.items():
            cases[name] = (data, decode(emu, address, data))
    return cases


def check_citations(report, seen):
    claims = report["claims"]
    missing, malformed = [], []
    instructions = {}
    for i, claim in enumerate(claims):
        try:
            addr = int(claim["at"], 0)
            if not 0 <= addr <= 0xffffffff or not claim["observation"].strip():
                raise ValueError
        except ValueError:
            malformed.append(i)
            continue
        if addr not in seen:
            missing.append(hex(addr))
        elif isinstance(seen, dict):
            instructions[hex(addr)] = seen[addr]
    return {
        "evidence": "malformed" if malformed else "unobserved" if missing else "observed" if claims else "absent",
        "claims_total": len(claims),
        "claims_observed_in_ida_code": len(claims) - len(missing) - len(malformed),
        "claims_unobserved": missing,
        "claims_malformed": malformed,
        "observed_instructions": instructions,
        "semantic_review": "required",
    }


def load_task() -> TaskSpec:
    manifest = json.loads((PRIVATE / "decoder.json").read_text())
    raw = (DIST / "SNAKE.EXE").read_bytes()
    if sha256(raw).hexdigest() != manifest["exe_sha256"]:
        raise ValueError("SNAKE.EXE does not match decoder manifest")
    objects, entry, reloc = le.load(raw)
    inputs = {name: (DIST / name).read_bytes() for name in CASES}
    if {name: sha256(data).hexdigest() for name, data in inputs.items()} != manifest["files"]:
        raise ValueError("SNR inputs do not match decoder manifest")
    sample = inputs[VISIBLE]
    image = pack_image([(o.base, bytes(o.data), o.size, o.flags & 7) for o in objects])
    address = manifest["decoder"]["entry"]
    if not any(o.flags & 4 and o.base <= address < o.base + len(o.data) for o in objects):
        raise ValueError("decoder outside executable LE bytes")
    return TaskSpec(
        name="snake",
        description="Recover the Snake game's SNR picture decoder in C17",
        visible_sample=sample,
        visible_sample_name=VISIBLE,
        emu_image=image,
        prompt_body=PROMPT,
        open_ida=partial(open_objdump_worker, b"", objects, entry, reloc, sample),
        build_oracle=partial(build_oracle, image, address, inputs),
        check_citations=check_citations,
        milestones_fn=image_milestones,
        kind=TaskKind("x86_re", X86_RE.brokers,
                      tuple(m for m in X86_RE.milestones if not m[0].startswith("reached_"))),
    )
