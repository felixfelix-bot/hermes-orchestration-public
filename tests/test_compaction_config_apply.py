#!/usr/bin/env python3
"""Tests for compaction_config_apply.py — registry seeding only.

The D-136 imperative valve writer is GONE: the valve and `model.context_length`
are now config-as-code (config/desired/base + profiles/*.delta.yaml, reconciled
by configctl). These tests pin that the imperative API cannot come back.
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location(
    "cca", HERE / "compaction_config_apply.py")
cca = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cca)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def main():
    # The imperative valve writer must be GONE (single writer = config-as-code).
    check("no_valve_writer_api",
          not hasattr(cca, "apply") and not hasattr(cca, "valve_for"))

    # `--config` is no longer accepted, so no caller can write live config here.
    try:
        cca.main(["--config", "/tmp/does-not-matter.yaml"])
        check("config_arg_rejected", False)
    except SystemExit:
        check("config_arg_rejected", True)

    with tempfile.TemporaryDirectory() as d:
        reg = Path(d) / "reg.json"
        reg.write_text(json.dumps({"deepseek/deepseek-v4-flash": 1048576}))
        rc = cca.apply_registry(reg, cca._parse_aliases(
            ["deepseek/deepseek-flash:1048576", "deepseek-flash:1048576",
             "deepseek/deepseek-v4-flash:1048576"]))
        data = json.loads(reg.read_text())
        check("registry_aliases",
              data.get("deepseek/deepseek-flash") == 1048576
              and data.get("deepseek-flash") == 1048576)
        check("registry_changed", rc == 2)
        check("registry_idempotent", cca.apply_registry(reg, {
            "deepseek/deepseek-flash": 1048576}) == 0)
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
