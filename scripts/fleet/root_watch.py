#!/usr/bin/env python3
"""root_watch.py — act on the Hermes-root election (Phase U).

Runs every ~10 s on every Hermes node:
  * if this node is the Hermes root  -> serve: start the local proxy and share it
    on fips0; stop the follower forward.
  * otherwise                       -> follow: point 127.0.0.1:9099 at the root's
    FIPS address (from that node's heartbeat); stop the share.

Idempotent; never touches another node. Fail-soft (logs, keeps last state).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fleet_root  # installed alongside
except Exception:  # noqa: BLE001
    fleet_root = None
try:
    import router_failover as rf  # WS2B liveness-bounded failover policy
except Exception:  # noqa: BLE001
    rf = None

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
ROUTER_PORT = int(os.environ.get("ROUTER_PORT", "9099"))
FORWARD_ENV = Path(os.path.expanduser("~/.config/router-forward.env"))


def _sh(args: list[str]) -> None:
    try:
        subprocess.run(args, capture_output=True, text=True, timeout=30)
    except Exception:  # noqa: BLE001
        pass


def _user(*a: str) -> list[str]:
    return ["systemctl", "--user", *a]


def _is_active(unit: str) -> bool:
    try:
        out = subprocess.run(
            _user("is-active", unit), capture_output=True, text=True, timeout=10
        ).stdout.strip()
        return out == "active"
    except Exception:  # noqa: BLE001
        return False


def _root_fips_addr(root_node: str) -> str:
    """Resolve a node's FIPS address from its heartbeat.

    The local node writes ``peers/localhost.json`` while the router pin uses the
    hostname (e.g. ``node-f``). Fall back to scanning for a heartbeat whose
    ``node`` or ``hostname`` matches, so the pin resolves on every node.
    """
    if not root_node:
        return ""
    p = BOT / "peers" / f"{root_node}.json"
    try:
        hb = json.loads(p.read_text())
        if hb.get("fips_addr"):
            return str(hb["fips_addr"])
    except Exception:
        pass
    try:
        for f in sorted((BOT / "peers").glob("*.json")):
            if f.name.endswith((".health.json", ".ownership.json")):
                continue
            try:
                hb = json.loads(f.read_text())
            except Exception:
                continue
            if str(hb.get("node") or "") == str(root_node) or str(hb.get("hostname") or "") == str(root_node):
                if hb.get("fips_addr"):
                    return str(hb["fips_addr"])
    except Exception:
        pass
    return ""


def env_leader(addr: str) -> str:
    """Format a leader address for socat's ``TCP6:<addr>:<port>``.

    An IPv6 literal MUST be bracketed (``[fd97:…]``) or socat mis-parses the
    colons and the forward fails to connect.
    """
    a = str(addr).strip()
    if ":" in a and not a.startswith("["):
        return f"[{a}]"
    return a


def forward_env(addr: str, port: int = ROUTER_PORT) -> str:
    """Desired content of ~/.config/router-forward.env for a follower."""
    return f"ROUTER_LEADER={env_leader(addr)}\nROUTER_PORT={port}\n"


def needs_forward_restart(current: str | None, desired: str, active: bool) -> bool:
    """Restart the follower forward only on drift.

    root-watch runs every ~10 s. Restarting ``router-forward`` unconditionally
    each tick tears down the socat forward mid-flight, dropping the gateway's
    streaming LLM requests (EmptyStreamError / APIConnectionError every ~10 s).
    Restart only when the target env changed, or the service is not running.
    """
    return (current != desired) or (not active)


def _state_path() -> Path:
    return BOT / "router_failover_state.json"


def _read_state() -> dict:
    try:
        data = json.loads(_state_path().read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(state: dict) -> None:
    try:
        p = _state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(state, indent=1))
        tmp.replace(p)
    except Exception:
        pass


def _peer_fresh(node: str) -> bool:
    if not node or fleet_root is None:
        return False
    try:
        hb = json.loads((BOT / "peers" / f"{node}.json").read_text())
        return bool(fleet_root._fresh(hb, int(time.time())))
    except Exception:
        return False


def _local_credentials() -> bool:
    """Conservative: an explicit provider key in env or ~/.hermes/.env."""
    keys = ("ZAI_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY",
            "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    if any(os.environ.get(k) for k in keys):
        return True
    try:
        text = (HERMES / ".env").read_text()
        return any(k in text for k in keys)
    except Exception:
        return False


def _follow(addr: str, root_node: str) -> str:
    """Point the local forward at *addr*; idempotent."""
    if not addr:
        return "no-addr"
    desired = forward_env(addr, ROUTER_PORT)
    try:
        current = FORWARD_ENV.read_text() if FORWARD_ENV.exists() else None
    except OSError:
        current = None
    forward_active = _is_active("router-forward.service")
    if needs_forward_restart(current, desired, forward_active):
        FORWARD_ENV.parent.mkdir(parents=True, exist_ok=True)
        FORWARD_ENV.write_text(desired)
        _sh(_user("restart" if forward_active else "start",
                  "router-forward.service"))
    if _is_active("router-share-forward.service"):
        _sh(_user("stop", "router-share-forward.service"))
    # A follower must not run its own local proxy unless break-glass explicitly
    # starts it; a credential-less local router caused the 2026-10-12 503.
    if _is_active("zai-proxy.service"):
        _sh(_user("stop", "zai-proxy.service"))
    return f"follow:{root_node}"


def _serve() -> str:
    # 2026-12-14: only start when not already active. `systemctl start` on an
    # active unit still re-evaluates Wants=, and zai-proxy Wants=openbao-env
    # (a oneshot that exits), so an unconditional start re-materialized the
    # OpenBao env on every root-watch tick (~350 unit starts/hour). The timer
    # is now 30s, and this guard removes the dependent start entirely.
    if not _is_active("zai-proxy.service"):
        _sh(_user("start", "zai-proxy.service"))
    if not _is_active("router-share-forward.service"):
        _sh(_user("start", "router-share-forward.service"))
    _sh(_user("stop", "router-forward.service"))
    try:
        _sh([sys.executable, str(HERE / "map_publish.py")])
    except Exception:
        pass
    return "serve"


def main() -> int:
    if fleet_root is None:
        print("root_watch: fleet_root import failed", file=sys.stderr)
        return 1
    if rf is None:
        print("root_watch: router_failover import failed; using legacy follow",
              file=sys.stderr)
        st = fleet_root.status()
        if st.get("is_root"):
            act = _serve()
        else:
            root = st.get("root_node")
            act = _follow(_root_fips_addr(root) if root else "", root or "")
        print(json.dumps({"act": act, "status": st}))
        return 0

    st = fleet_root.status()
    policy = rf.load_policy(BOT / "router_failover.yaml", BOT / "router.json")
    if st.get("is_root"):
        act = _serve()
        print(json.dumps({"act": act, "decision": "serve", "status": st}))
        return 0

    pin = policy.pin or str(st.get("root_node") or "")
    pin_addr = _root_fips_addr(pin) if pin else ""
    reachable = rf.probe_tcp(pin_addr, ROUTER_PORT) if pin_addr else False
    now = time.time()
    state = _read_state()
    if reachable:
        state["pin_up_since"] = float(state.get("pin_up_since") or now)
        state["pin_down_since"] = 0
        pin_up_s = now - float(state["pin_up_since"])
        pin_down_s = 0.0
    else:
        state["pin_down_since"] = float(state.get("pin_down_since") or now)
        state["pin_up_since"] = 0
        pin_down_s = now - float(state["pin_down_since"])
        pin_up_s = 0.0

    override = rf.read_override() or {}
    standby = policy.standby
    standby_addr = _root_fips_addr(standby) if standby else ""
    standby_warm = rf.warm_state_ok(
        BOT / "state-snapshots", policy.warm_state_max_age_s) if standby else False
    my_node = str(st.get("my_node") or "")
    fresh_voters = sum(
        1 for v in policy.voters
        if v == my_node or _peer_fresh(v)) if policy.voters else 0
    decision = rf.decide(
        policy,
        pin_reachable=reachable,
        pin_down_s=pin_down_s,
        pin_up_s=pin_up_s,
        standby_fresh=_peer_fresh(standby),
        standby_warm=standby_warm,
        standby_credentialed=policy.standby_credentialed,
        local_credentialed=_local_credentials(),
        current_override=str(override.get("leader") or "") or None,
        fresh_voters=fresh_voters,
    )

    if decision.act == "disabled":
        act = _follow(pin_addr, pin)
    elif decision.act == "follow_pin":
        if decision.clear_override:
            rf.clear_override()
            state["epoch"] = 0
        act = _follow(pin_addr, pin)
    elif decision.act == "promote_standby":
        epoch = int(state.get("epoch") or 0) + 1
        rf.write_override(decision.leader or standby, epoch, decision.reason)
        state["epoch"] = epoch
        act = _follow(standby_addr, decision.leader or standby)
    elif decision.act == "break_glass":
        _sh(_user("stop", "router-forward.service"))
        _sh(_user("start", "zai-proxy.service"))
        _sh(_user("stop", "router-share-forward.service"))
        act = "break_glass:local"
    else:  # hold
        leader = decision.leader or pin
        addr = _root_fips_addr(leader) if leader and leader != "local" else ""
        act = _follow(addr, leader) if addr else "hold"
    _write_state(state)
    print(json.dumps({
        "act": act, "decision": decision.act, "reason": decision.reason,
        "pin": pin, "reachable": reachable, "pin_down_s": round(pin_down_s, 1),
        "standby": standby, "standby_warm": standby_warm,
        "override": override.get("leader"),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
