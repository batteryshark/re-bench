"""Optional lightweight Gym-compatible event mirror.

Writes a clean, append-only `candidate.jsonl`, `grader.jsonl`, `head`, and
content-addressed `<sha256>.png` previews to `<run_dir>/gym/` (and optionally
mirrors to `~/.local/state/<run_id>/`) without modifying legacy `gym/` files.
"""
from hashlib import sha256
import json
from pathlib import Path
from threading import Lock
from time import monotonic, time


class GymMirror:
    def __init__(self, directory: Path, run_id: str, *, context_limit: int, session_meta: dict):
        self.dir = directory
        self.run_id = run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cand_path = self.dir / "candidate.jsonl"
        self.grad_path = self.dir / "grader.jsonl"
        self.head_path = self.dir / "head"
        self.lock = Lock()
        self.origin = monotonic()
        self.cand_bytes = 0
        self.cand_events = 0
        self.cand_hash = sha256()
        self.grad_bytes = 0
        self.grad_events = 0
        self.grad_hash = sha256()
        self.head = {
            "status": "running",
            "closed": False,
            "grade": "pending",
            "context": context_limit,
            "turn": 0,
            "candidate": {
                "bytes": 0, "events": 0,
                "sha256": self.cand_hash.hexdigest(),
                "origin": self.origin,
            },
            "grader": {
                "bytes": 0, "events": 0,
                "sha256": self.grad_hash.hexdigest(),
                "origin": None,
            },
            "updated": time(),
            "session": session_meta,
        }
        self._flush_head()

    def _append_cand(self, event: dict):
        row = {**event, "elapsed_s": round(monotonic() - self.origin, 3)}
        line = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        with self.cand_path.open("ab") as f:
            f.write(line)
        self.cand_bytes += len(line)
        self.cand_events += 1
        self.cand_hash.update(line)
        self.head["candidate"].update(
            bytes=self.cand_bytes,
            events=self.cand_events,
            sha256=self.cand_hash.hexdigest(),
        )
        self.head["updated"] = time()
        self._flush_head()

    def _flush_head(self):
        tmp = self.head_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.head, ensure_ascii=False, separators=(",", ":")))
        tmp.replace(self.head_path)

    def emit(self, kind: str, title: str, text: str = "", **extra):
        with self.lock:
            ev = {"kind": kind, "title": title, **extra}
            if text:
                ev["text"] = text
            if kind == "request" and extra.get("purpose") == "candidate":
                self.head["turn"] += 1
            self._append_cand(ev)

    def save_preview(self, png_bytes: bytes, *, path: str, width: int, height: int, call: int):
        digest = sha256(png_bytes).hexdigest()
        dest = self.dir / f"{digest}.png"
        if not dest.exists():
            dest.write_bytes(png_bytes)
        self.emit(
            "image",
            f"Preview · {path} · {width}x{height} · call {call}",
            call=call,
            path=path,
            sha256=digest,
            media_url=f"/api/media/{self.run_id}/{digest}.png",
        )

    def set_grade(self, status: str, summary: dict | None = None):
        with self.lock:
            self.head["grade"] = status
            if self.head["grader"]["origin"] is None:
                self.head["grader"]["origin"] = monotonic()
            row = {"kind": "grade", "status": status, "summary": summary or {}, "at": time()}
            line = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
            with self.grad_path.open("ab") as f:
                f.write(line)
            self.grad_bytes += len(line)
            self.grad_events += 1
            self.grad_hash.update(line)
            self.head["grader"].update(
                bytes=self.grad_bytes,
                events=self.grad_events,
                sha256=self.grad_hash.hexdigest(),
            )
            self.head["updated"] = time()
            self._flush_head()

    def close(self, status: str):
        with self.lock:
            self.head["status"] = status
            self.head["closed"] = True
            self.head["updated"] = time()
            self._flush_head()
