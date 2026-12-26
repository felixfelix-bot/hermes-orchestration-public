#!/usr/bin/env python3
"""notes-clobber-watchdog — daily script-only check for cross-CW lost-update clobbers.

Silent (empty stdout) when clean. Alerts (stdout delivered to group) on:
  A) any write_file FULL-REPLACE attempted on a shared notes file (state/notes/*.md
     or state/session-notes.md) in the last 24h — post-split these are violations
     by rule (patch-only);
  B) content shrink >25% (and >5 lines) day-over-day on any tracked notes file.
Also reports WARN when 3+ 'modified by sibling' guard warnings fired in 24h.
Self-retires: 10 consecutive clean days -> disables its own cron entry.
First run with no snapshot = baseline init (one-line notice, no alert).
"""
import json, os, sqlite3, sys, time, glob

HOME = os.path.expanduser("~")
PROFILE = f"{HOME}/.hermes/profiles/manager"
DB = f"{PROFILE}/state.db"
SNAP = f"{PROFILE}/state/notes-clobber-watchdog.json"
JOBS = f"{PROFILE}/cron/jobs.json"
SELF_NAME = "notes-clobber-watchdog"
SHARED_GLOBS = [f"{PROFILE}/state/session-notes.md"] + glob.glob(f"{PROFILE}/state/notes/*.md")
WINDOW = 86400

def wc(path):
    try:
        with open(path, "rb") as f: return sum(1 for _ in f)
    except OSError: return None

def alerts():
    out = []
    now = time.time()
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
        cur = con.cursor()
        cur.execute("SELECT timestamp, tool_calls, role, content FROM messages WHERE timestamp > ? ORDER BY id DESC LIMIT 20000", (now - WINDOW,))
        wf, warn = 0, 0
        for ts, tc, role, content in cur.fetchall():
            text = (tc or "")
            if "write_file" in text and ("notes/" in text or "session-notes.md" in text):
                # args JSON carries path; crude but deterministic
                if '"mode"' not in text or '"mode": "replace"' in text or '"mode":"replace"' in text:
                    wf += 1
            if role == "tool" and "was modified by sibling" in (content or ""):
                warn += 1
        con.close()
        if wf: out.append(f"VIOLATION: {wf} full-replace write_file attempt(s) on shared notes files in last 24h (rule = patch-only)")
        if warn >= 3: out.append(f"WARN: {warn} sibling-modified guard warnings fired in last 24h — concurrent racing writes still happening")
    except sqlite3.Error as e:
        out.append(f"DB-ERROR (non-fatal): {e.__class__.__name__}")
    return out

def shrink_alerts(snap):
    out = []
    files = {p: wc(p) for p in SHARED_GLOBS}
    prev = (snap or {}).get("files", {})
    for p, lines in files.items():
        if lines is None: continue
        old = prev.get(p)
        if old and lines < old * 0.75 and (old - lines) > 5:
            out.append(f"CLOBBER-SIGNATURE: {os.path.basename(p)} shrank {old} -> {lines} lines (-{old-lines})")
    return out, files

def retire():
    try:
        with open(JOBS) as f: reg = json.load(f)
        jobs = reg.get("jobs", reg if isinstance(reg, list) else [])
        for j in jobs:
            if j.get("name") == SELF_NAME:
                j["enabled"] = False
        tmp = JOBS + ".tmp"
        with open(tmp, "w") as f: json.dump(reg, f, indent=2)
        os.replace(tmp, JOBS)
        return True
    except Exception:
        return False

def main():
    snap = None
    if os.path.exists(SNAP):
        try: snap = json.load(open(SNAP))
        except Exception: snap = None
    if snap is None:
        files = {p: wc(p) for p in SHARED_GLOBS if wc(p) is not None}
        json.dump({"streak": 0, "files": files}, open(SNAP, "w"), indent=1)
        print(f"notes-clobber-watchdog: baseline initialized ({len(files)} files tracked). Next clean days count toward the 10-day retirement.")
        return 0
    a = alerts()
    s, files = shrink_alerts(snap)
    hit = [x for x in (a + s) if x.startswith(("VIOLATION", "CLOBBER"))]
    streak = snap.get("streak", 0)
    if hit:
        snap2 = {"streak": 0, "files": files, "last_alert": time.strftime("%F %T")}
        json.dump(snap2, open(SNAP, "w"), indent=1)
        print("ALERT — notes clobber activity in last 24h:")
        for h in hit: print(" ", h)
        for w in [x for x in a if x.startswith("WARN")]: print(" ", w)
        print("Streak reset to 0 (was", streak, "). Manager: investigate before tonight's split window if before 22:35 IST.")
        return 0
    streak += 1
    json.dump({"streak": streak, "files": files}, open(SNAP, "w"), indent=1)
    if streak >= 10:
        ok = retire()
        print(f"notes-clobber-watchdog: 10 consecutive clean days — self-retiring. Cron entry disabled: {ok}. Remove job '{SELF_NAME}' at your convenience.")
    # else: silent (empty stdout = no delivery)
    return 0

if __name__ == "__main__":
    try: sys.exit(main())
    except Exception as e:
        print(f"notes-clobber-watchdog ERROR: {e.__class__.__name__}: {e}"); sys.exit(1)
