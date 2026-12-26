#!/usr/bin/env python3
"""Tests for operator_alert.py (alerts-not-restarts, D-138)."""
from __future__ import annotations

import importlib.util
import json
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "oa", ROOT / "scripts" / "fleet" / "operator_alert.py")
oa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oa)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def main():
    check("trim_collapses", oa.trimmed("a   b\n c\td") == "a b c d")
    check("trim_caps", len(oa.trimmed("x" * 2000)) == 900)

    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        oa.BOT = d
        oa.STATE = d / "state.json"
        oa.ALERTS_CFG = d / "alerts.json"
        oa.NSEC = d / "missing.nsec"

        # no config -> unconfigured, and no cooldown recorded
        check("unconfigured", oa.post_alert("t", topic="x",
                                            cooldown_s=3600) == "unconfigured")

        # configured (group + nsec present) but nak is a no-op -> reaches the
        # post path and records the cooldown, so the next call is suppressed.
        oa.ALERTS_CFG.write_text(json.dumps(
            {"orange_group": "g", "nsec": str(d / "n.sec")}))
        (d / "n.sec").write_text("nsec1fake")
        oa._nak = lambda: "true"
        r1 = oa.post_alert("t", topic="y", cooldown_s=3600)
        r2 = oa.post_alert("t", topic="y", cooldown_s=3600)
        check("configured_post_attempted", r1 in ("posted", "failed"))
        check("cooldown_suppresses", r2 == "suppressed")
        check("state_recorded", "y" in json.loads((d / "state.json").read_text()))

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
