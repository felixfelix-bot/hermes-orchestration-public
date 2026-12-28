#!/usr/bin/env python3
"""delegation_family_apply.py — keep a profile's delegation lane CROSS-FAMILY.

2026-10-11 UPDATE (pr/market-router-consolidation): the manager delegation lane
is now MARKET-ROUTED (``primary.model: tier/delegation`` + empty
``fallback_providers``). A market-routed lane's family is chosen per request by
the router, so a static cross-family assertion on the pin is meaningless — this
guard now SKIPS the pin-family trap when the policy sets ``market_routed: true``
and relies on the review verdict path for D-128 §4 (reviews are not delegated).
It still enforces the pin-family rule for any concrete-pin policy (backward
compatible).

WHY (found 2026-09-28, kanban t_3a5dfa5b)
-----------------------------------------
``delegate_task`` children inherit the parent model unless pinned globally via
``delegation.provider`` / ``delegation.model`` in config.yaml — there is no
per-task model parameter (``tools/delegate_tool.py::_resolve_delegation_credentials``).
So when a profile's delegation lane resolves to the profile's OWN family — either
because the pin names a same-family model, or because there is no pin at all and
the child simply inherits the parent model — EVERY delegated child runs in the
author's family. A *delegated* review then structurally cannot satisfy
AGENTS.md D-128 §4 ("a different LLM family than the author returns APPROVED").

Measured on the manager profile before this tool existed: 102/102 subagent
sessions in 48h ran the profile's OWN family's flash model while the profile's
own ``model.default`` was that same model (the exact ids are in
``tests/test_delegation_family_guard.py`` and the policy file's ``evidence``
block, which are not model-choice sites); the two cross-family review children
both ran that same family and honestly refused to claim the gate.

The desired pin is version-controlled in
``state/fleet/delegation_policy.json`` (the canonical delegation IaC source —
the same file the lane-resilience applier reads); this tool converges the live
profile config to it and fails loudly when the trap is present:

    delegation_family_apply.py --check [--json]    # exit 1 = trap / drift
    delegation_family_apply.py --apply [--json]    # idempotent line-targeted rewrite
    delegation_family_apply.py --probe             # is the pinned lane actually served?

``--apply`` backs the config up under ``~/reports/<task>/tmp`` before writing and
only ever rewrites the ``delegation`` block's own keys, so an unrelated live edit
elsewhere in the file is preserved byte-for-byte.

YAML handling is deliberately conservative (a first cut of this tool was
falsified by a review that found a nested ``extra_body.model`` decoy being
rewritten instead of the real pin): keys are only recognised at the block's own
child indent, a flow-style ``delegation: {...}`` block is refused rather than
guessed at, a write is abandoned if it would produce a duplicate key, and
trailing inline comments are preserved.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
POLICY_NAME = "delegation_policy.json"
HOME = Path(os.path.expanduser("~"))

#: Scalars YAML would re-type (or that break parsing) when left bare.
_YAML_AMBIGUOUS = {"", "~", "null", "Null", "NULL", "true", "True", "false",
                   "False", "yes", "Yes", "no", "No", "on", "On", "off", "Off",
                   "y", "Y", "n", "N", ".nan", ".inf", "-.inf"}
_NUMERIC = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+|\d+\.\d*[eE][+-]?\d+)$")


# --------------------------------------------------------------------------- #
# locations
# --------------------------------------------------------------------------- #
def _hermes_root() -> Path:
    """Hermes data root, tolerating HERMES_HOME pointing at a profile dir.

    Same rule as gate_engine._resolve_hermes: cron sets HERMES_HOME to
    ``~/.hermes/profiles/manager``, from which ``<root>/profiles`` would be
    ``~/.hermes/profiles/profiles`` — the 'gate never fires' layout bug.
    """
    env = os.environ.get("HERMES_HOME")
    if env:
        p = Path(env).expanduser()
        if "profiles" in p.parts:
            i = p.parts.index("profiles")
            return Path(*p.parts[:i]) if i else Path(os.sep)
        return p
    return HOME / ".hermes"


def _first_existing(*cands: Path) -> Path | None:
    for c in cands:
        try:
            if Path(c).is_file():
                return Path(c)
        except OSError:
            continue
    return None


def asset(name: str) -> Path:
    """Deployed-or-repo location of a fleet asset (mirrors reviewer_assign._asset)."""
    cands = [_hermes_root() / "bot" / name, HOME / ".hermes" / "bot" / name, HERE / name]
    for base in (HERE, *HERE.parents[:6]):
        cands.append(base / "state" / "fleet" / name)
    found = _first_existing(*cands)
    if found is None:
        raise FileNotFoundError(
            f"{name!r} not found (looked in {len(cands)} locations; run from the repo "
            f"or deploy it with role 15)")
    return found


def load_gate_engine():
    """gate_engine (family mapping + gates) from the repo or the deployed dir.

    Repo-first: a worktree run must exercise the module it ships with. Only
    long-standing helpers are used (``family``, ``load_gates``), so a deployed
    copy that predates this change still works.
    """
    cands = [HERE.parent / "governance"]
    cands += [_hermes_root() / "bot" / "governance", HOME / ".hermes" / "bot" / "governance"]
    cands += [b / "scripts" / "governance" for b in (HERE, *HERE.parents[:6])]
    for cand in cands:
        if (Path(cand) / "gate_engine.py").is_file():
            sys.path.insert(0, str(cand))
            import gate_engine  # type: ignore

            return gate_engine
    raise FileNotFoundError("gate_engine.py not found (bot/governance or scripts/governance)")


# --------------------------------------------------------------------------- #
# block readers/editors (self-contained: no dependency on new gate_engine helpers)
# --------------------------------------------------------------------------- #
class BlockError(ValueError):
    """The delegation block exists but is not a plain 2-level mapping."""


def _split_comment(raw: str) -> tuple[str, str]:
    """('value', ' # comment') — comment split honours quotes."""
    out, quote, i = [], "", 0
    while i < len(raw):
        ch = raw[i]
        if quote:
            if ch == quote:
                quote = ""
            out.append(ch)
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        elif ch == "#" and (i == 0 or raw[i - 1].isspace()):
            return "".join(out), raw[i:]
        else:
            out.append(ch)
        i += 1
    return "".join(out), ""


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
        return s[1:-1]
    return s


def block_span(text: str, block: str) -> dict | None:
    """Locate a top-level ``block:`` mapping.

    Returns {"start", "end", "indent", "flow"} where ``indent`` is the child
    indent (default 2) and ``flow`` marks an inline ``block: {...}`` form that
    this tool refuses to edit. ``None`` when the block is absent.
    """
    lines = (text or "").splitlines()
    header = re.compile(rf"^{re.escape(block)}\s*:\s*(.*)$")
    for i, ln in enumerate(lines):
        m = header.match(ln)
        if not m:
            continue
        rest = m.group(1).strip()
        if rest and not rest.startswith("#"):
            return {"start": i, "end": i + 1, "indent": 2, "flow": True}
        end, indent = len(lines), 2
        for j in range(i + 1, len(lines)):
            body = lines[j]
            if not body.strip() or body.lstrip().startswith("#"):
                continue
            ind = len(body) - len(body.lstrip())
            if ind == 0:
                end = j
                break
            indent = min(ind, indent) if ind <= 2 else 2
            indent = 2 if ind != 2 else 2
        return {"start": i, "end": end, "indent": 2, "flow": False}
    return None


def parse_yaml_block(text: str, block: str) -> dict:
    """Top-level ``block:`` mapping as {key: scalar} — keys at the child indent only.

    Nested mappings (deeper indent, e.g. ``delegation.extra_body.model``) are
    ignored, never mistaken for the block's own key. Raises BlockError for a
    flow-style block so callers fail loudly instead of guessing.
    """
    span = block_span(text, block)
    if span is None:
        return {}
    if span["flow"]:
        raise BlockError(f"'{block}:' uses flow style on the header line; refusing to guess")
    out: dict[str, str] = {}
    lines = (text or "").splitlines()
    for ln in lines[span["start"] + 1:span["end"]]:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if len(ln) - len(ln.lstrip()) != span["indent"]:
            continue                      # nested or odd indent — not this block's key
        m = re.match(r"^\s+([A-Za-z_][\w.-]*)\s*:\s*(.*)$", ln)
        if not m:
            continue
        raw, _comment = _split_comment(m.group(2))
        out[m.group(1)] = _unquote(raw.strip())
    return out


def _yaml_scalar(value: str) -> str:
    """Bare scalar when safe (matches the existing config style), quoted otherwise."""
    v = str(value)
    if v in _YAML_AMBIGUOUS or _NUMERIC.match(v):
        return "'" + v.replace("'", "''") + "'"
    if re.fullmatch(r"[A-Za-z0-9._:/+-]+", v):
        return v
    return "'" + v.replace("'", "''") + "'"


def set_block_key(text: str, block: str, key: str, value: str) -> tuple[str, bool]:
    """Set ``block.key`` at the block's OWN child indent. Returns (text, changed).

    Line-targeted: every other line is preserved byte-for-byte (including a
    trailing inline comment on the key being set), so a live-only edit elsewhere
    in the file survives convergence. A nested ``key:`` deeper in the block is
    never touched. Raises BlockError for a flow-style block.
    """
    span = block_span(text, block)
    if span is not None and span["flow"]:
        raise BlockError(f"'{block}:' uses flow style on the header line; refusing to edit")
    lines = text.splitlines(keepends=True)
    val = _yaml_scalar(value)
    if span is None:
        prefix = "" if (not text or text.endswith("\n")) else "\n"
        return f"{text}{prefix}{block}:\n  {key}: {val}\n", True

    start, end, indent = span["start"], span["end"], span["indent"]
    pad = " " * indent
    key_re = re.compile(rf"^(\s+)({re.escape(key)})\s*:\s*(.*?)(\s*)$")
    for j in range(start + 1, end):
        raw_line = lines[j].rstrip("\n")
        if len(raw_line) - len(raw_line.lstrip()) != indent:
            continue
        m = key_re.match(raw_line)
        if not m:
            continue
        body_region, comment = _split_comment(m.group(3))
        body = body_region.rstrip()                  # exact gap before a comment is kept
        gap = body_region[len(body):]
        if _unquote(body.strip()) == value:
            return text, False
        lines[j] = f"{pad}{key}: {val}{gap}{comment}\n"
        return "".join(lines), True
    insert_at = end
    while insert_at > start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, f"{pad}{key}: {val}\n")
    return "".join(lines), True


def duplicate_block_keys(text: str, block: str) -> list[str]:
    """Keys appearing more than once at the block's child indent (a corrupt write)."""
    span = block_span(text, block)
    if span is None or span["flow"]:
        return []
    seen, dupes = set(), []
    for ln in text.splitlines()[span["start"] + 1:span["end"]]:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if len(ln) - len(ln.lstrip()) != span["indent"]:
            continue
        m = re.match(r"^\s+([A-Za-z_][\w.-]*)\s*:", ln)
        if m:
            if m.group(1) in seen:
                dupes.append(m.group(1))
            seen.add(m.group(1))
    return dupes


