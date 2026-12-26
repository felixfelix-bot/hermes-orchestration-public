#!/usr/bin/env python3
"""Fix 4 — resource-monitor z.ai quota: key resolution + payload parse.

Root cause: ``get_quota()`` resolved the "friend" key from
``ZAI_FRIEND_KEY → ZAI_API_KEY`` only, and read a single env file. When
``ZAI_API_KEY`` is rotated away (commented out) and the friend key is instead
carried by ``ZAI_FALLBACK_API_KEY`` (key_rotate.py's source) or a second env
file (zai_proxy scans three), the friend lane silently went
``{"active": false, "windows": []}``.

Fix: ``_resolve_keys`` mirrors the codebase's real sources (ZAI_OUR_KEY for
"ours"; ZAI_FRIEND_KEY → ZAI_FALLBACK_API_KEY → ZAI_API_KEY for "friend"),
``load_env_all`` merges the same three env files zai_proxy scans, and the
limits→windows mapping is extracted into a pure ``_parse_limits`` tested
against a captured real z.ai payload shape.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
RM_PATH = REPO_ROOT / "scripts" / "operator" / "resource-monitor.py"

import importlib.util

_spec = importlib.util.spec_from_file_location("resource_monitor", RM_PATH)
rm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rm)


# ── Fixtures ────────────────────────────────────────────────────────────────

# Captured real z.ai ``data.limits`` entries (shape only; values anonymized).
REAL_LIMITS = [
    {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 12000,
     "currentValue": 818, "remaining": 11181, "percentage": 6,
     "nextResetTime": 1788566159430},
    {"type": "CREDIT_LIMIT", "unit": 6, "number": 168, "usage": 1234000,
     "currentValue": 234000, "remaining": 900000, "percentage": 19,
     "nextResetTime": 1789048078430},
]


# ── Fix 4a: key resolution ──────────────────────────────────────────────────

class TestResolveKeys(unittest.TestCase):
    def test_ours_and_legacy_friend_from_zai_api_key(self):
        keys = rm._resolve_keys({"ZAI_OUR_KEY": "A", "ZAI_API_KEY": "B"})
        self.assertEqual(keys["ours"], "A")
        self.assertEqual(keys["friend"], "B")

    def test_friend_from_fallback_api_key(self):
        # key_rotate.py sources "friend" from ZAI_FALLBACK_API_KEY.
        keys = rm._resolve_keys({"ZAI_OUR_KEY": "A", "ZAI_FALLBACK_API_KEY": "C"})
        self.assertEqual(keys["friend"], "C")

    def test_friend_explicit_wins_over_all(self):
        env = {"ZAI_OUR_KEY": "A", "ZAI_FRIEND_KEY": "F",
               "ZAI_FALLBACK_API_KEY": "C", "ZAI_API_KEY": "B"}
        keys = rm._resolve_keys(env)
        self.assertEqual(keys["friend"], "F")

    @patch.dict(os.environ, {}, clear=True)
    def test_friend_none_when_all_absent(self):
        keys = rm._resolve_keys({"ZAI_OUR_KEY": "A"})
        self.assertIsNone(keys["friend"])

    @patch.dict(os.environ, {}, clear=True)
    def test_ours_none_when_absent(self):
        keys = rm._resolve_keys({"ZAI_API_KEY": "B"})
        self.assertIsNone(keys["ours"])
        self.assertEqual(keys["friend"], "B")


class TestLoadEnvAll(unittest.TestCase):
    def test_first_definition_wins_across_files(self):
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "a.env"
            p1.write_text("ZAI_OUR_KEY=first\nZAI_API_KEY=friend1\n")
            p2 = Path(td) / "b.env"
            p2.write_text("ZAI_OUR_KEY=second\n")
            env = rm.load_env_all([str(p1), str(p2)])
        self.assertEqual(env["ZAI_OUR_KEY"], "first")
        self.assertEqual(env["ZAI_API_KEY"], "friend1")

    def test_commented_lines_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "a.env"
            p1.write_text("# ZAI_API_KEY=dead\nZAI_OUR_KEY=live\n")
            env = rm.load_env_all([str(p1)])
        self.assertNotIn("ZAI_API_KEY", env)
        self.assertEqual(env["ZAI_OUR_KEY"], "live")


# ── Fix 4b: payload-shape parse ─────────────────────────────────────────────

class TestParseLimits(unittest.TestCase):
    def test_real_payload_shape_parses_and_sorts(self):
        now = 1_788_560_000.0
        ws = rm._parse_limits(REAL_LIMITS, now)
        self.assertEqual([w["name"] for w in ws], ["5-hour", "weekly"])
        self.assertEqual(ws[0]["used_pct"], 6)
        self.assertEqual(ws[1]["used_pct"], 19)
        self.assertEqual(ws[0]["raw"]["unit_label"], "hour")
        self.assertEqual(ws[1]["raw"]["unit_label"], "week")
        self.assertIsNotNone(ws[0]["hours_left"])
        self.assertEqual(ws[0]["type"], "CREDIT_LIMIT")

    def test_empty_limits(self):
        self.assertEqual(rm._parse_limits([], 1_788_560_000.0), [])
        self.assertEqual(rm._parse_limits(None, 1_788_560_000.0), [])


# ── Fix 4c: end-to-end get_quota shape ──────────────────────────────────────

class TestGetQuota(unittest.TestCase):
    def setUp(self):
        rm._quota_cache["ts"] = 0
        rm._quota_cache["data"] = {}

    def test_friend_populated_when_fallback_key_present(self):
        env = {"ZAI_OUR_KEY": "A", "ZAI_FALLBACK_API_KEY": "B"}
        with patch.object(rm, "load_env_all", return_value=env), \
             patch.object(rm, "_fetch_quota_raw", return_value=REAL_LIMITS):
            q = rm.get_quota()
        self.assertTrue(q["ours"]["active"])
        self.assertTrue(q["friend"]["active"])
        self.assertEqual(len(q["friend"]["windows"]), 2)

    def test_friend_skipped_when_no_key_resolves(self):
        env = {"ZAI_OUR_KEY": "A"}
        with patch.object(rm, "load_env_all", return_value=env), \
             patch.object(rm, "_fetch_quota_raw", return_value=REAL_LIMITS) as m:
            q = rm.get_quota()
        self.assertTrue(q["ours"]["active"])
        self.assertFalse(q["friend"]["active"])
        self.assertEqual(q["friend"]["windows"], [])
        # Only the "ours" key was ever fetched — friend resolved to None.
        m.assert_called_once_with("A")


if __name__ == "__main__":
    unittest.main()
