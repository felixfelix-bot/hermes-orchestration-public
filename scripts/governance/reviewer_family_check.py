#!/usr/bin/env python3
"""reviewer_family_check.py — D-115/D-128 model-family drift check.

The requirement is that a task's **chosen** reviewer differs in family from its
author. So the pool is healthy when:
  * every reviewer profile is pinned to a known family;
  * reviewers collectively cover >= 2 families;
  * for each author family there exists at least one reviewer of a different family.

A reviewer merely *sharing* a family with some author is fine (as long as a
cross-family alternative exists for that author). Exit 0 = healthy, 1 = drift.

Usage: reviewer_family_check.py [--json] [--authors a,b]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
PROFILES = HERMES / "profiles"
POOL = HERMES / "bot" / "reviewer_pool.json"
POLICY_NAME = "delegation_policy.json"
#: Evidence window: rows newer than the profile config's mtime (capped here) must
#: agree with the configured delegation lane. A 7-day cap keeps a stale DB from
#: haunting a profile whose config was written long ago.
DELEGATION_WINDOW_CAP_H = 24 * 7
DELEGATION_MIN_ROWS = 2


def _hermes_root() -> Path:
    """Hermes data root, tolerating HERMES_HOME pointing at a profile.

    Cron runs this script with HERMES_HOME=<profile dir> (see role 15's
    script_wrapper), where ``HERMES/profiles`` would resolve to
    ``<profile>/profiles`` — the 'check never fires' layout bug that already bit
    reviewer_assign._asset (t_7e34bae1). gate_engine solves it the same way.
    """
    env = os.environ.get("HERMES_HOME")
    if env:
        p = Path(env).expanduser()
        if "profiles" in p.parts:
            i = p.parts.index("profiles")
            return Path(*p.parts[:i]) if i else Path(os.sep)
        return p
    return HERMES


def _first_existing(*cands: Path) -> Path | None:
    for c in cands:
        try:
            if Path(c).is_file():
                return Path(c)
        except OSError:
            continue
    return None


def _asset(name: str) -> Path | None:
    """Deployed-or-repo location of a fleet asset (mirrors reviewer_assign._asset)."""
    root = _hermes_root()
    cands = [HERMES / "bot" / name, root / "bot" / name, HERE / name]
    for base in (HERE, *HERE.parents[:6]):
        cands.append(base / "state" / "fleet" / name)
    return _first_existing(*cands)


def _normalize_spec(spec: dict) -> dict:
    """Read the canonical delegation_policy.json shape into the family-guard view.

    The canonical policy (state/fleet/delegation_policy.json, post-2026-09-30
    collapse) stores the pin as ``primary`` with a ``fallback_providers`` chain.
    The family-guard historically consumed a separate delegation_family_policy.json
    with ``model`` / ``provider`` / ``base_url`` / ``fallback`` at the spec top.
    The canonical file is the single source of truth for BOTH appliers; this
    normalizer keeps the family guard working without duplicating the policy.
    """
    if "primary" not in spec:
        return spec
    primary = spec["primary"] or {}
    out = dict(spec)
    out["model"] = str(primary.get("model", "") or "")
    out["provider"] = str(primary.get("provider", "") or "")
    out["base_url"] = str(primary.get("base_url", "") or "")
    out["delegation_family"] = str(primary.get("family", "") or "")
    out["fallback"] = [
        {"model": str(f.get("model", "") or ""), "family": str(f.get("family", "") or "")}
        for f in (spec.get("fallback_providers") or [])
    ]
    return out


def load_delegation_policy(path: str | Path | None = None) -> dict:
    """The delegation-family policy ({} when absent — then this check is inert)."""
    p = Path(path) if path else _asset(POLICY_NAME)
    if not p or not Path(p).is_file():
        return {}
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return {}


def _profile_specs(policy: dict) -> dict[str, dict]:
    """Return a mapping of profile name -> normalized family-guard spec."""
    return {n: _normalize_spec(s) for n, s in (policy.get("profiles") or {}).items()}


def session_child_families(db: Path, since: float, gates: dict,
                           limit: int = 500) -> dict:
    """{family: [session ids]} for DELEGATED CHILD rows started at/after ``since``.

    A child is identified by ``model_config LIKE '%_delegate_from%'`` -- NOT by
    ``source='subagent'`` alone. Observed 2026-09-28: a delegated child spawned
    from a kanban-dispatched manager session was recorded with
    ``source='kanban'`` and the delegation lane's model in ``model`` (rather than
    ``source='subagent'``), so a source-only filter silently misses exactly the
    rows this guard exists to assert on. These rows are the only proof a
    delegation lane is in effect (config alone is not evidence).

    Rows with no recorded model land in the ``unknown`` bucket, which callers
    must treat as *not* cross-family evidence (a NULL model proves nothing).
    """
    out: dict[str, list[str]] = {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except Exception:
        return out
    try:
        rows = conn.execute(
            "SELECT id, model FROM sessions "
            "WHERE (source='subagent' OR model_config LIKE '%_delegate_from%') "
            "AND started_at >= ? ORDER BY started_at DESC LIMIT ?",
            (since, limit)).fetchall()
    except Exception:
        return out
    finally:
        conn.close()
    for sid, model in rows:
        out.setdefault(ge.family(model or "", gates), []).append(str(sid))
    return out


def evaluate_delegation(policy: dict, profiles_root: Path, gates: dict,
                        sessions: bool = True, now: float | None = None) -> dict:
    """Assert the delegation-family invariant for every IN-SCOPE profile.

    ``delegate_task`` children inherit the parent model unless ``delegation.model``
    pins a lane (tools/delegate_tool.py). So for a profile in the policy:
      * the *effective* delegation family (the pin, or — with no pin — the
        profile's own model, which children inherit) must differ from the
        profile's own family, else a delegated review can never satisfy
        D-128 §4 (this is the structural trap of kanban t_3a5dfa5b); and
      * live session rows newer than the config's mtime must agree: if every
        delegated child since the config was written still ran the profile's own
        family, the pin did not take effect.
    """
    now = time.time() if now is None else now
    problems: list[str] = []
    out: dict = {"profiles": {}, "problems": problems, "in_scope": sorted((policy.get("profiles") or {}))}
    for name, spec in _profile_specs(policy).items():
        cfg = Path(profiles_root) / name / "config.yaml"
        entry: dict = {"profile": name, "config": str(cfg)}
        if not cfg.is_file():
            # Reported, not fatal: role 15 installs this check fleet-wide and the
            # in-scope profile only exists on the host that runs it.
            entry["status"] = "missing_config"
            out["profiles"][name] = entry
            continue
        own_model = str(ge.parse_yaml_block(cfg.read_text(), "model").get("default", "") or "")
        pin = str(ge.parse_yaml_block(cfg.read_text(), "delegation").get("model", "") or "")
        own_fam = ge.family(own_model, gates)
        eff_model = pin or own_model
        eff_fam = ge.family(eff_model, gates)
        entry.update({"own_model": own_model, "own_family": own_fam, "delegation_model": pin,
                      "effective_model": eff_model, "effective_family": eff_fam,
                      "inherited": not pin})
        local: list[str] = []
        if eff_fam == own_fam:
            how = ("no delegation.model pin — children inherit the parent model" if not pin
                   else f"delegation.model={pin}")
            local.append(
                f"{name}: delegation lane family '{eff_fam}' == own family '{own_fam}' ({how}); "
                f"every delegate_task child runs in the author's family, so a delegated review "
                f"can never satisfy cold_cross_family_review (D-128 §4) — converge it with "
                f"scripts/fleet/delegation_family_apply.py --apply")
        want = str(spec.get("model", "") or "")
        if want and pin != want:
            declared = {want} | {str(f.get("model", "")) for f in (spec.get("fallback") or [])}
            same_family = ge.family(pin, gates) == (spec.get("delegation_family")
                                                    or ge.family(want, gates))
            if not (same_family and pin in declared):
                local.append(f"{name}: delegation.model is '{pin or '(none)'}', policy wants "
                             f"'{want}' (or a same-family sibling)")
        # Evidence from live rows (config alone is not proof).
        if sessions:
            since = max(0.0, cfg.stat().st_mtime, now - DELEGATION_WINDOW_CAP_H * 3600)
            try:
                fams = session_child_families(Path(profiles_root) / name / "state.db", since, gates)
            except Exception:
                fams = {}
            total = sum(len(v) for v in fams.values())
            cross = {f: ids for f, ids in fams.items() if f not in (own_fam, "unknown")}
            entry["session_rows_since_config"] = {
                "total": total, "by_family": {k: len(v) for k, v in fams.items()},
                "sample": {k: v[:3] for k, v in fams.items()},
                "cross_family_rows": sum(len(v) for v in cross.values())}
            # A row whose model is unknown is NOT cross-family evidence: one NULL
            # model used to flip the whole check green.
            if total >= DELEGATION_MIN_ROWS and not cross:
                local.append(
                    f"{name}: EVIDENCE {total}/{total} delegated children since the config was last "
                    f"written ran '{own_fam}' or an unknown model = no cross-family child "
                    f"(e.g. {', '.join(list(fams.values())[0][:3])}) — the pin is not in effect")
        entry["problems"] = local
        entry["status"] = "ok" if not local else "drift"
        out["profiles"][name] = entry
        problems.extend(local)
    return out

DEFAULT_REVIEWERS = ["worker-reviewer-glm", "worker-reviewer-kimi",
                     "worker-reviewer-qwen", "worker-inspector",
                     "worker-pr-reviewer", "worker-merger"]
DEFAULT_AUTHORS = ["worker-base", "worker-admin", "worker-node-b"]


def _reviewers() -> list[str]:
    try:
        cfg = json.loads(POOL.read_text())
        r = cfg.get("reviewers")
        if isinstance(r, list) and r:
            return [str(x) for x in r]
    except Exception:
        pass
    found = [p.name for p in PROFILES.glob("worker-reviewer-*") if p.is_dir()]
    for extra in ("worker-inspector", "worker-pr-reviewer", "worker-merger"):
        if (PROFILES / extra).is_dir():
            found.append(extra)
    return sorted(set(found)) or DEFAULT_REVIEWERS


def profile_family(profile: str, gates: dict) -> tuple[str, str]:
    model = ge.profile_model(profile)
    return model, (ge.family(model, gates) if model else "unknown")


def evaluate_pool(rev: dict[str, tuple[str, str]],
                  auth: dict[str, tuple[str, str]]) -> dict:
    """Pure: rev/auth map profile -> (model, family). Returns report+problems."""
    problems: list[str] = []
    rev_fams = set()
    for p, (model, fam) in rev.items():
        if not model:
            problems.append(f"{p}: not pinned (no model.default) — inherits global")
        elif fam == "unknown":
            problems.append(f"{p}: unknown family for model '{model}'")
        if fam != "unknown":
            rev_fams.add(fam)

    known_rev_fams = rev_fams - {"unknown"}
    if len(known_rev_fams) < 2:
        problems.append(f"reviewer pool covers <2 families: {sorted(known_rev_fams)}")

    auth_fams = {f for _, f in auth.values() if f != "unknown"}
    for af in sorted(auth_fams):
        if not any(rf != af for rf in known_rev_fams):
            problems.append(f"no cross-family reviewer for author family '{af}'")

    return {
        "reviewers": {p: {"model": m, "family": f} for p, (m, f) in rev.items()},
        "authors": {p: {"model": m, "family": f} for p, (m, f) in auth.items()},
        "reviewer_families": sorted(known_rev_fams),
        "author_families": sorted(auth_fams),
        "problems": problems,
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--authors", default="")
    ap.add_argument("--policy", default="", help="delegation-family policy (default: deployed/repo)")
    ap.add_argument("--no-sessions", action="store_true",
                    help="skip the live session-row assertion on delegated children")
    args = ap.parse_args(argv)
    gates = ge.load_gates()

    reviewers = _reviewers()
    authors = [a for a in (args.authors.split(",") if args.authors else DEFAULT_AUTHORS)
               if (PROFILES / a).is_dir()] or DEFAULT_AUTHORS
    rev = {p: profile_family(p, gates) for p in reviewers}
    auth = {p: profile_family(p, gates) for p in authors}

    report = evaluate_pool(rev, auth)
    # Delegation lanes: a profile whose delegated children run in its OWN family
    # can never produce a valid delegated cross-family review (t_3a5dfa5b).
    report["delegation"] = evaluate_delegation(
        load_delegation_policy(args.policy or None),
        _hermes_root() / "profiles", gates, sessions=not args.no_sessions)
    report["problems"] = list(report["problems"]) + report["delegation"]["problems"]

    if args.json:
        print(json.dumps(report, indent=1))
    elif report["problems"]:
        print("reviewer-family-check: DRIFT")
        for p in report["problems"]:
            print(f"  - {p}")
        print(f"  reviewers: {report['reviewers']}")
    else:
        print(f"reviewer-family-check: OK "
              f"(reviewer families: {report['reviewer_families']}; "
              f"author families: {report['author_families']})")
    return 1 if report["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
