"""Bearer auth on the flat router for NON-LOOPBACK callers (audit 2026-12-04 C2).

Why this exists
---------------
`zai_proxy.py` had no inbound authentication at all. On loopback that is fine —
the kernel already proves the caller is local. The vulnerability was the mesh:

    # /etc/fips/fips.d/40-router.nft   (before)
    tcp dport 9099 accept          # ← no source scope, no auth
    tcp dport 9110 accept

combined with `socat TCP6-LISTEN:<fips0>:9099 … TCP:127.0.0.1:9099`. Any of the
~14 allowlisted mesh peers could run a completion — or read `/quota` — with no
credential, on the fleet's budget. Measured: node-b → node-f over fips0, no auth,
HTTP 200 (see the audit report).

Why not just source-scope the nft rule?
---------------------------------------
Router sharing over the mesh is **intentional** (roles/16-router-mesh and
17-root-active: followers forward 127.0.0.1:9099 to the leader). A source rule
bounds *which hosts*, never *who is trustworthy*: a compromised peer sources its
own tunnel address. So the address rule is defence in depth, and the bearer check
is the actual control.

The auth check must live HERE, in the HTTP server, not in a proxy in front of it
-----------------------------------------------------------------------------
The follower transport is `socat … TCP6:<leader>:9099`: a raw byte relay. It
cannot add a header. If the leader demanded a token that no follower could send,
the intended design would break. So:
  * loopback (127.0.0.1 / ::1) is EXEMPT — that is the contract the socat mesh
    relay depends on, and it is exactly as safe as the old local-only proxy;
  * non-loopback callers must present the token.
The relay that followers DO use to reach the leader injects the token on
loopback (`router_token_relay.py`), which is what upgrades the mesh path from
"whatever socat forwarded" to "authenticated".

Failure mode that matters
-------------------------
Fails CLOSED. No token configured on a non-loopback bind ⇒ non-loopback callers
are refused, never served. A deploy that loses the secret breaks the mesh
forward (visible, 401) instead of silently re-opening the fleet's budget.
"""
from __future__ import annotations

import importlib.util
import sys
import types

import pytest

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_proxy():
    """Import zai_proxy.py by path under a synthetic module name.

    `scripts/engine` is not a package and the module has heavy import-time side
    effects guarded by its own import block; loading it by path is the repo
    convention used by tests/test_zai_aliases.py and friends. The engine dir must
    be on sys.path first: zai_proxy imports its siblings (`router_state`,
    `flat_router`, …) as top-level modules, so it must not be loaded as a package.
    """
    engine = ROOT / "scripts" / "engine"
    if str(engine) not in sys.path:
        sys.path.insert(0, str(engine))
    spec = importlib.util.spec_from_file_location(
        "zai_proxy_routeauth", ROOT / "scripts" / "engine" / "zai_proxy.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def zp():
    return _load_proxy()


# ── address classification ──────────────────────────────────────────────────

@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "::ffff:127.0.0.1"])
def test_loopback_peers_are_exempt(zp, peer):
    """The socat mesh relay dials 127.0.0.1, so loopback must never need a token."""
    assert zp._route_auth_exempt_peer(peer) is True


@pytest.mark.parametrize("peer", [
    "fd00:db8::1",   # a real fips0 address (node-f)
    "10.0.0.5",
    "192.0.2.2.32",
    "::ffff:10.0.0.5",
])
def test_non_loopback_peers_are_not_exempt(zp, peer):
    assert zp._route_auth_exempt_peer(peer) is False


# ── token comparison ────────────────────────────────────────────────────────

def test_missing_config_on_non_loopback_fails_closed(zp, monkeypatch):
    monkeypatch.setattr(zp, "_ROUTE_AUTH_TOKEN", "")
    assert zp._route_auth_ok("", "10.0.0.9") is False
    assert zp._route_auth_ok("Bearer anything", "10.0.0.9") is False


def test_wrong_token_rejected(zp, monkeypatch):
    monkeypatch.setattr(zp, "_ROUTE_AUTH_TOKEN", "s3cret-token-value")
    assert zp._route_auth_ok("Bearer nope", "10.0.0.9") is False
    assert zp._route_auth_ok("", "10.0.0.9") is False
    assert zp._route_auth_ok("Bearer s3cret-token-valu", "10.0.0.9") is False


