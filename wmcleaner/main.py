"""Entry point: python -m wmcleaner.main [files or folders...]"""

from __future__ import annotations

import logging
import logging.handlers
import os
import queue
import sys


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        from . import selftest

        return selftest.run()
    from . import dnd, paths, settings as settings_mod
    from .engine import Engine
    from .ui import App

    layout = paths.get_layout()
    layout.log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(layout.log_dir / "app.log", maxBytes=512_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])

    initial = settings_mod.load(layout.settings_file)
    events: "queue.Queue[tuple]" = queue.Queue()
    holder: dict = {}
    engine = Engine(layout, lambda: holder["app"].settings if "app" in holder else initial, events)

    root, dnd_ok = dnd.make_root()
    # macOS passes a "-psn_..." argument when launched from Finder on some versions; ignore flags.
    paths_in = [a for a in argv if not a.startswith("-") and os.path.exists(a)]
    app = App(root, dnd_ok, layout, engine, events, initial, paths_in)
    holder["app"] = app
    engine.start()
    try:
        root.mainloop()
    finally:
        engine.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
