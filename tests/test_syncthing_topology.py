#!/usr/bin/env python3
"""Tests for scripts/fleet/syncthing_topology.py (mesh isolation)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import syncthing_topology as st  # noqa: E402

VPS1 = "N5E5XGH-I56QRX3-K65GTK7-AR2C5AH-WQRNN4D-ARCDRTH-GSP5B6J-6WFMKAH"
VPS2 = "HTLUR3R-QWCGFUG-NH4KDML-KYGLBFF-HPYXSLN-B3KV46C-J5HE7FC-ABFIEQX"
LOC1 = "FDKWKOC-WYAIZRF-UOOLXRO-6V2MHE7-BJH2MAC-FHAQNAI-TOVK5ER-JPUDJQD"
LOC2 = "F3ZBNGX-QKRVC6U-6RUCUBS-CCTYPEY-T6TVQ6J-OGLGMJ5-3P5BP6M-ZYNJ3Q3"

SAMPLE = f"""<configuration>
  <gui enabled="true" tls="false">
    <address>127.0.0.1:8385</address>
    <apikey>ABCDEF0123456789</apikey>
  </gui>
  <device id="{LOC1}" name="CobradorWave"><address>dynamic</address></device>
  <device id="{VPS1}" name="vps1"><address>tcp://66.92.204.38:22000</address></device>
  <folder id="x"><device id="{VPS2}"></device></folder>
</configuration>"""


def _write(tmp_path, text=SAMPLE):
    p = tmp_path / "config.xml"
    p.write_text(text)
    return p


def test_select_forbidden_preserves_order_and_intersects():
    assert st.select_forbidden([LOC1, VPS1, VPS2], [VPS2, VPS1]) == [VPS2, VPS1]
    assert st.select_forbidden([LOC1], [VPS1, VPS2]) == []


def test_parse_config_reads_key_gui_and_ids(tmp_path):
    cfg = st.parse_config(str(_write(tmp_path)))
    assert cfg["apikey"] == "ABCDEF0123456789"
    assert cfg["gui"] == "127.0.0.1:8385"
    assert set(cfg["device_ids"]) == {LOC1, VPS1, VPS2}


def test_discover_configs_includes_explicit(tmp_path):
    p = _write(tmp_path)
    assert str(p) in st.discover_configs([str(p)])


def test_isolate_dry_run_lists_actions_without_network(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "_api", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network!")))
    cfg = st.parse_config(str(_write(tmp_path)))
    actions = st.isolate(cfg, [VPS1, VPS2], disable_internet=True, dry_run=True)
    kinds = [a[0] for a in actions]
    assert kinds.count("delete-device") == 2
    assert "disable-internet" in kinds


def test_isolate_skips_when_no_apikey(tmp_path):
    cfg = st.parse_config(str(_write(tmp_path, "<configuration></configuration>")))
    assert st.isolate(cfg, [VPS1], False) == [("skip", "no apikey")]


def test_isolate_is_idempotent_when_already_off(tmp_path, monkeypatch):
    cfg = st.parse_config(str(_write(tmp_path)))
    monkeypatch.setattr(st, "_get_options",
                        lambda base, key: {"relaysEnabled": False,
                                           "globalAnnounceEnabled": False,
                                           "natEnabled": False})
    # No forbidden devices requested, internet already off -> no actions.
    assert st.isolate(cfg, [], disable_internet=True) == []


def test_isolate_patches_when_internet_on(tmp_path, monkeypatch):
    cfg = st.parse_config(str(_write(tmp_path)))
    monkeypatch.setattr(st, "_get_options",
                        lambda base, key: {"relaysEnabled": True,
                                           "globalAnnounceEnabled": True,
                                           "natEnabled": True})
    monkeypatch.setattr(st, "_api", lambda *a, **k: 200)
    actions = st.isolate(cfg, [], disable_internet=True)
    assert [a[0] for a in actions] == ["disable-internet"]


def test_main_dry_run_json(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(st, "CANDIDATE_CONFIGS", [])  # hermetic: explicit only
    p = _write(tmp_path)
    rc = st.main(["--config", str(p), "--forbid", VPS1, "--disable-internet",
                  "--dry-run", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out[0]["forbidden_present"] == [VPS1]


def test_main_unreadable_config_is_skipped(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(st, "CANDIDATE_CONFIGS", [])  # hermetic: explicit only
    rc = st.main(["--config", str(tmp_path / "nope.xml"), "--dry-run", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == []
