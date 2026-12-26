#!/usr/bin/env python3
"""buzz_reliability.py — the 2-week Buzz reliability gate before Signal retires (ADR-015).

Tracks a window during which Buzz must prove itself as the primary operator
channel. The gate passes when, over a full window, every operator message got a
responder reply within the SLA and there were no longer-than-allowed gaps.

State: ~/.hermes/bot/buzz_reliability.json
  {"window_start": <epoch|null>, "window_days": 14,
   "messages": <int>, "replies": <int>, "missed": <int>,
   "max_reply_latency_s": <int>, "last_operator_ts": <epoch>}

CLI:
  buzz_reliability.py start                 # begin/restart the window
  buzz_reliability.py record-message        # an operator message arrived
  buzz_reliability.py record-reply [--latency S]
  buzz_reliability.py status [--json]
  buzz_reliability.py gate                  # exit 0 if the gate has PASSED
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
STATE = HERMES / "bot" / "buzz_reliability.json"
REPLY_SLA_S = int(os.environ.get("BUZZ_REPLY_SLA_S", "300"))
MIN_MESSAGES = int(os.environ.get("BUZZ_MIN_MESSAGES", "5"))


def _load() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def _save(d: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(d, indent=1))


def _defaults() -> dict:
    return {"window_start": None, "window_days": 14, "messages": 0,
            "replies": 0, "missed": 0, "max_reply_latency_s": 0,
            "last_operator_ts": 0}


def gate(state: dict, now: float | None = None) -> dict:
    """Pure gate evaluation. Returns a verdict dict."""
    now = now if now is not None else time.time()
    ws = state.get("window_start")
    days = int(state.get("window_days", 14))
    if not ws:
        return {"pass": False, "reason": "window not started", "elapsed_days": 0.0}
    elapsed_days = (now - int(ws)) / 86400.0
    if elapsed_days < days:
        return {"pass": False, "reason": f"window open ({elapsed_days:.1f}/{days}d)",
                "elapsed_days": round(elapsed_days, 2)}
    if int(state.get("missed", 0)) > 0:
        return {"pass": False, "reason": f"{state['missed']} missed message(s)",
                "elapsed_days": round(elapsed_days, 2)}
    if int(state.get("messages", 0)) < MIN_MESSAGES:
        return {"pass": False, "reason": f"too few messages ({state.get('messages',0)}<{MIN_MESSAGES})",
                "elapsed_days": round(elapsed_days, 2)}
    return {"pass": True, "reason": "window complete, no misses",
            "elapsed_days": round(elapsed_days, 2)}


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("start")
    sub.add_parser("record-message")
    r = sub.add_parser("record-reply")
    r.add_argument("--latency", type=int, default=0)
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    sub.add_parser("gate")
    args = ap.parse_args(argv)

    st = {**_defaults(), **_load()}
    now = int(time.time())

    if args.cmd == "start":
        st = _defaults()
        st["window_start"] = now
        _save(st)
        print(f"buzz reliability window started ({st['window_days']}d)")
        return 0
    if args.cmd == "record-message":
        st["messages"] = int(st.get("messages", 0)) + 1
        st["last_operator_ts"] = now
        # a message with no reply within the SLA by the next message counts missed
        if st.get("awaiting_reply"):
            st["missed"] = int(st.get("missed", 0)) + 1
        st["awaiting_reply"] = True
        _save(st)
        print(f"messages={st['messages']}")
        return 0
    if args.cmd == "record-reply":
        st["replies"] = int(st.get("replies", 0)) + 1
        st["awaiting_reply"] = False
        if args.latency:
            st["max_reply_latency_s"] = max(int(st.get("max_reply_latency_s", 0)), args.latency)
            if args.latency > REPLY_SLA_S:
                st["missed"] = int(st.get("missed", 0)) + 1
        _save(st)
        print(f"replies={st['replies']}")
        return 0
    if args.cmd == "status":
        v = gate(st)
        out = {"state": st, "verdict": v, "sla_s": REPLY_SLA_S}
        print(json.dumps(out, indent=2) if args.json else
              f"buzz gate: {v['reason']} (messages={st.get('messages')}, "
              f"replies={st.get('replies')}, missed={st.get('missed')})")
        return 0
    if args.cmd == "gate":
        v = gate(st)
        print(json.dumps(v))
        return 0 if v["pass"] else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
