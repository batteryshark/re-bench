"""Component 2: Lightweight Read-Only Proctor (CLI dashboard, JSON brief, and optional live Web UI).

Usage:
  python3 -m re_bench.proctor /path/to/run_dir
  python3 -m re_bench.proctor --run-id snake-01 --watch
  python3 -m re_bench.proctor --run-id snake-01 --brief
  python3 -m re_bench.proctor --run-id snake-01 --web --port 8770
"""
import argparse
from collections import Counter
from functools import lru_cache
import json
from pathlib import Path
import re
from time import sleep

from .runner import DEFAULT_STATE_ROOT
from .tasks import UNNAMED_TASK, load_task
from .tasks.base import X86_RE, TaskKind

MILESTONE_ORDER = list(X86_RE.milestones)

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
REPO_RE = re.compile(r"\brepo\b")
RUN_TESTS_RE = re.compile(
    r"\bpython[\d.]*(?:\s+-\w+)*\s+(?:-\w*m\s+(?:unittest|pytest)\b|\S*\btest_\w+\.py\b)"
    r"|(?:^|[;&|(\n]\s*)pytest\b"
)


def _valid_run_dir(state_root: Path, run_id: str) -> Path:
    if not run_id or not RUN_ID_RE.match(run_id):
        raise ValueError("invalid run_id")
    d = (state_root / run_id).resolve()
    if d.parent != state_root.resolve() or not d.is_dir():
        raise FileNotFoundError(run_id)
    return d


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_bytes().splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


@lru_cache
def _load_kind(name: str) -> TaskKind:
    return load_task(name).kind


def task_kind(name: str) -> TaskKind:
    """Kind of a run's task, or X86_RE if the task is unknown or cannot be loaded here."""
    try:
        return _load_kind(name)
    except Exception:  # a removed task or missing task data must not hide the run
        return X86_RE


def _total(values) -> float | None:
    """Sum of the values that were recorded; None, not 0, when none was."""
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def _count(value) -> int | None:
    """A token count as the server reported it, or None for anything that is not one."""
    return value if type(value) is int and value >= 0 else None


def _intervention(kind: str, d: dict) -> tuple[str, str] | None:
    """(kind, display text) of an event where the gym changed what the model was given or stopped it."""
    if kind in ("retry_jitter", "loop_jitter"):
        why = "after a failed reply" if kind == "retry_jitter" else "after repeated identical errors"
        return kind, f"{why}: temperature {d.get('temperature')}, seed {d.get('seed')}"
    if kind == "request" and d.get("assignment_restored"):
        return "assignment_restored", "the assignment was put back after a compaction dropped it"
    if kind == "stop" and d.get("reason") == "max_calls":
        return "call_limit", f"stopped at the limit of {d.get('calls')} calls"
    return None


def shown(value, unit: str = "") -> str:
    """A number for people, or "n/a" if it was not recorded."""
    return "n/a" if value is None else f"{value:,}{unit}"


def shown_tokens(run: dict, key: str) -> str:
    """A token total for people. "≥" marks one that lacks the count of at least one call."""
    missing = run["calls_without_usage"] if key == "total_tokens" else run["missing_usage"][key]
    return ("≥ " if missing and run[key] is not None else "") + shown(run[key])


def describe_length_stops(stops: list[dict]) -> str:
    """The costliest replies that ended at the token limit. Says nothing about why, or about their tool calls."""
    costly = sorted(stops, key=lambda stop: stop["elapsed_s"] or 0, reverse=True)[:3]
    calls = "; ".join(f"call {shown(stop['call'])}: {shown(stop['elapsed_s'], ' s')}, "
                      f"{shown(stop['completion_tokens'])} output tokens" for stop in costly)
    more = f"; and {len(stops) - len(costly)} more" if len(stops) > len(costly) else ""
    return f"{len(stops)} model reply(s) cut off at the token limit (finish reason length): {calls}{more}"


