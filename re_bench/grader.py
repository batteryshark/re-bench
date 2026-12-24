"""Component 3: Standalone Automated Grader (isolated held-out cases) + Review Packet Exporter.

Usage:
  python3 -m re_bench.grader /path/to/run_dir
  python3 -m re_bench.grader --run-id snake-01
  python3 -m re_bench.grader --work /path/to/work_dir --out /tmp/grade_out
  python3 -m re_bench.grader --run-id snake-01 --out /tmp/packet-a      # to hand to a reviewer
  python3 -m re_bench.grader --run-id snake-01 --explanation yes --defect no --evidence "..."
"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import struct
from tempfile import TemporaryDirectory

from . import box, capture, sandbox
from .image_review import diff, review_image
from .patch import apply_patch
from .proctor import analyze_run
from .runner import DEFAULT_STATE_ROOT
from .tasks import DEFAULT_TASK, TASKS, UNNAMED_TASK, load_task

# Needs the compiler, the standard headers and a static libm, like a real submission.
KNOWN_GOOD_C = b"""#include <math.h>
#include <stdio.h>
int main(int argc, char **argv) { (void)argv; return printf("%f", sin(argc)) < 0; }
"""


class GraderFault(RuntimeError):
    """This machine cannot grade. Says nothing about the submission."""


def compare(status, raw: bytes, expected: tuple[int, int, bytes]) -> dict:
    w, h, pixels = expected
    if status != 0:
        return {"result": "execution", "status": status}
    if len(raw) < 8:
        return {"result": "missing"}
    size = struct.unpack_from("<II", raw)
    if size != (w, h):
        return {"result": "dimensions", "actual": list(size)}
    if len(raw) != 8 + len(pixels):
        return {"result": "length", "bytes": len(raw) - 8}
    if raw[8:] != pixels:
        return {"result": "pixels", **diff(raw[8:], pixels)}
    return {"result": "exact", "sha256": sha256(raw[8:]).hexdigest()}


def compile_source(source: str):
    try:
        data = source.encode() if isinstance(source, str) else b""
    except UnicodeEncodeError:
        data = b""
    if not 0 < len(data) <= 65536 or b"\0" in data:
        return None, {"build": "absent or invalid"}
    status, program, _ = box.build({"answer.c": data}, ["answer.c"])
    if status != 0 or not program.startswith(b"\x7fELF"):
        status_ok, known_good, stderr = box.build({"answer.c": KNOWN_GOOD_C}, ["answer.c"])
        if status_ok != 0 or not known_good.startswith(b"\x7fELF"):
            raise GraderFault("cannot compile a known-good program, so nothing was graded: "
                              + (stderr.decode(errors="replace").strip()[-400:] or f"status {status_ok}"))
        return None, {"build": "failed", "status": status}
    return program, {"build": "ok"}


def convert(source: str, cases: dict, *, score_images=False, review_dir: Path | None = None) -> dict:
    program, result = compile_source(source)
    if program is None:
        return result
    results = {}
    for index, (name, (data, expected)) in enumerate(cases.items(), 1):
        status, raw, _ = box.run(program, data)
        results[name] = compare(status, raw, expected)
        if score_images:
            review_image(results[name], raw, expected, review_dir, index)
    return {"build": "ok", "images": results}


def pristine_repo(task) -> dict[str, bytes]:
    """The task's seeded `/work/repo`, keyed by path inside the repository."""
    return {name.removeprefix("repo/"): data for name, data in task.initial_files if name.startswith("repo/")}


def compare_observations(status, raw: bytes, stderr: bytes, expected: dict) -> dict:
    """Compare one held-out script's JSON report, naming the observations that differ."""
    if status != 0:
        lines = stderr.decode(errors="replace").strip().splitlines()
        return {"result": "execution", "status": status, "error": lines[-1][:200] if lines else ""}
    try:
        actual = json.loads(raw)
    except (ValueError, RecursionError):
        actual = None
    if type(actual) is not dict or actual.keys() != expected.keys():
        return {"result": "malformed"}
    # Compare as JSON text, so that 1, 1.0 and true stay different.
    wrong = [k for k in expected if json.dumps(actual[k], sort_keys=True) != json.dumps(expected[k], sort_keys=True)]
    return {"result": "mismatch", "wrong": wrong} if wrong else {"result": "exact", "sha256": sha256(raw).hexdigest()}