# --------------------------------------------------------------------------- #
# evaluation
# --------------------------------------------------------------------------- #
def effective_family(ge, gates: dict, own_model: str, delegation_model: str) -> tuple[str, str, bool]:
    """(effective_model, effective_family, inherited) for a delegated child.

    No ``delegation.model`` pin ⇒ the child inherits the parent's model, so the
    effective lane IS the profile's own model — the trap is present by default.
    """
    if delegation_model:
        return delegation_model, ge.family(delegation_model, gates), False
    return own_model, ge.family(own_model, gates), True


def _normalize_spec(spec: dict) -> dict:
    """Accept EITHER policy shape and return the family-guard view.

    Canonical (state/fleet/delegation_policy.json, post-2026-09-30 collapse):
    each profile carries ``primary`` {model, provider, base_url, family} and a
    ``fallback_providers`` chain. The family guard's own historical shape
    (pre-fold ``delegation_family_policy.json``) carried ``model`` /
    ``provider`` / ``base_url`` / ``fallback`` at the top of the spec. One
    canonical policy file now serves BOTH appliers (family + lane resilience),
    so this normalizer is the only place the two shapes meet.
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


def _model_ok(pin: str, spec: dict, gates: dict, ge) -> bool:
    """True when the live pin satisfies the policy.

    The invariant is FAMILY-level (D-128 §4), so an exact match OR a same-family
    sibling (including a declared fallback in the policy) is fine — an
    exact-string rule would abort a deploy over a legitimate lane choice.
    """
    spec = _normalize_spec(spec)
    want = str(spec.get("model", "") or "")
    if not want:
        return True
    if pin == want:
        return True
    declared = {str(want)} | {str(f.get("model", "")) for f in (spec.get("fallback") or [])}
    fam = spec.get("delegation_family")
    return (ge.family(pin, gates) == (fam or ge.family(want, gates))) or any(
        ge.family(pin, gates) == ge.family(d, gates) for d in declared if d)


def evaluate(root: Path, policy: dict, ge) -> dict:
    """Check every in-scope profile in ``root`` against the policy (pure I/O)."""
    gates = ge.load_gates()
    report: dict = {"root": str(root), "profiles": {}, "problems": []}
    for name, raw_spec in (policy.get("profiles") or {}).items():
        spec = _normalize_spec(raw_spec)
        cfg = Path(root) / "profiles" / name / "config.yaml"
        entry: dict = {"profile": name, "config": str(cfg), "expected_model": spec.get("model", "")}
        if not cfg.is_file():
            # NOT a problem: role 15 runs on hosts that have no manager profile,
            # and the applier's exit code gates that play. A missing in-scope
            # profile is reported, never fatal.
            entry["status"] = "missing_config"
            report["profiles"][name] = entry
            continue
        text = cfg.read_text()
        try:
            own_model = str(parse_yaml_block(text, "model").get("default", "") or "")
            deleg = parse_yaml_block(text, "delegation")
        except BlockError as exc:
            entry.update({"status": "unparsable", "problems": [f"{name}: {exc}"]})
            report["profiles"][name] = entry
            report["problems"].append(f"{name}: {exc}")
            continue
        del_model = str(deleg.get("model", "") or "")
        eff_model, eff_fam, inherited = effective_family(ge, gates, own_model, del_model)
        own_fam = ge.family(own_model, gates)
        # A market-routed delegation lane (2026-10-11) rides a tier/* alias whose
        # family is chosen by the router per request, so a static cross-family
        # assertion on the pin is meaningless — D-128 §4 is enforced at the review
        # verdict path instead (reviews are not delegated). See the policy file's
        # family_guard block.
        market_routed = bool(spec.get("market_routed"))
        problems: list[str] = []
        if not market_routed and eff_fam == own_fam:
            how = "no delegation.model pin — children inherit the parent model" if inherited \
                else f"pinned delegation.model={del_model}"
            problems.append(
                f"{name}: delegation lane family '{eff_fam}' == own family '{own_fam}' ({how}); "
                "every delegate_task child runs in the author's family, so a delegated review can "
                "never satisfy cold_cross_family_review (D-128 §4) — see "
                "state/fleet/delegation_policy.json")
        if not _model_ok(del_model, spec, gates, ge):
            problems.append(
                f"{name}: delegation.model is '{del_model or '(none)'}', policy wants "
                f"'{spec.get('model')}' (or a same-family sibling)")
        for key in ("provider", "base_url"):
            want_v = str(spec.get(key, "") or "")
            if want_v and str(deleg.get(key, "") or "") != want_v:
                problems.append(
                    f"{name}: delegation.{key} is '{deleg.get(key, '')}', policy wants '{want_v}'")
        entry.update({
            "own_model": own_model, "own_family": own_fam,
            "delegation_model": del_model, "effective_model": eff_model,
            "effective_family": eff_fam, "inherited": inherited,
            "market_routed": market_routed,
            "problems": problems, "status": "ok" if not problems else "drift",
        })
        report["profiles"][name] = entry
        report["problems"].extend(problems)
    return report


def probe_lane(model: str, base_url: str, timeout: float = 30.0) -> dict:
    """One tiny completion; returns {requested, served, ok, detail}."""
    url = base_url.rstrip("/") + "/chat/completions"
    body = json.dumps({"model": model, "max_tokens": 8,
                       "messages": [{"role": "user", "content": "Reply OK."}]}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except Exception as exc:  # noqa: BLE001 — surfaced, never raised
        return {"requested": model, "served": "", "ok": False, "detail": str(exc)[:200]}
    served = str(data.get("model") or "")
    return {"requested": model, "served": served, "ok": bool(served),
            "detail": "" if served else json.dumps(data)[:200]}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _write_config(cfg: Path, new_text: str, label: str) -> Path:
    """Back up ``cfg`` under ~/reports/... before overwriting (never cp over a source)."""
    backup_dir = HOME / "reports" / label / "tmp"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"config.yaml.bak-{int(time.time())}-{random.randint(0, 9999):04d}"
    shutil.copy2(cfg, backup)
    cfg.write_text(new_text)
    return backup


def apply_policy(root: Path, policy: dict, ge, label: str) -> dict:
    """Converge every in-scope profile's delegation block to the policy. Idempotent.

    Abandons a write that would corrupt the block (duplicate key or unparsable
    after the edit) and reports it as a problem instead of writing it.
    """
    out: dict = {"changed": [], "unchanged": [], "backups": {}, "problems": []}
    for name, raw_spec in (policy.get("profiles") or {}).items():
        spec = _normalize_spec(raw_spec)
        cfg = Path(root) / "profiles" / name / "config.yaml"
        if not cfg.is_file():
            continue
        try:
            text = original = cfg.read_text()
            for key, want in (("model", spec.get("model", "")), ("provider", spec.get("provider", "")),
                              ("base_url", spec.get("base_url", ""))):
                if not want:
                    continue
                text, _ = set_block_key(text, "delegation", key, str(want))
        except BlockError as exc:
            out["problems"].append(f"{name}: {exc}")
            continue
        if text == original:
            out["unchanged"].append(name)
            continue
        dupes = duplicate_block_keys(text, "delegation")
        try:
            parse_yaml_block(text, "delegation")
        except BlockError as exc:
            out["problems"].append(f"{name}: post-edit block unparsable ({exc}); not written")
            continue
        if dupes:
            out["problems"].append(
                f"{name}: refusing to write — edit would duplicate block key(s) {sorted(set(dupes))}")
            continue
        out["backups"][name] = str(_write_config(cfg, text, label))
        out["changed"].append(name)
    out["report"] = evaluate(root, policy, ge)
    out["problems"].extend(out["report"]["problems"])
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="exit 1 on trap/drift (default)")
    ap.add_argument("--apply", action="store_true", help="rewrite the live config to the policy")
    ap.add_argument("--probe", action="store_true", help="confirm the pinned lane is served")
    ap.add_argument("--policy", default="", help="override the policy file path")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--label", default="delegation-family", help="backup dir under ~/reports")
    args = ap.parse_args(argv)
    if args.apply and args.probe:
        print("delegation-family: --apply and --probe are mutually exclusive "
              "(probe the converged lane with a separate `--check --probe`)", file=sys.stderr)
        return 2

    ge = load_gate_engine()
    policy = json.loads(Path(args.policy).read_text() if args.policy else asset(POLICY_NAME).read_text())
    root = _hermes_root()

    if args.apply:
        result = apply_policy(root, policy, ge, args.label)
        if args.json:
            print(json.dumps(result, indent=1))
        else:
            for name in result["changed"]:
                print(f"delegation-family: applied {name} (backup {result['backups'][name]})")
            for name in result["unchanged"]:
                print(f"delegation-family: {name} already converged")
            for name in result.get("skipped", []):
                print(f"delegation-family: skipped {name}")
            for p in result["problems"]:
                print(f"  PROBLEM {p}")
        return 1 if result["problems"] else 0

    report = evaluate(root, policy, ge)
    if args.probe:
        report["probe"] = {}
        for name, entry in report["profiles"].items():
            model = entry.get("effective_model", "")
            spec = (policy.get("profiles") or {}).get(name) or {}
            if model:
                report["probe"][name] = probe_lane(model, spec.get("base_url", "http://localhost:9099"))
                if not report["probe"][name]["ok"]:
                    report["problems"].append(f"{name}: pinned lane '{model}' did not answer")
    if args.json:
        print(json.dumps(report, indent=1))
    elif report["problems"]:
        print("delegation-family: DRIFT")
        for p in report["problems"]:
            print(f"  - {p}")
    else:
        fams = {n: f"{e.get('effective_model')}={e.get('effective_family')}"
                for n, e in report["profiles"].items()}
        print(f"delegation-family: OK ({fams})")
    return 1 if report["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
