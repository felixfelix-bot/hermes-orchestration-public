#!/usr/bin/env python3
"""router_failover.py — liveness-bounded pin failover policy (WS2B).

The router pin is a *preference*, not an absolute. When the pinned leader is
unreachable for ``failover_after_s``, promote a configured warm standby that
has fresh heartbeats, a fresh Kalman snapshot and credentials. Recover to the
pin only after ``recover_after_s`` of consecutive liveness. The policy is pure;
``root_watch`` supplies the probes and applies the decision.

Safety defaults: disabled, no standby, no credential claim, no break-glass.
"""
from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None

DEFAULT_CONFIG = "~/.hermes/bot/router_failover.yaml"
DEFAULT_OVERRIDE = "~/.hermes/bot/router_leader.json"


@dataclass(frozen=True)
class Policy:
    enabled: bool = False
    pin: str = ""
    standby: str = ""
    failover_after_s: float = 60.0
    recover_after_s: float = 120.0
    require_warm_state: bool = True
    standby_credentialed: bool = False
    warm_state_max_age_s: float = 120.0
    voters: tuple[str, ...] = ()
    quorum: int = 0
    break_glass_enabled: bool = False
    break_glass_require_local_credentials: bool = True


@dataclass(frozen=True)
class Decision:
    act: str                 # follow_pin | promote_standby | hold | break_glass | disabled
    leader: str | None
    reason: str
    promote: bool = False
    clear_override: bool = False
    bump_epoch: bool = False


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def load_policy(config_path: str | os.PathLike | None = None,
                router_json: str | os.PathLike | None = None) -> Policy:
    """Load the failover policy; missing/broken config stays disabled."""
    cfg: dict[str, Any] = {}
    p = Path(config_path or os.environ.get("HERMES_FAILOVER_CONFIG",
                                          DEFAULT_CONFIG)).expanduser()
    if p.exists() and yaml is not None:
        try:
            data = yaml.safe_load(p.read_text())
            if isinstance(data, dict):
                cfg = data
        except Exception:
            cfg = {}
    pin = ""
    rj = Path(router_json or os.path.expanduser("~/.hermes/bot/router.json"))
    if rj.exists():
        try:
            rdata = json.loads(rj.read_text())
            if isinstance(rdata, dict):
                pin = str(rdata.get("active") or rdata.get("leader_pin") or "")
                if "break_glass_local_proxy" in rdata:
                    cfg.setdefault("break_glass_enabled",
                                   bool(rdata.get("break_glass_local_proxy")))
                cfg.setdefault("failover_after_s",
                               rdata.get("failover_seconds_target", 60))
        except Exception:
            pass
    voters = tuple(str(v) for v in (cfg.get("voters") or []) if str(v).strip())
    quorum = int(cfg.get("quorum") or 0)
    if voters and quorum <= 0:
        quorum = len(voters) // 2 + 1
    bg = cfg.get("break_glass") if isinstance(cfg.get("break_glass"), dict) else {}
    return Policy(
        enabled=_as_bool(cfg.get("enabled"), False),
        pin=str(cfg.get("pin") or pin or ""),
        standby=str(cfg.get("standby") or ""),
        failover_after_s=float(cfg.get("failover_after_s") or 60),
        recover_after_s=float(cfg.get("recover_after_s") or 120),
        require_warm_state=_as_bool(cfg.get("require_warm_state"), True),
        standby_credentialed=_as_bool(cfg.get("standby_credentialed"), False),
        warm_state_max_age_s=float(cfg.get("warm_state_max_age_s") or 120),
        voters=voters,
        quorum=quorum,
        break_glass_enabled=_as_bool(
            bg.get("enabled", cfg.get("break_glass_enabled")), False),
        break_glass_require_local_credentials=_as_bool(
            bg.get("require_local_credentials"), True),
    )


