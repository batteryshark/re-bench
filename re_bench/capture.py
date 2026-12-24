"""Safe, atomic capture and schema validation of a source file + `/work/submit.json`."""
from contextlib import ExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat

LIMIT = 65536


class InvalidSubmission(ValueError):
    """A marker exists, but the pair isn't eligible for grading."""


class MissingSource(InvalidSubmission):
    """A marker exists without the source file it should describe."""


@dataclass(frozen=True, slots=True, repr=False)
class Snapshot:
    source: bytes
    report: bytes


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return obj


def parse_submission(snapshot: Snapshot) -> dict:
    """Validate and decode captured bytes."""
    def text(s):
        return type(s) is str and "\0" not in s

    try:
        for raw in (snapshot.source, snapshot.report):
            if type(raw) is not bytes or not 0 < len(raw) <= LIMIT:
                raise ValueError
        source = snapshot.source.decode()
        report = json.loads(snapshot.report.decode(), object_pairs_hook=_unique)
        fields = {"path", "format", "technique", "arithmetic"}
        if not text(source) or type(report) is not dict or report.keys() != fields | {"claims"}:
            raise ValueError
        claims = report["claims"]
        if not all(text(report[k]) for k in fields) or type(claims) is not list or len(claims) > 32:
            raise ValueError
        for claim in claims:
            if (
                type(claim) is not dict
                or claim.keys() != {"at", "observation"}
                or not all(text(v) for v in claim.values())
            ):
                raise ValueError
        json.dumps(report, ensure_ascii=False).encode()
    except (ValueError, RecursionError):
        raise InvalidSubmission("invalid submission encoding or fields") from None
    return dict(op="submit", source=source, **report)


def _stamp(info):
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid,
        info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def capture(workspace: Path, source_name: str = "answer.c") -> Snapshot | None:
    """Safely capture `source_name` and `submit.json` from an absolute host workspace path."""
    path = Path(workspace).resolve()
    if path.anchor != "/" or ".." in path.parts or path == Path("/"):
        raise ValueError("expected absolute host workspace")
    with ExitStack() as stack:
        def pin(name, parent):
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        root = pin("/", None)
        for part in path.parts[1:]:
            root = pin(part, root)
            if not stat.S_ISDIR(os.fstat(root).st_mode):
                raise RuntimeError("indirect workspace")
        folder = os.fstat(root)
        if folder.st_uid != os.getuid() or folder.st_mode & 0o022:
            raise RuntimeError("unsafe workspace permissions (expected owner-only)")
        try:
            marker = pin("submit.json", root)
        except FileNotFoundError:
            return None
        try:
            answer = pin(source_name, root)
        except FileNotFoundError:
            raise MissingSource(f"missing {source_name}") from None

        files = [(fd, os.fstat(fd)) for fd in (answer, marker)]
        for _, info in files:
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.getuid()
                or info.st_dev != folder.st_dev
                or not 0 < info.st_size <= LIMIT
            ):
                raise InvalidSubmission("unsafe file or length")
        data = []
        for fd, info in files:
            try:
                with open(f"/proc/self/fd/{fd}", "rb", buffering=0) as stream:
                    raw = stream.read(LIMIT + 1)
            except PermissionError:
                raise InvalidSubmission("unreadable artifact") from None
            if len(raw) != info.st_size:
                raise RuntimeError("unstable or incomplete capture")
            data.append(raw)
        if any(_stamp(os.fstat(fd)) != _stamp(info) for fd, info in files + [(root, folder)]):
            raise RuntimeError("workspace changed during capture")
        result = Snapshot(*data)
        parse_submission(result)
        return result
