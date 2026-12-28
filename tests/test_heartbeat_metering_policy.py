"""Metering must come from PROOF, not from an address-classification enum.

Round-1 review finding, blocking. `_peer_hosts()` dropped every host where
`_classify(h) == "other"`. But `_classify()` is a narrow pattern matcher: it only
recognises `192.0.2.*`, `*.local`, `fd*` and `198.51.100.*`, and labels EVERYTHING
else `"other"`. So RFC1918 `10/8` and `172.16/12` — which are private and therefore
NOT metered — were classified `"other"` and silently dropped. A peer whose only
reachable path was `10.23.4.5` would be permanently dark.

Inverted policy: drop a host ONLY when it is PROVEN to be metered, i.e. an IP
literal that is globally routable. Private, loopback, link-local and ULA
addresses are never dropped. Hostnames we cannot resolve are never dropped
(cannot prove metered). An explicit per-peer `metered` metadata flag overrides
everything, because only the operator knows the billing arrangement.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "fleet_heartbeat.py"

PUBLIC = "203.0.113.128.219"
PUBLIC6 = "2a01:599:11d:2324:6e6e:7ff:fe50:cd79"
FIPS = "fd00:db8::1"
LAN = "192.0.2.2.43"
LAN10 = "10.23.4.5"
LAN172 = "172.16.5.9"
CGNAT = "100.64.7.7"


def _load(monkeypatch, tmp_path, env=None):
    for k in ("FLEET_HEARTBEAT_ALLOW_METERED_FALLBACK",
              "FLEET_HEARTBEAT_FORBID_METERED"):
        monkeypatch.delenv(k, raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("fleet_heartbeat", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "BOT", tmp_path / "bot")
    (tmp_path / "bot").mkdir(parents=True, exist_ok=True)
    return mod


# ── the blocking finding: private ranges must never be dropped ────────────────

def test_rfc1918_10_slash_8_is_not_metered(monkeypatch, tmp_path):
    """10/8 is private. Classifying it "other" and dropping it dark-ends a peer."""
    mod = _load(monkeypatch, tmp_path)
    assert mod._is_metered_host(LAN10) is False
    hosts = mod._peer_hosts({"name": "p", "hosts": [LAN, LAN10]}, {})
    assert LAN10 in hosts, f"a private 10/8 address was dropped: {hosts}"


def test_rfc1918_172_16_is_not_metered(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    assert mod._is_metered_host(LAN172) is False
    hosts = mod._peer_hosts({"name": "p", "hosts": [LAN, LAN172]}, {})
    assert LAN172 in hosts


def test_cgnat_is_not_metered(monkeypatch, tmp_path):
    """100.64/10 is shared address space (carrier NAT), not a metered uplink."""
    mod = _load(monkeypatch, tmp_path)
    assert mod._is_metered_host(CGNAT) is False


def test_a_private_only_peer_is_never_reduced_to_nothing(monkeypatch, tmp_path):
    """The regression this guards: dropping every "other" address left []."""
    mod = _load(monkeypatch, tmp_path)
    hosts = mod._peer_hosts({"name": "p", "hosts": [LAN10, LAN172]}, {})
    assert hosts, "a peer with only private addresses lost all candidates"


# ── genuinely public addresses ARE metered and still filtered ─────────────────

def test_a_public_ipv4_is_metered(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    assert mod._is_metered_host(PUBLIC) is True


def test_a_public_ipv6_is_metered(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    assert mod._is_metered_host(PUBLIC6) is True


def test_public_is_still_filtered_when_fips_exists(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    hosts = mod._peer_hosts({"name": "node-c", "hosts": [PUBLIC, FIPS]}, {})
    assert hosts == [FIPS], f"public offered alongside FIPS: {hosts}"


def test_public_only_peer_stays_reachable(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    hosts = mod._peer_hosts({"name": "vps", "hosts": [PUBLIC]}, {})
    assert hosts == [PUBLIC]


# ── proof, not guesswork ──────────────────────────────────────────────────────

def test_an_unresolvable_hostname_is_not_dropped(monkeypatch, tmp_path):
    """A hostname cannot be proven metered, so it must be kept (and tried)."""
    mod = _load(monkeypatch, tmp_path)
    assert mod._is_metered_host("peer.internal.example") is False
    hosts = mod._peer_hosts({"name": "p", "hosts": ["peer.internal.example", FIPS]}, {})
    assert "peer.internal.example" in hosts


def test_explicit_peer_metadata_overrides_classification(monkeypatch, tmp_path):
    """Only the operator knows the billing arrangement — metadata wins."""
    mod = _load(monkeypatch, tmp_path)
    # a private-looking address that the operator says IS metered
    hosts = mod._peer_hosts({"name": "p", "hosts": [LAN, LAN10],
                             "metered_hosts": [LAN10]}, {})
    assert LAN10 not in hosts, "explicit metered metadata was ignored"
    assert LAN in hosts
    # a public-looking address the operator says is NOT metered
    hosts2 = mod._peer_hosts({"name": "p", "hosts": [PUBLIC, LAN],
                              "unmetered_hosts": [PUBLIC]}, {})
    assert PUBLIC in hosts2, "explicit unmetered metadata was ignored"


def test_the_operator_can_restore_permissive_fallback(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path,
                env={"FLEET_HEARTBEAT_ALLOW_METERED_FALLBACK": "1"})
    hosts = mod._peer_hosts({"name": "node-c", "hosts": [PUBLIC, FIPS]}, {})
    assert PUBLIC in hosts


# ── no-candidate must be diagnosed, not silent ────────────────────────────────

def test_a_peer_with_no_usable_candidate_is_recorded(monkeypatch, tmp_path):
    """A zero-attempt peer must not look like an ordinary connectivity failure."""
    mod = _load(monkeypatch, tmp_path)
    assert mod._peer_hosts({"name": "p", "hosts": []}, {}) == []
    mod._no_candidate("p")
    log = (tmp_path / "bot" / mod.METERED_FALLBACK_LOG)
    assert log.exists(), "a peer with no candidates produced no diagnostic record"
    text = log.read_text()
    assert "no_candidate" in text


# ── endpoint syntax must not bypass the check (review round 2, blocking) ──────

import pytest

@pytest.mark.parametrize("endpoint", [
    "1.2.3.4", "1.2.3.4:22",
    "[2606:4700::1]", "[2606:4700::1]:22",
])
def test_a_public_endpoint_is_metered_in_every_supported_form(monkeypatch, tmp_path,
                                                              endpoint):
    """host:port is how peers are actually configured; it must not bypass the check.

    `ip_address()` raised on `1.2.3.4:22`, the ValueError made the address look
    "unprovable", and an unprovable host is KEPT — so a public endpoint written with
    a port was used over the meter (review, blocking).
    """
    mod = _load(monkeypatch, tmp_path)
    assert mod._is_metered_host(endpoint) is True, f"{endpoint} slipped through"


@pytest.mark.parametrize("endpoint", [
    "192.0.2.2.43", "192.0.2.2.43:22",
    "[fd97::1]", "[fd97::1]:22",
    "fd97::1",
    "10.23.4.5:22",
    "[fe80::1]", 
])
def test_a_private_endpoint_is_not_metered_in_every_supported_form(monkeypatch,
                                                                   tmp_path, endpoint):
    mod = _load(monkeypatch, tmp_path)
    assert mod._is_metered_host(endpoint) is False, f"{endpoint} was called metered"


def test_a_bracketed_public_v6_with_port_is_filtered_alongside_fips(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    hosts = mod._peer_hosts({"name": "p", "hosts": ["[2606:4700::1]:22", FIPS]}, {})
    assert hosts == [FIPS]


def test_a_hostname_is_never_called_metered(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    for h in ("peer.internal.example", "node-a.local", "example.com:22"):
        assert mod._is_metered_host(h) is False


# ── the refusal must be recorded (review round 2, blocking) ───────────────────

def test_a_withheld_metered_candidate_is_reported(monkeypatch, tmp_path):
    """When the clean path fails, the withheld public path must be recorded.

    `_peer_hosts()` silently removing it left `push()` unable to distinguish "no
    metered path" from "metered path withheld", so the peer went dark with no
    audit record.
    """
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "node-c", "hosts": [PUBLIC, FIPS]}
    assert mod._withheld_metered(peer) == [PUBLIC]
    assert mod._peer_hosts(peer, {}) == [FIPS]


def test_nothing_is_withheld_for_a_metered_only_peer(monkeypatch, tmp_path):
    """A VPS peer's public address is not withheld — it is simply all it has."""
    mod = _load(monkeypatch, tmp_path)
    assert mod._withheld_metered({"name": "vps", "hosts": [PUBLIC]}) == []


