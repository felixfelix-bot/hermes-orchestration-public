#!/usr/bin/env python3
"""Guard: the deploy stampede cannot be reintroduced (pr/converge-stampede-guard).

`scripts/deploy.sh` now enqueues to the single-owner converge queue whenever the
deploy lock is held, and skips a run when origin/master is unchanged since the
last successful apply (idempotence stamp). Two things would reopen the stampede:

  * a role/script invoking deploy.sh with ``--direct`` (run-anyway; bypass the
    queue), or
  * a role/script setting ``CONVERGE_OWNER=1`` outside the drain (pretending to
    be the single owner).

This test fails if either reappears, and canaries the deploy.sh queue path so the
guard (and the protection) cannot be silently deleted.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = (ROOT / "roles", ROOT / "scripts")
ALLOW = {
    ROOT / "scripts" / "deploy.sh",                     # defines the flag + env
    ROOT / "scripts" / "fleet" / "converge_drain.sh",   # the one real owner
}
SKIP_SUFFIX = {".md", ".json", ".txt", ".rst"}

# ``--direct`` as a whole token (never ``--directory``); ``CONVERGE_OWNER=1``.
DIRECT_RE = re.compile(r"--direct(?![-\w])")
OWNER_RE = re.compile(r"CONVERGE_OWNER\s*=\s*1\b")


def _iter_scan_files():
    for base in SCAN_DIRS:
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if not p.is_file() or p in ALLOW:
                continue
            if p.suffix in SKIP_SUFFIX:
                continue
            if any(part in ("__pycache__", ".git") or part.startswith("test_")
                   for part in p.parts):
                continue
            yield p


def test_no_direct_or_owner_bypass_in_roles_or_scripts():
    offenders = []
    for p in _iter_scan_files():
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if DIRECT_RE.search(line):
                offenders.append(f"{p.relative_to(ROOT)}:{i}: deploy --direct bypass: {line.strip()[:90]}")
            if OWNER_RE.search(line):
                offenders.append(f"{p.relative_to(ROOT)}:{i}: CONVERGE_OWNER=1 outside the drain: {line.strip()[:90]}")
    assert not offenders, (
        "deploy-queue bypass reintroduced (use converge_request.sh / let "
        "deploy.sh enqueue; only converge_drain.sh is the owner):\n"
        + "\n".join(offenders)
    )


def test_deploy_sh_still_queue_aware():
    d = (ROOT / "scripts" / "deploy.sh").read_text()
    for marker in ("enqueue_and_wait", "CONVERGE_OWNER", "converge_request",
                   "no-op:", "CONVERGE_STAMP_DIR"):
        assert marker in d, f"scripts/deploy.sh lost its queue/stamp path ({marker!r})"


def test_converge_owner_path_exists_in_drain():
    drain = (ROOT / "scripts" / "fleet" / "converge_drain.sh").read_text()
    assert "CONVERGE_OWNER=1" in drain, "converge_drain.sh must run deploy.sh as the owner"
