"""Read-only side-by-side comparison of runs (CLI; `web.py` serves the same data at /api/compare).

Usage:
  python3 -m re_bench.compare run-a run-b
  python3 -m re_bench.compare --task snake --harness opencode --format markdown
"""
import argparse
from collections import Counter
from difflib import unified_diff
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

from .harness import DEFAULT_HARNESS
from .proctor import RUN_ID_RE, _valid_run_dir, analyze_run, describe_length_stops, shown, shown_tokens
from .runner import DEFAULT_STATE_ROOT
from .tasks import UNNAMED_TASK

UNREADABLE = (OSError, ValueError, TypeError, KeyError, AttributeError)  # damaged or half-written run files
# Grader results that mean "no comparable output"; any other inexact result is a wrong answer.
ERROR_RESULTS = {"execution", "missing", "malformed", "error"}
HASHES = ("oracle_sha256", "initial_files_sha256", "assignment_sha256")

# What was chosen for a run: (key, label, what it belongs to). Two runs that differ in more than
# one of these groups cannot show which of them mattered.
SETTINGS = (
    ("model", "Model alias", "model"),
    ("native_model_id", "Model ID in the CLI", "model"),
    ("harness", "Agent CLI", "agent CLI"),
    ("harness_version", "Agent CLI version", "agent CLI"),
    ("guidance", "Method", "method"),
    ("seed", "Seed", "seed"),
    ("temperature", "Temperature", "temperature"),
    ("reasoning_effort", "Reasoning effort", "reasoning effort"),
    ("context", "Context", "context"),
    ("ubatch", "Microbatch", "microbatch"),
    ("max_calls", "Call limit", "call limit"),
)
# Follow from the settings above, so they are shown but are not a further difference.
DERIVED = (("system_sha256", "System prompt"), ("tools", "Tools offered"))


def _read_json(path: Path) -> dict | None:
    return json.loads(path.read_text()) if path.is_file() else None


def _optional_str(value) -> str | None:
    return None if value is None else str(value)


def _identity(meta: dict) -> dict:
    """The filterable fields, with the values older runs left out."""
    return {
        "task": str(meta.get("task") or UNNAMED_TASK),
        "model": str(meta.get("model_alias") or meta.get("model") or "?"),
        "harness": str(meta.get("harness") or DEFAULT_HARNESS),
    }


def _case(result) -> dict:
    if not isinstance(result, dict):
        return {"outcome": "error", "result": None, "error": None}
    name = str(result.get("result"))
    outcome = "pass" if name == "exact" else "error" if name in ERROR_RESULTS else "fail"
    return {"outcome": outcome, "result": name, "error": _optional_str(result.get("error"))}


def _printable_setting(value):
    """One table cell. Long text is replaced by its hash, which still shows whether runs match."""
    if value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        value = ", ".join(value)
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return text if len(text) <= 200 else f"sha256 {sha256(text.encode(errors='replace')).hexdigest()[:8]}"


def _settings(meta: dict) -> dict:
    """What the run was given, as printable values. A setting it did not record is None."""
    values = {key: meta.get(key) for key, *_ in SETTINGS + DERIVED}
    values.update({key: value for key, value in _identity(meta).items() if key != "task"})
    values["max_calls"] = "none" if "max_calls" in meta and meta["max_calls"] is None else meta.get("max_calls")
    # Two different files are both "custom", and the bundled example can change between versions.
    if meta.get("guidance") not in (None, "none") and meta.get("guidance_sha256"):
        values["guidance"] = f"{meta['guidance']} ({str(meta['guidance_sha256'])[:8]})"
    if meta.get("system_sha256"):
        values["system_sha256"] = str(meta["system_sha256"])[:8]
    environment = meta.get("environment")
    if isinstance(environment, dict):
        versions = environment.get("versions")
        facts = {"text": environment.get("text"), **(versions if isinstance(versions, dict) else {})}
        values.update({f"environment.{key}": value for key, value in facts.items()})
    return {key: _printable_setting(value) for key, value in values.items()}


