#!/usr/bin/env python3
"""mask-cred-literals.py — find / mask retired credential literals in plain files.

Never prints a literal: reports "id=<rule> line=<n> col=<c> len=<n>".

usage:
  mask-cred-literals.py check  FILE...        # report only, exit 1 if any hit
  mask-cred-literals.py mask   FILE...        # rewrite hits as <RETIRED-CREDENTIAL-WITHHELD>,
                                              # leaving FILE.bak-YYYYmmdd behind
"""
import datetime
import shutil
import sys

TBL = "/home/fleet/.git-hooks/cred-needles.txt"
MASK = "<RETIRED-CREDENTIAL-WITHHELD>"


def needles():
    out = []
    with open(TBL) as fh:
        for line in fh:
            if line.startswith("#") or not line.strip():
                continue
            rid, val = line.rstrip("\n").split("\t", 1)
            if val:
                out.append((rid, val))
    # longest first so overlapping needles are masked whole
    return sorted(out, key=lambda p: -len(p[1]))


def scan(text, tabs):
    hits = []
    for rid, val in tabs:
        start = 0
        while True:
            i = text.find(val, start)
            if i < 0:
                break
            line = text.count("\n", 0, i) + 1
            col = i - (text.rfind("\n", 0, i) + 1) + 1
            hits.append((rid, line, col, len(val)))
            start = i + len(val)
    return hits


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    tabs = needles()
    total = 0
    for path in sys.argv[2:]:
        try:
            with open(path, "r", encoding="utf-8", errors="surrogateescape") as fh:
                text = fh.read()
        except OSError as exc:
            print(f"{path}: unreadable ({exc})")
            continue
        hits = scan(text, tabs)
        total += len(hits)
        ids = sorted({h[0] for h in hits})
        print(f"{path}: {len(hits)} hit(s) ids={ids if ids else '-'}")
        for rid, line, col, ln in hits:
            print(f"    id={rid} line={line} col={col} len={ln}")
        if mode == "mask" and hits:
            new = text
            for rid, val in tabs:
                new = new.replace(val, MASK)
            stamp = datetime.date.today().strftime("%Y%m%d")
            shutil.copy2(path, f"{path}.bak-{stamp}")
            with open(path, "w", encoding="utf-8", errors="surrogateescape") as fh:
                fh.write(new)
            after = scan(new, tabs)
            print(f"    masked -> {len(after)} hit(s) remain; backup {path}.bak-{stamp}")
    print(f"== total literals found: {total}")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
