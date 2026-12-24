"""RGB diagnostics and post-grade pictures from the isolated process's stdout."""
from math import sqrt
from pathlib import Path
import struct

from .tools.preview import save_png


def diff(a: bytes, b: bytes) -> dict:
    if len(a) != len(b):
        raise ValueError("unequal lengths")
    errors = [abs(x - y) for x, y in zip(a, b)]
    counts = [0] * (max(errors) + 1)
    for x in errors:
        counts[x] += 1
    n = len(errors)
    pixels = sum(any(errors[i:i + 3]) for i in range(0, n, 3))
    peak = errors.index(max(errors)) // 3
    p99 = next(i for i in range(len(counts)) if sum(counts[:i + 1]) * 100 >= 99 * n)
    return {
        "pixels": pixels,
        "percent": round(300 * pixels / n, 4),
        "channels": n - counts[0],
        "max": max(errors),
        "peak_pixel_index": peak,
        "sum": sum(errors),
        "mean_abs": round(sum(errors) / n, 4),
        "bias": round((sum(a) - sum(b)) / n, 4),
        "p99": p99,
        "absolute_error_counts": counts,
    }


def _structure(actual: bytes, expected: bytes) -> float:
    """Positive correlation of RGB sums: invariant to channel permutations."""
    n = len(actual) // 3
    sx = sy = xx = xy = yy = 0
    for i in range(0, len(actual), 3):
        x, y = sum(actual[i:i + 3]), sum(expected[i:i + 3])
        sx += x
        sy += y
        xx += x * x
        xy += x * y
        yy += y * y
    scale = sqrt((n * xx - sx * sx) * (n * yy - sy * sy))
    return max(0, (n * xy - sx * sy) / scale) if scale else 0


def review_image(result: dict, raw: bytes, expected: tuple[int, int, bytes],
                 packet: Path | None, index: int) -> None:
    """Only well-formed, successful, right-sized images earn any points."""
    w, h, rgb = expected
    result["score"] = 100 if result["result"] == "exact" else 0
    if result["result"] == "pixels":
        structure = _structure(raw[8:], rgb)
        color = 16 / (16 + result["mean_abs"])
        result["structure"] = round(structure, 5)
        result["score"] = round(45 * structure + 45 * color + 9 * (1 - result["percent"] / 100), 2)
    if packet is None:
        return

    files = result["review_images"] = {}

    def save(label, pixels, width, height):
        filename = f"images/{index:02d}-{label}.png"
        save_png(packet / filename, pixels, width, height)
        files[label] = filename

    save("expected", rgb, w, h)
    if len(raw) < 8:
        return
    aw, ah = struct.unpack_from("<II", raw)
    if not (1 <= aw <= 4096 and 1 <= ah <= 4096 and aw * ah <= 65536 and len(raw) == 8 + 3 * aw * ah):
        return
    save("submitted", raw[8:], aw, ah)
    if (aw, ah) == (w, h):
        delta = bytes(min(255, abs(a - b) * 16) for a, b in zip(raw[8:], rgb))
        save("difference", delta, w, h)
