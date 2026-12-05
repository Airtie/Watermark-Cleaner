"""Drag and drop, if the optional tkinterdnd2 package is there. The app works fine without it
(the Add Files / Add Folder buttons and the Dock icon drop still work), so every failure here
is swallowed on purpose.
"""

from __future__ import annotations

import tkinter as tk
from typing import Callable

try:  # pragma: no cover - depends on the installed package
    from tkinterdnd2 import DND_FILES, TkinterDnD

    _HAVE = True
except Exception:  # missing package or missing native library
    DND_FILES = "DND_Files"
    TkinterDnD = None
    _HAVE = False


def make_root() -> tuple[tk.Tk, bool]:
    """-> (root window, drag-and-drop available)"""
    if _HAVE:
        try:
            root = TkinterDnD.Tk()
            return root, True
        except Exception:
            pass
    return tk.Tk(), False


def register(widget: tk.Widget, on_paths: Callable[[list[str]], None]) -> bool:
    if not _HAVE:
        return False
    try:
        widget.drop_target_register(DND_FILES)

        def _drop(event):
            try:
                paths = list(widget.tk.splitlist(event.data))
            except tk.TclError:
                paths = [event.data]
            on_paths([p for p in paths if p])
            return event.action

        widget.dnd_bind("<<Drop>>", _drop)
        return True
    except Exception:
        return False
