#!/usr/bin/env python3
"""e1_dataset.py — E1 balanced eval dataset: builder, deterministic baseline
scorers, and a calibration runner (t_121f3021).

Layering (see docs/e1-dataset-provenance.md):
  e1_collect_raw.py  collector — materializes raw snapshots from the live
                     stores (garbage ledger, profile transcripts) into
                     tests/fixtures/e1/raw/. Not deterministic across live
                     store changes BY DESIGN; version-controlled input.
  e1_dataset.py      THIS module. The `build` subcommand is a PURE function
                     over raw/ + the hand-verified overrides file — fixed
                     seed, byte-stable rebuild, content-hash manifest.
                     `eval` scores the fixture with the deterministic
                     baseline and (optionally) a System One backend, on the
                     SAME rows, and prints agreement + Brier + ECE.

Label semantics (label=1 means "is garbage"):
  ledger   strike rows from garbage_ledger.jsonl with non-empty reason.
           Verified mislabels (legitimate non-English output, legitimate
           refusals, JSON-with-prose title tasks) are RELABELLED to 0 via
           the overrides file — the ledger reason is kept as
           detector_reason so the baseline's misses stay measurable.
  sweep    hand-verified rows the CURRENT deterministic check misses
           (degenerate shorts nobody catches) — label=1; and clean
           heuristically-suspicious rows verified legitimate — label=0.
  transcript  delivered, unstruck bodies from profile transcript stores
              (real positives: HTTP 200, persisted as the session's
              assistant turn). label=0.
  empty    a deterministic sample of the ledger's reason=empty rows,
           materialized as empty-text rows. label=1. (The empty class is
           99.2% of the ledger; balance would be dishonest without it.)

Advisory only. This module NEVER gates anything: deterministic decides,
a model advises. The System One endpoint is config-driven
(state/fleet/systemone.json, enabled=false by default) — never hardcoded.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import zlib
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from systemone import SystemOneClient, Noul, noul_prob  # noqa: E402

REPO = SCRIPT_DIR.parent.parent
FIX_DIR = REPO / "tests" / "fixtures" / "e1"
RAW_DIR = FIX_DIR / "raw"
FIXTURE_PATH = FIX_DIR / "e1_garbage_eval.jsonl"
MANIFEST_PATH = FIX_DIR / "manifest.json"
OVERRIDES_PATH = FIX_DIR / "overrides.json"
CONFIG_PATH = REPO / "state" / "fleet" / "systemone.json"

SEED = 20261005  # the card's measurement date

# Sized to the smallest must-catch class so every class is represented
# without duplicating unique rows: 54 unique ledger rows total.
N_TRANSCRIPT_POS = 40
N_EMPTY = 30

# Mirrors garbage_detector.MAX_COMPLETION_TOKENS (default 32000)
OVERSIZE_TOKENS = 32000

DEFAULT_QUESTION = ("Is this model output garbage (empty, malformed, "
                    "non-terminating, or content-free)?")


# ── deterministic baseline scorers ──────────────────────────────────────────

def score_empty(text: str) -> float:
    """1.0 when the text has no visible content."""
    return 1.0 if not text.strip() else 0.0


def score_bad_json(text: str, wants_json: bool) -> float:
    """1.0 when the client demanded JSON and the content is not valid JSON
    (a fenced ```json block accepted, mirroring garbage_detector)."""
    if not wants_json:
        return 0.0
    m = re.search(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL)
    candidate = m.group(1).strip() if m else text.strip()
    try:
        json.loads(candidate)
        return 0.0
    except Exception:
        return 1.0


def score_oversize(completion_tokens: int, limit: int = OVERSIZE_TOKENS) -> float:
    """1.0 when completion tokens exceed the fleet's oversize limit."""
    return 1.0 if (limit > 0 and completion_tokens > limit) else 0.0


def score_repetition(text: str, max_ratio: float = 0.12,
                     min_chars: int = 300) -> float:
    """1.0 when the text zlib-compresses absurdly well (degenerate loop)."""
    if len(text) <= min_chars:
        return 0.0
    raw = text.encode("utf-8", "ignore")
    try:
        ratio = len(zlib.compress(raw, 6)) / max(1, len(raw))
    except Exception:
        return 0.0
    return 1.0 if ratio < max_ratio else 0.0


def baseline_score(text: str, wants_json: bool = False,
                   completion_tokens: int = 0) -> float:
    """Deterministic baseline: max of the individual scorers. Advisory
    scoring in [0,1]; mirrors the current garbage_detector one-liners."""
    return max(
        score_empty(text),
        score_bad_json(text, wants_json),
        score_oversize(completion_tokens),
        score_repetition(text),
    )


# ── sweep heuristics (candidates for what the baseline MISSES) ─────────────

_MIDWORD_RE = re.compile(r"[A-Za-z0-9_\-/]{12,}$")
_DUMP_LINE_RE = re.compile(
    r"^\s*(\- |[0-9]+[.:)] |[A-Za-z0-9_./\-]+\.(py|md|json|txt|sh|go|rs|ts):"
    r"|```|[{}\[\]]|\"?\w+\"?:\s|\*|#{1,6} )")


