#!/usr/bin/env python3
"""Tests for maintenance_window (weekend scheduler)."""
from __future__ import annotations
import importlib.util, json, tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("mw", HERE/"maintenance_window.py")
mw = importlib.util.module_from_spec(spec); spec.loader.exec_module(mw)
PASS=0
def check(n,c):
    global PASS
    assert c, f"FAIL {n}"; PASS+=1; print("PASS", n)
def ep(y,m,d,h,mi):
    return datetime(y,m,d,h,mi,tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
def main():
    w=[{"days":["Sat"],"start":"02:00","end":"06:00","tz":"Europe/Berlin"}]
    # 2026-09-19 is a Saturday
    check("sat_in", mw.in_window(ep(2026,9,19,3,0), w) is not None)
    check("sat_before", mw.in_window(ep(2026,9,19,1,0), w) is None)
    check("sat_after", mw.in_window(ep(2026,9,19,7,0), w) is None)
    check("wed_out", mw.in_window(ep(2026,9,16,3,0), w) is None)
    # wrap-midnight window
    w2=[{"days":["Sat"],"start":"23:00","end":"02:00","tz":"Europe/Berlin"}]
    check("wrap_in", mw.in_window(ep(2026,9,19,23,30), w2) is not None)
    check("wrap_in2", mw.in_window(ep(2026,9,20,1,0), w2) is not None)  # Sun 01:00 (window from Sat)
    # due tasks
    en,no = mw.due_tasks({"tasks":{"a":{"enabled":True},"b":{"enabled":False}}})
    check("due", en==["a"] and no==["b"])
    # missing config -> fallback window exists
    check("fallback", bool(mw.load_config("/nonexistent").get("windows")))
    print(f"\n{PASS} checks passed")
if __name__ == "__main__": main()
