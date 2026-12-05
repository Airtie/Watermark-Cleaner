"""Starts, watches and stops the local watermarks-remover service (127.0.0.1 only)."""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from .paths import Layout
from .settings import Settings

log = logging.getLogger("wmcleaner.service")

PREFERRED_PORT = 8765
START_TIMEOUT = 45.0


class ServiceError(Exception):
    pass


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _pick_port() -> int:
    if _port_free(PREFERRED_PORT):
        return PREFERRED_PORT
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def child_env(layout: Layout, settings: Settings | None = None, api_key: str | None = None) -> dict[str, str]:
    """A clean, explicit environment for child processes (nothing inherited from the shell)."""
    path_parts = []
    if layout.tools_bin:
        path_parts.append(str(layout.tools_bin))
    path_parts += ["/usr/bin", "/bin", "/usr/sbin", "/sbin", "/opt/homebrew/bin", "/usr/local/bin"]
    layout.tmp_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.pathsep.join(path_parts),
        "HOME": str(Path.home()),
        "TMPDIR": str(layout.tmp_dir),
        "LANG": "en_US.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
    }
    if api_key:
        env["WATERMARKS_SERVER_API_KEY"] = api_key
    if settings and settings.layer_b.enabled and settings.layer_b.model:
        lb = settings.layer_b
        env["WATERMARKS_REWRITE_BACKEND"] = lb.backend
        env["WATERMARKS_REWRITE_MODEL"] = lb.model
        env["WATERMARKS_REWRITE_BASE_URL"] = lb.base_url
        if lb.backend == "openai-compatible":
            env["WATERMARKS_REWRITE_API_KEY"] = lb.api_key or "local"
    return env


class ServiceManager:
    def __init__(self, layout: Layout, get_settings: Callable[[], Settings], on_state: Callable[[str, str], None]):
        self.layout = layout
        self.get_settings = get_settings
        self.on_state = on_state
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.api_key = secrets.token_urlsafe(24)
        self.state = "stopped"
        self.capabilities: dict = {}
        self._lock = threading.RLock()
        self._active: set[http.client.HTTPConnection] = set()
        self._stopping = False

    # ------------------------------------------------------------------ lifecycle
    def _set(self, state: str, msg: str) -> None:
        self.state = state
        try:
            self.on_state(state, msg)
        except Exception:  # never let a UI callback break the service thread
            log.exception("state callback failed")

    def start_async(self) -> None:
        threading.Thread(target=self.start, name="service-start", daemon=True).start()

    def start(self) -> bool:
        with self._lock:
            if self.proc and self.proc.poll() is None and self.state == "ready":
                return True
            self._stopping = False
            self._kill_proc()
            self._set("starting", "Starting the local engine…")
            try:
                self._launch()
            except Exception as e:
                log.exception("service launch failed")
                self._set("failed", f"The local engine could not start: {e}")
                return False
            return self._wait_ready()

    def _launch(self) -> None:
        lay = self.layout
        lay.strategy_file.parent.mkdir(parents=True, exist_ok=True)
        # Layer B (AI rewrite) off: an explicit "no default strategy" file.
        lay.strategy_file.write_text('{"default_strategy": null}\n', encoding="utf-8")
        lay.log_dir.mkdir(parents=True, exist_ok=True)
        self.port = _pick_port()
        runner = Path(__file__).with_name("service_runner.py")
        cmd = [
            sys.executable, "-B", "-s", "-X", "utf8", str(runner), str(lay.scripts_dir),
            "--host", "127.0.0.1", "--port", str(self.port), "--strategy-config", str(lay.strategy_file),
        ]
        env = child_env(lay, self.get_settings(), self.api_key)
        logf = open(lay.log_dir / "service.log", "wb")
        try:
            self.proc = subprocess.Popen(
                cmd, env=env, stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                start_new_session=True, cwd=str(lay.tmp_dir),
            )
        finally:
            logf.close()

    def _wait_ready(self) -> bool:
        deadline = time.time() + START_TIMEOUT
        while time.time() < deadline:
            if self.proc is None or self.proc.poll() is not None:
                code = None if self.proc is None else self.proc.returncode
                self._set("failed", f"The local engine stopped unexpectedly (code {code}).")
                return False
            try:
                status, body = self.request("/health", None, timeout=2.0)
                if status == 200 and body.get("ok"):
                    try:
                        _, caps = self.request("/capabilities", None, timeout=10.0)
                        self.capabilities = caps if isinstance(caps, dict) else {}
                    except Exception:
                        self.capabilities = {}
                    self._set("ready", f"Local engine ready (127.0.0.1:{self.port})")
                    return True
            except (OSError, ServiceError, ValueError):
                pass
            time.sleep(0.25)
        self._set("failed", "The local engine did not start in time.")
        self._kill_proc()
        return False

    def ensure_running(self) -> bool:
        """Used before each request: restart once if the engine died."""
        if self.proc is not None and self.proc.poll() is None and self.state == "ready":
            return True
        return self.start()

    def restart(self) -> bool:
        self._kill_proc()
        self.state = "stopped"
        return self.start()

    def _kill_proc(self) -> None:
        p, self.proc = self.proc, None
        if p is None or p.poll() is not None:
            return
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass

    def stop(self) -> None:
        self._stopping = True
        self.abort_active()
        with self._lock:
            self._kill_proc()
            self.state = "stopped"

    # ------------------------------------------------------------------ requests
    def abort_active(self) -> None:
        for conn in list(self._active):
            try:
                if conn.sock is not None:
                    conn.sock.shutdown(socket.SHUT_RDWR)
                conn.close()
            except OSError:
                pass

    def request(self, path: str, payload: bytes | None, timeout: float = 900.0) -> tuple[int, dict]:
        """GET (payload None) or POST (payload = ready-made JSON bytes). Returns (status, json)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        self._active.add(conn)
        try:
            headers = {"Authorization": f"Bearer {self.api_key}"}
            if payload is None:
                conn.request("GET", path, headers=headers)
            else:
                headers["Content-Type"] = "application/json"
                headers["Content-Length"] = str(len(payload))
                conn.request("POST", path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            try:
                return resp.status, json.loads(raw)
            except ValueError as e:
                raise ServiceError(f"unreadable reply from the local engine (HTTP {resp.status})") from e
        finally:
            self._active.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def build_payload(data: bytes, name: str, options: dict) -> bytes:
        """JSON body with the file base64-encoded, assembled without an extra large string copy."""
        head = b'{"name":' + json.dumps(name).encode() + b',"options":' + json.dumps(options).encode() + b',"file":"'
        return head + base64.b64encode(data) + b'"}'

    def tool_summary(self) -> str:
        tools = (self.capabilities or {}).get("tools") or {}
        if not tools:
            return ""
        names = {"exiftool": "exiftool", "c2patool": "c2patool", "qpdf": "qpdf", "ghostscript": "Ghostscript", "ffmpeg": "ffmpeg"}
        return "  ".join(f"{label} {'yes' if tools.get(key) else 'no'}" for key, label in names.items())
