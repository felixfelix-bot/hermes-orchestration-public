#!/usr/bin/env python3
"""notes-pipeline advancer — script-only watchdog (v2, adapted 2026-08-31).
Chain: scrape→gaqueue, memwd→archive, {snappend,gaqueue,archive}→verify.
snrot→snappend edge deliberately NOT in watchdog CHAIN (both spawned
concurrently on isolated worktrees; board link is spawn-gate only).
STALE_HOURS=4: dispatcher max_runtime_seconds (≤7200) kills first —
watchdog staleness is backstop only (liveness caveat: uses started_at).
"""
import subprocess
import json
import os
import time

BOARD = "notes-pipeline"
CHAIN = [
    (("t_0b8d8475",), "t_28ecfc57"),                      # scrape -> gaqueue
    (("t_b7c24027",), "t_02a039d7"),                      # memwd -> archive
    (("t_c818dc06", "t_28ecfc57", "t_02a039d7"), "t_08dd2ff8"),  # join -> verify
]
FINAL = "t_08dd2ff8"
STALE_HOURS = 4.0
PING_TASK = "t_08dd2ff8"
PING_MARKER = "/tmp/notes-pipeline_ping_sent"
PING_TEXT = ("PING: notes-pipeline VERIFY done — report at "
             "~/.hermes/profiles/manager/state/notes-pipeline-verify.md. "
             "Manager: review + merge worker branches.")


def kb(*args):
    env = dict(os.environ, HERMES_KANBAN_BOARD=BOARD)
    r = subprocess.run(["hermes", "kanban"] + list(args),
                       capture_output=True, text=True, env=env, timeout=60)
    return r.returncode, (r.stdout + r.stderr).strip()


def tasks():
    rc, out = kb("list", "--json")
    if rc != 0:
        return None, f"list failed: {out[:200]}"
    try:
        return json.loads(out), None
    except Exception as e:
        return None, f"json parse failed: {e}"


def main():
    data, err = tasks()
    if data is None:
        print(f"WARN could not read board: {err}")
        return
    by_id = {t.get("id"): t for t in data if t.get("id")}
    if FINAL in by_id and by_id[FINAL].get("status") == "done":
        print(f"PIPELINE COMPLETE: {FINAL} done — board finished, remove this cron.")
        return

    if PING_TASK:
        marker = PING_MARKER
        if by_id.get(PING_TASK, {}).get("status") == "done" and not os.path.exists(marker):
            open(marker, "w").write(str(time.time()))
            print(PING_TEXT)

    for ups, down in CHAIN:
        for u in ups:
            kb("link", u, down)

    data, err = tasks()
    if data is None:
        print(f"WARN could not re-read board after link self-heal: {err}")
        return
    by_id = {t.get("id"): t for t in data if t.get("id")}

    actions = []
    for ups, down in CHAIN:
        up_states = [by_id.get(u, {}).get("status") for u in ups]
        down_s = by_id.get(down, {}).get("status")
        all_done = all(s == "done" for s in up_states)
        if all_done and down_s == "blocked":
            kb("unblock", down)
            actions.append(f"unblocked {down} (upstream done: {', '.join(ups)})")
        elif not all_done and down_s in ("ready", "running"):
            if down_s == "running":
                fresh, _ = tasks()
                fby = {t.get("id"): t for t in fresh or []}
                if all(fby.get(u, {}).get("status") == "done" for u in ups):
                    continue
                kb("reclaim", down, "--reason",
                   "watchdog: upstream(s) not done — premature spawn")
                actions.append(
                    f"RECLAIMED premature {down} (worker killed; upstreams: "
                    f"{dict(zip(ups, [fby.get(u, {}).get('status') for u in ups]))})")
                down_s = "ready"
            kb("block", down, "watchdog: upstream(s) not done")
            actions.append(f"blocked {down} (gate: upstreams not all done: {dict(zip(ups, up_states))})")

    for t in data:
        if t.get("status") == "running":
            try:
                started = float(t.get("started_at") or 0)
            except (TypeError, ValueError):
                started = 0.0
            if started and (time.time() - started) > STALE_HOURS * 3600:
                kb("reclaim", t["id"])
                actions.append(f"RECLAIMED stale running {t['id']} (>{STALE_HOURS}h)")

    if actions:
        print(f"{BOARD} pipeline advanced:\n- " + "\n- ".join(actions))


if __name__ == "__main__":
    main()