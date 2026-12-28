#!/usr/bin/env python3
"""fleet_heartbeat.py — publish this node's capacity for the two-node Hermes fleet.

Reads a small config (~/.hermes/bot/fleet.json), collects host metrics, writes
~/.hermes/bot/fleet_heartbeat.json, and (with --push) copies it to each peer's
~/.hermes/bot/peers/<node>.json over the existing SSH trust.

Pure stdlib. Never raises on a missing metric; each field falls back to a safe
default. See docs/PLAN-fleet-dispatch.md (D-121).

Usage:
  fleet_heartbeat.py                 # collect + write local heartbeat
  fleet_heartbeat.py --push          # also copy to every configured peer
  fleet_heartbeat.py --push --strict  # exit 1 if any peer push fails
  fleet_heartbeat.py --json          # print the heartbeat to stdout
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
BOT = HOME / ".hermes" / "bot"
CONFIG = BOT / "fleet.json"
OUT = BOT / "fleet_heartbeat.json"
PEER_DIR = BOT / "peers"
# Overall wall-clock budget for one --push run. The systemd unit is a long-lived
# oneshot; without a deadline a single unreachable peer (LAN->FIPS->NetBird, 8s
# connect each, plus a file write per peer) can keep the unit `activating` and
# stall the OnUnitActiveSec timer entirely (observed 2026-10-06). Peers not
# reached inside the budget are recorded failed and retried next tick.
PUSH_BUDGET_S = int(os.environ.get("HERMES_HEARTBEAT_BUDGET_S", "60"))
# Per-attempt timeouts: connect fast, write fast; a slow peer is skipped, not waited on.
SSH_CONNECT_TIMEOUT_S = int(os.environ.get("HERMES_HEARTBEAT_CONNECT_TIMEOUT_S", "5"))
SSH_WRITE_TIMEOUT_S = int(os.environ.get("HERMES_HEARTBEAT_WRITE_TIMEOUT_S", "10"))


def _run(cmd: list[str], timeout: int = 10) -> str:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        ).stdout.strip()
    except Exception:
        return ""


def _read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default if default is not None else {}


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1))
    tmp.replace(path)


def _stamp_payload(payload: dict, now: float | None = None) -> dict:
    """Return a copy with a fresh ``ts``/``iso``.

    A push can take up to PUSH_BUDGET_S. Stamping each peer copy at send time
    (and the local copy after the push) keeps the heartbeat fresh for
    ``fleet_root`` instead of ageing out during the transfer.
    """
    ts = int(now if now is not None else time.time())
    out = dict(payload)
    out["ts"] = ts
    out["iso"] = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))
    return out


def _meminfo() -> dict:
    data: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            try:
                data[key.strip()] = int(rest.split()[0])  # kB
            except (IndexError, ValueError):
                continue
    except Exception:
        pass
    return data


def load_config() -> tuple[str, str, list[dict], dict]:
    cfg = _read_json(CONFIG, {})
    node = cfg.get("node") or socket.gethostname()
    role = cfg.get("role", "worker")
    peers = cfg.get("peers", []) or []
    caps = cfg.get("caps", {}) or {}
    return node, role, peers, caps


def hermes_version() -> str:
    candidates = [
        shutil.which("hermes"),
        str(HOME / ".hermes/hermes-agent/venv/bin/hermes"),
        str(HOME / ".local/bin/hermes"),
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            out = _run([cand, "--version"])
            if out:
                return out.splitlines()[0]
    return ""


def node_pubkey() -> str:
    """This node's ops x-only pubkey hex (Phase U node id + responder election).

    Prefer the sibling `.npub` written by role 19-ops-identity (no external
    dependency), then derive with `cryptography`, then fall back to `nak`.
    """
    ops = _read_json(BOT / "hermes_ops.json", {}) or {}
    p = ops.get("node_nsec")
    if not p:
        return ""
    nsec = Path(os.path.expanduser(p))
    if not nsec.exists():
        return ""
    npub = nsec.with_suffix(".npub")
    if npub.exists():
        val = npub.read_text().strip()
        if len(val) == 64:
            return val
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
        k = ec.derive_private_key(int(nsec.read_text().strip(), 16), ec.SECP256K1())
        return k.public_key().public_numbers().x.to_bytes(32, "big").hex()
    except Exception:  # noqa: BLE001
        pass
    nak = next((c for c in [os.path.expanduser("~/.local/bin/nak"),
                            "/usr/local/bin/nak", "/usr/bin/nak"]
                if Path(c).exists()), "nak")
    return _run([nak, "key", "public", nsec.read_text().strip()], timeout=15)


def hermes_node_id() -> str:
    """FIPS-style node id: first 16 bytes of SHA-256(x-only ops pubkey) (Phase U)."""
    pk = node_pubkey().strip()
    try:
        return hashlib.sha256(bytes.fromhex(pk)).hexdigest()[:32]
    except ValueError:
        return ""


def fips_addr() -> str:
    """This node's FIPS mesh IPv6 (fips0 global), for root-forwarding (Phase U)."""
    out = _run(["ip", "-6", "-o", "addr", "show", "dev", "fips0", "scope", "global"], timeout=5)
    for tok in out.split():
        if tok.startswith("fd") and "/" in tok:
            return tok.split("/")[0]
    return ""


def _root_status() -> dict:
    """Hermes-root election status (Phase U); fail-soft to a non-root default."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import fleet_root  # type: ignore
        return fleet_root.status()
    except Exception as exc:  # noqa: BLE001
        return {"is_root": False, "fresh_count": 1, "error": str(exc)}


def _static_cap_for(caps: dict, root_status: dict) -> int:
    """Root-aware dispatched-worker cap (Phase U4); fail-soft to the raw cap."""
    base = int(caps.get("static_cap", 3))
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import fleet_root  # type: ignore
        return fleet_root.effective_cap(
            bool(root_status.get("is_root")),
            int(root_status.get("fresh_count", 1)),
            base,
            int(caps.get("root_offload_max", 0)),
        )
    except Exception:  # noqa: BLE001
        return base


def _pressure_block(caps: dict, static_cap: int | None = None) -> dict:
    """Compute the Kalman-smoothed adaptive worker cap for this node."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import pressure  # type: ignore
        return pressure.evaluate(static_cap=int(caps.get("static_cap", 3) if static_cap is None else static_cap))
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc), "can_dispatch": True, "smoothed_cap": None}


