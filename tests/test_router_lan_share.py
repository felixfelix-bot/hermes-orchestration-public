#!/usr/bin/env python3
"""Offline self-test for lan-share-sidecar.py.

Boots (1) a stub upstream that echoes decisions, (2) the sidecar, then asserts:
  - /health answers 200 without a token
  - chat completion without token -> 401, nothing forwarded
  - chat completion with wrong token -> 401
  - right token -> 200, Authorization stripped, X-Hermes-Session injected,
    client-supplied trust headers stripped, body verbatim
  - streaming (no Content-Length) response re-framed correctly
Exit 0 = all pass.
"""
import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
# Sidecar lives at scripts/fleet/lan-share-sidecar.py in the repo; next to the
# test when run from a scratch dir.
_CANDIDATES = [
    os.path.join(HERE, "lan-share-sidecar.py"),
    os.path.join(HERE, "..", "scripts", "fleet", "lan-share-sidecar.py"),
]
SIDECAR = next((c for c in _CANDIDATES if os.path.exists(c)), _CANDIDATES[0])

TOKEN = "test-token-123"
UP_PORT = 19099
SC_PORT = 19098

failures = []


def check(name, cond, detail=""):
    tag = "PASS" if cond else "FAIL"
    print(f"[{tag}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


class StubUpstream(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"status": "ok", "who": "stub-upstream"})
        else:
            self._json(200, {"who": "stub-upstream", "path": self.path})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length)
        seen = {
            "authorization": self.headers.get("Authorization", ""),
            "session": self.headers.get("X-Hermes-Session", ""),
            "priority": self.headers.get("X-Priority", ""),
            "task_type": self.headers.get("X-Task-Type", ""),
            "model_tier": self.headers.get("X-Model-Tier", ""),
        }
        if self.path == "/v1/chat/completions-stream":
            # streaming: no Content-Length, SSE-ish frames
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for i in range(3):
                frame = f'data: {{"i": {i}, "seen": {json.dumps(seen)}}}\n\n'.encode()
                self.wfile.write(b"%x\r\n" % len(frame) + frame + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            return
        self._json(200, {"seen": seen, "body": json.loads(body or b"{}")})

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def req(url, method="GET", headers=None, data=None, timeout=10):
    r = urllib.request.Request(url, method=method, headers=headers or {},
                               data=data)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e.headers


def main():
    # stub upstream
    up = http.server.ThreadingHTTPServer(("127.0.0.1", UP_PORT), StubUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()

    # token file + sidecar
    tmp = tempfile.mkdtemp(prefix="lanshare-test-")
    tokfile = os.path.join(tmp, "token")
    with open(tokfile, "w") as fh:
        fh.write(TOKEN + "\n")

    env = dict(os.environ,
               LAN_SHARE_PORT=str(SC_PORT),
               LAN_SHARE_UPSTREAM=f"127.0.0.1:{UP_PORT}",
               LAN_SHARE_TOKEN_FILE=tokfile,
               LAN_SHARE_BIND="127.0.0.1")
    proc = subprocess.Popen([sys.executable, SIDECAR], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(1.2)

    base = f"http://127.0.0.1:{SC_PORT}"
    try:
        # 1. /health exempt
        code, body, _ = req(f"{base}/health")
        check("health exempt (200, no token)", code == 200, f"code={code}")
        check("health identifies service", '"lan-share-sidecar"' in body, body)

        # 2. no token -> 401
        payload = json.dumps({"model": "glm-5.2", "messages": [
            {"role": "user", "content": "hi"}]}).encode()
        code, body, _ = req(f"{base}/v1/chat/completions", method="POST",
                            data=payload, headers={"Content-Type": "application/json"})
        check("no token -> 401", code == 401, f"code={code} body={body[:120]}")

        # 3. wrong token -> 401
        code, body, _ = req(f"{base}/v1/chat/completions", method="POST",
                            data=payload, headers={
                                "Content-Type": "application/json",
                                "Authorization": "Bearer wrong"})
        check("wrong token -> 401", code == 401, f"code={code}")

        # 4. X-Router-Token accepted
        code, body, _ = req(f"{base}/v1/models", headers={
            "X-Router-Token": TOKEN})
        check("X-Router-Token accepted", code == 200, f"code={code}")

        # 5. right token -> forwarded; trust stripped; attribution injected
        code, body, _ = req(f"{base}/v1/chat/completions", method="POST",
                            data=payload, headers={
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {TOKEN}",
                                "X-Priority": "sold",           # must be stripped
                                "X-Task-Type": "routstrd_sale",  # must be stripped
                                "X-Model-Tier": "heavy",         # must be stripped
                                "X-Hermes-Session": "spoofed",   # must be replaced
                            })
        check("authed POST -> 200", code == 200, f"code={code} body={body[:200]}")
        out = json.loads(body)
        seen = out.get("seen", {})
        check("Authorization stripped upstream", seen.get("authorization") == "",
              str(seen.get("authorization")))
        check("client X-Priority stripped", seen.get("priority") == "",
              str(seen.get("priority")))
        check("client X-Task-Type stripped", seen.get("task_type") == "",
              str(seen.get("task_type")))
        check("client X-Model-Tier stripped", seen.get("model_tier") == "",
              str(seen.get("model_tier")))
        check("attribution injected", seen.get("session", "").startswith("lanshare:"),
              str(seen.get("session")))
        check("body verbatim", out.get("body", {}).get("model") == "glm-5.2",
              body[:200])

        # 6. streaming re-frame
        code, body, _ = req(f"{base}/v1/chat/completions-stream", method="POST",
                            data=payload, headers={
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {TOKEN}"})
        ok = code == 200 and body.count('"i":') == 3 and body.endswith("0\r\n\r\n") is False
        check("streaming re-framed (3 frames, all read)", code == 200 and body.count('data:') == 3,
              f"code={code} body={body[:200]!r}")

        # 7. upstream down -> 502 (close the stub's socket: real dead upstream
        #    is connection-refused, immediate; a listening-but-silent socket
        #    would legitimately block until the sidecar's 600s timeout)
        up.shutdown()
        up.server_close()
        time.sleep(0.3)
        code, body, _ = req(f"{base}/v1/chat/completions", method="POST",
                            data=payload, headers={
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {TOKEN}"})
        check("upstream down -> 502", code == 502, f"code={code} body={body[:150]}")

        # 8. token rotation without restart
        with open(tokfile, "w") as fh:
            fh.write("rotated-token-456\n")
        os.utime(tokfile)  # ensure mtime bump
        time.sleep(0.2)
        code, _, _ = req(f"{base}/v1/models", headers={
            "X-Router-Token": TOKEN})
        check("old token rejected after rotation", code == 401, f"code={code}")
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            out, _ = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
        print("---- sidecar log ----")
        print(out.decode(errors="replace")[:2000])

    print(f"\n{'ALL PASS' if not failures else 'FAILURES: ' + ', '.join(failures)}")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
