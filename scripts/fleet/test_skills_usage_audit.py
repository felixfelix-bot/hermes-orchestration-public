#!/usr/bin/env python3
"""Tests for scripts/fleet/skills_usage_audit.py."""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
MOD = HERE / "skills_usage_audit.py"


def _load():
    spec = importlib.util.spec_from_file_location("skills_audit_mod", MOD)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


su = _load()
NOW = datetime(2026, 10, 7, tzinfo=timezone.utc)


def test_audit_buckets():
    usage = {
        "fresh": {"last_used_at": "2026-10-06T00:00:00+00:00"},
        "stale": {"last_used_at": "2026-08-01T00:00:00+00:00"},   # 67d
        "archived": {"last_used_at": "2026-06-01T00:00:00+00:00"},  # 128d
        "never": {"created_at": "2026-10-05T00:00:00+00:00"},
    }
    rep = su.audit(usage, NOW, 30, 90)
    assert rep["never_used"] == ["never"]
    assert [n for n, _ in rep["stale_gt_days"]] == ["stale"]
    assert [n for n, _ in rep["archive_candidates_gt_days"]] == ["archived"]


def test_archived_at_is_excluded():
    usage = {
        "gone": {"archived_at": "2026-09-01T00:00:00+00:00",
                 "last_used_at": "2026-01-01T00:00:00+00:00"},
    }
    rep = su.audit(usage, NOW, 30, 90)
    assert rep["archive_candidates_gt_days"] == []


if __name__ == "__main__":
    import sys
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"] + sys.argv[1:]))
