"""Clean local llama-server manager and GPU thermal monitor.

Supports either:
  1. Connecting to an already-running OpenAI-compatible server (`server_url`), or
  2. Managing a local `llama-server` subprocess with GPU thermal/VRAM guardrails.
"""
from dataclasses import dataclass, field
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from shutil import which
import subprocess
from threading import Event, Thread
from time import monotonic, sleep
from urllib.parse import urlparse


@dataclass
class ServerConfig:
    server_url: str | None = None        # If set, attach to existing OpenAI-compatible server
    llama_bin: Path = Path(which("llama-server") or "llama-server")
    model_path: Path | None = None
    mmproj_path: Path | None = None
    model_alias: str = "local"
    host: str = "127.0.0.1"
    port: int = 8080
    ctx_size: int = 131072
    batch_size: int = 512
    ubatch_size: int = 16
    threads: int = 8
    ngl: int = 999
    image_max_tokens: int = 1024
    extra_args: list[str] = field(default_factory=list)
    # Thermal & GPU safety settings
    stop_temp_c: float = 86.0
    cool_above_c: float = 72.0           # Only pause to cool before prefill if temp exceeds this
    cool_target_c: float = 64.0
    cool_max_wait_s: float = 60.0
    monitor_gpu: bool = True


def query_gpu() -> dict | None:
    """Single non-blocking nvidia-smi reading, or None if unavailable."""
    try:
        raw = subprocess.check_output(
            [
                "/usr/bin/nvidia-smi", "-i", "0",
                "--query-gpu=temperature.gpu,temperature.gpu.tlimit,utilization.gpu,memory.used,memory.total,power.draw",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=3,
            stderr=subprocess.DEVNULL,
        ).strip()
        parts = [p.strip() for p in raw.split(",")]
        return {
            "at": monotonic(),
            "temp_c": float(parts[0]),
            "margin_c": float(parts[1]) if parts[1] not in ("", "[N/A]", "N/A") else None,
            "busy_pct": float(parts[2]),
            "mem_used_mib": float(parts[3]),
            "mem_total_mib": float(parts[4]),
            "power_w": float(parts[5]) if parts[5] not in ("", "[N/A]", "N/A") else None,
        }
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class ThermalAbort(RuntimeError):
    """Raised when GPU temperature exceeds `stop_temp_c`."""


class GpuMonitor:
    """Background GPU telemetry logger with thermal cutoff."""

    def __init__(self, log_path: Path, stop_temp_c: float = 86.0, interval_s: float = 1.0):
        self.log_path = log_path
        self.stop_temp_c = stop_temp_c
        self.interval_s = interval_s
        self.stop_event = Event()
        self.latest: dict | None = None
        self.peak_temp_c: float | None = None
        self.peak_mem_mib: float | None = None
        self.tripped: str | None = None
        self._thread: Thread | None = None

    def start(self):
        self._thread = Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self.stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _loop(self):
        with self.log_path.open("a", buffering=1) as log:
            while not self.stop_event.is_set():
                sample = query_gpu()
                if sample is not None:
                    self.latest = sample
                    self.peak_temp_c = max(self.peak_temp_c or 0, sample["temp_c"])
                    self.peak_mem_mib = max(self.peak_mem_mib or 0, sample["mem_used_mib"])
                    log.write(json.dumps(sample, separators=(",", ":")) + "\n")
                    if sample["temp_c"] >= self.stop_temp_c:
                        self.tripped = f"GPU temperature {sample['temp_c']:.1f}C >= {self.stop_temp_c:.1f}C"
                        self.stop_event.set()
                        break
                self.stop_event.wait(self.interval_s)

    def check(self):
        if self.tripped:
            raise ThermalAbort(self.tripped)

    def cool_if_hot(self, above_c: float, target_c: float, max_wait_s: float, on_wait=None):
        """Wait briefly only if GPU is currently hot (avoids unnecessary stalls on cool cache hits)."""
        sample = query_gpu()
        if sample is None or sample["temp_c"] <= above_c:
            return
        start = monotonic()
        while monotonic() - start < max_wait_s:
            self.check()
            if on_wait:
                on_wait(sample)
            if sample["temp_c"] <= target_c:
                return
            sleep(1.0)
            sample = query_gpu()
            if sample is None:
                return


class ModelServer:
    """Manages either an external OpenAI-compatible endpoint or a local llama-server."""

    def __init__(self, cfg: ServerConfig, run_dir: Path):
        self.cfg = cfg
        self.run_dir = run_dir
        self.proc: subprocess.Popen | None = None
        self.log_file = None
        self.monitor: GpuMonitor | None = None
        if cfg.server_url:
            parsed = urlparse(cfg.server_url)
            if (parsed.scheme != "http" or not parsed.hostname or parsed.username is not None
                    or parsed.path.rstrip("/") not in ("", "/v1") or parsed.query or parsed.fragment):
                raise ValueError("use --server-url http://HOST:PORT for a trusted OpenAI-compatible endpoint")
            self.host = parsed.hostname
            self.port = parsed.port or 80
            self.managed = False
        else:
            self.host = cfg.host
            self.port = cfg.port
            self.managed = True

    def start(self, startup_timeout_s: float = 120.0):
        if self.cfg.monitor_gpu:
            self.monitor = GpuMonitor(self.run_dir / "gpu.jsonl", stop_temp_c=self.cfg.stop_temp_c)
            self.monitor.start()

        if self.managed:
            if not self.cfg.llama_bin.is_file():
                raise FileNotFoundError(f"llama-server not found: {self.cfg.llama_bin}")
            if not self.cfg.model_path or not self.cfg.model_path.is_file():
                raise FileNotFoundError(f"model GGUF not found: {self.cfg.model_path}")
            cmd = [
                str(self.cfg.llama_bin),
                "-m", str(self.cfg.model_path),
                "--alias", self.cfg.model_alias,
                "--host", self.host,
                "--port", str(self.port),
                "--offline", "--no-webui", "--no-slots", "--no-agent",
                "--jinja",
                "-np", "1",
                "-c", str(self.cfg.ctx_size),
                "-ngl", str(self.cfg.ngl),
                "--fit", "off",
                "-fa", "on",
                "-b", str(self.cfg.batch_size),
                "-ub", str(self.cfg.ubatch_size),
                "-t", str(self.cfg.threads),
                "--cache-ram", "0",
                "--reasoning", "on",
                "--no-context-shift",
            ]
            if self.cfg.mmproj_path is not None:
                if not self.cfg.mmproj_path.is_file():
                    raise FileNotFoundError(f"mmproj not found: {self.cfg.mmproj_path}")
                cmd.extend(["--mmproj", str(self.cfg.mmproj_path)])
                if self.cfg.image_max_tokens:
                    cmd.extend(["--image-max-tokens", str(self.cfg.image_max_tokens)])
            cmd.extend(self.cfg.extra_args)

            self.log_file = (self.run_dir / "server.log").open("wb")
            env = os.environ.copy()
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=self.log_file,
                stderr=subprocess.STDOUT,
                env=env,
            )

        self._wait_ready(startup_timeout_s)

    def _wait_ready(self, timeout_s: float):
        deadline = monotonic() + timeout_s
        last_err = None
        while monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(f"llama-server exited early with code {self.proc.returncode}")
            if self.monitor:
                self.monitor.check()
            for path in ("/health", "/v1/models", "/props"):
                try:
                    conn = HTTPConnection(self.host, self.port, timeout=2)
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    resp.read()
                    conn.close()
                    if resp.status == 200:
                        return
                except OSError as exc:
                    last_err = exc
            sleep(0.5)
        raise TimeoutError(f"model server at {self.host}:{self.port} not ready after {timeout_s}s ({last_err})")

    def count_tokens(self, body: bytes) -> int | None:
        """Ask llama-server for exact rendered input token count when supported."""
        try:
            conn = HTTPConnection(self.host, self.port, timeout=30)
            conn.request(
                "POST",
                "/v1/chat/completions/input_tokens",
                body=body,
                headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
            )
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
            if resp.status == 200:
                obj = json.loads(raw)
                n = obj.get("input_tokens")
                if isinstance(n, int) and n > 0:
                    return n
        except (OSError, ValueError):
            pass
        return None

    def stop(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
            self.proc = None
        if self.log_file is not None:
            self.log_file.close()
            self.log_file = None
        if self.monitor is not None:
            self.monitor.stop()

    def __enter__(self):
        try:
            self.start()
        except BaseException:
            self.stop()
            raise
        return self

    def __exit__(self, *_):
        self.stop()