def _assignment_sha256(meta: dict) -> str | None:
    """Hash of the assignment without its method, so that runs with different methods can match."""
    text, method = meta.get("assignment"), meta.get("guidance_text")
    if not isinstance(text, str):
        return _optional_str(meta.get("assignment_sha256"))
    if method:
        text = text.rstrip().removesuffix(method.strip())
    return sha256(text.rstrip().encode()).hexdigest()


def _outcome(status: str, grade: dict | None) -> str:
    if status == "infrastructure":
        return "infrastructure"  # whatever was graded, the environment broke first
    return "not_graded" if grade is None else "solved" if grade["all_exact"] else "not_solved"


SNAPSHOT_KEYS = (
    "status", "error", "elapsed_s", "timing", "calls", "compactions", "prompt_tokens", "completion_tokens",
    "total_tokens", "calls_without_usage", "missing_usage", "length_stops", "calls_without_finish", "native_model_id", "guidance", "guidance_sha256", "seed",
    "retry_of", "reason", "env_faults", "interventions", "milestones", "milestone_defs",
)


def load_run(run_dir: Path) -> dict:
    """Metrics of one run. `grade` is None, and `cases` empty, until the run is graded."""
    snap = analyze_run(run_dir)
    meta = _read_json(run_dir / "meta.json") or {}
    grade_file = _read_json(run_dir / "grade.json")
    grade, cases, review = None, {}, None
    if grade_file is not None:
        # C tasks report under `images`, bug repairs under `cases`.
        results = {**(grade_file.get("images") or {}), **(grade_file.get("cases") or {})}
        cases = {name: _case(result) for name, result in results.items()}
        summary = grade_file.get("summary") or {}
        review = grade_file.get("review")
        grade = {
            "submission": summary.get("submission"),
            "build": summary.get("build"),
            "error": summary.get("error"),
            "exact_count": int(summary.get("exact_count") or 0),
            "total_cases": int(summary.get("total_cases") or 0),
            "all_exact": bool(summary.get("all_exact")),
            **({"image_score": summary["image_score"]} if "image_score" in summary else {}),
        }
    return {
        "run_id": run_dir.name,
        **_identity(meta),
        "harness_version": _optional_str(meta.get("harness_version")),
        **{key: snap[key] for key in SNAPSHOT_KEYS},
        "outcome": _outcome(snap["status"], grade),
        "milestones_done": len(snap["milestones"]),
        "milestones_total": len(snap["milestone_defs"]),
        "settings": _settings(meta),
        "grade": grade,
        "review": review,
        "cases": cases,
        **{key: _optional_str(meta.get(key)) for key in HASHES},
        "assignment_sha256": _assignment_sha256(meta),
    }


def select_runs(state_root: Path, *, task: str | None = None, model: str | None = None,
                harness: str | None = None) -> list[str]:
    """IDs of the runs matching every given filter, sorted by name."""
    wanted = {k: v for k, v in (("task", task), ("model", model), ("harness", harness)) if v is not None}
    found = []
    for path in sorted(state_root.iterdir()) if state_root.is_dir() else []:
        if not RUN_ID_RE.match(path.name):
            continue
        try:
            run_dir = _valid_run_dir(state_root, path.name)
        except FileNotFoundError:  # a plain file, or a link leading out of the state root
            continue
        if not (run_dir / "meta.json").is_file() and not (run_dir / "events.jsonl").is_file():
            continue
        try:
            identity = _identity(_read_json(run_dir / "meta.json") or {})
        except UNREADABLE:
            found.append(path.name)  # its task is unknown; compare_runs reports the damage
            continue
        if all(identity[key] == value for key, value in wanted.items()):
            found.append(path.name)
    return found


def _groups(runs: list[dict], key: str) -> dict:
    groups: dict = {}
    for run in runs:
        groups.setdefault(run[key], []).append(run["run_id"])
    return groups