def test_right_token_accepted(zp, monkeypatch):
    monkeypatch.setattr(zp, "_ROUTE_AUTH_TOKEN", "s3cret-token-value")
    assert zp._route_auth_ok("Bearer s3cret-token-value", "10.0.0.9") is True
    # header case + scheme case must not matter
    assert zp._route_auth_ok("bearer s3cret-token-value", "10.0.0.9") is True


def test_x_router_token_accepted_as_alternative(zp, monkeypatch):
    """`lan-share-sidecar.py` accepts X-Router-Token; the router must agree so a
    deployment has ONE credential format, not two."""
    monkeypatch.setattr(zp, "_ROUTE_AUTH_TOKEN", "s3cret-token-value")
    assert zp._route_auth_ok("", "10.0.0.9",
                             x_router_token="s3cret-token-value") is True
    assert zp._route_auth_ok("", "10.0.0.9",
                             x_router_token="wrong") is False


def test_loopback_is_served_even_with_no_token(zp, monkeypatch):
    monkeypatch.setattr(zp, "_ROUTE_AUTH_TOKEN", "")
    assert zp._route_auth_ok("", "127.0.0.1") is True
    monkeypatch.setattr(zp, "_ROUTE_AUTH_TOKEN", "s3cret-token-value")
    assert zp._route_auth_ok("", "127.0.0.1") is True


def test_comparison_is_constant_time(zp, monkeypatch):
    """A token check that short-circuits on the first mismatched byte is a
    timing oracle on a shared mesh. Use hmac.compare_digest."""
    import hmac
    calls = {"n": 0}

    def spy(a, b):
        calls["n"] += 1
        return hmac.compare_digest(a.encode(), b.encode())

    monkeypatch.setattr(zp.hmac, "compare_digest", spy)
    monkeypatch.setattr(zp, "_ROUTE_AUTH_TOKEN", "s3cret-token-value")
    zp._route_auth_ok("Bearer s3cret-token-value", "10.0.0.9")
    assert calls["n"] >= 1, "token comparison must go through hmac.compare_digest"


# ── token discovery ─────────────────────────────────────────────────────────

def test_token_env_name_is_the_one_router_json_declares():
    """state/fleet/router.json declares auth.token_env=DISPATCH_GATE_PROXY_TOKEN
    and token_ref=openbao:secret/fleet/router-token. The proxy must read exactly
    that name, or the config-as-code contract is decoration."""
    import json
    cfg = json.loads((ROOT / "state" / "fleet" / "router.json").read_text())
    assert cfg["auth"]["token_env"] == "DISPATCH_GATE_PROXY_TOKEN"
    assert cfg["auth"]["scheme"] == "bearer"


def test_token_loaded_from_file_when_env_absent(zp, monkeypatch, tmp_path):
    """The mesh secret is delivered as a file (0600) by the Ansible role; the
    env var is the OpenBao/systemd path. Support both, file wins only when the
    env is empty, and never accept a whitespace-only value."""
    tok = tmp_path / "router_token"
    tok.write_text("file-token-value\n")
    monkeypatch.delenv("DISPATCH_GATE_PROXY_TOKEN", raising=False)
    got = zp._load_route_auth_token(token_file=str(tok))
    assert got == "file-token-value"

    monkeypatch.setenv("DISPATCH_GATE_PROXY_TOKEN", "  ")
    assert zp._load_route_auth_token(token_file=str(tok)) == "file-token-value"

    monkeypatch.setenv("DISPATCH_GATE_PROXY_TOKEN", " env-token ")
    assert zp._load_route_auth_token(token_file=str(tok)) == "env-token"

    tok.write_text("   \n")
    monkeypatch.delenv("DISPATCH_GATE_PROXY_TOKEN", raising=False)
    assert zp._load_route_auth_token(token_file=str(tok)) == ""


def test_missing_token_file_is_empty_not_an_exception(zp, monkeypatch):
    monkeypatch.delenv("DISPATCH_GATE_PROXY_TOKEN", raising=False)
    assert zp._load_route_auth_token(token_file="/nonexistent/router_token") == ""


# ── which endpoints are gated ───────────────────────────────────────────────

@pytest.mark.parametrize("path,needs_auth", [
    ("/v1/chat/completions", True),
    ("/quota", True),          # leaks the fleet's budget + provider state
    ("/v1/pricing", True),     # leaks cost structure / lane inventory
    ("/kalman-pricing", True),
    ("/pressure", True),
    ("/tier", True),
    ("/health", False),        # liveness only; no data, no spend
    ("/healthz", False),
])
def test_gate_scope(zp, path, needs_auth):
    assert zp._route_path_needs_auth(path) is needs_auth
