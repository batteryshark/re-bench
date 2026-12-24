"""Read-only artifact renderers: turn files in a run directory into JSON panel data.

Renderers return data, never HTML; whoever draws a panel escapes every string. They never
call `build_oracle`: expected answers reach the UI only through `grade.json`.

A run directory holds agent-written files, so reads are bounded and never follow symlinks,
and `collect_panels` bounds whatever a renderer returns.
"""
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
import json
from math import isfinite
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
from traceback import format_exception_only
from typing import Literal, Protocol, TypedDict, get_args

MAX_BYTES = 65536
MAX_PANELS = 32  # per renderer
MAX_ITEMS = 4096  # entries per list or dict, before any shrinking to fit
MAX_DEPTH = 8
MAX_TITLE = 200
MAX_MESSAGE = 500

PanelType = Literal["image", "diff", "hex_fields", "timeline", "error"]


class Panel(TypedDict):
    type: PanelType
    title: str
    data: dict  # `truncated: True` is added when anything was left out


class ArtifactRenderer(Protocol):
    def panels(self, run_dir: Path, events: list[dict]) -> list[Panel]: ...


# --- Collection ---------------------------------------------------------------------------

def _text(value: str) -> str:
    """Make lone surrogates visible, so the string can always be encoded as UTF-8."""
    return value.encode("utf-8", "backslashreplace").decode()


def _error(title: str, problem: Exception | str) -> Panel:
    message = problem if isinstance(problem, str) else "".join(format_exception_only(problem)).removesuffix("\n")
    return {"type": "error", "title": _text(title[:MAX_TITLE]), "data": {"message": _text(message[:MAX_MESSAGE])}}


class _Clipper:
    """Copy plain JSON data, keeping at most `items` entries per container."""

    def __init__(self, items: int, nodes: int, keep_newest: bool):
        self.items, self.nodes, self.keep_newest = items, nodes, keep_newest
        self.clipped = False

    def copy(self, value, depth: int = 0):
        self.nodes -= 1
        if self.nodes < 0 or depth > MAX_DEPTH:
            self.clipped = True
            return None
        if value is None or isinstance(value, (bool, int)):
            return value
        if isinstance(value, float):
            return value if isfinite(value) else None  # NaN and Infinity are not JSON
        if isinstance(value, str):
            self.clipped |= len(value) > self.items * 8
            return _text(value[:self.items * 8])
        if isinstance(value, dict):
            self.clipped |= len(value) > self.items
            return {_text(str(k)[:MAX_TITLE]): self.copy(v, depth + 1)
                    for k, v in islice(value.items(), self.items)}
        if isinstance(value, (list, tuple)):
            self.clipped |= len(value) > self.items
            kept = value[-self.items:] if self.keep_newest else value[:self.items]
            return [self.copy(v, depth + 1) for v in kept]
        raise TypeError(f"panel data contains {type(value).__name__}, which is not JSON")


def _bound(panel: Panel, max_bytes: int) -> Panel:
    """Validate a panel and halve its item limit until its JSON fits in `max_bytes`."""
    kind, title, data = panel["type"], panel["title"], panel["data"]
    if kind not in get_args(PanelType) or not isinstance(title, str) or not isinstance(data, dict):
        raise ValueError("malformed panel")
    items = MAX_ITEMS
    while items:
        # Every node costs at least one byte, so running out of nodes means it cannot fit.
        clipper = _Clipper(items, max_bytes, keep_newest=kind == "timeline")
        clean: Panel = {"type": kind, "title": _text(title[:MAX_TITLE]), "data": clipper.copy(data)}
        if clipper.nodes >= 0:
            if clipper.clipped:
                clean["data"]["truncated"] = True
            if len(json.dumps(clean, allow_nan=False)) <= max_bytes:
                return clean
        items //= 2
    raise ValueError(f"panel does not fit in {max_bytes} bytes")


def collect_panels(
    renderers: Iterable[ArtifactRenderer], run_dir: Path, events: list[dict], *, max_bytes: int = MAX_BYTES,
) -> list[Panel]:
    """Run every renderer; a failure becomes one error panel and never affects the others.

    Each panel's JSON is at most `max_bytes`, except error panels, which have a fixed small cap.
    """
    collected: list[Panel] = []
    for renderer in renderers:
        name = type(renderer).__name__
        try:
            for index, panel in enumerate(renderer.panels(run_dir, events)):
                if index == MAX_PANELS:
                    collected.append(_error(name, f"only the first {MAX_PANELS} panels are shown"))
                    break
                try:
                    collected.append(_bound(panel, max_bytes))
                except Exception as exc:
                    collected.append(_error(name, exc))
        except Exception as exc:
            collected.append(_error(name, exc))
    return collected


# --- Files --------------------------------------------------------------------------------

