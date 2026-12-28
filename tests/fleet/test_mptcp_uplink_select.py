"""Tests for the per-host opportunistic MPTCP uplink selector.

TDD pin for role 90-mptcp-client. The selector discovers physical uplinks,
scores each one with the egress_health probes (+ a small FIPS-mesh tie-break),
picks a diversity-first set, and applies only the MPTCP endpoints and
source-specific routes for that set. Probe failures must fail open.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parents[2] / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location(
    "mptcp_uplink_select", HERE / "mptcp_uplink_select.py")
mus = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mus)

SERVER = "167.235.218.44"


def _res(iface, *, cls="ethernet", ip="192.0.2.2", score=None, ok=3, gw="192.0.2.1"):
    return {
        "iface": iface, "class": cls, "ip": ip, "gateway": gw,
        "ok_providers": ok, "score": score if score is not None else float(ok * 1000),
        "gw_ok": True, "net_ok": True, "median_tls_ms": 10.0,
        "ip_ok": True, "dns_ok": True, "egress_ip": None, "tunnel_ok": True,
    }


def test_classify_iface():
    assert mus.classify_iface("wlp59s0") == "wifi"
    assert mus.classify_iface("wlx00c0ca") == "wifi"
    assert mus.classify_iface("enp0s31f6") == "ethernet"
    assert mus.classify_iface("enxec9a0c112e02") == "ethernet"
    assert mus.classify_iface("eth0") == "ethernet"
    assert mus.classify_iface("wwan0") == "lte"
    assert mus.classify_iface("rmnet0") == "lte"
    assert mus.classify_iface("docker0") == "other"


def test_select_prefers_distinct_classes():
    eth0 = _res("eth0", cls="ethernet", ip="192.0.2.2", score=1900.0)
    eth1 = _res("eth1", cls="ethernet", ip="192.0.3.2", score=1850.0)
    wifi0 = _res("wlp0s20f3", cls="wifi", ip="192.0.4.2", score=1500.0)
    selected = mus.select_uplinks([eth0, eth1, wifi0], max_subflows=2,
                                  min_ok_providers=1, allow_same_class=True)
    assert [u["iface"] for u in selected] == ["eth0", "wlp0s20f3"]


def test_select_same_class_only_fills_remaining_slots():
    eth0 = _res("eth0", score=1900.0)
    eth1 = _res("eth1", score=1850.0)
    selected = mus.select_uplinks([eth0, eth1], max_subflows=2,
                                  min_ok_providers=1, allow_same_class=True)
    assert [u["iface"] for u in selected] == ["eth0", "eth1"]
    strict = mus.select_uplinks([eth0, eth1], max_subflows=2,
                                min_ok_providers=1, allow_same_class=False)
    assert [u["iface"] for u in strict] == ["eth0"]


def test_select_filters_dead_and_below_min_providers():
    dead = _res("eth2", score=-1.0, ok=0)
    weak = _res("eth3", score=1100.0, ok=1)
    best = _res("eth0", score=3000.0, ok=3)
    selected = mus.select_uplinks([dead, weak, best], max_subflows=2,
                                  min_ok_providers=2, allow_same_class=True)
    assert [u["iface"] for u in selected] == ["eth0"]


def test_fips_adjust_is_only_a_tiebreak():
    score = 1234.0
    assert mus.fips_adjust(score, None) == score
    assert mus.fips_adjust(score, {"peers": 0}) == score
    assert mus.fips_adjust(score, {"peers": 2, "healthy": True}) == score + 25.0
    assert mus.fips_adjust(score, {"peers": 2, "healthy": False}) == score - 50.0


def test_route_plan_adds_source_routes_and_cleans_stale():
    selected = [
        {"iface": "eth0", "ip": "192.0.2.2", "gateway": "192.0.2.1"},
        {"iface": "wlp0s20f3", "ip": "192.0.4.2", "gateway": "192.0.4.1"},
    ]
    previous = [{"iface": "eth9", "ip": "192.0.9.2", "gateway": "192.0.9.1",
                 "table": 122, "pref": 1002}]
    commands, applied = mus.route_plan(selected, SERVER, previous=previous,
                                       all_ifaces=["eth0", "eth9", "wlp0s20f3"])
    flat = [" ".join(c) for c in commands]
    assert any("route replace " + SERVER + "/32 via 192.0.2.1 dev eth0 table" in c for c in flat)
    assert any("from 192.0.2.2 to " + SERVER in c and "lookup" in c for c in flat)
    assert any("from 192.0.4.2 to " + SERVER in c and "lookup" in c for c in flat)
    assert any("ip rule del pref 1002" in c for c in flat)
    assert any("ip route flush table 122" in c for c in flat)
    assert {a["iface"] for a in applied} == {"eth0", "wlp0s20f3"}
    assert all(a["table"] not in (120, 122) for a in applied)


def test_route_plan_skips_uplink_without_gateway():
    commands, applied = mus.route_plan(
        [{"iface": "eth4", "ip": "192.0.5.2", "gateway": ""}],
        SERVER, previous=[], all_ifaces=["eth4"])
    assert commands == []
    assert applied == []


def test_endpoint_plan_adds_selected_and_only_deletes_owned_stale():
    selected = [
        {"iface": "eth0", "ip": "192.0.2.2"},
        {"iface": "wlp0s20f3", "ip": "192.0.4.2"},
    ]
    existing = [
        {"address": "192.0.4.2", "dev": "wlp0s20f3", "id": 2, "subflow": True},
        {"address": "192.0.9.2", "dev": "eth9", "id": 7, "subflow": True},
        {"address": "192.0.6.2", "dev": "eth6", "id": 8, "subflow": True},
    ]
    commands, owned = mus.endpoint_plan(
        selected, existing, max_subflows=2, backup_secondary=False,
        owned=[["192.0.6.2", "eth6"]])
    flat = [" ".join(c) for c in commands]
    assert any(c == "ip mptcp endpoint add 192.0.2.2 dev eth0 subflow" for c in flat)
    assert not any("add 192.0.4.2" in c for c in flat)          # already present
    assert any("mptcp endpoint delete id 8" in c for c in flat)  # owned stale
    assert not any("mptcp endpoint delete id 7" in c for c in flat)  # unowned, keep
    assert not any("delete id 2" in c for c in flat)
    assert any("mptcp limits set subflow 2 add_addr_accepted 2" in c for c in flat)
    assert owned == [["192.0.2.2", "eth0"]]


def test_endpoint_plan_does_not_reduce_existing_limits():
    selected = [{"iface": "eth0", "ip": "192.0.2.2"}]
    commands, owned = mus.endpoint_plan(selected, [], max_subflows=2,
                                        limits=(0, 8))
    flat = [" ".join(c) for c in commands]
    assert any("ip mptcp limits set subflow 8 add_addr_accepted 2" == c for c in flat)
    assert not any("subflow 2 add_addr_accepted 2" in c for c in flat)
    assert owned == [["192.0.2.2", "eth0"]]
    commands2, _ = mus.endpoint_plan(selected, [], max_subflows=2,
                                     limits=(4, 8))
    assert not any("mptcp limits set" in " ".join(c) for c in commands2)


def test_run_once_fails_open_when_no_candidates():
    calls = {"run": 0, "saved": 0}
    result = mus.run_once(
        {"server": SERVER},
        dry_run=False,
        deps={
            "discover": lambda cfg: [],
            "probe": lambda c, cfg: {},
            "fips": lambda: None,
            "run": lambda cmd: calls.__setitem__("run", calls["run"] + 1),
            "read_endpoints": lambda: [],
            "subflow_stats": lambda: {},
            "limits": lambda: (0, 0),
            "load_state": lambda: {"selected": [{"iface": "eth0"}]},
            "save_state": lambda s: calls.__setitem__("saved", calls["saved"] + 1),
        },
    )
    assert result["ok"] is False
    assert result["commands"] == []
    assert calls == {"run": 0, "saved": 0}


def test_run_once_probe_failure_keeps_existing_state():
    calls = {"run": 0, "saved": 0}
    def boom(_c, _cfg):
        raise RuntimeError("probe failed")
    result = mus.run_once(
        {"server": SERVER},
        dry_run=False,
        deps={
            "discover": lambda cfg: [{"iface": "eth0", "class": "ethernet",
                                      "ip": "192.0.2.2", "gateway": "192.0.2.1"}],
            "probe": boom,
            "fips": lambda: None,
            "run": lambda cmd: calls.__setitem__("run", calls["run"] + 1),
            "read_endpoints": lambda: [],
            "subflow_stats": lambda: {},
            "limits": lambda: (0, 0),
            "load_state": lambda: {"selected": [{"iface": "eth0"}]},
            "save_state": lambda s: calls.__setitem__("saved", calls["saved"] + 1),
        },
    )
    assert result["ok"] is False
    assert result["commands"] == []
    assert calls["run"] == 0


def test_run_once_selects_and_applies():
    calls = {"cmds": []}
    cands = [
        {"iface": "eth0", "class": "ethernet", "ip": "192.0.2.2", "gateway": "192.0.2.1"},
        {"iface": "wlp0s20f3", "class": "wifi", "ip": "192.0.4.2", "gateway": "192.0.4.1"},
    ]
    def probe(c, cfg):
        score = 2000.0 if c["iface"] == "eth0" else 1500.0
        return {"ok_providers": 3, "score": score, "gw_ok": True, "net_ok": True,
                "median_tls_ms": 10.0, "ip_ok": True, "dns_ok": True}
    result = mus.run_once(
        {"server": SERVER, "max_subflows": 2, "min_ok_providers": 1,
         "allow_same_class": True},
        dry_run=False,
        deps={
            "discover": lambda cfg: cands,
            "probe": probe,
            "fips": lambda: None,
            "run": lambda cmd: calls["cmds"].append(list(cmd)),
            "read_endpoints": lambda: [],
            "subflow_stats": lambda: {},
            "limits": lambda: (0, 0),
            "load_state": lambda: {},
            "save_state": lambda s: None,
        },
    )
    assert result["ok"] is True
    assert {u["iface"] for u in result["selected"]} == {"eth0", "wlp0s20f3"}
    assert any("mptcp" in " ".join(c) for c in calls["cmds"])
    assert any("route" in " ".join(c) for c in calls["cmds"])


def test_run_once_dry_run_does_not_execute():
    calls = {"run": 0}
    cands = [{"iface": "eth0", "class": "ethernet", "ip": "192.0.2.2", "gateway": "192.0.2.1"}]
    def probe(c, cfg):
        return {"ok_providers": 3, "score": 2000.0, "gw_ok": True, "net_ok": True,
                "median_tls_ms": 10.0, "ip_ok": True, "dns_ok": True}
    result = mus.run_once(
        {"server": SERVER}, dry_run=True,
        deps={
            "discover": lambda cfg: cands,
            "probe": probe,
            "fips": lambda: None,
            "run": lambda cmd: calls.__setitem__("run", calls["run"] + 1),
            "read_endpoints": lambda: [],
            "subflow_stats": lambda: {},
            "limits": lambda: (0, 0),
            "load_state": lambda: {},
            "save_state": lambda s: None,
        },
    )
    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["commands"]
    assert calls["run"] == 0


def test_parse_ss_mptcp_master_and_subflow():
    raw = """State Recv-Q Send-Q Local Address:Port Peer Address:Port Process
