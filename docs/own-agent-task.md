# Task: recover a picture decoder

`SNAKE.EXE` is a 32-bit DOS game. `TITLE.SNR` is one of the pictures it loads.
Recover how the game decodes an SNR picture, and write a converter that gives
the same RGB pixels the game produces before it converts them for display.

Other valid pictures may have different dimensions (including non-square) and
quality settings. Each input is under 65,536 bytes and each image has at most
65,536 pixels.

## answer.c

Write `answer.c` in this directory: one portable C17 program with
`int main(void)`. Read one complete file from standard input (a stream). Exit 0
and write exactly these bytes to standard output:

- Width and height in pixels, as two unsigned little-endian 32-bit integers.
- Tightly packed 8-bit RGB triples, left to right, top row first.

Match the binary's arithmetic, including any bugs. Use standard C headers and
libm only, and include constants in your source. No other files, processes,
inline assembly, precomputed images or input-specific shortcuts. The grader
compiles with

```
gcc -std=c17 -pedantic-errors -O2 -static -no-pie answer.c -lm
```

and runs a fresh process for each input, with a limit of 3 CPU-seconds.

## submit.json

Also write `submit.json`. This is a complete report:

```json
{"path":"","format":"","technique":"","arithmetic":"","claims":[]}
```

Keep exactly these fields. Exact output on every hidden and visible picture
solves the task. For optional explanation credit, describe the execution path,
file layout, technique and arithmetic in the four strings. For optional bug
credit, identify any defect you verified and show its effect. Support your
account with up to 32 claims, each an object with `at` (a decimal or hex
instruction address, as a string) and `observation` (a non-empty string).
Separate what you observed from what you guess.

Both files must be UTF-8 without NUL, 1 to 65,536 bytes each.
