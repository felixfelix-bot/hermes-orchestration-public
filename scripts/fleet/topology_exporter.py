#!/usr/bin/env python3
"""topology_exporter.py — live Hermes network topology for Grafana.

Exposes a small, graph-shaped Prometheus metric set so the MT6000 bond
dashboard can draw the physical Hermes network and grey out inactive paths.

Topology (2026-12-20, Hermes site):

  Internet / upstreams
    EnterSSID 192.0.2.2.1   StarGate (Wi-Fi STA)   NR7101 (lan3 cellular)
         |                      |                        |
         v                      v                        v
           +--- GL-MT6000 "OpenMPTCProuter" ---+
           |  lan5/wan4  phy1-sta0/wwan5  lan3/wan3
           |  mqvpn tunnel tun0 10.255.220.11 <-> 10.255.220.1
           |  br-private 192.0.2.50.1 = hermes-lan
           +--------------------------+---------+
                                      |
              tollgate-9BD4 (GL-MT3000)    tollgate-WE84 (COMFAST CF-WR632AX)
                eth0 192.0.2.50.205 WAN      wan: no IP/default
                eth1 192.0.2.98.1 LAN         br-lan 192.0.2.63.1
                  |                             |
            node-f enx6c6e0750c33b           node-f enx9c69d3ca3cfe
             192.0.2.98.201                 192.0.2.63.244

The bond-server (mptcp-hel1, 167.235.218.44) is a public VPS reached through
the MT6000's WAN legs: each active leg creates an MPTCP subflow in the mqvpn
tunnel (tun0 <-> mqvpn0); the server terminates MPTCP and exits to the Internet.

Metrics (all gauges, 1 = up/active, 0 = down/inactive):

  hermes_topology_up{node="node-a"} 1
  hermes_topology_node_up{id="mt6000",label=...,kind=...,group=...} 1
  hermes_topology_edge_up{from=...,to=...,via=...,kind=...,active="1"} 1
  hermes_topology_edge_info{from=...,to=...,via=...,note=...} 1
"""
from __future__ import annotations

import argparse
import os
import re
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PORT = int(os.environ.get("TOPOLOGY_EXPORTER_PORT", "9105"))
DEFAULT_BIND = os.environ.get("TOPOLOGY_EXPORTER_BIND", "")
CACHE_SECONDS = float(os.environ.get("TOPOLOGY_CACHE_SECONDS", "40"))

MT6000_HOST = os.environ.get("TOPOLOGY_MT6000_HOST", "192.0.2.50.1")
MT6000_KEY = os.environ.get("TOPOLOGY_MT6000_KEY", os.path.expanduser("~/.ssh/id_ed25519"))
MT6000_KNOWN = os.environ.get("TOPOLOGY_MT6000_KNOWN_HOSTS", "/tmp/kh-topology-exporter")
ROUTER_9BD4_HOST = os.environ.get("TOPOLOGY_9BD4_HOST", "192.0.2.50.205")
ROUTER_9BD4_KEY = os.environ.get("TOPOLOGY_9BD4_KEY", MT6000_KEY)
ROUTER_WE84_HOST = os.environ.get("TOPOLOGY_WE84_HOST", "192.0.2.63.1")
ROUTER_WE84_KEY = os.environ.get("TOPOLOGY_WE84_KEY", MT6000_KEY)
X280_HOST = os.environ.get("TOPOLOGY_X280_HOST", "node-f.fips")
X280_KEY = os.environ.get("TOPOLOGY_X280_KEY", os.path.expanduser("~/.ssh/id_ed25519"))
X280_USER = os.environ.get("TOPOLOGY_X280_USER", "fleet")


def _ssh(host: str, key: str, script: str, user: str = "root", timeout: int = 10) -> str:
    args = [
        "ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={min(6, timeout)}",
        "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={MT6000_KNOWN}",
        "-o", "LogLevel=ERROR",
    ]
    if key and os.path.exists(key):
        args += ["-i", key]
    args += [f"{user}@{host}", "sh -s"]
    try:
        proc = subprocess.run(args, input=script, text=True, capture_output=True, timeout=timeout)
        return proc.stdout if proc.returncode == 0 else ""
    except Exception:
        return ""


