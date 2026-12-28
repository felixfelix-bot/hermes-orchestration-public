#!/usr/bin/env python3
"""Disable-flag sidecar + time-bound auto-clear (self-healing disable policy).

P1 (kanban t_6cf20181) added the ``.key_disabled_<name>.meta`` companion marker
that distinguishes an AUTO-placed disable flag from an OPERATOR-placed one.
P2 (kanban t_a653c1b3) adds the time bound: an auto-placed flag carries
``expiry = next Monday 00:00 UTC - 4h`` (the ollama-paywall window, reused via
``_next_monday_utc``) and is unlinked — flag + sidecar — once that bound has
passed, so a lane benched during an incident self-heals after a full quota
window even when no recovery probe ever runs.

Invariants pinned here:
  * ``placed_by=operator`` flags (and legacy flags with no sidecar) are NEVER
    auto-cleared — the sidecar is the guard that makes the time bound safe.
  * The expiry check is fail-open: any error inside it leaves the flag
    authoritative and never propagates into routing.
  * The clear is visible through EVERY surface that gates on the flag:
    ``zai_proxy._is_manually_disabled``, ``zai_proxy._is_key_healthy`` and the
    shared funnel ``router_state.is_manually_disabled`` (which flat_router
    delegates to), so an expired flag stops gating everywhere.

Hermetic: every flag/sidecar path is redirected to a per-test tmp dir; the live
``~/.hermes/bot`` state is never read, created or removed.

Run: python3 -m pytest scripts/engine/test_disable_meta.py -q
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _engine_copy(name: str, bound_to=None):
    """The module at ``<HERE>/<name>.py`` — never a copy cached from elsewhere.

    This suite shares one pytest session with test modules that inject the LIVE
    deployment dir (``~/.hermes/bot``) into ``sys.path`` (``ppq_common.py``,
    ``api_burn_collector.py``), leaving the DEPLOYED ``zai_proxy`` — and a
    ``router_state`` reached through that path — in ``sys.modules``; a plain
    ``import zai_proxy`` here then asserts against deployed, pre-P2 code (17
    ``AttributeError``s when run with the rest of ``scripts/engine``, 25/25
    passing in isolation). The file next to this test is the code under test,
    so it wins. ``router_state`` is loaded first, and ``zai_proxy`` is reloaded
    unless it is already bound to THAT object, so its import-time install of
    the expiry hook is genuinely exercised against the gate asserted below
    (a cached module is not re-executed — the two-module-objects split
    ``test_router_state.py`` exists to pin).
    """
    path = (HERE / f"{name}.py").resolve()
    cached = sys.modules.get(name)
    stale = cached is None or Path(
        getattr(cached, "__file__", None) or ".").resolve() != path
    if not stale and bound_to is not None:
        stale = getattr(cached, "_router_state", None) is not bound_to
    if stale:
        spec = importlib.util.spec_from_file_location(name, path)
        cached = importlib.util.module_from_spec(spec)
        sys.modules[name] = cached     # canonical name ⇒ one shared instance
        spec.loader.exec_module(cached)
    return cached


rs = _engine_copy("router_state")
z = _engine_copy("zai_proxy", bound_to=rs)


def _paths_in(d: Path):
    def _p(name: str) -> Path:
        return d / f".key_disabled_{name}"
    return _p


def _fresh_gate_owner():
    """A FRESH zai_proxy module (private name) bound to the shared ``rs``.

    By the time a test runs, the hook in ``router_state`` can belong to a
    different loaded copy of zai_proxy whose globals this file has not patched,
    so a funnel test cannot assume which module's clear is installed. Exec'ing a
    private copy here exercises the import-time install deterministically —
    ``router_state`` is pinned to the copy asserted on, which is the binding the
    fresh module picks up through ``sys.modules`` — without replacing the
    canonical ``zai_proxy`` entry other test modules are holding.
    """
    sys.modules["router_state"] = rs      # asserted copy == bound copy
    spec = importlib.util.spec_from_file_location("_p2_gate_owner",
                                                 HERE / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_p2_gate_owner"] = mod
    spec.loader.exec_module(mod)
    return mod

PAST = time.time() - 3600.0
FUTURE = time.time() + 3600.0


@pytest.fixture()
def bot(tmp_path, monkeypatch):
    """Point every flag-path owner at a per-test tmp dir. No live I/O."""
    d = tmp_path / ".hermes" / "bot"
    d.mkdir(parents=True, exist_ok=True)

    def _flag_path(name: str) -> Path:
        return d / f".key_disabled_{name}"

    monkeypatch.setattr(z, "_disabled_flag_path", _flag_path)
    monkeypatch.setattr(rs, "disabled_flag_path", _flag_path)
    return d


def _flag(bot: Path, name: str) -> Path:
    return bot / f".key_disabled_{name}"


def _meta(bot: Path, name: str) -> Path:
    return bot / f".key_disabled_{name}.meta"


def _place(bot: Path, name: str, placed_by: str, expiry=None,
           reason: str = "429_storm") -> None:
    """Place a flag the way P1/P2 do: sidecar + authoritative flag."""
    _meta(bot, name).write_text(json.dumps({
        "placed_by": placed_by, "placed_at": time.time(),
        "reason": reason, "expiry": expiry,
    }))
    _flag(bot, name).touch()


# ── P1 regression: sidecar round-trip + classification ──────────────────────

def test_write_read_roundtrip_auto(bot):
    z._write_disable_meta("friend", "auto", "429_storm", expiry=1234567890)
    meta = z._read_disable_meta("friend")
    assert meta["placed_by"] == "auto"
    assert meta["reason"] == "429_storm"
    assert meta["expiry"] == 1234567890
    assert isinstance(meta["placed_at"], (int, float))
    assert _meta(bot, "friend").exists()


def test_write_read_roundtrip_operator(bot):
    z._write_disable_meta("ours", "operator", "manual", expiry=None)
    meta = z._read_disable_meta("ours")
    assert meta["placed_by"] == "operator"
    assert meta["expiry"] is None


def test_read_missing_meta_returns_none(bot):
    assert z._read_disable_meta("friend") is None


def test_write_meta_does_not_create_the_gate_flag(bot):
    """The sidecar is a marker, never the gate (fail-open read path)."""
    z._write_disable_meta("friend", "auto", "429_storm")
    assert not _flag(bot, "friend").exists()
    assert _meta(bot, "friend").exists()


def test_placed_by_classification(bot):
    _flag(bot, "legacy").touch()                      # no sidecar
    assert z._disable_placed_by("legacy") == "unclassified"
    _place(bot, "auto_lane", "auto")
    assert z._disable_placed_by("auto_lane") == "auto"
    _place(bot, "op_lane", "operator")
    assert z._disable_placed_by("op_lane") == "operator"
    assert z._disable_placed_by("absent") is None


# ── P2: the time bound (arming) ─────────────────────────────────────────────

def test_disable_expiry_is_next_monday_minus_4h(bot):
    """expiry = next Monday 00:00 UTC - 4h (Sun 20:00 UTC), mirroring the
    ollama paywall window."""
    now = 1788870850.0                                  # any fixed instant
    expiry = z._disable_expiry(now)
    assert expiry == pytest.approx(z._next_monday_utc(now) - 4 * 3600)
    d = dt.datetime.fromtimestamp(expiry, tz=dt.timezone.utc)
    assert (d.weekday(), d.hour, d.minute, d.second) == (6, 20, 0, 0)
    assert z._disable_expiry(now) > now                 # strictly in the future


def test_place_auto_disable_writes_flag_and_bounded_meta(bot):
    """Auto-placement touches the gate flag AND records the time bound."""
    expiry = z._place_auto_disable("ollama_cloud_2", "429_storm")
    assert _flag(bot, "ollama_cloud_2").exists()
    meta = z._read_disable_meta("ollama_cloud_2")
    assert meta["placed_by"] == "auto"
    assert meta["reason"] == "429_storm"
    assert meta["expiry"] == pytest.approx(expiry)
    assert expiry > time.time()                         # a real window, not now
    assert z._disable_placed_by("ollama_cloud_2") == "auto"


# ── P2: the clear (core behaviour) ──────────────────────────────────────────

def test_auto_flag_past_expiry_is_cleared(bot):
    _place(bot, "friend", "auto", expiry=PAST)
    assert z._auto_clear_expired_disable("friend") is True
    assert not _flag(bot, "friend").exists()
    assert not _meta(bot, "friend").exists()
    assert z._auto_clear_expired_disable("friend") is False   # idempotent


def test_operator_flag_past_expiry_is_retained(bot):
    """A deliberate operator disable is immune to the time bound."""
    _place(bot, "ours", "operator", expiry=PAST)
    assert z._auto_clear_expired_disable("ours") is False
    assert _flag(bot, "ours").exists()
    assert _meta(bot, "ours").exists()


def test_auto_flag_before_expiry_is_retained(bot):
    _place(bot, "friend", "auto", expiry=FUTURE)
    assert z._auto_clear_expired_disable("friend") is False
    assert _flag(bot, "friend").exists()


@pytest.mark.parametrize("expiry", [None, 0, "soon", "never", True])
def test_unbounded_or_unparseable_expiry_is_retained(bot, expiry):
    """No usable bound ⇒ keep (fail-safe: never clear on ambiguity)."""
    _place(bot, "friend", "auto", expiry=expiry)
    assert z._auto_clear_expired_disable("friend") is False
    assert _flag(bot, "friend").exists()


def test_legacy_flag_without_meta_is_retained(bot):
    """Pre-sidecar flags are treated as operator (unclassified) — kept."""
    _flag(bot, "friend").touch()
    assert z._auto_clear_expired_disable("friend") is False
    assert _flag(bot, "friend").exists()


# ── P2: wiring — every flag-gating surface honours the bound ────────────────

def test_is_manually_disabled_clears_expired_auto_flag(bot):
    _place(bot, "friend", "auto", expiry=PAST)
    assert z._is_manually_disabled("friend") is False
    assert not _flag(bot, "friend").exists()
    assert not _meta(bot, "friend").exists()


def test_is_manually_disabled_retains_operator_flag_past_expiry(bot):
    _place(bot, "ours", "operator", expiry=PAST)
    assert z._is_manually_disabled("ours") is True
    assert _flag(bot, "ours").exists()


def test_is_manually_disabled_retains_auto_flag_inside_window(bot):
    _place(bot, "friend", "auto", expiry=FUTURE)
    assert z._is_manually_disabled("friend") is True
    assert _flag(bot, "friend").exists()


def test_shared_funnel_clears_expired_auto_flag(tmp_path, monkeypatch):
    """flat_router delegates to router_state.is_manually_disabled, so the
    shared funnel must see the expiry too (hook installed by zai_proxy)."""
    owner = _fresh_gate_owner()
    d = tmp_path / ".hermes" / "bot"
    d.mkdir(parents=True, exist_ok=True)
    paths = _paths_in(d)
    monkeypatch.setattr(owner, "_disabled_flag_path", paths)
    monkeypatch.setattr(rs, "disabled_flag_path", paths)
    assert rs._expiry_clear_hook is owner._auto_clear_expired_disable, \
        "zai_proxy must install its expiry clear into the shared funnel"
    _place(d, "opencode_go", "auto", expiry=PAST)
    assert rs.is_manually_disabled("opencode_go") is False
    assert not (d / ".key_disabled_opencode_go").exists()
    assert not (d / ".key_disabled_opencode_go.meta").exists()


def test_shared_funnel_retains_operator_flag_past_expiry(tmp_path, monkeypatch):
    owner = _fresh_gate_owner()
    d = tmp_path / ".hermes" / "bot"
    d.mkdir(parents=True, exist_ok=True)
    paths = _paths_in(d)
    monkeypatch.setattr(owner, "_disabled_flag_path", paths)
    monkeypatch.setattr(rs, "disabled_flag_path", paths)
    _place(d, "ours", "operator", expiry=PAST)
    assert rs.is_manually_disabled("ours") is True
    assert (d / ".key_disabled_ours").exists()


def test_is_key_healthy_false_for_operator_flag_past_expiry(bot, monkeypatch):
    monkeypatch.setattr(z, "_zai_key_health", {})
    monkeypatch.setattr(z, "_log_key_decision", lambda **kw: None)
    _place(bot, "ours", "operator", expiry=PAST)
    assert z._is_key_healthy("ours") is False
    assert _flag(bot, "ours").exists()


def test_is_key_healthy_true_and_clears_expired_auto_flag(bot, monkeypatch):
    monkeypatch.setattr(z, "_zai_key_health", {})
    monkeypatch.setattr(z, "_log_key_decision", lambda **kw: None)
    _place(bot, "ours", "auto", expiry=PAST)
    assert z._is_key_healthy("ours") is True
    assert not _flag(bot, "ours").exists()


# ── P2: fail-open ───────────────────────────────────────────────────────────

def test_auto_clear_never_raises_when_the_sidecar_read_fails(bot, monkeypatch):
    _place(bot, "friend", "auto", expiry=PAST)

    def boom(name):
        raise RuntimeError("sidecar unreadable")

    monkeypatch.setattr(z, "_read_disable_meta", boom)
    assert z._auto_clear_expired_disable("friend") is False
    assert _flag(bot, "friend").exists()


def test_is_manually_disabled_is_unaffected_by_a_broken_expiry_check(
        bot, monkeypatch):
    """An error inside the expiry check must not change the routing answer."""
    _place(bot, "ours", "operator", expiry=PAST)

    def boom(name):
        raise RuntimeError("expiry check exploded")

    monkeypatch.setattr(z, "_auto_clear_expired_disable", boom)
    assert z._is_manually_disabled("ours") is True