def _list_groups(groups: dict) -> str:
    return "; ".join(f"{str(value)[:16]} ({', '.join(ids)})" for value, ids in groups.items())


def comparability_warnings(runs: list[dict]) -> list[dict]:
    """Reasons the runs may not be comparable. Hashes and case sets are checked within each task."""
    warnings = []
    for run in runs:
        if run["outcome"] == "infrastructure":
            causes = "; ".join(f"{fault['component']}: {fault['error']}" for fault in run["env_faults"])
            warnings.append({"kind": "infrastructure", "message":
                             f"{run['run_id']} is not a result: its environment failed ({causes or run['error'] or 'cause not recorded'})"})
        elif run["status"] == "interrupted":
            warnings.append({"kind": "interrupted", "message":
                             f"{run['run_id']} was interrupted: {run['error'] or 'cause not recorded'}"})
        if run["length_stops"]:
            warnings.append({"kind": "length_stop", "message": f"{run['run_id']}: {describe_length_stops(run['length_stops'])}"})
        if run["calls_without_usage"] and run["status"] != "running":
            known = run["prompt_tokens"] is not None or run["completion_tokens"] is not None
            effect = ("its token totals are lower bounds" if known else "its token totals are unknown") + " and no token change is given"
            warnings.append({"kind": "usage_incomplete", "message":
                             f"{run['run_id']} has no token count for {run['calls_without_usage']} call(s), so {effect}"})
    tasks = _groups(runs, "task")
    if len(tasks) > 1:
        warnings.append({"kind": "task", "message": f"Runs used different tasks: {_list_groups(tasks)}"})
    for task in tasks:
        same_task = [run for run in runs if run["task"] == task]
        if len(same_task) < 2:
            continue
        for key in HASHES:
            groups = _groups(same_task, key)
            unrecorded = groups.pop(None, [])
            if len(groups) > 1:
                warnings.append({"kind": key, "message": f"{task} runs used different {key}: {_list_groups(groups)}"})
            # Every current run records its oracle, but only seeded tasks record initial files.
            if unrecorded and (groups or key == "oracle_sha256"):
                warnings.append({"kind": f"{key}_unrecorded",
                                 "message": f"{key} was not recorded, so it cannot be checked, for: {', '.join(unrecorded)}"})
        if len({frozenset(run["cases"]) for run in same_task if run["cases"]}) > 1:
            warnings.append({"kind": "cases", "message": f"{task} runs were graded on different sets of cases"})
    return warnings


def settings_matrix(runs: list[dict]) -> list[dict]:
    """One row per setting that any run recorded, one cell per run."""
    labels = {key: label for key, label, *_ in SETTINGS + DERIVED}
    for run in runs:
        for key in run["settings"]:
            labels.setdefault(key, key.replace(".", ": ").capitalize())
    rows = []
    for key, label in labels.items():
        cells = {run["run_id"]: run["settings"].get(key) for run in runs}
        if any(value is not None for value in cells.values()):
            rows.append({"key": key, "label": label, "cells": cells, "differs": len(set(cells.values())) > 1})
    return rows


def confounded_warning(rows: list[dict]) -> list[dict]:
    """Say so when runs differ in several settings at once."""
    group_of = {key: group for key, _, group in SETTINGS}
    differing = [group_of.get(row["key"], "environment") for row in rows
                 if row["differs"] and row["key"] not in dict(DERIVED)]
    names = list(dict.fromkeys(differing))
    if len(names) < 2:
        return []
    return [{"kind": "confounded", "message":
             f"Runs differ in several settings ({', '.join(names)}), so a change in the result cannot be put down to one of them"}]


def case_matrix(runs: list[dict]) -> list[dict]:
    missing = {"outcome": "missing", "result": None, "error": None}
    rows = []
    for name in dict.fromkeys(name for run in runs for name in run["cases"]):
        cells = {run["run_id"]: run["cases"].get(name, missing) for run in runs}
        # A run that was never graded, or whose environment failed, has no opinion to disagree with.
        outcomes = {cells[run["run_id"]]["outcome"] for run in runs if run["grade"] and run["outcome"] != "infrastructure"}
        rows.append({"case": name, "cells": cells, "differs": len(outcomes) > 1})
    return rows