def collect(node: str, role: str, caps: dict | None = None) -> dict:
    caps = caps or {}
    root_st = _root_status()
    static_cap = _static_cap_for(caps, root_st)
    pressure = _pressure_block(caps, static_cap)
    mem = _meminfo()
    total_kb = mem.get("MemTotal", 0)
    avail_kb = mem.get("MemAvailable", mem.get("MemFree", 0))
    swap_total_kb = mem.get("SwapTotal", 0)
    swap_free_kb = mem.get("SwapFree", 0)
    try:
        load1, load5, load15 = os.getloadavg()
    except OSError:
        load1 = load5 = load15 = 0.0
    try:
        du = shutil.disk_usage(str(HOME))
        disk_free_gb = round(du.free / 1e9, 1)
        disk_total_gb = round(du.total / 1e9, 1)
        disk_free_pct = round(100.0 * du.free / du.total, 1) if du.total else 0.0
    except Exception:
        disk_free_gb = disk_total_gb = disk_free_pct = 0.0
    # Inode pressure (2026-10-06 node-g hit 100% inodes at 69% disk). Reported so
    # resource_gate can hold dispatch before files run out of room to exist.
    try:
        sv = os.statvfs(str(HOME))
        inode_used_pct = (
            round(100.0 * (sv.f_files - sv.f_ffree) / sv.f_files, 1)
            if sv.f_files else 0.0
        )
    except Exception:
        inode_used_pct = 0.0
    zai = _read_json(BOT / "zai_state.json", {})
    try:
        workers = int(_run(["pgrep", "-fc", "work kanban task"]) or 0)
    except ValueError:
        workers = 0
    nproc = os.cpu_count() or 1
    return {
        "node": node,
        "role": role,
        "hostname": socket.gethostname(),
        "pubkey": node_pubkey(),
        "hermes_node_id": hermes_node_id(),
        "fips_addr": fips_addr(),
        "ts": int(time.time()),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "nproc": nproc,
        "load1": round(load1, 2),
        "load5": round(load5, 2),
        "load15": round(load15, 2),
        "load1_per_cpu": round(load1 / nproc, 2),
        "mem_total_mb": total_kb // 1024,
        "mem_available_mb": avail_kb // 1024,
        "mem_available_pct": round(100.0 * avail_kb / total_kb, 1) if total_kb else 0.0,
        "swap_total_mb": swap_total_kb // 1024,
        "swap_used_mb": (swap_total_kb - swap_free_kb) // 1024,
        "disk_free_gb": disk_free_gb,
        "disk_total_gb": disk_total_gb,
        "disk_free_pct": disk_free_pct,
        "inode_used_pct": inode_used_pct,
        "hermes_workers": workers,
        "router": {
            "throttle": bool(zai.get("throttle")),
            "quota_pause": bool(zai.get("quota_pause")),
            "session_pct": zai.get("session_pct", 0),
            "token_pct": zai.get("token_pct", 0),
            "ok": bool(zai.get("ok", True)),
        },
        "hermes_version": hermes_version(),
        "is_root": bool(root_st.get("is_root")),
        "fresh_count": root_st.get("fresh_count"),
        "static_cap_effective": static_cap,
        "active_cap": pressure.get("smoothed_cap"),
        "pressure": pressure,
    }


def _ssh_base(key: str | None) -> list[str]:
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT_S}",
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2",
    ]
    if key:
        cmd += ["-i", os.path.expanduser(key)]
    return cmd


def _classify(host: str) -> str:
    """Label a peer address by link type.

    Preference order (Phase V3.2): LAN > FIPS > NetBird > other — keep fleet
    traffic off the metered WAN wherever a local path exists.
    """
    if host.startswith("192.0.2.") or host.endswith(".local"):
        return "lan"
    if host.startswith("fd") and ":" in host:
        return "fips"
    if host.startswith("198.51.100."):
        return "netbird"
    return "other"


_LINK_RANK = {"lan": 0, "fips": 1, "netbird": 2, "other": 3}

# "other" is a PUBLIC address, i.e. the metered uplink. Falling back to it is
# sometimes necessary, but it must never be SILENT: the heartbeat runs under a
# `no_agent` cron whose stderr is discarded, so an unnoticed fallback burns
# metered data invisibly (measured 2026-10-18: 7.17 GB/h).
METERED_FALLBACK_LOG = "fleet_metered_fallbacks.jsonl"


def _forbid_metered() -> bool:
    """True when the operator refuses to send over the metered uplink at all.

    Set FLEET_HEARTBEAT_FORBID_METERED=1 on a metered node to prefer a missed
    heartbeat over spending data. The push is skipped rather than downgraded.
    """
    return os.environ.get("FLEET_HEARTBEAT_FORBID_METERED", "").strip() in ("1", "true", "yes")


def _config_blocked(peer: str, errors: list[str]) -> None:
    """Record that a peer was NOT routed because its metering policy is invalid."""
    try:
        rec = {"ts": time.time(), "peer": peer, "reason": "config_blocked",
               "errors": errors}
        with (BOT / METERED_FALLBACK_LOG).open("a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    print(f"[fleet-heartbeat] CONFIG BLOCKED: peer {peer} not routed — invalid "
          f"metering metadata", file=sys.stderr)


def _no_candidate(peer: str) -> None:
    """Record a peer with NO usable candidate address.

    Without this a zero-attempt peer is indistinguishable from an attempted
    connectivity failure: no suppression record fires (there is no metered host to
    name) and the only trace is `results[name] = False`. That is a silent dark peer.
    """
    try:
        rec = {"ts": time.time(), "peer": peer, "reason": "no_candidate"}
        with (BOT / METERED_FALLBACK_LOG).open("a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    print(f"[fleet-heartbeat] NO CANDIDATE: peer {peer} has no usable address",
          file=sys.stderr)


def _wan_suppressed(peer: str, host: str) -> None:
    """Record that the metered fallback was REFUSED because an unmetered path exists.

    A suppressed fallback is a peer left unreached — that is a real availability
    cost and must be visible to a monitor, not silent.
    """
    try:
        rec = {"ts": time.time(), "peer": peer, "host": host,
               "suppressed": True, "reason": "unmetered_path_exists"}
        with (BOT / METERED_FALLBACK_LOG).open("a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    print(f"[fleet-heartbeat] WAN SUPPRESSED: peer {peer} unreached — it offers an "
          f"unmetered path, so {host} was not tried (set "
          "FLEET_HEARTBEAT_ALLOW_METERED_FALLBACK=1 to permit)", file=sys.stderr)


def _metered_fallback(peer: str, host: str) -> None:
    """Record that `peer` was reached over the metered path.

    Appends one line to a small jsonl so a monitor/digest can surface it. Kept
    tiny and append-only; failure to record must never break the push.
    """
    try:
        rec = {"ts": time.time(), "peer": peer, "host": host, "link": "other"}
        with (BOT / METERED_FALLBACK_LOG).open("a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    print(f"[fleet-heartbeat] METERED FALLBACK: peer {peer} via {host} "
          "(public address — this is the metered uplink)", file=sys.stderr)


def _order_hosts(candidates: list[str], last: str | None = None) -> list[str]:
    """Order peer addresses LAN > FIPS > NetBird > other (stable within class);
    the last-working address goes first inside its own class only."""
    ordered = sorted(candidates, key=lambda h: _LINK_RANK.get(_classify(h), 9))
    if last in ordered:
        rank = _LINK_RANK.get(_classify(last), 9)
        same = [h for h in ordered if _LINK_RANK.get(_classify(h), 9) == rank and h != last]
        rest = [h for h in ordered if _LINK_RANK.get(_classify(h), 9) != rank]
        ordered = [last] + same + rest
    return ordered


def _allow_metered_fallback() -> bool:
    """True when a metered fallback is allowed even though an unmetered path exists.

    Default is NO. Reaching a peer over the metered uplink when that peer ALSO
    offers LAN/FIPS is a silent data spend: the attempt merely fails over and the
    only trace is a stderr line a `no_agent` cron discards. Measured 2026-10-18:
    `node-c` fell through to its PUBLIC address on the first tick because its
    FIPS attempt failed. An operator who would rather have the heartbeat than the
    data can set FLEET_HEARTBEAT_ALLOW_METERED_FALLBACK=1.
    """
    return os.environ.get("FLEET_HEARTBEAT_ALLOW_METERED_FALLBACK", "").strip() in (
        "1", "true", "yes")


# Ranges that are NOT a metered uplink even though they are not the FIPS/LAN
# shapes `_classify()` knows about. RFC1918 (10/8, 172.16/12, 192.168/16) is
# implied by the private test below; these are the ones people forget.
_NEVER_METERED = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "169.254.0.0/16", "100.64.0.0/10",      # loopback, link-local, CGNAT
    "fc00::/7", "fe80::/10", "::1/128",                     # ULA, link-local, loopback
))


