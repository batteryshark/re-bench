"""Clean, read-only live Web UI for RE-Bench (loopback or Tailscale IPv4).

Usage:
  python3 -m re_bench.web --tailscale --port 8770
  python3 -m re_bench.web --port 8770   # localhost only
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, urlencode, urlparse

from .compare import UNREADABLE, compare_runs, select_runs
from .panels import (
    BsavHexFieldsRenderer, DiffPanelRenderer, Panel, TimelinePanelRenderer, _read_bounded, collect_panels,
)
from .proctor import _read_jsonl, _valid_run_dir, analyze_run
from .runner import DEFAULT_STATE_ROOT

TAILNET = IPv4Network("100.64.0.0/10")
MAX_BSAV_FILES = 8  # /work/*.bsav files shown as panels


def tailnet_endpoint() -> tuple[str, str]:
    status = json.loads(
        subprocess.check_output(
            ["tailscale", "status", "--json", "--peers=false"],
            timeout=5,
            stderr=subprocess.DEVNULL,
        )
    )
    node = status["Self"]
    if status.get("BackendState") != "Running" or not node.get("Online"):
        raise RuntimeError("Tailscale is not running/online")
    ip = next(ip for ip in node["TailscaleIPs"] if ":" not in ip and IPv4Address(ip) in TAILNET)
    dns = node["DNSName"].rstrip(".").lower()
    return ip, dns


def list_runs(state_root: Path) -> list[dict]:
    items = []
    for name in select_runs(state_root):
        d = state_root / name
        try:
            snap = analyze_run(d)
            journal = d / "events.jsonl"
            items.append({
                **{k: snap.get(k) for k in (
                    "run_id", "status", "task", "model", "calls", "elapsed_s", "completion_tokens",
                    "grade_summary", "guidance", "seed",
                )},
                "milestones_done": len(snap["milestones"]),
                "milestones_total": len(snap["milestone_defs"]),
                "updated": (journal if journal.is_file() else d).stat().st_mtime,
            })
        except UNREADABLE:
            # One interrupted write must not hide all the other runs.
            items.append({"run_id": name, "status": "unreadable", "updated": 0})
    return sorted(items, key=lambda x: (x["status"] == "running", x["updated"]), reverse=True)


def read_setup(run_dir: Path) -> dict:
    """Explicitly select the recorded settings. Keep the method behind a deliberate reveal."""
    path = run_dir / "meta.json"
    meta = json.loads(path.read_text()) if path.is_file() else {}
    keys = (
        "native_model_id", "model_alias", "harness", "harness_version", "context", "temperature",
        "seed", "reasoning_effort", "ubatch", "max_calls", "tools", "retry_of", "reason", "guidance", "guidance_text",
        "assignment", "environment", "assignment_sha256", "guidance_sha256", "system_sha256", "tools_sha256",
        "oracle_sha256", "sample_sha256", "initial_files_sha256", "scripted", "control", "description",
    )
    return {k: meta[k] for k in keys if k in meta}


def event_summary(event: dict) -> dict:
    """A compact timeline entry. Avoid echoing binary samples and full request bodies."""
    kind = event["kind"]
    d = event.get("data") or {}
    title = kind.replace("_", " ").capitalize()
    group = "work"
    detail = ""
    status = d.get("status")
    if kind == "request":
        group = "thinking"
        title = f"Request · {d.get('purpose', 'candidate')}"
        detail = " · ".join(f"{k}: {d[k]}" for k in (
            "prompt_est", "room", "assignment_restored", "system_sha256", "tools_sha256",
        ) if d.get(k) is not None)
    elif kind in ("thinking", "output", "usage", "tool_calls"):
        group = "thinking"
        if kind == "usage":
            usage = d.get("usage") or {}
            status = d.get("finish")
            if status == "length":
                title = "Reply cut off at token limit · length"
            elif status:
                title = f"Usage · {status}"
            values = (
                (d.get("elapsed_s"), "s elapsed"),
                (usage.get("prompt_tokens"), "prompt tokens"),
                (usage.get("completion_tokens"), "output tokens"),
                ((usage.get("prompt_tokens_details") or {}).get("cached_tokens"), "cached prompt tokens"),
            )
            detail = " · ".join(f"{value:,} {label}" for value, label in values if isinstance(value, (int, float)))
        elif kind == "tool_calls":
            detail = ", ".join(t.get("name", "") for t in d.get("calls", []))
        else:
            detail = d.get("preview") or d.get("text") or ""
    elif kind == "shell_start":
        title, detail = "Shell", d.get("command", "")
    elif kind == "shell_end":
        title = f"Shell · exit {status}" if status is not None else "Shell ended"
        detail = " · ".join(f"{d[key]} {unit}" for key, unit in (
            ("elapsed_s", "s"), ("stdout_len", "B stdout"), ("stderr_len", "B stderr"),
        ) if d.get(key) is not None)
    elif kind == "tool_result":
        title = f"{d.get('tool', 'Tool')} · {status or 'result'}"
        detail = d.get("output") or (d.get("input") or {}).get("path") or ""
    elif kind == "emu":
        group = "emu"
        req, rep = d.get("request") or {}, d.get("reply") or {}
        if req.get("op") == "info":
            title = "EMU info · machine configuration"
        else:
            start = req.get("start")
            address = hex(start) if isinstance(start, int) else start or "—"
            title = f"Emulator · {address} → {rep.get('stop', '—')}"
        detail = json.dumps(rep, ensure_ascii=False)
    elif kind == "ida":
        group = "ida"
        req = d.get("request") or {}
        title = f"Static · {req.get('op', '—')} {req.get('at') or req.get('value') or ''}"
        lines = [f"{addr}  {inst}" for _, page in d.get("pages") or [] if isinstance(page, dict)
                 for addr, inst in page.get("lines", [])]
        detail = "\n".join(lines) or (f"{req['n']} requested" if "n" in req else "")
    elif kind == "milestone":
        detail = ", ".join(d.get("added") or [])
    elif kind == "preview_read":
        title, detail = "Viewed image", d.get("path", "")
    elif kind in ("error", "env_fault", "upstream_error", "context_full", "call_limit", "stop",
                  "retry_jitter", "loop_jitter", "cooling"):
        group = "incidents"
        detail = json.dumps(d, ensure_ascii=False)
    elif kind == "closed":
        title = f"Run ended · {status or '—'}"
        detail = d.get("error") or ""
    if not isinstance(detail, str):
        detail = json.dumps(detail, ensure_ascii=False)
    return {"t": event.get("t"), "kind": kind, "group": group, "call": d.get("call"),
            **({"received_at_call": d["received_at_call"]} if "received_at_call" in d else {}),
            "status": status, "title": title[:240], "detail": detail[:1200] + ("…" if len(detail) > 1200 else "")}


def build_live_state(run_dir: Path, limit_events: int = 120, *, after: int | None = None) -> dict:
    snap = analyze_run(run_dir)
    journal = _read_jsonl(run_dir / "events.jsonl")
    # The browser appends new entries to its replay. A replaced journal starts afresh.
    if after is None:
        offset = max(0, len(journal) - limit_events)
    else:
        offset = after if 0 <= after <= len(journal) else 0
    timeline = [event_summary(e) for e in journal[offset:]]
    setup = read_setup(run_dir)
    state = {"snapshot": snap, "milestone_defs": snap["milestone_defs"], "timeline": timeline,
             "scripted": setup.get("scripted") is True, "control": setup.get("control"),
             "offset": offset, "has_journal": bool(journal), "has_calls": (run_dir / "calls").is_dir()}
    if after is None:
        # Also serve recent activity per category for clients using the rolling state endpoint.
        groups = {k: [] for k in ("work", "emu", "thinking", "ida", "incidents")}
        for event in reversed(journal):
            row = event_summary(event)
            bucket = groups[row["group"]]
            if len(bucket) < 80:
                bucket.append(row)
        state["by_filter"] = {"all": timeline, **{k: v[::-1] for k, v in groups.items()}}

    gallery = []
    seen = set()
    for p in snap["previews"]:
        if not p.get("saved"):
            continue
        name = Path(p["saved"]).name
        if name in seen:
            continue
        seen.add(name)
        gallery.append({"src": "viewed", "name": name, "call": p.get("call"),
                        "label": f"Viewed · {p.get('path') or name} · call {p.get('call', '—')}"})
    for name, size in snap["work_files"].items():
        if name.lower().endswith(".png"):
            gallery.append({"src": "work", "name": name, "label": f"/work/{name} · {size:,} B"})
    for item in gallery:
        item["url"] = "/api/preview?" + urlencode({"run": run_dir.name, "src": item["src"], "name": item["name"]})

    grade = run_dir / "grade.json"
    gpu = _read_jsonl(run_dir / "gpu.jsonl")
    state.update(
        gallery=gallery, grade=json.loads(grade.read_text()) if grade.is_file() else None,
        has_review_md=(run_dir / "review_packet/REVIEW.md").is_file(),
        gpu_history=[{"t": r.get("at"), "c": r.get("temp_c"), "b": r.get("busy_pct")}
                     for r in gpu[::max(1, len(gpu) // 60)][-60:]],
    )
    return state


def build_panels(run_dir: Path) -> dict:
    """Panel data for one run. Strings are untrusted; the page must draw them as text."""
    task = analyze_run(run_dir)["task"]
    renderers = []
    skipped: list[Panel] = []
    if task == "save_header":
        saves = sorted(path.name for path in (run_dir / "work").glob("*.bsav"))
        renderers.append(BsavHexFieldsRenderer("visible.bsav"))
        renderers += [BsavHexFieldsRenderer(f"work/{name}") for name in saves[:MAX_BSAV_FILES]]
        if len(saves) > MAX_BSAV_FILES:
            message = f"only the first {MAX_BSAV_FILES} of {len(saves)} files are shown"
            skipped.append({"type": "error", "title": "work/*.bsav", "data": {"message": message}})
    # A renderer whose file is absent returns no panels.
    renderers += [DiffPanelRenderer("fix.patch"), DiffPanelRenderer("work/fix.patch"), TimelinePanelRenderer()]
    panels = collect_panels(renderers, run_dir, _read_jsonl(run_dir / "events.jsonl"))
    return {"run_id": run_dir.name, "task": task, "panels": skipped + panels}


def read_call_detail(run_dir: Path, call_num: int) -> dict:
    cdir = run_dir / "calls" / str(call_num)
    if not cdir.is_dir():
        raise FileNotFoundError(f"call {call_num}")
    res = json.loads((cdir / "result.json").read_text()) if (cdir / "result.json").is_file() else {"call": call_num}
    if res.get("finish_reason") == "length":
        for tool in res.get("tool_calls") or []:
            if isinstance(tool.get("arguments"), str) and len(tool["arguments"]) > 1200:
                tool["arguments"] = f"[{len(tool['arguments']):,} characters omitted]"
    # Reconstruct full thinking from upstream.sse if available
    sse_path = cdir / "upstream.sse"
    thinking = []
    if sse_path.is_file():
        for line in sse_path.read_bytes().splitlines():
            if line.startswith(b"data: ") and line[6:].strip() != b"[DONE]":
                try:
                    row = json.loads(line[6:])
                    for ch in row.get("choices") or []:
                        rc = (ch.get("delta") or {}).get("reasoning_content")
                        if rc:
                            thinking.append(rc)
                except ValueError:
                    pass
    res["thinking_full"] = "".join(thinking)
    return res


def read_artifact(run_dir: Path, folder: str, name: str, limit: int) -> tuple[bytes, int]:
    if not name or Path(name).is_absolute() or ".." in Path(name).parts:
        raise FileNotFoundError(name)
    try:
        result = _read_bounded(run_dir, f"{folder}/{name}", limit)
    except (ValueError, OSError):
        result = None
    if result is None:
        raise FileNotFoundError(name)
    return result


def read_safe_file(run_dir: Path, rel: str) -> tuple[str, str]:
    folder, name = ("review_packet", "REVIEW.md") if rel == "__REVIEW__.md" else ("work", rel)
    raw, size = read_artifact(run_dir, folder, name, 200_000)
    suffix = f"\n… Showing the first {len(raw):,} of {size:,} bytes." if len(raw) < size else ""
    shown = f"{folder}/{name}" if folder == "review_packet" else f"/work/{name}"
    return shown, raw.decode(errors="replace") + suffix


def read_safe_png(run_dir: Path, src: str, name: str) -> bytes:
    folders = {"grade": "review_packet", "viewed": "previews", "work": "work"}
    if src not in folders:
        raise ValueError("bad src")
    if src == "grade" and (not re.fullmatch(r"images/\d+-(expected|submitted|difference)\.png", name)
                           or not (run_dir / "grade.json").is_file()):
        raise FileNotFoundError(name)
    if Path(name).suffix.lower() != ".png":
        raise FileNotFoundError(name)
    raw, size = read_artifact(run_dir, folders[src], name, 64 * 1024 * 1024)
    if len(raw) < size:
        raise ValueError("image too large")
    return raw


INDEX_HTML = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")


def make_server(state_root: Path, host: str, port: int, names: tuple[str, ...]) -> ThreadingHTTPServer:
    """Bind the dashboard; `names` are the accepted Host headers. Port 0 picks a free port."""

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *_):
            pass

        def _send(self, code: int, body: bytes, content_type: str):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; "
                             "style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self):
            req_host = (self.headers.get("Host") or "").lower()
            if req_host not in allowed_hosts:
                self.send_error(403, "Forbidden Host")
                return
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            path = parsed.path

            try:
                if path == "/":
                    self._send(200, INDEX_HTML.encode(), "text/html; charset=utf-8")
                    return
                if path == "/mark.svg":
                    logo = Path(__file__).resolve().parents[1] / "assets/brand/mark.svg"
                    self._send(200, logo.read_bytes(), "image/svg+xml")
                    return
                if path == "/api/runs":
                    self._send(200, json.dumps(list_runs(state_root)).encode(), "application/json")
                    return
                if path == "/api/state":
                    run_id = (qs.get("run") or [""])[0]
                    rdir = _valid_run_dir(state_root, run_id)
                    after = int(qs["after"][0]) if "after" in qs else None
                    self._send(200, json.dumps(build_live_state(rdir, after=after)).encode(), "application/json")
                    return
                if path == "/api/setup":
                    rdir = _valid_run_dir(state_root, (qs.get("run") or [""])[0])
                    self._send(200, json.dumps(read_setup(rdir)).encode(), "application/json")
                    return
                if path == "/api/panels":
                    run_id = (qs.get("run") or [""])[0]
                    rdir = _valid_run_dir(state_root, run_id)
                    self._send(200, json.dumps(build_panels(rdir)).encode(), "application/json")
                    return
                if path == "/api/compare":
                    runs, task = ((qs.get(key) or [""])[0] for key in ("runs", "task"))
                    if bool(runs) == bool(task):
                        raise ValueError("give either runs or task")
                    run_ids = runs.split(",") if runs else select_runs(state_root, task=task)
                    if not run_ids:
                        raise FileNotFoundError(task)
                    self._send(200, json.dumps(compare_runs(state_root, run_ids)).encode(), "application/json")
                    return
                if path == "/api/call":
                    run_id = (qs.get("run") or [""])[0]
                    call_n = int((qs.get("n") or ["0"])[0])
                    rdir = _valid_run_dir(state_root, run_id)
                    self._send(200, json.dumps(read_call_detail(rdir, call_n)).encode(), "application/json")
                    return
                if path == "/api/file":
                    run_id = (qs.get("run") or [""])[0]
                    rel = (qs.get("path") or [""])[0]
                    rdir = _valid_run_dir(state_root, run_id)
                    shown, content = read_safe_file(rdir, rel)
                    self._send(200, json.dumps({"path": shown, "content": content}).encode(), "application/json")
                    return
                if path == "/api/preview":
                    run_id = (qs.get("run") or [""])[0]
                    src = (qs.get("src") or ["work"])[0]
                    name = (qs.get("name") or [""])[0]
                    rdir = _valid_run_dir(state_root, run_id)
                    png = read_safe_png(rdir, src, name)
                    self._send(200, png, "image/png")
                    return
                self.send_error(404)
            except (ValueError, KeyError):
                self.send_error(400)
            except FileNotFoundError:
                self.send_error(404)

        do_HEAD = do_GET

    class Server(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = Server((host, port), Handler)
    allowed_hosts = {*names, *(f"{name}:{srv.server_address[1]}" for name in names)}
    return srv


def serve(state_root: Path, *, port: int = 8770, tailscale: bool = False):
    if tailscale:
        host, dns = tailnet_endpoint()
        names = (dns, host)
    else:
        host = "127.0.0.1"
        names = (host, "localhost")
    srv = make_server(state_root, host, port, names)
    print(f"[re_bench.web] Serving read-only dashboard at http://{names[0]}:{port}/ (bound to {host}:{port})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def main(argv=None):
    p = argparse.ArgumentParser(description="RE-Bench Live Web Dashboard")
    p.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT)
    p.add_argument("--port", type=int, default=8770)
    p.add_argument("--tailscale", action="store_true", help="Bind exclusively to this host's Tailscale IPv4")
    args = p.parse_args(argv)
    serve(args.state_root, port=args.port, tailscale=args.tailscale)


if __name__ == "__main__":
    main()
