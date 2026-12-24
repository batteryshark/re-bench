# Snake target

PRIVATE to the evaluator: this file, `src/`, `tools/`, `private/` and every
picture except `TITLE.SNR`. To give the files to an agent outside re-bench, use
`./rebench handout`. It copies `dist/SNAKE.EXE`, `dist/TITLE.SNR`, the task text
and the licenses.

A small original DOS snake game whose pictures are stored in SNR, a codec made
for this task. The task is to recover the decoder.

| Path | Contents |
| --- | --- |
| `src/` | game (`main.c`), decoder (`snr.c`, `snr.h`), constants (`snrtab.h`, `snrhuff.h`), font |
| `tools/` | `art.c` draws the pictures, `snrenc.c` encodes them, `abi.py` writes the manifest, `check.py` verifies, `play.sh` plays |
| `dist/` | `SNAKE.EXE`, seven `.SNR` files, notice and license for the Open Watcom code |
| `LICENSE` | MIT for code, CC0 for pictures, and what they do not cover |
| `private/` | `decoder.json` (address, ABI, hashes), `expected.json` (hash of each decoded output), linker map |

## Build and check

```sh
curl -Lo ow.zip https://github.com/open-watcom/open-watcom-v2/releases/download/2026-12-05-Build/open-watcom-2_0-c-linux-x64
sha256sum ow.zip   # edfa16747c02fa962dca1489dde2233257c93182b46dc1dbf42a6ea1492f74ad
unzip -q ow.zip -d ow && chmod +x ow/binl64/*
WATCOM=$PWD/ow ./build.sh
python3 tools/check.py [PNG_DIR]    # gcc and libx86emu
tools/play.sh OUT_DIR               # dosbox, Xvfb, xdotool, ImageMagick
```

The build needs `gcc` and `python3`. The same compiler gives the same bytes.
A rebuild can move the decoder: `decoder.json` is always written with the EXE,
so ship the two together. `check.py` rewrites `expected.json`.

`build.sh train` also regenerates the prefix codes from the pictures. That
changes every file, so use it only for a new task version.

## Format

Integers are little-endian. The 16-byte header is:

| At | Size | Meaning |
| --- | --- | --- |
| 0 | 4 | `53 4E 52 1A` |
| 4 | 2 | width in 8-pixel blocks |
| 6 | 2 | height in 8-pixel blocks |
| 8 | 1 | version, 1 |
| 9 | 1 | quality, 1 to 255, higher is finer |
| 10 | 2 | zero |
| 12 | 4 | bitstream bytes, exactly the rest of the file |

The rest is one bitstream, most significant bit first, zero-padded at the end.

1. **Block order.** Even block rows run left to right, odd rows right to left.
   Each block holds Y, Cb, Cr, all at full resolution.
2. **Codes.** Canonical prefix codes of at most 15 bits. Y has one DC and one AC
   code; Cb and Cr share another pair.
3. **Values.** A value of `n` bits is a sign bit (1 = negative), then the `n - 1`
   bits below the leading one. `n = 0` means zero and has no bits.
4. **DC.** The symbol is `n`; the value is added to the channel's previous DC level,
   in decoding order. All three start at 0.
5. **AC.** A token is `n << 4 | zeros to skip`. `00` ends the block and `0F` skips 16.
   Positions follow `scan`: diagonals, all walked from top right to bottom left.
6. **Dequantization.** `step = max(1, (base*64 + quality/2) / quality)`, integer
   division. Keep the low 32 bits of `level * step`, interpret them as a
   signed two's-complement integer, then clamp to -2048..2047.
7. **Inverse DCT.** 8x8, constants scaled by 2048. Columns first, `>> 9` with no
   rounding; then rows, `(x + 16384) >> 15`. Shifts are arithmetic.
8. **Colour.** With `y = Y + 128`, each result clamped to 0..255:
   `R = y + ((22970*Cr + 8192) >> 14)`,
   `G = y - ((5638*Cb + 11700*Cr + 8192) >> 14)`,
   `B = y + ((29032*Cb + 8192) >> 14)`.

The game then dithers to a 252-colour palette for display. That is not part of the task.

## The shipped bug

The decoder builds a luma and a chroma dequantization table for every picture,
then uses the luma table for all three channels. The encoder matches it, so
pictures look right only with the bug. `check.py` proves on each picture that
both tables are in memory and differ, that changing the chroma matrix inside
the EXE changes nothing, and that correcting the bug changes the output.

## Pictures

| File | Size | Quality | Purpose |
| --- | --- | --- | --- |
| TITLE | 320x200 | 128 | visible sample, large and small text |
| FIELD | 304x176 | 48 | hidden, game background |
| HELP | 256x160 | 160 | hidden, small text |
| OVER | 160x120 | 96 | hidden, game over |
| BLOCKS | 40x24 | 37 | one flat colour per block: order, DC, steps |
| CHROMA | 64x48 | 72 | nearly constant luma: chroma steps and codes |
| DETAIL | 72x104 | 255 | portrait; edges, noise, clipping |

TITLE has quality 128, so it cannot reveal a decoder that ignores quality. The
other six do. No picture reaches the clamp in step 6, so leaving it out costs
a candidate nothing.

## Calling the decoder

`private/decoder.json` has the address. Watcom register call, near return:
`eax` file, `edx` file size, `ebx` output buffer, `ecx` buffer size. It returns
`eax` = bytes written, or 0 for a bad file. Output is `u32 width, u32 height`,
then RGB8 rows from the top. It makes no DOS, BIOS or library calls. It needs
flat segments, the direction flag clear, both LE objects mapped at full memory
size with the second writable, and 256 bytes of stack. TITLE takes about 21
million instructions.

## Provenance

- Game, codec, encoder, font and pictures are original work for this
  repository. The pictures are drawn by `tools/art.c`; no outside art or fonts.
- `SNAKE.EXE` links Open Watcom runtime code. The Sybase Open Watcom Public
  License 1.0 has no exception for the runtime, so sections 4 and 2.2(d) apply: say
  in the program and in its documentation where the source is. The game prints
  this on exit, and `dist/NOTICE.TXT` repeats it. Publish `NOTICE.TXT` and
  `OWLICENS.TXT` (the full license) wherever `SNAKE.EXE` is published, with the
  MIT notice for our own code in it.
- The extender inside the EXE is CauseWay 4.05, from Open Watcom's `cwstub.exe`. Its
  own banner reads "No copyright. Public domain software." There is no DOS4GW.
- DOSBox 0.74 logs `Invalid link state ... MCB chain` for the game and also for a
  one-line hello world linked the same way. The game runs and exits normally.

`screens.png` shows the game in DOSBox 0.74-3.

## License

`LICENSE` has the full terms:

- **First-party code, including our code in `SNAKE.EXE`:** MIT, copyright 2026
  re-bench contributors.
- **Original pictures and `screens.png`:** CC0 1.0.
- **Third-party code inside `SNAKE.EXE`:** its own terms, unchanged. See
  `dist/NOTICE.TXT` and `dist/OWLICENS.TXT`.

Limits:

- A copy of `SNAKE.EXE` must come with the MIT license, `dist/NOTICE.TXT` and
  `dist/OWLICENS.TXT`. `./rebench handout` includes all three.
- The reading of the Open Watcom license under Provenance is ours. No lawyer has
  reviewed it.