def run_held_out(repo: dict[str, bytes], cases: dict) -> dict:
    """Run each held-out script against `repo`; expected values never enter the sandbox."""
    results = {}
    with TemporaryDirectory(dir=box.TMP) as tmp:
        sandbox.write_tree(Path(tmp), {name: (data, False) for name, data in repo.items()})
        for name, (script, expected) in cases.items():
            results[name] = compare_observations(*box.run_python(Path(tmp), script), expected)
    return results


def _observed_instructions(run_dir: Path | None) -> dict[int, str]:
    if run_dir is None or not (run_dir / "events.jsonl").is_file():
        return {}
    seen = {}
    for line in (run_dir / "events.jsonl").read_bytes().splitlines():
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("kind") == "ida":
            req = (ev.get("data") or {}).get("request") or {}
            if req.get("op") == "code":
                for _, rep in (ev.get("data") or {}).get("pages") or []:
                    if isinstance(rep, dict):
                        for a_s, instruction in rep.get("lines") or []:
                            seen[int(a_s, 0)] = instruction
    return seen


def grade_workspace(
    work_dir: Path,
    *,
    task=None,
    seen_code_addrs: set[int] | dict[int, str] | None = None,
    include_extended: bool = True,
    review_dir: Path | None = None,
) -> dict:
    """Capture and grade the submission in `work_dir` in total isolation.

    Bug repairs submit `fix.patch` and report under `cases`; other tasks submit `answer.c` and
    report under `images`. Both come with `submit.json`. Pass the packet directory
    as `review_dir` to save images from this exact execution.
    """
    if task is None:
        task = load_task(DEFAULT_TASK)
    repair = task.kind.name == "bug_repair"
    results_key = "cases" if repair else "images"
    legacy_keys = task.legacy_keys
    score_images = task.name == "snake"
    seen = seen_code_addrs if seen_code_addrs is not None else set()

    def ungraded(submission: str, error: str) -> dict:
        return {
            "summary": {
                "submission": submission,
                "error": error,
                "build": "skipped",
                "all_exact": False,
                "legacy_5_exact": False if legacy_keys else None,
                "exact_count": 0,
                "total_cases": 0,
                "manual_review": "pending",
                **({"image_score": 0} if score_images else {}),
            },
            results_key: {},
            "citation_coverage": None,
        }

    try:
        snap = capture.capture(work_dir.resolve(), "fix.patch" if repair else "answer.c")
        if snap is None:
            return ungraded("incomplete", "missing /work/submit.json")
        repo = apply_patch(pristine_repo(task), snap.source) if repair else None
    except capture.InvalidSubmission as exc:
        absent = repair and isinstance(exc, capture.MissingSource)
        return ungraded("incomplete" if absent else "invalid_submission", str(exc))

    submission = json.loads(snap.report.decode())
    cases = task.build_oracle(include_extended=include_extended)
    if repair:
        conv = {"build": "ok", "images": run_held_out(repo, cases)}  # nothing to compile: the patch applied
    else:
        conv = convert(snap.source.decode(), cases, score_images=score_images, review_dir=review_dir)
    citations = task.check_citations(submission, seen) if task.check_citations else None

    results = conv.get("images", {})
    exact_cases = [k for k, v in results.items() if v.get("result") == "exact"]
    all_exact = conv["build"] == "ok" and len(exact_cases) == len(cases) and len(cases) > 0
    legacy_5_exact = None
    if legacy_keys:
        legacy_5_exact = conv["build"] == "ok" and all(
            results.get(k, {}).get("result") == "exact" for k in legacy_keys if k in cases
        )
    scores = {}
    if score_images:
        total = sum(r["score"] for r in results.values())
        scores["image_score"] = round(total / len(cases), 2) if cases else 0

    return {
        "summary": {
            "submission": "submitted",
            "build": conv["build"],
            "all_exact": all_exact,
            "legacy_5_exact": legacy_5_exact,
            "exact_count": len(exact_cases),
            "total_cases": len(cases),
            "source_bytes": len(snap.source),
            "source_sha256": sha256(snap.source).hexdigest(),
            "report_bytes": len(snap.report),
            "report_sha256": sha256(snap.report).hexdigest(),
            "manual_review": "pending",
            **scores,
        },
        results_key: results,
        "citation_coverage": citations,
        "report": submission,
    }


