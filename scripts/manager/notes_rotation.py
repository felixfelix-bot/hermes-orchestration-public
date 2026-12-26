#!/usr/bin/env python3
"""notes_rotation.py — session-notes rotation engine.

Rotates a hot session-notes.md file so it stays <=90KB, with ZERO data loss.
Sections older than 30 days (and unmarked) are moved verbatim to a cold
archive; if the hot file is still over budget, the next-oldest unmarked
sections are archived until it fits. Sections carrying an OPEN/AWAITING/
SCHEDULED/ACTIVE marker are NEVER archived.

Usage:
    python3 notes_rotation.py [--apply] [--live PATH] [--state-dir DIR]
                              [--today YYYY-MM-DD] [--help]

    --dry-run (default): print the per-section plan + before/after sizes, no writes.
    --apply:             execute the rotation (backup, archive, atomic replace, INDEX).

python3 stdlib only.
"""
import argparse
import datetime
import os
import re
import shutil
import sys
import time

# Absolute defaults for the live run (the sacred file).
DEFAULT_LIVE = os.path.expanduser("~/.hermes/profiles/manager/state/session-notes.md")
DEFAULT_STATE_DIR = os.path.expanduser("~/.hermes/profiles/manager/state")

MAX_HOT_BYTES = 90 * 1024  # 90KB budget
MARKER_RE = re.compile(r"OPEN|AWAITING|SCHEDULED|ACTIVE", re.IGNORECASE)
DATE_RE = re.compile(r"\(?(\d{4}-\d{2}-\d{2})")


def parse_document(text):
    """Split a notes document into (header, sections).

    Sections are split on '^## ' headers. Each section dict carries:
      title, body, date (first YYYY-MM-DD found in title+body, else None),
      raw (the verbatim '## title\\nbody' block for lossless archiving).
    """
    parts = re.split(r"(?m)^(?=## )", text)
    header = parts[0]
    sections = []
    for p in parts[1:]:
        lines = p.split("\n")
        title = lines[0].lstrip("#").strip()
        body = "\n".join(lines[1:])
        dates = DATE_RE.findall(p)
        date = dates[0] if dates else None
        sections.append(
            {"title": title, "body": body, "date": date, "raw": p}
        )
    return header, sections


def parse_sections(text):
    """Return just the list of section dicts (header discarded)."""
    _, sections = parse_document(text)
    return sections


def section_size(section):
    """Byte size of a section's verbatim block (utf-8)."""
    return len(section["raw"].encode("utf-8"))


def has_marker(section):
    """True if the section (title + body) carries an OPEN/AWAITING/SCHEDULED/ACTIVE marker."""
    return bool(MARKER_RE.search(section["raw"]))


def age_days(section, today):
    """Age in days of a dated section; None if undated."""
    if section["date"] is None:
        return None
    d = datetime.date.fromisoformat(section["date"])
    return (today - d).days


def archive_file_for(section):
    """Cold archive path (relative to state dir) for a section, named by its date."""
    yyyy, mm = section["date"].split("-")[:2]
    return "session-notes-archive/%s-%s.md" % (yyyy, mm)


def make_stub(section, today_str):
    """Build the replacement stub for an archived section (EXACT format)."""
    gist = gist_of(section)
    return (
        "## %s [ARCHIVED %s -> %s]\n%s\n"
        % (section["title"], today_str, archive_file_for(section), gist)
    )


def gist_of(section):
    """First sentence of the section body, stripped, capped at 120 chars."""
    body = section["body"]
    first = ""
    for line in body.split("\n"):
        line = line.strip()
        if line:
            first = line
            break
    # strip common bullet markers
    first = re.sub(r"^[-*]\s*", "", first)
    # take the first sentence (up to first '. ' or end)
    m = re.split(r"(?<=[.!?])\s+", first, maxsplit=1)
    if len(m) > 1 and len(m[0]) < 120:
        first = m[0]
    return first[:120]