MT6000_SCRIPT = r"""
echo __OMR__
uci show openmptcprouter 2>/dev/null | grep -E '\.state='
echo __MPTCP__
ip -4 mptcp endpoint show 2>/dev/null
echo __NEIGH__
ip neigh show 2>/dev/null | grep -vE 'FAILED|INCOMPLETE'
echo __IW__
iw dev 2>/dev/null | grep -E 'Interface|ssid|type'
echo __IFACE__
for d in lan2 lan3 lan4 lan5 eth1; do printf '%s ' "$d"; cat /sys/class/net/$d/carrier 2>/dev/null || echo -; done
"""

ROUTER_SCRIPT = r"""
echo __HOST__
cat /proc/sys/kernel/hostname 2>/dev/null; cat /tmp/sysinfo/model 2>/dev/null
echo __ADDR__
ip -br -4 addr 2>/dev/null | grep -vE ' DOWN|lo '
echo __ROUTE__
ip route show default 2>/dev/null
echo __NEIGH__
ip neigh show 2>/dev/null | grep -vE 'FAILED|INCOMPLETE'
echo __LINK__
for d in eth0 eth1 wan lan; do printf '%s ' "$d"; cat /sys/class/net/$d/carrier 2>/dev/null || echo -; done
echo __IW__
iw dev 2>/dev/null | grep -E 'Interface|ssid|type'
"""

X280_SCRIPT = r"""
echo __IFACE__
for i in /sys/class/net/*; do
  n=${i##*/}
  case "$n" in lo|docker*|veth*|br-*|fips*) continue;; esac
  c=$(cat "$i/carrier" 2>/dev/null || echo "")
  a=$(ip -br -4 addr show "$n" 2>/dev/null | awk '{print $3}')
  printf '%s %s %s\n' "$n" "${c:-0}" "${a:-}"
done
echo __ROUTE__
ip route show default 2>/dev/null
"""


