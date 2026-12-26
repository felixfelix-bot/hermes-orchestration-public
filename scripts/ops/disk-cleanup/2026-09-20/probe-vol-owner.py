#!/usr/bin/env python3
"""Read-only: check who created the anonymous OpenWrt SDK docker volumes (t_69a82434)."""
import sqlite3, os, re, subprocess, glob

pat = re.compile(r"docker|volume|staging_dir|openwrt/sdk", re.I)
for lg in ["/home/fleet/.hermes/kanban/boards/net4sats-mvp-v2/logs/t_37878e39.log",
           "/home/fleet/.hermes/kanban/boards/net4sats-mvp-v2/logs/t_0b7a778e.log",
           "/home/fleet/.hermes/kanban/boards/multi-wan-bonding/logs/t_581cd5c8.log"]:
    print("=====", lg)
    try:
        with open(lg, errors="replace") as f:
            lines = f.readlines()
    except OSError as e:
        print("  ERR", e); continue
    hits = [(i, l.rstrip()[:200]) for i, l in enumerate(lines) if pat.search(l)]
    print(f"  {len(lines)} lines, {len(hits)} hits")
    for i, l in hits[:14]:
        print(f"  {i}: {l}")

db = "/home/fleet/.hermes/kanban/boards/net4sats-mvp-v2/kanban.db"
print("===== tasks (recent by updated_at)")
c = sqlite3.connect("file:" + db + "?mode=ro", uri=True)
cols = [r[1] for r in c.execute("PRAGMA table_info(tasks)")]
print("  cols:", cols)
for r in c.execute("SELECT id,status,substr(title,1,60),datetime(updated_at,'unixepoch','localtime') FROM tasks ORDER BY updated_at DESC LIMIT 12"):
    print("  ", r)
c.close()