def build_plan(sections, today_str):
    """Decide ARCHIVE vs KEEP for every section.

    Pass 1 — 30-day rule: dated & >30 days old & unmarked -> ARCHIVE.
    Pass 2 — size fallback: if the hot file is still >90KB, archive the
             next-oldest unmarked sections until it fits. Marker rule is
             absolute: if markers alone exceed 90KB, stop and flag over_budget.
    """
    today = datetime.date.fromisoformat(today_str)
    plan = []
    for s in sections:
        entry = {
            "title": s["title"],
            "body": s["body"],
            "date": s["date"],
            "raw": s["raw"],
            "size": section_size(s),
            "has_marker": has_marker(s),
            "age_days": age_days(s, today),
            "action": "KEEP",
            "reason": "",
            "archive_file": None,
        }
        if entry["has_marker"]:
            entry["action"] = "KEEP"
            entry["reason"] = "marker"
        elif entry["date"] is None:
            entry["action"] = "KEEP"
            entry["reason"] = "undated"
        elif entry["age_days"] > 30:
            entry["action"] = "ARCHIVE"
            entry["reason"] = "age>30d"
            entry["archive_file"] = archive_file_for(s)
        else:
            entry["action"] = "KEEP"
            entry["reason"] = "fresh"
        plan.append(entry)

    # header size (everything before the first '## ')
    header = sections[0]["raw"].split("## ", 1)[0] if sections else ""
    header_size = len(header.encode("utf-8"))

    def hot_size():
        total = header_size
        for e in plan:
            if e["action"] == "ARCHIVE":
                total += len(make_stub(e, today_str).encode("utf-8"))
            else:
                total += e["size"]
        return total

    size = hot_size()
    if size > MAX_HOT_BYTES:
        # next-oldest unmarked dated sections first
        candidates = [
            e for e in plan
            if e["action"] == "KEEP" and e["date"] is not None and not e["has_marker"]
        ]
        candidates.sort(key=lambda e: e["age_days"])  # oldest first
        for e in candidates:
            if size <= MAX_HOT_BYTES:
                break
            e["action"] = "ARCHIVE"
            e["reason"] = "size-fallback"
            e["archive_file"] = archive_file_for(e)
            size = size - e["size"] + len(make_stub(e, today_str).encode("utf-8"))
        if size > MAX_HOT_BYTES:
            plan.append({"over_budget": True, "size": size})

    return plan


def build_rotated(header, plan, today_str):
    """Assemble the new hot-file content from the plan (kept verbatim + stubs)."""
    out = [header]
    for e in plan:
        if e.get("over_budget"):
            continue
        if e["action"] == "ARCHIVE":
            out.append(make_stub(e, today_str))
        else:
            out.append(e["raw"])
    return "".join(out).encode("utf-8")


def atomic_replace(live, snapshot, rotated, backup):
    """Atomically swap live for rotated, preserving any concurrent appends.

    Steps: (1) cp live -> backup; (2) re-stat live; (3) if grown, append the
    tail verbatim; if shrank or prefix diverged, ABORT (leave backup in place).
    Returns (ok, message).
    """
    shutil.copy2(live, backup)
    with open(live, "rb") as f:
        current = f.read()
    if len(current) < len(snapshot):
        return False, "live shrank since snapshot (len %d < %d)" % (len(current), len(snapshot))
    if current[: len(snapshot)] != snapshot:
        return False, "live prefix diverged from snapshot"
    if len(current) > len(snapshot):
        rotated = rotated + current[len(snapshot):]
    tmp = live + ".rotating-tmp"
    with open(tmp, "wb") as f:
        f.write(rotated)
    os.replace(tmp, live)
    return True, "ok"


