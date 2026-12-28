#!/usr/bin/env python3
"""High-confidence guard: no real private-key material is tracked in git.

A PEM header alone is harmless (docs quote them constantly), so this checks for
a PEM header immediately followed by a decodable base64 key body — the shape of
an actual committed private key. Placeholders (`<your-key>`) and prose do not
match.
"""
from __future__ import annotations

import base64
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PEM = re.compile(r"BEGIN [A-Z ]*PRIVATE KEY")
BODY = re.compile(r"^[A-Za-z0-9+/=]{40,}$")


def _tracked_files() -> list[Path]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                         capture_output=True)
    files = []
    for raw in out.stdout.split(b"\0"):
        if not raw:
            continue
        fp = ROOT / raw.decode("utf-8", "replace")
        try:
            if fp.is_file() and fp.stat().st_size < 2_000_000:
                files.append(fp)
        except OSError:
            continue
    return files


def _has_real_key_body(lines: list[str], start: int) -> bool:
    for j in range(start + 1, min(start + 6, len(lines))):
        s = lines[j].strip()
        if not BODY.match(s):
            continue
        try:
            base64.b64decode(s + "=" * (-len(s) % 4), validate=True)
            return True
        except Exception:
            continue
    return False


def test_no_real_private_key_material_tracked() -> None:
    offenders = []
    for fp in _tracked_files():
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines):
            if PEM.search(line) and _has_real_key_body(lines, i):
                offenders.append(f"{fp.relative_to(ROOT)}:{i + 1}")
    assert not offenders, f"real private-key material committed: {offenders}"
