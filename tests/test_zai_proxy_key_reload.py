#!/usr/bin/env python3
"""zai_proxy hot key-reload test (D-132 follow-up)."""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
_spec = importlib.util.spec_from_file_location("zai_proxy", HERE / "zai_proxy.py")
zp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(zp)

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def main():
    with tempfile.TemporaryDirectory() as d:
        env = Path(d) / ".env"
        env.write_text("ZAI_OUR_KEY=AAAA\nPPQ_API_KEY=PPPP\n")
        zp._ENV_PATHS = [env]
        zp._KEYS_MTIME = 0.0

        check("reload_first_true", zp._maybe_reload_keys() is True)
        check("key_loaded", zp.KEYS.get("ours") == "AAAA")
        check("external_loaded", zp.EXTERNAL_PROVIDERS["ppq"]["key"] == "PPPP")

        check("no_change_no_reload", zp._maybe_reload_keys() is False)

        # rotation: new value + newer mtime
        time.sleep(0.02)
        env.write_text("ZAI_OUR_KEY=BBBB\nPPQ_API_KEY=QQQQ\n")
        future = time.time() + 5
        os.utime(env, (future, future))
        check("reload_on_change_true", zp._maybe_reload_keys() is True)
        check("key_rotated", zp.KEYS.get("ours") == "BBBB")
        check("external_rotated", zp.EXTERNAL_PROVIDERS["ppq"]["key"] == "QQQQ")

        check("no_change_after_rotation", zp._maybe_reload_keys() is False)

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
