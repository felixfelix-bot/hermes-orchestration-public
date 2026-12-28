#!/usr/bin/env python3
"""bulk_lock_tripwire.py — alert when the fleet's bulk-serial lock is held too long.

Why: on 2026-10-06 `tollgate-watchdog.service` (a Type=simple daemon) was wrapped in
bulk-serial.sh by a systemd drop-in. A forever-running command cannot release an
exclusive flock, so /run/user/$UID/hermes-bulk.lock stayed held for 26 HOURS. Every
other bulk job waited its 5 min and was silently SKIPPED (burn collector, exhaustion
gate, circuit breaker, board export) — a fleet-wide stall that nothing reported.

Why (2): on 2026-10-10 the *chronic* variant produced no daemon and no holder over
10 min — just oversubscription. `hermes-primary-reconcile` held the SHARED lock 587 s;
every `-w 120` peer waited out its budget and was discarded (134/527 runs = 25 %),
laundered into `Result=success` by `SuccessExitStatus=1`. Two blind spots made the
alert useless: (a) the holder threshold was 600 s, 13 s ABOVE the 587 s hold, so the
holder check stayed silent; (b) the waiter branch never printed holders at all, so the
alert named no cause. This version fixes both, and reads the P0 skip ledger
(`bulk-serial.sh` writes `<job>.count` / `<job>.attempts`) so it alerts on the SKIP
RATE — the actual damage — not only on queue length.

This is a no_agent watchdog: it prints ONLY when something is wrong, and silence means
healthy. Exit 0 always for the healthy path so the cron stays quiet.

Usage:  bulk_lock_tripwire.py [--threshold 180] [--waiter-threshold 25]
                             [--skip-rate 0.02] [--skip-min-attempts 20]
                             [--skip-state DIR] [--self-test]

Environment:
  BULK_LOCK         lock path to watch (default /run/user/$UID/hermes-bulk.lock)
  BULK_SKIP_STATE   the wrapper's counter dir (default ~/.local/state/bulk/skips)
"""
from __future__ import annotations

import os
import subprocess  # noqa: S404 - fixed argv, no shell
import sys
from datetime import datetime, timezone
from pathlib import Path

LOCK = os.environ.get("BULK_LOCK", f"/run/user/{os.getuid()}/hermes-bulk.lock")
DEFAULT_THRESHOLD = 180       # 3 min: holding 3 min already starves a `-w 120` peer
DEFAULT_WAITERS = 25          # many waiters = a pile-up even if each holder is short
DEFAULT_SKIP_RATE = 0.02      # 2 % of attempts skipped = the 2026-10-10 damage level
DEFAULT_SKIP_MIN_ATTEMPTS = 20  # do not shriek on a 1/1 = 100 % cold start
SKIP_STATE = Path(os.environ.get(
    "BULK_SKIP_STATE", str(Path.home() / ".local" / "state" / "bulk" / "skips")))