def _split_endpoint(host: str) -> str | None:
    """Return the bare address of an endpoint, or None if it is not an IP literal.

    Peers are configured with the strings ssh actually consumes, which may carry a
    port: `1.2.3.4:22`, `[fd97::1]:22`, `[fd97::1]`, `fe80::1%eth0`. Testing the
    raw string with `ip_address()` mis-parses every host:port form and the ValueError
    made a PUBLIC endpoint look unprovable — so it was kept and used over the meter
    (cold cross-family review, blocking).

    Brackets and a trailing `:port` are stripped only where unambiguous. A bare IPv6
    literal contains many colons, so it is NOT split on the first one.
    """
    h = (host or "").strip()
    if not h:
        return None
    if h.startswith("["):                      # [v6] or [v6]:port
        close = h.find("]")
        if close < 0:
            return None
        inner = h[1:close]
        rest = h[close + 1:]
        if rest:
            # Only `[v6]` and `[v6]:<digits>` are valid. Anything else is malformed
            # and must be treated as UNPROVABLE (retained), never classified — a
            # public address written as `[v6]:not-a-port` was otherwise accepted and
            # withheld (review round 3, blocking).
            if not rest.startswith(":") or not rest[1:].isdigit():
                return None
            port = int(rest[1:])
            if not (0 < port < 65536):
                return None
        return inner
    if h.count(":") == 1:                      # v4:port  (a bare v6 has >1 colon)
        left, right = h.rsplit(":", 1)
        if right.isdigit():
            return left
        return None
    return h                                    # bare v4, or bare v6


def _is_metered_host(host: str) -> bool:
    """True only when `host` is PROVEN to be a metered uplink.

    The proof is narrow on purpose: an IP literal that is globally routable is the
    metered WAN. Everything else is NOT provably metered, so it is never dropped:

      * private / loopback / link-local / ULA / CGNAT  -> not metered
      * an unresolvable hostname or FIPS-shaped name   -> cannot prove -> not metered

    An earlier version used `_classify(h) != "other"` as the metering test, which
    dropped RFC1918 `10/8` and `172.16/12` (both private) and permanently dark-ened
    those peers (cold cross-family review, blocking, 2026-10-18). Classification is
    a lane hint; it is not a billing fact.
    """
    addr = _split_endpoint(host)
    if addr is None:
        return False          # hostname: cannot prove metered, so keep it
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if not ip.is_global:
        return False
    if any(ip in net for net in _NEVER_METERED):
        return False
    return True


def _peer_hosts(peer: dict, routes: dict) -> list[str]:
    """Ordered candidate addresses: LAN > FIPS > NetBird, last-working first.

    A host PROVEN metered is removed when the peer also offers a non-metered one,
    so the attempt loop cannot fall through to the metered uplink after a FIPS/LAN
    failure. A peer whose only address is metered keeps it, so a VPS still works.
    `metered_hosts` / `unmetered_hosts` in the peer record override the inference,
    because only the operator knows the billing arrangement.
    """
    candidates = peer.get("hosts")
    if not isinstance(candidates, list) or not candidates:
        host = peer.get("host")
        candidates = [host] if host else []
    candidates = [h for h in candidates if h]
    if not _allow_metered_fallback():
        clean = [h for h in candidates if not _host_is_metered(peer, h)]
        if clean:
            candidates = clean
    last = (routes.get(peer.get("name")) or {}).get("host")
    return _order_hosts(candidates, last)


def _host_is_metered(peer: dict, host: str) -> bool:
    """Single source of truth for "is this peer host metered?".

    Both `_peer_hosts()` and `_withheld_metered()` MUST agree; they previously
    each built their own `metered()` closure, so a future edit to one would make
    the refusal record disagree with the routing decision.

    A host named in BOTH metadata lists is treated as METERED (fail closed): the
    old precedence silently preferred `unmetered_hosts`, so a public host listed in
    both was offered over the meter (review round 3, blocking).
    """
    metered = peer.get("metered_hosts")
    clean = peer.get("unmetered_hosts")
    if isinstance(clean, list) and host in clean and not (
            isinstance(metered, list) and host in metered):
        return False
    if isinstance(metered, list) and host in metered:
        return True
    return _is_metered_host(host)


def _host_list(val) -> list[str]:
    """Coerce a metadata/candidate value to a list of hashable strings.

    Non-list or non-string entries are dropped here so the caller can REPORT them
    without then crashing on `set()` — `[["not-a-host"]]` raised
    `TypeError: unhashable type: 'list'` after the error was recorded, turning a
    config diagnostic into a crash (review round 4, blocking).
    """
    if not isinstance(val, list):
        return []
    # Exact type only. A `str` SUBCLASS with `__hash__ = None` satisfies
    # isinstance(x, str) yet raises TypeError on set(), and `str(x)` is NOT a fix
    # because the subclass can override `__str__` to return itself (review rounds 7-9,
    # blocking). JSON config can only ever produce exact `str`, so dropping subclasses
    # loses nothing and makes the invariant real.
    return [x for x in val if type(x) is str]


# Structured findings, NOT prose, drive the fatality decision. Matching on message
# text was a fail-open boundary: a harmless wording edit ("named in BOTH" ->
# "appears in both") silently turned a fatal contradiction into a warning and let the
# peer route over the meter, and peer-controlled text containing the magic phrase
# could darken a healthy peer (review round 6, blocking).
_ISSUE_HOST_IN_BOTH = "host_in_both_policies"      # fatal
_ISSUE_BAD_POLICY_SHAPE = "invalid_policy_list_shape"  # fatal
_ISSUE_HOST_ABSENT = "policy_host_absent"          # warning

_FATAL_ISSUES = frozenset({_ISSUE_HOST_IN_BOTH, _ISSUE_BAD_POLICY_SHAPE})


def _peer_metadata_issues(peer: dict) -> list[tuple[str, str]]:
    """Return (code, message) findings for a peer's metering metadata.

    `code` is a stable identifier used for policy; `message` is presentation only.
    Metadata that names a host twice with opposite meanings, or that is malformed, is
    a CONFIGURATION BUG that makes the declared policy uninterpretable. Naming a host
    absent from `hosts` cannot change the classification of any usable candidate and
    is a warning.
    """
    name = peer.get("name") or peer.get("host") or "peer"
    issues: list[tuple[str, str]] = []
    metered = peer.get("metered_hosts")
    clean = peer.get("unmetered_hosts")
    for key, val in (("metered_hosts", metered), ("unmetered_hosts", clean)):
        if val is None:
            continue
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            issues.append((_ISSUE_BAD_POLICY_SHAPE,
                           f"{name}: {key} must be a list of strings"))
    metered_l = _host_list(metered)
    clean_l = _host_list(clean)
    both = sorted(set(metered_l) & set(clean_l))
    if both:
        issues.append((_ISSUE_HOST_IN_BOTH,
                       f"{name}: {both} named in BOTH metered_hosts and "
                       "unmetered_hosts"))
    candidates = peer.get("hosts")
    if not isinstance(candidates, list) or not candidates:
        host = peer.get("host")
        candidates = [host] if host else []
    known = set(_host_list(candidates))
    for key, val in (("metered_hosts", metered_l), ("unmetered_hosts", clean_l)):
        unknown = sorted(set(val) - known)
        if unknown:
            issues.append((_ISSUE_HOST_ABSENT,
                           f"{name}: {key} names hosts not in hosts: {unknown}"))
    return issues


def _peer_metadata_conflicts(peer: dict) -> list[str]:
    """Presentation form of `_peer_metadata_issues` (messages only)."""
    return [msg for _code, msg in _peer_metadata_issues(peer)]


def _peer_blocked(peer: dict) -> list[str]:
    """The config errors that make this peer UNROUTABLE.

    A CONTRADICTORY policy (the same host declared both metered and unmetered) or a
    malformed shape cannot be interpreted, so routing it risks the meter — those are
    fatal. Merely naming a host that is absent from `hosts` is a WARNING: it cannot
    change how any usable candidate is classified, and treating it as fatal would
    darken a healthy node over a typo (review round 5, over-blocking).
    """
    return [msg for code, msg in _peer_metadata_issues(peer)
            if code in _FATAL_ISSUES]


