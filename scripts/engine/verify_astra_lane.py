#!/usr/bin/env python3
"""Prove the Astra spatial lane actually serves Astra — end to end, over HTTP.

WHY THIS IS A SCRIPT AND NOT A TEST: the bug it exists for was a SILENT
SUBSTITUTION. `tier/review-spatial` was requested, `glm-4.6v` answered, and
nothing in the response said so. A unit test of `_codex_scarcity` catches the
pricing order, but only a live call proves which family actually responded.

The check is deliberately about the SERVED model, not the requested one:
the request alias and the served model can differ, and "the router said ok"
is exactly the failure mode.

Usage: verify_astra_lane.py [--allow-glm-fallback]
Exit: 0 all required lanes served Astra (or the caller accepted the documented
      fallback), 1 a lane served the wrong family, 2 could not run (refuses).
"""
import argparse
import json
import sys
import urllib.error
import urllib.request

ROUTER = "http://localhost:9099/v1/chat/completions"

#: The spatial surfaces the operator cares about. `tier/review-spatial` is the
#: reviewer lane; `tier/spatial-worker` drives PCB layout/visual workers;
#: `tier/schematic-review` is circuit/EDA review.
LANES = ["gpt-6-astra", "tier/review-spatial", "tier/spatial-worker",
         "tier/schematic-review"]

#: Slugs that are ACCEPTABLE as a documented failover when Astra is unavailable.
#: Everything else is a silent substitution and a defect.
KNOWN_FALLBACKS = {"gpt-5.5", "gpt-5.6-terra", "gpt-5.6-luna", "glm-4.6v"}


def ask(model: str, timeout: int = 90) -> dict:
    body = json.dumps({"model": model,
                       "messages": [{"role": "user", "content": "say OK"}],
                       "max_tokens": 16}).encode()
    req = urllib.request.Request(ROUTER, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return {"http": r.status, "body": json.loads(r.read())}
    except urllib.error.HTTPError as e:
        try:
            return {"http": e.code, "body": json.loads(e.read())}
        except Exception:                                       # noqa: BLE001
            return {"http": e.code, "body": {}}
    except Exception as e:                                      # noqa: BLE001
        return {"http": None, "body": {}, "error": f"{type(e).__name__}: {e}"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow-glm-fallback", action="store_true")
    a = ap.parse_args()

    # Refuse rather than guess: if the router is not up, this proves nothing.
    try:
        with urllib.request.urlopen("http://localhost:9099/v1/models", timeout=10):
            pass
    except Exception as e:                                      # noqa: BLE001
        print(f"REFUSE: router not reachable on :9099 ({type(e).__name__}: {e})")
        return 2

    failures, ok = [], 0
    for lane in LANES:
        r = ask(lane)
        body = r.get("body") or {}
        served = body.get("model")
        http = r.get("http")

        if http == 200 and served == "gpt-6-astra":
            print(f"PASS  {lane:24s} -> served {served}")
            ok += 1
            continue
        if http == 200 and served in KNOWN_FALLBACKS:
            accepted = a.allow_glm_fallback or served != "glm-4.6v"
            mark = "FAIL" if not accepted else "WARN"
            print(f"{mark}  {lane:24s} -> served {served} (not Astra)")
            if accepted:
                print(f"        documented failover, but the caller asked for spatial "
                      f"Astra reasoning and did not get it")
            else:
                failures.append((lane, served))
            continue
        if http == 503:
            print(f"FAIL  {lane:24s} -> 503 {body.get('error')}")
            failures.append((lane, "503: " + str(body.get("error"))))
            continue
        print(f"FAIL  {lane:24s} -> http={http} served={served} "
              f"{r.get('error', '')}")
        failures.append((lane, f"http={http} served={served}"))

    print()
    if failures:
        print(f"RESULT: FAIL — {len(failures)} of {len(LANES)} lane(s) did not serve Astra")
        for lane, why in failures:
            print(f"  {lane}: {why}")
        return 1
    print(f"RESULT: PASS — {ok}/{len(LANES)} served gpt-6-astra")
    return 0


if __name__ == "__main__":
    sys.exit(main())
