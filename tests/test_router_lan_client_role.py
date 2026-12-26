#!/usr/bin/env python3
"""Offline invariants for the router lan-share CLIENT side (fleet P1, t_d219612e).

These are the guarantees that keep ONE quota authority: a client node must
present the share token, must not hold upstream keys, and must never let the
failover machinery start a local proxy. Each assertion below pins a failure that
was observed live on 2026-10-08/11, so a refactor that re-introduces one fails
here instead of on the fleet.

Exit 0 = all pass. Run: python3 tests/test_router_lan_client_role.py
"""
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
ROLE = os.path.join(REPO, "roles", "84-router-lan-client")
TUNNEL = os.path.join(REPO, "scripts", "fleet", "cw-router-tunnel.sh")
INVENTORY = os.path.join(REPO, "inventory.ini")

failures = []


def check(cond, msg):
    if cond:
        print(f"ok   - {msg}")
    else:
        print(f"FAIL - {msg}")
        failures.append(msg)


def load(path):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


tasks = load(os.path.join(ROLE, "tasks", "main.yml"))
defaults = load(os.path.join(ROLE, "defaults", "main.yml"))
tunnel = open(TUNNEL, encoding="utf-8").read()
inventory = open(INVENTORY, encoding="utf-8").read()

byname = {t.get("name", ""): t for t in tasks if isinstance(t, dict)}


def find_task(substr):
    for name, task in byname.items():
        if substr in name:
            return task
    return {}


# ── 1. The token fetch must survive a stale mDNS window (LAN, then NetBird) ──
fetch = find_task("Fetch the LAN share token")
body = str(fetch.get("ansible.builtin.shell", ""))
check("router_lan_client_router_ssh" in body and "router_lan_client_router_fips" in body,
      "token fetch dials BOTH the LAN host and the FIPS mesh fallback")
check("for h in" in body, "token fetch loops over both hosts (mDNS staleness is not fatal)")
check(fetch.get("no_log") is True, "token fetch is no_log (never lands in task output)")

# ── 2. Discovery must see dotfiles and cover home + every profile ───────────
disc = find_task("Discover client config")
f = disc.get("ansible.builtin.find", {})
check(f.get("hidden") is True,
      "find sets hidden: yes (without it .env files are invisible -> strip/token silently no-op)")
check(set(f.get("patterns", [])) == {"config.yaml", ".env"},
      "find covers both config.yaml and .env")

fact = str(find_task("Fix the discovered file lists").get("ansible.builtin.set_fact", {}))
check("_client_env_files" in fact and "union(" in fact,
      "env list unions profiles that carry no .env yet (they would 401 otherwise)")

# ── 3. Repoint + credential must cover every discovered file, not one path ──
repoint_task = find_task("Repoint model.base_url")
repoint = str(repoint_task.get("ansible.builtin.replace", {}))
check("_client_config_files" in str(repoint_task.get("loop", "")),
      "base_url repoint loops over ALL discovered configs")
check("replace:" in repoint or "regexp" in repoint,
      "repoint rewrites base_url via regexp replace")
for taskname in ("Set GLM_API_KEY", "Set GLM_BASE_URL"):
    t = find_task(taskname)
    tbody = str(t.get("ansible.builtin.lineinfile", {}))
    check("_client_env_files" in str(t.get("loop", "")) and "create" in tbody,
          f"{taskname} writes to every client env (create: yes)")

# ── 4. Disarm the failover machinery: env, unit, and state ─────────────────
check("FLEET_ROUTER_FAILOVER_ENABLE=0" in str(find_task("Disarm router-failover-watch")),
      "failover env is disarmed to 0")
watcher = str(find_task("Stop + disable the failover watcher").get("ansible.builtin.shell", ""))
check("disable --now router-failover-watch.service" in watcher,
      "the failover watcher UNIT is stopped + disabled (not only its env)")
pin = str(find_task("Pin the failover state").get("ansible.builtin.copy", {}).get("content", ""))
check('"mode": "tunnel"' in pin,
      "failover state is pinned to tunnel so the */5 proxy-watchdog keeps declining")
check("disable" in str(find_task("Stop + disable any locally-running zai-proxy")),
      "a local zai-proxy is stopped + disabled on the client")

