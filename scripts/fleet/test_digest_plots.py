#!/usr/bin/env python3
"""Tests for digest_plots (config-driven attachment)."""
from __future__ import annotations
import importlib.util, json, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("dp", HERE / "digest_plots.py")
dp = importlib.util.module_from_spec(spec); spec.loader.exec_module(dp)
PASS = 0
def check(n, c):
    global PASS
    assert c, f"FAIL {n}"; PASS += 1; print("PASS", n)
def main():
    with tempfile.TemporaryDirectory() as d:
        cfg = Path(d)/"cfg.json"
        cfg.write_text(json.dumps({"version":1,"daily":["model-mix-7d","price-bubbles"],"weekly":["price-bubbles"],"messages":{}}))
        c = dp.load_config(cfg)
        check("daily_list", dp.plots_for("daily", c) == ["model-mix-7d","price-bubbles"])
        check("weekly_list", dp.plots_for("weekly", c) == ["price-bubbles"])
        # missing config -> fallback (both daily)
        check("fallback", dp.plots_for("daily", dp.load_config(Path(d)/"nope.json")) == ["model-mix-7d","price-bubbles"])
        # send skips missing PNGs, dry-run reports
        viz = Path(d)/"viz"; viz.mkdir()
        check("skip_missing", dp.send("price-bubbles", "", Path("/bin/true"), viz, dry=True) is False)
        (viz/"price-bubbles.png").write_bytes(b"x")
        check("dry_send_ok", dp.send("price-bubbles", "m", Path("/bin/true"), viz, dry=True) is True)
    print(f"\n{PASS} checks passed")
if __name__ == "__main__": main()
