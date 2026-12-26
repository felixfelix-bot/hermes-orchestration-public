#!/usr/bin/env python3
"""decompose_guard.py — gate kanban auto-decompose on capacity + daily caps.

The gateway auto-decomposer fans triage cards into sub-cards every tick. On
2026-09-15/16 that produced ~1000 idle cards because it ran while the
dispatcher had zero workers (nothing could drain the queue). This guard
re-enables `kanban.auto_decompose` ONLY when the fleet is actually executing
work and no board has exceeded its daily decomposition cap; otherwise it
disables it.

Idempotent, stdlib-only (cron/Ansible safe). Run every ~10 min.

Env:
  DECOMPOSE_GUARD_HEALTH_S       health window (default 900)
  DECOMPOSE_GUARD_MAX_PER_BOARD  per-board 24h cap (default 10)
"""
from __future__ import annotations

import glob
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
CONFIGS = [HERMES / "config.yaml", HERMES / "profiles" / "manager" / "config.yaml"]
BOARDS = HERMES / "kanban" / "boards"
HEALTH_WINDOW_S = int(os.environ.get("DECOMPOSE_GUARD_HEALTH_S", "900"))
MAX_PER_BOARD_24H = int(os.environ.get("DECOMPOSE_GUARD_MAX_PER_BOARD", "3"))
# 0 (or unset) disables failure-triggered decomposition; N enables it (a card
# must have failed >= N times before fan-out is even considered).
FAIL_TRIGGER = int(os.environ.get("DECOMPOSE_GUARD_FAIL_TRIGGER", "0"))
# Churn guard: if a board's auto-decomposer output is mostly archived (not done),
# decomposition isn't adding value there — keep it disabled for that board.
ARCHIVE_WINDOW_S = int(os.environ.get(
    "DECOMPOSE_GUARD_ARCHIVE_WINDOW_S", str(7 * 86400)))
MAX_ARCHIVE_FRACTION = float(os.environ.get(
    "DECOMPOSE_GUARD_MAX_ARCHIVE_FRACTION", "0.6"))
CHURN_MIN_SAMPLE = int(os.environ.get("DECOMPOSE_GUARD_CHURN_MIN", "5"))
MAX_PER_FLEET_24H = int(os.environ.get("DECOMPOSE_GUARD_MAX_PER_FLEET", "20"))
# Opt-in / value gate, mirrored to the eligibility pre-gate (see
# decompose_eligibility.should_decompose).
OPT_IN_ONLY = os.environ.get("DECOMPOSE_GUARD_OPT_IN_ONLY", "1") \
    not in ("0", "false", "False", "")
OPT_IN_CREATED_BY = tuple(
    x.strip() for x in os.environ.get(
        "DECOMPOSE_GUARD_OPT_IN_CREATED_BY", "manager").split(",") if x.strip())
REQUIRE_MULTI = os.environ.get("DECOMPOSE_GUARD_REQUIRE_MULTI", "1") \
    not in ("0", "false", "False", "")
# Static decomposer policy keys the guard ensures exist under `kanban:` in every
# config (configctl has no provenance for them, so the guard is the single
# writer — same as it already is for `auto_decompose`).
POLICY_SCALARS = {
    "auto_decompose_opt_in_only": "true",
    "decompose_require_multi_deliverable": "true",
    "decompose_max_recon_children": "0",
}
POLICY_LISTS = {"decompose_opt_in_created_by": ["manager"]}
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import decompose_eligibility as _elig  # type: ignore
except Exception:  # pragma: no cover - degrade to "no free gate"
    _elig = None


def _has_table(c: sqlite3.Connection, name: str) -> bool:
    return c.execute(
        "select name from sqlite_master where type='table' and name=?", (name,)
    ).fetchone() is not None


def _recent_run() -> bool:
    """True if a task run started within the health window on any board."""
    now = time.time()
    for db in glob.glob(str(BOARDS / "*/kanban.db")):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            if not _has_table(c, "task_runs"):
                c.close()
                continue
            cols = [r[1] for r in c.execute("pragma table_info(task_runs)")]
            tcol = next((x for x in ("started_at", "created_at", "ts") if x in cols), None)
            if not tcol:
                c.close()
                continue
            n = c.execute(
                f"select count(*) from task_runs where {tcol} > ?", (now - HEALTH_WINDOW_S,)
            ).fetchone()[0]
            c.close()
            if n > 0:
                return True
        except Exception:
            continue
    return False


def _dec_24h() -> dict:
    """auto-decomposer creations per board in the last 24h."""
    out: dict = {}
    now = time.time()
    for db in glob.glob(str(BOARDS / "*/kanban.db")):
        b = os.path.basename(os.path.dirname(db))
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            if not _has_table(c, "tasks"):
                c.close()
                continue
            n = c.execute(
                "select count(*) from tasks where created_by='auto-decomposer' "
                "and created_at > ?", (now - 86400,)
            ).fetchone()[0]
            c.close()
            out[b] = n
        except Exception:
            pass
    return out


