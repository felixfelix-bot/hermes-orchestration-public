"""drain_fallback — bounded Codex fallback for spatial/review requests.

Eligibility rule (operator, 2026-10-06): OpenAI Codex is used ONLY for review /
spatial work. So when a request that carries an explicit spatial signal has
drained every normal candidate, the router MAY serve it from the Codex lane —
and never for anything else, never for sold traffic. Bounded by a per-hour cap
and a kill-switch file. Pure + offline-testable; the proxy owns the wiring.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

DEFAULTS: dict = {
    "enabled": False,
    "model": "gpt-5.5",
    "require_stream": True,
    "exclude_caller_classes": ["sold"],
    "max_per_hour": 200,
    "kill_switch": ".disable_codex_fallback",
}

#: X-Model-Tier values that mark a spatial task (see model_tiers.yaml hints).
SPATIAL_TIER_HINTS = {"plot", "spatial"}
#: X-Task-Class values that mark a spatial/review task.
SPATIAL_TASK_CLASSES = {
    "plotting", "schematic_review", "schematic-review",
    "review-spatial", "review_spatial",
}


def load_config(path: str | Path | None) -> dict:
    """Load the fallback config, merged over DEFAULTS. Never raises."""
    cfg = dict(DEFAULTS)
    try:
        data = json.loads(Path(path).read_text()) if path else {}
        if isinstance(data, dict):
            cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
    except Exception:                                          # noqa: BLE001
        pass
    if not isinstance(cfg.get("exclude_caller_classes"), list):
        cfg["exclude_caller_classes"] = list(DEFAULTS["exclude_caller_classes"])
    return cfg


def signaled(headers, tier_hint: str = "") -> bool:
    """True when the request explicitly declares a spatial/review need.

    Signal sources (any): X-Model-Tier in {plot,spatial}; X-Require-Spatial truthy;
    X-Task-Class in the spatial/review set.
    """
    th = (tier_hint or "").strip().lower()
    if th in SPATIAL_TIER_HINTS:
        return True
    get = getattr(headers, "get", None)
    if get is None:
        return False
    req = str(get("X-Require-Spatial", "") or "").strip().lower()
    if req in ("1", "true", "yes", "on"):
        return True
    tc = str(get("X-Task-Class", "") or "").strip().lower()
    return tc in SPATIAL_TASK_CLASSES


class HourlyBudget:
    """A rolling per-hour request cap (fixed-window, monotonic-safe)."""

    def __init__(self, max_per_hour: int):
        self.max_per_hour = int(max_per_hour)
        self._window_start = 0.0
        self._count = 0

    def allow(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        if now - self._window_start >= 3600.0:
            self._window_start = now
            self._count = 0
        if self.max_per_hour <= 0:
            return False
        if self._count >= self.max_per_hour:
            return False
        self._count += 1
        return True


def allowed(config: dict, caller_class: str, *, kill_switch_present: bool,
            budget_allows: bool, has_stream: bool) -> tuple[bool, str]:
    """Decide whether the Codex fallback may run. Returns (ok, reason)."""
    if not config.get("enabled"):
        return False, "disabled"
    if kill_switch_present:
        return False, "kill_switch"
    if caller_class in set(config.get("exclude_caller_classes") or []):
        return False, "caller_excluded"
    if config.get("require_stream") and not has_stream:
        return False, "stream_required"
    if not budget_allows:
        return False, "budget"
    return True, "ok"
