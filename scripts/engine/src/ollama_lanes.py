#!/usr/bin/env python3
"""ollama_lanes.py — lane identity, key fingerprints, and plan metadata.

Reads state/fleet/ollama_lanes.yaml (or HERMES_OLLAMA_LANES) and never stores
or logs raw keys. Used by /quota metadata and verify_ollama_lanes.py.
"""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
from typing import Any

try:
    import yaml
except Exception:  # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_PATHS = (
    Path(os.environ.get("HERMES_OLLAMA_LANES", "")) if os.environ.get("HERMES_OLLAMA_LANES") else None,
    Path.home() / ".hermes" / "bot" / "ollama_lanes.yaml",
    ROOT / "state" / "fleet" / "ollama_lanes.yaml",
)


def registry_path() -> Path | None:
    # Read the override at call time so tests and controlled service overrides do
    # not depend on module-import order.
    override = os.environ.get("HERMES_OLLAMA_LANES")
    paths = ((Path(override),) if override else ()) + tuple(
        p for p in DEFAULT_PATHS if p is not None)
    for p in paths:
        if p.is_file():
            return p
    return None


def load_registry(path: str | Path | None = None) -> dict[str, Any]:
    """Load lane policy, retaining an explicit failure marker.

    Callers that merely render metadata may treat an unavailable registry as
    empty. Enforcement callers (operator_budget) must distinguish that from a
    valid registry with no configured cap, or a malformed policy silently
    disables the cap it was meant to enforce.
    """
    p = Path(path) if path else registry_path()
    if p is None or not p.is_file():
        return {"lanes": {}, "paid_lanes": {}, "_registry_error": "registry unavailable"}
    if yaml is None:
        return {"lanes": {}, "paid_lanes": {}, "_registry_error": "PyYAML unavailable"}
    try:
        # Do not normalize falsey YAML values before checking their type:
        # `[]`/`null` are malformed policy, not an intentionally empty registry.
        data = yaml.safe_load(p.read_text())
    except Exception:
        return {"lanes": {}, "paid_lanes": {}, "_registry_error": "registry parse failed"}
    if not isinstance(data, dict):
        return {"lanes": {}, "paid_lanes": {}, "_registry_error": "registry must be a mapping"}
    if "lanes" not in data or not isinstance(data["lanes"], dict):
        return {"lanes": {}, "paid_lanes": {}, "_registry_error": "registry lanes must be a mapping"}
    lane_map = data["lanes"]
    # A present lane must be a mapping. This is intentionally validated here,
    # not only by audit_lanes: enforcement must not turn a broken per-lane
    # policy into an absent/disabled cap.
    if isinstance(lane_map, dict) and any(not isinstance(v, dict) for v in lane_map.values()):
        return {"lanes": {}, "paid_lanes": {}, "_registry_error": "registry lane metadata must be mappings"}
    return data


def lane_metadata(key_name: str, path: str | Path | None = None) -> dict[str, Any]:
    data = load_registry(path)
    lane = (data.get("lanes") or {}).get(key_name)
    return dict(lane) if isinstance(lane, dict) else {}


def operator_budget(key_name: str, path: str | Path | None = None) -> dict[str, Any]:
    """Return the explicit per-lane token cap policy.

    An absent or disabled policy is deliberately not a cap.  An *enabled* bad
    policy fails closed: allowing an invalid operator limit to become unlimited
    would silently defeat the allocation decision it was meant to enforce.
    """
    data = load_registry(path)
    registry_error = data.get("_registry_error")
    if registry_error:
        return {"enabled": True, "valid": False, "capped": True,
                "reason": str(registry_error)}
    lane = data["lanes"].get(key_name)
    if not isinstance(lane, dict) or "operator_budget" not in lane:
        return {"enabled": False, "valid": True, "capped": False}
    raw = lane["operator_budget"]
    if raw is None:
        return {"enabled": True, "valid": False, "capped": True,
                "reason": "operator_budget must be a mapping"}
    if not isinstance(raw, dict):
        return {"enabled": True, "valid": False, "capped": True,
                "reason": "operator_budget must be a mapping"}
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        return {"enabled": True, "valid": False, "capped": True,
                "reason": "operator_budget.enabled must be boolean"}
    if not enabled:
        return {"enabled": False, "valid": True, "capped": False}
    window = raw.get("window")
    tokens = raw.get("tokens")
    if window not in {"session", "weekly", "monthly"}:
        return {"enabled": True, "valid": False, "capped": True,
                "reason": "operator_budget.window must be session, weekly, or monthly"}
    # Token limits are discrete. Reject fractional/non-finite values rather
    # than truncating (0.5 -> 0 used to cause a ZeroDivisionError downstream,
    # which the proxy converted into an uncapped unknown regime).
    if (isinstance(tokens, bool) or not isinstance(tokens, (int, float))
            or not math.isfinite(tokens) or tokens <= 0 or int(tokens) != tokens):
        return {"enabled": True, "valid": False, "capped": True,
                "reason": "operator_budget.tokens must be a finite positive integer"}
    return {"enabled": True, "valid": True, "capped": False,
            "window": window, "tokens": int(tokens)}


