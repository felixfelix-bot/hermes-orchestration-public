"""Regression tests for profile-safe fleet bot-dir resolution.

Cold review of PR #451 (REQUEST_CHANGES) findings covered here:
- F1: a configured non-default root must win over a decoy $HOME/.hermes/bot
  that even holds valid-looking telemetry;
- F2a/F2b: unrelated peers JSON and queue-only state are NOT capacity state
  and must not let a state-less profile dir shadow the real root;
- F3: the resolver and collect() must share ONE capacity predicate
  (fleet_bot_dir.is_capacity_telemetry), with no local reimplementation.

The F1/F2a/F2b/F3 tests drive ``fleet_status``'s own resolver surface
(``_resolve_bot``) rather than the new module directly, so they can be run
verbatim against the PRE-FIX fleet_status.py — where each of them fails.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
STATUS_PY = REPO / "scripts" / "fleet" / "fleet_status.py"
BOT_DIR_PY = REPO / "scripts" / "fleet" / "fleet_bot_dir.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("fleet_status_under_test", STATUS_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_bot_dir_module():
    spec = importlib.util.spec_from_file_location("fleet_bot_dir_under_test", BOT_DIR_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_telemetry(d: Path, node: str, headroom: float = 0.9, **extra) -> None:
    """Write a valid capacity-telemetry peers file into dir d."""
    d.mkdir(parents=True, exist_ok=True)
    payload = {"node": node, "role": "stable", "ts": time.time(),
               "headroom_score": headroom, "load1_per_cpu": round(1.0 - headroom, 2),
               "hermes_workers": 0, "mem_available_mb": 6000, "fit": {"repos": []}}
    payload.update(extra)
    (d / f"{node}.json").write_text(json.dumps(payload))


def _fake_fleet_root(tmp_path: Path, *, profile_has_state: bool = False) -> tuple[Path, Path]:
    """Build a fake ~/.hermes: real state in bot/, optional state in a profile."""
    root = tmp_path / ".hermes"
    (root / "bot" / "peers").mkdir(parents=True)
    now = time.time()
    (root / "bot" / "fleet_health.json").write_text(
        json.dumps({"node": "self", "ts": now, "headroom_score": 0.5, "load1_per_cpu": 0.5})
    )
    (root / "bot" / "peers" / "node-b.health.json").write_text(
        json.dumps({"node": "node-b", "role": "stable", "ts": now, "headroom_score": 0.9,
                    "load1_per_cpu": 0.1, "hermes_workers": 0, "mem_available_mb": 6000,
                    "fit": {"repos": []}})
    )
    profile = root / "profiles" / "manager"
    (profile / "bot").mkdir(parents=True)
    if profile_has_state:
        (profile / "bot" / "fleet_health.json").write_text(
            json.dumps({"node": "profile-self", "ts": now, "headroom_score": 0.1})
        )
    return root, profile


# ---------------------------------------------------------------- F1 (HIGH)

def test_f1_configured_root_beats_valid_legacy_home_decoy(tmp_path, monkeypatch):
    """F1: a non-default root derived from HERMES_HOME wins over a decoy
    $HOME/.hermes/bot — even when the decoy holds valid-looking telemetry."""
    hermes_root = tmp_path / "srv" / "hermes"
    profile = hermes_root / "profiles" / "node-a"
    _write_telemetry(hermes_root / "bot" / "peers", "configured-node")
    decoy_home = tmp_path / "decoy-home"
    _write_telemetry(decoy_home / ".hermes" / "bot" / "peers", "wrong-user-node")
    monkeypatch.setenv("HOME", str(decoy_home))
    monkeypatch.setenv("HERMES_HOME", str(profile))
    mod = _load_module()
    resolved = mod._resolve_bot(profile)
    assert resolved == hermes_root / "bot", (
        f"resolver read state from {resolved} (another user's/node's fleet?) "
        f"instead of the configured root {hermes_root / 'bot'}"
    )


# ------------------------------------------------------------- F2 (MEDIUM)

def test_f2a_unrelated_peer_json_does_not_shadow_real_root(tmp_path, monkeypatch):
    """F2a: arbitrary valid JSON under peers/ is not capacity state."""
    root = tmp_path / "hermes"
    profile = root / "profiles" / "node-a"
    unrelated = profile / "bot" / "peers"
    unrelated.mkdir(parents=True)
    (unrelated / "notes.json").write_text(json.dumps({"note": "not telemetry"}))
    _write_telemetry(root / "bot" / "peers", "real-node")
    monkeypatch.setenv("HOME", str(tmp_path / "innocent-home"))
    mod = _load_module()
    assert mod._resolve_bot(profile) == root / "bot"


def test_f2b_queue_only_profile_does_not_shadow_real_root(tmp_path, monkeypatch):
    """F2b: a lone fleet_queue_state.json is queue depth, not capacity."""
    root = tmp_path / "hermes"
    profile = root / "profiles" / "node-a"
    profile_bot = profile / "bot"
    profile_bot.mkdir(parents=True)
    (profile_bot / "fleet_queue_state.json").write_text(json.dumps({"tasks": {"x": {}}}))
    _write_telemetry(root / "bot" / "peers", "real-node")
    monkeypatch.setenv("HOME", str(tmp_path / "innocent-home"))
    mod = _load_module()
    assert mod._resolve_bot(profile) == root / "bot"


# ----------------------------------------------------------------- F3 (LOW)

def test_f3_single_shared_predicate_no_local_reimplementation():
    """F3: fleet_status must use fleet_bot_dir's predicate, not its own."""
    source = STATUS_PY.read_text()
    assert "from fleet_bot_dir import is_capacity_telemetry, resolve_bot" in source
    assert "def _has_state" not in source, "local state predicate re-introduced"
    assert "is_capacity_telemetry(local)" in source, "collect() bypasses shared predicate"
    assert "if is_capacity_telemetry(h):" in source, "collect() bypasses shared predicate"


