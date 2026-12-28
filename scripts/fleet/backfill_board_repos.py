#!/usr/bin/env python3
"""backfill_board_repos.py — declare ``repo`` in each board's ``board.json``.

Why: ``fleet_scheduler._repo_for_board`` resolves a board to the repo its tasks
require. Boards without a declared repo fall back to their slug, which (for
non-repo lane boards) tags tasks ``repo:<slug>`` that no node can satisfy ->
``unfit: missing repo:<slug>`` -> cards strand in ``ready``.

Policy (option A): auto-apply only on an **unambiguous single known-repo
match**; everything ambiguous goes to a low-confidence report for operator
review (never guessed).

Evidence, strongest first:
  1. ``public_boards.json`` entry ``repo`` URL basename
  2. ``board.json.default_workdir`` basename
  3. any ``repo`` path recorded in ``public_boards.json.evidence``
  4. the slug itself, when it IS a known repo

Known repos = dirs under ``~/repos`` + ``fleet_fit.json.repos`` + public repo
basenames. A candidate is kept only if it is a known repo.

Usage:
  backfill_board_repos.py [--apply] [--only b1,b2] [--report PATH] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
BOARDS_ROOT = HERMES / "kanban" / "boards"
REPOS_DIR = Path.home() / "repos"
PUBLIC = BOT / "public_boards.json"
FIT = BOT / "fleet_fit.json"
DEFAULT_REPORT = Path.home() / "reports" / f"board-repo-backfill-{time.strftime('%Y%m%d-%H%M%S')}.md"

# Authoritative overrides for boards that are not themselves repos, where the
# evidence heuristics are noisy/ambiguous. ``plebeian*`` are pinned by
# test_review_lane_dispatch.py; the rest were confirmed against ~/repos on
# 2026-09-17 (e80-bench->balloon-e80bench, meshcore->meshcore-fork-fix,
# nostrhackday->nostrhackday-site, wingmen->wingmen-ops; admin/infrastructure/
# multi-tenant/router-maintenance are fleet-ops work in hermes-orchestration).
OVERRIDES: dict[str, str] = {
    "plebeian": "market",
    "plebeian-pr-reviews": "market",
    "plebeian-my-prs": "market",
    "plebeian-market-e2e-infra": "market",
    "e80-bench": "balloon-e80bench",
    "nostrhackday": "nostrhackday-site",
    "wingmen": "wingmen-ops",
    "meshcore": "meshcore-fork-fix",
    "admin": "hermes-orchestration",
    "infrastructure": "hermes-orchestration",
    "multi-tenant": "hermes-orchestration",
    "router-maintenance": "hermes-orchestration",
}


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return d


def known_repos() -> set[str]:
    known: set[str] = set()
    try:
        for c in REPOS_DIR.iterdir():
            if c.is_dir():
                known.add(c.name)
    except OSError:
        pass
    fit = _load(FIT, {}) or {}
    for r in fit.get("repos", []) or []:
        if r:
            known.add(str(r).rstrip("/").split("/")[-1])
    pub = _load(PUBLIC, {}) or {}
    for entry in (pub.values() if isinstance(pub, dict) else []):
        url = (entry or {}).get("repo") if isinstance(entry, dict) else None
        if url:
            known.add(str(url).rstrip("/").split("/")[-1].removesuffix(".git"))
    return known


def _base(name: str) -> str:
    return (name or "").rstrip("/").split("/")[-1].removesuffix(".git")


def candidates(board: str, cfg: dict, pub: dict, known: set[str]) -> list[str]:
    """Return candidates from the highest-priority non-empty tier.

    Tiers (strongest first): default_workdir basename -> public_boards evidence
    -> the slug itself. A public-evidence candidate is noisy (an ``e80-bench``
    card's worktree can point at balloon-fresh), so slug/default_workdir win.
    """
    def keep(names) -> list[str]:
        out: list[str] = []
        for n in names:
            b = _base(n)
            if b and b in known and b not in out:
                out.append(b)
        return out

    tier1 = keep([cfg.get("default_workdir") or ""])
    if tier1:
        return tier1
    ev: list[str] = []
    pentry = pub.get(board) if isinstance(pub, dict) else None
    if isinstance(pentry, dict):
        ev.append(pentry.get("repo") or "")
        for e in pentry.get("evidence", []) or []:
            ev.append(str(e).split(":", 1)[0])
    tier2 = keep(ev)
    if tier2:
        return tier2
    return keep([board])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--report", default=str(DEFAULT_REPORT))
    args = ap.parse_args()

    known = known_repos()
    pub = _load(PUBLIC, {}) or {}
    only = {b.strip() for b in args.only.split(",") if b.strip()}

    applied, low = [], []
    for bj in sorted(BOARDS_ROOT.glob("*/board.json")):
        board = bj.parent.name
        if only and board not in only:
            continue
        cfg = _load(bj, {}) or {}
        if str(cfg.get("repo") or "").strip():
            continue  # already declared
        if board in OVERRIDES:
            cands = [OVERRIDES[board]]
        else:
            cands = candidates(board, cfg, pub, known)
        if len(cands) == 1:
            cfg["repo"] = cands[0]
            applied.append((board, cands[0]))
            if args.apply:
                bj.write_text(json.dumps(cfg, indent=2) + "\n")
        else:
            low.append((board, cands))

    rpt = Path(args.report)
    rpt.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Board→repo backfill {'(APPLIED)' if args.apply else '(dry-run)'}",
        f"_generated {time.strftime('%Y-%m-%dT%H:%M:%S%z')}_",
        "",
        f"- known repos: {len(known)}",
        f"- auto-applied (single unambiguous match): {len(applied)}",
        f"- low-confidence (needs operator review): {len(low)}",
        "",
        "## Auto-applied",
        *[f"- `{b}` → `{r}`" for b, r in applied],
        "",
        "## Low-confidence (no write; candidates listed)",
        *[f"- `{b}`: candidates={c or '[]'}" for b, c in low],
    ]
    rpt.write_text("\n".join(lines) + "\n")
    print(f"applied={len(applied)} low={len(low)} report={rpt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
