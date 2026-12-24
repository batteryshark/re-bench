# The Snake challenge

Snake is a small original DOS game, written for this repository. It loads its
pictures from `.SNR` files, a format that exists nowhere else. The challenge is
to work out how the game decodes them and write a portable C program that
produces the same pixels, byte for byte.

**This page has no spoilers.** These do, so skip them if you want to try it
yourself, and keep them away from any agent you test:

- everything in `targets/snake/` except `dist/SNAKE.EXE` and `dist/TITLE.SNR`
- `tests/test_snake.py`
- the demo recording in `assets/demo/`

## What the candidate gets

- One picture, `TITLE.SNR`, mounted read-only at `/sample`.
- An empty `/work` directory, a shell, Python, GCC and no network.
- `/tools/ida.py`, which reads the program: memory map, strings, bytes,
  relocations and GNU objdump disassembly. The name is historical. IDA is not
  used or needed.
- `/tools/emu.py`, which runs chosen routines from the original program in an
  x86-32 emulator and returns registers and memory. It has no DOS or BIOS.
- `/tools/preview.py`, which turns the candidate's output into a PNG it can look at.

The candidate does not get the source, the other pictures, the expected output
or this repository. The game's decoder address is not given either.

The static tool lists relocation operands and disassembles from the address it
is given. It does not recover functions or decompile, so finding the decoder is
part of the work.

## What it must deliver

- `answer.c`: one C17 program. It reads a picture on standard input and writes
  the width and height as little-endian 32-bit integers, then RGB8 rows from the top.
- `submit.json`: a short report. An empty report is valid.

The exact rules are in [own-agent-task.md](own-agent-task.md).

## How it is graded

The grader runs the game's own compiled decoder in the emulator on seven
pictures, one visible and six hidden, to get the expected bytes. It then builds
`answer.c` with the documented flags and runs it once per picture in a sandbox.

**Exact output on all seven pictures solves the task. Nothing else does.** The
review packet reports three other things, separately:

| Reported | How | Affects the solve? |
|---|---|---|
| Image score, 0 to 100 | Automatic mean over the seven pictures | No |
| Explanation, +1 | You check the report against the cited instructions | No |
| Defect found, +1 | You check the claim and its evidence | No |

Following a method, writing notes or finishing quickly earns nothing.

For each picture, exact output scores 100. Missing output, a failed process, or
the wrong size scores 0. Anything else gets up to 99:

- 45 × the correlation of brightness between the two images, if positive
- 45 × 16 / (16 + mean absolute channel error)
- 9 × the fraction of pixels that match exactly

The score helps tell "recognizable, wrong colors" from "one rounding error
away". It says nothing about how the result was reached. Read `answer.c` for
hardcoded cases or embedded images before you believe a solve.

When a report cites an instruction address, the packet shows whether the disassembly
tool (`ida.py`) returned that address during the run. That proves only that it was
returned, not that the agent read or understood it. The reverse is true too: an
address that was not returned may have been studied another way. A listing the agent
made with its own `objdump` command is not counted.

Whether the explanation is right is your call. Record your decision with the evidence
for it:

```bash
./rebench grade --run-id first-try --explanation yes --defect no --evidence "0x... shows ..."
```

A "yes" needs `--evidence`. The review appears in comparisons and never changes
the score. Grading the run again keeps it, unless the submission has changed. To
have someone review without knowing which run they are looking at, see
[Reviewing explanations fairly](experiments.md#reviewing-explanations-fairly).

If the grader's own compiler is broken, it stops with "grader fault" and grades
nothing. A failed build in a grade is therefore the candidate's.

## Check the grader

```bash
./rebench controls
```

This grades a reference converter and two deliberately flawed ones through the
normal path. They must score 7/7, 1/7 and 0/7. It needs no model.

## Files a run leaves behind

Runs go to `~/.local/state/re-bench/<run-id>/`. Use `--state-root` to change that.

| File | Contents |
|---|---|
| `meta.json` | Task, instructions, method, model and server names, context, sampling, tools and their hashes |
| `events.jsonl` | Every request, command, tool call, retry and environment fault, in order |
| `calls/` | What the agent sent, what the server received, and the raw reply |
| `work/` | The candidate's files |
| `status.json` | How the run ended, with time and tokens |
| `grade.json` | The result for each picture |
| `review_packet/REVIEW.md` | The result, images and report to review by hand |

Recordings hold the full conversation and local paths. Look through one before
you share it.

## Rebuilding the game

You do not need to. The compiled game and pictures are included.
`targets/snake/README.md` has the build steps, the format and the solution.
