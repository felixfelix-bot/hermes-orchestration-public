#!/usr/bin/env python3
"""Tests for buzz_relay_bridge.py state persistence + dedup (D-135).

Regression: the module once had a `STATE`/`State()` name collision so
`State.save()` called `.write_text()` on the instance and cursors never
persisted. This asserts the state file is actually written and reloaded.
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location(
    "brb", HERE / "buzz_relay_bridge.py")
brb = importlib.util.module_from_spec(spec); spec.loader.exec_module(brb)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def main():
    with tempfile.TemporaryDirectory() as d:
        sp = Path(d) / "relay_state.json"
        brb.STATE_PATH = sp
        brb.STATE = brb.State()

        ev = {"id": "abc123", "created_at": 1000, "content": "hi"}
        check("first_new", brb.STATE.is_new(ev, "board:orange") is True)
        check("second_dup", brb.STATE.is_new(ev, "board:orange") is False)
        check("cursor", brb.STATE.cursors["board:orange"] == 1000)

        # save() must write the file (the old collision made this fail)
        brb.STATE.save()
        check("state_file_written", sp.exists())
        data = json.loads(sp.read_text())
        check("state_has_seen", "abc123" in data.get("seen", []))
        check("state_has_cursor", data.get("cursors", {}).get("board:orange") == 1000)

        # reload from disk preserves dedup
        fresh = brb.State()
        check("reload_seen", fresh.is_new(ev, "board:orange") is False)
        check("reload_cursor", fresh.cursors["board:orange"] == 1000)
        check("reload_new_flows",
              fresh.is_new({"id": "z", "created_at": 2000}, "board:orange") is True)
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
