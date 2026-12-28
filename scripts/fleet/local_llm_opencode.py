#!/usr/bin/env python3
"""Add (or update) the local llama.cpp provider in the operator's opencode config.

T14's opencode config is bespoke (not managed by role 52), so this merges a
`localllama` provider into ~/.config/opencode/opencode.json without touching the
rest of the file. A timestamped backup is written first; the operation is
idempotent.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import time

CONFIG = pathlib.Path(os.environ.get("OPENCODE_CONFIG", pathlib.Path.home() / ".config/opencode/opencode.json"))

PROVIDER = {
    "npm": "@ai-sdk/openai-compatible",
    "name": "Local llama.cpp",
    "options": {
        "baseURL": "http://127.0.0.1:8080/v1",
        "apiKey": "local",
    },
    "models": {
        "qwen2.5-coder-14b": {"name": "Qwen2.5 Coder 14B (local)"},
    },
}


def main() -> int:
    if not CONFIG.exists():
        print(f"error: {CONFIG} not found", file=sys.stderr)
        return 1

    text = CONFIG.read_text()
    try:
        cfg = json.loads(text)
    except json.JSONDecodeError as exc:
        print(f"error: {CONFIG} is not plain JSON ({exc}); refusing to rewrite", file=sys.stderr)
        return 1

    providers = cfg.setdefault("provider", {})
    if providers.get("localllama") == PROVIDER:
        print(f"already present: localllama in {CONFIG}")
        return 0

    stamp = time.strftime("%Y%m%dT%H%M%S")
    backup = CONFIG.with_name(CONFIG.name + f".bak-localllama-{stamp}")
    shutil.copy2(CONFIG, backup)

    providers["localllama"] = PROVIDER
    tmp = CONFIG.with_name(CONFIG.name + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    tmp.replace(CONFIG)

    print(f"updated {CONFIG} (backup: {backup.name})")
    print("model reference: localllama/qwen2.5-coder-14b")
    print("restart opencode to pick it up; select the model in the model picker")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
