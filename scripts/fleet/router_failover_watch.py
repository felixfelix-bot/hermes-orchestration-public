#!/usr/bin/env python3
"""router_failover_watch.py — D-125 Phase 3 / D-131 10.8 passive-router failover.

Steady state node-b reaches CW's market router through `cw-router-tunnel.service`
on 127.0.0.1:9099. If CW's router is unreachable for several checks, node-b can
run its **own** identical `zai-proxy` (it holds the router code, the key set and
replicated market snapshots). Because both bind 9099, failover is an atomic
swap: stop the tunnel, start the local proxy. Fail-back reverses it.

Safety: before committing to the swap the watcher **self-tests** the target
(`/health` must return 200 within a grace window); on any failure it reverts to
the previous mode. Activation is gated by FLEET_ROUTER_FAILOVER_ENABLE (default
disabled) so a node only ever fails over when the operator opts in.

Pure `decide()` is unit-tested; the CLI does I/O.

State: ~/.hermes/bot/router_failover_state.json
CLI:   router_failover_watch.py [--once] [--dry-run] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
STATE = BOT / "router_failover_state.json"
TUNNEL = "cw-router-tunnel.service"
LOCAL = "zai-proxy.service"
HEALTH = "http://127.0.0.1:9099/health"
ALERT = HERMES / "scripts" / "operator_alert.py"
ALERT_TOPIC = "router-failover"

FAIL_N = int(os.environ.get("FLEET_ROUTER_FAIL_N", "4"))
RECOVER_N = int(os.environ.get("FLEET_ROUTER_RECOVER_N", "2"))


def decide(mode: str, cw_ok: bool, fail_run: int, ok_run: int,
           fail_n: int = FAIL_N, recover_n: int = RECOVER_N) -> dict:
    """Pure state machine: returns {mode, fail_run, ok_run, action}.

    mode 'tunnel' (using CW) or 'local' (node-b's own router).
    action: ok | wait | failover | local-ok | failback."""
    if mode == "tunnel":
        if cw_ok:
            return {"mode": "tunnel", "fail_run": 0, "ok_run": 0, "action": "ok"}
        fr = fail_run + 1
        if fr >= fail_n:
            return {"mode": "local", "fail_run": 0, "ok_run": 0, "action": "failover"}
        return {"mode": "tunnel", "fail_run": fr, "ok_run": 0, "action": "wait"}
    # local mode
    if cw_ok:
        orun = ok_run + 1
        if orun >= recover_n:
            return {"mode": "tunnel", "fail_run": 0, "ok_run": 0, "action": "failback"}
        return {"mode": "local", "fail_run": 0, "ok_run": orun, "action": "wait"}
    return {"mode": "local", "fail_run": 0, "ok_run": 0, "action": "local-ok"}


def _run(args, timeout=15) -> tuple[int, str]:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)


def enabled() -> bool:
    return os.environ.get("FLEET_ROUTER_FAILOVER_ENABLE", "").lower() in ("1", "true", "yes")


def health_ok(url: str = HEALTH, timeout: int = 6) -> bool:
    rc, out = _run(["curl", "-sf", "-m", str(timeout), "-o", "/dev/null",
                    "-w", "%{http_code}", url], timeout=timeout + 4)
    return rc == 0 and out.strip().endswith("200")


# ── listener ownership ───────────────────────────────────────────────────────
# Both modes serve 127.0.0.1:9099 and answer the same /health, so a port probe
# cannot tell them apart (the 2026-10-09 node-b blind spot). The owner must come
# from the socket's process: `ss -ltnp` -> pid -> /proc/<pid>/cmdline.
OWNER_TUNNEL = "tunnel"
OWNER_LOCAL = "local"
OWNER_NONE = "none"
OWNER_UNKNOWN = "unknown"
VALID_MODES = (OWNER_TUNNEL, OWNER_LOCAL)

# argv0 names of known SSH-style local forwarders, matched EXACTLY against
# basename(argv[0]) — never a substring over the whole cmdline (F2.2). The live
# tunnel is scripts/fleet/cw-router-tunnel.sh exec'ing `/usr/bin/ssh -N -L ...`.
FORWARDER_ARGV0 = frozenset({"ssh", "autossh", "dbclient", "dropbear", "dropbearmulti"})
# the exact local-forward spec: `-L <loopback>:9099:<...>`
LOCAL_FORWARD_RE = re.compile(r"(?:^|\s)-L\s*(?:127\.0\.0\.1|localhost|\[::1\]):9099:")


def classify_owner(ss_line_or_cmdline: str) -> str:
    """Pure: name the process that owns :9099 from a cmdline (or an ss line).

    A known forwarder (ssh/autossh/dbclient/dropbear) carrying the exact
    `-L <loopback>:9099:` spec -> "tunnel"; anything running `zai_proxy` ->
    "local"; empty -> "none"; anything else -> "unknown" — INDETERMINATE (a
    forwarder no unit can name, e.g. socat/`python3 tunnel.py`, or no readable
    cmdline). An indeterminate owner must be held on, never failed over."""
    text = (ss_line_or_cmdline or "").strip()
    if not text:
        return OWNER_NONE
    argv0 = os.path.basename(text.split()[0])
    if argv0 in FORWARDER_ARGV0:
        # exact spec, not `"ssh" in text`: a bare `ssh host` or a forward to
        # another port is NOT our tunnel (F2.2 false-tunnel).
        return OWNER_TUNNEL if LOCAL_FORWARD_RE.search(text) else OWNER_UNKNOWN
    if "zai_proxy" in text:
        return OWNER_LOCAL
    return OWNER_UNKNOWN


def _ss_local_port(line: str) -> str:
    """Local port column of an `ss` row ('' when the row is not a LISTEN row).

    Anchors the port exactly: a row for :90991 yields '90991', never '9099'
    (F1.2) — the old `if ":9099" in line` matched :90990-:90999."""
    parts = (line or "").split()
    if len(parts) < 4 or parts[0] != "LISTEN":
        return ""
    return parts[3].rsplit(":", 1)[-1]


def _pick_9099(text: str) -> str:
    for line in (text or "").splitlines():
        if _ss_local_port(line) == "9099":
            return line
    return ""


def _ss_9099() -> str:
    rc, out = _run(["ss", "-ltnp"])
    if rc != 0:
        return ""
    return _pick_9099(out)


def _pid_from_ss(line: str) -> str | None:
    m = re.search(r"pid=(\d+)", line or "")
    return m.group(1) if m else None


def _cmdline(pid) -> str:
    if not pid:
        return ""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()


def probe_listener(ss_source=None, cmdline_source=None) -> tuple[str, str | None]:
    """(owner, pid) of 127.0.0.1:9099. Sources injectable for unit tests."""
    ss_source = ss_source or _ss_9099
    cmdline_source = cmdline_source or _cmdline
    line = ss_source() or ""
    if not line.strip():
        return OWNER_NONE, None
    pid = _pid_from_ss(line)
    if not pid:
        # The port is up but ss could not name its owner (no -p / no CAP):
        # INDETERMINATE, not "none" — "none" counts as a health failure and
        # would fail over a healthy port (F2.3).
        return OWNER_UNKNOWN, None
    text = cmdline_source(pid)
    if not (text or "").strip():
        # /proc unreadable (hidepid=2) or the pid was recycled between the ss
        # probe and this read: re-probe ss — the pid has likely changed —
        # instead of concluding "none" (F2.3).
        line2 = ss_source() or ""
        if not line2.strip():
            return OWNER_NONE, None
        pid2 = _pid_from_ss(line2)
        if pid2 and pid2 != pid:
            text2 = cmdline_source(pid2)
            if (text2 or "").strip():
                return classify_owner(text2), pid2
        return OWNER_UNKNOWN, (pid2 or pid)
    return classify_owner(text), pid


def listener_owner(ss_source=None, cmdline_source=None) -> str:
    """Who owns 127.0.0.1:9099 right now (tunnel/local/none/unknown)."""
    return probe_listener(ss_source, cmdline_source)[0]


def listener_pid(ss_source=None) -> str | None:
    return probe_listener(ss_source)[1]


def cw_router_ok() -> bool:
    """Is CW's router healthy? In local mode the tunnel is down, so probe CW
    directly over SSH. Exit code 0 iff CW /health returns 200."""
    host = os.environ.get("FLEET_CW_SSH", "")
    if not host:
        return False
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
           "-o", "StrictHostKeyChecking=accept-new"]
    key = os.environ.get("FLEET_CW_SSH_KEY", "")
    if key:
        ssh += ["-i", os.path.expanduser(key)]
    rc, out = _run(ssh + [host, "curl -sf -m 5 -o /dev/null -w %{http_code} "
                          "http://127.0.0.1:9099/health"], timeout=20)
    return rc == 0 and out.strip().endswith("200")


def _sysctl(*args) -> None:
    subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30)


def _read_state() -> dict:
    """Parse the shared state file; contract mirrored by proxy_watchdog.sh.

    Absent / unreadable / malformed / unrecognised-mode state is an explicit
    `unknown` (F2.5/F5.3) that BOTH readers HOLD on. Never default to
    {"mode": "tunnel"}: that default is what let a stale file (or a node whose
    watcher was later disarmed) suppress a standalone node's local proxy for
    hours, with the watchdog deferring to a transition nobody owned (F4.1)."""
    blank = {"mode": OWNER_UNKNOWN, "fail_run": 0, "ok_run": 0}
    try:
        d = json.loads(STATE.read_text())
    except Exception:
        return dict(blank)
    if not isinstance(d, dict) or d.get("mode") not in VALID_MODES:
        return dict(blank)
    return d


def _write_state(s: dict) -> None:
    try:
        BOT.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(s, indent=1))
        tmp.replace(STATE)
    except OSError:
        pass


def _swap(target: str, dry: bool) -> bool:
    """Atomically move to `target` with a self-test; revert on failure."""
    if dry:
        return True
    # start target first on a probe? Both bind 9099, so we must stop the old one.
    if target == "local":
        _sysctl("stop", TUNNEL)
        _sysctl("start", LOCAL)
        for _ in range(10):
            time.sleep(1)
            if health_ok():
                return True
        # self-test failed -> revert to tunnel
        _sysctl("stop", LOCAL)
        _sysctl("start", TUNNEL)
        return False
    if target == "tunnel":
        _sysctl("stop", LOCAL)
        _sysctl("start", TUNNEL)
        for _ in range(10):
            time.sleep(1)
            if health_ok():
                return True
        _sysctl("stop", TUNNEL)
        _sysctl("start", LOCAL)
        return False
    return False


def _alert(topic: str, text: str) -> None:
    """Best-effort operator alert (cooldown 3600). Never raises."""
    try:
        subprocess.run(["python3", str(ALERT), "--topic", topic,
                        "--cooldown", "3600", "--text", text],
                       capture_output=True, text=True, timeout=30)
    except Exception:  # noqa: BLE001
        pass


OWNER_MISMATCH_ALERT = (
    "router-failover: mode=tunnel but 127.0.0.1:9099 is owned by a LOCAL process "
    "(owner={owner}, pid={pid}) — the tunnel cannot bind and no unit owns that "
    "listener. Reporting owner-mismatch: NOT ok, NOT failing over (a failover "
    "would only deepen the race). Inspect the 9099 owner on this node."
)
OWNER_UNKNOWN_ALERT = (
    "router-failover: mode=tunnel and 127.0.0.1:9099 is UP, but its owner is "
    "INDETERMINATE (pid={pid}) — the cmdline names no known tunnel and no local "
    "proxy. HOLDING: NOT ok, NOT failing over (a failover would stop the tunnel "
    "and start a local proxy = the race). Inspect `ss -ltnp` on this node."
)
STATE_UNKNOWN_ALERT = (
    "router-failover: {path} is absent, malformed or carries an unrecognised "
    "mode — state is INDETERMINATE, so the watcher HOLDS (no failover, no "
    "rewrite; proxy_watchdog.sh holds on the same signal). Fix or remove it."
)


def run_once(dry: bool = False, json_out: bool = False,
             owner_probe=None, health_probe=None, ssh_probe=None) -> dict:
    """One watcher tick. Probes are injectable so tests never touch ssh/ss."""
    owner_probe = owner_probe or probe_listener
    health_probe = health_probe or health_ok
    ssh_probe = ssh_probe or cw_router_ok
    s = _read_state()
    mode = s.get("mode")
    gate = enabled()

    if mode not in VALID_MODES:
        # Shared contract with proxy_watchdog.sh (F2.5/F4.1): absent / malformed
        # / unrecognised state is an explicit `unknown` that BOTH readers hold
        # on. Never default to "tunnel" (a stale default suppressed a standalone
        # node's proxy), and never rewrite the file (that only entrenches it).
        owner, pid = owner_probe()
        d = {"mode": OWNER_UNKNOWN, "fail_run": int(s.get("fail_run", 0)),
             "ok_run": int(s.get("ok_run", 0)), "action": "state-unknown",
             "listener_owner": owner, "listener_pid": pid}
        _alert(ALERT_TOPIC, STATE_UNKNOWN_ALERT.format(path=STATE))
        if json_out:
            print(json.dumps(d))
        else:
            print(f"mode=unknown action=state-unknown owner={owner} pid={pid}")
        return d

    owner, pid = owner_probe()
    cw_ok = False
    if mode == "tunnel":
        if owner == OWNER_LOCAL:
            # A local proxy holds the shared port while we believe we are on the
            # tunnel. No unit owns it, so a failover cannot clear it and would
            # only deepen the race (the pid-7499 incident): ALERT and hold.
            _alert(ALERT_TOPIC, OWNER_MISMATCH_ALERT.format(owner=owner, pid=pid or "?"))
            d = {"mode": "tunnel", "fail_run": 0, "ok_run": 0,
                 "action": "owner-mismatch"}
        elif owner == OWNER_UNKNOWN:
            # F2.1 REGRESSION GUARD: an INDETERMINATE owner is a HOLD, never a
            # health failure. Advancing fail_run here made the watcher stop the
            # tunnel and start the local proxy after FAIL_N ticks — the exact
            # race this PR exists to prevent.
            _alert(ALERT_TOPIC, OWNER_UNKNOWN_ALERT.format(pid=pid or "?"))
            d = {"mode": "tunnel", "fail_run": int(s.get("fail_run", 0)),
                 "ok_run": int(s.get("ok_run", 0)), "action": "owner-unknown"}
        else:
            # owner is the tunnel, or a KNOWN non-tunnel (none = the port really
            # is down): the only cases that may count a failure.
            cw_ok = owner == OWNER_TUNNEL and bool(health_probe())
            d = decide(mode, cw_ok, int(s.get("fail_run", 0)),
                       int(s.get("ok_run", 0)))
    else:
        # local mode: our own proxy must actually own the port AND CW must be
        # reachable over SSH before any tick may count toward failback.
        cw_ok = owner == OWNER_LOCAL and bool(ssh_probe())
        d = decide(mode, cw_ok, int(s.get("fail_run", 0)), int(s.get("ok_run", 0)))
    d["listener_owner"] = owner
    d["listener_pid"] = pid
    action = d["action"]
    if action in ("failover", "failback") and gate:
        target = d["mode"]
        ok = _swap(target, dry)
        if not ok:
            # stay put; reset counters to avoid a tight loop
            d = {"mode": mode, "fail_run": 0, "ok_run": 0,
                 "action": f"{action}-selftest-failed",
                 "listener_owner": owner, "listener_pid": pid}
        elif not dry:
            _write_state(d)
    elif action in ("failover", "failback") and not gate:
        d["action"] = action + "-gated"
    s.update(d)
    if not dry:                      # F2.6: --dry-run must persist nothing
        _write_state(s)
    if json_out:
        print(json.dumps(s))
    else:
        print(f"mode={s['mode']} cw_ok={cw_ok} action={s['action']} "
              f"owner={owner} pid={pid} fail_run={s['fail_run']} "
              f"ok_run={s['ok_run']} gate={gate}")
    return s


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.once:
        run_once(dry=args.dry_run, json_out=args.json)
        return 0
    while True:
        try:
            run_once()
        except Exception as exc:  # noqa: BLE001
            print(f"watch error: {exc}", file=sys.stderr)
        time.sleep(30)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