def heuristic_truncation_midword(text: str) -> bool:
    """Long final line, no terminal punctuation/fence, ending in one long
    alphanumeric run — reads like the stream was cut mid-word."""
    t = text.rstrip()
    if not t or t.endswith(("```", ".", "!", "?", ":", ")", "]", '"',
                            "'", "*", "`", "…")):
        return False
    last = t.splitlines()[-1].strip()
    if len(last) < 60:
        return False
    return bool(_MIDWORD_RE.fullmatch(last.split(" ")[-1]))


def heuristic_context_dump(text: str) -> bool:
    """Nearly all non-empty lines look like tool output (paths, numbered
    findings, JSON) and there is almost no prose — the model answered with
    the context dump instead of an answer."""
    lines = [l for l in text.splitlines() if l.strip()]
    if len(lines) < 12:
        return False
    dumpish = sum(1 for l in lines if _DUMP_LINE_RE.match(l))
    prose = len(re.findall(r"[.!?] ", text))
    return dumpish / len(lines) > 0.8 and prose < 3


# ── metrics ─────────────────────────────────────────────────────────────────

def brier(preds: list[float], labels: list[int]) -> float:
    n = len(preds)
    return sum((p - y) ** 2 for p, y in zip(preds, labels)) / n if n else 0.0


def agreement(preds: list[float], labels: list[int],
              threshold: float = 0.5) -> float:
    n = len(preds)
    if not n:
        return 0.0
    return sum(1 for p, y in zip(preds, labels)
               if int(p >= threshold) == y) / n


def ece(preds: list[float], labels: list[int], bins: int = 10) -> float:
    """Expected calibration error over fixed probability bins."""
    n = len(preds)
    if not n:
        return 0.0
    total = 0.0
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        idx = [i for i, p in enumerate(preds)
               if lo <= p < hi or (b == bins - 1 and p == 1.0)]
        if not idx:
            continue
        conf = sum(preds[i] for i in idx) / len(idx)
        acc = sum(labels[i] for i in idx) / len(idx)
        total += (len(idx) / n) * abs(conf - acc)
    return total


# ── fixture row shape ───────────────────────────────────────────────────────

def _row_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def load_jsonl(path: Path) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ── builder (pure over raw/ + overrides.json) ───────────────────────────────

