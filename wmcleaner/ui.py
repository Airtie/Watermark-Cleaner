"""The window. Tk/ttk only; every slow job runs in engine.py and reports back through a queue."""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import APP_VERSION, WRAPPED_REPO, WRAPPED_VERSION, dnd, reports, saver, settings as settings_mod
from .engine import Engine, Item
from .formats import collect, human_size
from .paths import APP_NAME, Layout

log = logging.getLogger("wmcleaner.ui")

DISPLAY_LIMIT = 1_000_000  # characters shown in a text box; copying always uses the full text
PREVIEW_READ_LIMIT = 64 << 20
IS_MAC = sys.platform == "darwin"

TAG_COLORS = {
    "good": "#2e8b57", "warn": "#c7791a", "bad": "#d23b3b", "muted": "#8a8a8a", "busy": "#3b78d2",
}
STATUS_TAG = {
    reports.CLEANED: "good", reports.CLEAN: "good", reports.LOOKS_CLEAN: "good",
    reports.ATTENTION: "warn", reports.FOUND: "warn", reports.ERROR: "bad",
    reports.UNSUPPORTED: "muted", reports.PENDING: "muted", reports.STOPPED: "muted", reports.WORKING: "busy",
}


def reveal(path: str) -> None:
    try:
        if IS_MAC:
            subprocess.Popen(["open", path])
        elif sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", path], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    except OSError:
        pass


def _scrolled_text(parent, readonly: bool, height: int = 10, mono: bool = False) -> tuple[ttk.Frame, tk.Text]:
    frame = ttk.Frame(parent)
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    txt = tk.Text(frame, wrap="word", undo=not readonly, height=height, padx=8, pady=6,
                  borderwidth=1, relief="solid", highlightthickness=0,
                  font="TkFixedFont" if mono else "TkTextFont")
    sb = ttk.Scrollbar(frame, orient="vertical", command=txt.yview)
    txt.configure(yscrollcommand=sb.set)
    txt.grid(row=0, column=0, sticky="nsew")
    sb.grid(row=0, column=1, sticky="ns")
    return frame, txt


def _set_readonly(txt: tk.Text, content: str) -> None:
    txt.configure(state="normal")
    txt.delete("1.0", "end")
    txt.insert("1.0", content)
    txt.configure(state="disabled")


