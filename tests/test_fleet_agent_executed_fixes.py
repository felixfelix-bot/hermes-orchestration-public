#!/usr/bin/env python3
"""Regression tests for two defects found by EXECUTING role 92 on node-e
(2026-10-13), not by reading it. Both were invisible to the unit tests, the
role contract tests, `--syntax-check` and `--check`:

  1. **Empty-pipe stdin silently stores nothing.** `subprocess.run(..., input="")`
     (and `printf '' | nak event ...`) makes nak v0.21.2 exit **0** with EMPTY
     stdout/stderr and publish nothing. Only a real `/dev/null` stdin works.
     The heartbeat is the agent's ONLY hard failure, so `rc=0, out=""` must not
     be read as success — the argv must carry DEVNULL, and the ok-verdict must
     require an explicit "success"/"published" token.

  2. **A node cannot resolve its OWN `ws://<npub>.fips` name.** On node-e
     `getent`/nak hit `lookup npub1xd…fips on 127.0.0.53:53: server misbehaving`
     (the local stub resolver has no `.fips` zone) -> `nak` rc=3. From a PEER
     the same name resolves, which is why P1's peer readback passed and this
     only surfaced when the relay was addressed from the node itself. The
     self-target must be the raw fips0 address, exactly as role 91 publishes.

Both are contract-level: they pin the argv/kwargs the publisher actually uses
and the URL the publisher actually targets.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess

import pytest
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "fleet"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

_spec = importlib.util.spec_from_file_location("fleet_agent_p2", SCRIPTS / "fleet_agent.py")
fa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fa)


class FakeRun:
    def __init__(self, rc=0, out="", err=""):
        self.calls = []
        self._rc, self._out, self._err = rc, out, err

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))

        class R:
            returncode = self._rc
            stdout = self._out
            stderr = self._err

        return R()


# --------------------------------------------------------------------------- #
# bug 1 — stdin must be /dev/null, and rc=0 with no token is NOT success
# --------------------------------------------------------------------------- #
def test_publish_uses_devnull_stdin_not_an_empty_pipe():
    run = FakeRun(rc=0, err="publishing to ws://[fd00::1]:80... success.")
    fa.publish("fleet/status/node-e", {"node": "node-e"}, nak="/usr/bin/nak",
               nsec="nsec1x", relay="ws://[fd00::1]:80", runner=run)
    _cmd, kw = run.calls[0]
    assert kw.get("stdin") is subprocess.DEVNULL
    # `input=` builds a PIPE, which is the exact form that silently no-ops
    assert "input" not in kw


def test_publish_is_not_ok_when_nothing_was_published():
    """rc=0 + empty output is the silent-no-op signature — fail closed."""
    run = FakeRun(rc=0, out="", err="")
    res = fa.publish("fleet/heartbeat/node-e", {}, nak="nak", nsec="n",
                     relay="ws://[fd00::1]:80", runner=run)
    assert res["ok"] is False
    assert res["rc"] == 0


def test_publish_ok_requires_a_real_signed_event_not_a_token():
    """HIGH #2 (PR #811 review): the old verdict accepted the word "success" in
    the output — but nak never prints that, so the check was vacuous and a silent
    no-op that emitted ANY text containing it would read as published. Success is
    now proven by an actual signed event: a 64-hex id plus a 64-hex pubkey (and a
    128-hex sig when the envelope carries one).
    """
    # (a) the old shape — a log line containing "success" — must now FAIL
    run = FakeRun(rc=0, out="", err="connecting... ok.\npublishing to ws://x... success.")
    res = fa.publish("fleet/heartbeat/node-e", {}, nak="nak", nsec="n",
                     relay="ws://x", runner=run)
    assert res["ok"] is False, "a mere 'success' token must not count as published"

    # (b) a real signed event IS accepted
    ev = json.dumps({"id": "a" * 64, "pubkey": "b" * 64, "created_at": 1,
                     "kind": 30078, "tags": [], "content": "{}", "sig": "c" * 128})
    run2 = FakeRun(rc=0, out=ev, err="")
    res2 = fa.publish("fleet/heartbeat/node-e", {}, nak="nak", nsec="n",
                      relay="ws://x", runner=run2)
    assert res2["ok"] is True and res2["event_id"] == "a" * 64

# --------------------------------------------------------------------------- #
# bug 2 — the self-target is the raw mesh address, never the node's own name
# --------------------------------------------------------------------------- #
def test_resolve_relay_prefers_the_local_mesh_address(monkeypatch):
    monkeypatch.setattr(fa, "_fips_addr", lambda: "fd00:db8::1")
    monkeypatch.delenv("FLEET_RELAY_URL", raising=False)
    monkeypatch.delenv("HERMES_RELAY_URL", raising=False)
    assert fa.resolve_relay("node-e", 80) == "ws://[fd00:db8::1]:80"


def test_resolve_relay_falls_back_to_the_npub_name_without_a_mesh_address(monkeypatch):
    monkeypatch.setattr(fa, "_fips_addr", lambda: "")
    monkeypatch.delenv("FLEET_RELAY_URL", raising=False)
    monkeypatch.delenv("HERMES_RELAY_URL", raising=False)
    monkeypatch.setattr(fa, "FIPS_PUB", _TmpPub("npub1abc"))
    assert fa.resolve_relay("node-e", 80) == "ws://npub1abc.fips:80"


def test_explicit_env_still_wins(monkeypatch):
    monkeypatch.setenv("FLEET_RELAY_URL", "ws://[fd00::9]:80")
    monkeypatch.setattr(fa, "_fips_addr", lambda: "fd59::1")
    assert fa.resolve_relay("node-e", 80) == "ws://[fd00::9]:80"


class _TmpPub:
    """Stand-in for /etc/fips/fips.pub."""

    def __init__(self, text):
        self._text = text

    def read_text(self):
        return self._text


# --------------------------------------------------------------------------- #
# event-verdict contract (review rounds 2-3): whole-payload parsing only
# --------------------------------------------------------------------------- #
_EV = {"id": "a" * 64, "pubkey": "b" * 64, "created_at": 1, "kind": 30078,
       "tags": [], "content": "{}", "sig": "c" * 128}


@pytest.mark.parametrize("blob,expected", [
    # --- accepted: only these two exact top-level shapes ---
    (json.dumps(_EV), True),
    (json.dumps(["EVENT", _EV]), True),
    ("connecting... ok\n" + json.dumps(_EV), True),
    # an event whose CONTENT contains delimiters is still valid — fragment
    # scanning used to miscount these and reject a real publish (false negative)
    (json.dumps({**_EV, "content": '{"nested": "} ] ["}'}), True),
    # --- rejected: containers that merely CARRY an event, and truncations ---
    (json.dumps(["NOTICE", _EV]), False),
    (json.dumps(["EVENT", _EV])[:-1], False),
    (json.dumps(_EV)[:-1], False),
    # --- rejected: not a signed event ---
    (json.dumps({"id": "a" * 64, "pubkey": "b" * 64}), False),
    (f"published id={'a'*64} pk={'b'*64} sig={'c'*128}", False),
    ("connecting... success", False),
    ("", False),
    # --- rejected: a hex field with a trailing newline ($ vs fullmatch) ---
    (json.dumps({**_EV, "id": "a" * 64 + "\n"}), False),
    # --- rejected: a trailing comma is NOT a complete JSON value (round 4) ---
    (json.dumps(_EV) + ",", False),
    (json.dumps(["EVENT", _EV]) + ",", False),
    # --- rejected: the envelope marker is case-SENSITIVE (round 4) ---
    (json.dumps(["event", _EV]), False),
    (json.dumps(["Event", _EV]), False),
])
def test_published_event_verdict_is_strict(blob, expected):
    assert bool(fa._published_event(blob)) is expected, blob[:60]
