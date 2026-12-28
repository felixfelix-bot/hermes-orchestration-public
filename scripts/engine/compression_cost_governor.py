#!/usr/bin/env python3
"""Compression cost-ratio Kalman governor with PI control.

Tracks the ratio of compression-cost to total-cost from the api_calls DB
using a 1-D Kalman filter. Outputs a PI-controlled threshold AND a
compression model budget that the proxy's compression_model_router reads.

The PI trim itself is now emitted as a ``configctl propose`` (committed desired
state + provenance ledger + an adaptive 24 h TTL) instead of being left to a
caller-side write: this governor never writes live config. The override JSON is
still written as the module's own observability record.

NOTE (P3, 2026-09-23): ``compression_growth_governor`` proposes the same key
(``compression.threshold``) from the growth signal. Both proposals are ledgered
with their ``actor``, so the shared key is visible in provenance and trims are
short-lived (TTL) — arbitrating the two writers is a separate decision.

When the ratio is high, the budget is LOWERED (cheaper model selected) —
NOT the threshold raised (which would skip compression and worsen
input burn). The threshold lever stays near baseline; the model-selection
lever does the cost work.

Runs on the kalman-data-collect schedule (every 15 min).

State: ~/.hermes/bot/compression_governor_state.json
Output: ~/.hermes/bot/compression_threshold_override.json

2026-09-20 hardening: ``api_calls.task_type`` was NULL for every row (the
summary call was never tagged), so ``compute_ratio`` always returned 0.0 and
the Kalman drove its state to ~4.5e-260 — a numerically-dead filter that pinned
the PI controller at the floor forever. Guards: the ratio is only measured from
rows we can classify, non-finite/out-of-range input is ignored, the state is
clamped to the unit interval, and a degenerate filter resets. The summary call
is now tagged ``task_type='compression'`` (hermes-agent
context_compressor._generate_summary), so the signal is real.
"""
from __future__ import annotations

import json
import math
import sqlite3
import sys
import time
from pathlib import Path

# The configctl client is the ONLY channel through which this governor may change
# config (plan §4.3): it proposes, it never writes live config.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import configctl_client  # noqa: E402  (sibling module, path set above)

BOT_DIR = Path.home() / ".hermes" / "bot"
DB_PATH = BOT_DIR / "zai_usage.db"
STATE_FILE = BOT_DIR / "compression_governor_state.json"
OUTPUT_FILE = BOT_DIR / "compression_threshold_override.json"

WINDOW_HOURS = 24
TARGET_RATIO = 0.20

# How far the PI trim must move before it is worth a proposal, and how long a
# proposed trim stays valid: the cost signal is fast-moving, so its value is
# explicitly ADAPTIVE (expires) rather than a permanent claim on the key.
PROPOSAL_HYSTERESIS = 0.02
PROPOSAL_TTL_HOURS = 24
PROFILE = "manager"          # the global compression settings live here

COMPRESSION_THRESHOLD_BASE = 0.6
COMPRESSION_THRESHOLD_MIN = 0.4
COMPRESSION_THRESHOLD_MAX = 0.85

BUDGET_BASE = 0.20
BUDGET_MIN = 0.08
BUDGET_MAX = 0.50

PI_KP = 0.8
PI_KI = 0.15
PI_INTEGRAL_MAX = 0.5