def _churn() -> dict:
    """Per-board auto-decomposer terminal outcomes in the archive window.

    Returns ``{board: (done, archived)}`` counting cards whose terminal
    timestamp (``completed_at`` when present, else ``created_at``) is in-window.
    """
    out: dict = {}
    start = time.time() - ARCHIVE_WINDOW_S
    for db in glob.glob(str(BOARDS / "*/kanban.db")):
        b = os.path.basename(os.path.dirname(db))
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            if not _has_table(c, "tasks"):
                c.close()
                continue
            cols = {r[1] for r in c.execute("pragma table_info(tasks)")}
            tcol = "completed_at" if "completed_at" in cols else "created_at"
            done = c.execute(
                "select count(*) from tasks where created_by='auto-decomposer' "
                f"and status='done' and coalesce({tcol}, created_at) > ?",
                (start,)).fetchone()[0]
            arch = c.execute(
                "select count(*) from tasks where created_by='auto-decomposer' "
                f"and status='archived' and coalesce({tcol}, created_at) > ?",
                (start,)).fetchone()[0]
            c.close()
            if done or arch:
                out[b] = (int(done), int(arch))
        except Exception:
            pass
    return out


def _over_churn(churn: dict) -> dict:
    """Boards whose archived fraction exceeds the cap (with enough samples)."""
    over: dict = {}
    for b, (done, arch) in churn.items():
        tot = done + arch
        if tot >= CHURN_MIN_SAMPLE and (arch / tot) > MAX_ARCHIVE_FRACTION:
            over[b] = round(arch / tot, 2)
    return over


def _set_configs(enabled: bool) -> int:
    """Flip kanban.auto_decompose in every config. Returns files changed."""
    want = f"auto_decompose: {'true' if enabled else 'false'}"
    changed = 0
    for f in CONFIGS:
        try:
            s = f.read_text()
            new = re.sub(r"(?m)^(\s*)auto_decompose:\s*(true|false)",
                         lambda m: f"{m.group(1)}{want}", s)
            if new != s:
                f.write_text(new)
                changed += 1
        except Exception:
            pass
    return changed


def _ensure_policy_keys() -> int:
    """Ensure the static decomposer policy keys exist under `kanban:`.

    Idempotent textual insert after ``auto_decompose:`` in every config. Returns
    the number of files changed. The guard is the writer for these keys because
    configctl has no desired-state provenance for them.
    """
    changed = 0
    for f in CONFIGS:
        try:
            s = f.read_text()
            add = []
            for k, v in POLICY_SCALARS.items():
                if re.search(rf"(?m)^\s*{re.escape(k)}:", s):
                    continue
                add.append(f"  {k}: {v}")
            for k, vs in POLICY_LISTS.items():
                if re.search(rf"(?m)^\s*{re.escape(k)}:", s):
                    continue
                add.append(f"  {k}:")
                add.extend(f"    - {x}" for x in vs)
            if not add:
                continue
            m = re.search(r"(?m)^  auto_decompose:.*\n", s)
            if not m:
                continue
            f.write_text(s[:m.end()] + "\n".join(add) + "\n" + s[m.end():])
            changed += 1
        except Exception:
            pass
    return changed


def _alert_transition(enable: bool, healthy: bool, over: dict,
                      eligible_n=None, reasons=None) -> None:
    """Alert the operator only when the guard's decision flips (edge-triggered).

    A */10 status line in a local log is fine; the operator only cares when
    auto-decompose is turned on/off. Degrades silently if helpers are absent.
    """
    try:
        from edge_trigger import changed
        if not changed("decompose-guard", bool(enable), cooldown_s=300):
            return
    except Exception:
        return
    extra = "" if eligible_n is None else f", eligible_triage={eligible_n}"
    if reasons:
        top = ", ".join(f"{k}={v}" for k, v in sorted(
            reasons.items(), key=lambda kv: -kv[1])[:3])
        extra += f", reasons[{top}]"
    try:
        from operator_alert import post_alert
        post_alert(
            f"auto-decompose -> {'ENABLED' if enable else 'DISABLED'} "
            f"(healthy={healthy}, boards_over_cap={over}{extra})",
            topic="decompose-guard", cooldown_s=300)
    except Exception:
        pass


def _eligibility():
    """Free pre-gate: (eligible_ids, reasons) or (None, None) if unavailable."""
    if _elig is None:
        return None, None
    try:
        eligible, reasons, _skipped = _elig.triage_eligibility(
            BOARDS, fail_trigger=(FAIL_TRIGGER or None),
            opt_in_only=OPT_IN_ONLY, opt_in_created_by=OPT_IN_CREATED_BY,
            require_multi_deliverable=REQUIRE_MULTI)
        return eligible, reasons
    except Exception:
        return None, None


def main() -> int:
    dec = _dec_24h()
    fleet_24h = sum(dec.values())
    over_cap = {b: n for b, n in dec.items() if n >= MAX_PER_BOARD_24H}
    over_churn = _over_churn(_churn())
    over = dict(over_cap)
    over.update({f"churn:{b}": f for b, f in over_churn.items()})
    fleet_over = fleet_24h >= MAX_PER_FLEET_24H
    blocked = bool(over) or fleet_over
    healthy = _recent_run()
    eligible, reasons = _eligibility()
    eligible_n = None if eligible is None else len(eligible)
    if eligible is None:
        # Pre-gate unavailable: preserve prior behaviour (fail-open).
        enable = healthy and not blocked
    else:
        # Only worth spending decomposer LLM calls when there is eligible work.
        enable = healthy and not blocked and bool(eligible)
    policy_changed = _ensure_policy_keys()
    changed = _set_configs(enable)
    _alert_transition(enable, healthy, over, eligible_n, reasons)
    print(f"decompose_guard: healthy={healthy} over_cap={over_cap} "
          f"fleet_24h={fleet_24h} over_churn={over_churn} "
          f"eligible={eligible_n} "
          f"-> auto_decompose={'true' if enable else 'false'} "
          f"(configs_changed={changed}, policy_changed={policy_changed})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
