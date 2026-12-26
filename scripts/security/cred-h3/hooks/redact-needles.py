#!/usr/bin/env python3
"""redact-needles.py — redact credential material from a text stream.

Part of CRED-H3/H7 (card t_a21f7693).  The nightly scanner's PASS 1 (class-pattern
grep) used to paste its raw matching lines into the report, which reproduces the
very values the rotation retired — the report lands on disk, in the cron log and
in a Signal notification.  This filter is the presentation layer that fixes that.

Two layers, applied in this order:

  1. EXACT literals from the needle table (~/.git-hooks/cred-needles.txt),
     matched with their rule id:
         <redacted rule=<id> len=<n> sha256/12=<hex12>>
  2. CLASS shapes that are NOT in the table — other repos' fixtures, doc
     placeholders, third-party keys.  Those used to pass through untouched
     because layer 1 only knows the 30 retired literals; a live scan on
     2026-09-18 still pasted `"nsec_hex": "0000…0001"`, `Bearer sk-xxxx…` and
     `npub_to_x_only("nsec1vrk…")` verbatim into the report.  Now:
         <redacted class=<name> len=<n> sha256/12=<hex12>>

sha256/12 = sha256(<literal> + "\\n")[:12].  The gate hashes `awk print` output,
which carries a trailing newline, so fingerprints stay comparable between
cred_gate.sh and this filter.

Usage:
    redact-needles.py <needle-table> [<file>]        # no file => stdin

Fail-closed: exit 3 and print nothing if the needle table is missing, unreadable
or empty.  Callers must then fall back to printing `file:line` with the matched
text dropped entirely — never the raw line.

Env:
    REDACT_CLASSES=0   disable layer 2 (tests only; never in the nightly path)
"""

import hashlib
import os
import re
import sys

# --------------------------------------------------------------------------- #
# layer 2 — class shapes (mirrors the scanner's PATTERNS + cred_gate.sh's
# detectors, so anything the report can carry is also maskable)
# --------------------------------------------------------------------------- #
# (name, compiled pattern, group-to-mask: None = whole match)
CLASS_RULES = (
    ("nsec1", re.compile(r"nsec1[a-z0-9]{20,}"), None),
    ("apikey_sk", re.compile(r"sk-(?:or-v1-)?[A-Za-z0-9-]{10,}"), None),
    ("github_token", re.compile(r"ghp_[A-Za-z0-9]{30,}"), None),
    ("ntfy_token", re.compile(r"syt\.[A-Za-z0-9_-]{10,}"), None),
    ("cloudflare_pair", re.compile(r"[0-9a-f]{32}\.[A-Za-z0-9]{8,}"), None),
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY"), None),
    # keyword-anchored 64-hex (§22.5): mask the hex, keep the keyword readable
    ("hex_after_keyword", re.compile(
        r"(?i)(?:nsec[_ -]?hex|private[_ -]?key|mnemonic|secret[_ -]?key)"
        r"[^\n:=\x60]{0,15}?[:=]\s*[\x22\x27\x60 ]?([0-9a-f]{64})\b"), 1),
)


def fingerprint(value):
    """sha256(value + newline)[:12] — the convention cred_gate.sh uses."""
    return hashlib.sha256((value + "\n").encode()).hexdigest()[:12]


def load_rules(path):
    rules = []
    with open(path, "r", errors="replace") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if "\t" not in line:
                continue
            rid, val = line.split("\t", 1)
            if rid and val:
                rules.append((rid, val))
    if not rules:
        sys.exit(3)
    # Longest first: a shorter literal that is a prefix/substring of a longer one
    # must not consume the longer one's text.
    rules.sort(key=lambda r: len(r[1]), reverse=True)
    return rules


def redact_classes(text):
    """Mask every class-shaped credential in `text` (layer 2)."""
    for name, pat, group in CLASS_RULES:
        if group is None:
            text = pat.sub(
                lambda m, _n=name: "<redacted class=%s len=%d sha256/12=%s>"
                % (_n, len(m.group(0)), fingerprint(m.group(0))),
                text)
        else:
            def _sub(m, _n=name, _g=group):
                target = m.group(_g)
                return m.group(0).replace(
                    target,
                    "<redacted class=%s len=%d sha256/12=%s>"
                    % (_n, len(target), fingerprint(target)),
                    1)
            text = pat.sub(_sub, text)
    return text


def redact_line(line, rules, classes=True):
    out = line.rstrip("\n")
    for rid, val in rules:
        if val in out:
            out = out.replace(
                val, "<redacted rule=%s len=%d sha256/12=%s>"
                % (rid, len(val), fingerprint(val)))
    if classes:
        out = redact_classes(out)
    return out


def main(argv):
    if len(argv) < 2:
        sys.stderr.write("usage: redact-needles.py <needle-table> [<file>]\n")
        return 3
    rules = load_rules(argv[1])
    classes = os.environ.get("REDACT_CLASSES", "1") != "0"
    if len(argv) > 2:
        src = open(argv[2], "r", errors="replace")
        close = True
    else:
        src = sys.stdin
        close = False
    try:
        for line in src:
            sys.stdout.write(redact_line(line, rules, classes) + "\n")
    finally:
        if close:
            src.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