def test_the_suppression_record_is_written(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    mod._wan_suppressed("node-c", PUBLIC)
    text = (tmp_path / "bot" / mod.METERED_FALLBACK_LOG).read_text()
    assert "suppressed" in text and "node-c" in text


# ── malformed bracket suffixes must be unprovable (review round 3, blocking) ──

@pytest.mark.parametrize("endpoint", [
    "[2606:4700::1]:",
    "[2606:4700::1]:not-a-port",
    "[2606:4700::1]::22",
    "[2606:4700::1]:22:extra",
    "[2606:4700::1]:99999",
    "[2606:4700::1]:0",
])
def test_a_malformed_public_endpoint_is_not_proven_metered(monkeypatch, tmp_path,
                                                           endpoint):
    """Malformed input is UNPROVABLE, so it must be retained, never withheld.

    The bracket branch only required the suffix to start with ":", so
    `[public]:not-a-port` was accepted, classified metered, and withheld.
    """
    mod = _load(monkeypatch, tmp_path)
    assert mod._is_metered_host(endpoint) is False, f"{endpoint} was called metered"


@pytest.mark.parametrize("endpoint,expected", [
    ("[2606:4700::1]", True),
    ("[2606:4700::1]:22", True),
    ("[2606:4700::1]:65535", True),
])
def test_a_wellformed_bracketed_public_endpoint_is_metered(monkeypatch, tmp_path,
                                                           endpoint, expected):
    mod = _load(monkeypatch, tmp_path)
    assert mod._is_metered_host(endpoint) is expected


# ── metadata validation must be loud and fail-closed (round 3, blocking) ─────

def test_conflicting_metadata_is_reported(monkeypatch, tmp_path):
    """A host in BOTH lists is a config bug, not a precedence question."""
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [PUBLIC, FIPS],
            "metered_hosts": [PUBLIC], "unmetered_hosts": [PUBLIC]}
    errs = mod._peer_metadata_conflicts(peer)
    assert any("BOTH" in e for e in errs), errs