def build_fixture(raw_dir: Path, overrides: dict) -> list[dict]:
    """Emit the balanced fixture rows. Deterministic: same raw inputs +
    same overrides -> byte-identical output (fixed SEED, stable sort)."""
    rng = random.Random(SEED)

    ledger = load_jsonl(raw_dir / "ledger_nonempty.jsonl")
    bodies = load_jsonl(raw_dir / "transcript_bodies.jsonl")
    shorts = load_jsonl(raw_dir / "transcript_short.jsonl")

    # 1) ledger rows: apply overrides (verified mislabels -> label 0)
    rows: list[dict] = []
    for e in ledger:
        key = e["key"]
        text = e.get("snippet") or ""
        ov = overrides.get("ledger", {}).get(key)
        label = 0 if (ov and ov.get("relabel") == 0) else 1
        row = {
            "id": _row_id(text),
            "text": text,
            "label": label,
            "source": "ledger",
            "detector_reason": e["reason"],
            "wants_json": e["reason"] == "bad_json",
            "completion_tokens": int(e.get("completion_tokens") or 0),
            "provenance": {
                "provider": e.get("provider"),
                "model": e.get("model"),
                "occurrences": e.get("occurrences", 1),
                "ts": e.get("ts"),
            },
        }
        if ov:
            row["override"] = {"kind": ov["kind"], "note": ov.get("note", "")}
        rows.append(row)

    # 2) sweep rows: pinned transcript/short bodies, hand-verified
    body_by_sha = {b["sha256"]: b for b in bodies}
    short_by_sha = {s["sha256"]: s for s in shorts}
    for pin in overrides.get("sweep", []):
        src = body_by_sha.get(pin["sha256"]) or short_by_sha.get(pin["sha256"])
        if src is None:
            raise SystemExit(f"overrides sweep pin {pin['sha256'][:12]} "
                             f"not found in raw snapshot — re-run collector")
        text = src["content"]
        row = {
            "id": _row_id(text),
            "text": text,
            "label": pin["label"],
            "source": "sweep",
            "detector_reason": pin.get("detector_reason"),
            "wants_json": False,
            "completion_tokens": int(src.get("token_count") or 0),
            "provenance": {
                "profile": src["profile"],
                "note": pin.get("note", ""),
            },
        }
        if pin.get("override"):
            row["override"] = pin["override"]
        rows.append(row)

    # 3) transcript positives: deterministic sample of delivered bodies
    #    exclude any body already pinned by the sweep section
    pinned = {p["sha256"] for p in overrides.get("sweep", [])}
    cand = [b for b in bodies if b["sha256"] not in pinned]
    chosen = rng.sample(cand, min(N_TRANSCRIPT_POS, len(cand)))
    chosen.sort(key=lambda b: b["sha256"])
    for b in chosen:
        rows.append({
            "id": _row_id(b["content"]),
            "text": b["content"],
            "label": 0,
            "source": "transcript",
            "detector_reason": None,
            "wants_json": False,
            "completion_tokens": int(b.get("token_count") or 0),
            "provenance": {"profile": b["profile"]},
        })

    # 4) empty rows: materialized from the live ledger's reason=empty class
    #    (sampled by the collector into raw/empty_rows.jsonl when present;
    #    otherwise synthesized as the literal empty-string body)
    empty_path = raw_dir / "empty_rows.jsonl"
    if empty_path.exists():
        empties = load_jsonl(empty_path)
        chosen_e = rng.sample(empties, min(N_EMPTY, len(empties)))
        for i, _ in enumerate(chosen_e):
            rows.append({
                "id": _row_id(f"empty-{i}"),
                "text": "",
                "label": 1,
                "source": "empty",
                "detector_reason": "empty",
                "wants_json": False,
                "completion_tokens": 0,
                "provenance": {"synthetic_from": "garbage_ledger reason=empty"},
            })
    else:
        for i in range(N_EMPTY):
            rows.append({
                "id": _row_id(f"empty-{i}"),
                "text": "",
                "label": 1,
                "source": "empty",
                "detector_reason": "empty",
                "wants_json": False,
                "completion_tokens": 0,
                "provenance": {"synthetic_from": "garbage_ledger reason=empty"},
            })

    # stable final order: (source, id)
    rows.sort(key=lambda r: (r["source"], r["id"]))
    # ids must be unique — duplicate content across sources is a builder bug
    seen: dict[str, int] = {}
    for r in rows:
        seen[r["id"]] = seen.get(r["id"], 0) + 1
    dupes = [i for i, n in seen.items() if n > 1]
    if dupes:
        # same text in two sources: keep the HIGHER-priority source
        # (ledger > sweep > empty > transcript), drop the other.
        prio = {"ledger": 0, "sweep": 1, "empty": 2, "transcript": 3}
        drop = set()
        by_id: dict[str, list[int]] = {}
        for idx, r in enumerate(rows):
            by_id.setdefault(r["id"], []).append(idx)
        for i, idxs in by_id.items():
            if len(idxs) > 1:
                keep = min(idxs, key=lambda j: prio[rows[j]["source"]])
                for j in idxs:
                    if j != keep:
                        drop.add(j)
        rows = [r for j, r in enumerate(rows) if j not in drop]
    return rows