# ── 5. The strip list still covers every upstream z.ai credential form ──────
prefixes = set(defaults.get("router_lan_client_key_prefixes", []))
for key in ("ZAI_OUR_KEY", "ZAI_API_KEY", "Z_AI_API_KEY", "OPENROUTER_API_KEY"):
    check(key in prefixes, f"strip list covers {key}")
check("GLM_API_KEY" not in prefixes,
      "GLM_API_KEY is NOT stripped (it becomes the share token)")

# ── 6. The tunnel fallback must be an address that can actually answer ──────
# History: this default has been wrong twice (a LAN IP that duplicated the
# primary, then a ULA that could never dial because the overlay had no v6). The
# fleet now runs on FIPS and NetBird is not installed at all, so an overlay
# default would be the same mistake a third time. A *.fips name follows the peer
# across address changes and needs no third-party overlay.
check("198.51.100." not in tunnel, "tunnel script declares no NetBird overlay default")
m = re.search(r'FIPS="\$\{CW_ROUTER_FIPS:-([^}]+)\}', tunnel)
check(bool(m), "tunnel script declares a FIPS fallback default")
if m:
    value = m.group(1)
    check(value.endswith(".fips"),
          f"tunnel FIPS default is a mesh name ({value}); a bare LAN IP "
          "duplicates the primary and an overlay IP cannot answer here")
check("REMOTE_PORT:-9098" in tunnel,
      "tunnel far end is the token-authed share port 9098, not raw 9099")

# ── 7. The inventory fallback must be expressible in FIPS terms ────────────
check("198.51.100." not in inventory,
      "inventory carries no NetBird overlay addresses")
inv = re.search(r"router_lan_client_router_fips=fleet@(\S+)", inventory)
check(bool(inv), "inventory sets router_lan_client_router_fips for node-b")
if inv:
    check(inv.group(1).endswith(".fips"),
          f"inventory router fallback is a FIPS name ({inv.group(1)})")

# ── 8. The fallback needs an MTU the underlay can actually carry ────────────
# With NetBird's default 1280 on an underlay that tops out near 1030, every SSH
# packet >~1028 is dropped: the fallback dial connects and then dies with
# "Connection closed by <overlay> port 22". Measured with `ping -M do`.
tasks_raw = open(os.path.join(ROLE, "tasks", "main.yml"), encoding="utf-8").read()
clamp = find_task("NetBird overlay MTU")
check(bool(clamp), "role clamps the overlay MTU for the fallback path")
if clamp:
    check("router_lan_client_netbird_mtu | int" in str(clamp.get("when", "")),
          "the MTU clamp is gated on router_lan_client_netbird_mtu (0 = disabled)")
    check("default.json" in tasks_raw, "the clamp persists into the NetBird profile")
check("router_lan_client_netbird_mtu: 0" in
      open(os.path.join(ROLE, "defaults", "main.yml"), encoding="utf-8").read(),
      "role default leaves a healthy host alone (opt-in per host)")
mtu_inv = re.search(r"router_lan_client_netbird_mtu=(\d+)", inventory)
check(bool(mtu_inv), "inventory sets the measured MTU for node-b")
if mtu_inv:
    check(int(mtu_inv.group(1)) < 1280,
          f"node-b clamps below the NetBird default ({mtu_inv.group(1)})")


# ── 9. The unit must load the env file and the default port must be 9098 ──
env_task = find_task("Seed the tunnel env")
env_content = str(env_task.get("ansible.builtin.copy", {}))
check("CW_ROUTER_REMOTE_PORT={{ router_lan_client_remote_port }}" in env_content,
      "the tunnel env carries the explicit follower port")
unit_task = find_task("Install the tunnel systemd unit")
unit_content = str(unit_task.get("ansible.builtin.copy", {}))
check("EnvironmentFile=-{{ hermes_home }}/scripts/cw-router-tunnel.env" in unit_content,
      "the live unit loads cw-router-tunnel.env")
check(defaults.get("router_lan_client_remote_port") == 9098,
      "the role default port is the :9098 token-authed share sidecar, not the "
      "raw :9099 follower port (which never checks the token this role supplies)")

print()
if failures:
    print(f"{len(failures)} FAILED")
    sys.exit(1)
print("all checks passed")
