"""Tests for the egress-DNS / OMR-auth fleet-health components."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import fleet_component_health as fch  # noqa: E402


def test_probes_are_registered():
    assert "egress_dns" in fch.PROBES
    assert "omr_auth" in fch.PROBES


def test_missing_canaries_are_ok(monkeypatch, tmp_path):
    monkeypatch.setattr(fch, "EGRESS_DNS_CANARY", tmp_path / "missing-dns.json")
    monkeypatch.setattr(fch, "OMR_AUTH_CANARY", tmp_path / "missing-omr.json")
    assert fch.probe_egress_dns()["status"] == "ok"
    assert fch.probe_omr_auth()["status"] == "ok"


def test_egress_dns_success_is_ok(monkeypatch, tmp_path):
    p = tmp_path / "dns.json"
    p.write_text(json.dumps({"ok": True, "timer": "active",
                             "service_result": "success"}))
    monkeypatch.setattr(fch, "EGRESS_DNS_CANARY", p)
    out = fch.probe_egress_dns()
    assert out["status"] == "ok"
    assert out["timer"] == "active"


def test_egress_dns_failure_is_down(monkeypatch, tmp_path):
    p = tmp_path / "dns.json"
    p.write_text(json.dumps({"ok": False, "reasons": ["probe_unresolved"]}))
    monkeypatch.setattr(fch, "EGRESS_DNS_CANARY", p)
    out = fch.probe_egress_dns()
    assert out["status"] == "down"
    assert out["reasons"] == ["probe_unresolved"]


def test_omr_success_is_ok(monkeypatch, tmp_path):
    p = tmp_path / "omr.json"
    p.write_text(json.dumps({"ok": True,
                             "observed": {"password_parts": 2, "socks": "301"}}))
    monkeypatch.setattr(fch, "OMR_AUTH_CANARY", p)
    out = fch.probe_omr_auth()
    assert out["status"] == "ok"
    assert out["observed"]["password_parts"] == 2


def test_omr_failure_is_down(monkeypatch, tmp_path):
    p = tmp_path / "omr.json"
    p.write_text(json.dumps({"ok": False, "reasons": ["socks_auth_failed"]}))
    monkeypatch.setattr(fch, "OMR_AUTH_CANARY", p)
    out = fch.probe_omr_auth()
    assert out["status"] == "down"
    assert out["reasons"] == ["socks_auth_failed"]
