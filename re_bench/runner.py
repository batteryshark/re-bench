"""Run one agent in isolation, recording requests, tool results and incidents."""
import argparse
from base64 import b64decode
from contextlib import ExitStack, nullcontext
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
from socketserver import StreamRequestHandler, UnixStreamServer
import struct
import sys
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import monotonic, time

from . import method, ready, sandbox
from .gym_bridge import GymMirror
from .harness import DEFAULT_HARNESS, HARNESSES, HarnessAdapter, load_harness
from .server import ModelServer, ServerConfig, ThermalAbort
from .tasks import TASKS, load_task
from .tools.emu_broker import EmuHandler, Emulator
from .tools.ida_broker import IdaHandler

DEFAULT_STATE_ROOT = Path.home() / ".local/state/re-bench"
MAX_POST_BYTES = 100 << 20


def _oracle_sha256(task) -> str:
    """Hash every hidden case and its expected result; only the hash leaves the oracle."""
    digest = sha256()
    for name, (data, expected) in sorted(task.build_oracle().items()):
        digest.update(repr((name, data, expected)).encode())
    return digest.hexdigest()


def _strip_reasoning_sse(packet: bytes, emit_delta, tool_fragments: list) -> bytes:
    """Record thinking/output/usage deltas and strip `reasoning_content` before delivery to the agent CLI."""
    if not packet.startswith(b"data: "):
        return packet
    payload = packet[6:].strip()
    if payload == b"[DONE]":
        return packet
    row = json.loads(payload)
    changed = False
    for choice in row.get("choices") or []:
        delta = choice.get("delta") or {}
        for key in ("reasoning_content", "content"):
            text = delta.get(key)
            if text:
                emit_delta(key, text)
        if "reasoning_content" in delta:
            del delta["reasoning_content"]
            changed = True
        for tc in delta.get("tool_calls") or []:
            idx = tc.get("index", 0)
            while len(tool_fragments) <= idx:
                tool_fragments.append({"id": "", "name": "", "arguments": ""})
            if tc.get("id"):
                tool_fragments[idx]["id"] = tc["id"]
                emit_delta("tool_id", tc["id"])
            fn = tc.get("function") or {}
            if fn.get("name"):
                tool_fragments[idx]["name"] += fn["name"]
            if fn.get("arguments"):
                tool_fragments[idx]["arguments"] += fn["arguments"]
        if choice.get("finish_reason"):
            emit_delta("finish_reason", choice["finish_reason"])
    if row.get("error"):
        emit_delta("sse_error", row["error"])
        return packet
    if row.get("usage"):
        emit_delta("usage", row["usage"])
    if row.get("timings"):
        emit_delta("timings", row["timings"])
    if changed:
        return b"data: " + json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n\n"
    return packet


class _UnixServer(UnixStreamServer):
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        self.session.fault("gpu" if isinstance(error, ThermalAbort) else Path(self.server_address).name, error)


class _ProviderHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.session.handle_completion(self)

    def log_message(self, *_):
        pass


