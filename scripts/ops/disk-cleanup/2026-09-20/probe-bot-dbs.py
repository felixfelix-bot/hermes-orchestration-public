#!/usr/bin/env python3
"""Read-only freelist probe on the live Hermes bot telemetry DBs (t_69a82434).

Reports page_count/freelist_count and, if the table names are recognised,
row counts per table. Opens read-only; no writes, no VACUUM.
"""
import sqlite3, os

DBS = [
    "/home/fleet/.hermes/bot/burn_attribution.db",
    "/home/fleet/.hermes/bot/zai_usage.db",
    "/home/fleet/.local/share/opencode/opencode.db",
]

for p in DBS:
    print("=====", p)
    if not os.path.exists(p):
        print("  absent"); continue
    st = os.stat(p)
    print(f"  size {st.st_size/1e9:.2f} GB  mtime {__import__('time').strftime('%Y-%m-%d %H:%M', __import__('time').localtime(st.st_mtime))}")
    try:
        c = sqlite3.connect("file:" + p + "?mode=ro", uri=True)
        pc = c.execute("PRAGMA page_count").fetchone()[0]
        ps = c.execute("PRAGMA page_size").fetchone()[0]
        fl = c.execute("PRAGMA freelist_count").fetchone()[0]
        print(f"  page_size {ps}  page_count {pc}  freelist {fl}  "
              f"=> free {fl*ps/1e9:.2f} GB of {pc*ps/1e9:.2f} GB ({100.0*fl/max(pc,1):.1f}% free pages)")
        tabs = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        for t in tabs[:14]:
            try:
                n = c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                print(f"    {t}: {n} rows")
            except Exception as e:
                print(f"    {t}: err {e}")
        c.close()
    except Exception as e:
        print("  ERR", e)