def analyze_run(run_dir: Path) -> dict:
    """Compute a complete, read-only health & progress snapshot of a run.

    None means "not recorded". A count of 0 means that it was measured and nothing happened.
    """
    meta = json.loads((run_dir / "meta.json").read_text()) if (run_dir / "meta.json").is_file() else {}
    status_file = json.loads((run_dir / "status.json").read_text()) if (run_dir / "status.json").is_file() else None
    grade_file = json.loads((run_dir / "grade.json").read_text()) if (run_dir / "grade.json").is_file() else None
    task_name = str(meta.get("task") or UNNAMED_TASK)
    kind = task_kind(task_name)
    events = _read_jsonl(run_dir / "events.jsonl")
    gpu_rows = _read_jsonl(run_dir / "gpu.jsonl")

    calls = 0
    compactions = 0
    requests = 0
    usages: list[tuple[int | None, int | None]] = []  # (prompt, completion) tokens per answered call
    last_prompt = None
    last_cached = None
    model_times: list[float | None] = []
    shell_times: list[float | None] = []
    cooling_s = 0.0
    cooling_since = None
    finishes = 0  # calls whose finish reason was recorded
    length_stops: list[dict] = []
    env_faults: list[dict] = []
    interventions: list[dict] = []
    decoded: list[tuple[float, float]] = []  # (tokens, milliseconds) of each reply that the server timed
    ida_ops = Counter()
    ida_code_addrs: set[int] = set()
    emu_total = 0
    emu_ok = 0
    emu_starts: list[str] = []
    shell_cmds: list[str] = []
    shell_errors = 0
    previews: list[dict] = []
    milestones: set[str] = set()
    recent_actions: list[dict] = []
    thinking_only_streak = 0
    errors: list[str] = []

    for ev in events:
        k = ev.get("kind")
        d = ev.get("data") or {}
        if (found := _intervention(k, d)):
            interventions.append({"t": ev.get("t"), "call": d.get("call"), "kind": found[0], "detail": found[1]})
        if k == "cooling":
            cooling_since = ev.get("t") if cooling_since is None else cooling_since
        elif k == "env_fault":
            env_faults.append({"t": ev.get("t"), "component": str(d.get("component") or "unknown"),
                               "error": str(d.get("error") or "")})
        elif k == "request":
            if cooling_since is not None:  # the pause before this call has ended
                cooling_s += ev["t"] - cooling_since
                cooling_since = None
            requests += 1
            calls = max(calls, int(d.get("call", 0)))
            if d.get("purpose") == "compaction":
                compactions += 1
        elif k == "usage":
            u = d.get("usage") or {}
            last_prompt = _count(u.get("prompt_tokens"))
            last_cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens")
            usages.append((last_prompt, _count(u.get("completion_tokens"))))
            model_times.append(d.get("elapsed_s"))
            finishes += d.get("finish") is not None
            if d.get("finish") == "length":
                length_stops.append({"t": ev.get("t"), "call": d.get("call"), "elapsed_s": d.get("elapsed_s"),
                                     "completion_tokens": usages[-1][1], "finish_reason": "length"})
            tm = d.get("timings") or {}
            if tm.get("predicted_n") is not None and tm.get("predicted_ms"):
                decoded.append((tm["predicted_n"], tm["predicted_ms"]))
        elif k == "ida":
            req = d.get("request") or {}
            ida_ops[req.get("op", "?")] += 1
            if req.get("op") == "code":
                for _, rep in d.get("pages") or []:
                    if isinstance(rep, dict):
                        for a_s, _ in rep.get("lines") or []:
                            ida_code_addrs.add(int(a_s, 0))
        elif k == "emu":
            req = d.get("request") or {}
            if req.get("op") == "info":
                continue  # Machine metadata; no instructions were requested.
            emu_total += 1
            rep = d.get("reply") or {}
            if "error" not in rep and rep.get("stop") in ("returned", "breakpoint"):
                emu_ok += 1
            st = req.get("start")
            if st and st not in emu_starts:
                emu_starts.append(str(st))
            recent_actions.append({"t": ev.get("t"), "type": "emu", "detail": f"start={st} stop={rep.get('stop')} steps={rep.get('steps')}"})
        elif k == "shell_start":
            cmd = d.get("command", "")
            shell_cmds.append(cmd)
            if "/sample" in cmd:
                milestones.add("inspected_sample")
            if REPO_RE.search(cmd):
                milestones.add("inspected_repo")
            if RUN_TESTS_RE.search(cmd):
                milestones.add("ran_tests")
            recent_actions.append({"t": ev.get("t"), "type": "shell", "detail": cmd.splitlines()[0][:100]})
            thinking_only_streak = 0
        elif k == "shell_end":
            shell_times.append(d.get("elapsed_s"))
            if d.get("status", 0) != 0:
                shell_errors += 1
        elif k == "tool_result":  # native file tools never reach the shell
            if d.get("status") == "completed" and d.get("tool") != "write" and REPO_RE.search(json.dumps(d.get("input"))):
                milestones.add("inspected_repo")
        elif k == "preview_read":
            previews.append(d)
            recent_actions.append({"t": ev.get("t"), "type": "preview", "detail": f"{d.get('path')} ({d.get('width')}x{d.get('height')})"})
        elif k == "thinking":
            if d.get("chars", 0) > 12000:
                thinking_only_streak += 1
        elif k == "milestone":
            milestones.update(d.get("all") or [])
        elif k == "error":
            errors.append(d.get("message", ""))

    # Current workspace files
    work_dir = run_dir / "work"
    work_files = {}
    if work_dir.is_dir():
        for p in sorted(work_dir.rglob("*")):
            if p.is_file() and not p.is_symlink():
                rel = p.relative_to(work_dir).as_posix()
                work_files[rel] = p.stat().st_size

    # Infer file-based milestones too (in case files changed via native write/edit)
    for rel in work_files:
        low = rel.lower()
        if low == "notes.md":
            milestones.add("wrote_notes")
        if low.endswith(".py") and low != "ida.py":
            milestones.add("wrote_prototype")
        if low.endswith(".png"):
            milestones.add("rendered_png")
        if low == "answer.c":
            milestones.add("wrote_answer_c")
        if low == "fix.patch":
            milestones.add("wrote_patch")
        if low == "submit.json":
            milestones.add("wrote_submit_json")

    milestones &= {key for key, _ in kind.milestones}

    # Alerts / stall diagnostics
    alerts = []
    if len(shell_cmds) >= 3:
        tail = shell_cmds[-8:]
        most_cmd, count = Counter(tail).most_common(1)[0]
        if count >= 3:
            alerts.append(f"LOOP: shell command repeated {count}x in last {len(tail)} calls: {most_cmd[:80]!r}")
    if len(shell_cmds) >= 5 and shell_errors / len(shell_cmds) > 0.5:
        alerts.append(f"HIGH_SHELL_ERRORS: {shell_errors}/{len(shell_cmds)} shell calls exited nonzero")
    if "rendered_png" in milestones and "inspected_preview_image" not in milestones:
        alerts.append("UNVIEWED_PREVIEW: PNG exists in /work but model has not opened it with native `read`")
    if "emu" in kind.brokers and calls >= 10 and emu_total == 0:
        alerts.append("NO_EMULATION_YET: 10+ calls without running `emu` on original target code")
    if thinking_only_streak >= 3:
        alerts.append("LONG_THINKING: 3+ very long thinking blocks (>12k chars)")
    if env_faults:
        last = env_faults[-1]
        alerts.append(f"ENVIRONMENT: {len(env_faults)} fault(s) in the gym, not the candidate; "
                      f"latest: {last['component']}: {last['error'][:120]}")
    if length_stops:
        alerts.append(f"TOKEN_LIMIT: {describe_length_stops(length_stops)}")
    if errors:
        alerts.append(f"ERRORS: {len(errors)} harness/stream error(s), latest: {errors[-1][:120]}")

    elapsed_s = status_file["elapsed_s"] if status_file else (events[-1]["t"] if events else None)
    ctx_limit = meta.get("context")
    prompt_tokens = _total(prompt for prompt, _ in usages)
    completion_tokens = _total(completion for _, completion in usages)
    complete_usages = sum(None not in usage for usage in usages)
    model_s = _total(model_times)
    shell_s = _total(shell_times) if shell_times else 0.0 if events else None
    gpu_latest = gpu_rows[-1] if gpu_rows else None
    gpu_peak_c = max((r.get("temp_c", 0.0) for r in gpu_rows), default=None)
    gpu_peak_mib = max((r.get("mem_used_mib", 0.0) for r in gpu_rows), default=None)

    return {
        "run_id": run_dir.name,
        "run_dir": str(run_dir),
        "status": status_file["status"] if status_file else ("running" if events else "empty"),
        "task": task_name,
        "model": meta.get("model_alias") or meta.get("model") or "?",
        "native_model_id": meta.get("native_model_id"),
        "guidance": meta.get("guidance"),
        "guidance_sha256": meta.get("guidance_sha256"),
        "seed": meta.get("seed"),
        "retry_of": meta.get("retry_of"),
        "reason": meta.get("reason"),
        "error": status_file.get("error") if status_file else None,
        "env_faults": env_faults,
        "interventions": interventions,
        "elapsed_s": None if elapsed_s is None else round(float(elapsed_s), 1),
        "timing": {
            "model_s": None if model_s is None else round(model_s, 1),
            "shell_s": None if shell_s is None else round(shell_s, 1),
            "cooling_s": round(cooling_s, 1) if gpu_rows else None,  # the GPU was not watched otherwise
        },
        "calls": calls,
        "compactions": compactions,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": None if None in (prompt_tokens, completion_tokens) else prompt_tokens + completion_tokens,
        # Calls lacking either count, then calls lacking each one. Above 0, a total is a lower bound.
        "calls_without_usage": max(0, requests - complete_usages),
        "missing_usage": {
            "prompt_tokens": max(0, requests - sum(prompt is not None for prompt, _ in usages)),
            "completion_tokens": max(0, requests - sum(completion is not None for _, completion in usages)),
        },
        # None: no call recorded how it finished, so whether one hit the limit is unknown.
        "length_stops": length_stops if finishes or (events and not requests) else None,
        "calls_without_finish": max(0, requests - finishes),
        "last_prompt_tokens": last_prompt,
        "last_cached_tokens": last_cached,
        "context_limit": ctx_limit,
        "context_pct": round(100.0 * last_prompt / ctx_limit, 1) if ctx_limit and last_prompt is not None else None,
        "avg_decode_tps": round(1000 * sum(n for n, _ in decoded) / sum(ms for _, ms in decoded), 1) if decoded else None,
        "ida_ops": dict(ida_ops),
        "ida_code_addrs": len(ida_code_addrs),
        "emu_calls": emu_total,
        "emu_ok": emu_ok,
        "emu_starts": emu_starts[:12],
        "shell_calls": len(shell_cmds),
        "shell_errors": shell_errors,
        "previews": previews,
        "work_files": work_files,
        "milestones": sorted(milestones),
        "milestone_defs": [{"key": key, "label": label} for key, label in kind.milestones],
        "alerts": alerts,
        "recent_actions": recent_actions[-10:],
        "gpu": {
            "latest": gpu_latest,
            "peak_temp_c": gpu_peak_c,
            "peak_mem_mib": gpu_peak_mib,
        },
        "grade_summary": grade_file.get("summary") if grade_file else None,
    }


