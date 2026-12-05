"""User settings, stored as one small JSON file. Corrupt or missing file = defaults."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from urllib.parse import urlparse

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


@dataclass
class LayerB:
    """Optional AI rewrite of text through a model running on THIS Mac. Off by default."""

    enabled: bool = False
    backend: str = "ollama"  # "ollama" or "openai-compatible"
    base_url: str = "http://127.0.0.1:11434"
    model: str = ""
    api_key: str = ""  # only some local servers want one; blank is fine
    strategy: str = "paraphrase@0.8"


@dataclass
class Settings:
    # Text cleaning (Layer A, deterministic)
    remove_bidi: bool = True
    normalize_spaces: bool = True
    homoglyphs: bool = False
    nfkc: bool = False
    # Files
    keep_harmless_metadata: bool = False
    add_suffix_on_save: bool = True
    layer_b: LayerB = field(default_factory=LayerB)

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        s = cls()
        if not isinstance(data, dict):
            return s
        for f in fields(cls):
            if f.name == "layer_b" or f.name not in data:
                continue
            default = getattr(s, f.name)
            val = data[f.name]
            if isinstance(default, bool) and isinstance(val, bool):
                setattr(s, f.name, val)
        lb = data.get("layer_b")
        if isinstance(lb, dict):
            for f in fields(LayerB):
                if f.name in lb and isinstance(lb[f.name], type(getattr(s.layer_b, f.name))):
                    setattr(s.layer_b, f.name, lb[f.name])
        return s


def is_loopback_url(url: str) -> bool:
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return False
    return host in LOOPBACK_HOSTS


def load(path: Path) -> Settings:
    try:
        return Settings.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return Settings()


def save(path: Path, settings: Settings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".settings-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(asdict(settings), fh, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