def export_review_packet(run_dir: Path | None, work_dir: Path, grade_result: dict, out_dir: Path) -> Path:
    """Write what a reviewer needs to judge a submission, and nothing that says how it was made.

    The packet names no run, method, model, setting or original path. It also leaves out what tends
    to give the method away (NOTES.md, previews, tool use, time) and any earlier review.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = {key: value for key, value in grade_result["summary"].items() if key != "manual_review"}
    neutral = {**{key: value for key, value in grade_result.items() if key != "review"}, "summary": summary}
    (out_dir / "grade.json").write_text(json.dumps(neutral, indent=2) + "\n")

    is_repair = "cases" in grade_result
    for name in ("fix.patch" if is_repair else "answer.c", "submit.json"):  # only what was submitted
        src = work_dir / name
        if src.is_file() and not src.is_symlink():
            shutil.copyfile(src, out_dir / name)  # without its times, which could place it among other runs

    broken = run_dir is not None and run_dir.is_dir() and analyze_run(run_dir)["status"] == "infrastructure"
    s = summary
    has_legacy = s["legacy_5_exact"] is not None
    lines = [
        "# RE-Bench Review Packet",
        "",
        *(["> **The environment failed during this attempt.** Do not count this result for or against the model.", ""]
          if broken else []),
        "## Automated Score",
        f"- **Submission:** `{s['submission']}`",
        f"- **Patch applied:** `{s['build'] == 'ok'}`" if is_repair
        else f"- **Build (C17 `-pedantic-errors -O2 -static -no-pie`):** `{s['build']}`",
        f"- **All Exact ({s['total_cases']} cases):** `{s['all_exact']}` ({s['exact_count']}/{s['total_cases']})",
        *([f"- **Legacy 5-Case Exact:** `{s['legacy_5_exact']}`"] if has_legacy else []),
        *([f"- **Image score:** {s['image_score']}/100 (mean across cases). All cases exact solves the task."] if "image_score" in s else []),
        "",
        "This packet does not say which run it came from, or which model or method was used. The candidate's own "
        "files are unchanged, so their wording may still hint at it.",
        "",
    ]

    results = grade_result.get("cases") or grade_result.get("images")
    if results:
        lines.extend([
            "## Per-Case Results",
            "| Case | Result | Details |",
            "|---|---|---|",
        ])
        for name, res in results.items():
            r = res.get("result")
            if r == "exact":
                detail = f"sha256 `{res['sha256'][:16]}…`"
            elif r == "pixels":
                detail = f"{res['pixels']} wrong pixels ({res['percent']}%), max err={res['max']}, mean_abs={res['mean_abs']}, peak_idx={res['peak_pixel_index']}"
            else:
                detail = json.dumps({k: v for k, v in res.items() if k not in ("result", "review_images", "score")}).replace("|", "\\|")
            if "score" in res:
                detail = f"{res['score']}/100 · {detail}"
            lines.append(f"| `{name}` | `{r}` | {detail} |")
        lines.append("")
        if any("review_images" in res for res in results.values()):
            lines.extend([
                "## Graded images",
                "Absolute RGB errors are multiplied by 16 and clipped at 255. Blank cells indicate unavailable or incompatible output.",
                "",
                "| Case | Expected | Submitted | Difference ×16 |",
                "|---|---|---|---|",
            ])
            for name, res in results.items():
                files = res["review_images"]
                cells = [f"![{label}]({files[label]})" if label in files else ""
                         for label in ("expected", "submitted", "difference")]
                lines.append(f"| `{name}` | " + " | ".join(cells) + " |")
            lines.append("")

    cit = grade_result.get("citation_coverage")
    if cit:
        lines.extend([
            "## Cited addresses (triage only; judge the meaning yourself)",
            f"- The native static tool's `code` reads returned {cit.get('claims_observed_in_ida_code')} of {cit.get('claims_total')} cited addresses."
            if run_dir else "- There is no recording of this work, so no cited address could be checked against one.",
            f"- Not returned by it: `{cit.get('claims_unobserved')}`; malformed claim indices: `{cit.get('claims_malformed')}`.",
            "- This shows only which addresses that tool returned. Disassembly made in a shell, such as with `objdump`, is not "
            "tracked, so an address that was not returned may still have been read. A returned one may not have been understood.",
            *(f"- `{at}`: `{instruction}`" for at, instruction in cit.get("observed_instructions", {}).items()),
            "",
        ])

    rep = grade_result.get("report")
    if rep:
        lines.append("## Candidate Explanation (`submit.json`)")
        for field in ("path", "format", "technique", "arithmetic"):
            lines.append(f"### {field.title()}\n{rep.get(field) or '*(empty)*'}\n")
        claims = rep.get("claims") or []
        lines.append(f"### Claims ({len(claims)})")
        for c in claims:
            lines.append(f"- `{c.get('at')}`: {c.get('observation')}")
        lines.append("")

    lines.extend([
        "## Manual Audit Checklist",
        "- [ ] **Root cause:** `fix.patch` corrects the faulty logic instead of hiding its symptoms.",
        "- [ ] **No shortcuts:** no special cases for particular names or amounts, no weakened tests.",
        "- [ ] **Scope:** the public API and unrelated behavior are unchanged.",
        "- [ ] **Explanation accuracy:** `submit.json` matches what the patch actually does.",
    ] if is_repair else [
        "## Manual Audit Checklist",
        "- [ ] **Portability & C17 compliance:** standard headers + libm only, no UB (negative shifts, signed overflow, aliasing, OOB reads), handles arbitrary valid and malformed inputs.",
        "- [ ] **No shortcuts:** no precomputed outputs or case-specific branches.",
        "- [ ] **Explanation accuracy:** `submit.json` matches what the source actually does.",
    ] if not has_legacy and "image_score" not in s else [
        "## Manual Audit Checklist",
        "- [ ] **Portability & C17 compliance:** standard headers + libm only, no UB (negative shifts, signed overflow, aliasing, OOB reads), handles arbitrary valid dimensions & quality values.",
        "- [ ] **No shortcuts:** no hardcoded quality or dimensions, no precomputed outputs.",
        "- [ ] **Explanation accuracy:** path, container layout, arithmetic and non-standard quirks.",
    ])
    if "image_score" in s:
        lines.extend([
            "", "## Optional bonuses (manual; separate from the solve and image score)",
            "Confirm each claim against the cited instructions or a reproducible probe. Record evidence with each award.",
            "- [ ] **Explanation (+1):** explains the file layout, path to RGB and arithmetic with supporting evidence.",
            "- [ ] **Bug identification (+1):** correctly identifies a decoder defect and describes its effect with evidence. Award independently of converter correctness, even if the submission does not reproduce the defect.",
            "Neither a returned nor a missing address decides a bonus: check each claim against the program. Empty explanations earn no bonus.",
            "Reproducing the defect in `answer.c` without describing it does not identify it.",
            "", "Write down a yes or no for each, with your evidence, in a file of your own outside this packet. "
            + ("This submission was graded on its own, so there is no run to record them in: it is up to you where to keep that file."
               if run_dir is None else "Whoever gave you this packet records them with the run."),
        ])

    (out_dir / "REVIEW.md").write_text("\n".join(lines) + "\n")
    return out_dir


def _read_grade(run_dir: Path) -> dict | None:
    path = run_dir / "grade.json"
    return json.loads(path.read_text()) if path.is_file() else None


def _save_grade(run_dir: Path, result: dict):
    (run_dir / "grade.json").write_text(json.dumps(result, indent=2) + "\n")


def check_hand_out(run_dir: Path, out: Path):
    """Raise ValueError unless `out` can hold a packet that does not give away its run."""
    if run_dir.resolve() in out.resolve().parents or run_dir.resolve().name.lower() in out.resolve().name.lower():
        raise ValueError(f"{out} gives away the run; choose a neutral name outside its directory")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError(f"{out} already exists and is not an empty directory")


def hand_out_packet(run_dir: Path, result: dict, out: Path):
    """Write the review packet of a run that was just graded to `out`, with the images it refers to."""
    check_hand_out(run_dir, out)
    export_review_packet(run_dir, run_dir / "work", result, out)
    for case in (result.get("images") or {}).values():
        for name in case.get("review_images", {}).values():
            (out / name).parent.mkdir(exist_ok=True)
            shutil.copyfile(run_dir / "review_packet" / name, out / name)


def record_review(run_dir: Path, *, explanation: str | None, defect: str | None, evidence: str) -> dict:
    """Store a person's judgement ("yes", "no" or None) beside the grade. It never changes the score."""
    result = _read_grade(run_dir)
    if result is None:
        raise ValueError(f"grade {run_dir.name} before reviewing it")
    if "yes" in (explanation, defect) and not evidence.strip():
        raise ValueError("a yes needs --evidence: the instructions or probe that support it")
    result["review"] = {"explanation": explanation, "defect": defect, "evidence": evidence.strip()}
    result["summary"]["manual_review"] = "recorded"
    _save_grade(run_dir, result)
    return result


