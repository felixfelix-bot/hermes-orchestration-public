"""WAN-containment guardrails: the fleet config sources must not carry NetBird
(198.51.100.x) addresses, and egress_health must never prefer a metered uplink
while a non-metered path is healthy.
"""
import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NETBIRD_RE = "198.51.100."


def _load_egress():
    p = REPO / "scripts" / "fleet" / "egress_health.py"
    spec = importlib.util.spec_from_file_location("egress_health", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _config_source_files():
    files = [REPO / "inventory.ini", REPO / "state" / "fleet" / "nodes.json"]
    for d in ("host_vars", "group_vars"):
        files += sorted((REPO / d).glob("*.yml")) if (REPO / d).is_dir() else []
    return [f for f in files if f.is_file()]


def test_no_netbird_addresses_in_config_sources():
    offenders = []
    for f in _config_source_files():
        text = f.read_text(errors="replace")
        if NETBIRD_RE in text:
            offenders.append(str(f.relative_to(REPO)))
    assert not offenders, (
        "NetBird (198.51.100.x) addresses must not be used by the fleet; fix: "
        + ", ".join(offenders))


def test_nodes_json_has_no_netbird_ip():
    data = json.loads((REPO / "state" / "fleet" / "nodes.json").read_text())
    for node in data.get("nodes", []):
        assert not node.get("netbird_ip"), (
            f"node {node.get('id')} still advertises a netbird_ip")


def test_egress_metered_selection_prefers_non_metered():
    eg = _load_egress()
    cfg = {"metered_interfaces": ["enp0s31f6", "wlp58s0"]}
    assert eg.is_metered("enp0s31f6", cfg)
    assert eg.is_metered("wlp58s0", cfg)
    assert not eg.is_metered("enx00e04c390818", cfg)
    # A fast metered path must lose to a slower non-metered path.
    metered = {"iface": "wlp58s0", "ok_providers": 3, "net_ok": True,
               "median_tls_ms": 10}
    wired = {"iface": "enx00e04c390818", "ok_providers": 3, "net_ok": True,
             "median_tls_ms": 300}
    viable = [metered, wired]
    non_metered = [r for r in viable if not eg.is_metered(r["iface"], cfg)]
    assert max(non_metered or viable, key=eg.score)["iface"] == "enx00e04c390818"


def test_defaults_declare_metered_key():
    eg = _load_egress()
    assert "metered_interfaces" in eg.DEFAULTS


def test_roles_codify_metered_and_egress_prefs():
    """The live metered-scoping / egress-preference config must be reproducible
    from the roles (role 42 templates egress_health.json; role 56 writes
    bandwidth.json)."""
    t42 = (REPO / "roles" / "42-egress-health" / "templates"
           / "egress_health.json.j2").read_text()
    assert "metered_interfaces" in t42
    assert "preferred_interfaces" in t42
    t56 = (REPO / "roles" / "56-bandwidth-meter" / "tasks" / "main.yml").read_text()
    for key in ("include_interfaces", "metered_interfaces", "overlay_interfaces",
                "heavy_sample_mb", "heavy_strikes", "alert_cmd",
                "overlay_daily_warn_gb"):
        assert key in t56, key
