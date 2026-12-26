#!/usr/bin/env python3
"""Tests for buzz_signal_bridge.py inbound dedup (D-135)."""
from __future__ import annotations

import importlib.util
import json
import os
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
spec = importlib.util.spec_from_file_location(
    "bsb", HERE / "buzz_signal_bridge.py")
bsb = importlib.util.module_from_spec(spec); spec.loader.exec_module(bsb)
PASS = 0

GID = "BZ3dOhXodEKJ1xKm/l0qlM/hzgVHAv9CSNf06nswq8Q="
MEMBER = "35a17b31-f2e3-4d03-8220-aa31ff470ba6"


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def envelope(gid, text, ts=1000, uuid=MEMBER):
    return {"envelope": {
        "timestamp": ts, "sourceUuid": uuid,
        "dataMessage": {"message": text, "groupInfo": {"groupId": gid}},
    }}


def test_account_resolution():
    """Regression for the "${SIGNAL_PHONE:-...}" placeholder outage (2026-10-05)."""
    os.environ["SIGNAL_PHONE"] = "+15550001111"
    try:
        check("account_env_override",
              bsb._resolve_signal_account() == "+15550001111")
    finally:
        os.environ.pop("SIGNAL_PHONE", None)

    with tempfile.TemporaryDirectory() as d:
        p = (Path(d) / ".local" / "share" / "signal-cli" / "data"
             / "accounts.json")
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({"accounts": [{"number": "+15550002222"}]}))
        check("account_from_accounts_json",
              bsb._resolve_signal_account(accounts_path=p) == "+15550002222")

    # unset + no accounts.json must resolve to "" (loud), never a placeholder
    check("account_never_placeholder",
          "${" not in (bsb.SIGNAL_ACCOUNT or ""))


def main():
    test_account_resolution()
    sent = []
    with tempfile.TemporaryDirectory() as d:
        bsb.STATE_PATH = Path(d) / "state.json"
        bsb.STATE = bsb.State()
        bsb.SIGNAL_TO_PAIR = {GID: {"name": "interactome",
                                    "buzz_channel": "chan", "signal_group": GID}}
        bsb.buzz_send = lambda ch, text, nsec: (sent.append(text), True)[1]

        e = envelope(GID, "which GO terms can be combined?")
        bsb.handle_signal_envelope(e, "nsec")
        check("first_publish", len(sent) == 1)
        bsb.handle_signal_envelope(e, "nsec")
        check("replay_deduped", len(sent) == 1)
        # a genuinely new message (new timestamp) still flows
        bsb.handle_signal_envelope(
            envelope(GID, "which GO terms can be combined?", ts=2000), "nsec")
        check("new_ts_publishes", len(sent) == 2)
        # unchanged content with the same timestamp is deduped
        bsb.handle_signal_envelope(e, "nsec")
        check("still_two", len(sent) == 2)

        # own echo is suppressed (bridge's own send)
        bsb.STATE.register_send(9000, "hello from hermes")
        bsb.handle_signal_envelope(
            envelope(GID, "hello from hermes", ts=9000), "nsec")
        check("own_echo_skipped", len(sent) == 2)

        # unknown group ignored
        bsb.handle_signal_envelope(envelope("other-group", "hi"), "nsec")
        check("unknown_group_ignored", len(sent) == 2)

        # persistence across restart
        bsb.STATE.save()
        bsb.STATE = bsb.State()
        check("persisted_inbound",
              bsb.STATE.inbound_seen(f"{GID}:1000:"
                                     + __import__("hashlib").sha1(
                                         b"which GO terms can be combined?"
                                     ).hexdigest()[:16]))
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
