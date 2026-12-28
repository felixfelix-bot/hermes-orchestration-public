#!/usr/bin/env python3
"""D8 — one-shot re-derivation of the opencode_go aux-drain map (node-f host).

Kanban t_e751cf88 (board router-maintenance), plan item D8/B2 of
"ollama3 Onboarding + Router Remediation + Burn Reduction".
Mode: AUDIT ONLY — this script makes NO config or proxy change (reads + one
GET to the local /quota endpoint).

It re-prints, for THIS host:
  S1  the opencode_go lane declaration in the deployed flat_router (file:line)
  S2  the live /quota trigger state (is `ours` locked? is opencode_go benched?)
  S3  tier -> resolved model for every workhorse tier (the demand that can ride
      an opencode_go-servable model)
  S4  select_provider rungs — which lane wins for each OC-servable model
  S5  aux pins (global + manager profile) and the top-level model.default
  S6  cron jobs pinned to an OC-servable id
  S7  every profile whose model.default sits on an OC-bearing tier
  S8  the ledger baseline (can the burn be seen locally?)
  S9  the non-paths (so the enumeration is exhaustive)
  S10 P11 dormancy — no config selects an opencode provider (mechanical)

Exit status: 0 if the probe ran; 2 if a section could not be evaluated (the
section says so itself). Never raises.

Usage:  python3 scripts/fleet/d8_oc_drain_audit.py
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
BOT = HOME / ".hermes" / "bot"
DB = BOT / "zai_usage.db"
GLOBAL_CFG = HOME / ".hermes" / "config.yaml"
PROFILES = HOME / ".hermes" / "profiles"
QUOTA_URL = "http://127.0.0.1:9099/quota"
ALLOWANCE_LOG = BOT / "opencode_allowance_log.jsonl"

OC_MODELS = {"glm-5.2", "glm-5.3", "kimi-k3", "kimi-k2.7-code", "deepseek/deepseek-v4-pro"}

problems: list[str] = []


def head(t: str) -> None:
    print(f"\n=== {t} " + "=" * max(0, 74 - len(t)))


def note(msg: str) -> None:
    problems.append(msg)
    print(f"  !! {msg}")


def grep(path: Path, pattern: str, limit: int = 8) -> None:
    if not path.is_file():
        note(f"{path} missing")
        return
    rx = re.compile(pattern)
    hits = 0
    for i, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
        if rx.search(line):
            print(f"  {path}:{i}: {line.strip()[:120]}")
            hits += 1
            if hits >= limit:
                break
    if not hits:
        note(f"{path}: no match for /{pattern}/")


#: Extensions that can actually execute / dispatch a request. Everything else a
#: `grep -rl OPENCODE_GO_API_KEY` turns up (.env, auth.json, state DBs, session
#: dumps, backups, editor scratch copies) is inert and reported only as a count.
CODE_EXT = (".py", ".sh", ".bash", ".j2", ".yml", ".yaml")


def classify_consumers(raw: list[str]) -> tuple[list[str], list[str]]:
    """Split grep hits into (executable consumers, inert matches), both sorted.

    Pure — no filesystem access — so the report's claim is unit-testable.
    """
    code = sorted(
        f for f in raw
        if f.endswith(CODE_EXT) and "__pycache__" not in f and "/fleet_lkg/" not in f
    )
    inert = sorted(f for f in raw if f not in set(code))
    return code, inert


#: Every alias under which a config could name an opencode-family *provider*.
#: Union of the runtime registry entry (hermes_cli/auth.py `opencode-go` ->
#: aliases opencode_go / go / opencode-go-sub) and the sibling `zen` family.
#: If any config names one of these, the request can leave via the metered
#: vendor endpoint WITHOUT passing through zai_proxy.py — i.e. no api_calls row,
#: no allowance log line (this is path P11, and why it is worse than P1-P10).
OC_PROVIDER_SELECTORS = frozenset({
    "opencode-go", "opencode_go", "go", "opencode-go-sub",
    "opencode-zen", "opencode", "opencode_zen", "zen",
})

#: `provider:` as a whole key, with an optional one-segment namespace prefix:
#: matches `provider:`, `model.provider:` and `model_provider:`, but NOT
#: `notprovider:`. A commented line never selects anything.
_PROVIDER_KEY_RX = re.compile(
    r"^[ \t]*(?:[A-Za-z0-9-.]+[._])?provider[ \t]*:[ \t]*[\"']?([A-Za-z0-9_-]*)"
)


def scan_provider_selectors(text: str) -> list[tuple[int, str]]:
    """Return (line_no, selector) for every config line selecting an OC provider.

    Pure — no filesystem access — so the report's S10 negative ("no config
    selects an opencode provider") is unit-testable rather than eyeballed. This
    replaces the 2026-10-15 pass's one-level, single-keyword glob, which a
    reviewer correctly rejected as too narrow to support an absence claim.
    """
    hits: list[tuple[int, str]] = []
    for i, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        m = _PROVIDER_KEY_RX.match(line)
        if m and m.group(1).lower() in OC_PROVIDER_SELECTORS:
            hits.append((i, m.group(1)))
    return hits


def load_router():
    if not BOT.is_dir():
        note(f"{BOT} missing — cannot import flat_router")
        return None
    sys.path.insert(0, str(BOT))
    cwd = os.getcwd()
    try:
        os.chdir(BOT)
        import flat_router  # type: ignore
        return flat_router
    except Exception as exc:  # noqa: BLE001
        note(f"flat_router import failed: {type(exc).__name__}: {exc}")
        return None
    finally:
        os.chdir(cwd)


def s1(fr) -> set[str]:
    head("S1  opencode_go lane declaration (deployed flat_router.py)")
    grep(BOT / "flat_router.py", r'opencode_go', limit=6)
    grep(BOT / "flat_router.py", r'^MIN_EFFECTIVE_PRICE|^PROVIDER_TIER')
    models = set(OC_MODELS)
    if fr is not None:
        try:
            models = set(fr.PROVIDER_MODELS.get("opencode_go", OC_MODELS))
            print(f"  live PROVIDER_MODELS['opencode_go'] = {sorted(models)}")
            print(f"  live PROVIDER_TIER['opencode_go']    = {fr.PROVIDER_TIER.get('opencode_go')}")
            print(f"  live MIN_EFFECTIVE_PRICE             = {fr.MIN_EFFECTIVE_PRICE}")
        except Exception as exc:  # noqa: BLE001
            note(f"reading PROVIDER_MODELS failed: {exc}")
    print("  proxy dispatch/allowance arm:")
    grep(BOT / "zai_proxy.py", r'def _try_opencode_go|_OPENCODE_GO_INITIAL_ALLOWANCE|allowance_remaining_usd|opencode_allowance_log', limit=8)
    return models


def s2() -> None:
    head("S2  live trigger (/quota) — plan condition: quota lane locked -> overflow")
    try:
        out = subprocess.run(
            ["curl", "-s", "--max-time", "8", QUOTA_URL],
            capture_output=True, text=True, check=True,
        ).stdout
        doc = json.loads(out)
    except Exception as exc:  # noqa: BLE001
        note(f"/quota unreachable: {type(exc).__name__}: {exc}")
        return
    ours = doc.get("ours", {})
    print(f"  ours: locked={ours.get('locked')} window={ours.get('locked_window')} "
          f"pct={ours.get('locked_pct')} (threshold {ours.get('locked_threshold')})")
    print(f"  active lane: {doc.get('active')}")
    print(f"  opencode_go: {json.dumps(doc.get('opencode_go'))}")
    ob = doc.get("ollama_cloud", {})
    print(f"  ollama_cloud: regime={ob.get('regime')} weekly={ob.get('weekly_used_pct')} "
          f"monthly={ob.get('monthly_used_pct')}")
    benched = (BOT / ".opencode_go_exhausted_until").exists()
    print(f"  bench marker {BOT/'.opencode_go_exhausted_until'}: {'PRESENT' if benched else 'absent (unbenched)'}")


def s3(fr, models: set[str]) -> dict[str, str]:
    head("S3  tier -> resolved model (demand that can ride an OC-servable model)")
    tiers = ["tier/worker-heavy", "tier/coding-worker", "tier/manager-min",
             "tier/delegation", "tier/review-glm", "tier/review-kimi", "tier/consultant"]
    resolved: dict[str, str] = {}
    if fr is None:
        note("cannot probe tiers without flat_router")
        return resolved
    for t in tiers:
        try:
            model, reason, cost, _ = fr._tier_resolve_uncached(t)
            resolved[t] = model
            flag = "  <<< OC-SERVABLE" if model in models else ""
            print(f"  {t:20s} -> {str(model):24s} reason={str(reason):20s} cost={cost}{flag}")
        except Exception as exc:  # noqa: BLE001
            note(f"{t}: {type(exc).__name__}: {exc}")
    return resolved


def s4(fr, models: set[str]) -> None:
    head("S4  select_provider rungs — who wins for each OC-servable model")
    if fr is None:
        note("cannot probe lanes without flat_router")
        return
    for m in sorted(models):
        try:
            cands = fr.select_provider(model=m, caller_class="coding")
        except Exception as exc:  # noqa: BLE001
            note(f"select_provider({m!r}): {type(exc).__name__}: {exc}")
            continue
        labels = []
        for c in cands:
            labels.append(f"{c.name}={c.effective_cost}")
        finite = [c for c in cands if c.effective_cost != float("inf")]
        first = finite[0].name if finite else "NONE"
        sole = " (SOLE LANE)" if len(finite) == 1 and finite[0].name == "opencode_go" else ""
        print(f"  {m:26s} cheapest={first}{sole}")
        print(f"      {' | '.join(labels[:6])}")


def s5() -> None:
    head("S5  aux pins + top-level model.default")
    if GLOBAL_CFG.is_file():
        print("  global ~/.hermes/config.yaml:")
        rx = re.compile(r'^\s{2,6}(model|default):\s*(\S+)')
        cur = None
        for i, line in enumerate(GLOBAL_CFG.read_text(errors="ignore").splitlines(), 1):
            m = re.match(r'^(\s{0,3})([a-z_]+):\s*$', line)
            if m and len(m.group(1)) <= 2:
                cur = m.group(2)
            n = rx.match(line)
            if n and cur:
                tag = "tier/worker-heavy" in n.group(2) or "deepseek" in n.group(2)
                print(f"    :{i} {cur}.{n.group(1)} = {n.group(2)}" + ("   <<<" if tag else ""))
    else:
        note(f"{GLOBAL_CFG} missing")
    mgr = PROFILES / "manager" / "config.yaml"
    if mgr.is_file():
        print("  manager ~/.hermes/profiles/manager/config.yaml (tier/manager-min pins):")
        grep(mgr, r'model:\s*tier/manager-min', limit=15)
    else:
        note(f"{mgr} missing")


def s6() -> None:
    head("S6  cron jobs pinned to an opencode_go-servable id")
    p = PROFILES / "manager" / "cron" / "jobs.json"
    if not p.is_file():
        note(f"{p} missing")
        return
    try:
        doc = json.loads(p.read_text())
        jobs = doc if isinstance(doc, list) else doc.get("jobs", [])
    except Exception as exc:  # noqa: BLE001
        note(f"jobs.json unreadable: {exc}")
        return
    hits = [j for j in jobs if str(j.get("model")) in OC_MODELS]
    inherited = [j for j in jobs if j.get("model") in (None, "") and j.get("enabled")]
    print(f"  jobs total={len(jobs)}  OC-servable pins={len(hits)}  enabled inherit(None)={len(inherited)}")
    for j in hits:
        print(f"    {j.get('id')}  {j.get('name')}  model={j.get('model')}  enabled={j.get('enabled')}")


def s7(fr, models: set[str], resolved: dict[str, str]) -> None:
    head("S7  profiles whose model.default sits on an OC-bearing tier")
    if not PROFILES.is_dir():
        note(f"{PROFILES} missing")
        return
    n = 0
    for cfg in sorted(PROFILES.glob("*/config.yaml")):
        prof = cfg.parent.name
        model = None
        for line in cfg.read_text(errors="ignore").splitlines():
            m = re.match(r'^\s{0,4}default:\s*(\S+)', line)
            if m:
                model = m.group(1).strip().strip('"').strip("'")
                break
        if not model:
            continue
        via_tier = resolved.get(model)
        direct = model if model in models else None
        if via_tier in models or direct:
            n += 1
            how = f"{model} -> {via_tier}" if via_tier else f"{model} (direct id)"
            print(f"  {prof:26s} {how}   <<< OC-SERVABLE")
    print(f"  total: {n} profile(s)")


def s8() -> None:
    head("S8  ledger baseline — is the burn locally visible?")
    if not DB.is_file():
        note(f"{DB} missing")
        return
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        cur = con.cursor()
        cur.execute("SELECT MIN(date(ts,'unixepoch')),MAX(date(ts,'unixepoch')),COUNT(*) FROM api_calls")
        f, l, n = cur.fetchone()
        print(f"  api_calls: {n} rows, {f}..{l}")
        cur.execute("SELECT key_name,model,COUNT(*),SUM(prompt_tokens),ROUND(SUM(cost_usd),4) "
                    "FROM api_calls WHERE key_name='opencode_go' GROUP BY 1,2")
        rows = cur.fetchall()
        print(f"  opencode_go rows: {len(rows)}")
        for r in rows:
            print(f"    key={r[0]} model={r[1]} n={r[2]} prompt_tok={r[3]} usd={r[4]}")
        if not rows:
            print("    (no rows — the allowance burn has never been recorded locally)")
        elif all((r[3] or 0) == 0 for r in rows):
            print("    (rows exist but carry 0 tokens / $0.00 — the ledger still cannot price the burn)")
        cur.execute("SELECT resolved_model,COUNT(*) FROM tier_resolutions "
                    "WHERE ts > strftime('%s','now')-7*86400 GROUP BY 1 ORDER BY 2 DESC LIMIT 10")
        print("  tier_resolutions (7d) by resolved model:")
        for m, c in cur.fetchall():
            flag = "  <<< OC-SERVABLE" if m in OC_MODELS else ""
            print(f"    {str(m):26s} {c}{flag}")
        con.close()
    except Exception as exc:  # noqa: BLE001
        note(f"ledger query failed: {type(exc).__name__}: {exc}")
    print(f"  allowance log {ALLOWANCE_LOG}: "
          f"{'PRESENT' if ALLOWANCE_LOG.exists() else 'MISSING (no allowance series ever recorded)'}")


def s9() -> None:
    head("S9  non-paths (exhaustive enumeration)")
    eg = BOT / "src" / "exhaustion-gate.py"
    if eg.is_file():
        grep(eg, r'_pools_to_sell|return \[', limit=6)
    else:
        print(f"  {eg} missing (skipped)")
    hits = subprocess.run(
        ["grep", "-rl", "opencode", str(HOME / ".hermes" / "plugins"),
         *[str(p) for p in PROFILES.glob("*/plugins")]],
        capture_output=True, text=True,
    ).stdout.strip()
    print(f"  plugin defaults referencing opencode: {hits or 'NONE (ruled out)'}")

    # OPENCODE_GO_API_KEY consumers. The raw grep over the whole tree is noisy
    # (it also matches .env/auth.json/state DBs/session dumps/backups/editor
    # scratch copies), so classify: CODE files are the real consumers; the rest
    # is reported as a count. This is what the report quotes.
    raw = subprocess.run(
        ["grep", "-rl", "OPENCODE_GO_API_KEY", str(BOT), str(PROFILES / "manager")],
        capture_output=True, text=True,
    ).stdout.strip().splitlines()
    code, other = classify_consumers(raw)
    print(f"  OPENCODE_GO_API_KEY consumers — CODE files ({len(code)}):")
    for f in code:
        print(f"    {f}")
    print(f"  (plus {len(other)} non-code matches: .env / auth.json / state DBs / "
          f"session dumps / backups — not executable, listed for completeness only)")


def s10() -> None:
    head("S10  P11 dormancy — no config selects an opencode provider (mechanical)")
    paths = [GLOBAL_CFG, *sorted(PROFILES.glob("*/config.yaml"))]
    scanned = 0
    flagged = 0
    for p in paths:
        if not p.is_file():
            continue
        scanned += 1
        for line_no, sel in scan_provider_selectors(p.read_text(errors="ignore")):
            print(f"  {p}:{line_no}: provider selector {sel!r} <<< OPENCODE PROVIDER SELECTED")
            flagged += 1
    print(f"  scanned {scanned} config file(s); explicit opencode-provider selections: {flagged}")
    if flagged:
        note(f"S10: {flagged} config selection(s) name an opencode provider — P11 is LIVE, "
             f"and such traffic bypasses zai_proxy.py entirely (invisible to api_calls)")
    else:
        print("  P11 remains DORMANT: every config names a non-opencode provider "
              "(zai/auto/piper/local/'').")


def main() -> int:
    print("D8 — opencode_go aux-drain re-derivation (read-only)")
    print(f"host={os.uname().nodename} user={HOME.name} date={subprocess.run(['date','-Iseconds'],capture_output=True,text=True).stdout.strip()}")
    fr = load_router()
    models = s1(fr) if fr is not None else set(OC_MODELS)
    s2()
    resolved = s3(fr, models)
    s4(fr, models)
    s5()
    s6()
    s7(fr, models, resolved)
    s8()
    s9()
    s10()
    head("SUMMARY")
    if problems:
        print(f"  {len(problems)} section(s) could not be fully evaluated:")
        for p in problems:
            print(f"    - {p}")
        return 2
    print("  all sections evaluated; no config change was made.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
