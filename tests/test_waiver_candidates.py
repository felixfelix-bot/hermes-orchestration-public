"""waiver_candidates: bucketing of blocked completion cards."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import waiver_candidates as wc  # noqa: E402


def test_bucket_waiver_candidate():
    assert wc.bucket(["ci_evidence"], True) == "A_waiver_candidate"
    assert wc.bucket(["ci_evidence", "cold_cross_family_review"], True) == "A_waiver_candidate"
    assert wc.bucket(["no_live_drift"], True) == "A_waiver_candidate"


def test_bucket_review_when_real_gate_missing():
    assert wc.bucket(["ci_evidence", "tests_green"], True) == "B_review"
    assert wc.bucket(["consolidated"], True) == "B_review"


def test_bucket_genuine_when_not_landed():
    assert wc.bucket(["ci_evidence"], False) == "C_genuine"


def test_bucket_releaseable_when_nothing_missing():
    assert wc.bucket([], True) == "releaseable"


def test_landed_signal():
    assert wc._landed("consolidated: pr https://github.com/o/r/pull/5") is True
    assert wc._landed("see https://github.com/o/r/pull/9 for context") is True
    assert wc._landed("merge_claim: head=abc diff=matched claim=matched ci=success") is True
    assert wc._landed("nothing shipped yet") is False


def test_apply_draft_idempotent_and_attributed(tmp_path):
    import json
    gates = tmp_path / "gates.json"
    gates.write_text(json.dumps({"tiers": {}, "task_waivers": {}}))
    draft = {"b:t_1": {"reason": "r1", "operator": "PENDING-OPERATOR"},
             "b:t_2": {"reason": "r2", "operator": "PENDING-OPERATOR"}}
    added = wc.apply_draft(draft, gates_path=gates, operator="op-x",
                           reason_suffix="APPROVED.")
    assert set(added) == {"b:t_1", "b:t_2"}
    spec = json.loads(gates.read_text())
    assert spec["task_waivers"]["b:t_1"]["operator"] == "op-x"
    assert "APPROVED." in spec["task_waivers"]["b:t_1"]["reason"]
    # Idempotent: an existing waiver is never overwritten.
    spec["task_waivers"]["b:t_1"]["reason"] = "OPERATOR EDITED"
    gates.write_text(json.dumps(spec))
    again = wc.apply_draft(draft, gates_path=gates, operator="op-x")
    assert again == {}
    assert json.loads(gates.read_text())["task_waivers"]["b:t_1"]["reason"] == "OPERATOR EDITED"