def key_fingerprint(key: str) -> str:
    """Short non-reversible fingerprint prefix for a secret; empty if absent."""
    if not key:
        return ""
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:12]


def lane_status_fields(key_name: str, key: str = "",
                       path: str | Path | None = None) -> dict[str, Any]:
    meta = lane_metadata(key_name, path)
    if not meta:
        return {"lane": key_name, "account_alias": "", "plan": "unknown",
                "monthly_budget": None, "key_fp": key_fingerprint(key)}
    return {
        "lane": key_name,
        "account_alias": str(meta.get("account_alias") or key_name),
        "plan": str(meta.get("plan") or "unknown"),
        "monthly_budget": bool(meta.get("monthly_budget", False)),
        "quota_windows": list(meta.get("quota_windows") or []),
        "key_fp": key_fingerprint(key),
    }


def filter_server_windows(key_name: str, windows: dict[str, Any],
                          path: str | Path | None = None) -> dict[str, Any]:
    """Drop windows that the lane's plan does not have (e.g. monthly on weekly-only)."""
    meta = lane_metadata(key_name, path)
    if not meta:
        return dict(windows or {})
    allowed = set(meta.get("quota_windows") or [])
    if not allowed:
        return dict(windows or {})
    out = {k: v for k, v in (windows or {}).items() if k in allowed}
    if meta.get("monthly_budget") is False:
        out.pop("monthly", None)
    return out


def audit_lanes(env_values: dict[str, str], registry: dict[str, Any] | None = None) -> list[str]:
    """Return list of integrity errors. Never logs secret values."""
    data = registry if registry is not None else load_registry()
    lanes = data.get("lanes") or {}
    retired = data.get("retired_lanes") or {}
    retired_keys: set[str] = set()
    retired_aliases: dict[str, str] = {}
    errors: list[str] = []
    aliases: dict[str, str] = {}
    fps: dict[str, str] = {}
    expected_keys = set()
    if isinstance(retired, dict):
        for lane, meta in retired.items():
            if not isinstance(meta, dict):
                errors.append(f"retired_lanes.{lane}: metadata must be a mapping")
                continue
            rk = str(meta.get("key_env") or "").strip()
            ra = str(meta.get("account_alias") or "").strip()
            if rk:
                if rk in retired_keys:
                    errors.append(f"retired_lanes.{lane}: duplicate key_env {rk}")
                retired_keys.add(rk)
            if ra:
                retired_aliases[ra] = str(lane)
    for lane, meta in lanes.items():
        if not isinstance(meta, dict):
            errors.append(f"{lane}: metadata must be a mapping")
            continue
        alias = str(meta.get("account_alias") or "").strip()
        key_env = str(meta.get("key_env") or "").strip()
        if not alias:
            errors.append(f"{lane}: missing account_alias")
        elif alias in retired_aliases:
            errors.append(f"{lane}: account_alias {alias!r} is marked retired "
                          f"(retired_lanes.{retired_aliases[alias]})")
        elif alias in aliases:
            errors.append(f"{lane}: duplicate account_alias {alias!r} (also {aliases[alias]})")
        else:
            aliases[alias] = lane
        if not key_env:
            errors.append(f"{lane}: missing key_env")
            continue
        expected_keys.add(key_env)
        key = str(env_values.get(key_env) or "").strip()
        if not key:
            errors.append(f"{lane}: key_env {key_env} is missing/empty")
            continue
        fp = key_fingerprint(key)
        if fp in fps:
            errors.append(f"{lane}: key fingerprint {fp} duplicates lane {fps[fp]}")
        else:
            fps[fp] = lane
        mb = meta.get("monthly_budget")
        if mb is True and "monthly" not in (meta.get("quota_windows") or []):
            errors.append(f"{lane}: monthly_budget true but quota_windows lacks monthly")
        if mb is False and "monthly" in (meta.get("quota_windows") or []):
            errors.append(f"{lane}: monthly_budget false but quota_windows includes monthly")
    for key_env in env_values:
        if (key_env.startswith("OLLAMA_CLOUD_API_KEY")
                and key_env not in expected_keys
                and key_env not in retired_keys):
            errors.append(f"configured env {key_env} has no lane registry entry")
    return errors