# ------------------------------------------------- pre-existing regressions

def test_resolve_bot_prefers_dir_with_state(tmp_path, monkeypatch):
    """A profile HERMES_HOME with an empty bot/ must not win over the real root."""
    root, profile = _fake_fleet_root(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    mod = _load_module()
    resolved = mod._resolve_bot(profile)
    assert resolved == root / "bot", f"expected the dir holding fleet state, got {resolved}"


def test_resolve_bot_keeps_profile_when_it_has_state(tmp_path, monkeypatch):
    """If the profile dir genuinely holds fleet state, it stays authoritative."""
    root, profile = _fake_fleet_root(tmp_path, profile_has_state=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    mod = _load_module()
    assert mod._resolve_bot(profile) == profile / "bot"


def test_collect_sees_peers_from_profile_scoped_shell(tmp_path, monkeypatch):
    """End-to-end: with HERMES_HOME=profile, collect() must still find live peers."""
    root, profile = _fake_fleet_root(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(profile))
    mod = _load_module()
    data = mod.collect()
    names = {n["node"] for n in data["nodes"]}
    assert "node-b" in names, f"profile-scoped collect() went blind: {data}"
    assert data["best_node"] == "node-b", data


def test_cli_json_non_empty_from_profile_scoped_shell(tmp_path):
    """The actual CLI, as invoked by a session: must print live nodes, not []."""
    _root, profile = _fake_fleet_root(tmp_path)
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["HERMES_HOME"] = str(profile)
    proc = subprocess.run(
        [sys.executable, str(STATUS_PY), "--json"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO),
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["nodes"], f"CLI reported a dead fleet: {proc.stdout}"
    assert "node-b" in {n["node"] for n in data["nodes"]}


# -------------------------------------------- direct coverage of the module

def test_is_capacity_telemetry_shape():
    mod = _load_bot_dir_module()
    assert mod.is_capacity_telemetry({"node": "n", "headroom_score": 0.5})
    assert mod.is_capacity_telemetry({"node": "n", "load1_per_cpu": 0.5})
    assert not mod.is_capacity_telemetry({"headroom_score": 0.5})          # no node id
    assert not mod.is_capacity_telemetry({"node": "n"})                    # no signal
    assert not mod.is_capacity_telemetry({"node": "n", "headroom_score": None,
                                          "load1_per_cpu": None})
    assert not mod.is_capacity_telemetry(None)
    assert not mod.is_capacity_telemetry([1, 2])
    assert not mod.is_capacity_telemetry("node")


def test_has_capacity_state_shapes(tmp_path):
    mod = _load_bot_dir_module()
    empty = tmp_path / "empty"
    empty.mkdir()
    assert not mod.has_capacity_state(empty)
    queue_only = tmp_path / "queue-only"
    queue_only.mkdir()
    (queue_only / "fleet_queue_state.json").write_text('{"tasks": {}}')
    assert not mod.has_capacity_state(queue_only), "queue state is not capacity state"
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "peers").mkdir()
    (unrelated / "peers" / "notes.json").write_text('{"note": 1}')
    assert not mod.has_capacity_state(unrelated)
    good = tmp_path / "good"
    _write_telemetry(good / "peers", "n1")
    assert mod.has_capacity_state(good)
    health = tmp_path / "health"
    health.mkdir()
    (health / "fleet_health.json").write_text('{"node": "n", "headroom_score": 0.4}')
    assert mod.has_capacity_state(health)
    badhealth = tmp_path / "badhealth"
    badhealth.mkdir()
    (badhealth / "fleet_health.json").write_text('{"tasks": {}}')
    assert not mod.has_capacity_state(badhealth)


def test_env_override_wins(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    profile = root / "profiles" / "node-a"
    _write_telemetry(root / "bot" / "peers", "real-node")
    override = tmp_path / "explicit-bot"
    _write_telemetry(override / "peers", "override-node")
    monkeypatch.setenv("HERMES_FLEET_BOT_DIR", str(override))
    monkeypatch.setenv("HOME", str(tmp_path / "innocent-home"))
    mod = _load_bot_dir_module()
    assert mod.resolve_bot(profile) == override


def test_resolve_bot_defaults_to_hermes_bot_when_no_state_anywhere(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "innocent-home"))
    monkeypatch.delenv("HERMES_FLEET_BOT_DIR", raising=False)
    mod = _load_bot_dir_module()
    profile = tmp_path / "hermes" / "profiles" / "node-a"
    assert mod.resolve_bot(profile) == profile / "bot"


# ======================================================================
# PR #455 fix-forward (cold review kimi-k2.7-code, REQUEST_CHANGES)
#   F1 (HIGH)   symlinked HERMES_HOME must resolve to the PHYSICAL root/bot
#   F2 (HIGH)   capacity predicate must require FINITE NUMERIC signals and
#               the collect() gating path must never raise on crafted JSON
#   F3 (MEDIUM) HERMES_FLEET_BOT_DIR invalid => FAIL CLOSED (named error)
# These tests FAIL on the pre-fix head 4404daa8.
# ======================================================================

# ---------------------------------------------------------------- F1 (HIGH)

def test_f1_symlinked_hermes_home_resolves_physical_root(tmp_path, monkeypatch):
    """F1: when HERMES_HOME is reached through a symlink, the derived root must
    be the PHYSICAL root's ``bot`` dir — not a lexical sibling of the link."""
    real_root = tmp_path / "real" / "hermes"
    profile = real_root / "profiles" / "node-a"
    profile.mkdir(parents=True)                      # profile dir exists, no state
    _write_telemetry(real_root / "bot" / "peers", "physical-node")

    link = tmp_path / "srv-link"
    link.symlink_to(real_root, target_is_directory=True)
    linked_profile = link / "profiles" / "node-a"

    monkeypatch.setenv("HOME", str(tmp_path / "innocent-home"))
    monkeypatch.delenv("HERMES_FLEET_BOT_DIR", raising=False)
    mod = _load_bot_dir_module()
    resolved = mod.resolve_bot(linked_profile)
    assert resolved == real_root / "bot", (
        f"symlinked HERMES_HOME resolved to {resolved}; expected the physical "
        f"root {real_root / 'bot'}"
    )


# ---------------------------------------------------------------- F2 (HIGH)

def test_f2_malformed_signals_are_not_capacity_telemetry():
    """F2: non-numeric / non-finite signals are NOT capacity telemetry."""
    mod = _load_bot_dir_module()
    bad = [
        {"node": "n", "load1_per_cpu": "garbage"},          # string
        {"node": "n", "headroom_score": "0.5"},             # numeric string
        {"node": "n", "load1_per_cpu": [0.1]},              # list
        {"node": "n", "load1_per_cpu": {"v": 1}},           # dict
        {"node": "n", "headroom_score": True},              # bool
        {"node": "n", "load1_per_cpu": False},              # bool
        {"node": "n", "headroom_score": float("nan")},      # NaN
        {"node": "n", "load1_per_cpu": float("inf")},       # +inf
        {"node": "n", "load1_per_cpu": float("-inf")},      # -inf
        {"node": "n", "headroom_score": None, "load1_per_cpu": "5"},  # other None
    ]
    for obj in bad:
        assert not mod.is_capacity_telemetry(obj), f"accepted malformed: {obj!r}"


def test_f2_valid_numeric_signals_still_recognised():
    """F2 regression: genuinely numeric (incl. zero / int) signals still count."""
    mod = _load_bot_dir_module()
    assert mod.is_capacity_telemetry({"node": "n", "headroom_score": 0.0})
    assert mod.is_capacity_telemetry({"node": "n", "load1_per_cpu": 0})
    assert mod.is_capacity_telemetry(
        {"node": "n", "headroom_score": 0.5, "load1_per_cpu": 0.5})


def test_f2_collect_never_raises_on_crafted_peer(tmp_path, monkeypatch):
    """F2: a crafted peers/*.json must not crash or blind collect()."""
    root = tmp_path / "hermes"
    bot = root / "bot"
    (bot / "peers").mkdir(parents=True)
    (bot / "fleet_health.json").write_text(json.dumps(
        {"node": "self", "ts": time.time(), "headroom_score": 0.5, "load1_per_cpu": 0.5}))
    (bot / "peers" / "bad1.json").write_text(
        json.dumps({"node": "bad1", "load1_per_cpu": "garbage"}))
    (bot / "peers" / "bad2.json").write_text(
        json.dumps({"node": "bad2", "headroom_score": [1], "load1_per_cpu": 0.1}))
    (bot / "peers" / "good.json").write_text(
        json.dumps({"node": "good", "load1_per_cpu": 0.2, "ts": "not-a-ts"}))

    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.delenv("HERMES_FLEET_BOT_DIR", raising=False)
    mod = _load_module()
    data = mod.collect()          # MUST NOT raise
    names = {n["node"] for n in data["nodes"]}
    assert "bad1" not in names, "malformed load1_per_cpu leaked into the node set"
    assert "bad2" not in names, "malformed headroom_score leaked into the node set"
    assert "good" in names, "valid record with only a bad ts was wrongly dropped"


# -------------------------------------------------------------- F3 (MEDIUM)

def test_f3_override_invalid_forms_fail_closed(tmp_path, monkeypatch):
    """F3: an invalid HERMES_FLEET_BOT_DIR must raise a NAMED error, not fall
    through to another candidate's telemetry."""
    mod = _load_bot_dir_module()
    _write_telemetry(tmp_path / "hermes" / "bot" / "peers", "real-node")
    profile = tmp_path / "hermes" / "profiles" / "node-a"

    nonexistent = tmp_path / "nope"
    as_file = tmp_path / "file-not-dir"
    as_file.write_text("x")
    decoy = tmp_path / "decoy-empty"
    decoy.mkdir()

    for bad in (nonexistent, as_file, decoy):
        monkeypatch.setenv("HERMES_FLEET_BOT_DIR", str(bad))
        with pytest.raises(mod.InvalidBotDirOverride):
            mod.resolve_bot(profile)


def test_f3_valid_override_still_wins(tmp_path, monkeypatch):
    """F3 regression: a valid override is still authoritative (fail-open kept)."""
    mod = _load_bot_dir_module()
    _write_telemetry(tmp_path / "hermes" / "bot" / "peers", "real-node")
    override = tmp_path / "explicit-bot"
    _write_telemetry(override / "peers", "override-node")
    monkeypatch.setenv("HERMES_FLEET_BOT_DIR", str(override))
    assert mod.resolve_bot(tmp_path / "hermes" / "profiles" / "node-a") == override