tcp   ESTAB 0 0 192.0.2.2.12:44624 167.235.218.44:65101
\t cubic wscale:9,10 rto:254 rtt:53.532/25.855 bytes_sent:915 bytes_received:847167 delivery_rate 172kbps tcp-ulp-mptcp flags:Mmecv token:0000(id:0)/b1e47f40(id:0)
tcp   ESTAB 0 0 192.0.2.1.250%enxec9a0c112e02:47263 167.235.218.44:65101
\t cubic wscale:9,10 rto:247 rtt:23.343/11.671 bytes_sent:1200 bytes_received:513402 delivery_rate 1.2Mbps tcp-ulp-mptcp flags:Jjecv token:f39ac6c7(id:0)/b1e47f40(id:3)
"""
    rows = mus.parse_ss_mptcp(raw)
    assert len(rows) == 2
    master, sub = rows
    assert master["local_ip"] == "192.0.2.2.12"
    assert master["local_port"] == 44624
    assert master["iface"] == ""
    assert master["rtt_ms"] == 53.532
    assert master["bytes_sent"] == 915
    assert master["bytes_received"] == 847167
    assert master["delivery_rate_bps"] == 172000
    assert master["token"] == "0000(id:0)/b1e47f40(id:0)"
    assert sub["local_ip"] == "192.0.2.1.250"
    assert sub["iface"] == "enxec9a0c112e02"
    assert sub["rtt_ms"] == 23.343
    assert sub["delivery_rate_bps"] == 1200000
    assert sub["token"] == "f39ac6c7(id:0)/b1e47f40(id:3)"


def test_subflow_adjust_is_a_small_active_flow_tiebreak():
    assert mus.subflow_adjust(1000.0, None) == 1000.0
    assert mus.subflow_adjust(1000.0, {}) == 1000.0
    idle = {"bytes_sent": 0, "bytes_received": 0, "rtt_ms": 50.0}
    assert mus.subflow_adjust(1000.0, idle) == 1000.0
    assert mus.subflow_adjust(1000.0, {"bytes_sent": 10, "bytes_received": 10, "rtt_ms": 50.0}) == 1020.0
    assert mus.subflow_adjust(1000.0, {"bytes_sent": 10, "bytes_received": 10, "rtt_ms": 150.0}) == 1010.0
    assert mus.subflow_adjust(1000.0, {"bytes_sent": 10, "bytes_received": 10, "rtt_ms": 300.0}) == 990.0


def test_run_once_ranking_and_subflow_tiebreak():
    calls = {"cmds": [], "saved": None}
    cands = [
        {"iface": "eth0", "class": "ethernet", "ip": "192.0.2.2", "gateway": "192.0.2.1"},
        {"iface": "wlp0s20f3", "class": "wifi", "ip": "192.0.4.2", "gateway": "192.0.4.1"},
    ]
    def probe(c, cfg):
        score = 2000.0 if c["iface"] == "eth0" else 1900.0
        return {"ok_providers": 3, "score": score, "gw_ok": True, "net_ok": True,
                "median_tls_ms": 10.0, "ip_ok": True, "dns_ok": True}
    result = mus.run_once(
        {"server": SERVER, "max_subflows": 2, "min_ok_providers": 1,
         "allow_same_class": True},
        dry_run=False,
        deps={
            "discover": lambda cfg: cands,
            "probe": probe,
            "fips": lambda: None,
            "subflow_stats": lambda: {
                "eth0": {"bytes_sent": 10, "bytes_received": 20, "rtt_ms": 50.0},
                "wlp0s20f3": {"bytes_sent": 0, "bytes_received": 0, "rtt_ms": 50.0},
            },
            "run": lambda cmd: calls["cmds"].append(list(cmd)),
            "read_endpoints": lambda: [],
            "load_state": lambda: {},
            "save_state": lambda s: calls.__setitem__("saved", s),
        },
    )
    assert result["ok"] is True
    assert [r["iface"] for r in result["ranking"]] == ["eth0", "wlp0s20f3"]
    assert result["ranking"][0]["selected"] is True
    assert result["ranking"][1]["selected"] is True
    assert result["ranking"][0]["subflow"]["bytes_received"] == 20
    assert result["selected"][0]["iface"] == "eth0"
    assert result["selected"][0]["score"] == 2020.0
    assert result["selected"][1]["score"] == 1900.0
    assert calls["saved"]["ranking"][0]["iface"] == "eth0"
