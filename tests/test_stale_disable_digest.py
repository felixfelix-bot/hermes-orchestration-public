#!/usr/bin/env python3
"""P4 (kanban t_2ddb1982) — stale-disable metric + disabled-lanes digest block.

Self-heal disable policy 2026-09-08: ``.key_disabled_<name>`` is the ONLY
non-self-healing disable in the router. Four same-second flags silently stood
every ollama lane down for 2+ days (2026-09-06) while the keys were healthy and
the account was 96% under its cap. P4 makes those flags visible — in the daily
digest and as a low/medium alert — instead of waiting for a human to notice.

What is pinned here:
  * the metric fires on a live lane (healthy=1, or 0 failures + NULL error) and
    does NOT fire on a lane that is genuinely failing (no wolf-crying);
  * a lane with no key_health row is unknown, not stale;
  * the flag inventory reads the P1 ``.meta`` sidecar (auto/operator) and falls
    back to mtime + ``unclassified`` for legacy flags, and never mistakes a
    sidecar for a flag;
  * the digest block carries name/age/placed_by/STALE, is capped at 3 lines and
    can never push the digest past its 15-line Signal budget;
  * severity is low (operator) / medium (auto, unclassified) — never critical;
  * the alert is deduped, so a rotted flag cannot become alert spam.

Run: python3 -m pytest tests/test_stale_disable_digest.py -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
_SRC = HERE.parent / "state" / "manager" / "scripts"

_MOD = None
_TMP_HOME = None


def _mod():
    """Import the cron script ONCE, with HOME pointed at a scratch dir.

    The script runs its checks at import time (it IS a cron job), so a real
    import would fire the live digest and stamp today's date into the live
    digest state file. HOME is redirected for the import only, then restored —
    the module keeps the scratch paths it resolved, so every state write lands
    in the sandbox.
    """
    global _MOD, _TMP_HOME
    if _MOD is not None:
        return _MOD
    import atexit
    import shutil
    import tempfile
    _TMP_HOME = tempfile.mkdtemp(prefix="p4-stale-disable-home-")
    atexit.register(shutil.rmtree, _TMP_HOME, True)
    (Path(_TMP_HOME) / ".hermes" / "bot").mkdir(parents=True, exist_ok=True)
    saved_home = os.environ.get("HOME")
    os.environ["HOME"] = _TMP_HOME
    try:
        spec = importlib.util.spec_from_file_location(
            "cost_escalation_check", _SRC / "cost-escalation-check.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["cost_escalation_check"] = module
        spec.loader.exec_module(module)
    finally:
        if saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved_home
    _MOD = module
    return _MOD


@pytest.fixture()
def mod():
    return _mod()


@pytest.fixture()
def bot(tmp_path):
    """A scratch ~/.hermes/bot with flags + P1 sidecars."""
    d = tmp_path / "bot"
    d.mkdir()
    return d


def _flag(bot_dir, name, placed_by=None, age_days=3.0, reason="test"):
    """Place a `.key_disabled_<name>` flag (+ sidecar when placed_by given)."""
    flag = bot_dir / f".key_disabled_{name}"
    flag.write_text("")
    if placed_by is not None:
        meta = {"placed_by": placed_by, "placed_at": time.time() - age_days * 86400,
                "reason": reason, "expiry": None}
        (bot_dir / f".key_disabled_{name}.meta").write_text(json.dumps(meta))
    return flag


def _db(health_rows=(), ok_calls=()):
    """In-memory stand-in for zai_usage.db (key_health + api_calls)."""
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE key_health (key_name TEXT PRIMARY KEY, healthy INTEGER,"
              " failure_count INTEGER, last_error_type TEXT)")
    for name, healthy, failures, err in health_rows:
        c.execute("INSERT INTO key_health VALUES (?,?,?,?)", (name, healthy, failures, err))
    c.execute("CREATE TABLE api_calls (ts REAL, key_name TEXT, status_code INTEGER)")
    for name, count in ok_calls:
        for i in range(count):
            c.execute("INSERT INTO api_calls VALUES (?,?,200)",
                      (time.time() - 60 - i, name))
    c.commit()
    return c


# ── metric ───────────────────────────────────────────────────────────────────

def test_metric_healthy_flag_is_stale(mod):
    stale, evidence = mod._stale_disable_metric({"healthy": 1, "failure_count": 4,
                                                 "last_error_type": "429"})
    assert stale is True
    assert "healthy=1" in evidence


def test_metric_zero_failures_null_error_is_stale(mod):
    stale, evidence = mod._stale_disable_metric({"healthy": 0, "failure_count": 0,
                                                 "last_error_type": None})
    assert stale is True
    assert "failure_count=0" in evidence


def test_metric_empty_string_error_counts_as_null(mod):
    stale, _ = mod._stale_disable_metric({"healthy": 0, "failure_count": 0,
                                          "last_error_type": ""})
    assert stale is True


def test_metric_failing_lane_is_not_stale(mod):
    """The live ours/friend/opencode_go shape — a flag on a broken lane is NOT
    stale. Reporting it would be the false positive that trains the operator to
    ignore the block."""
    for err, failures in (("exhausted", 1), ("dispatch_fail", 76), ("429", 3)):
        stale, evidence = mod._stale_disable_metric(
            {"healthy": 0, "failure_count": failures, "last_error_type": err})
        assert stale is False, (err, failures)
        assert f"last_error={err}" in evidence


def test_metric_missing_health_row_is_unknown_not_stale(mod):
    stale, evidence = mod._stale_disable_metric(None)
    assert stale is False
    assert "no key_health row" in evidence


def test_metric_recent_200s_strengthen_evidence(mod):
    stale, evidence = mod._stale_disable_metric(
        {"healthy": 1, "failure_count": 0, "last_error_type": None}, recent_ok=7)
    assert stale is True
    assert "7 logged 200s/1h" in evidence


# ── flag inventory (P1 sidecar) ──────────────────────────────────────────────

def test_collect_reads_sidecar_operator_and_auto(mod, bot):
    _flag(bot, "ours", placed_by="auto", age_days=4.0)
    _flag(bot, "friend", placed_by="operator", age_days=1.0)
    rows = {r["name"]: r for r in mod._collect_disabled_flags(str(bot))}
    assert rows["ours"]["placed_by"] == "auto"
    assert rows["friend"]["placed_by"] == "operator"
    assert 3.9 < rows["ours"]["age_days"] < 4.1
    assert 0.9 < rows["friend"]["age_days"] < 1.1


def test_collect_legacy_flag_is_unclassified_with_mtime_age(mod, bot):
    flag = _flag(bot, "opencode_go", placed_by=None)
    old = time.time() - 2.5 * 86400
    os.utime(flag, (old, old))
    row = mod._collect_disabled_flags(str(bot))[0]
    assert row["placed_by"] == "unclassified"
    assert 2.4 < row["age_days"] < 2.6


def test_collect_ignores_sidecars_and_other_files(mod, bot):
    _flag(bot, "ours", placed_by="auto")
    (bot / ".key_disabled_ghost.meta").write_text(json.dumps({"placed_by": "auto"}))
    (bot / "escalation_alert_state.json").write_text("{}")
    names = [r["name"] for r in mod._collect_disabled_flags(str(bot))]
    assert names == ["ours"]


def test_collect_corrupt_sidecar_is_unclassified(mod, bot):
    _flag(bot, "ours", placed_by=None)
    (bot / ".key_disabled_ours.meta").write_text("{not json")
    assert mod._collect_disabled_flags(str(bot))[0]["placed_by"] == "unclassified"


def test_collect_sorts_oldest_first_and_survives_missing_dir(mod, bot, tmp_path):
    _flag(bot, "young", placed_by="auto", age_days=1.0)
    _flag(bot, "old", placed_by="auto", age_days=9.0)
    assert [r["name"] for r in mod._collect_disabled_flags(str(bot))] == ["old", "young"]
    assert mod._collect_disabled_flags(str(tmp_path / "nope")) == []


def test_no_flags_means_no_rows(mod, bot):
    assert mod._disabled_lane_rows(_db(), str(bot)) == []


# ── join with key_health ────────────────────────────────────────────────────

def test_rows_join_live_key_health(mod, bot):
    _flag(bot, "ollama_cloud", placed_by="auto", age_days=2.0)
    _flag(bot, "ours", placed_by="operator", age_days=1.0)
    _flag(bot, "opencode_go", placed_by=None, age_days=5.0)
    c = _db(health_rows=[("ollama_cloud", 1, 0, None),
                         ("ours", 0, 1, "exhausted"),
                         ("opencode_go", 0, 1, "dispatch_fail")],
            ok_calls=[("ollama_cloud", 3)])
    rows = {r["name"]: r for r in mod._disabled_lane_rows(c, str(bot))}
    assert rows["ollama_cloud"]["stale"] is True
    assert "3 logged 200s/1h" in rows["ollama_cloud"]["evidence"]
    assert rows["ours"]["stale"] is False
    assert rows["opencode_go"]["stale"] is False
    assert rows["opencode_go"]["placed_by"] == "unclassified"


# ── digest block ────────────────────────────────────────────────────────────

def test_block_labels_name_age_placed_by_stale(mod):
    rows = [{"name": "ollama_cloud", "age_days": 2.4, "placed_by": "auto", "stale": True},
            {"name": "friend", "age_days": 6.0, "placed_by": "operator", "stale": False}]
    lines = mod._disabled_lanes_lines(rows)
    assert lines[0].startswith("DISABLED LANES (2 flagged · 1 STALE)")
    assert "ollama_cloud 2.4d auto STALE" in lines[1]
    assert "friend 6.0d operator" in lines[1]
    assert "friend 6.0d operator STALE" not in lines[1]


def test_block_is_capped_at_three_lines(mod):
    rows = [{"name": f"lane{i}", "age_days": 1.0, "placed_by": "auto", "stale": True}
            for i in range(9)]
    lines = mod._disabled_lanes_lines(rows)
    assert len(lines) == 3
    assert "+5 more disabled" in lines[2]


def test_block_single_line_when_budget_is_tight(mod):
    rows = [{"name": f"lane{i}", "age_days": 1.0, "placed_by": "auto", "stale": True}
            for i in range(6)]
    lines = mod._disabled_lanes_lines(rows, max_lines=1)
    assert len(lines) == 1
    assert lines[0].startswith("DISABLED 6 · 6 STALE: ")
    assert "+2 more" in lines[0]


def test_block_drops_out_of_order_lanes_not_the_stale_ones(mod):
    rows = [{"name": "quiet", "age_days": 9.0, "placed_by": "operator", "stale": False},
            {"name": "rotted", "age_days": 0.5, "placed_by": "auto", "stale": True}]
    assert "rotted" in mod._disabled_lanes_lines(rows, max_lines=1)[0]


def test_block_empty_when_no_room_and_no_flags(mod):
    assert mod._disabled_lanes_lines([], max_lines=3) == []
    assert mod._disabled_lanes_lines([{"name": "x", "age_days": 1, "placed_by": "auto"}],
                                     max_lines=0) == []


def test_digest_stays_within_15_lines_with_disabled_block(mod, bot, monkeypatch):
    """The ≤15-line Signal budget is a hard contract (test_digest_line_count):
    the disabled block must take the room that is left, never more."""
    _flag(bot, "ollama_cloud", placed_by="auto", age_days=2.0)
    _flag(bot, "ours", placed_by="operator", age_days=1.0)
    c = _db(health_rows=[("ollama_cloud", 1, 0, None), ("ours", 0, 1, "exhausted")])
    monkeypatch.setattr(mod, "_disabled_lane_rows",
                        lambda conn, bot_dir=None: _rows_for(mod, bot))
    digest = mod._build_digest(c)
    lines = digest.strip().split("\n")
    assert len(lines) <= mod.MAX_DIGEST_LINES, digest
    assert any(l.startswith("DISABLED") for l in lines), digest
    assert "STALE" in digest


def _rows_for(module, bot_dir):
    """Rows for the digest-budget test — built through the real inventory."""
    rows = module._collect_disabled_flags(str(bot_dir))
    for r in rows:
        r.update({"stale": True, "evidence": "test", "live_200s": 0,
                  "has_health_row": True})
    return rows


def test_digest_budget_holds_when_cache_and_many_flags_compete(mod, bot, monkeypatch):
    """Worst case measured live: 12 base lines + 2 cache lines + 6 flags = 15.
    This is the only path where the block has a single line of room — it must
    merge rather than drop or overflow."""
    now = time.time()
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE api_calls (ts REAL, key_name TEXT, status_code INTEGER,"
              " cached_tokens INTEGER, prompt_tokens INTEGER, total_tokens INTEGER)")
    for lane in ("ollama_cloud", "ollama_cloud_2", "ours", "friend", "opencode_go", "telnyx"):
        _flag(bot, lane, placed_by="auto", age_days=1.0)
        c.execute("INSERT INTO api_calls VALUES (?,?,200,?,?,?)",
                  (now - 60, lane, 500, 1000, 1200))
    c.commit()
    monkeypatch.setattr(mod, "_disabled_lane_rows",
                        lambda conn, bot_dir=None: _rows_for(mod, bot))
    lines = mod._build_digest(c).strip().split("\n")
    assert sum(1 for l in lines if l.startswith("CACHE")) == 1, lines
    assert len(lines) <= mod.MAX_DIGEST_LINES, lines
    block = [l for l in lines if l.startswith("DISABLED")]
    assert len(block) == 1 and "STALE" in block[0], lines


# ── sidecar provenance (a third vocabulary exists in the wild) ──────────────

def test_sidecar_free_form_placed_by_stays_visible(mod, bot, tmp_path, monkeypatch):
    """Live sidecars carry values the P1 contract does not enumerate (observed on
    the gateway host: "worker-admin (kanban t_119b47f9, P0.3)"). The digest label
    stays canonical, but the alert must not hide who parked the lane."""
    flag = bot / ".key_disabled_ppq"
    flag.write_text("")
    (bot / ".key_disabled_ppq.meta").write_text(json.dumps(
        {"placed_by": "worker-admin (kanban t_119b47f9, P0.3)",
         "placed_at": time.time() - 18.9 * 86400,
         "reason": "unfunded lane retirement: 402 loop (24h count: ppq=103) burning "
                   "router candidate budget and propagating into compression failures; "
                   "remove this file to re-enable after operator top-up"}))
    row = mod._disabled_lane_rows(_db(health_rows=[("ppq", 1, 0, None)]), str(bot))[0]
    assert row["placed_by"] == "unclassified"
    assert row["placed_by_raw"].startswith("worker-admin (kanban")
    note = mod._sidecar_note(row)
    assert "sidecar placed_by: worker-admin (kanban t_119b47f9, P0.3)" in note
    assert "reason: unfunded lane retirement" in note
    assert len(note) < 400, "the alert tail must stay readable"

    monkeypatch.setattr(mod, "ALERT_STATE_PATH", str(tmp_path / "alert_state.json"))
    monkeypatch.setattr(mod, "ALERTS", [])
    monkeypatch.setattr(mod, "_active_fingerprints", set())
    mod.check_stale_disables(_db(health_rows=[("ppq", 1, 0, None)]), str(bot))
    assert len(mod.ALERTS) == 1
    assert "worker-admin (kanban" in mod.ALERTS[0]
    assert "unfunded lane retirement" in mod.ALERTS[0]
    assert "[medium" in mod.ALERTS[0]


def test_sidecar_note_quiet_for_canonical_operator(mod):
    assert mod._sidecar_note({"placed_by": "operator", "placed_by_raw": "operator",
                              "reason": None}) == ""


def test_sidecar_non_string_fields_are_ignored(mod, bot):
    flag = bot / ".key_disabled_ours"
    flag.write_text("")
    (bot / ".key_disabled_ours.meta").write_text(json.dumps(
        {"placed_by": 7, "placed_at": time.time(), "reason": {"nested": True}}))
    row = mod._collect_disabled_flags(str(bot))[0]
    assert row["placed_by"] == "unclassified"
    assert row["placed_by_raw"] is None
    assert row["reason"] is None


# ── severity ────────────────────────────────────────────────────────────────
def test_classify_operator_stale_is_low_and_never_critical(mod):
    assert mod._classify("stale_disable:operator:ours") == "low"


def test_classify_auto_and_unclassified_stale_are_medium(mod):
    assert mod._classify("stale_disable:auto:ollama_cloud") == "medium"
    assert mod._classify("stale_disable:unclassified:opencode_go") == "medium"
    for placed_by in ("operator", "auto", "unclassified"):
        assert mod._classify(f"stale_disable:{placed_by}:x") != "critical"


def test_classify_other_fingerprints_unchanged(mod):
    assert mod._classify("key_dead:ours") == "medium"
    assert mod._classify("paid_bleed", cost_per_hour=25.0) == "critical"


# ── alert surfacing (deduped) ───────────────────────────────────────────────

def test_check_stale_disables_surfaces_deduped_alert(mod, bot, tmp_path, monkeypatch):
    _flag(bot, "ollama_cloud", placed_by="auto", age_days=2.0)
    _flag(bot, "ours", placed_by="operator", age_days=1.0)
    c = _db(health_rows=[("ollama_cloud", 1, 0, None), ("ours", 0, 1, "exhausted")])
    monkeypatch.setattr(mod, "ALERT_STATE_PATH", str(tmp_path / "alert_state.json"))
    monkeypatch.setattr(mod, "ALERTS", [])
    monkeypatch.setattr(mod, "_active_fingerprints", set())

    rows = mod.check_stale_disables(c, str(bot))
    assert [r["name"] for r in rows if r["stale"]] == ["ollama_cloud"]
    assert len(mod.ALERTS) == 1, mod.ALERTS
    assert "STALE DISABLE: ollama_cloud" in mod.ALERTS[0]
    assert "[medium" in mod.ALERTS[0]

    # second tick inside the dedup window: no new alert (no spam)
    before = list(mod.ALERTS)
    mod.check_stale_disables(c, str(bot))
    assert mod.ALERTS == before


def test_check_stale_disables_quiet_when_nothing_is_stale(mod, bot, tmp_path, monkeypatch):
    _flag(bot, "ours", placed_by="operator", age_days=1.0)
    c = _db(health_rows=[("ours", 0, 12, "exhausted")])
    monkeypatch.setattr(mod, "ALERT_STATE_PATH", str(tmp_path / "alert_state.json"))
    monkeypatch.setattr(mod, "ALERTS", [])
    monkeypatch.setattr(mod, "_active_fingerprints", set())
    assert mod.check_stale_disables(c, str(bot))[0]["stale"] is False
    assert mod.ALERTS == []


# ── wiring / hermeticity ────────────────────────────────────────────────────

def test_cron_wires_the_check_into_the_anomaly_pass():
    src = (_SRC / "cost-escalation-check.py").read_text()
    assert "check_stale_disables(c)" in src
    assert "_disabled_lanes_lines(" in src


def test_flag_inventory_never_composes_a_secret(mod):
    """Gate: no secret composition. The metric reads DB facts + file metadata —
    no key material, no network probe, no Authorization header."""
    src = (_SRC / "cost-escalation-check.py").read_text()
    block = src.split("def _read_flag_sidecar", 1)[1].split("def _build_digest", 1)[0]
    assert "Authorization" not in block
    assert "urllib" not in block
    assert "api_key" not in block


def test_flag_dir_default_is_the_bot_dir(mod):
    assert mod.DISABLED_FLAG_PREFIX == ".key_disabled_"
    assert mod.BOT_DIR.endswith("/.hermes/bot")
    assert mod.MAX_DIGEST_LINES == 15
    assert mod.DISABLED_BLOCK_MAX_LINES == 3
