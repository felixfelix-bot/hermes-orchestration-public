#!/usr/bin/env python3
"""MT6000 bond metrics exporter (runs on node-f).

Binds to the node-f fips0 IPv6 address only: no public listener. VictoriaMetrics
on node-c scrapes it as node-f.fips:9101.

The exporter shells out to the MT6000 and the NR7101 over SSH. It caches the
collected text for a few seconds so a 30 s scrape interval does not start a new
SSH storm on every request.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MT6000_HOST = os.environ.get("MT6000_HOST", "192.0.2.50.1")
MT6000_KEY = os.environ.get("MT6000_KEY", os.path.expanduser("~/.ssh/id_ed25519"))
MT6000_KNOWN = os.environ.get("MT6000_KNOWN_HOSTS", "/tmp/kh-mt6000-exporter")
NR7101_HOST = os.environ.get("NR7101_HOST", "192.0.2.1.1")
NR7101_KEY = os.environ.get("NR7101_KEY", os.path.expanduser("~/.ssh/id_ed25519"))
NR7101_KNOWN = os.environ.get("NR7101_KNOWN_HOSTS", os.path.expanduser("~/.ssh/known_hosts_nr7101"))
PORT = int(os.environ.get("EXPORTER_PORT", "9101"))
BIND = os.environ.get("EXPORTER_BIND", "")  # optional override, e.g. 127.0.0.1
CACHE_SECONDS = float(os.environ.get("EXPORTER_CACHE_SECONDS", "12"))

MT_SCRIPT = r"""
echo __ENDPOINTS__
ip -4 mptcp endpoint 2>/dev/null
echo __OMR__
uci show openmptcprouter 2>/dev/null | grep -E '\.(state|local_ipv4|multipath|metric)='
echo __NETDEV__
cat /proc/net/dev 2>/dev/null
echo __ETHTOOL__
for d in lan3 lan5; do
  printf '%s ' "$d"
  ethtool "$d" 2>/dev/null | awk '/Speed:/{print $2}'
done
echo __IWSTA__
iwinfo phy1-sta0 info 2>/dev/null | grep -E 'Bit Rate|Signal'
echo __PING__
for d in lan3 lan5 phy1-sta0; do
  out="$(ping -I "$d" -c 2 -W 1 1.1.1.1 2>/dev/null)"
  loss="$(printf '%s\n' "$out" | sed -n 's/.* \([0-9][0-9]*\)% packet loss.*/\1/p' | head -1)"
  rtt="$(printf '%s\n' "$out" | sed -n 's/.*round-trip min\/avg\/max = [^/]*\/\([^/]*\)\/.*/\1/p; s/.*rtt min\/avg\/max\/mdev = [^/]*\/\([^/]*\)\/.*/\1/p' | head -1)"
  echo "$d ${loss:-100} ${rtt:-0}"
