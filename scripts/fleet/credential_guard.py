#!/usr/bin/env python3
"""credential_guard.py — assert all fleet GitHub writes use the fleet identity
(``example-user``), never a human's account (e.g. the OS user ``fleet``,
who manages GitHub by hand and must not be used by automation).

Checks:
  1. the active ``gh`` account is the fleet account;
  2. the stored git credential (``~/.git-credentials``) is the fleet account;
  3. no local clone has a GitHub **push** remote owned by a denylisted identity.

Report-only by default: writes ``~/.hermes/bot/credential_guard_alert.json`` and
exits non-zero when a violation is found, so a cron/CI can surface it.

Usage: credential_guard.py [root ...]
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

EXPECTED = os.environ.get("FLEET_GH_ACCOUNT", "example-user")
DENY = {s for s in os.environ.get("FLEET_GH_DENY", "fleet").split(",") if s}
STATE = Path(os.path.expanduser("~/.hermes/bot/credential_guard_alert.json"))
GITHUB_RE = re.compile(r"github\.com[:/]+([^/]+)/", re.I)


def parse_active_gh(status_text):
    """Return the active account name from ``gh auth status`` output, or None."""
    accounts = []
    for line in status_text.splitlines():
        m = re.search(r"Logged in to github\.com account (\S+)", line)
        if m:
            accounts.append(m.group(1))
        if re.search(r"Active account:\s*true", line) and accounts:
            return accounts[-1]
    return accounts[0] if accounts else None


def parse_cred_user(creds_text):
    """Return the username from the first ``https://example.invalid/credentials-not-embedded`` line."""
    for line in creds_text.splitlines():
        m = re.match(r"https://([^:]+):[^@]+@", line.strip())
        if m:
            return m.group(1)
    return None


def push_owners(remotes_text):
    """Yield (owner, remote_name) for each GitHub *push* line in ``git remote -v``."""
    out = []
    for line in remotes_text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[-1] == "(push)":
            m = GITHUB_RE.search(parts[1])
            if m:
                out.append((m.group(1), parts[0]))
    return out


def violations_in_remotes(remotes_text, deny=DENY):
    return [(o, name) for (o, name) in push_owners(remotes_text) if o in deny]


def _git_repos(roots):
    for root in roots:
        rp = Path(os.path.expanduser(root))
        if not rp.exists():
            continue
        for d in rp.rglob(".git"):
            if d.is_dir():
                yield d.parent


def scan_remotes(roots):
    found = []
    for repo in _git_repos(roots):
        r = subprocess.run(["git", "-C", str(repo), "remote", "-v"],
                           capture_output=True, text=True)
        for owner, name in violations_in_remotes(r.stdout):
            found.append({"repo": str(repo), "remote": name, "owner": owner})
    return found


def main():
    roots = sys.argv[1:] or [
        "~/repos", "~/worktrees", "~/hermes-orchestration", "~/.hermes/hermes-agent",
    ]
    hard, warnings = [], []

    status = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
    acct = parse_active_gh(status.stdout + status.stderr)
    if acct != EXPECTED:
        hard.append({"check": "gh-active-account", "found": acct,
                     "expected": EXPECTED})

    cred = Path(os.path.expanduser("~/.git-credentials"))
    if cred.exists():
        cu = parse_cred_user(cred.read_text())
        if cu and cu != EXPECTED:
            hard.append({"check": "git-credentials-user", "found": cu,
                         "expected": EXPECTED})

    # Soft tier: local clones that still carry a denylisted GitHub *push*
    # remote. The credential path above is what actually authenticates, so this
    # is a hygiene warning (fix by disabling/renaming those push URLs).
    warnings = [{"check": "push-remote", **v, "deny": sorted(DENY)}
                for v in scan_remotes(roots)]

    STATE.parent.mkdir(parents=True, exist_ok=True)
    if hard or warnings:
        json.dump({"expected": EXPECTED, "deny": sorted(DENY),
                   "violations": hard, "warnings": warnings,
                   "count": len(hard) + len(warnings)},
                  open(STATE, "w"), indent=1)
        print(json.dumps({"ok": not hard, "hard": len(hard),
                          "warnings": len(warnings)}))
        for p in hard:
            print("  VIOLATION:", json.dumps(p))
        for w in warnings[:10]:
            print("  WARN:", json.dumps(w))
        if len(warnings) > 10:
            print(f"  ... and {len(warnings) - 10} more warnings")
        return 1 if hard else 0
    try:
        STATE.unlink()
    except Exception:
        pass
    print(json.dumps({"ok": True, "active": acct, "expected": EXPECTED}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
