"""A quick check that the installed app works, run by Setup (no window, no clicks).

It starts the local engine on a spare port, cleans a sample sentence and a sample file, then
shuts everything down. It uses a throw-away data folder, so it leaves nothing behind.
"""

from __future__ import annotations

import os
import queue
import shutil
import sys
import tempfile
import time
from pathlib import Path


def run() -> int:
    tmp = tempfile.mkdtemp(prefix="wmc-selftest-")
    os.environ["WMC_DATA_ROOT"] = tmp
    ok = True

    def check(name: str, cond: bool, extra: str = "") -> None:
        nonlocal ok
        ok = ok and cond
        print(f"  [{'ok' if cond else 'FAILED'}] {name}{(' - ' + extra) if extra else ''}")

    eng = None
    try:
        from . import paths, reports, settings
        from .engine import Engine
        from .formats import Candidate

        import tkinter  # noqa: F401  (the window library must be present)

        check("window library (Tk) loads", True)
        layout = paths.get_layout()
        check("bundled cleaner scripts found", (layout.scripts_dir / "server.py").is_file())
        s = settings.Settings()
        events: "queue.Queue[tuple]" = queue.Queue()
        eng = Engine(layout, lambda: s, events)
        eng.start()
        t0 = time.time()
        while eng.service.state not in ("ready", "failed") and time.time() - t0 < 60:
            time.sleep(0.2)
        check("local engine starts", eng.service.state == "ready", eng.service.tool_summary())
        if eng.service.state != "ready":
            return 1

        eng.clean_pasted_text("Self​test text‮")
        while True:
            ev = events.get(timeout=60)
            if ev[0] in ("text_done", "text_error"):
                break
        check("pasted text is cleaned", ev[0] == "text_done" and ev[1]["cleaned"] == "Selftest text", ev[1] if ev[0] == "text_error" else "")

        sample = Path(tmp) / "sample.md"
        sample.write_text("# Title​\n", encoding="utf-8")
        items = eng.make_items([Candidate(str(sample), "sample.md")])
        eng.start_batch(items, "clean")
        while events.get(timeout=60)[0] != "batch_done":
            pass
        check("a file is cleaned", items[0].status == reports.CLEANED, f"{items[0].status}: {items[0].detail}")
        check("cleaned copy is correct", bool(items[0].out_path) and Path(items[0].out_path).read_text(encoding="utf-8") == "# Title\n")
    except Exception as e:  # report, don't crash
        check("no unexpected error", False, repr(e))
    finally:
        if eng is not None:
            eng.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    print("Self-test passed." if ok else "Self-test FAILED.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(run())
