#!/bin/sh
# Build dist/ and private/ from source. WATCOM = unpacked Open Watcom v2 tree.
#   WATCOM=/path/to/ow ./build.sh          EXE and pictures
#   WATCOM=/path/to/ow ./build.sh train    also rebuild src/snrhuff.h first
set -eu
cd "$(dirname "$0")"
: "${WATCOM:?set WATCOM to an unpacked Open Watcom v2 tree}"
export WATCOM PATH="$WATCOM/binl64:$PATH" INCLUDE="$WATCOM/h" LC_ALL=C
HOST="gcc -std=c17 -O2 -ffp-contract=off -Wall -Wextra"
mkdir -p build dist private

PICTURES="TITLE:128 FIELD:48 HELP:160 OVER:96 BLOCKS:37 CHROMA:72 DETAIL:255"
$HOST -o build/art tools/art.c -lm
build/art build
if [ "${1:-}" = train ]; then
    args=
    for p in $PICTURES; do args="$args build/${p%:*}.ppm ${p#*:}"; done
    printf 'static const uint8_t dc_count_y[15], dc_symbol_y[1], ac_count_y[15], ac_symbol_y[1];
static const uint8_t dc_count_c[15], dc_symbol_c[1], ac_count_c[15], ac_symbol_c[1];\n' > src/snrhuff.h
    $HOST -o build/snrenc tools/snrenc.c
    build/snrenc -train build/snrhuff.h $args
    cp build/snrhuff.h src/snrhuff.h
fi
$HOST -o build/snrenc tools/snrenc.c
for p in $PICTURES; do
    build/snrenc "build/${p%:*}.ppm" "${p#*:}" "dist/${p%:*}.SNR"
done

# -5r register calls, -mf flat model, -s no stack probes, no -d: no debug symbols.
for f in main snr; do
    wcc386 -zq -za99 -wx -5r -mf -bt=dos -otexan -s -fo=build/$f.o src/$f.c
done
rm -f dist/SNAKE.EXE
wlink op quiet op map=private/SNAKE.MAP op stack=32k system causeway \
    op stub="$WATCOM/binw/cwstub.exe" name dist/SNAKE.EXE file build/main.o file build/snr.o
sed -i '/^Created on:/d; /^Link time:/d; /^Stub file:/d; s|'"$WATCOM"'|WATCOM|g' private/SNAKE.MAP
python3 tools/abi.py