def test_conflicting_metadata_fails_closed(monkeypatch, tmp_path):
    """The old precedence silently preferred unmetered_hosts — fail-open."""
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [PUBLIC, FIPS],
            "metered_hosts": [PUBLIC], "unmetered_hosts": [PUBLIC]}
    assert PUBLIC not in mod._peer_hosts(peer, {}), "conflict chose the metered path"


def test_a_typo_in_metadata_is_reported(monkeypatch, tmp_path):
    """A host named in metadata but absent from hosts is a silent policy hole."""
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [PUBLIC],
            "metered_hosts": ["203.0.113.128.21X"]}
    errs = mod._peer_metadata_conflicts(peer)
    assert any("not in hosts" in e for e in errs), errs


def test_non_list_metadata_is_reported(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    errs = mod._peer_metadata_conflicts({"name": "p", "hosts": [PUBLIC],
                                         "metered_hosts": PUBLIC})
    assert any("list of strings" in e for e in errs), errs


def test_clean_metadata_produces_no_errors(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [PUBLIC, FIPS],
            "metered_hosts": [PUBLIC], "unmetered_hosts": [FIPS]}
    assert mod._peer_metadata_conflicts(peer) == []


def test_both_paths_agree_on_the_metering_decision(monkeypatch, tmp_path):
    """`_peer_hosts` and `_withheld_metered` must not disagree.

    They each built their own closure, so an edit to one would make the refusal
    record contradict the routing decision.
    """
    mod = _load(monkeypatch, tmp_path)
    for peer in (
        {"name": "p", "hosts": [PUBLIC, FIPS]},
        {"name": "p", "hosts": [PUBLIC, FIPS], "unmetered_hosts": [PUBLIC]},
        {"name": "p", "hosts": [LAN10, LAN172]},
        {"name": "p", "hosts": [PUBLIC]},
    ):
        offered = mod._peer_hosts(peer, {})
        withheld = mod._withheld_metered(peer)
        all_hosts = [h for h in (peer.get("hosts") or []) if h]
        assert set(offered).isdisjoint(withheld), peer
        assert set(offered) | set(withheld) == set(all_hosts),             f"hosts went missing for {peer}: offered={offered} withheld={withheld}"


# ── round-4 findings ─────────────────────────────────────────────────────────

def test_withheld_honours_the_fallback_policy(monkeypatch, tmp_path):
    """With fallback enabled NOTHING is withheld, so the two must agree.

    `_withheld_metered()` ignored `_allow_metered_fallback()`, so it reported a
    withheld host that routing had actually offered — a contradiction.
    """
    mod = _load(monkeypatch, tmp_path,
                env={"FLEET_HEARTBEAT_ALLOW_METERED_FALLBACK": "1"})
    peer = {"name": "p", "hosts": [PUBLIC, FIPS]}
    assert mod._peer_hosts(peer, {}) == mod._order_hosts([FIPS, PUBLIC], None)
    assert mod._withheld_metered(peer) == [], "withheld a host routing still offered"


def test_malformed_metadata_reports_without_crashing(monkeypatch, tmp_path):
    """An unhashable entry must be a diagnostic, not a TypeError."""
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [PUBLIC], "metered_hosts": [["not-a-host"]]}
    errs = mod._peer_metadata_conflicts(peer)   # must not raise
    assert any("list of strings" in e for e in errs), errs


