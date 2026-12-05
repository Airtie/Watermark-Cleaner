"""Launches the unmodified watermarks-remover server.py as a child of the app.

Why a shim instead of running server.py directly:
  * if the app is force-quit or crashes, the child notices its parent is gone and exits,
    so no orphan service is ever left running in the background;
  * it lowers its own CPU priority so the app window stays responsive during big jobs.

Usage: service_runner.py <scripts_dir> [server.py arguments...]
"""

from __future__ import annotations

import os
import runpy
import sys
import threading
import time


def _watch_parent(ppid: int) -> None:
    while True:
        time.sleep(1.5)
        if os.getppid() != ppid:
            os._exit(0)


def main() -> None:
    scripts = os.path.abspath(sys.argv[1])
    try:
        os.nice(5)
    except OSError:
        pass
    threading.Thread(target=_watch_parent, args=(os.getppid(),), daemon=True).start()
    sys.path.insert(0, scripts)
    server = os.path.join(scripts, "server.py")
    sys.argv = [server] + sys.argv[2:]
    runpy.run_path(server, run_name="__main__")


if __name__ == "__main__":
    main()
