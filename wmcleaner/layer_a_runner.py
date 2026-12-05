"""Deterministic text cleaning (Layer A) using watermarks-remover's own text_unicode module.

Reads one JSON request on stdin, writes one JSON reply on stdout:
    {"text": "...", "options": {...}, "inspect": true, "clean": true}
    -> {"cleaned": "...", "stats": {...}, "inspect": {...}}

It runs as a separate process so a very long paste never slows down the app window,
and so it can be stopped at any time. This is the same clean_text() that the service
calls first for text; the service itself will not return text without an AI rewrite
step in v0.7.0, which is why the app calls the function directly for pasted text.

Usage: layer_a_runner.py <scripts_dir>
"""

from __future__ import annotations

import json
import os
import sys


def main() -> int:
    try:
        os.nice(5)
    except OSError:
        pass
    sys.path.insert(0, os.path.abspath(sys.argv[1]))
    from text_unicode import clean_text, inspect_text

    req = json.load(sys.stdin)
    text = req["text"]
    opts = req.get("options") or {}
    cleaned, stats = None, None
    if req.get("clean", True):
        cleaned, stats = clean_text(
            text,
            nfkc=bool(opts.get("nfkc")),
            aggressive_homoglyphs=bool(opts.get("aggressive_homoglyphs")),
            normalize_spaces=bool(opts.get("normalize_spaces", True)),
            strip_bidi=bool(opts.get("strip_bidi")),
        )
    insp = None
    if req.get("inspect", True):
        insp = inspect_text(text, aggressive=bool(opts.get("aggressive_homoglyphs"))).to_dict()
    json.dump({"cleaned": cleaned, "stats": stats, "inspect": insp}, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
