#!/bin/sh
# Play dist/SNAKE.EXE in DOSBox with scripted keys and take screenshots: play.sh OUT_DIR
# Needs dosbox, Xvfb, xdotool and ImageMagick (import) on PATH.
set -eu
dist=$(cd "$(dirname "$0")/../dist" && pwd)
mkdir -p "$1"; out=$(cd "$1" && pwd)
unset WAYLAND_DISPLAY
export SDL_VIDEODRIVER=x11 SDL_AUDIODRIVER=dummy
printf '[render]\nscaler=normal2x\n[cpu]\ncycles=fixed 30000\n' > "$out/dosbox.conf"
Xvfb :77 -screen 0 1400x900x24 >/dev/null 2>&1 & x=$!
sleep 2
export DISPLAY=:77
dosbox -conf "$out/dosbox.conf" -c "mount c $dist" -c "c:" -c "SNAKE 1" >"$out/dosbox.log" 2>&1 & d=$!
trap 'kill $d $x 2>/dev/null || true' EXIT
keys() { for k in "$@"; do xdotool keydown "$k"; sleep .06; xdotool keyup "$k"; sleep .03; done; }
shot() { import -window root -trim +repage "$out/$1.png"; }

sleep 7; shot title
keys h; sleep 2; shot help
keys Return; sleep 2
# Each queued key is one step; seed 1 puts the first apple at column 4, row 3.
keys Return Up x x x x x x x Left x x x x x; sleep 2.4; shot apple
keys Escape; sleep 2
keys Return Down Left Up; sleep 2.2; shot crash
keys Escape; sleep 2; keys Escape; sleep 2; shot dos