class CostRatioKalman:
    """1-D Kalman over the compression-cost ratio (a fraction in [0, 1])."""

    def __init__(self, initial_ratio: float = 0.25):
        self.x = self._clamp(initial_ratio)
        self.p = 0.5
        self.q = 0.01
        self.r = 0.05
        self.n = 0

    @staticmethod
    def _clamp(value) -> float:
        try:
            f = float(value)
        except (TypeError, ValueError):
            return 0.25
        if not math.isfinite(f):
            return 0.25
        return min(1.0, max(0.0, f))

    def is_degenerate(self) -> bool:
        """True when the filter has underflowed or blown its covariance."""
        return (
            not math.isfinite(self.x)
            or not math.isfinite(self.p)
            or abs(self.p) > 1e9
            or abs(self.x) < 1e-12
        )

    def reset(self, value: float = 0.25) -> None:
        self.x = self._clamp(value)
        self.p = 0.5
        self.n = 0

    def update(self, measurement) -> float:
        try:
            m_raw = float(measurement)
        except (TypeError, ValueError):
            return self.x
        if not math.isfinite(m_raw):
            return self.x
        m = self._clamp(m_raw)
        if self.is_degenerate():
            self.reset(m)
        self.n += 1
        denom = self.p + self.r
        k = self.p / denom if denom else 1.0
        self.x = self.x + k * (m - self.x)
        self.p = (1 - k) * self.p + self.q
        if not math.isfinite(self.x):
            self.x = m
        self.x = min(1.0, max(0.0, self.x))
        return self.x

    def to_dict(self):
        return {"x": self.x, "p": self.p, "q": self.q, "r": self.r, "n": self.n}

    @classmethod
    def from_dict(cls, d):
        d = d if isinstance(d, dict) else {}
        kf = cls(d.get("x", 0.25))
        try:
            kf.p = float(d.get("p", 0.5))
        except (TypeError, ValueError):
            kf.p = 0.5
        if not math.isfinite(kf.p):
            kf.p = 0.5
        kf.q = 0.01
        kf.r = 0.05
        try:
            kf.n = int(d.get("n", 0))
        except (TypeError, ValueError):
            kf.n = 0
        if kf.is_degenerate():
            kf.reset(d.get("x", 0.25))
        return kf


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {
        "kalman": CostRatioKalman().to_dict(),
        "pi_integral": 0.0,
        "last_ratio": 0.0,
        "last_ts": 0,
        "threshold": COMPRESSION_THRESHOLD_BASE,
        "compression_budget": BUDGET_BASE,
    }


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def compute_ratio(db_path, hours=WINDOW_HOURS):
    """Return ``(comp_cost, noncomp_cost, ratio, measurable)``.

    ``measurable`` is False when no successful, classifiable calls exist in the
    window. The caller must NOT feed the resulting 0.0 into the Kalman in that
    case — a constant-zero input is what degenerated the filter.
    """
    if not db_path.exists():
        return 0.0, 0.0, 0.0, False
    cutoff = time.time() - hours * 3600
    try:
        conn = sqlite3.connect(str(db_path))
        row = conn.execute("""
            SELECT
                SUM(CASE WHEN task_type = 'compression' THEN cost_usd ELSE 0 END) as comp_cost,
                SUM(CASE WHEN task_type = 'compression' THEN 0 ELSE cost_usd END) as noncomp_cost,
                SUM(cost_usd) as total_cost
            FROM api_calls WHERE ts >= ? AND status_code = 200
        """, (cutoff,)).fetchone()
        conn.close()
        comp = float(row[0] or 0)
        noncomp = float(row[1] or 0)
        total = float(row[2] or 0)
        if total > 0:
            return comp, noncomp, comp / total, True
        return comp, noncomp, 0.0, False
    except Exception:
        try:
            conn = sqlite3.connect(str(db_path))
            row = conn.execute("""
                SELECT
                    SUM(CASE WHEN session_id IS NULL THEN cost_usd ELSE 0 END) as aux_cost,
                    SUM(CASE WHEN session_id IS NOT NULL THEN cost_usd ELSE 0 END) as prod_cost,
                    SUM(cost_usd) as total_cost
                FROM api_calls WHERE ts >= ? AND status_code = 200
            """, (cutoff,)).fetchone()
            conn.close()
            aux = float(row[0] or 0)
            prod = float(row[1] or 0)
            total = float(row[2] or 0)
            if total > 0:
                return aux, prod, aux / total, True
            return aux, prod, 0.0, False
        except Exception:
            return 0.0, 0.0, 0.0, False