def _peer_warnings(peer: dict) -> list[str]:
    """Non-fatal metadata problems, reported but not sufficient to block routing."""
    return [msg for code, msg in _peer_metadata_issues(peer)
            if code not in _FATAL_ISSUES]


def _withheld_metered(peer: dict) -> list[str]:
    """The metered candidates the filter removed, so a refusal can be recorded.

    MUST honour `_allow_metered_fallback()` exactly as `_peer_hosts()` does: when
    fallback is enabled nothing is withheld, so reporting a withheld host that
    routing never removed is a contradiction (review round 4, blocking).
    """
    if _allow_metered_fallback():
        return []
    return _withheld_metered_impl(peer)


def _withheld_metered_impl(peer: dict) -> list[str]:
    """Implementation of `_withheld_metered` after the policy check.

    Returning only the usable list left `push()` unable to tell "this peer has no
    metered path" from "we withheld its metered path". When the clean path then
    failed the peer went dark with NO suppression record — an audit blind spot
    (cold cross-family review, blocking).
    """
    candidates = peer.get("hosts")
    if not isinstance(candidates, list) or not candidates:
        host = peer.get("host")
        candidates = [host] if host else []
    candidates = [h for h in candidates if h]
    def metered(h: str) -> bool:
        return _host_is_metered(peer, h)

    clean = [h for h in candidates if not metered(h)]
    if not clean:
        return []          # nothing withheld: the metered path WAS offered
    return [h for h in candidates if metered(h)]



# A single ledger record larger than this is refused rather than split: a partial
# JSONL line is corruption, and one absurd record must not eat the metered budget
# in a single tick. Real records are ~423 B; this is a pathology guard, not a knob.
#
# The value is CLAMPED into (0, ABSOLUTE]. Without the clamp a mistyped env value
# defeats the bound entirely: `fh.read(-1)` reads to EOF, so
# FLEET_LEDGER_RECORD_CEILING_BYTES=-1 would ship the whole remaining ledger in one
# tick (review finding, blocking), and 0 would refuse every over-cap record
# forever. Never trust an environment value to be sane.
LEDGER_RECORD_CEILING_ABSOLUTE = 32 << 20


def _clamp_record_ceiling(raw: str | None) -> int:
    try:
        v = int(raw) if raw is not None else LEDGER_RECORD_CEILING_ABSOLUTE
    except (TypeError, ValueError):
        return LEDGER_RECORD_CEILING_ABSOLUTE
    if v <= 0 or v > LEDGER_RECORD_CEILING_ABSOLUTE:
        return LEDGER_RECORD_CEILING_ABSOLUTE
    return v


LEDGER_RECORD_HARD_CEILING = _clamp_record_ceiling(
    os.environ.get("FLEET_LEDGER_RECORD_CEILING_BYTES"))

CURSOR_FILE_NAME = "fleet_ledger_cursors.json"


def _cursors_path():
    return BOT / CURSOR_FILE_NAME


def _load_cursors() -> dict:
    """Per-peer ledger state, keyed [peer][name:field].

    Without this the heartbeat re-sent the ENTIRE append-only ledger to every
    peer every 30 s: 9.96 MB x 6 peers x 120/h = 7.17 GB/h over a metered uplink
    (measured 2026-10-18; the operator burned ~5 GB in one hour). The ledger only
    grows, so the cost grew with it. A cursor makes an idle tick cost zero.
    """
    d = _read_json(_cursors_path(), {}) or {}
    return d if isinstance(d, dict) else {}


def _acked_prefix(path, cursors: dict, ledger_name: str, expected: list[str]):
    """Return ``(acked_bytes, blockers)`` — a CONTIGUOUS prefix every peer holds.

    This is a safety primitive: it must be safe STANDALONE, so it verifies the digest
    itself rather than trusting a caller's pre-pass (review round 2 — it imported
    hashlib without using it, so it was only safe by accident of call order).

    A cursor proves receipt of ``[0, end)`` only when ALL hold:
      * ``start == 0`` — the range begins at the file start, so nothing precedes it;
      * ``0 < end <= file_size`` — an offset past EOF is corruption, not receipt;
      * ``digest`` is 64 lowercase hex chars;
      * ``digest == sha256(file[0:end])`` — binds the cursor to THIS generation, so a
        stale cursor cannot licence a deletion after the file changed underneath it.

    A peer with no cursor, or one that fails any test, blocks rotation entirely: it may
    merely be down, and truncating would destroy a tail it can never fetch.
    """
    blockers: list[str] = []
    ends: list[int] = []
    try:
        size = path.stat().st_size
    except OSError:
        return None, list(expected)
    if size <= 0:
        return None, list(expected)
    for peer in expected:
        st = cursors.get(peer)
        if not isinstance(st, dict):
            blockers.append(peer)
            continue
        end = st.get(f"{ledger_name}:end")
        start = st.get(f"{ledger_name}:start")
        dig = st.get(f"{ledger_name}:digest")
        if (not isinstance(end, int) or end <= 0 or end > size or start != 0
                or not isinstance(dig, str) or len(dig) != 64
                or any(c not in "0123456789abcdef" for c in dig)):
            blockers.append(peer)
            continue
        if not _prefix_digest_matches(path, end, dig):
            blockers.append(peer)
            continue
        ends.append(end)
    if blockers or not ends:
        return None, blockers
    return min(ends), blockers


def _prefix_digest_matches(path, end: int, digest: str) -> bool:
    """True when sha256(file[0:end]) == digest, binding a cursor to this file."""
    import hashlib as _h
    try:
        with path.open("rb") as fh:
            h = _h.sha256()
            left = end
            while left > 0:
                chunk = fh.read(min(65536, left))
                if not chunk:
                    return False
                h.update(chunk)
                left -= len(chunk)
        return h.hexdigest() == digest
    except OSError:
        return False


try:                                  # only these mean "someone else holds it"
    import errno as _errno
    _LOCK_CONTENTION_ERRNOS = frozenset(
        e for e in (getattr(_errno, "EAGAIN", None), getattr(_errno, "EACCES", None),
                    getattr(_errno, "EWOULDBLOCK", None)) if e is not None)
except ImportError:                    # pragma: no cover
    _LOCK_CONTENTION_ERRNOS = frozenset()


def _take_rotation_lock(lock_path):
    """Return ``(lock_file_or_None, reason)``.

    Rotation must never fail silently, and a BUSY lock is a different operational
    condition from a missing ``fcntl``: busy is transient under overlapping runs,
    while no-fcntl never self-heals and needs attention. Conflating them into one
    message (the first attempt) hid that distinction (review round 4, blocking).
    """
    try:
        import fcntl
    except ImportError:
        return None, "fcntl unavailable (rotation cannot be serialised)"
    if not hasattr(fcntl, "flock"):
        return None, "fcntl.flock unavailable on this platform"
    try:
        fh = lock_path.open("w")
    except OSError as exc:
        return None, f"cannot open lock file: {exc.__class__.__name__}"
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        # ONLY contention establishes "busy". Any other flock failure (EINVAL for an
        # unsupported filesystem, EIO, EBADF, ...) is a non-transient operational
        # fault and must not be dressed up as overlap contention — mislabelling it hid
        # the real cause (review round 5, blocking).
        if exc.errno in _LOCK_CONTENTION_ERRNOS:
            return None, "rotation lock busy (another rotation in progress)"
        return None, (f"lock acquisition FAILED (non-contention): "
                      f"{exc.__class__.__name__} errno={exc.errno}")
    return fh, ""


