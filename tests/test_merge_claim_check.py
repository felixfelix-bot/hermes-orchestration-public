"""Tests for scripts/governance/merge_claim_check.py (D-137 merge ritual).

The gate exists because of the auditable-voting audit (2026-09-20): PR #19 was
titled "enforce t>=2 multi-coordinator threshold + per-signer admission" while
the enforcement commit inside the same branch was REVERTED before merge, and its
merge was approved 8 s before the click. Nothing in the fleet checked a merge
decision against the branch tip's net effect, or against the conclusion of the
CI run at the head being merged (test.yml's cancel-in-progress had CANCELLED the
push-to-main runs for #21 and #22, so neither had a completed main run).

These tests are pure/offline: they exercise parsing and verdict logic over
already-fetched data, so they never touch the network.
"""
import pytest

from scripts.governance.merge_claim_check import (
    Result,
    evaluate,
    evaluate_ci,
    parse_claim_lines,
)

HEAD = "a3c15ff7a6b0c1d2e3f4a5b6c7d8e9f0a1b2c3d4"


def run(name="Test", conclusion="success", head=HEAD, created_at="2026-09-20T15:41:00Z"):
    return {
        "name": name,
        "conclusion": conclusion,
        "head_sha": head,
        "created_at": created_at,
        "url": f"https://github.com/tidley/auditable-voting/actions/runs/{name}",
    }


def pr(title="feat: something", body="", additions=10, deletions=2, files=("web/src/a.ts",), head=HEAD):
    return {
        "title": title,
        "body": body,
        "additions": additions,
        "deletions": deletions,
        "files": list(files),
        "headRefOid": head,
    }


# --- claim-line parsing ----------------------------------------------------

def test_parse_claim_line_extracts_head_and_verdicts():
    text = (
        "did the work\n"
        f"merge_claim: head={HEAD[:10]} diff=matched claim=matched ci=success\n"
    )
    claims = parse_claim_lines(text)
    assert len(claims) == 1
    assert claims[0]["head"].startswith(HEAD[:10])
    assert claims[0]["diff"] == "matched"
    assert claims[0]["claim"] == "matched"
    assert claims[0]["ci"] == "success"


def test_parse_claim_line_tolerates_equals_and_colon_forms():
    text = "merge_claim: head=abc1234 diff=matched claim=matched ci=success"
    claims = parse_claim_lines(text)
    assert len(claims) == 1
    assert claims[0]["head"] == "abc1234"


def test_parse_claim_line_ignores_prose_mentioning_the_flag():
    """A card must not be credited by merely DOCUMENTING the evidence shape."""
    text = "the ritual expects a line like:\n  merge_claim: head=<sha> diff=matched claim=matched ci=success\n"
    claims = parse_claim_lines(text)
    # a template value is not a claim
    assert claims == [] or claims[0]["head"] == ""


# --- CI verdict at the exact head -----------------------------------------

def test_ci_success_at_head_passes():
    ok, reason = evaluate_ci([run(conclusion="success")], HEAD)
    assert ok, reason


def test_ci_cancelled_at_head_FAILS():
    """The #21/#22 bug: a cancelled run is NOT green."""
    ok, reason = evaluate_ci([run(conclusion="cancelled")], HEAD)
    assert not ok
    assert "cancel" in reason.lower()


def test_ci_failure_at_head_fails():
    ok, reason = evaluate_ci([run(conclusion="failure")], HEAD)
    assert not ok
    assert "failure" in reason.lower()


def test_ci_missing_for_head_fails():
    ok, reason = evaluate_ci([run(head="deadbeef" * 5)], HEAD)
    assert not ok
    assert HEAD[:8].lower() in reason.lower() and "run" in reason.lower()


def test_ci_cancelled_run_does_not_shadow_a_later_success():
    """If a cancelled run is followed by a successful one at the same head, pass."""
    runs = [
        run(conclusion="cancelled", created_at="2026-09-20T15:00:00Z"),
        run(conclusion="success", created_at="2026-09-20T15:41:00Z"),
    ]
    ok, reason = evaluate_ci(runs, HEAD)
    assert ok, reason