class _ShellHandler(StreamRequestHandler):
    def handle(self):
        try:
            raw = self.rfile.readline(1 << 20)
            args = json.loads(raw.decode())
        except (OSError, ValueError):
            return
        session = self.server.session
        try:
            result = session.handle_shell(args)
        except Exception as exc:
            session.fault("shell", exc)
            result = [125, "", sandbox.FAULT_NOTE]
        try:
            self.wfile.write((json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
        except OSError:
            pass


class Session:
    """Single clean run lifecycle: brokers, proxy, agent CLI, and event journal."""

    def __init__(
        self,
        *,
        run_dir: Path,
        run_id: str,
        task,
        server: ModelServer,
        ida_ask=None,
        ida_layout: dict | None = None,
        emulator: Emulator | None = None,
        temperature: float = 0.0,
        seed: int = 42,
        reasoning_effort: str = "high",
        shell_timeout_s: float = 120.0,
        shell_cpu_s: int = 60,
        max_calls: int | None = None,
        harness: HarnessAdapter | None = None,
        proxy_port: int = 18705,
        mirror_gym: bool = False,
        native_model_id: str | None = None,
        guidance: str = "none",
        guidance_text: str = "",
        environment: dict | None = None,
        retry_of: str | None = None,
        reason: str | None = None,
        doctor: bool = False,
    ):
        self.run_dir = run_dir
        self.run_id = run_id
        self.task = task
        self.server = server
        self.ida_ask = ida_ask
        self.ida_layout = ida_layout
        self.emulator = emulator
        self.temperature = temperature
        self.seed = seed
        self.reasoning_effort = reasoning_effort
        self.shell_timeout_s = shell_timeout_s
        self.shell_cpu_s = shell_cpu_s
        self.max_calls = max_calls
        self.harness = harness or load_harness(DEFAULT_HARNESS)
        self.proxy_port = proxy_port
        self.native_model_id = native_model_id or server.cfg.model_alias
        self.doctor = doctor
        self.attempt = None
        self.environment = environment or {}

        self.work = run_dir / "work"
        self.calls_dir = run_dir / "calls"
        self.previews_dir = run_dir / "previews"
        self.work.mkdir(parents=True, exist_ok=True)
        self.work.chmod(0o700)
        self.calls_dir.mkdir(parents=True, exist_ok=True)
        self.previews_dir.mkdir(parents=True, exist_ok=True)
        sandbox.seed_workspace(self.work, task.initial_files)

        self.assignment = task.prompt_body.rstrip()
        if self.environment:
            self.assignment += "\n\n" + self.environment["text"]
        if guidance_text:
            self.assignment += "\n\n" + guidance_text
        self.lock = Lock()
        self.calls = 0
        self.tool_origins: dict[str, int | None] = {}
        self.total_completion_tokens = 0
        self.total_prompt_tokens = 0
        self.usage_calls = 0
        self.limit_reached = False
        self.last_model_error = None
        self.compactions = 0
        self.restorations = 0
        self.seen_previews: set[str] = set()
        self.milestones: set[str] = set()
        self.last_client_sha: str | None = None
        self.last_call_failed: bool = False
        self.same_req_retries: int = 0
        self.last_err_sig: str | None = None
        self.err_sig_streak: int = 0
        self.error: str | None = None
        self.proc = None
        self.ipc: Path | None = None
        self._log = None

        self.meta = {
            "task": task.name,
            "model": server.cfg.model_alias,
            "model_alias": server.cfg.model_alias,
            "native_model_id": self.native_model_id,
            "context": server.cfg.ctx_size,
            "max_calls": max_calls,
            "temperature": temperature,
            "seed": seed,
            "reasoning_effort": reasoning_effort,
            "ubatch": server.cfg.ubatch_size if server.managed else None,
            "retry_of": retry_of,
            "reason": reason,
            "environment": self.environment,
            "guidance": guidance,
            "guidance_text": guidance_text,
            "guidance_sha256": sha256(guidance_text.encode()).hexdigest() if guidance_text else None,
            "assignment": self.assignment,
            "assignment_sha256": sha256(self.assignment.encode()).hexdigest(),
            "emu_image_sha256": emulator.image_sha256 if emulator else None,
            "harness": self.harness.name,
            "harness_version": self.environment.get("harness_version") or self.harness.version(),
            "sample_sha256": sha256(task.visible_sample).hexdigest(),
            "oracle_sha256": _oracle_sha256(task),
        }
        if task.initial_files:
            self.meta["initial_files_sha256"] = sha256(repr(sorted(task.initial_files)).encode()).hexdigest()
        self.save_meta()
        if task.visible_sample and task.visible_sample_name:
            (run_dir / Path(task.visible_sample_name).name).write_bytes(task.visible_sample)
        self.gym = (
            GymMirror(run_dir / "gym", run_id, context_limit=server.cfg.ctx_size, session_meta=self.meta)
            if mirror_gym
            else None
        )
        self.started_at = monotonic()  # after the hashing above, which can take seconds

    def save_meta(self):
        path = self.run_dir / "meta.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.meta, indent=2) + "\n")
        tmp.replace(path)

    def record(self, kind: str, payload):
        now = monotonic() - self.started_at
        row = {"t": round(now, 3), "ts": round(time(), 3), "kind": kind, "data": payload}
        with self.lock:
            if self._log is not None:
                self._log.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            if self.task.milestones_fn is not None and isinstance(payload, dict):
                wf = sandbox.workspace_summary(self.work) if kind in ("shell_end", "workspace", "tool_result") else {}
                new_m = self.task.milestones_fn(kind, payload, wf) - self.milestones
                if new_m:
                    self.milestones.update(new_m)
                    if self._log is not None:
                        mrow = {"t": round(now, 3), "ts": round(time(), 3), "kind": "milestone",
                                "data": {"added": sorted(new_m), "all": sorted(self.milestones)}}
                        self._log.write(json.dumps(mrow, ensure_ascii=False, separators=(",", ":")) + "\n")

    def fault(self, component: str, error):
        if self.error:
            return
        component = getattr(error, "component", component)
        self.error = f"{component}: {error}"
        self.record("env_fault", {"component": component, "error": str(error)})
        if self.proc and self.proc.poll() is None:
            self.proc.kill()

    def record_ida(self, req: dict, pages: list):
        self.record("ida", {"call": self.calls, "request": req, "pages": pages})

    def record_emu(self, req: dict, reply: dict):
        # Keep events compact by capping large hex payloads in the journal summary
        compact_reply = {k: v for k, v in reply.items() if k != "reads"}
        if "reads" in reply:
            compact_reply["read_addrs"] = {k: len(v) // 2 for k, v in reply["reads"].items()}
        self.record("emu", {"call": self.calls, "request": req, "reply": compact_reply})

    def _inspect_attachments(self, messages: list, call: int):
        """Log and archive any PNG images attached by the agent CLI's native `read`."""
        for m in messages:
            content = m.get("content")
            if not isinstance(content, list):
                continue
            path_hint = ""
            for part in content:
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    path_hint = part["text"]
                elif part.get("type") == "image_url":
                    url = (part.get("image_url") or {}).get("url", "")
                    if not url.startswith("data:image/png;base64,"):
                        continue
                    try:
                        png = b64decode(url.split(",", 1)[1], validate=True)
                    except ValueError:
                        continue
                    digest = sha256(png).hexdigest()
                    if digest in self.seen_previews:
                        continue
                    self.seen_previews.add(digest)
                    w = h = 0
                    if len(png) >= 24 and png[:8] == b"\x89PNG\r\n\x1a\n":
                        w, h = struct.unpack_from(">II", png, 16)
                    dest = self.previews_dir / f"{digest[:16]}.png"
                    if not dest.exists():
                        dest.write_bytes(png)
                    info = {"call": call, "path": path_hint, "width": w, "height": h,
                            "bytes": len(png), "sha256": digest, "saved": str(dest)}
                    self.record("preview_read", info)
                    if self.gym:
                        self.gym.save_preview(png, path=path_hint or "preview.png", width=w, height=h, call=call)

    def handle_shell(self, args: list) -> list:
        if len(args) != 3 or args[0] != "-c" or not all(isinstance(a, str) for a in args):
            raise ValueError("expected command and working directory from the shell adapter")
        _, command, cwd = args
        call = self.calls
        self.record("shell_start", {"call": call, "command": command, "cwd": cwd})
        t0 = monotonic()
        result = self.attempt.run_shell(command, cwd=cwd, timeout_s=self.shell_timeout_s, cpu_s=self.shell_cpu_s)
        dt = round(monotonic() - t0, 3)
        wf = sandbox.workspace_summary(self.work)
        self.record("shell_end", {
            "call": call,
            "status": result[0],
            "elapsed_s": dt,
            "stdout_len": len(result[1]),
            "stderr_len": len(result[2]),
            "work_files": wf,
        })
        if result[0] and self.environment and not self.doctor:
            if result[0] in (126, 127) or ready.tools_changed(self.environment):
                self.recheck()
        return result

    def recheck(self):
        try:
            ready.check(self.task, self.harness, self.native_model_id, self.server.cfg.ctx_size, self.shell_timeout_s)
        except Exception as exc:
            self.fault("readiness", exc)
        else:
            self.record("env_check", {"call": self.calls, "ok": True})

    def _note_tool_id(self, tool_id, call: int):
        # Register before forwarding the SSE packet: the CLI can finish a tool
        # before the response stream closes. Reuse across calls is ambiguous.
        if isinstance(tool_id, str) and tool_id:
            previous = self.tool_origins.get(tool_id, call)
            self.tool_origins[tool_id] = call if previous == call else None

    def handle_completion(self, handler: BaseHTTPRequestHandler):
        if self.server.monitor:
            try:
                self.server.monitor.check()
            except ThermalAbort as exc:
                self.fault("gpu", exc)
                handler.send_error(503, str(exc))
                return

        if self.max_calls is not None and self.calls >= self.max_calls:
            self.limit_reached = True
            self.record("stop", {"reason": "max_calls", "calls": self.calls})
            handler.send_error(400, f"max_calls ({self.max_calls}) reached")
            return

        n = int(handler.headers.get("Content-Length", "0"))
        if not 0 < n <= MAX_POST_BYTES:
            handler.send_error(413, "request too large")
            return
        raw = handler.rfile.read(n)
        req = json.loads(raw.decode())
        messages = req.get("messages") or []
        purpose = "compaction" if self.harness.is_compaction(messages) else "candidate"
        if purpose == "compaction":
            self.compactions += 1

        self.calls += 1
        call = self.calls
        call_dir = self.calls_dir / str(call)
        call_dir.mkdir(parents=True, exist_ok=True)
        (call_dir / "client.json").write_bytes(raw)
        self._inspect_attachments(messages, call)

        systems = [m["content"] for m in messages if m["role"] == "system"]
        tools = req.get("tools") or []
        schemas = json.dumps(tools, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        prompt = {
            "system_sha256": sha256("\n".join(systems).encode()).hexdigest() if systems else None,
            "tools_sha256": sha256(schemas.encode()).hexdigest(),
            "tools": [t["function"]["name"] for t in tools],
        }
        if self.harness.name == "opencode" and req.get("model") != self.native_model_id:
            raise ValueError(f"OpenCode selected {req.get('model')!r}; expected {self.native_model_id!r}")
        if call == 1:
            self.meta.update(prompt)
            self.save_meta()

        # Detect identical-request retry after a server/parse error (e.g. peg-native 500)
        # and jitter temperature/seed on that retry so greedy decoding never loops identically.
        client_sha = sha256(raw).hexdigest()
        eff_temp = self.temperature
        eff_seed = self.seed
        if client_sha == self.last_client_sha and self.last_call_failed:
            self.same_req_retries += 1
            eff_temp = round(min(0.45, max(self.temperature, 0.15) + 0.05 * (self.same_req_retries - 1)), 2)
            eff_seed = self.seed + self.same_req_retries
            self.record("retry_jitter", {
                "call": call,
                "retry": self.same_req_retries,
                "temperature": eff_temp,
                "seed": eff_seed,
            })
        else:
            self.same_req_retries = 0
            if self.err_sig_streak >= 3:
                eff_temp = round(max(self.temperature, 0.25), 2)
                eff_seed = self.seed + call
                self.record("loop_jitter", {
                    "call": call,
                    "streak": self.err_sig_streak,
                    "temperature": eff_temp,
                    "seed": eff_seed,
                })
                self.err_sig_streak = 0
        self.last_client_sha = client_sha
        self.last_call_failed = False
        self.last_model_error = None

        # Normalize upstream settings cleanly
        upstream_req = dict(req)
        # OpenCode replaces the user's task with a lossy checkpoint during compaction.
        # Keep its system text, summary and tool history intact. Put the original user
        # message back on every resumed turn where the CLI no longer supplies it.
        restored = self.compactions > 0 and purpose == "candidate" and not any(
            m["role"] == "user" and m.get("content") == self.assignment for m in messages
        )
        if restored:
            first = next((i for i, m in enumerate(messages) if m["role"] != "system"), len(messages))
            upstream_req["messages"] = [
                *messages[:first], {"role": "user", "content": self.assignment}, *messages[first:]
            ]
            self.restorations += 1
        upstream_req.pop("max_completion_tokens", None)
        upstream_req["model"] = self.server.cfg.model_alias
        upstream_req["temperature"] = eff_temp
        upstream_req["seed"] = eff_seed
        upstream_req["stream"] = True
        upstream_req["stream_options"] = {"include_usage": True}
        upstream_req["parallel_tool_calls"] = True
        if self.reasoning_effort:
            upstream_req["reasoning_effort"] = self.reasoning_effort
            upstream_req["chat_template_kwargs"] = {"reasoning_effort": self.reasoning_effort}

        probe_bytes = json.dumps(upstream_req, ensure_ascii=False, separators=(",", ":")).encode()
        prompt_count = self.server.count_tokens(probe_bytes)
        ctx = self.server.cfg.ctx_size
        if prompt_count is not None:
            room = max(0, ctx - prompt_count - 1)
            if room == 0:
                self.record("context_full", {"call": call, "prompt_tokens": prompt_count, "context": ctx})
                body = json.dumps({
                    "error": {
                        "code": "context_length_exceeded",
                        "type": "invalid_request_error",
                        "message": f"This model's maximum context length is {ctx} tokens. However, your messages resulted in {prompt_count} tokens.",
                    }
                }).encode()
                handler.send_response(400)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)
                return
            upstream_req["max_tokens"] = room
        else:
            room = None

        if self.server.monitor:
            self.server.monitor.cool_if_hot(
                self.server.cfg.cool_above_c,
                self.server.cfg.cool_target_c,
                self.server.cfg.cool_max_wait_s,
                on_wait=lambda s: self.record("cooling", {"call": call, **s}),
            )

        eff_bytes = json.dumps(upstream_req, ensure_ascii=False, separators=(",", ":")).encode()
        (call_dir / "effective.json").write_bytes(eff_bytes)
        self.record("request", {"call": call, "purpose": purpose, "prompt_est": prompt_count, "room": room,
                                "assignment_restored": restored, "temperature": eff_temp, "seed": eff_seed,
                                "native_model_id": req.get("model"), "model_alias": upstream_req["model"], **prompt})
        if self.gym:
            self.gym.emit("notice", f"{purpose.title()} · call {call}", call=call, purpose=purpose)

        # Forward to model server and stream SSE back to the agent CLI
        t0 = monotonic()
        thinking_buf: list[str] = []
        content_buf: list[str] = []
        tool_fragments: list[dict] = []
        finish_reason = None
        usage = None
        timings = None
        sse_error = None

        def emit_delta(k, v):
            nonlocal finish_reason, usage, timings, sse_error
            if k == "reasoning_content":
                thinking_buf.append(v)
            elif k == "content":
                content_buf.append(v)
            elif k == "tool_id":
                self._note_tool_id(v, call)
            elif k == "finish_reason":
                finish_reason = v
            elif k == "usage":
                usage = v
            elif k == "timings":
                timings = v
            elif k == "sse_error":
                sse_error = v

        conn = HTTPConnection(self.server.host, self.server.port, timeout=None)
        try:
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=eff_bytes,
                headers={"Content-Type": "application/json", "Content-Length": str(len(eff_bytes))},
            )
            resp = conn.getresponse()
            if resp.status != 200:
                err_body = resp.read()
                self.last_call_failed = True
                self.last_model_error = f"HTTP {resp.status} during {purpose} call {call}"
                self.record("upstream_error", {"call": call, "status": resp.status, "body": err_body[:500].decode(errors="replace")})
                handler.send_response(resp.status)
                handler.send_header("Content-Type", resp.getheader("Content-Type", "application/json"))
                handler.send_header("Content-Length", str(len(err_body)))
                handler.end_headers()
                handler.wfile.write(err_body)
                return

            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()

            with (call_dir / "upstream.sse").open("wb") as raw_sse:
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    raw_sse.write(line)
                    # Skip SSE heartbeat comments (e.g. ":\n\n")
                    if line.startswith(b":"):
                        sep = resp.readline()
                        raw_sse.write(sep)
                        continue
                    if line.startswith(b"data: "):
                        sep = resp.readline()
                        raw_sse.write(sep)
                        packet = line + sep
                        out_packet = _strip_reasoning_sse(packet, emit_delta, tool_fragments)
                        handler.wfile.write(out_packet)
                        handler.wfile.flush()
                        if line[6:].strip() == b"[DONE]":
                            break
        except OSError as exc:
            self.last_call_failed = True
            self.last_model_error = f"call {call} stream error: {exc}"
            self.record("upstream_error", {"call": call, "error": self.last_model_error})
            if isinstance(exc, ConnectionRefusedError):
                self.fault("model_server", self.last_model_error)
            return
        finally:
            conn.close()

        if sse_error is not None or finish_reason is None:
            self.last_call_failed = True
            self.last_model_error = f"call {call} stream ended without a valid completion"
            if sse_error is not None:
                self.record("upstream_error", {"call": call, "sse_error": sse_error})

        dt = round(monotonic() - t0, 3)
        thinking_text = "".join(thinking_buf)
        content_text = "".join(content_buf)
        if thinking_text:
            self.record("thinking", {"call": call, "chars": len(thinking_text), "preview": thinking_text[:600]})
            if self.gym:
                self.gym.emit("thinking", f"Thinking · call {call}", thinking_text, call=call)
        if content_text:
            self.record("output", {"call": call, "text": content_text})
            if self.gym:
                self.gym.emit("output", f"Assistant · call {call}", content_text, call=call)
        if tool_fragments:
            self.record("tool_calls", {"call": call, "calls": tool_fragments})
        # The finish reason can arrive without a final token-count packet.
        # Keep partial counts for the journal, but only sum complete pairs.
        if isinstance(usage, dict):
            for key in ("prompt_tokens", "completion_tokens"):
                if type(usage.get(key)) is not int or usage[key] < 0:
                    usage[key] = None
            if usage["prompt_tokens"] is not None and usage["completion_tokens"] is not None:
                self.total_completion_tokens += usage["completion_tokens"]
                self.total_prompt_tokens += usage["prompt_tokens"]
                self.usage_calls += 1
        else:
            usage = None
        self.record("usage", {"call": call, "elapsed_s": dt, "finish": finish_reason,
                              "usage": usage, "timings": timings})
        if self.gym:
            self.gym.emit("metrics", f"Call {call} · {finish_reason or 'unknown'}",
                          call=call, usage=usage, elapsed_s=dt)
        (call_dir / "result.json").write_text(json.dumps({
            "call": call,
            "purpose": purpose,
            "elapsed_s": dt,
            "finish_reason": finish_reason,
            "usage": usage,
            "timings": timings,
            "thinking_chars": len(thinking_text),
            "content": content_text,
            "tool_calls": tool_fragments,
        }, indent=2, ensure_ascii=False) + "\n")

    def _drain_cli_stdout(self):
        try:
            self._read_events()
        except Exception as exc:
            self.fault("harness", exc)

    def _read_events(self):
        for raw in self.proc.stdout:
            received_at_call = self.calls or None
            event = self.harness.parse_event(raw)
            if event is None:
                continue
            call = self.tool_origins.get(event.id) if isinstance(event.id, str) else None
            if event.status == "error":
                sig = json.dumps([event.tool, event.input], sort_keys=True, ensure_ascii=False)
                if sig == self.last_err_sig:
                    self.err_sig_streak += 1
                else:
                    self.last_err_sig = sig
                    self.err_sig_streak = 1
            else:
                self.last_err_sig = None
                self.err_sig_streak = 0
                if event.tool in ("write", "edit", "patch"):
                    self.attempt.publish()
            self.record("tool_result", {
                "call": call,
                "received_at_call": received_at_call,
                "id": event.id,
                "tool": event.tool,
                "input": event.input,
                "status": event.status,
                "output": event.output[:4000],
            })
            if self.gym:
                self.gym.emit("tool", f"{event.tool} · call {call or 'unknown'}",
                              json.dumps(event.input, ensure_ascii=False)[:2000],
                              call=call, received_at_call=received_at_call)
                self.gym.emit("result", f"{event.tool} · {event.status}",
                              event.output[:2000], call=call, received_at_call=received_at_call, status=event.status)

    def _run_cli(self, err_f):
        launch = self.harness.launch(self.ipc, port=self.proxy_port, context=self.server.cfg.ctx_size,
                                     native_model_id=self.native_model_id)
        with sandbox.Attempt(self.ipc, self.work, launch, brokers=self.task.kind.brokers) as self.attempt:
            if self.doctor:
                shared = self.attempt.shared_mounts()
                if shared:
                    raise RuntimeError(f"shared writable mounts: {shared}")
            self.proc = self.attempt.spawn_harness(port=self.proxy_port, max_post=MAX_POST_BYTES, err_file=err_f)
            drain = Thread(target=self._drain_cli_stdout, daemon=True)
            drain.start()
            try:
                return self.proc.wait(timeout=15 if self.doctor else None)
            except KeyboardInterrupt:
                return -2
            finally:
                if self.proc.poll() is None:
                    self.proc.kill()
                    self.proc.wait()
                drain.join(timeout=5)
                if self.proc.stdout:
                    self.proc.stdout.close()
                self.attempt.finish()

    def run(self, *, start_server=False) -> dict:
        with (self.run_dir / "events.jsonl").open("a", buffering=1) as self._log:
            exit_code = None
            component = "model_server"
            try:
                with self.server if start_server else nullcontext():
                    component = "harness"
                    exit_code = self._serve()
                if exit_code == -2:
                    self.record("stop", {"reason": "keyboard_interrupt", "calls": self.calls})
                elif self.last_model_error and not self.limit_reached:
                    self.fault("model_server", self.last_model_error)
                elif not self.calls or (exit_code not in (0, -2) and not self.limit_reached):
                    self.fault("harness", f"{self.harness.name} exited {exit_code}; see {self.harness.name}.stderr")
                if self.environment and not self.doctor and not self.error:
                    self.recheck()
            except Exception as exc:
                self.fault("gpu" if isinstance(exc, ThermalAbort) else component, exc)

            wf = sandbox.workspace_summary(self.work)
            self.record("workspace", {"files": wf})
            status = "interrupted" if exit_code != 0 or self.limit_reached else "complete"
            totals_known = self.calls and self.usage_calls == self.calls
            summary = {
                "run_id": self.run_id,
                "task": self.task.name,
                "status": "infrastructure" if self.error else status,
                "cli_exit": exit_code,
                "error": self.error,
                "calls": self.calls,
                "compaction_calls": self.compactions,
                "assignment_restorations": self.restorations,
                "elapsed_s": round(monotonic() - self.started_at, 3),
                "completion_tokens": self.total_completion_tokens if totals_known else None,
                "prompt_tokens": self.total_prompt_tokens if totals_known else None,
                "usage_calls": self.usage_calls,
                "milestones": sorted(self.milestones),
                "previews_viewed": len(self.seen_previews),
                "work_files": wf,
                "peak_temp_c": self.server.monitor.peak_temp_c if self.server.monitor else None,
                "peak_mem_mib": self.server.monitor.peak_mem_mib if self.server.monitor else None,
            }
            self.record("closed", summary)
            (self.run_dir / "status.json").write_text(json.dumps(summary, indent=2) + "\n")
            if self.gym:
                self.gym.close(summary["status"])
            return summary

    def _serve(self):
        with ExitStack() as stack:
            self.ipc = Path(stack.enter_context(TemporaryDirectory(prefix="re_bench_ipc_")))
            err_f = stack.enter_context((self.run_dir / f"{self.harness.name}.stderr").open("wb"))

            (self.ipc / "task").write_text(self.assignment)
            (self.ipc / "sample").write_bytes(self.task.visible_sample)

            broker_handlers = {"ida": IdaHandler, "emu": EmuHandler}
            for sock_name, handler_cls in (
                ("model", _ProviderHandler),
                *((name, broker_handlers[name]) for name in sorted(self.task.kind.brokers)),
                ("shell", _ShellHandler),
            ):
                srv = stack.enter_context(_UnixServer(str(self.ipc / sock_name), handler_cls))
                srv.session = self
                Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
                stack.callback(srv.shutdown)

            self.record("start", {
                "run_id": self.run_id,
                "task": self.task.name,
                "model": self.server.cfg.model_alias,
                "context": self.server.cfg.ctx_size,
                "ida_layout": self.ida_layout,
            })

            return self._run_cli(err_f)


def main(argv=None):
    p = argparse.ArgumentParser(description="Check the candidate environment or record one reverse-engineering attempt.")
    p.add_argument("--task", default="snake", choices=tuple(TASKS), help="Challenge (default: snake)")
    p.add_argument("--harness", default=DEFAULT_HARNESS, choices=tuple(HARNESSES),
                   help=f"Agent CLI (default: {DEFAULT_HARNESS})")
    p.add_argument("--doctor", action="store_true", help="Exercise the agent and tools offline, then exit")
    p.add_argument("--run-id", help="New directory name for this attempt (required unless --doctor)")
    p.add_argument("--guidance", default="none", metavar="none|example|PATH", help="Optional Markdown method (default: none)")
    p.add_argument("--retry-of", help="ID of a prior attempt (requires --reason)")
    p.add_argument("--reason", help="Why a new attempt was needed (requires --retry-of)")
    p.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT, help="Directory for run artifacts")
    p.add_argument("--server-url", help="Trusted OpenAI-compatible endpoint: http://HOST:PORT")
    p.add_argument("--model", type=Path, default=ServerConfig.model_path, help="GGUF model path")
    p.add_argument("--mmproj", type=Path, default=ServerConfig.mmproj_path, help="Vision mmproj GGUF path (or 'none')")
    p.add_argument("--model-alias", default=ServerConfig.model_alias, help="Model name sent to the server (default: local)")
    p.add_argument("--native-model-id", help="OpenCode model ID for stock instructions and tools (default: --model-alias)")
    p.add_argument("--llama-bin", type=Path, default=ServerConfig.llama_bin, help="llama-server binary path")
    p.add_argument("--ctx", type=int, default=131072, help="Context size (default: 131072)")
    p.add_argument("--ubatch", type=int, default=16, help="Physical microbatch -ub (default: 16)")
    p.add_argument("--batch", type=int, default=512, help="Logical batch -b (default: 512)")
    p.add_argument("--port", type=int, default=8080, help="llama-server port (default: 8080)")
    p.add_argument("--temperature", type=float, default=0.0, help="Sampling temperature (default: 0.0)")
    p.add_argument("--seed", type=int, default=42, help="Sampling seed (default: 42)")
    p.add_argument("--reasoning-effort", default="high", help="Reasoning effort (default: high)")
    p.add_argument("--stop-temp", type=float, default=86.0, help="GPU thermal cutoff C (default: 86)")
    p.add_argument("--cool-above", type=float, default=72.0, help="Pause to cool before prefill if temp > C")
    p.add_argument("--cool-target", type=float, default=64.0, help="Target temp C when cooling")
    p.add_argument("--max-calls", type=int, default=None, help="Optional max LLM calls cap")
    p.add_argument("--shell-timeout", type=float, default=120.0, help="Per-shell wall timeout seconds")
    p.add_argument("--no-gpu-monitor", action="store_true", help="Disable nvidia-smi monitoring")
    p.add_argument("--gym", action="store_true", help="Write Gym-compatible event mirror in <run>/gym/")
    p.add_argument("--auto-grade", action="store_true", help="Automatically run Grader after completion")
    args = p.parse_args(argv)
    if not args.doctor and not args.run_id:
        p.error("supply --run-id NAME for a new attempt, or --doctor to check the environment")
    for name in (args.run_id, args.retry_of):
        if name is not None and (not name or Path(name).name != name or name in (".", "..")):
            p.error("run IDs must be single directory names")
    if bool(args.retry_of) != bool((args.reason or "").strip()):
        p.error("use --retry-of and --reason together")
    if args.ctx <= 0 or args.shell_timeout <= 0 or (args.max_calls is not None and args.max_calls <= 0):
        p.error("--ctx, --shell-timeout and --max-calls must be positive")
    try:
        guidance_text = method.resolve(args.guidance)
    except ValueError as exc:
        p.error(str(exc))
    native_id = args.native_model_id or args.model_alias
    harness = load_harness(args.harness)
    if not args.doctor:
        run_dir = args.state_root / args.run_id
        if run_dir.exists():
            p.error(f"Run directory already exists: {run_dir} (choose a new --run-id)")

    mmproj = None if str(args.mmproj).lower() == "none" else args.mmproj
    srv_cfg = ServerConfig(
        server_url=args.server_url,
        llama_bin=args.llama_bin,
        model_path=args.model,
        mmproj_path=mmproj,
        model_alias=args.model_alias,
        port=args.port,
        ctx_size=args.ctx,
        batch_size=args.batch,
        ubatch_size=args.ubatch,
        stop_temp_c=args.stop_temp,
        cool_above_c=args.cool_above,
        cool_target_c=args.cool_target,
        monitor_gpu=not args.no_gpu_monitor,
    )

    with ExitStack() as stack:
        try:
            task = load_task(args.task)
            environment = ready.check(task, harness, native_id, args.ctx, args.shell_timeout)
            ida_ask = layout = emulator = None
            if "ida" in task.kind.brokers:
                ida_ask = stack.enter_context(task.open_ida())
                layout = ida_ask({"op": "map"})
                if not isinstance(layout, dict) or not layout.get("objects"):
                    raise RuntimeError("could not map the challenge image")
            if "emu" in task.kind.brokers:
                emulator = stack.enter_context(Emulator(task.emu_image))
                if emulator.execute({"op": "info"}).get("arch") != "x86-32":
                    raise RuntimeError("emulator image check failed")
        except Exception as exc:
            p.exit(3, f"NOT READY  task={args.task}  (model not started)\n  {exc}\n")
        print(f"READY  task={task.name}  {harness.name} {environment['harness_version']}  "
              f"model ID={native_id}  (offline checks)", flush=True)
        if args.doctor:
            print(environment["text"])
            return
        if not (args.server_url or args.model):
            p.error("supply --server-url http://HOST:PORT or --model PATH")
        try:
            server = ModelServer(srv_cfg, run_dir)
        except ValueError as exc:
            p.error(str(exc))
        run_dir.mkdir(parents=True, mode=0o700)
        print(f"[re_bench] Starting run '{args.run_id}' in {run_dir}", flush=True)
        session = Session(
            run_dir=run_dir,
            run_id=args.run_id,
            task=task,
            server=server,
            ida_ask=ida_ask,
            ida_layout=layout,
            emulator=emulator,
            temperature=args.temperature,
            seed=args.seed,
            reasoning_effort=args.reasoning_effort,
            shell_timeout_s=args.shell_timeout,
            max_calls=args.max_calls,
            harness=harness,
            mirror_gym=args.gym,
            native_model_id=native_id,
            environment=environment,
            guidance=args.guidance if args.guidance in ("none", "example") else "custom",
            guidance_text=guidance_text,
            retry_of=args.retry_of,
            reason=args.reason,
        )
        summary = session.run(start_server=True)

    print(json.dumps(summary, indent=2), flush=True)
    if summary["status"] == "infrastructure":
        p.exit(3, f"Infrastructure failure: {summary['error']}\n")

    if args.auto_grade:
        from . import grader
        grade = grader.grade_run(run_dir, task=task)
        print("\n=== AUTO-GRADE SUMMARY ===", flush=True)
        print(json.dumps(grade["summary"], indent=2), flush=True)


if __name__ == "__main__":
    main()