def _read_bounded(run_dir: Path, rel: str, max_bytes: int) -> tuple[bytes, int] | None:
    """Return (first `max_bytes` bytes, full size), or None if the file does not exist.

    Opens one path component at a time without following symlinks, so a running agent cannot
    swap in a link to a host file between a check and the read.
    """
    parts = PurePosixPath(rel).parts
    if not parts or parts[0] == "/" or ".." in parts:
        raise ValueError("artifact path must stay inside the run directory")
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    fd = -1
    try:
        fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY)
        for index, part in enumerate(parts):
            # O_NONBLOCK keeps a planted FIFO from hanging the reader.
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if index < len(parts) - 1:
                flags |= os.O_DIRECTORY
            parent, fd = fd, os.open(part, flags, dir_fd=fd)
            os.close(parent)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{rel} is not a regular file")
        with open(fd, "rb", closefd=False) as stream:
            data = stream.read(max_bytes)
        return data, len(data) if len(data) < max_bytes else max(info.st_size, max_bytes)
    except FileNotFoundError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


# --- BSAV ---------------------------------------------------------------------------------

BSAV_HEADER_BYTES = 0x58
HEX_PREVIEW_BYTES = 512
PAYLOAD_PREVIEW_BYTES = 64


def _bsav_hash(blob: bytes) -> int:
    """64-bit FNV-1a over the file with its own hash bytes treated as zero."""
    value = 0xCBF29CE484222325
    for byte in blob[:8] + bytes(8) + blob[16:]:
        value = ((value ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return value


def _bsav_title(raw: bytes) -> tuple[str, bool]:
    end = next((i for i in range(0, len(raw), 2) if raw[i:i + 2] == b"\0\0"), len(raw))
    try:
        return raw[:end].decode("utf-16-le"), True
    except UnicodeDecodeError:
        return raw[:end].decode("utf-16-le", "replace"), False


@dataclass(frozen=True)
class BsavHexFieldsRenderer:
    """Show the BSAV header at `path` (relative to the run directory), field by field.

    `ok` is True only if a field is present and passed its check; `note` says why it is not.
    The format rules restate the public task prompt, so this module does not import a task.
    """
    path: str = "visible.bsav"
    max_bytes: int = MAX_BYTES

    def panels(self, run_dir: Path, events: list[dict]) -> list[Panel]:
        found = _read_bounded(run_dir, self.path, self.max_bytes)
        if found is None:
            return []
        data, size = found
        fields: list[dict] = []

        def add(name: str, offset: int, length: int, value, problem: str = ""):
            field = {"name": name, "offset": offset, "length": length, "value": value, "ok": not problem}
            if problem:
                field["note"] = problem
            fields.append(field)

        def number(name: str, offset: int, fmt: str, show, check=lambda value: ""):
            length = struct.calcsize(fmt)
            if len(data) < offset + length:
                add(name, offset, length, None, "missing: file too short")
            else:
                value = struct.unpack_from(fmt, data, offset)[0]
                add(name, offset, length, show(value), check(value))

        def check_hash(stored: int) -> str:
            if size > len(data):
                return f"not checked: only {len(data)} of {size} bytes were read"
            actual = _bsav_hash(data)
            return "" if stored == actual else f"mismatch: computed {actual:#018x}"

        present = max(0, size - BSAV_HEADER_BYTES)

        def check_length(declared: int) -> str:
            return "" if declared == present else f"mismatch: {present} payload bytes present"

        number("magic", 0x00, "4s", lambda v: v.decode("ascii", "backslashreplace"),
               lambda v: "" if v == b"BSAV" else "expected BSAV")
        number("version", 0x04, "<H", int, lambda v: "" if v == 2 else "expected 2")
        number("flags", 0x06, "<H", lambda v: f"{v:#06x}")
        number("integrity_hash", 0x08, "<Q", lambda v: f"{v:#018x}", check_hash)
        number("payload_len", 0x10, "<I", int, check_length)
        number("mask_seed", 0x14, "<I", lambda v: f"{v:#010x}")

        if len(data) < BSAV_HEADER_BYTES:
            add("title", 0x18, 64, None, "missing: file too short")
            add("payload", BSAV_HEADER_BYTES, 0, None, "missing: file too short")
        else:
            title, valid = _bsav_title(data[0x18:BSAV_HEADER_BYTES])
            add("title", 0x18, 64, title, "" if valid else "unpaired surrogate")
            # Stored (still masked) bytes: this is a view of the file, not a decoder.
            preview = data[BSAV_HEADER_BYTES:BSAV_HEADER_BYTES + PAYLOAD_PREVIEW_BYTES].hex()
            declared = struct.unpack_from("<I", data, 0x10)[0]
            add("payload", BSAV_HEADER_BYTES, present, preview, check_length(declared))

        shown = {"hex": data[:HEX_PREVIEW_BYTES].hex(), "size": size, "fields": fields}
        if size > HEX_PREVIEW_BYTES:
            shown["truncated"] = True
        return [{"type": "hex_fields", "title": self.path, "data": shown}]


# --- Unified diff -------------------------------------------------------------------------

HUNK_RE = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _diff_path(line: str) -> str:
    """Path from a `--- ` or `+++ ` line, without its timestamp or git's a/ or b/ prefix."""
    path = line[4:].split("\t", 1)[0].rstrip("\r")
    return path[2:] if path.startswith(("a/", "b/")) else path


def parse_unified_diff(text: str) -> list[dict]:
    """Return one `{path, hunks: [{header, lines}]}` per file; `lines` keep their prefix."""
    files: list[dict] = []
    hunk: dict | None = None
    git_header = False  # a `diff --git` line is waiting for its `---`/`+++` pair
    old = new = 0  # lines the current hunk's header still promises
    lines = text.split("\n")  # not splitlines(): form feeds and U+2028 are content
    if lines[-1] == "":
        lines.pop()
    for index, line in enumerate(lines):
        following = lines[index + 1] if index + 1 < len(lines) else ""
        # A removed "-- x" line also looks like "--- x"; only the promised counts tell them apart.
        promised = hunk is not None and (old > 0 or new > 0)
        if match := HUNK_RE.match(line):
            if not files:
                raise ValueError("hunk appears before any file header")
            old, new = (1 if n is None else int(n) for n in match.groups())
            hunk = {"header": line, "lines": []}
            files[-1]["hunks"].append(hunk)
        elif line.startswith("diff --git "):
            hunk, git_header = None, True
            files.append({"path": line.rpartition(" b/")[2], "hunks": []})
        elif not promised and line.startswith("--- ") and following.startswith("+++ "):
            hunk = None
            path = _diff_path(following)
            if path == "/dev/null":
                path = _diff_path(line)
            if git_header:
                files[-1]["path"] = path
            else:
                files.append({"path": path, "hunks": []})
            git_header = False
        elif hunk is not None:
            if not promised and (line == "" or line.rstrip() == "--"):
                hunk = None  # end of the diff, or a `git format-patch` signature
            elif line == "" or line[0] in " +-\\":
                hunk["lines"].append(line)
                old -= line[:1] in ("", " ", "-")
                new -= line[:1] in ("", " ", "+")
            else:
                hunk = None
    return files


@dataclass(frozen=True)
class DiffPanelRenderer:
    """Show the unified diff at `path` (relative to the run directory), one panel per file."""
    path: str = "fix.patch"
    max_bytes: int = MAX_BYTES

    def panels(self, run_dir: Path, events: list[dict]) -> list[Panel]:
        found = _read_bounded(run_dir, self.path, self.max_bytes)
        if found is None:
            return []
        raw, size = found
        cut = size > len(raw)
        if cut:
            raw = raw[:raw.rfind(b"\n") + 1]  # drop the half-read last line
        files = parse_unified_diff(raw.decode("utf-8", "replace"))
        if not files:
            raise ValueError(f"no unified diff found in {self.path}")
        if cut:
            files[-1]["truncated"] = True
        return [{"type": "diff", "title": file["path"], "data": file} for file in files]


# --- Timeline -----------------------------------------------------------------------------

DETAIL_KEYS = ("command", "text", "preview", "message", "output")


@dataclass(frozen=True)
class TimelinePanelRenderer:
    """Show the newest `max_items` journal events, oldest first."""
    title: str = "Timeline"
    max_items: int = 120
    max_detail: int = 300

    def panels(self, run_dir: Path, events: list[dict]) -> list[Panel]:
        rows = [event for event in events if isinstance(event, dict)]
        if not rows:
            return []
        shown = {"items": [self._item(event) for event in rows[-self.max_items:]]}
        if len(rows) > self.max_items:
            shown["truncated"] = True
        return [{"type": "timeline", "title": self.title, "data": shown}]

    def _item(self, event: dict) -> dict:
        t, data = event.get("t"), event.get("data")
        label = str(event.get("kind") or "event")
        detail = data if isinstance(data, str) else ""
        if isinstance(data, dict):
            if data.get("call") is not None:
                label += f" #{data['call']}"
            detail = next((data[k] for k in DETAIL_KEYS if isinstance(data.get(k), str) and data[k]), "")
        if not detail and data:
            detail = json.dumps(data, ensure_ascii=False)
        if len(detail) > self.max_detail:
            detail = detail[:self.max_detail] + "…"
        return {
            "t": t if isinstance(t, (int, float)) and not isinstance(t, bool) else None,
            "label": label[:MAX_TITLE],
            "detail": detail,
        }
