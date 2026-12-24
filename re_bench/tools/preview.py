#!/usr/bin/python3 -IBS
"""Candidate-facing PNG preview helper (stdlib only, no PIL required).

CLI usage:
  preview.py out.rgb preview.png                 # reads <II (w, h) + RGB8 stream
  preview.py --width 256 --height 256 --mode gray raw.bin gray.png
  preview.py --width 256 --height 256 --mode rgb raw.bin out.png

Python usage:
  from preview import save_stream_png, save_png
  save_stream_png(raw_stdout_bytes, "preview.png")
  save_png("gray.png", pixels, 256, 256, channels=1)
"""
import argparse
from pathlib import Path
import struct
import sys
import zlib


def encode_png(pixels: bytes, width: int, height: int, channels: int = 3) -> bytes:
    if not (1 <= width <= 4096 and 1 <= height <= 4096 and width * height <= 1_048_576):
        raise ValueError(f"invalid dimensions: {width}x{height}")
    if channels not in (1, 3, 4):
        raise ValueError(f"channels must be 1 (gray), 3 (rgb), or 4 (rgba), got {channels}")
    expected = width * height * channels
    if len(pixels) != expected:
        raise ValueError(f"expected {expected} pixel bytes for {width}x{height}x{channels}, got {len(pixels)}")
    color_type = {1: 0, 3: 2, 4: 6}[channels]

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    stride = width * channels
    scanlines = b"".join(b"\x00" + pixels[y * stride:(y + 1) * stride] for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(scanlines, level=6))
        + chunk(b"IEND", b"")
    )


def save_png(out_path, pixels: bytes, width: int, height: int, channels: int = 3) -> Path:
    png = encode_png(pixels, width, height, channels=channels)
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(png)
    return dest


def save_stream_png(raw: bytes, out_path="preview.png") -> tuple[int, int, Path]:
    """Convert `<II` (width, height) + packed RGB8 bytes into a PNG file."""
    if len(raw) < 8:
        raise ValueError(f"stream too short ({len(raw)} bytes; need 8-byte header + pixels)")
    width, height = struct.unpack_from("<II", raw, 0)
    dest = save_png(out_path, raw[8:], width, height, channels=3)
    return width, height, dest


def main():
    p = argparse.ArgumentParser(description="Convert raw decoded output or plane bytes to PNG for visual inspection.")
    p.add_argument("input", help="Input raw file path (or '-' for stdin)")
    p.add_argument("output", nargs="?", default="preview.png", help="Output PNG path (default: preview.png)")
    p.add_argument("--width", type=int, default=None, help="Image width (omit to read <II header from input)")
    p.add_argument("--height", type=int, default=None, help="Image height (omit to read <II header from input)")
    p.add_argument("--mode", choices=("rgb", "gray", "rgba"), default="rgb", help="Pixel layout when --width/--height given")
    args = p.parse_args()

    raw = sys.stdin.buffer.read() if args.input == "-" else Path(args.input).read_bytes()
    if args.width is None and args.height is None:
        w, h, dest = save_stream_png(raw, args.output)
        print(f"Wrote {dest} ({w}x{h} RGB)")
    elif args.width is not None and args.height is not None:
        ch = {"gray": 1, "rgb": 3, "rgba": 4}[args.mode]
        dest = save_png(args.output, raw, args.width, args.height, channels=ch)
        print(f"Wrote {dest} ({args.width}x{args.height} {args.mode.upper()})")
    else:
        p.error("specify both --width and --height, or neither (to read <II header)")


if __name__ == "__main__":
    main()
