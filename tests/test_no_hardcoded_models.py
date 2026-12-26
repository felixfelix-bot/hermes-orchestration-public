#!/usr/bin/env python3
"""tests/test_no_hardcoded_models.py — ratchet against hardcoded model choices (M6).

Model *choices* must come from the registry (``scripts/fleet/model_registry.py``
+ ``state/fleet/model_tiers.yaml``), never a literal, because model ids churn
fast (glm-5.2 → glm-5.3, glm-4.5 removed, deepseek v4.1 …).

A provider's advertised model list IS data (a catalog), so some files are
allowed to contain model ids. ``state/fleet/model_literal_allowlist.json`` lists
them and is a **ratchet**: it may only shrink. Any model literal found in a file
not on that list fails this test — i.e. new hardcoded choices are blocked.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST = ROOT / "state/fleet/model_literal_allowlist.json"

MODEL_RE = re.compile(
    r"(glm-[0-9][0-9a-zA-Z.:_-]*|kimi-[a-z0-9][a-z0-9._-]*"
    r"|deepseek-[a-z0-9][a-z0-9._-]*|qwen[0-9][0-9a-zA-Z.:_-]*"
    r"|gpt-[0-9][0-9a-zA-Z.-]*|claude-[a-z0-9][a-z0-9.-]*"
    r"|gemini-[a-z0-9][a-z0-9.-]*|llama[0-9][a-z0-9.:_-]*"
    r"|mistral-[a-z0-9][a-z0-9.-]*|grok-[a-z0-9][a-z0-9.-]*)"
)


def _allowlist() -> set[str]:
    try:
        data = json.loads(ALLOWLIST.read_text())
    except (OSError, ValueError):
        return set()
    cat = data.get("catalogs") or []
    return {str(p) for p in cat}


def _scan() -> dict[str, int]:
    hits: dict[str, int] = {}
    for p in sorted((ROOT / "scripts").rglob("*")):
        if not p.is_file() or p.suffix not in (".py", ".sh"):
            continue
        rel = str(p.relative_to(ROOT))
        if "__pycache__" in rel or rel.endswith(".bak"):
            continue
        name = p.name
        if name.startswith("test_") or name.endswith("_test.py") or "/tests/" in rel:
            continue
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        n = len(MODEL_RE.findall(text))
        if n:
            hits[rel] = n
    return hits


def test_no_new_hardcoded_models():
    allow = _allowlist()
    hits = _scan()
    offenders = {p: n for p, n in hits.items() if p not in allow}
    assert not offenders, (
        "hardcoded model id(s) in files not on the catalog allowlist — use "
        "scripts/fleet/model_registry.py instead:\n  "
        + "\n  ".join(f"{p} ({n})" for p, n in sorted(offenders.items()))
    )


def test_allowlist_only_shrinks():
    """Every allowlisted file must still exist and still contain a literal.

    Guards against a stale allowlist that silently widens the ratchet."""
    allow = _allowlist()
    hits = _scan()
    stale = sorted(p for p in allow if p not in hits)
    assert not stale, (
        "allowlist entries no longer needed (remove them to tighten the "
        "ratchet):\n  " + "\n  ".join(stale)
    )


def test_allowlist_is_from_the_manifest_era():
    # sanity: the allowlist file exists and is well-formed
    data = json.loads(ALLOWLIST.read_text())
    assert data.get("version") == 1
    assert isinstance(data.get("catalogs"), list)


if __name__ == "__main__":
    rc = 0
    for fn in (test_no_new_hardcoded_models, test_allowlist_only_shrinks,
               test_allowlist_is_from_the_manifest_era):
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as e:
            print(f"FAIL {fn.__name__}: {e}")
            rc = 1
    sys.exit(rc)