def format_dashboard(snap: dict) -> str:
    timing = snap["timing"]
    lines = [
        f"=== RE-Bench Proctor · {snap['run_id']} ({snap['status'].upper()}) ===",
        f"Task: {snap['task']} | Model: {snap['model']} | Method: {snap['guidance'] or 'not recorded'} | "
        f"Seed: {'n/a' if snap['seed'] is None else snap['seed']}",
        f"Elapsed: {shown(snap['elapsed_s'], 's')} (model {shown(timing['model_s'], 's')}, "
        f"commands {shown(timing['shell_s'], 's')}, cooling {shown(timing['cooling_s'], 's')})",
        f"Calls: {snap['calls']} (compactions: {snap['compactions']}) | "
        f"Generated: {shown_tokens(snap, 'completion_tokens')} tok | "
        f"Last prompt: {shown(snap['last_prompt_tokens'])} of {shown(snap['context_limit'])} context tokens ({shown(snap['context_pct'], '%')})"
        + (f" | Decode: {snap['avg_decode_tps']} tok/s over all timed replies" if snap['avg_decode_tps'] is not None else ""),
    ]
    if snap["status"] == "infrastructure":
        lines.append("The environment failed during this attempt. Its result says nothing about the model.")
    if snap["error"]:
        lines.append(f"Ended with: {snap['error']}")
    if snap["retry_of"]:
        lines.append(f"Retry of {snap['retry_of']}: {snap['reason']}")
    g = snap["gpu"]
    if g["latest"]:
        lat = g["latest"]
        lines.append(
            f"GPU: {lat['temp_c']:.1f}C (peak {g['peak_temp_c']:.1f}C) | "
            f"VRAM: {lat['mem_used_mib']:.0f} MiB (peak {g['peak_mem_mib']:.0f}) | "
            f"Busy: {lat['busy_pct']:.0f}%"
        )
    lines.append(
        f"Tools: shell={snap['shell_calls']} (err={snap['shell_errors']}) | "
        f"ida_addrs={snap['ida_code_addrs']} ({snap['ida_ops']}) | "
        f"emu={snap['emu_ok']}/{snap['emu_calls']} {snap['emu_starts']} | "
        f"previews_viewed={len(snap['previews'])}"
    )

    if snap["interventions"]:
        lines.append("\nInterventions by the gym:")
        lines += [f"  call {i['call'] or '?'}: {i['kind']}, {i['detail']}" for i in snap["interventions"][-6:]]

    lines.append("\nActivity (not scored):")
    mset = set(snap["milestones"])
    for ms in snap["milestone_defs"]:
        mark = "x" if ms["key"] in mset else " "
        lines.append(f"  [{mark}] {ms['label']}")

    if snap["work_files"]:
        lines.append("\nWorkspace (/work):")
        for name, sz in list(snap["work_files"].items())[:20]:
            lines.append(f"  - {name} ({sz:,} bytes)")
        if len(snap["work_files"]) > 20:
            lines.append(f"  ... (+{len(snap['work_files']) - 20} more files)")

    if snap["alerts"]:
        lines.append("\nAlerts:")
        for a in snap["alerts"]:
            lines.append(f"  ! {a}")

    if snap["recent_actions"]:
        lines.append("\nRecent actions:")
        for act in snap["recent_actions"][-6:]:
            lines.append(f"  [{act['t']:7.1f}s] {act['type']:7s} {act['detail']}")

    if snap["grade_summary"]:
        gs = snap["grade_summary"]
        grade = (f"\nGrade: build={gs.get('build')} | all_exact={gs.get('all_exact')} "
                 f"({gs.get('exact_count')}/{gs.get('total_cases')})")
        if gs.get("legacy_5_exact") is not None:
            grade += f" | legacy_5_exact={gs['legacy_5_exact']}"
        if "image_score" in gs:
            grade += f" | image_score={gs['image_score']}/100"
        lines.append(grade)
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(description="RE-Bench Component 2: Live & Post-Hoc Proctor")
    p.add_argument("run_dir", nargs="?", type=Path, help="Path to run directory")
    p.add_argument("--run-id", help="Run ID under --state-root")
    p.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT)
    p.add_argument("--watch", nargs="?", const=5.0, type=float, help="Refresh every N seconds (default 5)")
    p.add_argument("--brief", action="store_true", help="Emit compact JSON brief for automated/LLM check-ins")
    p.add_argument("--web", action="store_true", help="Serve live read-only HTTP dashboard")
    p.add_argument("--tailscale", action="store_true", help="Bind --web exclusively to Tailscale IPv4")
    p.add_argument("--port", type=int, default=8770, help="Port for --web (default 8770)")
    args = p.parse_args(argv)

    if args.web:
        from . import web
        web.serve(args.state_root, port=args.port, tailscale=args.tailscale)
        return

    run_dir = args.run_dir or (args.state_root / args.run_id if args.run_id else None)
    if run_dir is None or not run_dir.is_dir():
        raise SystemExit(f"Run directory not found: {run_dir}")
    if args.brief:
        print(json.dumps(analyze_run(run_dir), indent=2))
        return
    if args.watch:
        try:
            while True:
                snap = analyze_run(run_dir)
                print("\033[2J\033[H" + format_dashboard(snap), flush=True)
                if snap["status"] not in ("running", "empty"):
                    break
                sleep(args.watch)
        except KeyboardInterrupt:
            pass
    else:
        print(format_dashboard(analyze_run(run_dir)))


if __name__ == "__main__":
    main()
