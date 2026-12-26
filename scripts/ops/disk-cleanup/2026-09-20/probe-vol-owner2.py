#!/usr/bin/env python3
"""Read-only: docker run shape + task status for the OpenWrt SDK build task (t_69a82434)."""
import sqlite3

LG = "/home/fleet/.hermes/kanban/boards/net4sats-mvp-v2/logs/t_37878e39.log"
lines = open(LG, errors="replace").readlines()
print("===== docker run command block (lines 75-100)")
for i in range(74, min(101, len(lines))):
    print(f"{i+1}: {lines[i].rstrip()[:180]}")

print("\n===== volume-ish mentions in that log")
for i, l in enumerate(lines):
    if "-v " in l or "volume" in l.lower():
        print(f"{i+1}: {l.rstrip()[:180]}")

db = "/home/fleet/.hermes/kanban/boards/net4sats-mvp-v2/kanban.db"
c = sqlite3.connect("file:" + db + "?mode=ro", uri=True)
print("\n===== task t_37878e39")
for r in c.execute("SELECT id,status,assignee,workspace_path,datetime(created_at,'unixepoch','localtime'),"
                   "datetime(started_at,'unixepoch','localtime'),datetime(completed_at,'unixepoch','localtime'),"
                   "datetime(last_heartbeat_at,'unixepoch','localtime'), current_run_id FROM tasks WHERE id='t_37878e39'"):
    print("  ", r)
print("===== runs for t_37878e39")
try:
    for r in c.execute("SELECT id,status,outcome,datetime(started_at,'unixepoch','localtime'),datetime(ended_at,'unixepoch','localtime') FROM task_runs WHERE task_id='t_37878e39' ORDER BY id DESC LIMIT 6"):
        print("  ", r)
except Exception as e:
    print("  runs err", e)
c.close()