def _identity(path):
    """``(st_dev, st_ino, st_size, st_mtime_ns)`` — pin a file generation.

    Rotation validates cursors against the file, then truncates it. If the ledger is
    replaced (not merely appended) in between, the floor was proved against one
    generation and applied to another (review round 2, high). Pinning identity makes
    that a detected no-op instead of a data loss.
    """
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _truncate_local_after_ack(path, acked_bytes: int, expect_identity=None) -> int:
    """Drop the first `acked_bytes` from a ledger, returning bytes removed.

    Backs off to the previous newline so the file never starts mid-record, refuses an
    offset beyond the file, and swaps atomically so a concurrent ship sees either the
    old or the new file. Returns 0 when nothing could be removed.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    if expect_identity is not None and _identity(path) != expect_identity:
        return 0                    # the file changed since the floor was proved
    if acked_bytes <= 0 or acked_bytes > size:
        return 0
    try:
        with path.open("rb") as fh:
            head = fh.read(acked_bytes)
    except OSError:
        return 0
    nl = head.rfind(b"\n")
    if nl < 0:
        return 0                    # no clean record boundary in the acked prefix
    drop = nl + 1                   # back off to the previous record boundary
    try:
        with path.open("rb") as fh:
            fh.seek(drop)
            tail = fh.read()
    except OSError:
        return 0
    tmp = path.with_name(f"{path.name}.trunc.{os.getpid()}")
    try:
        tmp.write_bytes(tail)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return 0
    return drop


def _maybe_truncate_after_ack(path, cursors: dict, ledger_name: str,
                              expected: list[str], node: str = "",
                              report_blockers: bool = False):
    """Rotate the ledger away once EVERY peer provably holds the whole file.

    The ENTIRE check-and-swap runs under ``fleet_queue.ledger_write_lock``. An earlier
    version locked only the swap, which left the ack check outside the lock: a writer
    could append after the check and before the lock, and that record was then neither
    archived nor shipped (review round 1, blocking).

    Returns bytes removed (0 when it refuses). With ``report_blockers`` it returns
    ``(bytes_removed, blockers)`` so the caller can escalate a blocked compaction
    durably — a repeated log line is not a policy. Refusals are logged, never silent: a
    silent refusal is indistinguishable from "nothing to rotate".

    Ack condition: for every peer, ``start == 0``, ``end == size`` and
    ``digest == sha256(whole file)``. That is the COMPLETE file, not "no peer looks at the
    bytes I want to drop". The whole-file digest binds the proof to a generation, so a
    stale cursor cannot match.
    """
    import hashlib

    def _out(moved, blockers=None):
        return (moved, blockers or []) if report_blockers else moved

    try:
        import fleet_queue as fq
        lock = getattr(fq, "ledger_write_lock", None)
    except ImportError:
        print("[fleet-heartbeat] rotation refused: fleet_queue not importable, cannot "
              "take the writer lock", file=sys.stderr)
        return _out(0, list(expected))
    if lock is None:
        print("[fleet-heartbeat] rotation refused: fleet_queue has no ledger_write_lock",
              file=sys.stderr)
        return _out(0, list(expected))
    try:
        with lock(path):                       # ← the WHOLE check-and-swap
            try:
                size = path.stat().st_size
            except OSError:
                return _out(0, list(expected))
            if size <= 0 or not expected:
                return _out(0, [])
            try:
                data = path.read_bytes()
            except OSError:
                return _out(0, list(expected))
            whole = hashlib.sha256(data).hexdigest()
            blockers = []
            for peer in expected:
                st = cursors.get(peer)
                if not isinstance(st, dict):
                    blockers.append(peer)
                    continue
                # Two acceptable proofs of "this peer holds the whole generation":
                #   1. a single whole-file cursor (the common case), or
                #   2. ACCUMULATED contiguous coverage from bounded transfers. Without (2)
                #      a peer that fell further behind than ship_cap could never produce a
                #      whole-file receipt, so compaction would block forever and admission
                #      control would eventually refuse every write (review round 11).
                whole_cursor = (st.get(f"{ledger_name}:start") == 0
                                and st.get(f"{ledger_name}:end") == size
                                and st.get(f"{ledger_name}:digest") == whole)
                if whole_cursor or _has_whole_receipt(st, ledger_name, size, whole):
                    continue
                blockers.append(peer)
            if blockers:
                return _out(0, blockers)
            moved = _rotate_locked(path, data)
            if moved:
                try:
                    import fleet_queue as fq2
                    rep = fq2.segment_retention(path)
                    if rep.get("removed"):
                        print(f"[fleet-heartbeat] retention: removed "
                              f"{rep['removed']} old segment(s), freed "
                              f"{rep['freed_bytes']} bytes", file=sys.stderr)
                except (ImportError, AttributeError, OSError):
                    pass
            return _out(moved, [])
    except OSError:
        return _out(0, list(expected))


def _rotate_locked(path, payload: bytes) -> int:
    """Archive, then atomically install a fresh empty ledger. Caller holds the lock.

    Archiving is IDEMPOTENT: segments are named by the digest of the generation they
    contain, so a retry after a failed swap cannot append the same payload twice. The
    previous design appended to one ``.archive.gz``; if archiving succeeded and the swap
    then failed, every subsequent tick re-archived the identical payload — unbounded
    duplicate growth that could eventually fill the disk and stop bounding the ledger
    (review round 2, blocking).
    """
    import gzip
    import hashlib
    gen = hashlib.sha256(payload).hexdigest()[:32]
    seg = path.with_name(f"{path.name}.archive.{gen}.gz")
    if seg.exists():
        # Trusting mere existence would let a corrupt or truncated segment authorise
        # erasing the ledger. Validate it decompresses to exactly this generation.
        try:
            with gzip.open(seg, "rb") as fh:
                if fh.read() != payload:
                    print("[fleet-heartbeat] rotation refused: archive segment corrupt",
                          file=sys.stderr)
                    return 0
        except OSError:
            print("[fleet-heartbeat] rotation refused: archive segment unreadable",
                  file=sys.stderr)
            return 0
    if not seg.exists():
        # Write to a temp file in the same directory, fsync, then publish by rename —
        # durability before the ledger is touched, and atomic visibility.
        tmp = path.with_name(f"{seg.name}.tmp.{os.getpid()}")
        try:
            with gzip.open(tmp, "wb") as fh:
                fh.write(payload)
            fd = os.open(tmp, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, seg)
            # fsync the DIRECTORY between publishing the segment and touching the ledger.
            # Without it, power loss has no guaranteed ordering across the two renames and
            # can expose "ledger replacement durable, archive segment rename not durable" —
            # the exact state that loses an acknowledged generation (review round 3).
            dfd0 = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd0)
            finally:
                os.close(dfd0)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            return 0                          # never delete what we could not preserve
    # fsync the archive's parent DIRECTORY unconditionally — after publishing a new
    # segment AND after validating a pre-existing one. The retry path used to skip it, so a
    # first attempt whose pre-swap fsync failed could be retried, find seg.exists(), replace
    # the ledger, and a power loss could then persist the ledger replacement without a
    # durable archive directory entry: exactly the state that loses an acknowledged
    # generation (review round 12). Refuse rotation if this cannot be made durable.
    try:
        dfd0 = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd0)
        finally:
            os.close(dfd0)
    except OSError as exc:
        print(f"[fleet-heartbeat] rotation refused: archive directory not durable ({exc})",
              file=sys.stderr)
        return 0

    fresh = path.with_name(f"{path.name}.fresh.{os.getpid()}")
    try:
        with open(fresh, "wb"):
            pass
    except OSError:
        try:
            fresh.unlink()
        except OSError:
            pass
        return 0
    # The replace is the point of no return: once it succeeds the ledger IS empty, so a
    # later failure must not be reported as "nothing happened". Returning 0 there left the
    # persisted cursors describing the OLD generation against a replaced empty ledger
    # (review round 10).
    try:
        os.replace(fresh, path)               # atomic; the path never disappears
    except OSError:
        try:
            fresh.unlink()
        except OSError:
            pass
        return 0
    try:
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError as exc:
        # Durability of the swap is unconfirmed; the content change already happened.
        # Report the rotation so cursors are rebased, and make the risk visible.
        print(f"[fleet-heartbeat] rotation completed but directory fsync failed ({exc}); "
              f"cursors will be rebased, swap durability unconfirmed", file=sys.stderr)
    return len(payload)


COMPACTION_BLOCKED_ALERT = "fleet_compaction_blocked.jsonl"


def _escalate_compaction_blocked(path, cursors: dict, ledger_name: str,
                                 expected: list[str], blockers: list[str],
                                 node: str = "") -> None:
    """Make "compaction is blocked" an OPERATOR-VISIBLE, DURABLE condition.

    Whole-file acknowledgement is a conditional compaction mechanism, NOT a bound: one
    peer that is down, partitioned, or retired-but-still-listed blocks rotation forever and
    the ledger grows. A repeated log line is not a policy (review round 6). This records
    the condition durably and names the operator decision:

      * restore the peer, or
      * remove it from fleet.json (membership change), or
      * accept growth.

    It also fires only when the ledger is actually under pressure, so a healthy fleet with
    one slow peer does not generate noise.
    """
    try:
        import json as _json
        import time as _time
        size = path.stat().st_size
    except OSError:
        return
    try:
        import fleet_queue as _fq
        cap = getattr(_fq, "LEDGER_MAX_BYTES", 32 * 1024 * 1024)
    except ImportError:
        cap = 32 * 1024 * 1024
    # TRANSITION SIGNAL: alert when the condition BEGINS, not only at the last safe
    # threshold. Silence below cap hides a known blocked-compaction state until the system
    # is already under pressure (review round 7).
    _state = BOT / "fleet_compaction_state.json"
    try:
        import json as _j2
        prev_state = {}
        if _state.exists():
            prev_state = _j2.loads(_state.read_text() or "{}")
    except (OSError, ValueError):
        prev_state = {}
    _blockers_sorted = sorted(blockers)
    _was_blocked = prev_state.get("blocked") is True
    if not _was_blocked or prev_state.get("blockers") != _blockers_sorted:
        print(f"[fleet-heartbeat] {node}: compaction blocked (transition) — "
              f"{len(blockers)} peer(s) not caught up ({_blockers_sorted}); "
              f"ledger {size} B / cap {cap} B", file=sys.stderr)
        try:
            _state.write_text(_j2.dumps({"blocked": True, "blockers": _blockers_sorted,
                                         "size": size, "cap": cap,
                                         "ts": _time.time()}))
        except OSError:
            pass
    if size <= cap:
        return                                  # durable record stays pressure-gated
    rec = {"ts": _time.time(), "node": node, "ledger": ledger_name, "size": size,
           "cap": cap, "blockers": sorted(blockers),
           "decision_needed": "restore peer | remove from fleet.json | accept growth"}
    try:
        out = BOT / COMPACTION_BLOCKED_ALERT
        out.parent.mkdir(parents=True, exist_ok=True)
        line = _json.dumps(rec, separators=(",", ":")) + "\n"
        # Only append when the set of blockers changed, so this cannot grow per tick.
        prev = ""
        if out.exists():
            try:
                with out.open("rb") as fh:
                    fh.seek(max(0, out.stat().st_size - 4096))
                    prev = fh.read().decode("utf-8", "replace")
            except OSError:
                prev = ""
        if f'"blockers":{_json.dumps(sorted(blockers), separators=(",", ":"))}' not in prev:
            with out.open("a") as fh:
                fh.write(line)
        print(f"[fleet-heartbeat] {node}: COMPACTION BLOCKED — {len(blockers)} peer(s) "
              f"not caught up ({sorted(blockers)}); ledger {size} B > cap {cap} B; "
              f"decision needed: restore peer | remove from fleet.json | accept growth",
              file=sys.stderr)
    except OSError:
        return


def _file_digest(path) -> str:
    """sha256 of a whole file, streamed so a large ledger is not read twice."""
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _advance_coverage(slot: dict, fname: str, start: int, end: int, digest: str,
                      size: int, whole: str) -> None:
    """Accumulate contiguous coverage of ONE generation, and mint a whole-file receipt.

    Rotation needs a peer to prove it holds the whole file. A single range cursor cannot
    express that when transfers are capped (``ship_cap`` = 8 MiB): a peer that falls far
    enough behind would be shipped bounded ranges forever and could NEVER produce a
    whole-file receipt, so compaction would be blocked permanently and admission control
    would eventually refuse every new coordination event (review round 11).

    Spans are stored and merged rather than kept as a single high-water mark: a chunk that
    arrives out of order must not advance coverage past a gap — an earlier version used
    `max(cov, end)` and a later-range chunk arriving first silently jumped the hole, which
    would have minted a receipt for data the peer never received.

    Any sign that the generation changed (different size or whole-file digest) resets
    coverage instead of pretending continuity.
    """
    import json as _json
    prev_size = slot.get(fname + ":cov_size")
    prev_whole = slot.get(fname + ":whole_digest")
    if prev_size != size or prev_whole != whole:
        slot[fname + ":cov_spans"] = []
        slot[fname + ":cov_size"] = size
        slot[fname + ":whole_digest"] = whole
    spans = slot.get(fname + ":cov_spans") or []
    if not isinstance(spans, list):
        spans = []
    spans = [[int(a), int(b)] for a, b in spans]
    spans.append([int(start), int(end)])
    spans.sort()
    merged: list[list[int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    slot[fname + ":cov_spans"] = merged
    # contiguous coverage from byte 0
    cov = 0
    for a, b in merged:
        if a <= cov:
            cov = max(cov, b)
        else:
            break
    slot[fname + ":cov_end"] = cov


def _has_whole_receipt(slot: dict, fname: str, size: int, whole: str) -> bool:
    """True when this peer has proven contiguous coverage of [0, size) for this generation."""
    return (slot.get(fname + ":cov_size") == size
            and slot.get(fname + ":whole_digest") == whole
            and (slot.get(fname + ":cov_end") or 0) >= size)


def _rebase_cursors(cursors: dict, ledger_name: str, path=None) -> None:
    """Set cursors to the KNOWN post-rotation generation: the empty file.

    Must NOT read the live ledger. If a writer appended after the swap was released, a
    read would return that record and stamp every peer as already holding it — the next
    delta send would skip it and a later rotation could delete it (review round 1,
    blocking). The post-rotation generation is known exactly: zero bytes.
    """
    import hashlib
    empty = hashlib.sha256(b"").hexdigest()
    for st in cursors.values():
        if not isinstance(st, dict) or f"{ledger_name}:end" not in st:
            continue
        st[f"{ledger_name}:start"] = 0
        st[f"{ledger_name}:end"] = 0
        st[f"{ledger_name}:digest"] = empty


def _save_cursors(cursors: dict) -> None:
    try:
        _write_json_atomic(_cursors_path(), cursors)
    except OSError:
        pass          # a lost cursor only costs one redundant full send


def _remote_ledger_state(ssh, remote: str, path_str: str):
    """Return ``(size, sha256)`` of the remote ledger, or ``(None, None)``.

    The DIGEST is what makes an append safe. A size alone cannot tell "the remote
    still holds the bytes I sent" from "the remote was overwritten or corrupted
    to the same length" — so an append guarded only by size can splice a corrupt
    prefix (cold cross-family review, blocking, 2026-10-18). Only the remote can
    answer this, so it is probed rather than assumed. The command's output is
    ~70 bytes regardless of ledger size; the hashing happens on the remote.
    """
    sh = path_str.replace("~", "$HOME", 1)
    cmd = (f"if [ -f {sh} ]; then wc -c < {sh}; "
           f"sha256sum < {sh} | cut -c1-64; fi")
    try:
        proc = subprocess.run(ssh + [remote, cmd], capture_output=True,
                              text=True, timeout=SSH_WRITE_TIMEOUT_S)
        parts = (proc.stdout or "").split()
        if len(parts) >= 2 and parts[0].isdigit() and len(parts[1]) == 64:
            return int(parts[0]), parts[1]
    except Exception:
        pass
    return None, None


def _ledger_delta(path, *, peer: str, cursors: dict, remote_size,
                  remote_digest, ship_cap: int):
    """Return ``(content, append, start, end, digest)`` for one peer.

    ``(start, end)`` is the LOCAL byte range the REMOTE is believed to hold, and
    ``digest`` is sha256 of exactly ``local[start:end]``. A RANGE is required, not
    a bare length, because a bounded snapshot ships a SUFFIX of the file: storing
    its length as if it were a prefix made the cursor unsatisfiable and forced a
    full resend forever (review finding 2).

    Append is chosen only when the remote PROVES it holds ``local[start:end]``:
    matching size AND a matching remote digest. Every unproven case — no cursor,
    rotated or regrown local file, remote truncated, overwritten or unreadable —
    falls back to a bounded coherent snapshot, so a splice is impossible rather
    than merely unlikely.
    """
    size = path.stat().st_size
    cur = cursors.get(peer) or {}
    start = int(cur.get(path.name + ":start") or 0)
    end = int(cur.get(path.name + ":end") or 0)
    digest = cur.get(path.name + ":digest")

    def _snapshot():
        s = max(0, size - ship_cap)
        with path.open("rb") as fh:
            fh.seek(s)
            raw = fh.read()
        if s > 0:
            nl = raw.find(b"\n")
            if nl >= 0:
                raw = raw[nl + 1:]
                s = size - len(raw)
        return (raw.decode("utf-8", "replace"), False, s, size,
                hashlib.sha256(raw).hexdigest())

    if (end > start and size >= end and digest and remote_digest
            and remote_size is not None and int(remote_size) == end - start):
        with path.open("rb") as fh:
            fh.seek(start)
            prefix = fh.read(end - start)
        if (len(prefix) == end - start
                and hashlib.sha256(prefix).hexdigest() == digest
                and remote_digest == digest):
            with path.open("rb") as fh:
                fh.seek(end)
                raw = fh.read(ship_cap)
            nl = raw.rfind(b"\n")
            if nl < 0 and raw:
                # A SINGLE record exceeds ship_cap. A partial record is CORRUPT
                # JSONL, so it must never be shipped and the cursor must never
                # advance past unsent bytes — but returning "nothing new" blocks
                # this peer forever (review findings, both blocking).
                #
                # The cap governs how much we CHOOSE to send per tick, not the
                # integrity of a record: read on until the record ends and ship it
                # whole. Records are ~423 B in practice; this path is for a rare
                # pathological line. The hard ceiling stops one absurd record from
                # consuming the metered budget in a single tick.
                with path.open("rb") as fh:
                    fh.seek(end)
                    wide = fh.read(LEDGER_RECORD_HARD_CEILING)
                wnl = wide.find(b"\n")
                if wnl < 0:
                    print(f"[fleet-heartbeat] peer {peer}: a single ledger record "
                          f"exceeds {LEDGER_RECORD_HARD_CEILING} B; refusing to "
                          "ship a partial record (ledger may be corrupt)",
                          file=sys.stderr)
                    return "", True, start, end, digest
                raw = wide[:wnl + 1]
                new_end = end + len(raw)
                with path.open("rb") as fh:
                    fh.seek(start)
                    whole = fh.read(new_end - start)
                return (raw.decode("utf-8", "replace"), True, start, new_end,
                        hashlib.sha256(whole).hexdigest())
            raw = raw[:nl + 1] if nl >= 0 else b""
            if not raw:
                return "", True, start, end, digest      # nothing new
            new_end = end + len(raw)
            with path.open("rb") as fh:
                fh.seek(start)
                whole = fh.read(new_end - start)
            return (raw.decode("utf-8", "replace"), True, start, new_end,
                    hashlib.sha256(whole).hexdigest())
    return _snapshot()


def push(peers: list[dict], payload: dict, node: str,
         extras: list[tuple[str, str]] | None = None,
         ledger_source=None):
    """Copy the heartbeat (+ extras) to each peer, LAN before NetBird.

    ``ledger_source(peer_name, remote_size)`` -> ``(content, append, new_offset)``
    or None. It is consulted PER PEER because the correct payload depends on what
    that peer already holds. Returns ``(results, shipped)`` where ``shipped`` is
    ``{peer: {filename: new_offset}}`` for ledgers actually delivered, so the
    caller only advances a cursor for a push that SUCCEEDED.
    """
    """Copy the heartbeat (+ optional extra files) to each peer, trying LAN
    before NetBird. `extras` are (remote_filename, content) pairs. Returns
    per-peer bool."""
    results: dict[str, bool] = {}
    routes: dict[str, dict] = {}
    prev = _read_json(BOT / "fleet_routes.json", {}) or {}
    prev_routes = prev.get("routes", {}) or {}
    base_extras = list(extras or [])
    shipped: dict[str, dict] = {}
    # A contradictory metering policy is FATAL for that peer: report it AND refuse
    # to route it. Printing alone left the conflict fail-open — a public host named
    # in both metadata lists still routed over the meter via the metered-only
    # fallback (review round 4, blocking).
    for _p in peers:
        for _err in _peer_warnings(_p):
            print(f"[fleet-heartbeat] PEER CONFIG WARNING: {_err}", file=sys.stderr)
    deadline = time.monotonic() + PUSH_BUDGET_S
    for peer in peers:
        name = peer.get("name") or peer.get("host") or "peer"
        # Decided PER PEER, not via a prepass keyed by display name: two peers that
        # share a name made one peer's invalid metadata suppress the other (review
        # round 5, blocking).
        _errs = _peer_blocked(peer)
        if _errs:
            results[name] = False
            _config_blocked(name, _errs)
            continue
        user = peer.get("user", "fleet")
        dest_dir = peer.get("remote_dir", "~/.hermes/bot/peers")
        key = peer.get("key")
        files = [(f"{node}.json",
                  json.dumps(_stamp_payload(payload), indent=1))] + base_extras
        if key and not Path(os.path.expanduser(key)).exists():
            # The role renders the controller's key path into every node's
            # fleet.json; on a non-controller that path does not exist and `-i`
            # would make ssh fail before trying the default key/agent/config.
            # Fall back to the local SSH default (fleet-mesh trust).
            print(f"[fleet-heartbeat] {node}: peer {name}: key {key} missing "
                  "locally, using default", file=sys.stderr)
            key = None
        ssh = _ssh_base(key)
        ok = False
        if time.monotonic() >= deadline:
            results[name] = False
            continue
        _hosts = _peer_hosts(peer, prev_routes)
        if not _hosts:
            _no_candidate(name)
            results[name] = False
            continue
        for host in _hosts:
            if time.monotonic() >= deadline:
                break
            if _classify(host) == "other":
                if _forbid_metered():
                    print(f"[fleet-heartbeat] {node}: skipping {name} — only a "
                          "metered address is available and "
                          "FLEET_HEARTBEAT_FORBID_METERED=1", file=sys.stderr)
                    _wan_suppressed(name, host)
                    break
                _metered_fallback(name, host)
            remote = f"{user}@{host}"
            try:
                subprocess.run(ssh + [remote, f"mkdir -p {dest_dir}"],
                               timeout=SSH_WRITE_TIMEOUT_S)
                good = True
                for fname, content in files:
                    proc = subprocess.run(
                        ssh + [remote, f"cat > {dest_dir}/{fname}"],
                        input=content, text=True, timeout=SSH_WRITE_TIMEOUT_S,
                    )
                    if proc.returncode != 0:
                        good = False
                        break
                # The append-only ledger is handled separately: its payload is
                # per-peer, and a peer already holding the prefix gets an append.
                if good and ledger_source is not None:
                    lname = f"events-{node}.jsonl"
                    lpath = f"{dest_dir}/{lname}"
                    rsize, rdig = _remote_ledger_state(ssh, remote, lpath)
                    decision = ledger_source(name, rsize, rdig)
                    if decision is not None:
                        lcontent, lappend, lstart, lend, ldigest = decision
                        if not (lappend and lcontent == ""):
                            proc = subprocess.run(
                                ssh + [remote,
                                       f"cat {'>>' if lappend else '>'} {lpath}"],
                                input=lcontent, text=True,
                                timeout=SSH_WRITE_TIMEOUT_S,
                            )
                            if proc.returncode != 0:
                                good = False
                            else:
                                shipped.setdefault(name, {})[lname] = (
                                    lstart, lend, ldigest)
                if good:
                    results[name] = True
                    routes[name] = {"host": host, "link": _classify(host)}
                    ok = True
                    break
            except Exception:
                continue
        if not ok:
            results[name] = False
            # The peer offered an unmetered path that did not answer, and the WAN
            # candidate was filtered out — say so rather than failing silently.
            withheld = _withheld_metered(peer)
            if withheld:
                _wan_suppressed(name, withheld[0])
    if routes:
        try:
            _write_json_atomic(BOT / "fleet_routes.json", {
                "ts": int(time.time()), "node": node, "routes": routes,
            })
        except Exception:
            pass
    return results, shipped


def main(argv: list[str]) -> int:
    node, role, peers, caps = load_config()
    payload = collect(node, role, caps)
    _write_json_atomic(OUT, payload)
    if "--json" in argv:
        print(json.dumps(payload, indent=1))
    if "--push" in argv:
        PEER_DIR.mkdir(parents=True, exist_ok=True)
        extras: list[tuple[str, str]] = []
        own = BOT / "ownership.json"
        if own.exists():
            try:
                extras.append((f"{node}.ownership.json", own.read_text()))
            except OSError:
                pass
        # shared usage telemetry (D-128 §2.7.1): sample + ship for symmetric Kalman
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import fleet_usage as fu  # type: ignore
            fu.write_sample(fu.sample(node))
            usage_dir = Path.home() / ".hermes" / "state" / "fleet-usage"
            for fname in (f"usage-{node}.json", f"usage_series-{node}.jsonl"):
                fp = usage_dir / fname
                if fp.exists():
                    extras.append((fname, fp.read_text()))
        except Exception:
            pass
        # private coordination ledger (D-128 8.8): ship over SSH, never the relay.
        # Bound it FIRST. The mirror on each peer is a byte copy of this file, so
        # capping the source caps every copy. Measured 2026-10-12: this file had
        # reached 259 MB (node-e) / 585 MB (node-f) because rotation only ran on the
        # publish path, while fleet_claim appends without rotating; shipping that
        # whole file every 30 s was ~156 MB/s of block reads and is what pinned
        # the fleet's load gate shut. rotate_all_ledgers() sweeps every ledger
        # (this node's + the peer mirrors), so no writer has to remember.
        # Resolve the ledger through HERMES_HOME, exactly like fleet_queue does. Hardcoding
        # ~/.hermes split the fleet in two: under a profile (the gateway runs with
        # HERMES_HOME=~/.hermes/profiles/manager) the WRITERS append to the profile ledger
        # while the heartbeat shipped ~/.hermes/state/... — a file no writer had touched
        # since the home migration. The heartbeat then reported healthy pushes of a stale
        # ledger, and rotation rewrote the wrong file.
        _hermes = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
        priv = _hermes / "state" / "fleet-private" / f"events-{node}.jsonl"
        ship_cap = 8 << 20
        try:
            sys.path.insert(0, str(Path.home() / ".hermes" / "scripts"))
            import fleet_queue as fq  # type: ignore
            rep = fq.rotate_all_ledgers()
            ship_cap = fq.LEDGER_KEEP_BYTES
            if rep["rotated"]:
                print(f"[fleet-heartbeat] {node}: rotated {rep['rotated']} ledger(s), "
                      f"freed {rep['freed_bytes'] // 1048576} MB", file=sys.stderr)
        except Exception:
            pass          # never block the ship on rotation
        # The ledger ships as a per-peer DELTA. Shipping it in full to every peer
        # every 30 s was 9.96 MB x 6 peers x 120/h = 7.17 GB/h on a METERED uplink
        # (operator burned ~5 GB in one hour, 2026-10-18). The file is append-only,
        # so a peer holding N bytes needs only bytes after N.
        #
        # Delta content depends on what EACH PEER already holds, so it cannot ride
        # in the shared `extras` list; push() asks for it per peer via the
        # `ledger_source` callable and reports back what it actually sent.
        _cursors = _load_cursors()
        results, shipped = push(peers, payload, node, extras,
                                ledger_source=lambda peer, rsize, rdig: _ledger_delta(
                                    priv, peer=peer, cursors=_cursors,
                                    remote_size=rsize, remote_digest=rdig,
                                    ship_cap=ship_cap)
                                if priv.exists() else None)
        # The push can take up to PUSH_BUDGET_S; re-stamp the local copy so
        # fleet_root does not see a heartbeat that aged out during the transfer.
        _write_json_atomic(OUT, _stamp_payload(payload))
        for peer_name, files_sent in shipped.items():
            slot = _cursors.setdefault(peer_name, {})
            for fname, (st, en, dg) in files_sent.items():
                slot[fname + ":start"] = st
                slot[fname + ":end"] = en
                slot[fname + ":digest"] = dg
                try:
                    _lsize = priv.stat().st_size
                    _lwhole = _file_digest(priv)
                    _advance_coverage(slot, fname, st, en, dg, _lsize, _lwhole)
                except OSError:
                    pass
        if shipped:
            _save_cursors(_cursors)
        # No destructive ledger rotation on the push path — see
        # _maybe_truncate_after_ack() for why, and its tests for behavioural proof.
        _lname = f"events-{node}.jsonl"
        _names = [p.get("name") for p in peers]
        _moved, _blockers = _maybe_truncate_after_ack(priv, _cursors, _lname,
                                                     _names, node=node,
                                                     report_blockers=True)
        if _moved:
            _rebase_cursors(_cursors, _lname, priv)
            _save_cursors(_cursors)
        if _blockers:
            _escalate_compaction_blocked(priv, _cursors, _lname, _names, _blockers,
                                         node=node)
        else:
            # Clear on ANY evaluation with no blockers, not only when bytes moved. The
            # condition can disappear without this invocation rotating anything (empty
            # ledger, membership change), leaving a stale "blocked": true behind
            # (review round 8).
            try:
                (BOT / "fleet_compaction_state.json").unlink()
            except OSError:
                pass
        routes = _read_json(BOT / "fleet_routes.json", {}).get("routes", {})
        links = {name: (routes.get(name) or {}).get("link", "unreachable") for name in results}
        print(f"[fleet-heartbeat] {node}: pushed {results} via {links}", file=sys.stderr)
        if "--strict" in argv and results and not all(results.values()):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