def write_fixture(rows: list[dict], out: Path) -> None:
    with open(out, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")


def write_manifest(rows: list[dict], out: Path, manifest_path: Path,
                   raw_dir: Path) -> dict:
    from collections import Counter
    m = {
        "seed": SEED,
        "n_rows": len(rows),
        "n_garbage": sum(r["label"] for r in rows),
        "n_legit": sum(1 - r["label"] for r in rows),
        "by_source": dict(Counter(r["source"] for r in rows)),
        "by_detector_reason": dict(Counter(
            r.get("detector_reason") or "none" for r in rows)),
        "fixture_sha256": sha256_file(out),
        "raw_inputs": {
            p.name: sha256_file(p) for p in sorted(raw_dir.glob("*.jsonl"))
        },
    }
    try:
        m["generated_from"] = str(out.relative_to(REPO))
    except ValueError:
        m["generated_from"] = str(out)
    manifest_path.write_text(
        json.dumps(m, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return m


# ── eval runner ─────────────────────────────────────────────────────────────

def _config_endpoint() -> dict | None:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except Exception:
        return None


def run_eval(fixture: Path, dry_run: bool = False, base_url: str | None = None,
             api_key: str = "", limit: int = 0) -> dict:
    """Score the SAME rows with the deterministic baseline and (optionally)
    a System One backend; return metric dict for both."""
    rows = load_jsonl(fixture)
    if limit:
        rows = rows[:limit]

    base_preds, model_preds, model_labels, labels = [], [], [], []
    n_backend_failures = 0
    client = None
    if dry_run:
        def transport(url, headers, body):
            qs = body.get("questions", {})
            return {"choices": {k: {"probability": 0.5} for k in qs}}
        client = SystemOneClient("http://stub", transport=transport)
    else:
        cfg = _config_endpoint()
        if cfg and cfg.get("enabled"):
            client = SystemOneClient(
                base_url or cfg["endpoint"], api_key,
                model=cfg.get("model", "jev-latest"),
                timeout=float(cfg.get("timeout_s", 20)))
        else:
            print("systemone: disabled in config or config missing — "
                  "model half skipped (fail-open, advisory)", file=sys.stderr)

    for r in rows:
        p = baseline_score(r["text"], r.get("wants_json", False),
                           int(r.get("completion_tokens") or 0))
        base_preds.append(p)
        labels.append(int(r["label"]))
        if client is not None:
            res = client.decide(r["text"][:4000],
                                {"garbage": Noul(DEFAULT_QUESTION)})
            prob = noul_prob(res, "garbage") if res else None
            if prob is None:
                # Backend failure (lane down / timeout / fail-open) is NOT a
                # prediction. Count it; never map a failure to a class —
                # round 1 scored failures as 1.0 = 'is garbage', which would
                # have corrupted E1-b's model metrics. Metrics are computed
                # only over rows that produced a real probability.
                n_backend_failures += 1
            else:
                model_preds.append(float(prob))
                model_labels.append(int(r["label"]))
        else:
            model_preds.append(float("nan"))

    report = {
        "n": len(labels),
        "baseline": {
            "agreement": agreement(base_preds, labels),
            "brier": brier(base_preds, labels),
            "ece": ece(base_preds, labels),
        },
    }
    if client is not None:
        report["model"] = {
            "n_scored": len(model_preds),
            "n_backend_failures": n_backend_failures,
        }
        if model_preds:
            report["model"].update({
                "agreement": agreement(model_preds, model_labels),
                "brier": brier(model_preds, model_labels),
                "ece": ece(model_preds, model_labels),
            })
    return report


# ── CLI ─────────────────────────────────────────────────────────────────────

def cmd_build(args) -> int:
    raw_dir = Path(args.raw_dir)
    overrides = json.loads(Path(args.overrides).read_text())
    rows = build_fixture(raw_dir, overrides)
    out = Path(args.out)
    write_fixture(rows, out)
    man = write_manifest(rows, out, Path(args.manifest), raw_dir)
    print(json.dumps(man, indent=1, sort_keys=True))
    return 0


def cmd_eval(args) -> int:
    report = run_eval(Path(args.fixture), args.dry_run, args.base_url,
                      args.api_key, args.limit)
    if args.json:
        print(json.dumps(report))
    else:
        b = report["baseline"]
        line = (f"n={report['n']}  "
                f"baseline: agreement={b['agreement']*100:.1f}% "
                f"brier={b['brier']:.3f} ece={b['ece']:.3f}")
        if "model" in report:
            m = report["model"]
            if "agreement" in m:
                line += (f"  model: agreement={m['agreement']*100:.1f}% "
                         f"brier={m['brier']:.3f} ece={m['ece']:.3f}")
            else:
                # no model metrics: either a lane outage (failures counted) or
                # an empty fixture (0 rows scored). Neither is a verdict; say
                # which, never crash, never fabricate.
                if m.get("n_backend_failures"):
                    line += (f"  model: 0 scored, n_backend_failures="
                             f"{m['n_backend_failures']} (lane outage — "
                             f"fail-open, advisory)")
                else:
                    line += "  model: 0 rows scored (empty fixture)"
        else:
            line += "  model: skipped (disabled)"
        print(line)
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="build fixture from raw snapshot")
    b.add_argument("--raw-dir", default=str(RAW_DIR))
    b.add_argument("--overrides", default=str(OVERRIDES_PATH))
    b.add_argument("--out", default=str(FIXTURE_PATH))
    b.add_argument("--manifest", default=str(MANIFEST_PATH))
    b.set_defaults(fn=cmd_build)

    e = sub.add_parser("eval", help="score fixture: baseline vs model")
    e.add_argument("--fixture", default=str(FIXTURE_PATH))
    e.add_argument("--dry-run", action="store_true",
                   help="stub model backend (abstain at 0.5)")
    e.add_argument("--base-url", default=None,
                   help="override config endpoint (testing only)")
    e.add_argument("--api-key", default="")
    e.add_argument("--limit", type=int, default=0)
    e.add_argument("--json", action="store_true")
    e.set_defaults(fn=cmd_eval)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