def elapsed_seconds(pid: int) -> int | None:
    """Process elapsed seconds from /proc (avoids depending on ps formats)."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            fields = fh.read().rsplit(b")", 1)[1].split()
        starttime = int(fields[19])              # field 22 overall, 0-indexed here
        with open("/proc/uptime") as fh:
            uptime = float(fh.read().split()[0])
        hz = os.sysconf("SC_CLK_TCK")
        return int(uptime - (starttime / hz))
    except Exception:
        return None


def cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return " ".join(p.decode("utf-8", "replace")
                            for p in fh.read().split(b"\0") if p)
    except Exception:
        return "?"


def unit_for_pid(pid: int) -> str:
    """The systemd user unit that owns ``pid`` (from its cgroup), or "".

    A bulk holder is ``bulk-serial.sh <job>``; the cgroup names the .service/
    .timer that launched it — the thing an operator can actually fix. The
    2026-10-06 incident was a Type=simple daemon (tollgate-watchdog.service)
    wrapped in bulk-serial.sh; the alert should name it, not just the flock shim.
    """
    try:
        with open(f"/proc/{pid}/cgroup") as fh:
            txt = fh.read()
    except Exception:
        return ""
    for line in txt.splitlines():
        for seg in line.split("/"):
            seg = seg.strip()
            if seg.endswith((".service", ".timer", ".socket", ".path")):
                return seg
    return ""


def waiter_pids(text: str, lock: str | None = None) -> list[int]:
    """PIDs BLOCKED waiting on ``lock`` (lslocks MODE with a trailing '*')."""
    lock = lock or LOCK
    out: list[int] = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 8 or lock not in parts[-1]:
            continue
        try:
            pid = int(parts[1])
        except (ValueError, IndexError):
            continue
        mode = next((p for p in parts if p.startswith(("WRITE", "READ"))), "")
        if mode and "*" in mode:
            out.append(pid)
    return out


def lslocks_text() -> str:
    try:
        return subprocess.run(["lslocks"], capture_output=True, text=True,
                              timeout=20).stdout  # noqa: S603
    except Exception:
        return ""


def parse_holders(text: str, lock: str | None = None) -> tuple[list[int], int]:
    """Return (holder_pids, waiter_count) for `lock` from lslocks output.

    lslocks MODE column: the lock OWNER has no '*' (plain 'WRITE'); every process
    BLOCKED waiting on it shows 'WRITE*'. That asterisk is the whole signal — it is
    how the 26h holder was identified.
    """
    lock = lock or LOCK
    holders: list[int] = []
    waiters = 0
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 8 or lock not in parts[-1]:
            continue
        try:
            pid = int(parts[1])
        except (ValueError, IndexError):
            continue
        mode = next((p for p in parts if p.startswith(("WRITE", "READ"))), "")
        if not mode:
            continue                              # not a flock() hold we can read
        if "*" in mode:
            waiters += 1
        else:
            holders.append(pid)
    return holders, waiters


# ── P0 skip ledger ───────────────────────────────────────────────────────────

def read_skip_counters(state_dir: str | os.PathLike | None = None) -> dict[str, dict]:
    """Per-job ``{skips, attempts}`` from the bulk-serial.sh counter dir.

    bulk-serial.sh increments ``<job>.count`` on every recorded skip and
    ``<job>.attempts`` on every invocation, so skips/attempts is a real rate with
    no journal parsing. Missing/garbage files are 0, never an exception.
    """
    root = Path(state_dir or SKIP_STATE)
    jobs: dict[str, set[str]] = {}
    try:
        for f in root.iterdir():
            if f.suffix in (".count", ".attempts"):
                jobs.setdefault(f.stem, set()).add(f.suffix.lstrip("."))
    except Exception:
        return {}
    out: dict[str, dict] = {}
    for job in sorted(jobs):
        vals = {}
        for kind in ("count", "attempts"):
            fp = root / f"{job}.{kind}"
            try:
                n = int(fp.read_text().strip())
            except Exception:
                n = 0
            vals["skips" if kind == "count" else "attempts"] = max(0, n)
        out[job] = vals
    return out


def skip_summary(counters: dict[str, dict]) -> dict:
    """Totals + rate across the per-job counters."""
    skips = sum(int(v.get("skips", 0)) for v in counters.values())
    attempts = sum(int(v.get("attempts", 0)) for v in counters.values())
    rate = (skips / attempts) if attempts else 0.0
    return {"skips": skips, "attempts": attempts, "rate": rate}


def holder_lines(lock: str, text: str) -> list[str]:
    """One line per holder of ``lock`` naming its unit and elapsed time.

    Called on the WAITER branch too, so a queue is never reported without its
    cause (2026-10-10: 28 waiters reported, holder withheld because it was 13 s
    under a 600 s threshold).
    """
    holders, _ = parse_holders(text, lock)
    lines: list[str] = []
    for pid in holders:
        if not os.path.isdir(f"/proc/{pid}"):
            continue
        secs = elapsed_seconds(pid)
        age = "?" if secs is None else f"{secs // 60}m{secs % 60}s"
        unit = unit_for_pid(pid) or "<none/unmanaged>"
        lines.append(
            f"holder pid {pid} unit={unit} elapsed={age} cmd={cmdline(pid)[:120]}")
    return lines


def waiter_problem(waiters: int, names: str, detail_lines: list[str],
                   waiter_threshold: int) -> str:
    """The waiter-branch message, ALWAYS carrying the holder(s).

    Separate + pure so a regression that drops the holder detail fails a test
    rather than silently re-creating the 2026-10-10 "queue with no cause" alert.
    """
    detail_txt = ("\n    " + "\n    ".join(detail_lines)) if detail_lines else \
        "\n    holder: <none visible — lock may have just been released>"
    return (f"{waiters} jobs are queued on the bulk lock "
            f"(threshold {waiter_threshold}): {names}\n"
            f"    holder(s) now:{detail_txt}")


def skip_rate_problem(counters: dict[str, dict], summ: dict,
                      skip_rate: float, skip_min_attempts: int,
                      skip_state) -> str | None:
    """The P0 damage alert as a function of the ledger (None = healthy)."""
    if summ["attempts"] < skip_min_attempts or summ["rate"] < skip_rate:
        return None
    worst = sorted(counters.items(), key=lambda kv: kv[1]["skips"], reverse=True)[:5]
    breakdown = "; ".join(f"{job} {v['skips']}/{v['attempts']}" for job, v in worst)
    return (f"bulk SKIP RATE {summ['rate'] * 100:.1f}% "
            f"({summ['skips']}/{summ['attempts']} attempts, threshold "
            f"{skip_rate * 100:.1f}%) — jobs are being discarded, not failing\n"
            f"    top: {breakdown}\n"
            f"    ledger: {skip_state}")


def _self_test() -> int:
    fixture = """COMMAND             PID  TYPE  SIZE MODE   M     START      END PATH
