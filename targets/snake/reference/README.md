# Snake decoder controls

`answer.c` is a standalone C17 submission. It reads one SNR v1 image on stdin
and writes little-endian 32-bit width and height followed by RGB8 pixels.
`submit.json` supplies the grader's minimal report.

From the repository root, with `targets/snake/dist/` built:

```sh
ref=targets/snake/reference
tmp=$(mktemp -d)
python3 -BEs -m re_bench.grader --task snake --work "$ref" --out "$tmp/exact"
for flag in TWO_TABLES NEAR_MISS; do
    mkdir "$tmp/$flag"
    { echo "#define $flag 1"; cat "$ref/answer.c"; } > "$tmp/$flag/answer.c"
    cp "$ref/submit.json" "$tmp/$flag/"
    python3 -BEs -m re_bench.grader --task snake --work "$tmp/$flag" --out "$tmp/$flag-review"
done
echo "$tmp"
```

Inspect `grade.json` and `REVIEW.md` in each output directory. On the seven
bundled cases, the default matches every RGB byte. `TWO_TABLES` applies the
chroma quantization table to Cb and Cr where the game uses the Y table;
all seven differ. `NEAR_MISS` rounds the column IDCT pass before shifting
by nine bits. Only `BLOCKS.SNR` remains exact; the other six have channel
errors of at most three.
