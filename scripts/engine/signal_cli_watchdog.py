#!/usr/bin/env python3
"""signal_cli_watchdog — detect and fix signal-cli crashes and gateway leaks.

Checks if signal-cli is running and listening on port 8080. If not:
1. Kills any process that stole port 8080
2. Restarts signal-cli
3. Restarts the Hermes gateway (so it reconnects)
4. Sends an alert via Matrix (Signal may be down, so Matrix is the fallback)

D-135 addition: the gateway leaks half-closed sockets to signal-cli
(`CLOSE-WAIT`) across SSE reconnects. This watchdog counts them and, only when
the gateway has been *quiet* (no agent turn activity for SIGNAL_IDLE_SECONDS)
for SIGNAL_IDLE_STRIKES consecutive runs, restarts the gateway to clear the
leak. It never restarts during an active turn, so an in-flight autonomous
session is not interrupted.

Decrypt-health addition (2026-10-19): inbound Signal decrypt failures
(`No such kyber pre key record`, `invalid PreKey message`, ...) arrive in
storms when the server pre-key pool diverges from the local key store —
hermes goes deaf while still sending. The watchdog counts failures in the
recent signal-cli journal and, after SIGNAL_DECRYPT_STRIKES consecutive runs
above threshold and only when the gateway is idle, restarts signal-cli (the
gateway SSE reconnects on its own). If failures persist shortly after a
restart, it escalates to an alert pointing at the recovery runbook instead of
restart-looping.

D-129 addition (2026-10-19): the Signal server allows exactly one websocket
per device identity. A second signal-cli daemon elsewhere with a copy of the
same account data steals the socket back and forth
(`Connection closed unexpectedly` every ~30s) and uploads its own pre-keys,
poisoning the pool. Restarts do not help; this is detected and alerted loudly
for manual rogue-host cleanup.

Designed to run as a frequent cron/timer job (every 2-5 minutes).
No LLM cost — pure system check, only creates an agent session if action needed.
"""
from __future__ import annotations
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SIGNAL_CLI_PORT = 8080
SIGNAL_CLI_SERVICE = "signal-cli"
GATEWAY_SERVICE = "hermes-gateway"
HERMES_NOTIFY = str(Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "hermes")
STATE_FILE = Path.home() / ".hermes" / "bot" / "signal_watchdog_state.json"

# D-135 leak policy (env-overridable).
CLOSE_WAIT_MAX = int(os.environ.get("SIGNAL_CLOSE_WAIT_MAX", "40"))
IDLE_SECONDS = int(os.environ.get("SIGNAL_IDLE_SECONDS", "1800"))
STRIKES_REQUIRED = int(os.environ.get("SIGNAL_IDLE_STRIKES", "2"))

# Decrypt-health policy (env-overridable, 2026-10-19).
DECRYPT_WINDOW_MIN = int(os.environ.get("SIGNAL_DECRYPT_WINDOW_MIN", "15"))
DECRYPT_MAX = int(os.environ.get("SIGNAL_DECRYPT_MAX", "10"))
DECRYPT_STRIKES_REQUIRED = int(os.environ.get("SIGNAL_DECRYPT_STRIKES", "2"))
DECRYPT_FIX_COOLDOWN = int(os.environ.get("SIGNAL_DECRYPT_FIX_COOLDOWN", "1800"))
DECRYPT_ESCALATE_COOLDOWN = int(os.environ.get("SIGNAL_DECRYPT_ESCALATE_COOLDOWN", "3600"))
DECRYPT_FAILURE_MARKERS = (
    "No such kyber pre key record",
    "No such signed pre key record",
    "No such pre key record",
    "invalid PreKey message",
    "invalid Whisper message",
)