def test_ci_success_does_not_mask_a_later_cancellation():
    """A later cancel-at-head means the head being merged has no green run."""
    runs = [
        run(conclusion="success", created_at="2026-09-20T15:00:00Z"),
        run(conclusion="cancelled", created_at="2026-09-20T15:41:00Z"),
    ]
    ok, reason = evaluate_ci(runs, HEAD)
    assert not ok


# --- the full verdict -----------------------------------------------------

def test_no_claim_line_fails():
    res = evaluate(pr=pr(), runs=[run()], card_text="just the usual notes")
    assert isinstance(res, Result)
    assert not res.ok
    assert any("merge_claim" in r for r in res.reasons)


def test_claim_for_a_different_head_fails():
    stale = "merge_claim: head=0123456789 diff=matched claim=matched ci=success"
    res = evaluate(pr=pr(), runs=[run()], card_text=stale)
    assert not res.ok
    assert any("head" in r.lower() for r in res.reasons)


def test_claim_acknowledging_a_mismatch_fails():
    text = f"merge_claim: head={HEAD[:10]} diff=MISMATCH claim=unverified ci=success"
    res = evaluate(pr=pr(), runs=[run()], card_text=text)
    assert not res.ok
    assert any("diff" in r.lower() or "claim" in r.lower() for r in res.reasons)


def test_complete_claim_with_green_ci_passes():
    text = f"merge_claim: head={HEAD[:10]} diff=matched claim=matched ci=success"
    res = evaluate(pr=pr(), runs=[run(conclusion="success")], card_text=text)
    assert res.ok, res.reasons + res.warnings


def test_claim_present_but_ci_cancelled_fails():
    text = f"merge_claim: head={HEAD[:10]} diff=matched claim=matched ci=success"
    res = evaluate(pr=pr(), runs=[run(conclusion="cancelled")], card_text=text)
    assert not res.ok
    assert any("cancel" in r.lower() for r in res.reasons)


# --- claim-vs-diff warning (the #19 class) --------------------------------

def test_enforcement_claim_without_touching_the_enforcing_file_warns():
    """PR #19's shape: the title asserts a threshold is enforced, while the diff
    never touches a production WIRING file — only the constant definition file,
    which an additive enforcement PR may touch and still not actually wire."""
    p = pr(
        title="RC-2: enforce t>=2 multi-coordinator shard threshold + per-signer admission",
        body="a single compromised coordinator can no longer mint a valid ballot",
        files=("web/src/simpleShardCertificate.ts", "web/src/simpleShardCertificate.test.ts"),
    )
    res = evaluate(pr=p, runs=[run()], card_text=f"merge_claim: head={HEAD[:10]} diff=matched claim=matched ci=success")
    assert res.warnings, "expected a claim-vs-diff warning for an enforcement claim"
    assert any("threshold" in w.lower() or "enforce" in w.lower() for w in res.warnings)


def test_matching_enforcement_diff_does_not_warn():
    p = pr(
        title="RC-2: enforce t>=2 multi-coordinator shard threshold",
        body="",
        files=("web/src/simpleShardCertificate.ts", "web/src/SimpleUiApp.tsx"),
    )
    res = evaluate(pr=p, runs=[run()], card_text=f"merge_claim: head={HEAD[:10]} diff=matched claim=matched ci=success")
    assert not any("threshold" in w.lower() for w in res.warnings)


def test_warning_can_be_acknowledged_in_the_claim_line():
    p = pr(title="enforce t>=2 threshold", body="", files=("web/src/simpleShardCertificate.ts",))
    text = f"merge_claim: head={HEAD[:10]} diff=matched claim=matched ci=success heuristic_ack=threshold"
    res = evaluate(pr=p, runs=[run()], card_text=text)
    assert not any("threshold" in w.lower() for w in res.warnings)