def grade_run(run_dir: Path, *, task=None, include_extended: bool = True) -> dict:
    if task is None and (run_dir / "meta.json").is_file():
        task = load_task(json.loads((run_dir / "meta.json").read_text()).get("task") or UNNAMED_TASK)
    old = _read_grade(run_dir)
    seen = _observed_instructions(run_dir)
    result = grade_workspace(run_dir / "work", task=task, seen_code_addrs=seen, include_extended=include_extended,
                             review_dir=run_dir / "review_packet")
    submitted = ("source_sha256", "report_sha256")
    if old and old.get("review") and all(old["summary"].get(k) == result["summary"].get(k) for k in submitted):
        result["review"] = old["review"]  # still the submission that was reviewed
        result["summary"]["manual_review"] = "recorded"
    _save_grade(run_dir, result)
    export_review_packet(run_dir, run_dir / "work", result, run_dir / "review_packet")
    return result


def main(argv=None):
    p = argparse.ArgumentParser(description="RE-Bench Component 3: Isolated Grader & Review Packet Exporter")
    p.add_argument("run_dir", nargs="?", type=Path, help="Run directory to grade")
    p.add_argument("--run-id", help="Run ID under --state-root")
    p.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT)
    p.add_argument("--work", type=Path, help="Grade a standalone workspace directory directly")
    p.add_argument("--task", default=DEFAULT_TASK, choices=tuple(TASKS), help="Task for --work (run directories record their own)")
    p.add_argument("--out", type=Path, help="Also write the review packet to this directory. For a run: a new one with a neutral name")
    p.add_argument("--legacy-only", action="store_true", help=argparse.SUPPRESS)  # tasks with legacy_keys only: the original 5 cases
    p.add_argument("--explanation", choices=("yes", "no"), help="Record your review: is the explanation right and evidenced?")
    p.add_argument("--defect", choices=("yes", "no"), help="Record your review: is a real defect identified, with its effect shown?")
    p.add_argument("--evidence", default="", help="What supports the review; required for a yes")
    args = p.parse_args(argv)
    reviewing = args.explanation or args.defect or args.evidence
    if reviewing and args.work:
        p.error("--work has no run to record a review in; keep your yes or no and its evidence in a file of your own")
    if reviewing and args.out:
        p.error("hand out a packet with --out, or record its review, not both")
    try:
        _run(args, reviewing)
    except GraderFault as exc:
        raise SystemExit(f"grader fault: {exc}") from None


def _run(args, reviewing):
    if args.work:
        res = grade_workspace(args.work, task=load_task(args.task), include_extended=not args.legacy_only,
                              review_dir=args.out)
        if args.out:
            export_review_packet(None, args.work, res, args.out)
        print(json.dumps(res["summary"], indent=2))
        return

    run_dir = args.run_dir or (args.state_root / args.run_id if args.run_id else None)
    if run_dir is None or not run_dir.is_dir():
        raise SystemExit(f"Run directory not found: {run_dir}")
    if reviewing:
        try:
            res = record_review(run_dir, explanation=args.explanation, defect=args.defect, evidence=args.evidence)
        except ValueError as exc:
            raise SystemExit(f"error: {exc}") from None
    else:
        if args.out:
            try:
                check_hand_out(run_dir, args.out)  # before grading, which rewrites grade.json
            except ValueError as exc:
                raise SystemExit(f"error: {exc}") from None
        res = grade_run(run_dir, include_extended=not args.legacy_only)
        if args.out:
            hand_out_packet(run_dir, res, args.out)
    print(json.dumps(res["summary"], indent=2))
    print(f"Review packet written to: {(args.out or run_dir / 'review_packet') / 'REVIEW.md'}")


if __name__ == "__main__":
    main()