# D-129 duplicate-instance policy (env-overridable, 2026-10-19).
WS_DROP_WINDOW_MIN = int(os.environ.get("SIGNAL_WS_DROP_WINDOW_MIN", "30"))
WS_DROP_MAX = int(os.environ.get("SIGNAL_WS_DROP_MAX", "10"))
D129_ALERT_COOLDOWN = int(os.environ.get("SIGNAL_D129_ALERT_COOLDOWN", "3600"))
WS_FIGHT_MARKERS = (
    "Connection closed unexpectedly",
    "Failed to get response for request",
)
RUNBOOK = "HERMES-SIGNAL-PREKEY-RECOVERY-2026-10-19.md"
AGENT_LOGS = [
    Path.home() / ".hermes" / "logs" / "agent.log",
    Path.home() / ".hermes" / "profiles" / "manager" / "logs" / "agent.log",
]
# Lines that indicate an agent turn is doing work (not just a cron heartbeat).
ACTIVITY_MARKERS = (
    "conversation turn:", "Turn ended", "response ready",
    "agent.tool_executor", "API call #", "agent.conversation_loop",
)


def _is_port_open(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except (ConnectionRefusedError, TimeoutError, OSError):
        return False


def _is_signal_cli_running() -> bool:
    result = subprocess.run(
        ["systemctl", "--user", "is-active", SIGNAL_CLI_SERVICE],
        capture_output=True, text=True, timeout=5,
    )
    return result.stdout.strip() == "active"


def _who_has_port(port: int) -> int | None:
    result = subprocess.run(
        ["ss", "-tlnp", f"sport = :{port}"],
        capture_output=True, text=True, timeout=5,
    )
    for line in result.stdout.splitlines():
        if f":{port}" in line and "pid=" in line:
            try:
                pid_str = line.split("pid=")[1].split(",")[0].split(")")[0]
                return int(pid_str)
            except (IndexError, ValueError):
                pass
    return None


def _restart_signal_cli() -> bool:
    try:
        subprocess.run(["systemctl", "--user", "restart", SIGNAL_CLI_SERVICE],
                       capture_output=True, timeout=30)
        time.sleep(8)
        return _is_signal_cli_running()
    except Exception:
        return False


def _restart_gateway():
    try:
        subprocess.run(["systemctl", "--user", "restart", GATEWAY_SERVICE],
                       capture_output=True, timeout=10)
    except Exception:
        pass


def _notify(message: str):
    print(message)
    # Try to send via Matrix (Signal may be down)
    try:
        subprocess.run(
            [HERMES_NOTIFY, "-q", "-p", "manager", "--platform", "matrix",
             "--chat", "!cqgmiHeQtATPAJwJZg:matrix.org", message],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:
        pass


def _load_state() -> dict:
    import json
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {}


def _save_state(state: dict):
    import json
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ---------------------------------------------------------------------------
# D-135: gateway CLOSE-WAIT leak detection
# ---------------------------------------------------------------------------
def _gateway_pid() -> int | None:
    try:
        r = subprocess.run(
            ["systemctl", "--user", "show", "-p", "MainPID", "--value",
             GATEWAY_SERVICE],
            capture_output=True, text=True, timeout=5,
        )
        pid = int((r.stdout or "0").strip() or "0")
        return pid or None
    except Exception:
        return None


def _close_wait_count(pid: int) -> int:
    try:
        r = subprocess.run(["ss", "-tnp"], capture_output=True, text=True,
                           timeout=5)
    except Exception:
        return 0
    needle = f"pid={pid},"
    n = 0
    for line in r.stdout.splitlines():
        if "CLOSE-WAIT" not in line:
            continue
        if f":{SIGNAL_CLI_PORT}" not in line:
            continue
        if needle in line or f"pid={pid}," in line:
            n += 1
    return n


_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _last_turn_activity() -> float:
    """Newest timestamp of any agent-turn activity line across the logs."""
    newest = 0.0
    for p in AGENT_LOGS:
        try:
            with p.open("r", errors="replace") as f:
                lines = f.readlines()[-4000:]
        except OSError:
            continue
        for ln in lines:
            if not any(m in ln for m in ACTIVITY_MARKERS):
                continue
            m = _TS.match(ln)
            if not m:
                continue
            try:
                newest = max(newest, datetime.strptime(
                    m.group(1), "%Y-%m-%d %H:%M:%S").timestamp())
            except ValueError:
                continue
    return newest


def _gateway_idle() -> bool:
    last = _last_turn_activity()
    return (time.time() - last) > IDLE_SECONDS if last else True


def _check_gateway_leak(state: dict) -> None:
    """Restart the gateway when it has leaked CLOSE-WAIT sockets AND is idle."""
    pid = _gateway_pid()
    if not pid:
        return
    cw = _close_wait_count(pid)
    state.setdefault("cw_strikes", 0)
    if cw <= CLOSE_WAIT_MAX:
        state["cw_strikes"] = 0
        state["last_close_wait"] = cw
        return
    state["last_close_wait"] = cw
    if not _gateway_idle():
        # Busy — never interrupt a turn. Reset strikes; try again when quiet.
        state["cw_strikes"] = 0
        return
    state["cw_strikes"] += 1
    if state["cw_strikes"] < STRIKES_REQUIRED:
        return
    _notify(f"⚠️ gateway socket leak: {cw} CLOSE-WAIT to signal-cli and idle — "
            f"restarting {GATEWAY_SERVICE} to clear it.")
    _restart_gateway()
    state["cw_strikes"] = 0
    state["last_fix"] = time.time()
    state["last_issue"] = "close_wait_leak"
    _notify(f"✅ gateway restarted (cleared {cw} CLOSE-WAIT sockets).")


def _read_signal_journal(minutes: int) -> list[str]:
    try:
        result = subprocess.run(
            ["journalctl", "--user", "-u", SIGNAL_CLI_SERVICE,
             "--no-pager", "--since", f"-{minutes}min"],
            capture_output=True, text=True, timeout=20,
        )
        return result.stdout.splitlines()
    except Exception:
        return []


def _count_marker_lines(lines: list[str], markers: tuple[str, ...]) -> int:
    return sum(1 for ln in lines if any(m in ln for m in markers))


def _check_decrypt_health(state: dict) -> None:
    """Detect inbound decrypt-failure storms (pre-key pool divergence)."""
    lines = _read_signal_journal(DECRYPT_WINDOW_MIN)
    failures = _count_marker_lines(lines, DECRYPT_FAILURE_MARKERS)
    state["last_decrypt_failures"] = failures
    if failures <= DECRYPT_MAX:
        state["decrypt_strikes"] = 0
        return

    state["decrypt_strikes"] = state.get("decrypt_strikes", 0) + 1
    now = time.time()
    last_fix = state.get("decrypt_fix_at", 0) or 0
    if now - last_fix < DECRYPT_FIX_COOLDOWN:
        if now - (state.get("decrypt_escalated_at", 0) or 0) > DECRYPT_ESCALATE_COOLDOWN:
            state["decrypt_escalated_at"] = now
            state["last_issue"] = "decrypt_failure_storm_persisting"
            _notify(f"⚠️ signal decrypt failures persist after restart "
                    f"({failures} in {DECRYPT_WINDOW_MIN}min). Restart will not fix "
                    f"this — likely duplicate signal-cli instance (D-129) or pre-key "
                    f"pool divergence. See ~/{RUNBOOK}")
        return

    if state["decrypt_strikes"] < DECRYPT_STRIKES_REQUIRED:
        return
    if not _gateway_idle():
        return

    _notify(f"⚠️ signal decrypt failure storm: {failures} failures in "
            f"{DECRYPT_WINDOW_MIN}min — restarting signal-cli to recover.")
    if _restart_signal_cli():
        _restart_gateway()
        state["decrypt_fix_at"] = now
        state["decrypt_strikes"] = 0
        state["last_issue"] = "decrypt_failure_storm"
        state["last_fix"] = now
        _notify("✅ signal-cli restarted after decrypt failure storm; "
                "gateway restarted to reconnect.")


def _check_duplicate_instance(state: dict) -> None:
    """Detect a websocket fight caused by another instance sharing the device identity."""
    lines = _read_signal_journal(WS_DROP_WINDOW_MIN)
    drops = _count_marker_lines(lines, WS_FIGHT_MARKERS)
    state["last_ws_drops"] = drops
    state["duplicate_instance"] = drops > WS_DROP_MAX
    if drops <= WS_DROP_MAX:
        state["d129_strikes"] = 0
        return

    now = time.time()
    if now - (state.get("d129_last_alert", 0) or 0) < D129_ALERT_COOLDOWN:
        return
    state["d129_last_alert"] = now
    state["last_issue"] = "duplicate_instance_ws_fight"
    _notify(f"⚠️ signal-cli websocket fight: {drops} connection drops in "
            f"{WS_DROP_WINDOW_MIN}min — another signal-cli instance likely shares this "
            f"Signal device identity (D-129 violation). Restarts do NOT help: find and "
            f"stop the rogue daemon on the other fleet host, then force-refresh pre-keys. "
            f"See ~/{RUNBOOK}")


def check_and_fix() -> bool:
    """Returns True if signal-cli is healthy, False if action was taken."""
    state = _load_state()
    now = time.time()

    # Check 1: Is signal-cli service active?
    if not _is_signal_cli_running():
        _notify("⚠️ signal-cli watchdog: service is DOWN. Attempting restart...")
        if _restart_signal_cli():
            _notify("✅ signal-cli watchdog: service restarted successfully.")
            _restart_gateway()
            state["last_fix"] = now
            state["last_issue"] = "service_down"
            _save_state(state)
            return False
        else:
            _notify("❌ signal-cli watchdog: restart FAILED. Manual intervention needed.")
            state["last_fix"] = now
            state["last_issue"] = "restart_failed"
            _save_state(state)
            return False

    # Check 2: Is port 8080 actually signal-cli (not stolen)?
    if not _is_port_open(SIGNAL_CLI_PORT):
        _notify(f"⚠️ signal-cli watchdog: port {SIGNAL_CLI_PORT} not responding. Restarting...")
        if _restart_signal_cli():
            _notify("✅ signal-cli watchdog: port recovered after restart.")
            _restart_gateway()
            state["last_fix"] = now
            state["last_issue"] = "port_closed"
            _save_state(state)
            return False
        else:
            _notify("❌ signal-cli watchdog: port still down after restart.")
            return False

    # Check 3: Did something else steal the port?
    thief_pid = _who_has_port(SIGNAL_CLI_PORT)
    if thief_pid:
        # Check if it's actually our Java signal-cli process
        try:
            result = subprocess.run(
                ["ps", "-p", str(thief_pid), "-o", "comm="],
                capture_output=True, text=True, timeout=5,
            )
            process_name = result.stdout.strip()
            if "java" not in process_name.lower():
                _notify(f"⚠️ signal-cli watchdog: port {SIGNAL_CLI_PORT} stolen by "
                        f"{process_name} (PID {thief_pid}). Killing and restarting signal-cli.")
                subprocess.run(["kill", str(thief_pid)], capture_output=True, timeout=5)
                time.sleep(2)
                if _restart_signal_cli():
                    _notify("✅ signal-cli watchdog: port thief killed, signal-cli restarted.")
                    _restart_gateway()
                    state["last_fix"] = now
                    state["last_issue"] = f"port_stolen_by_{process_name}"
                    _save_state(state)
                    return False
        except Exception:
            pass

    # Check 4 (D-135): gateway CLOSE-WAIT leak — restart only when idle.
    _check_gateway_leak(state)
    # D-129 must run BEFORE decrypt-health: a duplicate websocket fight is the
    # cause of the prekey storm, and restarting signal-cli cannot fix it.
    _check_duplicate_instance(state)
    if not state.get("duplicate_instance"):
        _check_decrypt_health(state)
    _save_state(state)
    return True  # All healthy


if __name__ == "__main__":
    healthy = check_and_fix()
    if healthy:
        print(f"[{time.strftime('%H:%M:%S')}] signal-cli: healthy")
    sys.exit(0 if healthy else 1)
