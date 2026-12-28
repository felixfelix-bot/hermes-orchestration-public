#!/usr/bin/env python3
"""kev_dispatch_gate.py — realtime Kev decision for a resource-gated dispatch.

This is the *only* place Kev is called on the dispatch hot path. It is opt-in:
the dispatcher calls it when it is about to apply a live resource gate, and the
operator chooses shadow vs enforce. Kev gets at most 2 seconds; any failure or
low-confidence answer falls back to the deterministic dispatch policy.

Exit codes: 0 = allow, 3 = wait/yield.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
LOG = BOT / "kev_routing.jsonl"

for _p in (HERE, HERMES / "scripts", BOT / "src"):
    if str(_p) not in sys.path and _p.exists():
        sys.path.insert(0, str(_p))
try:
    import kev_decisions  # type: ignore
except Exception:  # pragma: no cover
    kev_decisions = None
try:
    import task_capabilities as tc  # type: ignore
except Exception:  # pragma: no cover
    tc = None


def operator_priority(urgency=None, priority=None) -> int:
    """Operator priority 0..4 (delegates to task_capabilities)."""
    if tc is not None and hasattr(tc, "operator_priority"):
        return tc.operator_priority(urgency, priority)
    return 2  # pragma: no cover - degraded deploy


def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def load_policy() -> dict:
    return _read(POLICY, {
        "max_load_per_cpu": 0.8,
        "min_mem_available_mb": 1536,
        "max_swap_used_pct": 90,
    })


def metrics() -> dict:
    cpu = os.cpu_count() or 1
    try:
        load1 = float(open("/proc/loadavg").read().split()[0])
    except Exception:
        load1 = 0.0
    mem_avail_mb = None
    swap_used_pct = None
    try:
        info = {}
        for line in open("/proc/meminfo"):
            k, v = line.split(":", 1)
            info[k] = int(v.strip().split()[0])
        mem_avail_mb = info.get("MemAvailable", 0) / 1024.0
        total = info.get("SwapTotal", 0) or 1
        free = info.get("SwapFree", 0)
        swap_used_pct = 100.0 * (1.0 - free / total) if total else 0.0
    except Exception:
        pass
    try:
        du = shutil.disk_usage(str(Path.home()))
        disk_free_gb = du.free / (1024 ** 3)
    except Exception:
        disk_free_gb = None
    return {"cpu": cpu, "load1": load1, "load_per_cpu": load1 / cpu,
            "mem_available_mb": mem_avail_mb, "swap_used_pct": swap_used_pct,
            "disk_free_gb": disk_free_gb}


def deterministic(met: dict, policy: dict) -> tuple[str, str]:
    max_load = float(policy.get("max_load_per_cpu", 0.8))
    min_mem = float(policy.get("min_mem_available_mb", 1536))
    max_swap = float(policy.get("max_swap_used_pct", 90))
    if met.get("load_per_cpu") is not None and met["load_per_cpu"] > max_load:
        return "wait", f"load_per_cpu={met['load_per_cpu']:.2f}>{max_load}"
    if met.get("mem_available_mb") is not None and met["mem_available_mb"] < min_mem:
        return "wait", f"mem_available_mb={met['mem_available_mb']:.0f}<{min_mem:.0f}"
    if met.get("swap_used_pct") is not None and met["swap_used_pct"] > max_swap:
        return "wait", f"swap_used_pct={met['swap_used_pct']:.0f}>{max_swap:.0f}"
    if met.get("disk_free_gb") is not None and met["disk_free_gb"] < 20:
        return "wait", f"disk_free_gb={met['disk_free_gb']:.1f}<20"
    return "allow", "resources-ok"


def _prices() -> dict:
    try:
        con = sqlite3.connect(f"file:{BOT / 'zai_usage.db'}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT provider, rate_per_m, velocity, ts FROM price_observations "
            "ORDER BY ts DESC LIMIT 16").fetchall()
        con.close()
        out = {}
        for provider, rate, velocity, ts in rows:
            out.setdefault(provider, {"rate_per_m": rate,
                                      "velocity": velocity, "ts": ts})
        return out
    except Exception:
        return {}


def _kalman() -> dict:
    out = {}
    try:
        ps = _read(BOT / "kalman_price_state.json", {})
        out["price_state"] = {
            k: {"price_sats": v.get("price_sats"), "velocity": v.get("velocity"),
                "n_obs": v.get("n_obs")}
            for k, v in list(ps.items())[:8] if isinstance(v, dict)
        }
    except Exception:
        pass
    return out


def _noul(answers: dict, key: str):
    try:
        return float((answers.get(key) or {}).get("noul"))
    except (TypeError, ValueError):
        return None


def _append(record: dict) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")
    except Exception:
        pass


def evaluate(priority: int = 2, task_class: str = "general", *,
             met: dict | None = None, policy: dict | None = None,
             decide_fn=None, shadow: bool = False,
             timeout_s: float = 2.0, extra: dict | None = None,
             urgency: str | None = None) -> dict:
    """Return {decision, source, reason, probabilities, metrics}.

    `priority` is the operator scale 0..4. A raw kanban number (>4) is
    normalized through `urgency` so a default 8 is normal, not urgent.
    """
    try:
        p = int(priority)
    except (TypeError, ValueError):
        p = 2
    if not (0 <= p <= 4):
        p = operator_priority(urgency, p)
    priority = max(0, min(4, p))
    met = met if met is not None else metrics()
    policy = policy if policy is not None else load_policy()
    fallback, why = deterministic(met, policy)
    state = {
        "task": {"priority": int(priority), "class": task_class},
        "metrics": met,
        "gate": {},
        "quota": {"openai_codex": _read(BOT / "codex_quota.json", {})},
        "prices": _prices(),
        "kalman": _kalman(),
    }
    if extra:
        state.update(extra)
    questions = {
        "dispatch_now": {
            "type": "noul",
            "instructions": "Should this card dispatch now given priority, live resource headroom, lane prices, and quota burn?",
            "criteria": {"true": "Dispatch now; the node is within the resource gate and waiting costs more.",
                         "false": "Wait or yield; resources or prices are unfavourable."},
        },
        "wait_for_price": {
            "type": "noul",
            "instructions": "Is a better price window likely soon enough to justify waiting?",
            "criteria": {"true": "Price velocity/quota reset suggests a material drop soon.",
                         "false": "Prices are stable or rising."},
        },
        "yield_to_peer": {
            "type": "noul",
            "instructions": "Should this card yield to a materially more idle peer?",
            "criteria": {"true": "This node is saturated and a peer has headroom.",
                         "false": "Dispatch locally."},
        },
    }
    fn = decide_fn or (kev_decisions.decide if kev_decisions else None)
    started = time.time()
    resp = None
    if fn:
        try:
            resp = fn(state, questions, timeout_s=timeout_s,
                      model="jaredpalmer/kev-4b")
        except Exception:
            resp = None
    latency_ms = int((time.time() - started) * 1000)
    answers = (resp or {}).get("answers") or {}
    now = _noul(answers, "dispatch_now")
    wait = _noul(answers, "wait_for_price")
    yield_ = _noul(answers, "yield_to_peer")

    decision, source, reason = fallback, "deterministic", why
    if resp and now is not None:
        # Operator priority 4 never waits for a price window; resource denial
        # still applies. Lower priorities may wait/yield on Kev's judgment.
        if priority >= 4:
            decision, source, reason = fallback, "priority", "priority>=4"
        elif yield_ is not None and yield_ >= 0.60:
            decision, source, reason = "yield", "kev", f"yield_noul={yield_:.2f}"
        elif wait is not None and wait >= 0.60 and now < 0.50:
            decision, source, reason = "wait", "kev", f"wait_noul={wait:.2f}"
        elif now >= 0.50:
            decision, source, reason = "allow", "kev", f"now_noul={now:.2f}"
        else:
            decision, source, reason = fallback, "deterministic", why
    rec = {
        "ts": time.time(), "kind": "dispatch_gate", "priority": priority,
        "task_class": task_class, "decision": decision,
        "shadow_decision": decision if shadow else None,
        "source": source, "reason": reason, "metrics": met,
        "gate_context": extra or {},
        "probabilities": {"dispatch_now": now, "wait_for_price": wait,
                          "yield_to_peer": yield_},
        "latency_ms": latency_ms, "model_version": (resp or {}).get("model"),
    }
    _append(rec)
    if shadow:
        rec["decision"] = "allow"
        rec["shadow_decision"] = decision
    return rec


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Kev realtime resource-gate decision")
    ap.add_argument("--priority", type=int, default=2,
                    help="operator priority 0..4 (raw kanban numbers are normalized)")
    ap.add_argument("--urgency", default=None,
                    help="kanban urgency (now/soon/defer/batch) for raw priorities")
    ap.add_argument("--task-class", default="general")
    ap.add_argument("--timeout", type=float, default=2.0)
    ap.add_argument("--shadow", action="store_true",
                    help="observe only; always exit 0")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rec = evaluate(args.priority, args.task_class, shadow=args.shadow,
                   timeout_s=args.timeout, urgency=args.urgency)
    print(json.dumps(rec, indent=1) if args.json else
          f"{rec['decision']} source={rec['source']} reason={rec['reason']}")
    if args.shadow:
        return 0
    return 0 if rec["decision"] == "allow" else 3


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
