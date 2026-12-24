"""Agent harness adapters: how to start one CLI and read its output.

The runner and sandbox own bwrap, sockets, `/work`, the model proxy, limits and the
event journal. An adapter supplies only the guest command, its environment and read-only
files, and turns the CLI's own output into `ToolEvent`s.

`tests/test_ready.py` exercises OpenCode through the runner and sandbox.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from shutil import which
from subprocess import run
from tempfile import TemporaryDirectory
from typing import Literal, Protocol

from .sandbox import RESERVED_NAMES


@dataclass(frozen=True)
class Launch:
    argv: tuple[str, ...]  # guest command; an argument equal to "@task" becomes the prompt
    env: dict[str, str]  # the sandbox sets HOME, USER and SHELL itself
    ro_binds: tuple[tuple[Path, str], ...]  # (host path, guest path): CLI binary, runtime and config


@dataclass(frozen=True)
class ToolEvent:
    """One finished tool call, as reported by the CLI."""

    id: str
    tool: str
    input: dict
    status: Literal["completed", "error"]
    output: str


class HarnessAdapter(Protocol):
    name: str
    vision: bool  # False if PNG reads never reach the model: unsuitable for vision tasks

    def version(self) -> str:
        """Version of the CLI that `launch` starts. Raises if it cannot be run."""

    def launch(self, ipc: Path, *, port: int, context: int, native_model_id: str) -> Launch:
        """Describe the guest command. The model API is at http://127.0.0.1:<port>/v1.

        Config files may be written into `ipc`, a private host directory for this run. The
        runner uses the names task, sample, model, shell, ida and emu there.
        """

    def parse_event(self, line: bytes) -> ToolEvent | None:
        """Parse one stdout line. None for anything but a finished tool call; must not raise."""

    def is_compaction(self, messages: list[dict]) -> bool:
        """Whether a model request is the CLI summarizing its own history."""


class OpenCodeAdapter:
    """OpenCode standalone, with its stock build agent and model-specific tools."""

    name = "opencode"
    vision = True
    tested_versions = {"2.6.7"}

    DEFAULT_CLI = Path(os.environ.get("RE_BENCH_OPENCODE") or which("opencode") or "opencode").resolve()
    ENV = {
        "NO_COLOR": "1",
        "DO_NOT_TRACK": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_TELEMETRY": "1",
    }
    SUMMARY_PREFIXES = (
        "You MUST summarize the conversation above into a structured summary",
        "Update the existing checkpoint in the conversation above",
    )
    SUMMARY_RETRY = "The previous response did not fill in the required summary template."

    def __init__(self, cli_path: Path = DEFAULT_CLI):
        self.cli_path = cli_path

    def version(self) -> str:
        # Even `--version` creates state directories, so keep it out of the real home.
        with TemporaryDirectory(prefix="re_bench_home_") as home:
            proc = run(
                [str(self.cli_path), "--version"],
                env={"PATH": "/usr/bin", "HOME": home, **self.ENV},
                cwd=home, capture_output=True, text=True, timeout=30,
            )
        found = re.search(r"\d+\.\d+\.\d+\S*", proc.stdout)
        if proc.returncode != 0 or not found:
            raise RuntimeError(f"cannot read the OpenCode version from {self.cli_path}: "
                               f"exit {proc.returncode}, {(proc.stdout + proc.stderr)[:200]!r}")
        return found[0]

    def launch(self, ipc: Path, *, port: int, context: int, native_model_id: str) -> Launch:
        config = ipc / "config"
        settings = self.config(port, context, native_model_id)
        config.write_text(json.dumps(settings, separators=(",", ":")))
        return Launch(
            argv=(
                "/opencode", "run", "--standalone", "--format", "json",
                "--title", "RE-Bench", "--agent", "build", "--model", settings["model"],
                "@task",
            ),
            env=dict(self.ENV),
            ro_binds=(
                (self.cli_path, "/opencode"),
                (config, "/home/test/.config/opencode/opencode.json"),
            ),
        )

    def parse_event(self, line: bytes) -> ToolEvent | None:
        try:
            row = json.loads(line.decode(errors="replace"))
        except ValueError:
            return None
        if not isinstance(row, dict) or row.get("type") != "tool_use":
            return None
        part = row.get("part")
        state = part.get("state") if isinstance(part, dict) else None
        status = state.get("status") if isinstance(state, dict) else None
        if status not in ("completed", "error"):
            return None
        output = state.get("output") if status == "completed" else state.get("error", "")
        return ToolEvent(
            id=part.get("id"),
            tool=part.get("tool"),
            input=state.get("input"),
            status=status,
            output=output if isinstance(output, str) else json.dumps(output),
        )

    def is_compaction(self, messages: list[dict]) -> bool:
        if not messages or messages[-1].get("role") != "user":
            return False
        content = messages[-1].get("content")
        return isinstance(content, str) and content.startswith((*self.SUMMARY_PREFIXES, self.SUMMARY_RETRY))

    @staticmethod
    def config(port: int, context: int, native_model_id: str) -> dict:
        """Allow normal /work subdirectories and vision; deny reserved paths and other providers."""
        # OpenCode matches literal case on Linux. Cover conventional spellings
        # here; the sandbox checks every casing at the file exchange boundary.
        reserved_names = set(RESERVED_NAMES)
        for name in RESERVED_NAMES:
            stem, _, ext = name.rpartition(".")
            if stem:
                reserved_names.update(f"{s}.{e}" for s in (stem, stem.upper(), stem.capitalize())
                                      for e in (ext, ext.upper()))
        # V2 '*' spans slashes. Internal paths are relative; external paths absolute.
        reserved = [*sorted(reserved_names), ".*"]
        # OpenCode advertises its own private output files for background and
        # truncated commands. Each attempt has a fresh /home; commands never see it.
        outputs = "/home/test/.local/share/opencode/shell/"
        return {
            "model": f"local/{native_model_id}",
            "providers": {
                "local": {
                    "name": "Local",
                    "package": "@opencode/ai/providers/openai-compatible",
                    "settings": {
                        "baseURL": f"http://127.0.0.1:{port}/v1",
                        "encoding": "none",
                        "headerTimeout": False,
                        "chunkTimeout": False,
                    },
                    "models": {
                        native_model_id: {
                            "name": native_model_id,
                            "capabilities": {"tools": True, "input": ["text", "image"]},
                            "limit": {"context": context, "input": context, "output": context},
                        }
                    },
                }
            },
            "shell": "/tools/bash",
            "snapshots": False,
            "update": "disable",
            "share": "disabled",
            "formatter": False,
            "lsp": False,
            "compaction": {
                "auto": True,
                "background": False,
                "buffer": "25%",
                "keep": {"tokens": 15000},
            },
            "policies": [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {"action": "provider.use", "resource": "local", "effect": "allow"},
            ],
            "permissions": [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "external_directory", "resource": "*", "effect": "deny"},
                {"action": "external_directory", "resource": "/tmp/opencode/*", "effect": "allow"},
                {"action": "read", "resource": "*", "effect": "allow"},
                {"action": "write", "resource": "*", "effect": "allow"},
                {"action": "edit", "resource": "*", "effect": "allow"},
                {"action": "shell", "resource": "*", "effect": "allow"},
                *(
                    {"action": action, "resource": resource, "effect": "deny"}
                    for action in ("read", "write", "edit")
                    for name in reserved
                    for resource in (name, f"*/{name}", f"{name}/*", f"*/{name}/*")
                ),
                # OpenCode normalizes /work to ".", which also matches the dotfile deny.
                {"action": "read", "resource": ".", "effect": "allow"},
                {"action": "external_directory", "resource": outputs + "*/*", "effect": "allow"},
                {"action": "read", "resource": outputs + "*/sh_*.out", "effect": "allow"},
                {"action": "read", "resource": outputs + "*/*/*", "effect": "deny"},
                {"action": "read", "resource": outputs + ".*/*", "effect": "deny"},
            ],
        }


HARNESSES = {"opencode": OpenCodeAdapter}
DEFAULT_HARNESS = "opencode"


def load_harness(name: str) -> HarnessAdapter:
    if name not in HARNESSES:
        raise ValueError(f"unknown harness: {name!r} (known: {', '.join(HARNESSES)})")
    return HARNESSES[name]()