def test_malformed_hosts_does_not_crash(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [["nope"]], "metered_hosts": [PUBLIC]}
    assert isinstance(mod._peer_metadata_conflicts(peer), list)


def test_a_conflict_makes_the_peer_unroutable(monkeypatch, tmp_path):
    """Reporting is not enough: a contradictory policy must not route at all."""
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [PUBLIC],
            "metered_hosts": [PUBLIC], "unmetered_hosts": [PUBLIC]}
    assert mod._peer_blocked(peer), "a contradictory policy was routable"


def test_a_clean_peer_is_routable(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    assert mod._peer_blocked({"name": "p", "hosts": [PUBLIC, FIPS],
                              "metered_hosts": [PUBLIC]}) == []


def test_a_blocked_peer_is_recorded(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    mod._config_blocked("p", ["p: conflict"])
    text = (tmp_path / "bot" / mod.METERED_FALLBACK_LOG).read_text()
    assert "config_blocked" in text


# ── round-5 findings ─────────────────────────────────────────────────────────

def test_a_harmless_typo_does_not_block_a_healthy_peer(monkeypatch, tmp_path):
    """Naming an absent host cannot change classification, so it must not be fatal."""
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [FIPS], "metered_hosts": ["9.9.9.9"]}
    assert mod._peer_metadata_conflicts(peer), "the typo should still be reported"
    assert mod._peer_blocked(peer) == [], "a typo darkened a healthy peer"
    assert mod._peer_warnings(peer), "the typo must surface as a warning"


def test_a_contradiction_is_STILL_fatal(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [PUBLIC],
            "metered_hosts": [PUBLIC], "unmetered_hosts": [PUBLIC]}
    assert mod._peer_blocked(peer), "a contradiction became routable"


def test_malformed_metadata_is_still_fatal(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [FIPS], "metered_hosts": [["x"]]}
    assert mod._peer_blocked(peer), "malformed metadata became routable"


def test_duplicate_names_do_not_cross_block(monkeypatch, tmp_path):
    """One peer's bad metadata must not suppress a DIFFERENT peer with the same name.

    The old prepass keyed `_blocked` by display name, so a clean peer sharing a name
    with a contradictory one was skipped and never routed.
    """
    mod = _load(monkeypatch, tmp_path)
    clean = {"name": "edge", "hosts": [FIPS]}
    bad = {"name": "edge", "hosts": [PUBLIC],
           "metered_hosts": [PUBLIC], "unmetered_hosts": [PUBLIC]}
    assert mod._peer_blocked(clean) == []
    assert mod._peer_blocked(bad), "the contradictory twin was not blocked"


# ── round-6: policy must key on stable CODES, not prose (fail-open boundary) ──

def test_fatality_is_not_inferred_from_message_text(monkeypatch, tmp_path):
    """Changing wording must not reclassify a fatal contradiction as a warning.

    The old `_peer_blocked()` matched "named in BOTH" in the message, so rewording it
    to "appears in both" silently made a contradictory policy routable.
    """
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "p", "hosts": [PUBLIC],
            "metered_hosts": [PUBLIC], "unmetered_hosts": [PUBLIC]}
    codes = [c for c, _m in mod._peer_metadata_issues(peer)]
    assert mod._ISSUE_HOST_IN_BOTH in codes
    # simulate a wording change: the decision must be unaffected
    monkeypatch.setattr(mod, "_peer_metadata_conflicts",
                        lambda _p: ["p: 1.2.3.4 appears in both lists"])
    assert mod._peer_blocked(peer), "wording change reclassified a fatal issue"


