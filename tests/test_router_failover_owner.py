#!/usr/bin/env python3
"""RED-first tests: the failover watcher must verify the LISTENER OWNER of
127.0.0.1:9099, not merely that the shared port answers /health.

Incident 2026-10-09 (node-b): an unmanaged ``python3 zai_proxy.py`` (pid 7499)
held 127.0.0.1:9099 while ``zai-proxy.service`` was ``inactive`` and
``cw-router-tunnel.service`` was ``active`` but could never bind. Both modes
serve the same port and the same /health URL, so a port-only probe reported
``{mode: tunnel, action: ok}`` while the node was silently in LOCAL mode — the
hub ledger was blind to it.

Part 3 tests (cold review findings F2.1/F2.2/F2.3/F2.5/F2.6/F5.1/F5.2/F5.3):
an *indeterminate* owner must HOLD (never advance ``fail_run`` — that produced a
NEW false failover, worse than the bug the PR fixes), the owner must be matched
exactly (never a substring test), an unreadable/empty cmdline must not collapse
to ``none``, malformed/absent state must be an explicit ``unknown`` held by both
readers, ``_pick_9099`` must anchor the local port, and ``--dry-run`` must not
write the state file.

``decide()`` stays pure and its existing semantics are asserted unchanged.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import router_failover_watch as rf  # noqa: E402


# ── classify_owner — pure, no side effects ───────────────────────────────────

def test_classify_owner_empty_is_none():
    assert rf.classify_owner("") == "none"
    assert rf.classify_owner("   ") == "none"


def test_classify_owner_ssh_forward_is_tunnel():
    cmd = "ssh -N -L 127.0.0.1:9099:127.0.0.1:9099 cw-host"
    assert rf.classify_owner(cmd) == "tunnel"


def test_classify_owner_real_tunnel_unit_cmdline_is_tunnel():
    # the live ExecStart chain: scripts/fleet/cw-router-tunnel.sh execs
    # /usr/bin/ssh -N -L 127.0.0.1:9099:127.0.0.1:9098 ...
    cmd = ("/usr/bin/ssh -N -L 127.0.0.1:9099:127.0.0.1:9098 -i /k "
           "-o ExitOnForwardFailure=yes operator@example.com")
    assert rf.classify_owner(cmd) == "tunnel"


def test_classify_owner_zai_proxy_is_local():
    # /proc/<pid>/cmdline is NUL-separated; the watcher normalises it first, but
    # the classifier must match a raw-ish form too.
    assert rf.classify_owner("/usr/bin/python3 zai_proxy.py") == "local"


def test_classify_owner_garbage_is_unknown():
    assert rf.classify_owner("nginx: worker process") == "unknown"
    assert rf.classify_owner("some other listener") == "unknown"


# F2.2 — "ssh" must never be a substring test over the whole cmdline.
def test_classify_owner_ssh_substring_in_path_is_not_tunnel():
    assert rf.classify_owner("/usr/bin/python3 /home/x/.ssh/tunnel_help.py") == "unknown"


def test_classify_owner_bare_ssh_without_the_9099_forward_is_unknown():
    assert rf.classify_owner("ssh -N fleet@host") == "unknown"


def test_classify_owner_ssh_forward_on_another_port_is_unknown():
    assert rf.classify_owner("ssh -N -L 127.0.0.1:9098:127.0.0.1:9098 h") == "unknown"


def test_classify_owner_dropbear_forward_is_tunnel():
    assert rf.classify_owner("dbclient -N -L 127.0.0.1:9099:127.0.0.1:9098 u@h") == "tunnel"


# ── listener_owner — injectable ss/cmdline sources (never runs ssh) ───────────

def test_listener_owner_resolves_pid_cmdline():
    ss_line = (
        'LISTEN 0 128 127.0.0.1:9099 0.0.0.0:* '
        'users:(("python",pid=7499,fd=6))'
    )
    seen = []

    def cmdline(pid):
        seen.append(pid)
        return "python3 zai_proxy.py"

    assert rf.listener_owner(ss_source=lambda: ss_line,
                             cmdline_source=cmdline) == "local"
    assert seen == ["7499"]


def test_listener_owner_no_listener_is_none():
    assert rf.listener_owner(ss_source=lambda: "",
                             cmdline_source=lambda pid: "") == "none"


# ── F5.2 — probe_listener / _pick_9099 against real ss rows ──────────────────

SS_REAL_ROW = (
    'LISTEN 0      128        127.0.0.1:9099      0.0.0.0:*    '
    'users:(("python",pid=925579,fd=16))'
)
SS_NO_P_ROW = "LISTEN 0      128        127.0.0.1:9099      0.0.0.0:*"


def test_pick_9099_real_unmodified_row():
    assert rf._pick_9099(SS_REAL_ROW) == SS_REAL_ROW


def test_pick_9099_ignores_header():
    blob = "State  Recv-Q Send-Q Local Address:Port  Peer Address:Port Process\n" + SS_REAL_ROW
    assert rf._pick_9099(blob) == SS_REAL_ROW


def test_pick_9099_does_not_match_port_90991():   # F1.2
    blob = ('LISTEN 0 128 127.0.0.1:90991 0.0.0.0:* '
            'users:(("python3",pid=1,fd=1))')
    assert rf._pick_9099(blob) == ""


def test_pick_9099_two_listeners_ipv4_and_ipv6():
    blob = "\n".join([
        'LISTEN 0 128 127.0.0.1:9099 0.0.0.0:* users:(("ssh",pid=11,fd=1))',
        'LISTEN 0 128      [::1]:9099    [::]:* users:(("ssh",pid=11,fd=2))',
    ])
    assert rf._pick_9099(blob).split()[3] == "127.0.0.1:9099"


def test_probe_listener_real_row_resolves_pid_and_cmdline():
    owner, pid = rf.probe_listener(
        ss_source=lambda: SS_REAL_ROW,
        cmdline_source=lambda p: "python3 zai_proxy.py")
    assert (owner, pid) == ("local", "925579")


def test_probe_listener_row_without_pid_is_unknown():   # F2.3: not "none"
    owner, pid = rf.probe_listener(ss_source=lambda: SS_NO_P_ROW,
                                   cmdline_source=lambda p: "")
    assert (owner, pid) == ("unknown", None)


def test_probe_listener_empty_cmdline_is_unknown_not_none():   # F2.3
    owner, pid = rf.probe_listener(ss_source=lambda: SS_REAL_ROW,
                                   cmdline_source=lambda p: "")
    assert (owner, pid) == ("unknown", "925579")


def test_probe_listener_recycled_pid_reprobes_and_finds_none():
    # ss named a pid that is already gone (/proc empty) AND re-probing ss shows
    # the port is really gone -> none. Both are indeterminate-looking; only the
    # re-probe may conclude "none".
    rows = iter([SS_REAL_ROW, ""])
    owner, pid = rf.probe_listener(ss_source=lambda: next(rows),
                                   cmdline_source=lambda p: "")
    assert (owner, pid) == ("none", None)


def test_probe_listener_recycled_pid_reprobes_new_owner():
    new_row = 'LISTEN 0 128 127.0.0.1:9099 0.0.0.0:* users:(("ssh",pid=77,fd=1))'
    rows = iter([SS_REAL_ROW, new_row])

    def cmdline(pid):
        # only the NEW pid has a readable cmdline
        return "ssh -N -L 127.0.0.1:9099:127.0.0.1:9098 h" if pid == "77" else ""

    owner, pid = rf.probe_listener(ss_source=lambda: next(rows),
                                   cmdline_source=cmdline)
    assert (owner, pid) == ("tunnel", "77")


# ── F2.5 / F5.3 — the shared state contract ─────────────────────────────────

def _state_at(tmp_path, text, monkeypatch, name="router_failover_state.json"):
    p = tmp_path / name
    if text is not None:
        p.write_text(text)
    monkeypatch.setattr(rf, "BOT", tmp_path)
    monkeypatch.setattr(rf, "STATE", p)
    return p


def test_read_state_missing_is_unknown_not_tunnel(monkeypatch, tmp_path):
    _state_at(tmp_path, None, monkeypatch)
    assert rf._read_state()["mode"] == "unknown"


def test_read_state_malformed_is_unknown(monkeypatch, tmp_path):
    _state_at(tmp_path, "not json {{{", monkeypatch)
    assert rf._read_state()["mode"] == "unknown"


def test_read_state_zero_length_is_unknown(monkeypatch, tmp_path):
    _state_at(tmp_path, "", monkeypatch)
    assert rf._read_state()["mode"] == "unknown"


def test_read_state_unrecognised_mode_is_unknown(monkeypatch, tmp_path):
    _state_at(tmp_path, '{"mode":"sideways"}', monkeypatch)
    assert rf._read_state()["mode"] == "unknown"


def test_read_state_valid_mode_round_trips(monkeypatch, tmp_path):
    _state_at(tmp_path, '{"mode":"local","fail_run":1,"ok_run":0}', monkeypatch)
    assert rf._read_state()["mode"] == "local"


# ── run_once — owner-aware decisions ─────────────────────────────────────────

def _patch_state(monkeypatch, tmp_path, state):
    monkeypatch.setattr(rf, "BOT", tmp_path)
    monkeypatch.setattr(rf, "STATE", tmp_path / "router_failover_state.json")
    monkeypatch.setattr(rf, "enabled", lambda: False)
    rf.STATE.write_text(json.dumps(state))


def test_run_once_owner_mismatch_never_reports_ok(monkeypatch, tmp_path):
    """mode=tunnel but a LOCAL stray owns :9099 -> owner-mismatch, alert, hold."""
    _patch_state(monkeypatch, tmp_path,
                 {"mode": "tunnel", "fail_run": 0, "ok_run": 0})
    alerts = []
    monkeypatch.setattr(rf, "_alert",
                        lambda topic, text: alerts.append((topic, text)))

    s = rf.run_once(owner_probe=lambda: ("local", "7499"),
                    health_probe=lambda: True,
                    ssh_probe=lambda: True)

    assert s["action"] == "owner-mismatch"
    assert s["action"] != "ok"
    assert s["mode"] == "tunnel"          # never fail over on top of the stray
    assert s["listener_owner"] == "local"
    assert s["listener_pid"] == "7499"
    assert alerts and alerts[0][0] == "router-failover"

    disk = json.loads(rf.STATE.read_text())
    assert disk["listener_owner"] == "local"
    assert disk["listener_pid"] == "7499"
    assert disk["action"] == "owner-mismatch"
    assert disk["action"] != "ok"


def test_run_once_unknown_owner_holds_and_never_fails_over(monkeypatch, tmp_path):
    """F5.1 / F2.1: an INDETERMINATE owner with a HEALTHY port is a HOLD.

    fail_run must not advance — otherwise after FAIL_N ticks the watcher stops
    the tunnel and starts the local proxy: the exact race this PR fixes."""
    _patch_state(monkeypatch, tmp_path,
                 {"mode": "tunnel", "fail_run": 3, "ok_run": 0})
    alerts = []
    monkeypatch.setattr(rf, "_alert",
                        lambda topic, text: alerts.append((topic, text)))
    monkeypatch.setattr(rf, "_swap", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must never swap on an unknown owner")))

    s = rf.run_once(owner_probe=lambda: ("unknown", "42"),
                    health_probe=lambda: True,
                    ssh_probe=lambda: True)

    assert s["action"] == "owner-unknown"
    assert s["mode"] == "tunnel"
    assert s["fail_run"] == 3              # NOT advanced -> no failover
    assert s["listener_owner"] == "unknown"
    assert alerts and alerts[0][0] == "router-failover"
    disk = json.loads(rf.STATE.read_text())
    assert disk["action"] == "owner-unknown"
    assert disk["fail_run"] == 3


def test_run_once_unknown_owner_holds_even_after_many_ticks(monkeypatch, tmp_path):
    """Repeated unknown-owner ticks must never reach failover (F2.1)."""
    _patch_state(monkeypatch, tmp_path,
                 {"mode": "tunnel", "fail_run": 0, "ok_run": 0})
    monkeypatch.setattr(rf, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(rf, "_swap", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must never swap on an unknown owner")))
    for _ in range(rf.FAIL_N + 3):
        s = rf.run_once(owner_probe=lambda: ("unknown", "42"),
                        health_probe=lambda: True)
    assert s["mode"] == "tunnel"
    assert s["fail_run"] == 0


def test_run_once_tunnel_owner_and_health_ok_is_ok(monkeypatch, tmp_path):
    _patch_state(monkeypatch, tmp_path,
                 {"mode": "tunnel", "fail_run": 0, "ok_run": 0})
    monkeypatch.setattr(rf, "_alert",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("no alert expected when healthy")))
    s = rf.run_once(owner_probe=lambda: ("tunnel", "1234"),
                    health_probe=lambda: True)
    assert s["action"] == "ok"
    assert s["listener_owner"] == "tunnel"
    assert s["listener_pid"] == "1234"


def test_run_once_health_ok_but_no_tunnel_owner_is_not_ok(monkeypatch, tmp_path):
    """Port answers /health but nothing claims it as the tunnel -> not 'ok'."""
    _patch_state(monkeypatch, tmp_path,
                 {"mode": "tunnel", "fail_run": 0, "ok_run": 0})
    monkeypatch.setattr(rf, "_alert", lambda *a, **k: None)
    s = rf.run_once(owner_probe=lambda: ("none", None),
                    health_probe=lambda: True)
    assert s["action"] != "ok"
    assert s["mode"] == "tunnel"
    assert s["listener_owner"] == "none"


def test_run_once_local_mode_foreign_owner_never_fails_back(monkeypatch, tmp_path):
    """mode=local + owner != local -> cw_ok must be False (no failback)."""
    _patch_state(monkeypatch, tmp_path,
                 {"mode": "local", "fail_run": 0, "ok_run": 1})
    monkeypatch.setattr(rf, "_alert", lambda *a, **k: None)
    s = rf.run_once(owner_probe=lambda: ("tunnel", "55"),
                    health_probe=lambda: True,
                    ssh_probe=lambda: True)
    assert s["action"] != "failback"
    assert s["mode"] == "local"


def test_run_once_local_mode_local_owner_counts_toward_failback(monkeypatch, tmp_path):
    _patch_state(monkeypatch, tmp_path,
                 {"mode": "local", "fail_run": 0, "ok_run": 1})
    monkeypatch.setattr(rf, "_alert", lambda *a, **k: None)
    s = rf.run_once(owner_probe=lambda: ("local", "7499"),
                    health_probe=lambda: True,
                    ssh_probe=lambda: True)
    assert s["listener_owner"] == "local"
    # decide() -> failback; the gate is off in the harness so it is "-gated".
    assert s["action"].startswith("failback")
    assert s["mode"] == "tunnel"


# ── F5.3 / F2.5 — malformed + absent state on the watcher side ───────────────

def test_run_once_unrecognised_state_holds_and_never_rewrites(monkeypatch, tmp_path):
    p = _state_at(tmp_path, "not json {{{", monkeypatch)
    monkeypatch.setattr(rf, "enabled", lambda: True)
    monkeypatch.setattr(rf, "_swap", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not swap on malformed state")))
    alerts = []
    monkeypatch.setattr(rf, "_alert",
                        lambda topic, text: alerts.append((topic, text)))

    s = rf.run_once(owner_probe=lambda: ("local", "7499"),
                    health_probe=lambda: True, ssh_probe=lambda: True)

    assert s["action"] == "state-unknown"
    assert s["mode"] == "unknown"
    assert alerts                       # hold is ALERTED, never silent
    # the standalone node's (broken) state file is left exactly as it was
    assert p.read_text() == "not json {{{"


def test_run_once_absent_state_holds_and_writes_nothing(monkeypatch, tmp_path):
    """A standalone node with no state file must NOT get one written."""
    p = _state_at(tmp_path, None, monkeypatch)
    monkeypatch.setattr(rf, "enabled", lambda: True)
    monkeypatch.setattr(rf, "_alert", lambda *a, **k: None)
    s = rf.run_once(owner_probe=lambda: ("local", "9"),
                    health_probe=lambda: True, ssh_probe=lambda: True)
    assert s["action"] == "state-unknown"
    assert not p.exists()


# ── F2.6 — --dry-run must not persist anything ───────────────────────────────

def test_run_once_dry_run_does_not_write_state(monkeypatch, tmp_path):
    _patch_state(monkeypatch, tmp_path,
                 {"mode": "tunnel", "fail_run": 3, "ok_run": 0})
    monkeypatch.setattr(rf, "enabled", lambda: True)
    monkeypatch.setattr(rf, "_swap", lambda target, dry: True)
    monkeypatch.setattr(rf, "_alert", lambda *a, **k: None)
    before = rf.STATE.read_text()
    rf.run_once(dry=True, owner_probe=lambda: ("none", None),
                health_probe=lambda: False)
    assert rf.STATE.read_text() == before


def test_run_once_not_dry_does_write_state(monkeypatch, tmp_path):
    _patch_state(monkeypatch, tmp_path,
                 {"mode": "tunnel", "fail_run": 0, "ok_run": 0})
    monkeypatch.setattr(rf, "enabled", lambda: False)
    monkeypatch.setattr(rf, "_alert", lambda *a, **k: None)
    s = rf.run_once(dry=False, owner_probe=lambda: ("tunnel", "1"),
                    health_probe=lambda: True)
    assert json.loads(rf.STATE.read_text())["action"] == s["action"]


# ── decide() — existing semantics must stay green ────────────────────────────

def test_decide_existing_semantics_unchanged():
    assert rf.decide("tunnel", True, 0, 0)["action"] == "ok"
    assert rf.decide("tunnel", False, 2, 0, fail_n=4)["fail_run"] == 3
    assert rf.decide("tunnel", False, 3, 0, fail_n=4)["action"] == "failover"
    assert rf.decide("local", False, 0, 0)["action"] == "local-ok"
    assert rf.decide("local", True, 0, 1, recover_n=2)["action"] == "failback"
    assert rf.decide("local", True, 0, 0, recover_n=2)["action"] == "wait"