def decide(policy: Policy, *, pin_reachable: bool, pin_down_s: float,
           pin_up_s: float, standby_fresh: bool, standby_warm: bool,
           standby_credentialed: bool, local_credentialed: bool,
           current_override: str | None = None,
           fresh_voters: int = 0) -> Decision:
    """Pure failover decision with hysteresis and credential/warm-state gates."""
    if not policy.enabled:
        return Decision("disabled", policy.pin or None,
                        "failover disabled", clear_override=False)
    if pin_reachable:
        if current_override and pin_up_s >= policy.recover_after_s:
            return Decision("follow_pin", policy.pin,
                            "pin recovered; clearing standby override",
                            clear_override=True)
        if current_override:
            return Decision("hold", current_override,
                            "pin back but recovery hysteresis not met")
        return Decision("follow_pin", policy.pin, "pin reachable")

    if current_override:
        return Decision("hold", current_override,
                        "pin down; keeping promoted standby")

    if pin_down_s < policy.failover_after_s:
        return Decision("hold", policy.pin or None,
                        f"pin down {pin_down_s:.0f}s < "
                        f"{policy.failover_after_s:.0f}s threshold")

    if policy.standby:
        if policy.voters and fresh_voters < policy.quorum:
            return Decision("hold", policy.pin or None,
                            f"quorum {fresh_voters}/{policy.quorum} not met "
                            "(isolated standby must not promote)")
        if not standby_fresh:
            return Decision("hold", policy.pin or None,
                            "standby heartbeat stale")
        if policy.require_warm_state and not standby_warm:
            return Decision("hold", policy.pin or None,
                            "standby has no fresh Kalman snapshot")
        if not (standby_credentialed or policy.standby_credentialed):
            return Decision("hold", policy.pin or None,
                            "standby has no credential claim (OpenBao)")
        return Decision("promote_standby", policy.standby,
                        "pin down; standby warm + credentialed",
                        promote=True, bump_epoch=True)

    if policy.break_glass_enabled and (
            local_credentialed or not policy.break_glass_require_local_credentials):
        return Decision("break_glass", "local",
                        "no standby; local break-glass proxy")
    return Decision("hold", policy.pin or None,
                    "pin down; no warm credentialed standby")


def probe_tcp(host: str, port: int = 9099, timeout: float = 1.0) -> bool:
    if not host:
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def read_override(path: str | os.PathLike | None = None,
                  ttl_s: float = 600.0, now: float | None = None) -> dict | None:
    p = Path(path or DEFAULT_OVERRIDE).expanduser()
    try:
        data = json.loads(p.read_text())
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("leader"):
        return None
    ts = float(data.get("ts") or 0)
    if (now if now is not None else time.time()) - ts > ttl_s:
        return None
    return data


def write_override(leader: str, epoch: int, reason: str,
                   path: str | os.PathLike | None = None) -> dict:
    p = Path(path or DEFAULT_OVERRIDE).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {"leader": str(leader), "epoch": int(epoch), "reason": str(reason),
            "ts": time.time()}
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(p)
    return data


def clear_override(path: str | os.PathLike | None = None) -> None:
    p = Path(path or DEFAULT_OVERRIDE).expanduser()
    try:
        p.unlink()
    except OSError:
        pass


def warm_state_ok(snapshot_dir: str | os.PathLike | None,
                  max_age_s: float = 120.0, now: float | None = None) -> bool:
    """True when the latest WS2A snapshot manifest is fresh and non-empty."""
    root = Path(snapshot_dir or "~/.hermes/bot/state-snapshots").expanduser()
    if not root.exists():
        return False
    latest = None
    for d in sorted([p for p in root.iterdir() if p.is_dir()], reverse=True):
        m = d / "manifest.json"
        try:
            latest = json.loads(m.read_text())
            break
        except Exception:
            continue
    if not isinstance(latest, dict):
        return False
    try:
        age = (now if now is not None else time.time()) - float(latest.get("ts") or 0)
    except (TypeError, ValueError):
        return False
    if age < 0 or age > max_age_s:
        return False
    db = latest.get("db") or {}
    return int(db.get("api_calls_count") or 0) > 0
