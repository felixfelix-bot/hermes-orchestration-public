#!/usr/bin/env python3
"""model_tier_router.py — DEPRECATED compatibility shim (Phase M5).

The percentile-based tier router (and its `adaptive_model_tuner.py` companion)
was retired: model *choices* now live in the version-controlled registry
(`model_tiers.yaml`, resolved by `model_registry.py`) and routing is done by the
proxy + `flat_router.py`. **There is one router now.**

This shim exists only to preserve the legacy CLI contract consumed by two
unscheduled dispatch scripts (`dispatch-quota-gate.py`,
`adaptive-dispatch-daemon.sh`): it prints
``{"tier","model","quota_state","peak_hours"}`` and exits 0. It reads the
registry directly from the bot dir — no hardcoded model, no second router.

Remove once those callers migrate to `model_registry`/`/v1/dispatch_gate`.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

BOT = Path.home() / ".hermes" / "bot"
TIERS = BOT / "model_tiers.yaml"
PEAK = BOT / "peak_hours.json"

# Legacy tier vocabulary the callers understand, mapped from fleet tier names.
_TIER_HINT = {
    "tier/coding-worker": "flash",
    "tier/worker-heavy": "heavy",
    "tier/manager-min": "heavy",
    "tier/fleet-3": "heavy",
    "tier/consultant": "heavy",
    "tier/review-qwen": "mid",
    "tier/review-glm": "mid",
    "tier/review-kimi": "mid",
}


def _load_yaml(path: Path) -> dict:
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(path.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _peak_now() -> bool:
    try:
        d = json.loads(PEAK.read_text())
        h = time.gmtime().tm_hour
        return int(d.get("peak_start_utc", 6)) <= h < int(d.get("peak_end_utc", 10))
    except Exception:
        return False


def main() -> int:
    tiers = (_load_yaml(TIERS).get("tiers") or {})
    worker = tiers.get("tier/coding-worker") or {}
    model = worker.get("fallback_model") or (worker.get("candidates") or [None])[0]
    out = {
        "tier": _TIER_HINT.get("tier/coding-worker", "flash"),
        "model": str(model) if model else "",
        # Retired router could not reliably know quota; report UNKNOWN so
        # callers fall back to their fail-safe path.
        "quota_state": "UNKNOWN",
        "peak_hours": _peak_now(),
        "deprecated": True,
        "note": "model_tier_router retired (Phase M5); use model_registry / /v1/dispatch_gate",
    }
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
