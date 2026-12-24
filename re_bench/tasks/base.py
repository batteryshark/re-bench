"""Task protocol shared by the runner, proctor and grader."""
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class TaskKind:
    name: str
    brokers: frozenset[str]  # subset of {"ida", "emu"}: only these are started and mounted
    milestones: tuple[tuple[str, str], ...]  # ordered (key, label)


X86_RE = TaskKind(
    name="x86_re",
    brokers=frozenset({"ida", "emu"}),
    milestones=(
        ("mapped_binary", "Mapped binary"),
        ("inspected_sample", "Inspected /sample"),
        ("reached_loader_decoder", "Located loader/decoder"),
        ("reached_entropy_quant", "Inspected Huffman/quant"),
        ("reached_idct", "Inspected IDCT"),
        ("reached_color_scatter", "Inspected color/scatter"),
        ("emulated_original_code", "Emulated original x86 code"),
        ("wrote_notes", "Maintained NOTES.md"),
        ("wrote_prototype", "Wrote prototype script"),
        ("rendered_png", "Rendered PNG preview"),
        ("inspected_preview_image", "Viewed preview with vision"),
        ("wrote_answer_c", "Wrote answer.c"),
        ("wrote_submit_json", "Wrote submit.json"),
    ),
)

BINARY_CONTAINER = TaskKind(
    name="binary_container",
    brokers=frozenset(),
    milestones=(
        ("inspected_sample", "Inspected /sample"),
        ("wrote_notes", "Maintained NOTES.md"),
        ("wrote_prototype", "Wrote prototype script"),
        ("wrote_answer_c", "Wrote answer.c"),
        ("wrote_submit_json", "Wrote submit.json"),
    ),
)

BUG_REPAIR = TaskKind(
    name="bug_repair",
    brokers=frozenset(),
    milestones=(
        ("inspected_repo", "Inspected repository"),
        ("ran_tests", "Ran test suite"),
        ("wrote_notes", "Maintained NOTES.md"),
        ("wrote_patch", "Wrote fix.patch"),
        ("wrote_submit_json", "Wrote submit.json"),
    ),
)


@dataclass(frozen=True)
class TaskSpec:
    name: str
    description: str
    visible_sample: bytes
    visible_sample_name: str
    emu_image: bytes
    prompt_body: str
    open_ida: Callable  # contextmanager yielding `ask(req) -> reply`
    build_oracle: Callable  # () -> dict[case_name, (input_bytes, expected)]
    check_citations: Callable | None = None
    milestones_fn: Callable | None = None
    kind: TaskKind = X86_RE
    initial_files: tuple[tuple[str, bytes], ...] = ()  # (path under /work, content), seeded at session start
    legacy_keys: tuple[str, ...] = ()


def image_milestones(event_kind: str, payload: dict, work_files: dict[str, int]) -> set[str]:
    """Actions common to the x86 picture tasks; code ranges belong to each target."""
    hits = set()
    if event_kind == "ida":
        op = payload.get("request", {}).get("op")
        if op == "map":
            hits.add("mapped_binary")
        elif op == "sample":
            hits.add("inspected_sample")
    elif event_kind == "emu":
        reply = payload.get("reply", {})
        if "error" not in reply and reply.get("steps", 0) > 0:
            hits.add("emulated_original_code")
    elif event_kind == "shell_start" and "/sample" in payload.get("command", ""):
        hits.add("inspected_sample")
    elif event_kind == "preview_read":
        hits.add("inspected_preview_image")

    for name in work_files:
        low = name.lower()
        if low == "notes.md":
            hits.add("wrote_notes")
        if low.endswith(".py") and low != "ida.py":
            hits.add("wrote_prototype")
        if low.endswith(".png"):
            hits.add("rendered_png")
        if low == "answer.c":
            hits.add("wrote_answer_c")
        if low == "submit.json":
            hits.add("wrote_submit_json")
    return hits
