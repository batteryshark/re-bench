"""Apply an untrusted unified diff to an in-memory tree, so a patch cannot write to the host."""
from pathlib import PurePosixPath
import re

from .capture import InvalidSubmission
from .sandbox import SAFE_SEGMENT

MAX_PATH = 255
LINE_RE = re.compile(rb"[^\n]*\n|[^\n]+")  # not splitlines(): a lone \r is content
HUNK_RE = re.compile(rb"@@ -(\d{1,9})(?:,(\d{1,9}))? \+\d{1,9}(?:,(\d{1,9}))? @@")
MODE_RE = re.compile(rb"(?:new file|deleted file|old|new) mode (\d+)")
UNSUPPORTED = (b"rename from ", b"rename to ", b"copy from ", b"copy to ", b"GIT binary patch")
EPOCH = (b"1970-01-01 ", b"1969-12-31 ")  # how `diff -N` dates a file that does not exist


def _target(header: bytes) -> tuple[str | None, bool]:
    """Return (path without its first component, file is absent) for a `---` or `+++` line."""
    raw, _, stamp = header[4:].rstrip(b"\r\n").partition(b"\t")
    if raw == b"/dev/null":
        return None, True
    path = raw.decode(errors="replace")
    parts = path.split("/")
    safe = all(part not in (".", "..") and SAFE_SEGMENT.match(part) for part in parts)
    if not safe or len(parts) < 2 or len(path) > MAX_PATH:
        raise InvalidSubmission(f"unsafe path in patch: {path[:200]!r}")
    return "/".join(parts[1:]), stamp.startswith(EPOCH)


def _read_hunk(lines: list[bytes], at: int, old_count: int, new_count: int) -> tuple[list, list, int]:
    """Read one hunk body; return its old lines, its new lines and the index after it."""
    old: list[bytes] = []
    new: list[bytes] = []
    while len(old) < old_count or len(new) < new_count:
        line = lines[at] if at < len(lines) else b""
        if line == b"\n":  # some editors strip the space from an empty context line
            line = b" \n"
        sides = {b" ": (old, new), b"-": (old,), b"+": (new,)}.get(line[:1])
        if sides is None:
            break
        at += 1
        bare = at < len(lines) and lines[at].startswith(b"\\")  # "\ No newline at end of file"
        for side in sides:
            side.append(line[1:].removesuffix(b"\n") if bare else line[1:])
        at += bare
    if (len(old), len(new)) != (old_count, new_count):
        raise InvalidSubmission("corrupt patch: hunk does not match its line counts")
    return old, new, at


def _locate(source: list[bytes], old: list[bytes], expected: int, start: int) -> int:
    """Find the match for `old` nearest to `expected`: like `git apply`, allow offsets but no fuzz."""
    spots = range(start, len(source) - len(old) + 1)
    for spot in sorted(spots, key=lambda s: abs(s - expected)):
        if source[spot:spot + len(old)] == old:
            return spot
    raise InvalidSubmission("patch does not apply to the original repository")


def _patch_file(source: bytes, lines: list[bytes], at: int) -> tuple[bytes, int]:
    """Apply the hunks starting at `lines[at]`; return the new content and the index after them."""
    before = LINE_RE.findall(source)
    after: list[bytes] = []
    first, used, drift = at, 0, 0
    while at < len(lines) and (header := HUNK_RE.match(lines[at])):
        start, old_count, new_count = (1 if n is None else int(n) for n in header.groups())
        old, new, at = _read_hunk(lines, at + 1, old_count, new_count)
        expected = start - bool(old) + drift  # a pure insertion goes after line `start`
        spot = _locate(before, old, expected, used)
        drift += spot - expected
        after += before[used:spot] + new
        used = spot + len(old)
    # Leftover change lines mean a hunk header promised too few; never drop them silently.
    rest = lines[at] if at < len(lines) else b""
    header_follows = rest.startswith(b"--- ") and lines[at + 1:at + 2] and lines[at + 1].startswith(b"+++ ")
    if at == first or rest[:1] in (b"+", b"-", b" ") and not header_follows and rest.rstrip() != b"--":
        raise InvalidSubmission("corrupt patch: hunk does not match its line counts")
    return b"".join(after + before[used:]), at


def apply_patch(files: dict[str, bytes], patch: bytes) -> dict[str, bytes]:
    """Return a patched copy of `files`, dropping the first path component (`patch -p1`).

    Raises InvalidSubmission for corrupt patches, paths outside the tree, links, renames and
    binary patches. Entries without a hunk (mode changes, empty files) have no effect.
    """
    result = dict(files)
    lines = LINE_RE.findall(patch if patch.endswith(b"\n") else patch + b"\n")
    at, changed = 0, False
    while at < len(lines):
        line = lines[at]
        if not (line.startswith(b"--- ") and at + 1 < len(lines) and lines[at + 1].startswith(b"+++ ")):
            mode = MODE_RE.match(line)
            if line.startswith(UNSUPPORTED) or mode and mode[1] not in (b"100644", b"100755"):
                raise InvalidSubmission("patch may only edit, add or delete regular text files")
            if line.startswith(b"@@ "):
                raise InvalidSubmission("corrupt patch: hunk without a file header")
            at += 1
            continue
        (old_path, created), (new_path, deleted) = _target(line), _target(lines[at + 1])
        path = new_path or old_path
        if path is None or (old_path or path) != path:
            raise InvalidSubmission("patch must name the same file on both sides")
        if created and path in result:
            raise InvalidSubmission(f"patch creates a file that already exists: {path!r}")
        content, at = _patch_file(result.get(path, b""), lines, at + 2)
        if deleted and content:
            raise InvalidSubmission(f"patch deletes {path!r} but leaves content in it")
        if deleted:
            result.pop(path, None)
        else:
            result[path] = content
        changed = True

    if not changed:
        raise InvalidSubmission("no unified diff found in patch")
    if any(parent.as_posix() in result for path in result for parent in PurePosixPath(path).parents):
        raise InvalidSubmission("patch uses a file as a directory")
    return result
