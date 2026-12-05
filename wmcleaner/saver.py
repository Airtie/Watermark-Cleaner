"""Saving cleaned files. Rule one: never overwrite anything unless the user explicitly asked.

Only files that were actually changed have a cleaned copy (item.out_path). Files that were already
clean have nothing to save, so they are skipped rather than copied around.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class SaveResult:
    saved: list[tuple[str, str]] = field(default_factory=list)  # (file name, where it went)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (file name, why)
    failed: list[tuple[str, str]] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f"Saved {len(self.saved)} file{'s' if len(self.saved) != 1 else ''}"]
        if self.skipped:
            parts.append(f"skipped {len(self.skipped)}")
        if self.failed:
            parts.append(f"{len(self.failed)} failed")
        return ", ".join(parts) + "."


def _unique(dest: Path) -> Path:
    if not os.path.lexists(dest):
        return dest
    n = 2
    while True:
        cand = dest.with_name(f"{dest.stem} {n}{dest.suffix}")
        if not os.path.lexists(cand):
            return cand
        n += 1


def target_name(name: str, add_suffix: bool) -> str:
    if not add_suffix:
        return name
    p = Path(name)
    return f"{p.stem}-cleaned{p.suffix}"


def _copy_atomic(src: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".wmc-", suffix=".tmp", dir=str(dest.parent))
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _has_output(it) -> bool:
    return bool(it.out_path) and os.path.exists(it.out_path)


def save_to_folder(items, out_dir: str, add_suffix: bool = True, keep_structure: bool = True) -> SaveResult:
    """Write cleaned copies into out_dir. Nothing already there is replaced: a clash becomes "name 2"."""
    res = SaveResult()
    root = Path(out_dir)
    for it in items:
        if not _has_output(it):
            res.skipped.append((it.name, "nothing was changed, so there is no cleaned copy"))
            continue
        rel = Path(it.rel) if keep_structure else Path(it.name)
        dest = root / rel.parent / target_name(rel.name, add_suffix)
        try:
            # Never land on top of the original, even if the user picked its own folder with no suffix.
            if os.path.lexists(dest) and os.path.samefile(dest, it.path):
                dest = dest.with_name(f"{dest.stem}-cleaned{dest.suffix}")
            dest = _unique(dest)
            _copy_atomic(it.out_path, dest)
            res.saved.append((it.name, str(dest)))
        except OSError as e:
            res.failed.append((it.name, e.strerror or str(e)))
    return res


def replace_originals(items) -> SaveResult:
    """Only called after the user confirmed. Skips any file that changed on disk since it was cleaned."""
    res = SaveResult()
    for it in items:
        if not _has_output(it):
            res.skipped.append((it.name, "nothing was changed"))
            continue
        try:
            st = os.stat(it.path)
            if st.st_size != it.size or st.st_mtime_ns != it.mtime_ns:
                res.skipped.append((it.name, "the original changed after it was cleaned, so it was left alone"))
                continue
            _copy_atomic(it.out_path, Path(it.path))
            try:
                os.chmod(it.path, st.st_mode & 0o7777)
            except OSError:
                pass
            new = os.stat(it.path)
            it.size, it.mtime_ns = new.st_size, new.st_mtime_ns
            res.saved.append((it.name, it.path))
        except OSError as e:
            res.failed.append((it.name, e.strerror or str(e)))
    return res
