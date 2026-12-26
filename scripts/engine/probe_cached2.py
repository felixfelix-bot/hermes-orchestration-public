#!/usr/bin/env python3
import json, urllib.request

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

UPSTREAM = "https://api.z.ai/api/coding/paas/v4"
QUOTA_URL = "https://api.z.ai/api/monitor/usage/quota/limit"

def quota():
    req = urllib.request.Request(QUOTA_URL, headers={"Authorization": f"Bearer {KEY}", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())

def call(messages):
    body = json.dumps({"model": "glm-5.3", "messages": messages,
                       "max_tokens": 16, "temperature": 0}).encode()
    req = urllib.request.Request(UPSTREAM + "/chat/completions", data=body,
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())

# FRESH uncached prefix (different text, same ~1637 tokens)
para = ("The curious cat sat on the warm windowsill watching the rain fall softly "
        "on the garden while the old clock ticked steadily in the quiet room. ")
PREFIX = para * 60
messages = [{"role": "system", "content": PREFIX},
            {"role": "user", "content": "Reply with OK"}]

q0 = quota()
print("BEFORE currentValue:", q0["data"]["limits"][0]["currentValue"], flush=True)
r = call(messages)
u = r.get("usage", {})
print("CALL3 usage:", json.dumps(u), flush=True)
q1 = quota()
print("AFTER currentValue:", q1["data"]["limits"][0]["currentValue"], flush=True)
