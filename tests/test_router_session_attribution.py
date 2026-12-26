#!/usr/bin/env python3
"""Router-side session attribution — TDD for the ~50% NULL session_id defect.

Regression under test (consult 2026-10-09): the hub `api_calls` table held
533,430 rows of which 267,293 (~50%) had `session_id IS NULL`, because the
router stamped `api_calls.session_id` ONLY from the client-supplied
`X-Hermes-Session` header. Any client that did not send it (older agents, curl
probes, tunnel peers, non-CLI clients) produced unattributed rows, and the
Kalman endpoint models could not be re-derived on complete data.

The router is the one chokepoint EVERY inference call passes through, so the
attribution guarantee belongs in the router, not in each client/provider
profile. When the header is absent the router must stamp a deterministic,
`auto:`-namespaced fallback id — never NULL, never mistakable for a real client
session id, and stable per origin so the endpoint models can converge.

RED first: `_attribution_session_id`, `_resolve_session_id` and
`ATTRIB_SYNTHETIC_PREFIX` do not exist before the change (AttributeError).

Run: python3 -m pytest tests/test_router_session_attribution.py -q
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"

# Resolve sibling modules (router_state, router_error_body, src/*) to THIS tree.
sys.path.insert(0, str(ENG))
sys.path.insert(0, str(ENG / "src"))


def _load_zp():
    """Load scripts/engine/zai_proxy.py under a private module name.

    Mirrors tests/test_zai_proxy_alias_load.py: spec_from_file_location +
    exec_module (the module is registered under a non-canonical name so the
    aliasing hook does not fire).
    """
    name = "zp_attr_test"
    spec = importlib.util.spec_from_file_location(name, ENG / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


zp = _load_zp()


# ── _attribution_session_id: the core decision helper ───────────────────────

def test_explicit_header_wins_verbatim():
    """A real client session id is never rewritten."""
    assert zp._attribution_session_id("sess-abc") == "sess-abc"
    assert zp._attribution_session_id("  sess-abc  ") == "sess-abc"


def test_missing_header_yields_non_null_synthetic_with_reserved_prefix():
    """The headline fix: absent header must NOT leave session_id NULL."""
    sid = zp._attribution_session_id(None)
    assert isinstance(sid, str) and sid
    assert sid.startswith(zp.ATTRIB_SYNTHETIC_PREFIX)
    assert sid != ""


def test_blank_header_is_treated_as_missing():
    for blank in ("", "   ", "\t"):
        assert zp._attribution_session_id(blank).startswith(zp.ATTRIB_SYNTHETIC_PREFIX)


def test_synthetic_is_deterministic_and_origin_sensitive():
    """Stable per origin (so endpoint models converge), distinct across origins."""
    a = zp._attribution_session_id(None, user_agent="OpenAI/Python 2.24.0")
    b = zp._attribution_session_id(None, user_agent="OpenAI/Python 2.24.0")
    c = zp._attribution_session_id(None, user_agent="curl/8.5.0")
    assert a == b
    assert a != c


def test_tunnel_label_takes_precedence_over_ua():
    sid = zp._attribution_session_id(None, caller="ua:OpenAI/Python", tunnel="node-b")
    assert sid.startswith(zp.ATTRIB_SYNTHETIC_PREFIX)
    assert "node-b" in sid


def test_resolved_process_caller_beats_user_agent():
    sid = zp._attribution_session_id(
        None, caller="/usr/bin/python3 -m hermes_cli.main gateway run",
        user_agent="OpenAI/Python 2.24.0")
    assert "python" in sid
    assert "OpenAI" not in sid


def test_ua_fallback_used_when_no_process_resolved():
    sid = zp._attribution_session_id(None, caller="ua:OpenAI/Python 2.24.0")
    assert sid.startswith(zp.ATTRIB_SYNTHETIC_PREFIX)
    assert "OpenAI" in sid


def test_result_is_bounded_and_slug_safe():
    """No control chars / whitespace leak into the stored value."""
    sid = zp._attribution_session_id(None, user_agent="evil\x00\n\tUA with spaces")
    assert len(sid) <= zp.ATTRIB_MAXLEN
    assert "\n" not in sid and "\t" not in sid and "\x00" not in sid and " " not in sid


# ── _resolve_session_id: header-mapping adapter the handler calls ───────────

def test_resolve_prefers_header_mapping():
    h = {"X-Hermes-Session": "hdr-1", "User-Agent": "x"}
    assert zp._resolve_session_id(h) == "hdr-1"


def test_resolve_uses_tunnel_header_when_session_absent():
    h = {"X-Hermes-Tunnel": "peer-a", "User-Agent": "x"}
    sid = zp._resolve_session_id(h)
    assert sid.startswith(zp.ATTRIB_SYNTHETIC_PREFIX) and "peer-a" in sid


def test_resolve_stamps_when_mapping_is_empty():
    assert zp._resolve_session_id({}).startswith(zp.ATTRIB_SYNTHETIC_PREFIX)


def test_resolve_never_raises_on_broken_mapping():
    class Boom:
        def get(self, *a, **k):
            raise RuntimeError("nope")
    assert zp._resolve_session_id(Boom()).startswith(zp.ATTRIB_SYNTHETIC_PREFIX)


def test_synthesized_prefix_is_reserved_and_documented():
    """The prefix must be a stable reserved namespace, not a session-like id."""
    assert zp.ATTRIB_SYNTHETIC_PREFIX.endswith(":")
    assert not zp.ATTRIB_SYNTHETIC_PREFIX.startswith("sess")


# ── handler wiring: the helpers must actually be CALLED by the request path ──
# The unit tests above cannot see whether Handler.do_POST calls the resolver.
# Without this guard, deleting the wiring line leaves the whole suite green
# while api_calls.session_id silently goes back to ~50% NULL — the
# phantom-control class the D-137 merge ritual exists to catch. Source-level
# enforcement is the established pattern here (cf. test_no_direct_deploy_calls.py).
_SRC = (ENG / "zai_proxy.py").read_text(encoding="utf-8")


def test_handler_wires_the_resolver_into_the_request_path():
    """do_POST must assign self._session_id from the resolver, and the
    pre-fix header-only stamping must be gone."""
    assert "self._session_id = _resolve_session_id(" in _SRC, (
        "Handler.do_POST no longer stamps self._session_id from "
        "_resolve_session_id — api_calls.session_id would go back to ~50% NULL")
    assert 'self.headers.get("X-Hermes-Session", "")' not in _SRC, (
        "the legacy header-only stamping is back; the router would again fail "
        "open (NULL) for every client that sends no X-Hermes-Session header")


def test_resolver_is_called_after_caller_attribution():
    """The synthetic bucket uses the resolved process caller as its origin, so
    the stamp must be computed AFTER _REQ_CTX.caller is set — reordering the
    two silently degrades attribution to the generic ua:/unknown bucket."""
    i_caller = _SRC.index("_REQ_CTX.caller = _resolved")
    i_stamp = _SRC.index("self._session_id = _resolve_session_id(")
    assert i_stamp > i_caller, (
        "session stamping now runs BEFORE caller attribution — the synthetic "
        "bucket can no longer use the resolved caller")
    assert 'caller=getattr(_REQ_CTX, "caller", None)' in _SRC
