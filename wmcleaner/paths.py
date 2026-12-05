"""Where things live.

Everything the app writes goes to exactly two folders (plus the small
preferences file macOS itself keeps for any app that opens a file dialog):

    ~/Library/Application Support/Watermark Cleaner/   settings.json
    ~/Library/Caches/com.local.watermarkcleaner/       staging, logs, temp

The Uninstall script removes both, so nothing is left behind.
"""

from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "Watermark Cleaner"
BUNDLE_ID = "com.local.watermarkcleaner"


@dataclass(frozen=True)
class Layout:
    resource_root: Path
    scripts_dir: Path  # watermarks-remover/service/scripts
    config_dir: Path  # watermarks-remover/config
    tools_bin: Path | None  # bundled exiftool / c2patool wrappers (app bundle only)
    support_dir: Path
    cache_dir: Path

    @property
    def staging_dir(self) -> Path:
        return self.cache_dir / "staging"

    @property
    def tmp_dir(self) -> Path:
        return self.cache_dir / "tmp"

    @property
    def log_dir(self) -> Path:
        return self.cache_dir / "logs"

    @property
    def settings_file(self) -> Path:
        return self.support_dir / "settings.json"

    @property
    def strategy_file(self) -> Path:
        return self.cache_dir / "config" / "clean_strategy.json"


def _find_repo_dir(root: Path) -> Path:
    for cand in (root / "watermarks-remover", root / "vendor" / "watermarks-remover"):
        if (cand / "service" / "scripts" / "server.py").is_file():
            return cand
    raise FileNotFoundError(f"watermarks-remover scripts not found under {root}")


def resource_root() -> Path:
    env = os.environ.get("WMC_RESOURCE_ROOT")
    if env:
        return Path(env)
    # <bundle>/Contents/Resources/app/wmcleaner/paths.py  ->  <bundle>/Contents/Resources
    # <source>/app/wmcleaner/paths.py                     ->  <source>
    return Path(__file__).resolve().parents[2]


def data_dirs() -> tuple[Path, Path]:
    override = os.environ.get("WMC_DATA_ROOT")
    if override:
        base = Path(override)
        return base / "Application Support" / APP_NAME, base / "Caches" / BUNDLE_ID
    if sys.platform == "darwin":
        lib = Path.home() / "Library"
        return lib / "Application Support" / APP_NAME, lib / "Caches" / BUNDLE_ID
    # Non-Mac (development only): keep everything in one temp folder.
    base = Path(tempfile.gettempdir()) / "wmcleaner-dev"
    return base / "support", base / "cache"


def get_layout() -> Layout:
    root = resource_root()
    repo = _find_repo_dir(root)
    tools = root / "tools" / "bin"
    support, cache = data_dirs()
    return Layout(
        resource_root=root,
        scripts_dir=repo / "service" / "scripts",
        config_dir=repo / "config",
        tools_bin=tools if tools.is_dir() else None,
        support_dir=support,
        cache_dir=cache,
    )
