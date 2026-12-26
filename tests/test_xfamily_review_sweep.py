"""Guards that stop a non-review from being published as a review.

Every guard here exists because of a measured incident on 2026-10-08:
  * a reasoning lane spent its whole completion budget on hidden reasoning and
    returned a truncated dump with NO `VERDICT:` line -- and its fix is a BIGGER
    cap, not a smaller one (0 chars at 3000/2500/2000, a full verdict at 16000);
  * the router served `glm-5.3` for a `glm-5.2` request -- the PR author's own
    family;
  * three lanes 503'd 6/6 on an identical prompt and also 503'd at 1.5 KB, with
    a NON-EMPTY `candidates_considered` -- a capacity burst, NOT a size signal
    and NOT a config gap.
"""
import importlib.util
import pathlib

MOD = (pathlib.Path(__file__).resolve().parents[1] / "scripts" / "fleet"
       / "xfamily-review-sweep.py")
_spec = importlib.util.spec_from_file_location("xfamily_review_sweep", MOD)
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)


def test_partial_run_without_verdict_is_refused():
    assert m.has_verdict("VERDICT: APPROVED")
    assert m.has_verdict("verdict: changes-requested\nBLOCKERS: none")
    assert m.has_verdict("  VERDICT. APPROVED-WITH-NITS")
    assert not m.has_verdict("We need act as cold adversarial reviewer. Need analyze diff.")
    assert not m.has_verdict("")


def test_same_family_reviewer_is_refused():
    assert not m.is_cross_family("glm-5.3")          # served for a glm-5.2 request
    assert not m.is_cross_family("zhipu/glm-5.2")
    assert m.is_cross_family("deepseek-flash")
    assert m.is_cross_family("kimi-k2.7-code")


def test_503_body_is_classified_not_guessed():
    # real body shape: capacity burst -> retry, across lanes and over time
    burst = ('{"error":"all providers exhausted (flat router)","model":"kimi-k3",'
             '"no_candidate_lane":false,"candidates_considered":["a","b"],'
             '"capacity_exhausted":true}')
    assert m.classify_503(burst) == "capacity"
    # empty candidate list -> config gap; no retry can help
    gap = ('{"error":"no lane declares this model (flat router)","model":"qwen3.5:397b",'
           '"no_candidate_lane":true,"candidates_considered":[]}')
    assert m.classify_503(gap) == "config_gap"
    assert m.classify_503('{"candidates_considered":[]}') == "config_gap"
    assert m.classify_503("<html>502</html>") == "unknown"


def test_ladder_starts_big_so_reasoners_get_room():
    # measured: 0 chars at 3000/2500/2000, a full verdict at 16000. Big first.
    assert m.MT_LADDER == tuple(sorted(m.MT_LADDER, reverse=True)), "big first"
    assert m.MT_LADDER[0] >= 16000
