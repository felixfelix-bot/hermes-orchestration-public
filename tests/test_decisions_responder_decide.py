"""decisions_responder: `decide <D-id> <option>` records the choice + promotes the fix card."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "dr", ROOT / "scripts" / "fleet" / "decisions_responder.py")
dr = importlib.util.module_from_spec(spec)
sys.modules["dr"] = dr
spec.loader.exec_module(dr)


def test_decide_records_and_promotes(tmp_path, monkeypatch):
    state = tmp_path / "decisions_seen.json"
    state.write_text(json.dumps({"items": {"D-abc": {
        "item": {"kind": "review-decision-A", "repo": "r/x", "pr": 28, "board": "b"}}}}))
    answered = tmp_path / "answered.jsonl"
    monkeypatch.setattr(dr, "DECISIONS_STATE", state)
    monkeypatch.setattr(dr, "DECISIONS_ANSWERED", answered)
    monkeypatch.setattr(dr, "_find_by_idem", lambda board, ikey: "t1" if ikey == "r/x#28:A" else None)
    calls = []
    monkeypatch.setattr(dr, "run", lambda args, timeout=90: (calls.append(args), (0, ""))[1])

    out = dr.execute_decide("D-abc", "reject-0")
    assert "decided 'reject-0'" in out
    assert "promoted b/t1" in out
    assert any(a[-1] == "t1" and "promote" in a for a in calls)
    recorded = [json.loads(l) for l in answered.read_text().splitlines()]
    assert recorded[0]["option"] == "reject-0" and recorded[0]["track"] == "A"


def test_decide_unknown_id():
    assert "unknown decision id" in dr.execute_decide("D-nope", "x")
