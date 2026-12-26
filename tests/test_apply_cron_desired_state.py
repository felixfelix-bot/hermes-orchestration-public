"""Tests for scripts/fleet/apply_cron_desired_state.py."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "acds", ROOT / "scripts" / "fleet" / "apply_cron_desired_state.py")
acds = importlib.util.module_from_spec(spec)
sys.modules["acds"] = acds
spec.loader.exec_module(acds)


def _jobs(*jobs):
    return {"jobs": list(jobs)}


def test_updates_and_is_idempotent():
    desired = {"jobs": {"a": {"enabled": False, "schedule": "*/10 * * * *",
                              "no_agent": True, "script": "x.sh", "deliver": "signal:+1"}}}
    data = _jobs({"id": "a", "name": "A", "enabled": True, "no_agent": False,
                  "script": "old.sh", "schedule": {"kind": "cron", "expr": "0 * * * *"}})
    changes = acds.apply_desired(desired, data)
    assert len(changes) == 1 and changes[0]["action"] == "update"
    j = data["jobs"][0]
    assert j["enabled"] is False and j["no_agent"] is True and j["script"] == "x.sh"
    assert j["deliver"] == "signal:+1"
    assert j["schedule"] == {"kind": "cron", "expr": "*/10 * * * *", "display": "*/10 * * * *"}
    # second application is a no-op
    assert acds.apply_desired(desired, data) == []


def test_origin_can_be_cleared():
    """A stale origin (unconfigured matrix) is cleared so deliver=local is used."""
    desired = {"jobs": {"a": {"deliver": "local", "origin": None}}}
    data = _jobs({"id": "a", "deliver": "local",
                  "origin": {"platform": "matrix", "chat_id": "!x"}})
    changes = acds.apply_desired(desired, data)
    assert data["jobs"][0]["origin"] is None
    assert changes[0]["diff"]["origin"] is None
    assert acds.apply_desired(desired, data) == []


def test_shipped_kalman_retune_is_local():
    desired = json.loads(SHIPPED.read_text())
    entry = desired["jobs"]["39432640cb88"]
    assert entry["deliver"] == "local", entry
    assert entry["origin"] is None, entry
    assert entry["enabled"] is True and entry["no_agent"] is True, entry
    assert entry.get("note"), "declared delivery needs its reason recorded"


def test_missing_job_reported_not_created():
    desired = {"jobs": {"gone": {"enabled": True}}}
    data = _jobs({"id": "present", "name": "P"})
    changes = acds.apply_desired(desired, data)
    assert changes == [{"id": "gone", "name": None, "action": "missing"}]
    assert len(data["jobs"]) == 1


def test_partial_desired_leaves_other_fields():
    desired = {"jobs": {"a": {"enabled": False}}}
    data = _jobs({"id": "a", "script": "keep.sh", "no_agent": True})
    acds.apply_desired(desired, data)
    assert data["jobs"][0]["script"] == "keep.sh"
    assert data["jobs"][0]["no_agent"] is True


# ── shipped desired state (ratchet) ──────────────────────────────────────────
SHIPPED = ROOT / "state" / "fleet" / "cron_desired_state.json"


def test_shipped_state_pins_truth_price_audit_to_local():
    """t_8e7e35d6: no_agent + deliver=origin is the quota-on-delivery bug.

    Ratchet so the fix cannot drift back: if someone re-declares this job
    off-box, or drops the entry, the live converge stops correcting it and the
    finding goes back to arriving as a delivery error.
    """
    desired = json.loads(SHIPPED.read_text())
    entry = desired["jobs"]["2dc52d0519bc"]
    assert entry["deliver"] == "local", entry
    assert entry["no_agent"] is True, entry
    assert entry["script"] == "price_truth_audit.py", entry
    assert entry.get("note"), "every declared deliver needs its reason recorded"


def test_shipped_entry_matches_what_role_53_registers():
    """The desired state and the registrar must agree on the job's identity.

    role 53 creates the job --script price_truth_audit.py --name truth-price-audit;
    a divergence here would converge a *different* job than the one registered.
    """
    import yaml
    defaults = yaml.safe_load(
        (ROOT / "roles" / "53-truth-audits" / "defaults" / "main.yml").read_text())
    registered = {a["name"]: a["script"] for a in defaults["truth_audits"]}
    desired = json.loads(SHIPPED.read_text())["jobs"]["2dc52d0519bc"]
    assert registered[desired["name"]] == desired["script"]



def _write(tmp_path, desired, data):
    d = tmp_path / "desired.json"
    j = tmp_path / "jobs.json"
    d.write_text(json.dumps(desired))
    j.write_text(json.dumps(data))
    return d, j


def test_check_reports_drift_without_writing(tmp_path):
    d, j = _write(tmp_path,
                  {"jobs": {"a": {"enabled": False, "deliver": "local"}}},
                  _jobs({"id": "a", "name": "A", "enabled": True}))
    before = j.read_text()
    rc = acds.main(["--desired", str(d), "--jobs", str(j), "--check"])
    assert rc == 1
    assert j.read_text() == before, "--check must never write"


def test_check_report_only_always_zero(tmp_path):
    d, j = _write(tmp_path,
                  {"jobs": {"a": {"enabled": False}}},
                  _jobs({"id": "a", "name": "A", "enabled": True}))
    assert acds.main(["--desired", str(d), "--jobs", str(j),
                      "--check", "--report-only"]) == 0


def test_check_converged_is_green(tmp_path):
    d, j = _write(tmp_path,
                  {"jobs": {"a": {"enabled": False}}},
                  _jobs({"id": "a", "name": "A", "enabled": False}))
    assert acds.main(["--desired", str(d), "--jobs", str(j), "--check"]) == 0
