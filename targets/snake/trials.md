# The trial runs, in detail

> **SPOILERS.** This page explains how the decoder works and what is wrong with it.
> The version without spoilers is [docs/trials.md](../../docs/trials.md).

"c36" is the 36th model call, numbered by the call that asked for the tool, and times are seconds from
the start of the run. This comes from the recorded commands, outputs, messages and
reports. The recordings themselves are not published.

## Seed 509, independent: 7 of 7

| Call | Time | What happened |
|---|---|---|
| c13 | 88 | Disassembles the decoder's entry routine |
| c23 | 422 | Runs the original decoder to completion on the sample |
| c36 | 942 | Compares its Python prototype with the original: not equal. States that every component uses the first quantization table |
| c56 | | Wrongly takes back part of that, for the AC coefficients |
| c60 | 1,439 | Compares an emulated coefficient with both tables, returns to the first table, and calls it a possible bug in the original |
| c63 | 1,461 | Entropy decoding of the first block matches the emulator |
| c87–98 | to 1,966 | Compares bit positions with the emulator to find the first divergence |
| c99 | 1,975 | The prototype matches the original on the sample, byte for byte |
| c102 | | So does the compiled C program |

The divergence came from reading only 64 entries of longer symbol tables. An edit at
c35 returned 0 for failed lookups, which hid it for about 1,050 seconds.

## Seed 509, guided: 7 of 7

| Call | Time | What happened |
|---|---|---|
| c10–11 | 62–123 | Disassembles the entry routine and names it as the parser |
| c17 | 242 | Runs the original decoder to completion on the sample |
| c47 | 851–4,989 | Sets out to check the layout of the symbol tables, then repeats a short pattern for 190,121 tokens until the context is full. Not executed |
| c48 | | Compaction, 82 seconds. The prompt falls from 72,022 to 33,441 tokens |
| c49 | | The file tool is refused `/work`. A shell command in the same call works |
| c54, c68–71 | 5,212–5,584 | Extracts the transform matrix with probe inputs and checks it on random data |
| c62 | 5,459 | Checks the references to both quantization tables |
| c74 | | First `answer.c`. It still uses the second table for chroma |
| c77 | 5,711 | First C output. Its hash differs from the original's |
| c80–82 | from 5,736 | Names the quantization table bug and fixes the code to match it |
| c91–99 | | Works out the color conversion |
| c105–106 | | Fixes a matrix index mistake of its own |
| c108 | 5,959 | No differing pixel bytes on the sample |

The summary at c48 said that quality selects the symbol tables, which the agent had
rejected at c37, and had two transform constants wrong. Later probes corrected both.

## Seed 509: how each run found the defect

The decoder builds a luma and a chroma quantization table, then uses the luma table for
everything. Both agents noticed this before their final reports. Neither just copied
the behavior and explained it afterwards.

- **Independent:** cites `0x110fd` and `0x10d10`. The coefficient it tested was luma, so
  its claim about chroma rests on the code and on the exact final output. Its report
  says the second table is unused, but does not call that a defect.
- **Guided:** cites `0x1101f` and `0x10d10`, and calls it a bug. It also calls the shared
  chroma Huffman tables a bug, which is wrong: that is part of the format. It mislabels
  the color planes, though its formulas are right.
- **Neither** shows what the defect does to a picture.

At c107 the guided run printed two different hashes, because they covered different
bytes. Its final message still claims a SHA-256 match. The byte comparison at c108 is
the valid evidence.

## Seed 787, guided: 0 of 7

| Call | Time | What happened |
|---|---|---|
| c13 | 138 | Dumps the code bytes and makes its own full listing with objdump |
| c21 | 263 | Names the parser |
| c29–30 | 539–569 | Runs the original decoder and saves its output |
| c33 | | Views the original's picture. It never views its own |
| c84–85 | 1,697–1,725 | Its transform matches the emulator on random blocks |
| c87 | | Compaction. The prompt falls from 191,766 to 33,125 tokens |
| c93–95 | 2,178–2,305 | Finds the quantization table defect for AC values |
| c96 | 2,376 | Writes the first version, with the faulty row offset. It never edits that line again |
| c144 | 2,900 | Finds it for DC too, and calls it a bug |
| c177, c179 | | First full-size outputs. Both differ from the original |
| c180–182 | 3,381–3,435 | Only the first line matches. Reads the original's step of eight lines per block row as padding, although it sees data in the supposed gaps. Compares its line r with the original's line 8r instead |
| c212 | 3,993 | Fixes line spacing inside a block. The full comparison first differs at byte 969 of the output, counting from 1 and including the 8-byte size header. That is the first pixel of the second line (8 + 320 × 3 + 1). The smaller check passes on 25 of 200 lines (24,000 of 192,000 bytes), and it accepts that |
| c213 | 4,038 | Repeats the smaller check and reports |

**The cause.** Line 213 of its `answer.c` placed each row of 8x8 blocks one pixel line below
the last, instead of eight. The blocks overlapped and most of the picture was never written.
Changing `row*ow` to `row*8*ow` in a copy, and nothing else, took it from 0 of 7 (7.96) to
7 of 7 (100) with the same grader and the same expected images. The original's own row step
is at `0x113d1`–`0x113d8` and `0x1143a`–`0x1143f`. The evaluator made this change after
the run. It says nothing about pictures outside the seven.

The summary at c87 had three mistakes, which the agent corrected later: it swapped the two
halves of a symbol, named a wrong table entry, and took a component number for a column.

**Its report** describes row padding that does not exist, puts a clamp in the table builder
instead of on the product, swaps the names of the color planes, and reports an off-by-one
Huffman bug that is not there. The addresses it cites for the defect appear in its own
objdump listing (c18, c20). The review packet does not count such listings.

## Seed 787, independent: 7 of 7

| Call | Time | What happened |
|---|---|---|
| c16 | 148 | Finds the loading routine |
| c35 | 490 | Has run the original decoder in the emulator |
| c37–498 | | Runs one identical table dump 462 times. 1,958 seconds and 62.8 million prompt tokens |
| c499 | | Compaction. The prompt falls from 196,655 to 33,612 tokens |
| c504 | 2,818 | Suspects the defect |
| c510 | 3,326 | States the defect and writes the first `answer.c` |
| c593 | 4,274 | Views its own picture, sees that it is wrong, and finds a stride error in its transform |
| c628 | 4,856 | Finds that it had been comparing with the wrong emulator buffer, a mistake from the summary |
| c629 | | Fixes a sign in the green channel |
| c630 | 4,871 | No differing bytes on the sample |

**Its report** names the defect for AC values only, although it covers DC too. It says that
quality uses header bytes 9 and 10 (it is byte 9 alone), swaps the names of the color
planes, and lists three normal behaviors as bugs.

## What earned the defect point

The effect that counted was in the code: chroma coefficients are scaled with the first
table, although the decoder has built a second one for them. Each report cited the
instructions behind that. No separate demonstration on a corrupted picture was required.

Neither seed 787 run shows what the defect does to a picture, and neither tested its
converter on anything but the sample.
