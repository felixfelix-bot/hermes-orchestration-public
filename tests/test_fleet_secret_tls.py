"""TLS CA handling in fleet_secret (OpenBao mesh TLS).

Hermetic: no network, no real CA file. The context factory is patched so the
test asserts the cafile selection rather than the certificate contents.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


fs = _load("fleet_secret_tls", "scripts/fleet/fleet_secret.py")


def test_http_has_no_tls_context(monkeypatch):
    monkeypatch.setenv("OPENBAO_ADDR", "http://127.0.0.1:8200")
    assert fs._ssl_context() is None


def test_https_uses_openbao_cacert(monkeypatch):
    monkeypatch.setenv("OPENBAO_ADDR", "https://[fd79::1]:8200")
    monkeypatch.setenv("OPENBAO_CACERT", "/tmp/openbao-ca.pem")
    seen = {}

    def fake_context(cafile=None):
        seen["cafile"] = cafile
        return object()

    monkeypatch.setattr(fs.ssl, "create_default_context", fake_context)
    assert fs._ssl_context() is not None
    assert seen["cafile"] == "/tmp/openbao-ca.pem"


def test_https_falls_back_to_bao_cacert(monkeypatch):
    monkeypatch.setenv("OPENBAO_ADDR", "https://[fd79::1]:8200")
    monkeypatch.delenv("OPENBAO_CACERT", raising=False)
    monkeypatch.setenv("BAO_CACERT", "/tmp/bao-ca.pem")
    seen = {}

    def fake_context(cafile=None):
        seen["cafile"] = cafile
        return object()

    monkeypatch.setattr(fs.ssl, "create_default_context", fake_context)
    fs._ssl_context()
    assert seen["cafile"] == "/tmp/bao-ca.pem"


def test_https_without_ca_uses_default_store(monkeypatch):
    monkeypatch.setenv("OPENBAO_ADDR", "https://openbao.example")
    monkeypatch.delenv("OPENBAO_CACERT", raising=False)
    monkeypatch.delenv("BAO_CACERT", raising=False)
    seen = {}

    def fake_context(cafile=None):
        seen["cafile"] = cafile
        return object()

    monkeypatch.setattr(fs.ssl, "create_default_context", fake_context)
    fs._ssl_context()
    assert seen["cafile"] is None