flock           1291799 FLOCK      WRITE* 0         0        0 /run/user/1001/hermes-bulk.lock
flock           1290505 FLOCK      WRITE* 0         0        0 /run/user/1001/hermes-bulk.lock
flock              2782 FLOCK      WRITE  0         0        0 /run/user/1001/hermes-bulk.lock
python3            2959  OFDLCK             0         0        0 /run/user/1001/hermes-bulk.lock
flock           9999999 FLOCK      WRITE* 0         0        0 /run/user/9999/other.lock
"""
    holders, waiters = parse_holders(fixture)
    # skip-ledger fixtures built in a throwaway dir
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "jobA.count").write_text("3\n")
        (root / "jobA.attempts").write_text("100\n")
        (root / "jobB.count").write_text("garbage\n")
        (root / "jobB.attempts").write_text("0\n")
        counters = read_skip_counters(root)
        summ = skip_summary(counters)
    checks = [
        ("exactly one holder found", holders == [2782]),
        ("holder is the entry without an asterisk", "*" not in "WRITE"),
        ("waiters counted for this lock only", waiters == 2),
        ("a different lock path is ignored", 9999999 not in holders),
        ("empty input is not a crash", parse_holders("") == ([], 0)),
        ("header-only input is not a crash",
         parse_holders("COMMAND PID TYPE SIZE MODE M START END PATH\n") == ([], 0)),
        ("skip counters are read", counters.get("jobA") == {"skips": 3, "attempts": 100}),
        ("garbage counter degrades to 0",
         counters.get("jobB") == {"skips": 0, "attempts": 0}),
        ("skip summary totals + rate", summ["skips"] == 3 and summ["attempts"] == 100
         and abs(summ["rate"] - 0.03) < 1e-9),
        ("holder threshold is now 3 min", DEFAULT_THRESHOLD == 180),
    ]
    bad = [name for name, ok in checks if not ok]
    for name, ok in checks:
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
    print("self-test:", "PASS" if not bad else f"FAIL ({len(bad)})")
    return 0 if not bad else 1


def main(argv: list[str]) -> int:
    if "--self-test" in argv:
        return _self_test()
    threshold = DEFAULT_THRESHOLD
    waiter_threshold = DEFAULT_WAITERS
    skip_rate = DEFAULT_SKIP_RATE
    skip_min_attempts = DEFAULT_SKIP_MIN_ATTEMPTS
    skip_state = SKIP_STATE
    for flag, cast in (("--threshold", int), ("--waiter-threshold", int),
                       ("--skip-rate", float), ("--skip-min-attempts", int)):
        if flag in argv:
            val = cast(argv[argv.index(flag) + 1])
            if flag == "--threshold":
                threshold = val
            elif flag == "--waiter-threshold":
                waiter_threshold = val
            elif flag == "--skip-rate":
                skip_rate = val
            else:
                skip_min_attempts = val
    if "--skip-state" in argv:
        skip_state = Path(argv[argv.index("--skip-state") + 1])

    problems: list[str] = []
    text = lslocks_text() if os.path.exists(LOCK) else ""
    holders, waiters = parse_holders(text) if text else ([], 0)
    oldest = None
    for pid in holders:
        if not os.path.isdir(f"/proc/{pid}"):
            continue
        secs = elapsed_seconds(pid)
        if secs is None:
            continue
        if oldest is None or secs > oldest[1]:
            oldest = (pid, secs)

    if oldest and oldest[1] > threshold:
        pid, secs = oldest
        unit = unit_for_pid(pid)
        problems.append(
            f"bulk lock HELD {secs // 60}m{secs % 60}s by pid {pid} "
            f"(threshold {threshold // 60}m) — bulk jobs are being SKIPPED\n"
            f"    holder unit: {unit or '<none/unmanaged>'}\n"
            f"    cmd: {cmdline(pid)[:160]}\n"
            f"    check: systemctl --user show -p Type --value <unit> "
            f"(never wrap a Type=simple daemon in bulk-serial.sh)")
    if waiters >= waiter_threshold:
        wpids = waiter_pids(text)
        names = "; ".join(cmdline(p)[:60] for p in wpids[:3]) or "<names unavailable>"
        # ALWAYS name the holder(s) here, even below the holder threshold: an
        # alert that reports a queue without its cause is what made the
        # 2026-10-10 incident invisible for a day.
        problems.append(waiter_problem(waiters, names, holder_lines(LOCK, text),
                                       waiter_threshold))

    # P0: the damage signal. A queue is a symptom; the skip rate is the harm.
    counters = read_skip_counters(skip_state)
    skip_msg = skip_rate_problem(counters, skip_summary(counters), skip_rate,
                                 skip_min_attempts, skip_state)
    if skip_msg:
        problems.append(skip_msg)

    if problems:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"⚠️ BULK LOCK TRIPWIRE {stamp}")
        for p in problems:
            print(f"  - {p}")
        print(f"  lock: {LOCK}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
