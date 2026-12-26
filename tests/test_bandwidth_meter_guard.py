"""Guard tests for the bandwidth meter scoping + heavy-job detection, and the
role 56 unit template (no shell `~` in ExecStart — that bug silently disabled
the budget guard from 2026-09-28). Complements tests/test_bandwidth_meter.py.
"""
import importlib.util
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "fleet" / "bandwidth_meter.py"


def _load():
    spec = importlib.util.spec_from_file_location("bw_meter_guard", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bm = _load()


def test_iface_allowlist():
    assert bm._iface_allowed("enp0s31f6", {"include_interfaces": []}) is True
    cfg = {"include_interfaces": ["enp0s31f6", "wlp58s0"]}
    assert bm._iface_allowed("enp0s31f6", cfg) is True
    assert bm._iface_allowed("enx00e04c390818", cfg) is False


def test_default_config_has_scoping_keys():
    for key in ("include_interfaces", "metered_interfaces", "overlay_interfaces",
                "heavy_sample_mb", "heavy_strikes", "alert_cmd",
                "overlay_daily_warn_gb"):
        assert key in bm.DEFAULT_CONFIG


def test_heavy_detection_alerts(tmp_path, monkeypatch):
    alerts = []
    monkeypatch.setattr(bm, "emit_alert", lambda cfg, text: alerts.append(text))
    monkeypatch.setattr(bm, "top_processes", lambda limit=3: [("git", 123)])
    cfg = dict(bm.DEFAULT_CONFIG)
    cfg.update({"metered_interfaces": ["enp0s31f6"], "heavy_sample_mb": 100,
                "heavy_strikes": 2, "overlay_daily_warn_gb": 0,
                "alert_cooldown_s": 0})
    written = [("iface", "enp0s31f6", 300 * 1024 * 1024, 0)]
    bm._guardian(cfg, tmp_path / "b.db", "host", written)
    bm._guardian(cfg, tmp_path / "b.db", "host", written)
    assert alerts and "heavy" in alerts[-1]


def test_unit_template_execstart_has_no_tilde():
    tpl = (REPO / "roles" / "56-bandwidth-meter" / "templates"
           / "bandwidth-meter.service.j2")
    for line in tpl.read_text().splitlines():
        if line.startswith("ExecStart="):
            assert not re.search(r"(^|[\s=])~/", line), \
                "ExecStart must use an absolute path (systemd does not expand ~)"
