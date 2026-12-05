"""Which files the engine can handle, and how they get routed.

The extension tables mirror service/scripts/format_dispatch.py in watermarks-remover
v0.7.0 (tests/test_formats_match_repo.py checks that they still agree).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".avif", ".heic", ".heif", ".bmp", ".gif", ".tiff", ".tif"}
CONTAINER_EXTS = {".svg", ".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".epub", ".html", ".htm", ".md", ".markdown", ".mdx"}
AV_EXTS = {".mp4", ".mov", ".m4a", ".m4v", ".wav", ".mp3", ".flac"}
TEXT_EXTS = {
    ".adoc", ".arb", ".asciidoc", ".astro", ".bash", ".c", ".cc", ".cfg", ".cjs", ".conf", ".cpp", ".cs",
    ".css", ".csv", ".dart", ".gd", ".gdshader", ".go", ".h", ".hpp", ".ini", ".java", ".js", ".json",
    ".jsx", ".kt", ".kts", ".lua", ".mjs", ".org", ".php", ".pl", ".po", ".pot", ".properties", ".ps1",
    ".py", ".r", ".rb", ".resx", ".rs", ".rst", ".scala", ".sh", ".sql", ".strings", ".svelte", ".swift",
    ".tex", ".text", ".toml", ".ts", ".tsv", ".tsx", ".txt", ".vue", ".yaml", ".yml", ".zsh",
}

LABELS = {
    ".pdf": "PDF", ".docx": "Word", ".xlsx": "Excel", ".pptx": "PowerPoint", ".odt": "OpenDocument",
    ".epub": "E-book", ".html": "Web page", ".htm": "Web page", ".md": "Markdown", ".markdown": "Markdown",
    ".mdx": "Markdown", ".svg": "SVG image",
    ".mp4": "Video", ".mov": "Video", ".m4v": "Video",
    ".m4a": "Audio", ".wav": "Audio", ".mp3": "Audio", ".flac": "Audio",
}

# What a folder scan picks up. Explicitly chosen files may be any supported type, but a
# folder scan stays to the document / media types plus plain .txt so that dropping a folder
# of source code or data files does not rewrite them.
FOLDER_SCAN_EXTS = IMAGE_EXTS | CONTAINER_EXTS | AV_EXTS | {".txt", ".text"}

# Types whose cleaned output is readable text we can preview and copy.
TEXTLIKE_EXTS = TEXT_EXTS | {".md", ".markdown", ".mdx", ".html", ".htm", ".svg"}

ROUTE_SERVICE = "service"  # sent to the local service (/clean, /inspect)
ROUTE_CLI = "cli"  # the repo's path-based command-line cleaner, for very large files (streams from disk)
ROUTE_TEXT = "text"  # plain-text files: deterministic Layer A cleaning
ROUTE_NONE = "none"


@dataclass(frozen=True)
class Kind:
    label: str
    route: str
    textlike: bool
    supported: bool


def classify(path: str | os.PathLike, size: int, large_bytes: int) -> Kind:
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXTS:
        label = "Image"
    elif ext in LABELS:
        label = LABELS[ext]
    elif ext in TEXT_EXTS:
        label = "Text"
    else:
        return Kind(ext.lstrip(".").upper() + " file" if ext else "File", ROUTE_NONE, False, False)
    # Plain-text files are not sent to the service: in v0.7.0 its /clean endpoint insists on an AI
    # rewrite for text. The app runs the repo's deterministic Layer A cleaner on them directly.
    if ext in TEXT_EXTS and ext not in CONTAINER_EXTS:
        route = ROUTE_TEXT
    elif size > large_bytes:
        route = ROUTE_CLI  # stream from disk instead of base64 through an HTTP request
    else:
        route = ROUTE_SERVICE
    return Kind(label, route, ext in TEXTLIKE_EXTS, True)


@dataclass
class Candidate:
    path: str
    rel: str  # path relative to the folder's parent, so saved output keeps folder structure


def collect(paths: list[str]) -> tuple[list[Candidate], int]:
    """Expand files and folders into candidates. Returns (candidates, ignored_in_folders)."""
    out: list[Candidate] = []
    ignored = 0
    seen: set[str] = set()
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            base = p.parent
            for root, dirs, files in os.walk(p, followlinks=False):
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                for name in sorted(files):
                    if name.startswith("."):
                        continue
                    fp = Path(root) / name
                    if fp.suffix.lower() not in FOLDER_SCAN_EXTS:
                        ignored += 1
                        continue
                    key = str(fp)
                    if key not in seen and fp.is_file():
                        seen.add(key)
                        out.append(Candidate(key, str(fp.relative_to(base))))
        elif p.is_file():
            key = str(p)
            if key not in seen:
                seen.add(key)
                out.append(Candidate(key, p.name))
    return out, ignored


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1000 or unit == "GB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{n} B"
