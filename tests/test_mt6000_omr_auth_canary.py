#!/usr/bin/env python3
"""Tests for mt6000_omr_auth_canary.py (SS2022 auth health)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location("omrc", HERE / "mt6000_omr_auth_canary.py")
omrc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(omrc)


def good() -> dict[str, str]:
    return {
        "password_len": "89",
        "password_parts": "2",
        "get_config": "0",
        "socks": "301",
        "egress": "167.235.218.44",
        "dns": "142.251.154.119",
    }


def test_parse_info():
    info = omrc.parse_info("password_len=89\nsocks=301\nnoise\n")
    assert info == {"password_len": "89", "socks": "301"}


def test_healthy():
    verdict = omrc.evaluate(good())
    assert verdict["ok"]
    assert verdict["reasons"] == []
    assert "password" not in verdict["observed"]


def test_bare_psk_rejected():
    info = good()
    info["password_len"] = "43"
    info["password_parts"] = "1"
    verdict = omrc.evaluate(info)
    assert not verdict["ok"]
    assert "password_not_serverpsk_userpsk" in verdict["reasons"]


def test_short_password_rejected():
    info = good()
    info["password_len"] = "20"
    info["password_parts"] = "1"
    verdict = omrc.evaluate(info)
    assert not verdict["ok"]
    assert "password_too_short" in verdict["reasons"]
    assert "password_not_serverpsk_userpsk" in verdict["reasons"]


def test_get_config_pending_rejected():
    info = good()
    info["get_config"] = "1"
    verdict = omrc.evaluate(info)
    assert not verdict["ok"]
    assert "get_config_pending" in verdict["reasons"]


def test_socks_auth_failure_rejected():
    info = good()
    info["socks"] = "000"
    verdict = omrc.evaluate(info)
    assert not verdict["ok"]
    assert "socks_auth_failed" in verdict["reasons"]


def test_egress_mismatch_rejected():
    info = good()
    info["egress"] = "192.0.2.2.1"
    verdict = omrc.evaluate(info)
    assert not verdict["ok"]
    assert "egress_mismatch" in verdict["reasons"]


def test_dns_failure_rejected():
    info = good()
    info["dns"] = ""
    verdict = omrc.evaluate(info)
    assert not verdict["ok"]
    assert "dns_failed" in verdict["reasons"]


def test_dns_answer_is_observed():
    verdict = omrc.evaluate(good())
    assert verdict["observed"]["dns"] == "142.251.154.119"


def test_ssh_error_only_reports_ssh_failed():
    verdict = omrc.verdict_for_probe({}, "ssh: connect to host ... failed")
    assert not verdict["ok"]
    assert verdict["reasons"] == ["ssh_failed"]
    assert verdict["observed"] == {}
    assert "MT6000" in verdict["hint"]


def test_verdict_for_probe_healthy():
    verdict = omrc.verdict_for_probe(good(), "")
    assert verdict["ok"]


def test_missing_fields_rejected():
    verdict = omrc.evaluate({})
    assert not verdict["ok"]
    assert "password_too_short" in verdict["reasons"]
    assert "socks_auth_failed" in verdict["reasons"]
    assert "dns_failed" in verdict["reasons"]
