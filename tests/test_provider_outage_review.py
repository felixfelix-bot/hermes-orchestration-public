"""provider_outage_review: outage -> recorded waiver; recovery -> re-review queued."""
import importlib.util, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("por", ROOT / "scripts" / "fleet" / "provider_outage_review.py")
por = importlib.util.module_from_spec(spec); sys.modules["por"] = por; spec.loader.exec_module(por)

POL = {"families": {"kimi": "moonshot", "glm": "zhipu", "deepseek": "deepseek"}, "reason": "provider-outage"}

def test_outage_records_waiver():
    st = por.plan(POL, reachable={"deepseek"}, state={})
    assert set(st["waivers"]) == {"kimi", "glm"}
    assert st["actions"]["new_outages"] == ["kimi", "glm"]
    assert st["waivers"]["kimi"]["reason"] == "provider-outage"

def test_recovery_queues_rereview():
    st0 = {"waivers": {"kimi": {"since": 1, "reason": "provider-outage"}}}
    st = por.plan(POL, reachable={"kimi", "deepseek"}, state=st0)
    assert "kimi" not in st["waivers"]
    assert st["actions"]["recoveries"] == ["kimi"]

def test_idempotent_while_still_down():
    st0 = {"waivers": {"kimi": {"since": 1, "reason": "provider-outage"},
                       "glm": {"since": 1, "reason": "provider-outage"}}}
    st = por.plan(POL, reachable={"deepseek"}, state=st0)
    assert st["actions"]["new_outages"] == [] and "kimi" in st["waivers"]
