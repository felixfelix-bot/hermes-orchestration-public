#!/usr/bin/env python3
"""Regression test for the cold-review retry ladder (t_5400cebd defect 2).

The live flap (router 503 `capacity_exhausted` on the first attempts, 200 later
for the identical payload) cannot be scheduled, so the ladder is exercised
against a local stub that reproduces the exact measured 503 body: fail the first
N attempts, then answer 200.

Checks:
  1. OLD behaviour — one attempt against the stub (503) fails and writes no
     artifact: this is the "lane unavailable" false signal.
  2. NEW ladder — REVIEW_ATTEMPTS rounds recover on the 3rd attempt and write
     the artifact.
  3. probe() with half the attempts failing reports `flapping`, not `down`.
  4. probe() reports `down` only when EVERY attempt failed, and a 1-attempt run
     can never report `down` at all.

Run: python3 tests/test_cold_review_runner_ladder.py
"""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

RUNNER = (Path(__file__).resolve().parent.parent
          / "scripts" / "operator" / "cold_review_runner.py")
FAIL_503 = json.dumps({"error": "all providers exhausted (flat router)",
                       "capacity_exhausted": True})
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


class Stub(http.server.BaseHTTPRequestHandler):
    fail_first = 2
    hits = 0
    log: list = []

    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers.get("content-length") or 0))
        Stub.hits += 1
        Stub.log.append(Stub.hits)
        if Stub.hits <= Stub.fail_first:
            self._reply(503, FAIL_503)
            return
        self._reply(200, json.dumps({
            "choices": [{"finish_reason": "stop", "index": 0,
                         "message": {"content": "OK", "role": "assistant"}}],
            "model": "glm-5.3", "usage": {"completion_tokens": 1}}))

    def _reply(self, code, body):
        raw = body.encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("X-Provider", "zai:ours")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        pass


def serve(port, fail_first):
    Stub.fail_first = fail_first
    Stub.hits = 0
    Stub.log = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def run(args, env=None, timeout=180):
    e = dict(os.environ)
    e.update(env or {})
    p = subprocess.run([sys.executable, str(RUNNER)] + args, capture_output=True,
                       text=True, env=e, timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ladder-test-"))
    prompt, header, out = tmp / "p.txt", tmp / "h.txt", tmp / "out.md"
    prompt.write_text("Reply with exactly: OK\n")
    header.write_text("reviewer_model: {model}\nserved: {served}\nstamp: {stamp}\n")
    port = 9413
    srv = serve(port, fail_first=2)
    proxy = f"http://127.0.0.1:{port}/v1/chat/completions"
    try:
        # 1. old single-attempt path
        rc, log = run([str(prompt), str(out), str(header), "glm-5.3"],
                      env={"PROXY": proxy, "REVIEW_ATTEMPTS": "1",
                           "REVIEW_BACKOFF_BASE": "0.2"})
        check("single_attempt_fails_on_503", rc == 1 and not out.exists())
        check("single_attempt_reports_verdict",
              "LANE VERDICT: unavailable" in log and "0/1 attempts" in log)

        # 2. ladder recovers on attempt 3
        Stub.hits = 0
        Stub.log = []
        rc, log = run([str(prompt), str(out), str(header), "glm-5.3"],
                      env={"PROXY": proxy, "REVIEW_ATTEMPTS": "4",
                           "REVIEW_BACKOFF_BASE": "0.2"})
        check("ladder_recovers", rc == 0 and out.exists())
        check("ladder_took_three_attempts", Stub.log == [1, 2, 3])
        check("ladder_reports_attempt_number", "attempt=3" in log)

        # 3. half-failing probes are a flap, not an outage
        Stub.hits = 0
        rc, log = run(["probe", "--model", "glm-5.3", "--n", "4",
                       "--max-tokens", "8"], env={"PROXY": proxy})
        check("probe_half_fail_is_flapping", "LANE: flapping" in log)

        # 4. down requires every attempt to fail; one attempt can never say down
        srv.shutdown()
        srv = serve(port + 1, fail_first=99)
        proxy = f"http://127.0.0.1:{port + 1}/v1/chat/completions"
        _, log4 = run(["probe", "--model", "glm-5.3", "--n", "4", "--max-tokens", "8"],
                      env={"PROXY": proxy})
        _, log1 = run(["probe", "--model", "glm-5.3", "--n", "1", "--max-tokens", "8"],
                      env={"PROXY": proxy})
        check("probe_all_fail_is_down", "LANE: down" in log4)
        check("probe_single_attempt_never_down",
              "unknown(single-attempt)" in log1 and "LANE: down" not in log1)
    finally:
        srv.shutdown()
    print(f"\n{PASS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
