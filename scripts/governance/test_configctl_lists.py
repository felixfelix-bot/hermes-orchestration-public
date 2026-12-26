#!/usr/bin/env python3
"""Tests: configctl subset mode must treat managed LIST roots atomically.

A managed list (e.g. ``agent.disabled_toolsets``) is flattened to one leaf per
index. Index-wise subset policy cannot delete trailing indices, so a shorter
desired list would silently leave a superset live. These tests pin the
atomic-root behaviour (RED before the fix).

Run: /usr/bin/python3 -m pytest scripts/governance/test_configctl_lists.py -v
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIGCTL = HERE / "configctl.py"


def _load():
    spec = importlib.util.spec_from_file_location("configctl_lists_mod", CONFIGCTL)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cc = _load()


def _w(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _spec(live: Path, rendered: dict, managed_keys: list[str]) -> dict:
    return {
        "name": "profile.x",
        "kind": "profile",
        "mode": "subset",
        "format": "yaml",
        "managed_keys": managed_keys,
        "rendered": rendered,
        "desired": "config/desired/profiles/x.delta.yaml",
        "live": str(live),
    }


def test_list_root_diff_is_atomic(tmp_path: Path) -> None:
    live = tmp_path / "config.yaml"
    _w(live, "agent:\n  disabled_toolsets:\n    - homeassistant\n")
    rendered = {"agent": {"disabled_toolsets": ["homeassistant", "browser", "computer_use"]}}
    diffs = cc._file_diffs(_spec(live, rendered, ["agent.disabled_toolsets.*"]),
                           tmp_path, str(tmp_path))
    assert ("key", "agent.disabled_toolsets") in {(d["kind"], d["key"]) for d in diffs}, diffs
    # no per-index diffs leaked
    assert not any(str(d.get("key", "")).rsplit(".", 1)[-1].isdigit() for d in diffs), diffs


def test_list_root_apply_replaces_whole_list(tmp_path: Path) -> None:
    live = tmp_path / "config.yaml"
    _w(live, "agent:\n  disabled_toolsets:\n    - homeassistant\n    - browser\n"
             "    - computer_use\n    - vision\n")
    rendered = {"agent": {"disabled_toolsets": ["homeassistant", "browser"]}}
    spec = _spec(live, rendered, ["agent.disabled_toolsets.*"])
    cc._apply_file(spec, tmp_path)
    doc = cc.read_doc(live, "yaml")
    assert doc["agent"]["disabled_toolsets"] == ["homeassistant", "browser"], doc


def test_list_root_no_drift_when_equal(tmp_path: Path) -> None:
    live = tmp_path / "config.yaml"
    _w(live, "agent:\n  disabled_toolsets:\n    - browser\n    - computer_use\n")
    rendered = {"agent": {"disabled_toolsets": ["browser", "computer_use"]}}
    diffs = cc._file_diffs(_spec(live, rendered, ["agent.disabled_toolsets.*"]),
                           tmp_path, str(tmp_path))
    assert diffs == [], diffs


if __name__ == "__main__":
    import sys
    raise SystemExit(__import__("pytest").main([__file__, "-v"] + sys.argv[1:]))
