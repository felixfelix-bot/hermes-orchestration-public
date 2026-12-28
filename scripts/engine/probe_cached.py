#!/usr/bin/env python3
import json, os, urllib.request, time, sys

KEY = None
for ep in ["/home/fleet/.hermes/profiles/manager/.env",
           "/home/fleet/.hermes/.env",
           "/home/fleet/.hermes/bot/.env"]:
    try:
        for line in open(ep, errors="ignore"):
            line = line.strip()
            if line.startswith("ZAI_OUR_KEY="):
                KEY = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
    except FileNotFoundError:
        pass
    if KEY:
        break

assert KEY, "no key"

UPSTREAM = "https://api.z.ai/api/coding/paas/v4"
QUOTA_URL = "https://api.z.ai/api/monitor/usage/quota/limit"

def quota():
    req = urllib.request.Request(QUOTA_URL, headers={"Authorization": f"Bearer {KEY}", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())

def call(messages):
    body = json.dumps({
        "model": "glm-5.3",
        "messages": messages,
        "max_tokens": 16,
        "temperature": 0,
    }).encode()
    req = urllib.request.Request(UPSTREAM + "/chat/completions", data=body,
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())

# Build ~2500-token deterministic prefix
para = ("The quick brown fox jumps over the lazy dog while the sun rises over the "
        "distant mountains and the river flows gently through the valley below. ")
PREFIX = para * 60  # ~ 60 * 22 words ~ 1300 words ~ 2500 tokens

messages = [
    {"role": "system", "content": PREFIX},
    {"role": "user", "content": "Reply with OK"},
]

print("=== QUOTA BEFORE ===", flush=True)
q0 = quota()
print(json.dumps(q0, indent=2), flush=True)

print("=== CALL 1 ===", flush=True)
r1 = call(messages)
u1 = r1.get("usage", {})
print(json.dumps({"usage": u1, "model": r1.get("model"), "content": r1.get("choices",[{}])[0].get("message",{}).get("content")}, indent=2), flush=True)

print("=== CALL 2 ===", flush=True)
r2 = call(messages)
u2 = r2.get("usage", {})
print(json.dumps({"usage": u2, "model": r2.get("model"), "content": r2.get("choices",[{}])[0].get("message",{}).get("content")}, indent=2), flush=True)

print("=== QUOTA AFTER ===", flush=True)
q1 = quota()
print(json.dumps(q1, indent=2), flush=True)
