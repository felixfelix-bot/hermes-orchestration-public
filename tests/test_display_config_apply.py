#!/usr/bin/env python3
"""Tests for display_config_apply.py (D-135)."""
from __future__ import annotations

import importlib.util
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location(
    "dca", HERE / "display_config_apply.py")
dca = importlib.util.module_from_spec(spec); spec.loader.exec_module(dca)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


CFG = """\
display:
  interim_assistant_messages: true
  platforms:
    telegram:
      streaming: true
    marmot:
      tool_progress: 'off'
      long_running_notifications: false
  runtime_footer:
    enabled: false
  long_running_notifications: false
  busy_ack_detail: true
agent:
  gateway_notify_interval: 600
model:
  default: deepseek/deepseek-flash
"""

CFG_EXISTING = """\
display:
  long_running_notifications: false
  platforms:
    signal:
      streaming: false
      long_running_notifications: false
      extra_key: keepme
  busy_ack_detail: true
agent:
  gateway_notify_interval: 60
"""

# Minimal worker config (node-b): no `display:` block at all.
CFG_NODISPLAY = """\
model:
  default: deepseek/deepseek-flash
kanban:
  auto_decompose: false
compression:
  enabled: true
"""


def _verify_quiet(path):
    import importlib.util as _iu
    spec = _iu.spec_from_file_location(
        "dcv", HERE / "display_config_verify.py")
    dcv = _iu.module_from_spec(spec)
    spec.loader.exec_module(dcv)
    return dcv.check(path)


def main():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "config.yaml"
        p.write_text(CFG)
        n = dca.apply(p, 300)
        t = p.read_text()
        check("changed_first", n > 0)
        check("interval", "gateway_notify_interval: 300" in t)
        check("signal_block", "    signal:\n" in t)
        sig = t.split("    signal:\n", 1)[1]
        check("lrn_false", "long_running_notifications: false" in sig)
        check("interim_false", "interim_assistant_messages: false" in sig)
        check("busy_false", "busy_ack_detail: false" in sig)
        check("tool_off", "tool_progress: 'off'" in sig)
        # global display.long_running_notifications + marmot + signal all false
        check("global_untouched", t.count("long_running_notifications: false") == 3)
        # marmot untouched
        check("marmot_kept", "long_running_notifications: false" in
              t.split("marmot:", 1)[1].split("signal:", 1)[0])
        # idempotent
        n2 = dca.apply(p, 300)
        check("idempotent", n2 == 0)
        check("idempotent_bytes", p.read_text() == t)

        p2 = Path(d) / "existing.yaml"
        p2.write_text(CFG_EXISTING)
        n3 = dca.apply(p2, 300)
        t2 = p2.read_text()
        check("existing_changed", n3 > 0)
        check("existing_interval", "gateway_notify_interval: 300" in t2)
        s2 = t2.split("    signal:\n", 1)[1]
        check("existing_lrn_quiet", "long_running_notifications: false" in s2)
        check("existing_extra_kept", "extra_key: keepme" in s2)
        check("existing_streaming_kept", "streaming: false" in s2)
        # no duplicate signal platform
        check("existing_no_dup", t2.count("    signal:\n") == 1)
        n4 = dca.apply(p2, 300)
        check("existing_idempotent", n4 == 0)

        check("missing", dca.apply(Path(d) / "nope.yaml", 300) == -1)

        # No `display:` block → create it and pass the D-139 verify.
        p3 = Path(d) / "nodisplay.yaml"
        p3.write_text(CFG_NODISPLAY)
        check("nodisplay_problems_before", bool(_verify_quiet(p3)))
        n5 = dca.apply(p3, 300)
        check("nodisplay_changed", n5 > 0)
        t3 = p3.read_text()
        check("nodisplay_block", "display:\n  platforms:\n    signal:\n" in t3)
        check("nodisplay_quiet", _verify_quiet(p3) == [])
        check("nodisplay_kept", "auto_decompose: false" in t3)
        n6 = dca.apply(p3, 300)
        check("nodisplay_idempotent", n6 == 0)
        check("nodisplay_idempotent_bytes", p3.read_text() == t3)
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