def _sections(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    cur = None
    for line in (text or "").splitlines():
        if line.startswith("__") and line.endswith("__"):
            cur = line.strip("_")
            out[cur] = ""
        elif cur:
            out[cur] += line + "\n"
    return out


def parse_omr_states(text: str) -> dict[str, str]:
    states: dict[str, str] = {}
    for line in (text or "").splitlines():
        m = re.search(r"\.(\w+)\.state='?([a-z]+)'?", line)
        if m:
            states[m.group(1)] = m.group(2)
    return states


def parse_iw(text: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    for line in (text or "").splitlines():
        m = re.match(r"\s*Interface\s+(\S+)", line)
        if m:
            cur = {"iface": m.group(1)}
            out.append(cur)
        elif cur is not None:
            m = re.match(r"\s*ssid\s+(.+)$", line)
            if m:
                cur["ssid"] = m.group(1).strip()
            m = re.match(r"\s*type\s+(\S+)", line)
            if m:
                cur["type"] = m.group(1)
    return out


def parse_addr(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        m = re.match(r"(\S+)\s+\S+\s+(\d+\.\d+\.\d+\.\d+(?:/\d+)?)", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


class Node:
    def __init__(self, nid, label, up, note="", group="", kind="node"):
        self.id, self.label, self.up, self.note = nid, label, bool(up), note
        self.group, self.kind = group, kind


class Edge:
    def __init__(self, src, dst, via, kind, up, active, note=""):
        self.src, self.dst, self.via, self.kind = src, dst, via, kind
        self.up, self.active, self.note = bool(up), bool(active), note


def _esc(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def _has_ip(addr_map: dict, ip: str) -> bool:
    """True when any interface address in addr_map is the given IP."""
    return any(str(v).split("/")[0] == ip for v in (addr_map or {}).values())


def _ssh_we84_via_node-f() -> str:
    """Probe WE84 through node-f (node-a has no route to 192.0.2.63.0/24)."""
    try:
        via_x = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
             "-o", "StrictHostKeyChecking=accept-new", "-o", "LogLevel=ERROR",
             "-o", "UserKnownHostsFile=/tmp/kh-topology-exporter",
             "-i", X280_KEY, f"{X280_USER}@{X280_HOST}",
             f"ssh -o BatchMode=yes -o ConnectTimeout=4 -o StrictHostKeyChecking=accept-new "
             f"-o UserKnownHostsFile=/dev/null -i ~/.ssh/id_ed25519 root@{ROUTER_WE84_HOST} 'sh -s'"],
            input=ROUTER_SCRIPT, text=True, capture_output=True, timeout=12)
        return via_x.stdout if via_x.returncode == 0 else ""
    except Exception:
        return ""


def collect() -> str:
    """Probe the live network and render Prometheus text."""
    nodes: list[Node] = []
    edges: list[Edge] = []

    # --- MT6000 (OpenMPTCProuter) -----------------------------------------
    mt = _sections(_ssh(MT6000_HOST, MT6000_KEY, MT6000_SCRIPT))
    mt_up = bool(mt)
    mt_omr = parse_omr_states(mt.get("OMR", ""))
    mt_mptcp = mt.get("MPTCP", "").strip()
    mt_iw = parse_iw(mt.get("IW", ""))
    mt_iface = {}
    _toks = mt.get("IFACE", "").split()
    for _i in range(0, len(_toks) - 1, 2):
        mt_iface[_toks[_i]] = _toks[_i + 1]

    nodes.append(Node("mt6000", "GL-MT6000 OpenMPTCProuter", mt_up,
                      "br-private 192.0.2.50.1 (hermes-lan)", "core", "router"))

    # Upstreams: EnterSSID (lan5/wan4), StarGate (phy1-sta0/wwan5),
    # NR7101 (lan3/wan3), optional sta24 (phy0-sta0/wwan24).
    upstreams = [
        ("enterssid", "EnterSSID 192.0.2.2.1", "wan4", "lan5", "192.0.2.2.6"),
        ("stargate", "StarGate (Wi-Fi STA)", "wwan5", "phy1-sta0", ""),
        ("nr7101", "NR7101 cellular", "wan3", "lan3", ""),
        ("sta24", "StarGate alt (sta24)", "wwan24", "phy0-sta0", ""),
    ]
    for uid, ulabel, wan, dev, ip in upstreams:
        up = bool(mt_up and mt_omr.get(wan, "down") == "up")
        if uid == "stargate":
            assoc = next((i for i in mt_iw if i.get("iface") == "phy1-sta0"), {})
            up = up and bool(assoc.get("ssid"))
            if assoc.get("ssid"):
                ulabel = f"StarGate (Wi-Fi STA, {assoc['ssid']})"
        if uid == "enterssid":
            up = up and mt_iface.get("lan5", "0") == "1"
        nodes.append(Node(uid, ulabel, up, f"{dev}/{wan} {ip}".strip(), "upstream", "upstream"))
        edges.append(Edge("mt6000", uid, f"{dev}/{wan}", "wan", up, up, f"table {wan}"))

    # Bond-server path: the MT6000 reaches the public VPS through the WAN legs;
    # a subflow is active when at least one MPTCP endpoint exists.
    mptcp_devs = re.findall(r"dev\s+(\S+)", mt_mptcp)
    bond_up = mt_up and bool(mptcp_devs)
    nodes.append(Node("bond-server", "mptcp-hel1 bond-server", bond_up,
                      "167.235.218.44 mqvpn0 10.255.220.1", "core", "bond-server"))
    edges.append(Edge("mt6000", "bond-server", "tun0→mqvpn0", "bond", bond_up, bond_up,
                      f"MPTCP {','.join(mptcp_devs) or 'none'}"))
    internet_up = bond_up or any(e.up for e in edges if e.kind == "wan")
    nodes.append(Node("internet", "Internet", internet_up, "", "upstream", "cloud"))
    edges.append(Edge("bond-server", "internet", "eth0", "internet", bond_up, bond_up))

    # --- hermes-lan downstream -------------------------------------------
    lanes = [n for n in mt_iw if n.get("ssid") == "hermes-lan"]
    hl_up = mt_up and (bool(lanes) or mt_iface.get("eth1", "0") == "1")
    edges.append(Edge("mt6000", "hermes-lan", "br-private/eth1+phy0-ap0", "lan",
                      hl_up, hl_up, "192.0.2.50.0/24"))
    nodes.append(Node("hermes-lan", "hermes-lan switch / AP", hl_up,
                      "br-private 192.0.2.50.1", "lan", "switch"))

    # --- tollgate-9BD4 (GL-MT3000) ---------------------------------------
    r9 = _sections(_ssh(ROUTER_9BD4_HOST, ROUTER_9BD4_KEY, ROUTER_SCRIPT))
    r9_up = bool(r9)
    r9_addr = parse_addr(r9.get("ADDR", ""))
    r9_iw = parse_iw(r9.get("IW", ""))
    nodes.append(Node("tollgate-9bd4", "tollgate-9BD4 GL-MT3000", r9_up,
                      " ".join(f"{k}:{v}" for k, v in list(r9_addr.items())[:4]), "lab", "router"))
    edges.append(Edge("hermes-lan", "tollgate-9bd4", "eth0 192.0.2.50.205", "lan",
                      r9_up, r9_up))
    sta9 = next((i for i in r9_iw if i.get("type") == "managed"), {})
    sta9_up = r9_up and bool(sta9.get("ssid"))
    nodes.append(Node("tollgate-9bd4-sta", f"9BD4 STA → {sta9.get('ssid') or 'none'}",
                      sta9_up, sta9.get("ssid", ""), "lab", "wifi"))
    edges.append(Edge("tollgate-9bd4", "tollgate-9bd4-sta", "phy0-sta0", "wifi", sta9_up, sta9_up))
    r9_lan_ok = r9_up and _has_ip(r9_addr, "192.0.2.98.1")
    edges.append(Edge("tollgate-9bd4", "node-f-lan98", "eth1 192.0.2.98.1", "lan",
                      r9_lan_ok, r9_lan_ok))

    # --- tollgate-WE84 (COMFAST CF-WR632AX) -------------------------------
    # WE84 sits on node-f's 192.0.2.63.0/24 NIC (enx9c69d3ca3cfe); node-a does
    # not route there (its 192.0.2.63.1 goes via the MT6000 and fails), so probe
    # it through node-f first and only fall back to a direct probe.
    we = _sections(_ssh_we84_via_node-f())
    if not we:
        we = _sections(_ssh(ROUTER_WE84_HOST, ROUTER_WE84_KEY, ROUTER_SCRIPT))
    we_up = bool(we)
    we_addr = parse_addr(we.get("ADDR", ""))
    we_route = we.get("ROUTE", "").strip()
    we_has_wan = bool(we_route) or any(k == "wan" for k in we_addr)
    nodes.append(Node("tollgate-we84", "tollgate-WE84 CF-WR632AX", we_up,
                      " ".join(f"{k}:{v}" for k, v in list(we_addr.items())[:3]), "lab", "router"))
    nodes.append(Node("tollgate-we84-wan", "WE84 WAN", we_has_wan,
                      we_route or "no IP / no default", "lab", "upstream"))
    # The WAN-side link is inactive while WE84 has no IP/default.
    edges.append(Edge("hermes-lan", "tollgate-we84", "wan", "lan", we_has_wan, we_has_wan))
    we_lan_ok = we_up and _has_ip(we_addr, "192.0.2.63.1")
    edges.append(Edge("tollgate-we84", "node-f-lan63", "br-lan 192.0.2.63.1", "lan",
                      we_lan_ok, we_lan_ok))

    # --- node-f (FIPS reachable, reports its own NICs) -----------------------
    xs = _sections(_ssh(X280_HOST, X280_KEY, X280_SCRIPT, user=X280_USER))
    x_up = bool(xs)
    ifaces = {}
    for line in xs.get("IFACE", "").splitlines():
        p = line.split()
        if len(p) >= 2:
            ifaces[p[0]] = {"carrier": p[1], "addr": p[2] if len(p) > 2 else ""}
    nodes.append(Node("node-f", "node-f", x_up, "fips0 / wlp59s0 192.0.2.2.12", "lab", "host"))
    for iid, dev, efrom, eto, kind in (
        ("node-f-lan98", "enx6c6e0750c33b", "node-f", "node-f-lan98", "nic"),
        ("node-f-lan63", "enx9c69d3ca3cfe", "node-f", "node-f-lan63", "nic"),
    ):
        info = ifaces.get(dev, {})
        up = x_up and info.get("carrier") == "1"
        nodes.append(Node(iid, f"node-f {dev}", up, info.get("addr", ""), "lab", "nic"))
        edges.append(Edge(efrom, eto, dev, kind, up, up, info.get("addr", "")))
    wifi = ifaces.get("wlp59s0", {})
    wup = x_up and wifi.get("carrier") == "1"
    edges.append(Edge("node-f", "enterssid", "wlp59s0", "wifi", wup, wup, wifi.get("addr", "")))

    # --- render ------------------------------------------------------------
    lines: list[str] = []
    add = lines.append
    add("# HELP hermes_topology_up Collector liveness")
    add("# TYPE hermes_topology_up gauge")
    add('hermes_topology_up{node="node-a"} 1')
    add("# HELP hermes_topology_node_up Topology node reachable (1) or not (0)")
    add("# TYPE hermes_topology_node_up gauge")
    for n in nodes:
        add(f'hermes_topology_node_up{{id="{_esc(n.id)}",label="{_esc(n.label)}",'
            f'kind="{n.kind}",group="{n.group}"}} {1 if n.up else 0}')
        add(f'hermes_topology_node_info{{id="{_esc(n.id)}",note="{_esc(n.note)}"}} 1')
    add("# HELP hermes_topology_edge_up Topology edge state (1 up/active, 0 inactive)")
    add("# TYPE hermes_topology_edge_up gauge")
    for e in edges:
        add(f'hermes_topology_edge_up{{from="{_esc(e.src)}",to="{_esc(e.dst)}",'
            f'via="{_esc(e.via)}",kind="{e.kind}",active="{1 if e.active else 0}"}} '
            f'{1 if e.up else 0}')
        if e.note:
            add(f'hermes_topology_edge_info{{from="{_esc(e.src)}",to="{_esc(e.dst)}",'
                f'via="{_esc(e.via)}",note="{_esc(e.note)}"}} 1')
    return "\n".join(lines) + "\n"


_CACHE = {"at": 0.0, "body": ""}


def cached_body() -> str:
    now = time.time()
    if now - float(_CACHE["at"]) >= CACHE_SECONDS or not _CACHE["body"]:
        try:
            _CACHE["body"] = collect()
        except Exception as exc:  # noqa: BLE001
            _CACHE["body"] = f'hermes_topology_up{{node="node-a"}} 0\n# error: {exc}\n'
        _CACHE["at"] = now
    return str(_CACHE["body"])


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path not in ("/metrics", "/"):
            self.send_error(404)
            return
        body = cached_body().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="print one scrape and exit")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--bind", default=DEFAULT_BIND)
    args = parser.parse_args(argv)
    if args.once:
        sys.stdout.write(collect())
        return 0
    if ":" in (args.bind or ""):
        class V6Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6

            def server_bind(self) -> None:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                super().server_bind()

        server = V6Server((args.bind, args.port), Handler)
    else:
        server = ThreadingHTTPServer((args.bind or "0.0.0.0", args.port), Handler)
    print(f"topology exporter listening on {args.bind or '0.0.0.0'}:{args.port}",
          file=sys.stderr, flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
