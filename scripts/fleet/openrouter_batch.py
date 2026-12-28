#!/usr/bin/env python3
"""openrouter_batch.py — OpenRouter Batch API client (async, 24h window).

Batch is a submit/poll API, not a sync model swap:
  POST /api/v1/batches                 -> 202 {id, status, ...}
  GET  /api/v1/batches/{id}            -> status + inline results when done
  GET  /api/v1/batches?status=...      -> metadata list
  DELETE /api/v1/batches/{id}          -> only after a final status

Use the model's NORMAL slug (e.g. z-ai/glm-5.3-flash); OpenRouter selects the
batch variant. A model with no batch variant returns 400.

CLI:
  openrouter_batch.py submit --model M --input jobs.jsonl [--json]
  openrouter_batch.py status BATCH_ID [--json]
  openrouter_batch.py results BATCH_ID [--json]
  openrouter_batch.py list [--status in_progress] [--json]
  openrouter_batch.py delete BATCH_ID
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://openrouter.ai/api/v1/batches"
BATCH_DIR = Path.home() / ".hermes" / "bot"
BATCH_LOG = BATCH_DIR / "batches.jsonl"
DEFAULT_MODEL = "z-ai/glm-5.3-flash"
OUTPUT_HEAVY_MODEL = "deepseek/deepseek-v4.1-flash"
FINAL = {"completed", "failed", "expired", "cancelled"}


def api_key() -> str:
    key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if key:
        return key
    for path in (Path.home() / ".hermes" / ".env",
                 Path.home() / ".hermes" / "profiles" / "manager" / ".env"):
        try:
            for line in path.read_text(errors="ignore").splitlines():
                line = line.strip()
                if line.startswith("OPENROUTER_API_KEY=") and not line.startswith("#"):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            continue
    return ""


def _request(method: str, url: str, payload: dict | None = None,
             timeout: float = 60.0):
    key = api_key()
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY missing")
    data = None
    headers = {"Authorization": "Bearer " + key}
    if payload is not None:
        data = json.dumps(payload, default=str).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(body) if body.strip() else {})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"OpenRouter batch HTTP {exc.code}: {body[:800]}") from None


def _log(record: dict) -> None:
    try:
        BATCH_DIR.mkdir(parents=True, exist_ok=True)
        with BATCH_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")
    except Exception:
        pass


def normalize_model(model: str) -> str:
    model = (model or DEFAULT_MODEL).strip()
    # The API takes the normal slug; the batch variant is selected server-side.
    return model[:-6] if model.endswith(":batch") else model


def choose_model(kind: str = "background", max_tokens: int | None = None) -> str:
    """Cost-aware background choice.

    GLM 5.3 Flash batch is ~3x cheaper than its sync price on both input and
    output. DeepSeek batch is cheaper only for output-heavy work (its input rate
    is 2.5x the sync rate).
    """
    if kind == "output_heavy" or (max_tokens and max_tokens >= 2048):
        return OUTPUT_HEAVY_MODEL
    return DEFAULT_MODEL


def load_requests(path: str | os.PathLike) -> list[dict]:
    p = Path(path).expanduser()
    raw = p.read_text()
    items: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if isinstance(obj, dict):
            items.append(obj)
    if not items and raw.strip().startswith("["):
        items = json.loads(raw)
    out: list[dict] = []
    for i, item in enumerate(items):
        custom_id = str(item.get("custom_id") or f"req-{i + 1}")
        body = item.get("body")
        if not isinstance(body, dict):
            body = {k: v for k, v in item.items()
                    if k not in ("custom_id", "body")}
        out.append({"custom_id": custom_id, "body": body})
    if not out:
        raise SystemExit(f"{p}: no requests")
    ids = [r["custom_id"] for r in out]
    if len(ids) != len(set(ids)):
        raise SystemExit(f"{p}: duplicate custom_id")
    return out


def submit(model: str, requests: list[dict], provider: dict | None = None,
           completion_window: str = "24h", callback_url: str | None = None,
           timeout: float = 90.0) -> dict:
    # Field order matters: OpenRouter streams this body and rejects requests
    # before endpoint/model/provider/completion_window/callback_url.
    payload: dict = {"endpoint": "/v1/chat/completions",
                     "model": normalize_model(model)}
    if provider is not None:
        payload["provider"] = provider
    if completion_window:
        payload["completion_window"] = completion_window
    if callback_url:
        payload["callback_url"] = callback_url
    payload["requests"] = requests
    status, body = _request("POST", API, payload, timeout=timeout)
    if status not in (200, 202):
        raise RuntimeError(f"submit HTTP {status}: {body}")
    _log({"ts": time.time(), "event": "submit", "status": status,
          "batch_id": body.get("id"), "model": payload["model"],
          "requests": len(requests)})
    return body


def get(batch_id: str, timeout: float = 45.0) -> dict:
    _status, body = _request("GET", f"{API}/{batch_id}", timeout=timeout)
    return body


def list_batches(statuses: list[str] | None = None, limit: int = 100,
                 timeout: float = 45.0) -> dict:
    query = ""
    if statuses:
        query = "?" + "&".join("status=" + urllib.parse.quote(s) for s in statuses)
    _status, body = _request("GET", API + query + (("&" if query else "?") +
                                                   f"limit={int(limit)}"),
                             timeout=timeout)
    return body


def delete(batch_id: str, timeout: float = 45.0) -> dict:
    _status, body = _request("DELETE", f"{API}/{batch_id}", timeout=timeout)
    _log({"ts": time.time(), "event": "delete", "batch_id": batch_id})
    return body


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="OpenRouter Batch API client")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("submit")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--input", required=True)
    p.add_argument("--provider", default=None,
                   help="JSON object, e.g. '{\"allow_fallbacks\": true}'")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("status")
    p.add_argument("batch_id")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("results")
    p.add_argument("batch_id")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("list")
    p.add_argument("--status", action="append", default=None)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("delete")
    p.add_argument("batch_id")
    args = ap.parse_args(argv)

    if args.cmd == "submit":
        requests = load_requests(args.input)
        provider = json.loads(args.provider) if args.provider else None
        body = submit(args.model, requests, provider=provider)
        print(json.dumps(body, indent=1) if args.json else body.get("id"))
        return 0
    if args.cmd == "status":
        body = get(args.batch_id)
        print(json.dumps(body, indent=1) if args.json else
              f"{body.get('id')} {body.get('status')} "
              f"{body.get('request_counts')}")
        return 0
    if args.cmd == "results":
        body = get(args.batch_id)
        if args.json:
            print(json.dumps(body, indent=1))
        else:
            print(f"status={body.get('status')} usage={body.get('usage')}")
            for r in body.get("results") or []:
                print(r.get("custom_id"), "error" if r.get("error") else
                      (r.get("response") or {}).get("status_code"))
        return 0
    if args.cmd == "list":
        body = list_batches(args.status, args.limit)
        if args.json:
            print(json.dumps(body, indent=1))
        else:
            for b in body.get("data") or []:
                print(b.get("id"), b.get("status"), b.get("model"),
                      b.get("request_counts"))
        return 0
    if args.cmd == "delete":
        print(json.dumps(delete(args.batch_id), indent=1))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(__import__("sys").argv[1:]))