def milestone_matrix(runs: list[dict]) -> list[dict]:
    rows = []
    for milestone in runs[0]["milestone_defs"]:
        cells = {run["run_id"]: milestone["key"] in run["milestones"] for run in runs}
        rows.append({**milestone, "cells": cells, "differs": len(set(cells.values())) > 1})
    return rows


def delta(baseline: dict, run: dict) -> dict:
    """Change from `baseline` to `run`. None where either run has no value.

    Token changes are also None if a call of either run lacks a count: a lower bound has no exact change.
    Score fields need both runs to be graded and neither to have lost its environment.
    """
    def change(key: str):
        old, new = baseline[key], run[key]
        return None if old is None or new is None else round(new - old, 1)

    tokens_known = not baseline["calls_without_usage"] and not run["calls_without_usage"]

    result = {
        "run_id": run["run_id"],
        "completion_tokens": change("completion_tokens") if tokens_known else None,
        "total_tokens": change("total_tokens") if tokens_known else None,
        "elapsed_s": change("elapsed_s"),
        "exact_count": None,
        "improved": None,
        "regressed": None,
    }
    if baseline["grade"] and run["grade"] and "infrastructure" not in (baseline["outcome"], run["outcome"]):
        def gained(old: dict, new: dict) -> list[str]:
            # Without any case results (no submission, failed build) `old` passes nothing. With some,
            # a case it lacks was simply not graded.
            return [name for name, case in new.items() if case["outcome"] == "pass"
                    and (name in old or not old) and old.get(name, {}).get("outcome") != "pass"]

        result["exact_count"] = run["grade"]["exact_count"] - baseline["grade"]["exact_count"]
        result["improved"] = gained(baseline["cases"], run["cases"])
        result["regressed"] = gained(run["cases"], baseline["cases"])
    return result


def compare_runs(state_root: Path, run_ids: list[str]) -> dict:
    """Compare runs, using the first as the baseline.

    Raises ValueError for an invalid ID and FileNotFoundError for an unknown run. The matrices and
    deltas are None unless there are two or more runs, all of the same task.
    """
    run_dirs = list(dict.fromkeys(_valid_run_dir(state_root, run_id) for run_id in run_ids))
    runs, unreadable = [], []
    for run_dir in run_dirs:
        try:
            runs.append(load_run(run_dir))
        except UNREADABLE as exc:
            unreadable.append({"kind": "unreadable", "message": f"Left out {run_dir.name}: cannot read it ({type(exc).__name__})"})
    if not runs:
        raise ValueError("no readable runs to compare")
    settings = settings_matrix(runs)
    comparable = len(runs) > 1 and len({run["task"] for run in runs}) == 1
    return {
        "baseline": runs[0]["run_id"],
        "runs": runs,
        "warnings": unreadable + comparability_warnings(runs) + confounded_warning(settings),
        "settings_matrix": settings,
        "case_matrix": case_matrix(runs) if comparable else None,
        "milestone_matrix": milestone_matrix(runs) if comparable else None,
        "deltas": [delta(runs[0], run) for run in runs[1:]] if comparable else None,
    }


OUTCOMES = {"solved": "solved", "not_solved": "not solved", "not_graded": "not graded",
            "infrastructure": "no result (environment failed)"}


def _exact(run: dict) -> str:
    grade = run["grade"]
    if not grade or run["outcome"] == "infrastructure":
        return "n/a"
    if grade["submission"] != "submitted":
        return f"{grade['submission']}: {grade['error']}" if grade["error"] else str(grade["submission"])
    score = f"{grade['exact_count']}/{grade['total_cases']}"
    return score if grade["build"] == "ok" else f"{score} (build {grade['build']})"