def compute_pi_control(ratio_estimate, target, integral_state):
    error = ratio_estimate - target

    new_integral = integral_state + error
    new_integral = max(-PI_INTEGRAL_MAX, min(PI_INTEGRAL_MAX, new_integral))

    control_output = PI_KP * error + PI_KI * new_integral

    threshold = COMPRESSION_THRESHOLD_BASE + control_output
    threshold = max(COMPRESSION_THRESHOLD_MIN, min(COMPRESSION_THRESHOLD_MAX, threshold))

    budget = BUDGET_BASE - control_output
    budget = max(BUDGET_MIN, min(BUDGET_MAX, budget))

    return threshold, budget, new_integral


def main():
    state = load_state()
    kf = CostRatioKalman.from_dict(state.get("kalman", {}))
    integral = state.get("pi_integral", 0.0)

    comp, noncomp, measured_ratio, measurable = compute_ratio(DB_PATH)

    if measurable:
        estimate = kf.update(measured_ratio)
        threshold, budget, integral = compute_pi_control(
            estimate, TARGET_RATIO, integral)
        tag = "OK" if estimate <= TARGET_RATIO else "HIGH"
    else:
        # No classifiable spend in the window: hold the last threshold/budget
        # and do NOT integrate. A constant-zero input must never reach the
        # filter (that is exactly how x underflowed to ~4.5e-260).
        estimate = kf.x
        threshold = float(state.get("threshold", COMPRESSION_THRESHOLD_BASE))
        budget = float(state.get("compression_budget", BUDGET_BASE))
        tag = "UNMEASURABLE"

    state["kalman"] = kf.to_dict()
    state["pi_integral"] = integral
    state["last_ratio"] = measured_ratio
    state["last_estimate"] = estimate
    state["last_comp_cost"] = comp
    state["last_noncomp_cost"] = noncomp
    state["last_measurable"] = measurable
    state["threshold"] = threshold
    state["compression_budget"] = budget
    state["last_ts"] = time.time()

    # Emit the PI trim as a proposal (never a live write). Only when the cost
    # ratio is actually measurable — an unmeasurable window holds the last value
    # and must not churn the desired state — and only when the trim moved past
    # PROPOSAL_HYSTERESIS.
    last_proposed = state.get("last_proposed_threshold")
    if measurable and (last_proposed is None
                       or abs(threshold - float(last_proposed)) >= PROPOSAL_HYSTERESIS):
        res = configctl_client.propose(
            f"profile.{PROFILE}", "compression.threshold", round(float(threshold), 4),
            actor="compression_cost_governor",
            reason=(f"PI cost trim: ratio={measured_ratio:.3f} "
                    f"estimate={estimate:.3f} target={TARGET_RATIO:.2f} [{tag}]"),
            expires_hours=PROPOSAL_TTL_HOURS,
        )
        if res.ok:
            state["last_proposed_threshold"] = round(float(threshold), 4)
        else:
            print(f"[compression-governor] "
                  f"{configctl_client.describe(res)}", file=sys.stderr)
    save_state(state)

    override = {
        "threshold": threshold,
        "compression_budget": budget,
        "ratio_estimate": estimate,
        "measured_ratio": measured_ratio,
        "measurable": measurable,
        "target_ratio": TARGET_RATIO,
        "pi_integral": integral,
        "updated_at": time.time(),
    }
    OUTPUT_FILE.write_text(json.dumps(override, indent=2))

    print(f"[compression-governor] ratio={measured_ratio:.1%} estimate={estimate:.1%} "
          f"target={TARGET_RATIO:.0%} threshold={threshold:.2f} "
          f"budget=${budget:.2f}/M comp=${comp:.2f} noncomp=${noncomp:.2f} "
          f"integral={integral:.4f} [{tag}] n={kf.n}")


if __name__ == "__main__":
    main()