class App:
    def __init__(self, root: tk.Tk, dnd_ok: bool, layout: Layout, engine: Engine, events: "queue.Queue[tuple]",
                 settings: settings_mod.Settings, initial_paths: list[str] | None = None):
        self.root = root
        self.dnd_ok = dnd_ok
        self.layout = layout
        self.engine = engine
        self.events = events
        self.settings = settings
        self.items: dict[str, Item] = {}
        self._full_text = ""  # the complete cleaned text (the box may show only the first part)
        self._flash_jobs: dict[str, str] = {}
        self._closing = False

        root.title(APP_NAME)
        root.geometry("1040x720")
        root.minsize(820, 600)
        root.protocol("WM_DELETE_WINDOW", self.quit)
        root.report_callback_exception = self._on_tk_error
        self._build_style()
        self._build_menu()
        self._build_body()
        self._build_statusbar()
        self._bind_keys()
        try:
            root.createcommand("::tk::mac::OpenDocument", lambda *p: root.after(0, self.add_paths, list(p)))
            root.createcommand("::tk::mac::ReopenApplication", lambda: (root.deiconify(), root.lift()))
        except tk.TclError:
            pass
        self.root.after(80, self._poll)
        if initial_paths:
            root.after(300, self.add_paths, initial_paths)

    # ------------------------------------------------------------------ construction
    def _build_style(self) -> None:
        st = ttk.Style(self.root)
        try:
            import tkinter.font as tkfont

            base = tkfont.nametofont("TkDefaultFont")
            self.font_bold = base.copy()
            self.font_bold.configure(weight="bold")
            self.font_small = base.copy()
            self.font_small.configure(size=max(base.cget("size") - 1, 8))
            self.font_big = base.copy()
            self.font_big.configure(size=base.cget("size") + 2, weight="bold")
        except Exception:
            self.font_bold = self.font_small = self.font_big = "TkDefaultFont"
        st.configure("Small.TLabel", font=self.font_small, foreground="#8a8a8a")
        st.configure("Bold.TLabel", font=self.font_bold)

    def _build_menu(self) -> None:
        r = self.root
        bar = tk.Menu(r)
        if IS_MAC:
            apple = tk.Menu(bar, name="apple")
            bar.add_cascade(menu=apple)
            apple.add_command(label=f"About {APP_NAME}", command=self.show_about)
            r.createcommand("::tk::mac::ShowPreferences", self.open_settings)
            r.createcommand("::tk::mac::Quit", self.quit)
        filem = tk.Menu(bar)
        bar.add_cascade(label="File", menu=filem)
        filem.add_command(label="Add Files…", accelerator="Cmd+O" if IS_MAC else "Ctrl+O", command=self.pick_files)
        filem.add_command(label="Add Folder…", command=self.pick_folder)
        filem.add_separator()
        filem.add_command(label="Save All Cleaned Files…", command=lambda: self.save_files(selected_only=False))
        if not IS_MAC:
            filem.add_separator()
            filem.add_command(label="Settings…", command=self.open_settings)
            filem.add_command(label="Quit", command=self.quit)
        helpm = tk.Menu(bar, name="help")
        bar.add_cascade(label="Help", menu=helpm)
        helpm.add_command(label="What this app can and can't do", command=self.show_limits)
        helpm.add_command(label="Show the log folder", command=lambda: reveal(str(self.layout.log_dir)))
        if not IS_MAC:
            helpm.add_command(label="About", command=self.show_about)
        r.configure(menu=bar)

    def _build_body(self) -> None:
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(12, 4))
        self.tab_text = ttk.Frame(self.nb, padding=12)
        self.tab_files = ttk.Frame(self.nb, padding=12)
        self.nb.add(self.tab_text, text="  Text  ")
        self.nb.add(self.tab_files, text="  Files & Folders  ")
        self._build_text_tab(self.tab_text)
        self._build_files_tab(self.tab_files)

    def _build_statusbar(self) -> None:
        bar = ttk.Frame(self.root, padding=(14, 0, 14, 8))
        bar.pack(fill="x")
        self.svc_dot = ttk.Label(bar, text="●", foreground=TAG_COLORS["busy"])
        self.svc_dot.pack(side="left")
        self.svc_label = ttk.Label(bar, text="Starting the local engine…", style="Small.TLabel")
        self.svc_label.pack(side="left", padx=(6, 0))
        self.local_label = ttk.Label(bar, text="Everything stays on this Mac", style="Small.TLabel")
        self.local_label.pack(side="right")

    def _bind_keys(self) -> None:
        for seq, fn in (("<Command-o>", self.pick_files), ("<Control-o>", self.pick_files)):
            try:
                self.root.bind(seq, lambda e, f=fn: f())
            except tk.TclError:
                pass
        for seq in ("<Command-Return>", "<Control-Return>"):
            try:
                self.txt_in.bind(seq, lambda e: (self.run_text(), "break")[1])
            except tk.TclError:
                pass

    # ---------------------------------------------------------------- text tab
    def _build_text_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(0, weight=1, uniform="cols")
        tab.columnconfigure(1, weight=1, uniform="cols")
        tab.rowconfigure(1, weight=3)
        tab.rowconfigure(5, weight=1)

        ttk.Label(tab, text="Paste your text here", style="Bold.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 4))
        ttk.Label(tab, text="Cleaned text", style="Bold.TLabel").grid(row=0, column=1, sticky="w", padx=(12, 0), pady=(0, 4))

        f_in, self.txt_in = _scrolled_text(tab, readonly=False, height=12)
        f_in.grid(row=1, column=0, sticky="nsew")
        f_out, self.txt_out = _scrolled_text(tab, readonly=True, height=12)
        f_out.grid(row=1, column=1, sticky="nsew", padx=(12, 0))
        self.txt_out.configure(state="disabled")

        left = ttk.Frame(tab)
        left.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.btn_run = ttk.Button(left, text="Inspect / Clean Text", default="active", command=self.run_text)
        self.btn_run.pack(side="left")
        self.btn_clear = ttk.Button(left, text="Clear", command=self.clear_text)
        self.btn_clear.pack(side="left", padx=(8, 0))
        self.btn_text_stop = ttk.Button(left, text="Stop", command=self.engine.cancel)
        self.lbl_in_count = ttk.Label(left, text="", style="Small.TLabel")
        self.lbl_in_count.pack(side="right")

        right = ttk.Frame(tab)
        right.grid(row=2, column=1, sticky="ew", padx=(12, 0), pady=(8, 0))
        self.btn_copy_text = ttk.Button(right, text="Copy cleaned text", command=self.copy_text_output, state="disabled", width=20)
        self.btn_copy_text.pack(side="left")
        self.lbl_out_count = ttk.Label(right, text="", style="Small.TLabel")
        self.lbl_out_count.pack(side="right")

        self.lbl_summary = ttk.Label(tab, text="Paste text above, then press “Inspect / Clean Text”.", wraplength=900,
                                     justify="left")
        self.lbl_summary.grid(row=3, column=0, columnspan=2, sticky="w", pady=(14, 4))
        self.lbl_notice = ttk.Label(tab, text="", wraplength=900, justify="left", foreground=TAG_COLORS["warn"])
        self.lbl_notice.grid(row=4, column=0, columnspan=2, sticky="w")

        cols = ("code", "what", "count", "action")
        self.tree_chars = ttk.Treeview(tab, columns=cols, show="headings", height=5, selectmode="none")
        for c, t, w, a in (("code", "Code", 90, "w"), ("what", "What it is", 380, "w"),
                           ("count", "Count", 60, "e"), ("action", "What was done", 260, "w")):
            self.tree_chars.heading(c, text=t, anchor=a)
            self.tree_chars.column(c, width=w, anchor=a, stretch=(c in ("what", "action")))
        self.tree_chars.grid(row=5, column=0, columnspan=2, sticky="nsew", pady=(4, 0))
        ttk.Label(tab, text=reports.LAYER_A_LIMIT_NOTE, style="Small.TLabel", wraplength=900, justify="left").grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.txt_in.bind("<<Modified>>", self._on_input_modified)

    def _on_input_modified(self, _e=None) -> None:
        if self.txt_in.edit_modified():
            self.txt_in.edit_modified(False)
            n = len(self.txt_in.get("1.0", "end-1c"))
            self.lbl_in_count.configure(text=f"{n:,} characters" if n else "")

    def clear_text(self) -> None:
        self.txt_in.delete("1.0", "end")
        _set_readonly(self.txt_out, "")
        self._full_text = ""
        self.tree_chars.delete(*self.tree_chars.get_children())
        self.lbl_summary.configure(text="Paste text above, then press “Inspect / Clean Text”.")
        self.lbl_notice.configure(text="")
        self.lbl_out_count.configure(text="")
        self.btn_copy_text.configure(state="disabled")
        self.txt_in.focus_set()

    def run_text(self) -> None:
        text = self.txt_in.get("1.0", "end-1c")
        if not text.strip():
            self.lbl_summary.configure(text="There's nothing to clean yet. Paste some text into the left box first.")
            return
        self.btn_run.configure(state="disabled")
        self.btn_text_stop.pack(side="left", padx=(8, 0))
        self.lbl_summary.configure(text="Cleaning…")
        self.lbl_notice.configure(text="")
        self.engine.clean_pasted_text(text)

    def _text_finished(self) -> None:
        self.btn_run.configure(state="normal")
        self.btn_text_stop.pack_forget()

    def _on_text_done(self, res: dict) -> None:
        self._text_finished()
        cleaned = res["cleaned"]
        self._full_text = cleaned
        shown = cleaned if len(cleaned) <= DISPLAY_LIMIT else cleaned[:DISPLAY_LIMIT]
        _set_readonly(self.txt_out, shown)
        summary, rows = reports.build_text_rows(res)
        if len(cleaned) > DISPLAY_LIMIT:
            summary += f"  (The box shows the first {DISPLAY_LIMIT:,} characters; the Copy button copies all of it.)"
        self.lbl_summary.configure(text=summary)
        notice = res.get("notice") or ""
        if res.get("layer_b"):
            notice = "AI rewrite was applied with your local model. Check the result reads the way you want." + (f"  {notice}" if notice else "")
        self.lbl_notice.configure(text=notice)
        self.tree_chars.delete(*self.tree_chars.get_children())
        for r in rows:
            self.tree_chars.insert("", "end", values=r)
        orig = len(self.txt_in.get("1.0", "end-1c"))
        self.lbl_out_count.configure(text=f"{orig:,} → {len(cleaned):,} characters")
        self.btn_copy_text.configure(state="normal")

    def _on_text_error(self, msg: str) -> None:
        self._text_finished()
        self.lbl_summary.configure(text=msg)

    def copy_text_output(self) -> None:
        self._copy(self._full_text, self.btn_copy_text, "Copy cleaned text")

    # ---------------------------------------------------------------- clipboard
    def _copy(self, text: str, button: ttk.Button, original_label: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update_idletasks()
        key = str(button)
        if key in self._flash_jobs:
            self.root.after_cancel(self._flash_jobs[key])
        button.configure(text="Copied ✓")
        self._flash_jobs[key] = self.root.after(1600, lambda: button.configure(text=original_label))

    # ---------------------------------------------------------------- files tab
    def _build_files_tab(self, tab: ttk.Frame) -> None:
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=3)
        tab.rowconfigure(5, weight=2)

        bar = ttk.Frame(tab)
        bar.grid(row=0, column=0, sticky="ew")
        ttk.Button(bar, text="Add Files…", command=self.pick_files).pack(side="left")
        ttk.Button(bar, text="Add Folder…", command=self.pick_folder).pack(side="left", padx=(8, 0))
        self.btn_remove = ttk.Button(bar, text="Remove Selected", command=self.remove_selected)
        self.btn_remove.pack(side="left", padx=(16, 0))
        self.btn_clearlist = ttk.Button(bar, text="Clear List", command=self.clear_list)
        self.btn_clearlist.pack(side="left", padx=(8, 0))
        self.btn_clean = ttk.Button(bar, text="Clean All", default="active", command=lambda: self.run_batch("clean"))
        self.btn_clean.pack(side="right")
        self.btn_inspect = ttk.Button(bar, text="Inspect Only", command=lambda: self.run_batch("inspect"))
        self.btn_inspect.pack(side="right", padx=(0, 8))
        self.btn_stop = ttk.Button(bar, text="Stop", command=self.engine.cancel, state="disabled")
        self.btn_stop.pack(side="right", padx=(0, 8))

        hint = ("Drag files or folders here, or use the buttons above." if self.dnd_ok
                else "Use the buttons above to add files or folders (you can also drop them on the app's Dock icon).")
        self.lbl_hint = ttk.Label(tab, text=hint, style="Small.TLabel")
        self.lbl_hint.grid(row=1, column=0, sticky="w", pady=(6, 4))

        wrap = ttk.Frame(tab)
        wrap.grid(row=2, column=0, sticky="nsew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        cols = ("type", "size", "status", "detail")
        self.tree = ttk.Treeview(wrap, columns=cols, show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="File", anchor="w")
        self.tree.column("#0", width=300, anchor="w", stretch=True)
        for c, t, w, a, s in (("type", "Type", 90, "w", False), ("size", "Size", 80, "e", False),
                              ("status", "Status", 130, "w", False), ("detail", "Details", 320, "w", True)):
            self.tree.heading(c, text=t, anchor=a)
            self.tree.column(c, width=w, anchor=a, stretch=s)
        for tag, color in TAG_COLORS.items():
            self.tree.tag_configure(tag, foreground=color)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._show_preview())
        self.tree.bind("<BackSpace>", lambda e: self.remove_selected())
        self.tree.bind("<Delete>", lambda e: self.remove_selected())
        if self.dnd_ok:
            for w in (tab, self.tree, self.lbl_hint):
                dnd.register(w, self.add_paths)

        prog = ttk.Frame(tab)
        prog.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        prog.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(prog, mode="determinate", maximum=1)
        self.progress.grid(row=0, column=0, sticky="ew")
        self.lbl_progress = ttk.Label(prog, text="", style="Small.TLabel")
        self.lbl_progress.grid(row=1, column=0, sticky="w", pady=(2, 0))

        ttk.Label(tab, text="Preview", style="Bold.TLabel").grid(row=4, column=0, sticky="w", pady=(8, 4))
        self.pv = ttk.Notebook(tab)
        self.pv.grid(row=5, column=0, sticky="nsew")
        f1, self.txt_summary = _scrolled_text(self.pv, readonly=True, height=6, mono=True)
        f2, self.txt_cleaned = _scrolled_text(self.pv, readonly=True, height=6, mono=True)
        self.pv.add(f1, text="What was found / removed")
        self.pv.add(f2, text="Cleaned text")
        _set_readonly(self.txt_summary, "Click a file above to see what was found or removed.")
        _set_readonly(self.txt_cleaned, "")

        act = ttk.Frame(tab)
        act.grid(row=6, column=0, sticky="ew", pady=(8, 0))
        self.btn_copy_item = ttk.Button(act, text="Copy this file's cleaned text", command=self.copy_item_text, state="disabled", width=27)
        self.btn_copy_item.pack(side="left")
        self.btn_copy_all = ttk.Button(act, text="Copy all cleaned text", command=self.copy_all_text, state="disabled", width=20)
        self.btn_copy_all.pack(side="left", padx=(8, 0))
        self.btn_copy_sum = ttk.Button(act, text="Copy summary", command=self.copy_summary, state="disabled", width=14)
        self.btn_copy_sum.pack(side="left", padx=(8, 0))
        self.btn_replace = ttk.Button(act, text="Replace Originals…", command=self.replace_originals, state="disabled")
        self.btn_replace.pack(side="right")
        self.btn_save_sel = ttk.Button(act, text="Save Selected…", command=lambda: self.save_files(selected_only=True), state="disabled")
        self.btn_save_sel.pack(side="right", padx=(0, 8))
        self.btn_save_all = ttk.Button(act, text="Save All Cleaned…", command=lambda: self.save_files(selected_only=False), state="disabled")
        self.btn_save_all.pack(side="right", padx=(0, 8))

    # ----- adding files
    def pick_files(self) -> None:
        paths = filedialog.askopenfilenames(parent=self.root, title="Choose files to clean")
        if paths:
            self.add_paths(list(paths))

    def pick_folder(self) -> None:
        d = filedialog.askdirectory(parent=self.root, title="Choose a folder to clean")
        if d:
            self.add_paths([d])

    def add_paths(self, paths: list[str]) -> None:
        paths = [p for p in paths if p]
        if not paths:
            return
        self.nb.select(self.tab_files)
        self.lbl_progress.configure(text="Reading the list of files…")

        def work() -> None:
            cands, ignored = collect(paths)
            known = {i.path for i in self.items.values()}
            cands = [c for c in cands if c.path not in known]
            self.events.put(("added", self.engine.make_items(cands), ignored))

        threading.Thread(target=work, name="collect", daemon=True).start()

    def _on_added(self, items: list[Item], ignored: int) -> None:
        for it in items:
            self.items[str(it.id)] = it
            self.tree.insert("", "end", iid=str(it.id), text=it.rel, values=self._row(it), tags=(STATUS_TAG.get(it.status, ""),))
        bits = [f"Added {len(items)} file{'s' if len(items) != 1 else ''}."]
        if ignored:
            bits.append(f"{ignored} file{'s' if ignored != 1 else ''} inside folders were skipped because their type isn't supported.")
        self.lbl_progress.configure(text=" ".join(bits))
        self._sync_buttons()

    @staticmethod
    def _row(it: Item) -> tuple:
        return (it.label, human_size(it.size), f"{reports.ICONS.get(it.status, '')} {it.status}", it.detail)

    def remove_selected(self) -> None:
        if self.engine.busy:
            return
        for iid in self.tree.selection():
            it = self.items.pop(iid, None)
            if it:
                self.engine.discard_item_output(it)
            self.tree.delete(iid)
        self._show_preview()
        self._sync_buttons()

    def clear_list(self) -> None:
        if self.engine.busy:
            return
        for it in self.items.values():
            self.engine.discard_item_output(it)
        self.items.clear()
        self.tree.delete(*self.tree.get_children())
        self.progress.configure(value=0)
        self.lbl_progress.configure(text="")
        self._show_preview()
        self._sync_buttons()

    # ----- running
    def run_batch(self, mode: str) -> None:
        items = [i for i in self.items.values() if i.supported]
        if not items:
            self.lbl_progress.configure(text="Add some supported files first.")
            return
        if not self.engine.start_batch(list(self.items.values()), mode):
            self.lbl_progress.configure(text="Another job is still running.")
            return
        self.progress.configure(maximum=max(len(items), 1), value=0)
        self._sync_buttons(busy=True)

    def _sync_buttons(self, busy: bool | None = None) -> None:
        busy = self.engine.busy if busy is None else busy
        has_items = any(i.supported for i in self.items.values())
        st = lambda ok: "normal" if ok else "disabled"
        self.btn_clean.configure(state=st(has_items and not busy))
        self.btn_inspect.configure(state=st(has_items and not busy))
        self.btn_stop.configure(state=st(busy))
        self.btn_remove.configure(state=st(not busy))
        self.btn_clearlist.configure(state=st(not busy and bool(self.items)))
        saveable = [i for i in self.items.values() if i.out_path]
        sel = [self.items[s] for s in self.tree.selection() if s in self.items and self.items[s].out_path]
        self.btn_save_all.configure(state=st(bool(saveable) and not busy))
        self.btn_replace.configure(state=st(bool(saveable) and not busy))
        self.btn_save_sel.configure(state=st(bool(sel) and not busy))
        any_text = any(self._item_text_source(i) for i in self.items.values())
        self.btn_copy_all.configure(state=st(any_text))

    # ----- preview
    def _selected_item(self) -> Item | None:
        sel = self.tree.selection()
        return self.items.get(sel[0]) if sel else None

    def _item_text_source(self, it: Item) -> str | None:
        """Path of the readable cleaned text for this item, if it has one."""
        if not it.textlike or it.mode != "clean":
            return None
        if it.out_path and os.path.exists(it.out_path):
            return it.out_path
        if it.status == reports.CLEAN and os.path.exists(it.path):
            return it.path  # nothing was removed, so the original is the cleaned text
        return None

    def _read_item_text(self, it: Item, limit: int | None = None) -> str | None:
        src = self._item_text_source(it)
        if not src:
            return None
        try:
            size = os.path.getsize(src)
            if size > PREVIEW_READ_LIMIT:
                return None
            with open(src, "rb") as fh:
                raw = fh.read()
            return raw.decode("utf-8", errors="replace")
        except OSError:
            return None

    def _show_preview(self) -> None:
        it = self._selected_item()
        if not it:
            _set_readonly(self.txt_summary, "Click a file above to see what was found or removed.")
            _set_readonly(self.txt_cleaned, "")
            for b in (self.btn_copy_item, self.btn_copy_sum):
                b.configure(state="disabled")
            self._sync_buttons()
            return
        _set_readonly(self.txt_summary, it.summary or f"{it.name}\nResult: {it.status}\n{it.detail}")
        text = self._read_item_text(it)
        if text is None:
            if it.textlike and it.mode != "clean":
                msg = "Press “Clean All” to see the cleaned text here."
            elif it.textlike and it.mode == "clean" and self._item_text_source(it):
                msg = "This file is too large to show here. Use Save to write it to a folder."
            else:
                msg = "There's no text to show for this kind of file. The left tab lists what was removed."
            _set_readonly(self.txt_cleaned, msg)
            self.btn_copy_item.configure(state="disabled")
        else:
            shown = text if len(text) <= DISPLAY_LIMIT else text[:DISPLAY_LIMIT] + "\n\n[Preview cut short. Copy copies everything.]"
            _set_readonly(self.txt_cleaned, shown)
            self.btn_copy_item.configure(state="normal")
            self.pv.select(1)
        self.btn_copy_sum.configure(state="normal" if it.summary else "disabled")
        self._sync_buttons()

    def copy_item_text(self) -> None:
        it = self._selected_item()
        if it and (text := self._read_item_text(it)) is not None:
            self._copy(text, self.btn_copy_item, "Copy this file's cleaned text")

    def copy_summary(self) -> None:
        it = self._selected_item()
        if it and it.summary:
            self._copy(it.summary, self.btn_copy_sum, "Copy summary")

    def copy_all_text(self) -> None:
        parts: list[str] = []
        for it in self.items.values():
            t = self._read_item_text(it)
            if t is not None:
                parts.append(f"===== {it.rel} =====\n{t}")
        if not parts:
            self.lbl_progress.configure(text="No cleaned text to copy yet. Press “Clean All” first.")
            return
        self._copy("\n\n".join(parts), self.btn_copy_all, "Copy all cleaned text")

    # ----- saving
    def save_files(self, selected_only: bool) -> None:
        pool = [self.items[s] for s in self.tree.selection() if s in self.items] if selected_only else list(self.items.values())
        pool = [i for i in pool if i.out_path]
        if not pool:
            self.lbl_progress.configure(text="Nothing to save yet. Press “Clean All” first.")
            return
        d = filedialog.askdirectory(parent=self.root, title="Where should the cleaned copies go?", mustexist=False)
        if not d:
            return
        res = saver.save_to_folder(pool, d, add_suffix=self.settings.add_suffix_on_save)
        msg = res.summary()
        if res.failed:
            msg += "\n\nCouldn't save:\n" + "\n".join(f"  {n}: {why}" for n, why in res.failed[:8])
        if res.saved:
            msg += f"\n\nSaved in:\n{d}\n\nYour original files were not touched.\n\nOpen the folder?"
            if messagebox.askyesno(APP_NAME, msg, parent=self.root):
                reveal(d)
        else:
            messagebox.showinfo(APP_NAME, msg, parent=self.root)
        self.lbl_progress.configure(text=res.summary())

    def replace_originals(self) -> None:
        pool = [i for i in self.items.values() if i.out_path]
        if not pool:
            return
        ok = messagebox.askokcancel(
            APP_NAME,
            f"This will overwrite {len(pool)} original file{'s' if len(pool) != 1 else ''} with the cleaned version{'s' if len(pool) != 1 else ''}.\n\n"
            "You can't undo this from the app. If you're not sure, press Cancel and use “Save All Cleaned…” instead, "
            "which keeps your originals.",
            icon="warning", default="cancel", parent=self.root)
        if not ok:
            return
        res = saver.replace_originals(pool)
        msg = res.summary()
        if res.skipped:
            msg += "\n\nSkipped:\n" + "\n".join(f"  {n}: {why}" for n, why in res.skipped[:8])
        if res.failed:
            msg += "\n\nCouldn't replace:\n" + "\n".join(f"  {n}: {why}" for n, why in res.failed[:8])
        messagebox.showinfo(APP_NAME, msg, parent=self.root)
        replaced = {p for _, p in res.saved}
        for it in pool:
            if it.path in replaced:
                self.engine.discard_item_output(it)
                it.status, it.detail = reports.CLEAN, "Original replaced with the cleaned version"
                self.tree.item(str(it.id), values=self._row(it), tags=(STATUS_TAG[it.status],))
        self._show_preview()
        self.lbl_progress.configure(text=res.summary())

    # ---------------------------------------------------------------- events from the engine
    def _poll(self) -> None:
        if self._closing:
            return
        try:
            for _ in range(200):
                ev = self.events.get_nowait()
                self._dispatch(ev)
        except queue.Empty:
            pass
        self.root.after(80, self._poll)

    def _dispatch(self, ev: tuple) -> None:
        kind = ev[0]
        if kind == "service":
            _, state, msg = ev
            color = {"ready": TAG_COLORS["good"], "failed": TAG_COLORS["bad"]}.get(state, TAG_COLORS["busy"])
            self.svc_dot.configure(foreground=color)
            self.svc_label.configure(text=msg)
        elif kind == "item":
            it: Item = ev[1]
            if str(it.id) in self.items:
                self.tree.item(str(it.id), values=self._row(it), tags=(STATUS_TAG.get(it.status, ""),))
                sel = self.tree.selection()
                if sel and sel[0] == str(it.id) and it.status != reports.WORKING:
                    self._show_preview()
        elif kind == "progress":
            _, done, total, name = ev
            self.progress.configure(maximum=max(total, 1), value=done)
            self.lbl_progress.configure(text=(f"Working on {name}  ({done + 1} of {total})" if name else f"{done} of {total} done"))
        elif kind == "batch_done":
            _, mode, stopped, tally = ev
            self._sync_buttons(busy=False)
            parts = [f"{n} {s.lower()}" for s, n in tally.items()]
            head = "Stopped. " if stopped else ("Inspection finished. " if mode == "inspect" else "Cleaning finished. ")
            self.lbl_progress.configure(text=head + (", ".join(parts) + "." if parts else ""))
            self._show_preview()
        elif kind == "added":
            self._on_added(ev[1], ev[2])
        elif kind == "text_done":
            self._on_text_done(ev[1])
        elif kind == "text_error":
            self._on_text_error(ev[1])

    # ---------------------------------------------------------------- dialogs
    def open_settings(self) -> None:
        SettingsDialog(self)

    def show_about(self) -> None:
        messagebox.showinfo(
            f"About {APP_NAME}",
            f"{APP_NAME} {APP_VERSION}\n\n"
            f"A simple window around the open-source {WRAPPED_REPO} ({WRAPPED_VERSION}, MIT licence).\n"
            "Everything runs on this Mac. Your text and files are never sent anywhere.\n\n"
            "Not affiliated with the authors of that project.",
            parent=self.root)

    def show_limits(self) -> None:
        messagebox.showinfo(
            "What this app can and can't do",
            "It can remove: hidden characters in text (zero-width, bidi marks, odd spaces), and "
            "provenance data in files (C2PA / Content Credentials, EXIF, XMP, document properties, audio and video tags).\n\n"
            "It can't remove: watermarks that live in the wording itself (statistical watermarks), or marks baked into the "
            "pixels of an image or the sound of audio.\n\n"
            "A file marked “Already clean” had nothing the engine knows how to remove. That is not a guarantee that no "
            "watermark exists.",
            parent=self.root)

    def _on_tk_error(self, exc, val, tb) -> None:
        log.error("UI error", exc_info=(exc, val, tb))
        try:
            self.lbl_progress.configure(text=f"Something unexpected happened ({val}). It was logged; you can keep working.")
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- quitting
    def quit(self) -> None:
        if self._closing:
            return
        if self.engine.busy:
            if not messagebox.askokcancel(APP_NAME, "A job is still running. Quit anyway?", parent=self.root, icon="warning"):
                return
        self._closing = True
        self.root.withdraw()
        try:
            self.engine.shutdown()
        finally:
            self.root.destroy()


class SettingsDialog(tk.Toplevel):
    def __init__(self, app: App):
        super().__init__(app.root)
        self.app = app
        self.title("Settings")
        self.transient(app.root)
        self.resizable(False, False)
        s = app.settings
        lb = s.layer_b
        self.v = {
            "remove_bidi": tk.BooleanVar(value=s.remove_bidi),
            "normalize_spaces": tk.BooleanVar(value=s.normalize_spaces),
            "homoglyphs": tk.BooleanVar(value=s.homoglyphs),
            "nfkc": tk.BooleanVar(value=s.nfkc),
            "keep_harmless_metadata": tk.BooleanVar(value=s.keep_harmless_metadata),
            "add_suffix_on_save": tk.BooleanVar(value=s.add_suffix_on_save),
            "lb_enabled": tk.BooleanVar(value=lb.enabled),
            "lb_backend": tk.StringVar(value=lb.backend),
            "lb_url": tk.StringVar(value=lb.base_url),
            "lb_model": tk.StringVar(value=lb.model),
            "lb_key": tk.StringVar(value=lb.api_key),
        }
        pad = ttk.Frame(self, padding=16)
        pad.pack(fill="both", expand=True)

        def check(parent, key, text, note=None):
            ttk.Checkbutton(parent, text=text, variable=self.v[key]).pack(anchor="w", pady=(4, 0))
            if note:
                ttk.Label(parent, text=note, style="Small.TLabel", wraplength=470, justify="left").pack(anchor="w", padx=(22, 0))

        ttk.Label(pad, text="Text cleaning", style="Bold.TLabel").pack(anchor="w")
        check(pad, "remove_bidi", "Remove text-direction marks (bidi)")
        check(pad, "normalize_spaces", "Turn unusual spaces into normal spaces")
        check(pad, "homoglyphs", "Also swap look-alike letters (stricter)",
              "Replaces things like a Cyrillic “а” with a Latin “a”. Can change genuine non-English text, so it's off by default.")
        check(pad, "nfkc", "Normalise compatibility characters (NFKC)",
              "Rewrites things like “ﬁ” as “fi” and full-width letters as normal ones.")
        ttk.Separator(pad).pack(fill="x", pady=12)
        ttk.Label(pad, text="Files", style="Bold.TLabel").pack(anchor="w")
        check(pad, "keep_harmless_metadata", "Keep harmless metadata (camera model, dates)",
              "Off means all metadata is removed, which is the safer choice.")
        check(pad, "add_suffix_on_save", "Add “-cleaned” to the name when saving copies")
        ttk.Separator(pad).pack(fill="x", pady=12)
        ttk.Label(pad, text="AI rewrite (advanced, off by default)", style="Bold.TLabel").pack(anchor="w")
        ttk.Label(pad, text="Only for people who run a language model on this Mac (for example Ollama). Text goes to that "
                            "program and nowhere else. Leave this off unless you know you want it.",
                  style="Small.TLabel", wraplength=470, justify="left").pack(anchor="w", pady=(2, 4))
        ttk.Checkbutton(pad, text="Use a local AI model to rewrite pasted text", variable=self.v["lb_enabled"]).pack(anchor="w")
        grid = ttk.Frame(pad)
        grid.pack(fill="x", padx=(22, 0), pady=(6, 0))
        grid.columnconfigure(1, weight=1)
        for r, (label, widget) in enumerate((
            ("Program", ttk.Combobox(grid, textvariable=self.v["lb_backend"], values=["ollama", "openai-compatible"], state="readonly", width=20)),
            ("Address", ttk.Entry(grid, textvariable=self.v["lb_url"], width=34)),
            ("Model name", ttk.Entry(grid, textvariable=self.v["lb_model"], width=34)),
            ("Key (if needed)", ttk.Entry(grid, textvariable=self.v["lb_key"], width=34, show="•")),
        )):
            ttk.Label(grid, text=label).grid(row=r, column=0, sticky="w", pady=2)
            widget.grid(row=r, column=1, sticky="ew", padx=(8, 0), pady=2)
        self.lbl_err = ttk.Label(pad, text="", foreground=TAG_COLORS["bad"], wraplength=470, justify="left")
        self.lbl_err.pack(anchor="w", pady=(8, 0))
        btns = ttk.Frame(pad)
        btns.pack(fill="x", pady=(12, 0))
        ttk.Button(btns, text="Save", default="active", command=self.ok).pack(side="right")
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right", padx=(0, 8))
        self.bind("<Escape>", lambda e: self.destroy())
        self.bind("<Return>", lambda e: self.ok())
        self.update_idletasks()
        try:
            self.grab_set()
        except tk.TclError:
            pass

    def ok(self) -> None:
        v = self.v
        old = self.app.settings
        new = settings_mod.Settings(
            remove_bidi=v["remove_bidi"].get(), normalize_spaces=v["normalize_spaces"].get(),
            homoglyphs=v["homoglyphs"].get(), nfkc=v["nfkc"].get(),
            keep_harmless_metadata=v["keep_harmless_metadata"].get(), add_suffix_on_save=v["add_suffix_on_save"].get(),
            layer_b=settings_mod.LayerB(
                enabled=v["lb_enabled"].get(), backend=v["lb_backend"].get(), base_url=v["lb_url"].get().strip(),
                model=v["lb_model"].get().strip(), api_key=v["lb_key"].get(), strategy=old.layer_b.strategy),
        )
        if new.layer_b.enabled:
            if not settings_mod.is_loopback_url(new.layer_b.base_url):
                self.lbl_err.configure(text="For your privacy the address has to be on this Mac: it must start with "
                                            "http://127.0.0.1 or http://localhost.")
                return
            if not new.layer_b.model:
                self.lbl_err.configure(text="Enter the name of the model you want to use, or switch the AI rewrite off.")
                return
        try:
            settings_mod.save(self.app.layout.settings_file, new)
        except OSError as e:
            self.lbl_err.configure(text=f"Couldn't save the settings ({e.strerror or e}).")
            return
        self.app.settings = new
        self.app.engine.settings_changed(old, new)
        self.destroy()