def _similarity(run: dict) -> str:
    if run["outcome"] == "infrastructure" or not run["grade"] or "image_score" not in run["grade"]:
        return "n/a"
    return f"{run['grade']['image_score']}/100"


def _reviewed(run: dict, key: str) -> str:
    return (run["review"] or {}).get(key) or "not reviewed"


def _cell(case: dict) -> str:
    return case["outcome"] if case["outcome"] in ("pass", "missing") else f"{case['outcome']}: {case['result']}"


def _length_stops(run: dict) -> str:
    if run["length_stops"] is None:
        return "not recorded"
    unknown = f" ({run['calls_without_finish']} call(s) unknown)" if run["calls_without_finish"] else ""
    return (str(len(run["length_stops"])) if run["length_stops"] else "none") + unknown


def _interventions(run: dict) -> str:
    counts = Counter(item["kind"] for item in run["interventions"])
    found = [f"{kind} x{count}" for kind, count in counts.items()]
    if run["retry_of"]:
        found.append(f"retry of {run['retry_of']}: {run['reason']}")
    return ", ".join(found) or "none"


def _tables(comparison: dict) -> list[tuple[str, list[str], list[list[str]]]]:
    """The report as (title, headings, rows), for the text and Markdown formats."""
    runs = comparison["runs"]
    ids = [run["run_id"] for run in runs]
    tables = [
        ("Results", ["Run", "Task", "Status", "Outcome", "Exact cases", "Image similarity", "Explanation evidenced", "Defect shown"], [
            [run["run_id"], run["task"], run["status"], OUTCOMES[run["outcome"]], _exact(run), _similarity(run),
             _reviewed(run, "explanation"), _reviewed(run, "defect")]
            for run in runs
        ]),
        ("Cost", ["Run", "Elapsed", "Model", "Commands", "Cooling", "Calls", "Prompt tok", "Output tok", "Total tok"], [
            [run["run_id"], shown(run["elapsed_s"], "s"), shown(run["timing"]["model_s"], "s"),
             shown(run["timing"]["shell_s"], "s"), shown(run["timing"]["cooling_s"], "s"), str(run["calls"]),
             *(shown_tokens(run, key) for key in ("prompt_tokens", "completion_tokens", "total_tokens"))]
            for run in runs
        ]),
        ("Settings", ["Setting", *ids, "Differs"], [
            [row["label"], *("not recorded" if row["cells"][i] is None else str(row["cells"][i]) for i in ids),
             "yes" if row["differs"] else ""]
            for row in comparison["settings_matrix"]
        ]),
        ("Incidents", ["Run", "Environment faults", "Replies cut off at token limit", "Interventions by the gym"], [
            [run["run_id"], str(len(run["env_faults"])), _length_stops(run), _interventions(run)] for run in runs
        ]),
    ]
    stops = [[run["run_id"], shown(stop["call"]), shown(stop["elapsed_s"], "s"), shown(stop["completion_tokens"]),
              stop["finish_reason"]] for run in runs for stop in run["length_stops"] or []]
    if stops:
        tables.append(("Replies cut off at the token limit (included in the cost above)",
                       ["Run", "Call", "Elapsed", "Output tok", "Finish reason"], stops))
    if comparison["deltas"] is None:
        return tables

    def names(cases: list[str] | None) -> str:
        return "n/a" if cases is None else ", ".join(cases) or "none"

    def signed(value, unit: str = "") -> str:
        return "n/a" if value is None else f"{value:+,}{unit}"

    tables.append((f"Change from baseline {comparison['baseline']}",
                   ["Run", "Exact cases", "Output tok", "Total tok", "Elapsed", "Improved", "Regressed"], [
        [d["run_id"], signed(d["exact_count"]), signed(d["completion_tokens"]), signed(d["total_tokens"]),
         signed(d["elapsed_s"], "s"), names(d["improved"]), names(d["regressed"])]
        for d in comparison["deltas"]
    ]))
    if comparison["case_matrix"]:
        tables.append(("Cases", ["Case", *ids, "Differs"], [
            [row["case"], *(_cell(row["cells"][i]) for i in ids), "yes" if row["differs"] else ""]
            for row in comparison["case_matrix"]
        ]))
    tables.append(("Activity (not scored)", ["Activity", *ids, "Differs"], [
        [row["label"], *("seen" if row["cells"][i] else "-" for i in ids), "yes" if row["differs"] else ""]
        for row in comparison["milestone_matrix"]
    ]))
    return tables