def write_archive(state_dir, entry, today_str):
    """Append an archived section verbatim to its cold archive file (idempotent)."""
    arch_rel = entry["archive_file"]
    arch_path = os.path.join(state_dir, arch_rel)
    os.makedirs(os.path.dirname(arch_path), exist_ok=True)
    yyyy, mm = entry["date"].split("-")[:2]
    header = "# Archived session notes %s-%s\n" % (yyyy, mm)
    block = entry["raw"]
    if os.path.exists(arch_path):
        existing = open(arch_path, encoding="utf-8").read()
        if block in existing:
            return  # already archived (idempotent re-run)
        with open(arch_path, "a", encoding="utf-8") as f:
            f.write("\n" + block)
    else:
        with open(arch_path, "w", encoding="utf-8") as f:
            f.write(header + "\n" + block)


def write_index(state_dir, plan, today_str):
    """Regenerate state/notes/INDEX.md — one line per archived section."""
    notes_dir = os.path.join(state_dir, "notes")
    os.makedirs(notes_dir, exist_ok=True)
    lines = ["# Cold notes index (generated %s)" % today_str, ""]
    for e in plan:
        if e.get("over_budget"):
            continue
        if e["action"] == "ARCHIVE":
            lines.append("%s -> %s" % (e["title"], e["archive_file"]))
    with open(os.path.join(notes_dir, "INDEX.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def run_rotation(live, state_dir, today_str, dry_run=True):
    """Execute (or preview) a rotation. Returns the plan."""
    snapshot = open(live, "rb").read()
    text = snapshot.decode("utf-8")
    header, sections = parse_document(text)
    plan = build_plan(sections, today_str)

    before = len(snapshot)
    after = len(build_rotated(header, plan, today_str))

    print("== session-notes rotation plan ==")
    print("live: %s" % live)
    print("before: %d bytes | after: %d bytes | budget: %d" % (before, after, MAX_HOT_BYTES))
    archived = [e for e in plan if e.get("action") == "ARCHIVE"]
    kept = [e for e in plan if e.get("action") == "KEEP"]
    print("sections: %d total | %d ARCHIVE | %d KEEP" % (len(plan), len(archived), len(kept)))
    print("")
    for e in plan:
        if e.get("over_budget"):
            print("OVER-BUDGET: markers alone exceed %d bytes (%d) — NOT archiving markers" % (MAX_HOT_BYTES, e["size"]))
            continue
        if e["action"] == "ARCHIVE":
            print("ARCHIVE -> %s | %s | %d bytes | %s" % (e["archive_file"], e["title"], e["size"], e["reason"]))
        else:
            print("KEEP(%s) | %s | %d bytes" % (e["reason"], e["title"], e["size"]))

    if dry_run:
        print("\n[dry-run] no writes performed.")
        return plan

    # 1) write cold archive files first (zero-data-loss: content safely stored)
    for e in archived:
        write_archive(state_dir, e, today_str)

    # 2) atomic replace (backup + re-stat + tail-merge + swap)
    backup = live + ".bak-" + str(int(time.time()))
    rotated = build_rotated(header, plan, today_str)
    ok, msg = atomic_replace(live, snapshot, rotated, backup)
    if not ok:
        print("\nABORT: %s — backup left at %s, live untouched." % (msg, backup))
        return plan

    # 3) regenerate INDEX
    write_index(state_dir, plan, today_str)

    print("\n[apply] done. backup: %s" % backup)
    print("[apply] archive files written: %d" % len(archived))
    print("[apply] INDEX regenerated at %s/notes/INDEX.md" % state_dir)
    return plan


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Rotate session-notes.md so the hot file stays <=90KB with zero data loss."
    )
    ap.add_argument("--apply", action="store_true", help="execute the rotation (default is dry-run)")
    ap.add_argument("--live", default=DEFAULT_LIVE, help="path to the hot session-notes.md")
    ap.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="state directory (holds session-notes-archive/ and notes/)")
    ap.add_argument("--today", default=datetime.date.today().isoformat(), help="reference date YYYY-MM-DD (default: today)")
    args = ap.parse_args(argv)

    if not os.path.exists(args.live):
        print("ERROR: live file not found: %s" % args.live, file=sys.stderr)
        return 2

    run_rotation(args.live, args.state_dir, args.today, dry_run=not args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
