"""The worker side of the app. Nothing in here touches the Tk window.

Everything slow (starting the service, reading big files, cleaning, copying) runs on one
background worker thread, and the window is told about progress through a queue of small
events. Files are processed one at a time on purpose: it keeps memory flat and leaves the
CPU free for the rest of the Mac.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import reports
from .formats import ROUTE_CLI, ROUTE_NONE, ROUTE_SERVICE, ROUTE_TEXT, Candidate, classify
from .paths import Layout
from .service import ServiceManager, child_env
from .settings import Settings

log = logging.getLogger("wmcleaner.engine")

LARGE_BYTES = int(os.environ.get("WMC_LARGE_BYTES", 32 << 20))  # above this, stream from disk
MAX_TEXT_FILE_BYTES = 64 << 20
MAX_PASTE_CHARS = 20_000_000


class EngineError(Exception):
    pass


class Cancelled(Exception):
    pass


@dataclass
class Item:
    id: int
    path: str
    rel: str
    size: int
    mtime_ns: int
    label: str
    route: str
    textlike: bool
    supported: bool
    status: str = reports.PENDING
    detail: str = ""
    mode: str = ""  # "inspect" or "clean": what the current result is from
    kind: str = ""
    report: dict = field(default_factory=dict)
    out_path: str | None = None  # cleaned copy in the app's staging folder (only when something changed)
    changed: bool = False
    summary: str = ""  # preview text

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    @property
    def saveable(self) -> bool:
        return self.mode == "clean" and self.status in (reports.CLEANED, reports.CLEAN, reports.ATTENTION)


class Engine:
    def __init__(self, layout: Layout, get_settings, events: "queue.Queue[tuple]"):
        self.layout = layout
        self.get_settings = get_settings
        self.events = events
        self.service = ServiceManager(layout, get_settings, self._on_service_state)
        self._ids = itertools.count(1)
        self._cancel = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._busy = threading.Lock()
        self._staging = layout.staging_dir / f"run-{os.getpid()}"

    # ------------------------------------------------------------------ plumbing
    def _emit(self, *event: Any) -> None:
        self.events.put(event)

    def _on_service_state(self, state: str, msg: str) -> None:
        self._emit("service", state, msg)

    def start(self) -> None:
        # Remove staging left behind by an earlier run that was force-quit.
        shutil.rmtree(self.layout.staging_dir, ignore_errors=True)
        shutil.rmtree(self.layout.tmp_dir, ignore_errors=True)
        self.layout.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._staging.mkdir(parents=True, exist_ok=True)
        self.service.start_async()

    def shutdown(self) -> None:
        self.cancel()
        self.service.stop()
        shutil.rmtree(self.layout.staging_dir, ignore_errors=True)
        shutil.rmtree(self.layout.tmp_dir, ignore_errors=True)

    def cancel(self) -> None:
        self._cancel.set()
        p = self._proc
        if p is not None and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        self.service.abort_active()

    @property
    def busy(self) -> bool:
        return self._busy.locked()

    def settings_changed(self, old: Settings, new: Settings) -> None:
        if old.layer_b != new.layer_b:
            threading.Thread(target=self.service.restart, name="service-restart", daemon=True).start()

    # ------------------------------------------------------------------ queue items
    def make_items(self, cands: list[Candidate]) -> list[Item]:
        items: list[Item] = []
        for c in cands:
            try:
                st = os.stat(c.path)
            except OSError:
                continue
            kind = classify(c.path, st.st_size, LARGE_BYTES)
            it = Item(
                id=next(self._ids), path=c.path, rel=c.rel, size=st.st_size, mtime_ns=st.st_mtime_ns,
                label=kind.label, route=kind.route, textlike=kind.textlike, supported=kind.supported,
            )
            if not kind.supported:
                ext = Path(c.path).suffix or "this"
                it.status, it.detail = reports.UNSUPPORTED, f"Can't clean {ext} files"
            items.append(it)
        return items

    def start_batch(self, items: list[Item], mode: str) -> bool:
        if not self._busy.acquire(blocking=False):
            return False
        self._cancel.clear()
        threading.Thread(target=self._run_batch, args=(items, mode), name="batch", daemon=True).start()
        return True

    def _run_batch(self, items: list[Item], mode: str) -> None:
        try:
            todo = [i for i in items if i.supported]
            done = 0
            stopped = False
            for it in todo:
                if self._cancel.is_set():
                    stopped = True
                    break
                self._emit("progress", done, len(todo), it.name)
                self._process(it, mode)
                done += 1
            if stopped:
                for it in todo[done:]:
                    if it.status in (reports.PENDING, reports.WORKING):
                        it.status, it.detail = reports.STOPPED, "Stopped before this file"
                        self._emit("item", it)
            self._emit("progress", done, len(todo), "")
            self._emit("batch_done", mode, stopped, self._tally(todo))
        except Exception:
            log.exception("batch crashed")
            self._emit("batch_done", mode, True, {})
        finally:
            self._busy.release()

    @staticmethod
    def _tally(items: list[Item]) -> dict[str, int]:
        out: dict[str, int] = {}
        for it in items:
            out[it.status] = out.get(it.status, 0) + 1
        return out

    # ------------------------------------------------------------------ one file
    def _process(self, it: Item, mode: str) -> None:
        it.status, it.detail, it.report, it.summary = reports.WORKING, "", {}, ""
        self._discard_output(it)
        self._emit("item", it)
        try:
            st = os.stat(it.path)
            it.size, it.mtime_ns = st.st_size, st.st_mtime_ns
            if mode == "inspect":
                kind, report = self._inspect(it)
                it.status, it.detail = reports.interpret_inspect(kind, report)
            else:
                kind, report = self._clean(it)
                it.status, it.detail = reports.interpret_clean(kind, report)
                it.changed = bool(report.get("changed")) or (kind == "text" and bool((report.get("stats") or {}).get("removed_count") or (report.get("stats") or {}).get("replaced_count")))
            it.mode, it.kind, it.report = mode, kind, report
            it.summary = reports.describe(mode, kind, report, it.status, it.name)
        except Cancelled:
            it.status, it.detail = reports.STOPPED, "Stopped"
            self._discard_output(it)
        except EngineError as e:
            msg = str(e)
            if "unrecognized file format" in msg:
                it.status, it.detail = reports.UNSUPPORTED, "The engine doesn't recognise this file type"
            else:
                it.status, it.detail = reports.ERROR, msg
            it.summary = f"{it.name}\nResult: {it.status}\n\n{msg}"
        except FileNotFoundError:
            it.status, it.detail = reports.ERROR, "The file is no longer there"
        except PermissionError:
            it.status, it.detail = reports.ERROR, "macOS didn't allow reading this file (check Privacy settings)"
        except Exception as e:  # keep the batch going whatever one file does
            log.exception("unexpected failure")
            it.status, it.detail = reports.ERROR, f"Unexpected problem: {e}"
            it.summary = f"{it.name}\nResult: {it.status}\n\n{e}"
        self._emit("item", it)

    def _discard_output(self, it: Item) -> None:
        if it.out_path:
            try:
                os.unlink(it.out_path)
            except OSError:
                pass
        it.out_path, it.changed = None, False

    def discard_item_output(self, it: Item) -> None:
        self._discard_output(it)

    def _stage_path(self, it: Item) -> Path:
        d = self._staging / str(it.id)
        d.mkdir(parents=True, exist_ok=True)
        return d / it.name

    def _service_options(self, s: Settings) -> dict:
        return {
            "nfkc": s.nfkc,
            "aggressive_homoglyphs": s.homoglyphs,
            "normalize_spaces": s.normalize_spaces,
            "keep_non_ai_metadata": s.keep_harmless_metadata,
        }

    # ----- inspect
    def _inspect(self, it: Item) -> tuple[str, dict]:
        if it.route == ROUTE_TEXT:
            text = self._read_text_file(it)
            res = self._run_layer_a(text, inspect=True, clean=False)
            return "text", res["inspect"] or {}
        if it.route == ROUTE_CLI:
            code, out, err = self._run_child(self._cli("inspect_file.py", it.path, "--json"))
            return self._parse_cli(out, err, code)
        body = self._service_call("/inspect", it)
        return body.get("kind", ""), body.get("report") or {}

    # ----- clean
    def _clean(self, it: Item) -> tuple[str, dict]:
        s = self.get_settings()
        if it.route == ROUTE_TEXT:
            text = self._read_text_file(it)
            res = self._run_layer_a(text, inspect=False, clean=True)
            stats = res["stats"] or {}
            report = {"kind": "text", "stats": stats, "length": len(res["cleaned"]),
                      "changed": res["cleaned"] != text}
            if report["changed"]:
                out = self._stage_path(it)
                out.write_bytes(res["cleaned"].encode("utf-8", errors="surrogateescape"))
                it.out_path = str(out)
            return "text", report
        if it.route == ROUTE_CLI:
            out = self._stage_path(it)
            args = [it.path, "-o", str(out), "--json"]
            if s.nfkc:
                args.append("--nfkc")
            if s.homoglyphs:
                args.append("--aggressive-homoglyphs")
            if s.keep_harmless_metadata:
                args.append("--keep-non-ai-metadata")
            code, o, e = self._run_child(self._cli("clean_file.py", *args))
            kind, report = self._parse_cli(o, e, code)
            if out.exists() and report.get("changed"):
                it.out_path = str(out)
            elif out.exists():
                out.unlink()
            return kind, report
        body = self._service_call("/clean", it, options=self._service_options(s), keep_output=True)
        return body.get("kind", ""), body.get("report") or {}

    # ----- service call
    def _service_call(self, path: str, it: Item, options: dict | None = None, keep_output: bool = False) -> dict:
        if self._cancel.is_set():
            raise Cancelled()
        if not self.service.ensure_running():
            raise EngineError("The local engine isn't running. Close and reopen the app, or see the log in the Help menu.")
        data = Path(it.path).read_bytes()
        payload = ServiceManager.build_payload(data, it.name, options or {})
        del data
        try:
            try:
                status, body = self.service.request(path, payload)
            except OSError:
                if self._cancel.is_set():
                    raise Cancelled()
                if not self.service.restart():
                    raise EngineError("The local engine stopped and could not be restarted.")
                status, body = self.service.request(path, payload)
        except OSError as e:
            if self._cancel.is_set():
                raise Cancelled()
            raise EngineError(f"Could not talk to the local engine: {e}")
        finally:
            del payload
        if self._cancel.is_set():
            raise Cancelled()
        if status != 200 or not body.get("ok"):
            raise EngineError(str(body.get("error") or f"The engine returned HTTP {status}"))
        cleaned_b64 = body.pop("cleaned", None)
        if keep_output and cleaned_b64 and (body.get("report") or {}).get("changed"):
            import base64

            out = self._stage_path(it)
            out.write_bytes(base64.b64decode(cleaned_b64))
            it.out_path = str(out)
        return body

    # ----- child processes
    def _cli(self, script: str, *args: str) -> list[str]:
        nice = shutil.which("nice")
        cmd = [sys.executable, "-B", "-s", "-X", "utf8", str(self.layout.scripts_dir / script), *args]
        return ([nice, "-n", "5"] if nice else []) + cmd

    def _run_child(self, cmd: list[str], stdin_bytes: bytes | None = None) -> tuple[int, bytes, bytes]:
        if self._cancel.is_set():
            raise Cancelled()
        env = child_env(self.layout)
        p = subprocess.Popen(
            cmd, env=env, stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, cwd=str(self.layout.tmp_dir),
        )
        self._proc = p
        try:
            out = err = b""
            first = True
            while True:
                try:
                    if first:
                        out, err = p.communicate(stdin_bytes, timeout=0.3)
                        first = False
                    else:
                        out, err = p.communicate(timeout=0.3)
                    break
                except subprocess.TimeoutExpired:
                    first = False
                    if self._cancel.is_set():
                        try:
                            os.killpg(p.pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                        p.wait()
                        raise Cancelled()
            if self._cancel.is_set():
                raise Cancelled()
            return p.returncode, out, err
        finally:
            self._proc = None

    @staticmethod
    def _parse_cli(out: bytes, err: bytes, code: int) -> tuple[str, dict]:
        txt = out.decode("utf-8", errors="replace").strip()
        data = None
        if txt:
            try:
                data = json.loads(txt)
            except ValueError:
                i = txt.find("{")
                if i >= 0:
                    try:
                        data = json.loads(txt[i:])
                    except ValueError:
                        data = None
        if not isinstance(data, dict):
            tail = err.decode("utf-8", errors="replace").strip().splitlines()[-1:] or ["no details"]
            raise EngineError(f"The cleaner failed ({tail[0][:160]})")
        report = data.get("report") if isinstance(data.get("report"), dict) else data
        kind = data.get("kind") or report.get("kind") or ""
        return kind, report

    # ----- text
    def _read_text_file(self, it: Item) -> str:
        if it.size > MAX_TEXT_FILE_BYTES:
            raise EngineError("This text file is too large to clean (limit 64 MB).")
        raw = Path(it.path).read_bytes()
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise EngineError("Not UTF-8 text, so it was left alone to avoid damaging it.")

    def _run_layer_a(self, text: str, inspect: bool, clean: bool) -> dict:
        s = self.get_settings()
        req = {
            "text": text, "inspect": inspect, "clean": clean,
            "options": {
                "nfkc": s.nfkc, "aggressive_homoglyphs": s.homoglyphs,
                "normalize_spaces": s.normalize_spaces, "strip_bidi": s.remove_bidi,
            },
        }
        runner = Path(__file__).with_name("layer_a_runner.py")
        cmd = [sys.executable, "-B", "-s", "-X", "utf8", str(runner), str(self.layout.scripts_dir)]
        code, out, err = self._run_child(cmd, json.dumps(req).encode("utf-8"))
        if code != 0:
            tail = err.decode("utf-8", errors="replace").strip().splitlines()[-1:] or ["unknown error"]
            raise EngineError(f"Text cleaning failed ({tail[0][:160]})")
        return json.loads(out)

    def clean_pasted_text(self, text: str) -> None:
        """Runs on its own thread; answers with a 'text_done' or 'text_error' event."""
        if not self._busy.acquire(blocking=False):
            self._emit("text_error", "Another job is still running. Wait for it to finish or press Stop.")
            return
        self._cancel.clear()

        def work() -> None:
            t0 = time.time()
            try:
                if len(text) > MAX_PASTE_CHARS:
                    raise EngineError("That's a very large paste. Save it as a .txt file and use the Files tab instead.")
                s = self.get_settings()
                inspect_report = None
                if len(text) <= 5_000_000 and self.service.state == "ready":
                    try:
                        st, body = self.service.request(
                            "/inspect", ServiceManager.build_payload(text.encode("utf-8", errors="surrogateescape"), "pasted.txt", {}), timeout=120.0)
                        if st == 200 and body.get("ok"):
                            inspect_report = body.get("report")
                    except (OSError, ValueError, Exception) as e:  # fall back to the local scan
                        log.info("service inspect unavailable for text: %s", e)
                res = self._run_layer_a(text, inspect=inspect_report is None, clean=True)
                if inspect_report is not None:
                    res["inspect"] = inspect_report
                    res["inspect_source"] = "service"
                else:
                    res["inspect_source"] = "local"
                res["layer_b"] = None
                res["notice"] = ""
                lb = s.layer_b
                if lb.enabled:
                    if not lb.model:
                        res["notice"] = "AI rewrite is switched on but no model name is set (Settings), so only hidden characters were cleaned."
                    elif self.service.state != "ready":
                        res["notice"] = "The AI rewrite needs the local engine, which isn't ready. Only hidden characters were cleaned."
                    else:
                        try:
                            import base64

                            payload = ServiceManager.build_payload(res["cleaned"].encode("utf-8", errors="surrogateescape"), "pasted.txt",
                                                                   {"strategy": lb.strategy, "also_layer_a_text": True})
                            st, body = self.service.request("/clean", payload, timeout=900.0)
                            if st == 200 and body.get("ok"):
                                res["cleaned"] = base64.b64decode(body["cleaned"]).decode("utf-8", errors="replace")
                                res["layer_b"] = (body.get("report") or {}).get("layer_b") or {"applied": True}
                            else:
                                res["notice"] = f"AI rewrite failed: {body.get('error') or 'HTTP ' + str(st)}. Showing the hidden-character cleanup only."
                        except Cancelled:
                            raise
                        except Exception as e:
                            res["notice"] = f"AI rewrite failed: {e}. Showing the hidden-character cleanup only."
                if self._cancel.is_set():
                    raise Cancelled()
                res["elapsed"] = time.time() - t0
                self._emit("text_done", res)
            except Cancelled:
                self._emit("text_error", "Stopped.")
            except EngineError as e:
                self._emit("text_error", str(e))
            except Exception as e:
                log.exception("text clean failed")
                self._emit("text_error", f"Unexpected problem: {e}")
            finally:
                self._busy.release()

        threading.Thread(target=work, name="text-clean", daemon=True).start()