def test_peer_supplied_text_cannot_forge_a_fatal_issue(monkeypatch, tmp_path):
    """A peer named 'x named in BOTH y' must not darken itself via prose matching."""
    mod = _load(monkeypatch, tmp_path)
    peer = {"name": "host named in BOTH lists", "hosts": [FIPS],
            "metered_hosts": ["9.9.9.9"]}
    assert mod._peer_blocked(peer) == [], "peer-controlled text forged a fatal error"


def test_issues_expose_stable_codes(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    bad = {"name": "p", "hosts": [PUBLIC], "metered_hosts": [["x"]]}
    codes = [c for c, _m in mod._peer_metadata_issues(bad)]
    assert mod._ISSUE_BAD_POLICY_SHAPE in codes
    assert all(isinstance(c, str) and " " not in c for c in codes), codes


def test_blocked_and_warnings_partition_the_issues(monkeypatch, tmp_path):
    """No issue may vanish from BOTH lists."""
    mod = _load(monkeypatch, tmp_path)
    for peer in (
        {"name": "p", "hosts": [PUBLIC], "metered_hosts": [["x"]]},
        {"name": "p", "hosts": [PUBLIC], "metered_hosts": [PUBLIC],
         "unmetered_hosts": [PUBLIC]},
        {"name": "p", "hosts": [FIPS], "metered_hosts": ["9.9.9.9"]},
        {"name": "p", "hosts": [FIPS],
         "metered_hosts": ["9.9.9.9"], "unmetered_hosts": [PUBLIC]},
    ):
        total = len(mod._peer_metadata_issues(peer))
        covered = len(mod._peer_blocked(peer)) + len(mod._peer_warnings(peer))
        assert total == covered, f"issue lost for {peer}: {total} vs {covered}"


# ── round-9: `str(x)` is not enough (a subclass can override `__str__`) ───────

def test_an_unhashable_str_subclass_cannot_crash_validation(monkeypatch, tmp_path):
    """`str(x)` returns `self` if the subclass overrides `__str__` — so it is bypassable.

    Only an exact-type check makes the invariant real.
    """
    mod = _load(monkeypatch, tmp_path)

    class UnhashableHost(str):
        __hash__ = None

        def __str__(self):
            return self

    u = UnhashableHost("1.2.3.4")
    peer = {"name": "p", "hosts": [u], "metered_hosts": [u]}
    issues = mod._peer_metadata_issues(peer)      # must not raise
    assert isinstance(issues, list)
    assert mod._host_list([u]) == [], "a str subclass survived the sanitiser"
    assert mod._host_list(["ok"]) == ["ok"]