done
echo __IWAP__
iw dev phy0-ap0 station dump 2>/dev/null | grep -E 'Station |signal:|tx bitrate:|rx bitrate:|expected throughput'
echo __MPTCP__
_used="$(ss -Mai 2>/dev/null | grep -oE 'local_addr_used:[0-9]+' | awk -F: '{print $2}' | sort -n | tail -1)"
[ -n "$_used" ] && echo "local_addr_used:$_used"
nstat -az 2>/dev/null | grep -E 'MPTcpExtMPJoinSynAckRx|MPTcpExtMPJoinSynTx'
echo __CPU__
head -1 /proc/stat
grep -E 'MemTotal|MemAvailable' /proc/meminfo
echo __LOAD__
cat /proc/loadavg 2>/dev/null
echo __EVENTS__
tail -40 /tmp/omr-events/events.log 2>/dev/null
"""

NR_SCRIPT = r"""
echo __NETDEV__
cat /proc/net/dev 2>/dev/null
"""

DEVICE_FOR_LEG = {
    "wan3": "lan3",
    "wan4": "lan5",
    "wwan5": "phy1-sta0",
    "wwan24": "phy0-sta0",
}
WATCH_DEVS = ("lan3", "lan5", "phy1-sta0", "tun0")


def ssh(host: str, key: str, known: str, script: str, timeout: int = 12) -> str:
    args = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={min(8, timeout)}",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={known}",
    ]
    if os.path.exists(key):
        args += ["-i", key]
    args += [f"root@{host}", "sh -s"]
    try:
        p = subprocess.run(
            args, input=script, text=True, capture_output=True, timeout=timeout
        )
        if p.returncode != 0:
            return ""
        return p.stdout
    except Exception:
        return ""


def fips_address() -> str:
    try:
        out = subprocess.check_output(
            ["ip", "-6", "-o", "addr", "show", "fips0"], text=True, timeout=5
        )
    except Exception:
        return ""
    for line in out.splitlines():
        parts = line.split()
        if "inet6" in parts:
            addr = parts[parts.index("inet6") + 1].split("/")[0]
            if addr.startswith("fd"):
                return addr
    return ""


def parse_netdev(text: str) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        iface = iface.strip()
        fields = rest.split()
        if len(fields) < 16:
            continue
        try:
            out[iface] = (int(fields[0]), int(fields[8]))
        except ValueError:
            continue
    return out


def parse_omr(text: str) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        m = re.match(r"openmptcprouter\.([^.]+)\.([^=]+)=(.*)", line)
        if not m:
            continue
        leg, field, val = m.group(1), m.group(2), m.group(3).strip("'\"")
        out.setdefault(leg, {})[field] = val
    return out


def parse_events(text: str) -> dict[str, dict[str, float]]:
    last: dict[str, dict[str, float]] = {}
    for line in text.splitlines():
        try:
            ev = json.loads(line)
        except Exception:
            continue
        iface = ev.get("interface")
        if not iface:
            continue
        last[iface] = {
            "latency": float(ev.get("latency") or 0),
            "loss": float(ev.get("loss") or 0),
        }
    return last


def parse_ap_clients(text: str) -> dict[str, dict[str, float]]:
    clients: dict[str, dict[str, float]] = {}
    cur = None
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"Station ([0-9a-f:]{17})", line)
        if m:
            cur = m.group(1)
            clients.setdefault(cur, {})
            continue
        if cur is None:
            continue
        m = re.match(r"signal:\s*(-?[0-9.]+)", line)
        if m:
            clients[cur]["signal"] = float(m.group(1))
        m = re.match(r"tx bitrate:\s*([0-9.]+)", line)
        if m:
            clients[cur]["tx"] = float(m.group(1))
        m = re.match(r"rx bitrate:\s*([0-9.]+)", line)
        if m:
            clients[cur]["rx"] = float(m.group(1))
    return clients


_PREV_CPU = None


def collect() -> str:
    global _PREV_CPU
    mt = ssh(MT6000_HOST, MT6000_KEY, MT6000_KNOWN, MT_SCRIPT)
    nr = ssh(NR7101_HOST, NR7101_KEY, NR7101_KNOWN, NR_SCRIPT, timeout=8)
    up = 1 if mt.strip() else 0
    sections: dict[str, str] = {}
    current = None
    for line in mt.splitlines():
        if line.startswith("__") and line.endswith("__"):
            current = line.strip("_")
            sections[current] = ""
            continue
        if current:
            sections[current] += line + "\n"

    lines: list[str] = []
    add = lines.append

    add("# HELP mt6000_exporter_up 1 when the MT6000 scrape succeeded")
    add("# TYPE mt6000_exporter_up gauge")
    add(f"mt6000_exporter_up {up}")

    endpoints = [l for l in sections.get("ENDPOINTS", "").splitlines() if l.strip()]
    add("# HELP mt6000_mptcp_endpoints Configured MPTCP endpoints")
    add("# TYPE mt6000_mptcp_endpoints gauge")
    add(f"mt6000_mptcp_endpoints {len(endpoints)}")
    backup = sum(1 for l in endpoints if "backup" in l)
    add("# HELP mt6000_mptcp_endpoints_backup Endpoints marked backup")
    add("# TYPE mt6000_mptcp_endpoints_backup gauge")
    add(f"mt6000_mptcp_endpoints_backup {backup}")
    for l in endpoints:
        m = re.search(r"dev (\S+)", l)
        if not m:
            continue
        dev = m.group(1)
        b = 1 if "backup" in l else 0
        add(f'mt6000_mptcp_endpoint{{dev="{dev}",backup="{b}"}} 1')

    omr = parse_omr(sections.get("OMR", ""))
    for leg, fields in omr.items():
        dev = DEVICE_FOR_LEG.get(leg)
        if not dev:
            continue
        state = 1 if fields.get("state") == "up" else 0
        add(f'mt6000_leg_up{{leg="{leg}",device="{dev}"}} {state}')
        if fields.get("local_ipv4"):
            add(f'mt6000_leg_info{{leg="{leg}",device="{dev}",ip="{fields["local_ipv4"]}",multipath="{fields.get("multipath","")}"}} 1')

    netdev = parse_netdev(sections.get("NETDEV", ""))
    for dev in WATCH_DEVS:
        if dev not in netdev:
            continue
        rx, tx = netdev[dev]
        add(f'mt6000_leg_rx_bytes_total{{device="{dev}"}} {rx}')
        add(f'mt6000_leg_tx_bytes_total{{device="{dev}"}} {tx}')

    for line in sections.get("ETHTOOL", "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        dev, speed = parts
        m = re.match(r"([0-9]+)", speed)
        if m:
            add(f'mt6000_link_speed_mbps{{device="{dev}"}} {m.group(1)}')

    iwsta = sections.get("IWSTA", "")
    m = re.search(r"Bit Rate:\s*([0-9.]+)", iwsta)
    if m:
        add(f'mt6000_wifi_bitrate_mbps{{device="phy1-sta0"}} {m.group(1)}')

    for mac, vals in parse_ap_clients(sections.get("IWAP", "")).items():
        if "tx" in vals:
            add(f'mt6000_ap_client_tx_bitrate_mbps{{mac="{mac}"}} {vals["tx"]}')
        if "rx" in vals:
            add(f'mt6000_ap_client_rx_bitrate_mbps{{mac="{mac}"}} {vals["rx"]}')
        if "signal" in vals:
            add(f'mt6000_ap_client_signal_dbm{{mac="{mac}"}} {vals["signal"]}')

    mptcp = sections.get("MPTCP", "")
    used = [int(x) for x in re.findall(r"local_addr_used:(\d+)", mptcp)]
    if used:
        add(f"mt6000_mptcp_local_addr_used_max {max(used)}")
    m = re.search(r"MPTcpExtMPJoinSynAckRx\s+(\d+)", mptcp)
    if m:
        add(f"mt6000_mptcp_join_synack_rx_total {m.group(1)}")

    cpu = sections.get("CPU", "")
    cpu_line = next((l for l in cpu.splitlines() if l.startswith("cpu ")), "")
    if cpu_line:
        try:
            vals = [int(x) for x in cpu_line.split()[1:9]]
            total = sum(vals)
            idle = vals[3] + vals[4]
            busy = total - idle
            if _PREV_CPU is not None:
                dt = total - _PREV_CPU[0]
                db = busy - _PREV_CPU[1]
                ratio = (db / dt) if dt > 0 else 0.0
            else:
                ratio = (busy / total) if total else 0.0
            _PREV_CPU = (total, busy)
            add(f"mt6000_cpu_busy_ratio {ratio:.6f}")
        except (ValueError, IndexError):
            pass
    mem_total = mem_avail = 0
    for line in cpu.splitlines():
        if line.startswith("MemTotal:"):
            mem_total = int(line.split()[1]) * 1024
        elif line.startswith("MemAvailable:"):
            mem_avail = int(line.split()[1]) * 1024
    if mem_total:
        add(f"mt6000_memory_used_ratio {1.0 - (mem_avail / mem_total):.6f}")

    load = sections.get("LOAD", "").split()
    if load:
        add(f"mt6000_load1 {load[0]}")

    for line in sections.get("PING", "").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        device, loss, rtt = parts[0], parts[1], parts[2]
        leg = DEVICE_FOR_LEG.get(device, device)
        add(
            f'mt6000_leg_latency_ms{{leg="{leg}",device="{device}"}} {rtt}'
        )
        add(
            f'mt6000_leg_loss_pct{{leg="{leg}",device="{device}"}} {loss}'
        )

    nr_sections: dict[str, str] = {}
    current = None
    for line in nr.splitlines():
        if line.startswith("__") and line.endswith("__"):
            current = line.strip("_")
            nr_sections[current] = ""
            continue
        if current:
            nr_sections[current] += line + "\n"
    nr_net = parse_netdev(nr_sections.get("NETDEV", ""))
    if "usb0" in nr_net:
        rx, tx = nr_net["usb0"]
        add(f"nr7101_usb0_rx_bytes_total {rx}")
        add(f"nr7101_usb0_tx_bytes_total {tx}")

    return "\n".join(lines) + "\n"


class Cache:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ts = 0.0
        self.body = "mt6000_exporter_up 0\n"

    def get(self) -> str:
        with self.lock:
            now = time.time()
            if now - self.ts >= CACHE_SECONDS:
                self.body = collect()
                self.ts = now
            return self.body


CACHE = Cache()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health"):
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if not self.path.startswith("/metrics"):
            self.send_response(404)
            self.end_headers()
            return
        body = CACHE.get().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


class V6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def main() -> int:
    if BIND:
        addr = BIND
    else:
        addr = ""
        while not addr:
            addr = fips_address()
            if not addr:
                print("waiting for fips0 address", file=sys.stderr, flush=True)
                time.sleep(5)
    if ":" in addr:
        server = V6Server((addr, PORT), Handler)
    else:
        server = ThreadingHTTPServer((addr, PORT), Handler)
    print(f"mt6000 exporter listening on [{addr}]:{PORT}", file=sys.stderr, flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