NOTE = "Each run is one attempt. A difference between two runs can be chance."


def _printable(text: str) -> str:
    """Escape control characters, so that run data cannot drive the terminal or break a table."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape", "surrogatepass").decode() for c in text)


def _grid(headings: list[str], rows: list[list[str]]) -> list[str]:
    grid = [[_printable(cell) for cell in row] for row in (headings, *rows)]
    widths = [max(map(len, column)) for column in zip(*grid)]
    grid.insert(1, ["-" * width for width in widths])
    return ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in grid]


def format_text(comparison: dict) -> str:
    lines = [f"WARNING: {_printable(w['message'])}" for w in comparison["warnings"]]
    for title, headings, rows in _tables(comparison):
        lines += ["", f"=== {title} ===", *_grid(headings, rows)]
    return "\n".join([*lines, "", NOTE]).lstrip("\n")


def format_markdown(comparison: dict) -> str:
    def plain(text: str) -> str:
        return re.sub(r"([\\`*|<>\[\]&])", r"\\\1", _printable(text))

    lines = ["# RE-Bench Comparison", ""]
    lines += [f"> **Warning:** {plain(w['message'])}\n" for w in comparison["warnings"]]
    for title, headings, rows in _tables(comparison):
        grid = ["| " + " | ".join(map(plain, row)) + " |" for row in (headings, *rows)]
        lines += [f"## {title}", "", grid[0], "|" + "---|" * len(headings), *grid[1:], ""]
    return "\n".join([*lines, NOTE])


# The two recordings of a run's first model call: (file, what it is).
FIRST_REQUESTS = (
    ("client.json", "From the agent CLI, before re-bench changed it"),
    ("effective.json", "Sent to the model server"),
)
# Fields that re-bench or the CLI works out from the prompt length, so they move with the method.
BUDGETS = {
    "max_completion_tokens": "the CLI's own output limit; re-bench replaces it with max_tokens",
    "max_tokens": "context left after the prompt; set by re-bench",
}


def _lines(value, path: str = ""):
    """A JSON value as `path: value` lines, so that long prompts can be compared line by line.

    Values stay JSON-encoded, so 1 and "1", or text with and without a final newline, never look alike.
    """
    if isinstance(value, dict) and value:
        for key, item in value.items():
            name = key if key.isidentifier() else json.dumps(key)
            yield from _lines(item, f"{path}.{name}" if path else name)
    elif isinstance(value, list) and value:
        for index, item in enumerate(value):
            yield from _lines(item, f"{path}[{index}]")
    else:
        parts = value.splitlines(keepends=True) if isinstance(value, str) else []
        yield from (f"{path}: {json.dumps(part, ensure_ascii=False)}" for part in parts or [value])


def _first_request(run_dir: Path, name: str) -> tuple[bytes, dict] | None:
    path = run_dir / "calls/1" / name
    if not path.is_file():
        return None
    raw = path.read_bytes()
    try:
        request = json.loads(raw)
    except ValueError:
        request = None
    if not isinstance(request, dict):
        raise ValueError(f"{run_dir.name} has a damaged calls/1/{name}")
    return raw, request


def first_requests(state_root: Path, run_ids: list[str]) -> list[dict]:
    """How the first model call of two runs differs, once as the CLI made it and once as it was sent.

    `status` is "identical" (byte for byte), "different", or "not_recorded" if either run lacks the
    file. `settings` holds every field except the messages and tools, as JSON text. `diff` covers all.
    """
    run_dirs = [_valid_run_dir(state_root, run_id) for run_id in run_ids]
    result = []
    for name, label in FIRST_REQUESTS:
        found = [_first_request(run_dir, name) for run_dir in run_dirs]
        requests = [side[1] if side else None for side in found]
        keys = dict.fromkeys(key for request in requests if request for key in request if key not in ("messages", "tools"))
        settings = []
        for key in keys:
            cells = ["not recorded" if request is None else json.dumps(request[key], ensure_ascii=False) if key in request
                     else "not set" for request in requests]
            settings.append({"key": key, "cells": cells, "differs": None if None in requests else cells[0] != cells[1],
                             "note": BUDGETS.get(key, "")})
        if None in found:
            status, diff = "not_recorded", None
        else:
            status = "identical" if found[0][0] == found[1][0] else "different"
            diff = list(unified_diff(*(list(_lines(request)) for request in requests), *run_ids, n=0, lineterm=""))
        result.append({"file": f"calls/1/{name}", "label": label, "status": status, "settings": settings, "diff": diff,
                       "missing": [run_dir.name for run_dir, side in zip(run_dirs, found) if side is None]})
    return result


def format_first_requests(run_ids: list[str], requests: list[dict]) -> str:
    lines = ["First model call only. Later calls can use another seed or temperature after a retry."]
    for request in requests:
        lines += ["", f"=== {request['label']} ({request['file']}) ==="]
        if request["status"] == "not_recorded":
            lines.append(f"NOT COMPARED: not recorded for {', '.join(request['missing'])}. This says nothing about whether they match.")
        elif request["status"] == "identical":
            lines.append("Identical, byte for byte.")
        elif not request["diff"]:
            lines.append("The recorded bytes differ, but every field and value is the same.")
        else:
            lines.append("Different.")
        if request["settings"]:
            marks = {True: "yes", False: "", None: "unknown"}
            lines += ["", *_grid(["Field", *run_ids, "Differs", "Note"], [
                [row["key"], *row["cells"], marks[row["differs"]], row["note"]] for row in request["settings"]])]
        if request["diff"]:
            lines += ["", *map(_printable, request["diff"])]
    return "\n".join(lines)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="RE-Bench: compare runs side by side (read-only)")
    p.add_argument("run_ids", nargs="*", help="Runs to compare, baseline first (default: every run matching the filters)")
    p.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT)
    p.add_argument("--task", help="Only runs of this task")
    p.add_argument("--model", help="Only runs of this model")
    p.add_argument("--harness", help="Only runs under this harness")
    p.add_argument("--format", choices=("text", "markdown", "json"), default="text")
    p.add_argument("--first-request", action="store_true",
                   help="Show how the first model call of two runs differs, as the agent CLI made it and as it was sent "
                        "to the model server. Includes any method text. Exits 2 if a request was not recorded")
    args = p.parse_args(argv)
    filters = {"task": args.task, "model": args.model, "harness": args.harness}
    if args.run_ids and any(value is not None for value in filters.values()):
        p.error("give run IDs or filters, not both")
    if args.first_request and len(args.run_ids) != 2:
        p.error("--first-request needs exactly two run IDs")
    if args.first_request and args.format == "markdown":
        p.error("--first-request prints text or json")

    run_ids = args.run_ids or select_runs(args.state_root, **filters)
    if not run_ids:
        print(f"error: no matching runs in {args.state_root}", file=sys.stderr)
        return 2
    try:
        if args.first_request:
            requests = first_requests(args.state_root, run_ids)
            print(json.dumps(requests, indent=2) if args.format == "json" else format_first_requests(run_ids, requests))
            return 2 if any(request["status"] == "not_recorded" for request in requests) else 0
        comparison = compare_runs(args.state_root, run_ids)
    except FileNotFoundError as exc:
        print(f"error: unknown run: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(comparison, indent=2))
    else:
        print((format_markdown if args.format == "markdown" else format_text)(comparison))
    return 0


if __name__ == "__main__":
    sys.exit(main())
