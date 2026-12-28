#!/usr/bin/env python3
"""Unit tests for scripts/governance/gate_engine.py (D-128 + D-132)."""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "governance"))
import gate_engine as ge  # type: ignore

GATES = ge.load_gates()
# D-165: the recon tier / tag keys are asserted against the REPO TEMPLATE — the
# artifact this change lands — not the ambient (operator-local) gates.json, so
# the suite stays hermetic on nodes that have not yet rolled the operator tag
# keys (node-b). The engine's own resolution still prefers the ambient spec; that
# per-node rollout is tracked by an operator-action card, not by this suite.
TEMPLATE = ge.load_gates(ge.REPO_GATES)
PASS = 0

CI_OK = {"verdict": "green", "exit": 0,
         "workflows": [{"workflow": "ci.yml", "conclusion": "success"}]}
CI_RED = {"verdict": "red", "exit": 1,
          "workflows": [{"workflow": "ci.yml", "conclusion": "failure"}]}
CI_NONE = {"verdict": "no_results", "exit": 4, "workflows": []}


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def test_family():
    check("family_glm", ge.family("glm-5.3", GATES) == "zhipu")
    check("family_kimi", ge.family("kimi-k3", GATES) == "moonshot")
    check("family_deepseek", ge.family("deepseek-flash", GATES) == "deepseek")
    check("family_qwen", ge.family("qwen3.5:397b", GATES) == "alibaba")
    check("family_unknown", ge.family("", GATES) == "unknown")


def test_classify():
    check("tier_default", ge.classify_tier("some-board", [], GATES) == "code")
    check("tier_docs_tag", ge.classify_tier("b", ["docs"], GATES) == "docs")
    check("tier_code_tag_wins_default", ge.classify_tier("b", ["random"], GATES) == "code")
    g = dict(GATES)
    g["board_tiers"] = {"myboard": "docs"}
    check("tier_board_override", ge.classify_tier("myboard", [], g) == "docs")


def test_classify_recon_tier():
    """D-165: read-only recon/measurement cards must not be classified `code`."""
    g = dict(TEMPLATE)
    g["board_tiers"] = {"house-keeping": "recon"}
    check("tier_board_recon_override", ge.classify_tier("house-keeping", [], g) == "recon")
    check("tier_tag_recon", ge.classify_tier("any-board", ["recon"], TEMPLATE) == "recon")
    check("tier_tag_read_only", ge.classify_tier("any-board", ["read-only"], TEMPLATE) == "recon")
    check("tier_tag_measurement", ge.classify_tier("any-board", ["measurement"], TEMPLATE) == "recon")
    check("tier_recon_beats_default", ge.classify_tier("any-board", ["recon"], TEMPLATE) != "code")


def test_classify_unknown_tier_fails_safe():
    """A typo'd tier name must fall back to default_tier, never fail open."""
    g = dict(TEMPLATE)
    g["board_tiers"] = {"typo-board": "not-a-real-tier"}
    check("tier_unknown_board_value_falls_back",
          ge.classify_tier("typo-board", [], g) == "code")
    g2 = dict(TEMPLATE)
    g2["default_tier"] = "no-such-tier"
    check("tier_unknown_default_falls_back_code", ge.classify_tier("b", [], g2) == "code")
    g3 = dict(TEMPLATE)
    g3["tag_tiers"] = {"recon": "typo-tier"}
    check("tier_unknown_tag_value_falls_back",
          ge.classify_tier("b", ["recon"], g3) == "code")


def test_evaluate_recon_advisory():
    """D-165: the recon tier is advisory — it warns, it never blocks."""
    check("recon_spec_enforce_advisory", TEMPLATE["tiers"]["recon"]["enforce"] == "advisory")
    check("recon_spec_requires_review_artifact",
          "review_artifact" in TEMPLATE["tiers"]["recon"]["require"])
    check("recon_spec_requires_secrets_clean",
          "secrets_clean" in TEMPLATE["tiers"]["recon"]["require"])
    check("recon_spec_no_ci_evidence",
          "ci_evidence" not in TEMPLATE["tiers"]["recon"]["require"])
    recon_floor = (set(ge.MANDATORY_CODE_GATES)
                   & set(TEMPLATE["tiers"]["recon"]["require"])
                   - {"review_artifact", "secrets_clean"})
    check("recon_spec_no_code_floor", recon_floor == set())

    r = ge.evaluate("recon", "read-only recon: no repo, no commit, no CI workflow",
                    "deepseek-flash", TEMPLATE, review_artifact=True, secrets_hits=[])
    check("recon_verdict_warn", r["verdict"] == "warn")
    check("recon_no_ci_in_missing", "ci_evidence" not in r["missing"])
    check("recon_missing_only_secret_attestation", r["missing"] == ["secrets_clean"])

    ok = ("read-only recon: no repo, no commit, no CI workflow\n"
          "secret-scan: clean (gitleaks 8.21.2)")
    r2 = ge.evaluate("recon", ok, "deepseek-flash", TEMPLATE,
                     review_artifact=True, secrets_hits=[])
    check("recon_pass_with_attestation", r2["verdict"] == "pass")

    r3 = ge.evaluate("recon", "", "glm-5.2", TEMPLATE, review_artifact=False, secrets_hits=[])
    check("recon_never_blocks", r3["verdict"] == "warn")

    r4 = ge.evaluate("recon", ok, "deepseek-flash", TEMPLATE,
                     review_artifact=True, secrets_hits=["nsec1…"])
    check("recon_secret_hit_warns", r4["verdict"] == "warn")
    check("recon_secret_hit_missing", "secrets_clean" in r4["missing"])


def test_evaluate_code_blocks_when_missing():
    r = ge.evaluate("code", "did some work, no evidence", "author/fam-a", GATES)
    check("code_verdict_block", r["verdict"] == "block")
    check("code_missing_tests", "tests_green" in r["missing"])
    check("code_missing_ci", "ci_evidence" in r["missing"])
    check("code_missing_review", "cold_cross_family_review" in r["missing"])
    check("code_missing_push", "pushed_or_consolidated" in r["missing"])


def test_evaluate_code_passes_with_cross_family_and_ci():
    text = ("pytest: 42 passed\n"
            "ci_evidence repo=o/r head=abc1234def ref=refs/heads/feat-x\n"
            "reviewer_model: reviewer/fam-b\nverdict: APPROVED\n"
            "pushed to origin/feat-x")
    # live_drift=[] keeps this unit test hermetic: without it evaluate() reads
    # this host's repo_drift_state.json, so the verdict depends on whether the
    # live/repo reconcile (t_072c41ba / PR #127) has landed yet.
    r = ge.evaluate("code", text, "author/fam-a", GATES, ci_result=CI_OK,
                    live_drift=[])
    check("code_verdict_pass", r["verdict"] == "pass")
    check("code_cross_family_true", r["cross_family"] is True)
    check("code_author_family", r["author_family"] == "author/fam")
    check("code_ci_passed", "ci_evidence" in r["passed"])


def test_evaluate_ci_not_green_blocks():
    text = ("tests passed\n"
            "ci_evidence repo=o/r head=abc1234def\n"
            "reviewer_model: reviewer/fam-b\nAPPROVED\npushed to origin/main")
    for label, ci in (("red", CI_RED), ("none", CI_NONE), ("missing", None)):
        r = ge.evaluate("code", text, "author/fam-a", GATES, ci_result=ci)
        check(f"ci_{label}_blocks", r["verdict"] == "block"
              and "ci_evidence" in r["missing"])


def test_evaluate_ci_absent_line_blocks():
    text = ("tests passed\nreviewer_model: reviewer/fam-b\nAPPROVED\npushed to origin/main")
    r = ge.evaluate("code", text, "author/fam-a", GATES, ci_result=CI_OK)
    check("ci_absent_line_blocks", "ci_evidence" in r["missing"])


def test_evaluate_ci_grandfather_lever():
    text = ("tests passed\nreviewer_model: reviewer/fam-b\nAPPROVED\npushed to origin/main")
    r = ge.evaluate("code", text, "author/fam-a", GATES, ci_result=None,
                    ci_required=False, live_drift=[])
    check("ci_grandfather_passes", r["verdict"] == "pass"
          and "ci_evidence" not in r["missing"])


def test_evaluate_same_family_review_rejected():
    text = ("tests passed\nci_evidence repo=o/r head=abc1234\n"
            "reviewer_model: author/fam-b\nAPPROVED\npushed to origin/main")
    r = ge.evaluate("code", text, "author/fam-a", GATES, ci_result=CI_OK)
    check("same_family_blocks", "cold_cross_family_review" in r["missing"])
    check("same_family_cross_false", r["cross_family"] is False)


def test_evaluate_docs_advisory():
    r = ge.evaluate("docs", "nothing much", "author/fam-a", GATES)
    check("docs_verdict_warn", r["verdict"] == "warn")
    check("docs_review_not_required", "cold_cross_family_review" not in r["missing"])
    check("docs_ci_not_required", "ci_evidence" not in r["missing"])


def test_parse_ci_evidence():
    ev = ge.parse_ci_evidence(
        "blah\nci_evidence repo=own/repo head=ABCDEF1234 ref=refs/heads/main\nmore")
    check("parse_repo", ev and ev["repo"] == "own/repo")
    check("parse_head_lower", ev and ev["head"] == "abcdef1234")
    check("parse_ref", ev and ev["ref"] == "refs/heads/main")
    check("parse_absent", ge.parse_ci_evidence("no marker") is None)
    check("parse_head_required", ge.parse_ci_evidence("ci_evidence repo=o/r") is None)


def test_spec_floor_and_fail_closed():
    no_ci = {"tiers": {"code": {"enforce": "block",
                                "require": ["tests_green"]}}}
    check("floor_valid", ge._valid_spec(no_ci))
    floored = ge._apply_floor(no_ci)
    check("floor_adds_ci", "ci_evidence" in floored["tiers"]["code"]["require"])
    check("floor_forces_block", floored["tiers"]["code"]["enforce"] == "block")
    check("invalid_empty_require", not ge._valid_spec({"tiers": {"code": {"require": []}}}))
    check("invalid_no_tiers", not ge._valid_spec({}))
    r = ge.evaluate("code", "x", "author/fam-a", ge.GATES_FAIL_CLOSED)
    check("failclosed_gates_spec", r["verdict"] == "block"
          and r["missing"] == ["gates_spec"])
    check("mandatory_ci_in_default",
          "ci_evidence" in ge.load_gates()["tiers"]["code"]["require"])


def test_playbook_check_gate():
    """D-143: a playbook/fleet-role change must carry the pre-merge check verdict.

    scripts/ci/check_playbooks.sh runs the SAME ansible `--check` the deploy
    enforces and prints `playbook_check: pass`. The gate is conditional (only
    when the card references a playbook/role change) so unrelated code work is
    never blocked — exactly like pr_branch_naming.
    """
    g = {"tiers": {"code": {"enforce": "block", "require": ["playbook_check"]}}}
    r = ge.evaluate("code", "ordinary code change", "kimi-1", gates=g)
    check("pb_check_skipped_when_no_ref", "playbook_check" not in r["missing"])
    r = ge.evaluate("code", "changed roles/49-sqlite/tasks/main.yml", "kimi-1",
                    gates=g, playbook_check=False)
    check("pb_check_blocks_when_ref_and_absent", "playbook_check" in r["missing"])
    r = ge.evaluate("code",
                    "roles/49-sqlite/tasks/main.yml\nplaybook_check: pass",
                    "kimi-1", gates=g, playbook_check=True)
    check("pb_check_passes_with_evidence", "playbook_check" not in r["missing"])
    check("pb_ref_playbook", bool(ge.RE_PLAYBOOK_REF.search("playbook-governance.yml")))
    check("pb_ref_role",
          bool(ge.RE_PLAYBOOK_REF.search("roles/46-cron-dispatcher/tasks/main.yml")))
    check("pb_ref_absent", not ge.RE_PLAYBOOK_REF.search("scripts/ci/run_gate.sh"))
    check("pb_check_fenced_not_credited",
          not ge.playbook_check_present("```\nplaybook_check: pass\n```"))
    check("pb_check_real_line_credited",
          ge.playbook_check_present("done\nplaybook_check: pass\n"))


def _fake_tool(tmp: Path, rc: int, payload) -> str:
    p = tmp / "ngit_ci_evidence.py"
    p.write_text("#!/usr/bin/env python3\n"
                 "import sys, json\n"
                 f"sys.stdout.write(json.dumps({payload!r}))\n"
                 f"sys.exit({rc})\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_run_ci_evidence_exit_map():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cases = [(0, "green"), (1, "red"), (2, "no_results"),
                 (4, "no_results"), (3, "unavailable"), (5, "unavailable")]
        for rc, want in cases:
            binp = _fake_tool(tmp, rc, [{"workflow": "ci.yml", "conclusion": "success"}])
            ge._CI_CACHE.clear()
            r = ge.run_ci_evidence({"repo": "o/r", "head": "deadbeef", "ref": None},
                                   gates=GATES, bin_path=binp, timeout=10)
            check(f"ci_exit_{rc}_{want}", r["verdict"] == want)
        ge._CI_CACHE.clear()
        r = ge.run_ci_evidence({"repo": "o/r", "head": "deadbeef", "ref": None},
                               gates=GATES, bin_path=str(tmp / "absent.py"), timeout=10)
        check("ci_tool_absent_unavailable", r["verdict"] == "unavailable")


def test_enforce_since_ts():
    check("since_default", ge.enforce_since_ts({}) == 0)
    check("since_spec", ge.enforce_since_ts({"enforce_since_ts": 123}) == 123)
    os.environ["GATES_ENFORCE_SINCE_TS"] = "456"
    check("since_env", ge.enforce_since_ts({}) == 456)
    os.environ.pop("GATES_ENFORCE_SINCE_TS", None)


def test_to_epoch():
    check("epoch_int", ge._to_epoch(1700000000) == 1700000000)
    check("epoch_float", ge._to_epoch(1700000000.9) == 1700000000)
    check("epoch_none", ge._to_epoch(None) == 0)
    check("epoch_empty", ge._to_epoch("") == 0)
    check("epoch_numeric_str", ge._to_epoch("1700000000") == 1700000000)
    check("epoch_iso", ge._to_epoch("2023-11-14T22:13:20+00:00") == 1700000000)
    check("epoch_bad", ge._to_epoch("not-a-date") == 0)


def test_secrets_clean_gate():
    base = ("tests passed\nci_evidence repo=o/r head=abc1234\n"
            "reviewer_model: reviewer/fam-b\nAPPROVED\npushed to origin/main\n")
    r = ge.evaluate("code", base + "secret-scan: clean (gitleaks 8.21.2)",
                    "author/fam-a", GATES, ci_result=CI_OK, secrets_hits=[])
    check("secrets_clean_pass", "secrets_clean" not in r["missing"]
          and r["secrets_clean"] is True)
    r = ge.evaluate("code", base + "secret-scan: clean (gitleaks 8.21.2)",
                    "author/fam-a", GATES, ci_result=CI_OK,
                    secrets_hits=["nsec1…abcdef…"])
    check("secrets_clean_hit_blocks", "secrets_clean" in r["missing"])
    r = ge.evaluate("code", base, "author/fam-a", GATES, ci_result=CI_OK,
                    secrets_hits=[])
    check("secrets_clean_attest_required", "secrets_clean" in r["missing"])
    r = ge.evaluate("code", "x", "author/fam-a", GATES)
    check("secrets_clean_skipped_without_scan",
          "secrets_clean" not in r["missing"])


def test_pr_branch_naming_gate():
    base = ("tests passed\nci_evidence repo=o/r head=abc1234\n"
            "reviewer_model: reviewer/fam-b\nAPPROVED\npushed to origin/main\n"
            "secret-scan: clean (gitleaks 8.21.2)\n")
    # PR referenced + pr/ branch -> pass
    r = ge.evaluate("code", base + "PR #4 pr-branch: pr/fix-thing", "author/fam-a",
                    GATES, ci_result=CI_OK, secrets_hits=[], pr_branch=True)
    check("pr_branch_pass", "pr_branch_naming" not in r["missing"])
    # PR referenced + no pr/ branch -> block
    r = ge.evaluate("code", base + "PR #4 (branch fix-thing)", "author/fam-a",
                    GATES, ci_result=CI_OK, secrets_hits=[], pr_branch=False)
    check("pr_branch_block", "pr_branch_naming" in r["missing"])
    # no PR -> gate not evaluated
    r = ge.evaluate("code", base, "author/fam-a", GATES, ci_result=CI_OK,
                    secrets_hits=[], pr_branch=None)
    check("pr_branch_skipped", "pr_branch_naming" not in r["missing"])


def test_scan_secrets_keyword_hex_rule():
    real = "NSEC_HEX (hex): " + "ab12" * 16
    nonsecret = "checksum sha256=" + "cd34" * 16 + " txid " + "ef56" * 16
    pubkey = "whitelist pubkey " + "12" * 32
    check("scan_hex_blocks", bool(ge.scan_secrets(real)))
    check("scan_hex_allows_checksum_txid", not ge.scan_secrets(nonsecret))
    check("scan_hex_allows_pubkey", not ge.scan_secrets(pubkey))
    check("scan_nsec_blocks", bool(ge.scan_secrets("nsec1" + "z" * 45)))
    check("scan_placeholder_allowed",
          not ge.scan_secrets(
              "nsec1" + "q" * 58 + "e5ycp"))


# --- Regression (plebeian:t_7589d2c1): a QUOTED REFUSAL must never credit the
# pr_branch_naming floor gate. A raw prose search over the card text credited
# the refusal sentence in plebeian:t_a27d2142 comment 175, whose branch was
# actually `fix/wallet-destructive-confirm` (D-135 §23 wants `pr/<slug>`).
# Corpus captured read-only from the live boards on 2026-09-17.
PR_BRANCH_GENUINE = (
    "pr-branch: pr/adr-0002-ndk-docs",
    "pr-branch: pr/adr-0002-ndk-docs (head 5da82f6e, base auctions, "
    "MERGEABLE, 1 file +51/-0)",
    "- **pr-branch: pr/authority-reads-operator-relay-set** \u2014 the genuine "
    "head-branch name (D-135 \u00a723; not a quoted example).",
    # a negator-looking word *inside* the slug is not prose negation
    "pr-branch: pr/not-writing-guard",
    # a PR-reference / date / list-number prefix is boilerplate, not prose
    "PR #4 pr-branch: pr/fix-thing",
    "2026-09-17 pr-branch: pr/dated-guard",
    "1. pr-branch: pr/numbered-guard",
    # a stray backtick AFTER the assertion must not suppress it (review 3a)
    "pr-branch: pr/stray-after `unbalanced",
    # ...and a code span that starts AT the value is a value in code (3c)
    "pr-branch: `pr/value-in-code`",
    # a DANGLING fence must not poison the rest of the evidence (3b)
    "```\npr-branch: pr/after-dangling-fence",
    # a URL in the suffix is a citation, not a rival ref (round-3 rule)
    "pr-branch: pr/gate-pr-branch-quoted-refusal "
    "(PR https://github.com/example-user/hermes-orchestration/pull/67)",
    # --- residual t_63f0ddb9: real evidence shapes the lead class over-rejected.
    # A nested LIST ITEM is indented too, but keeps its marker, so the indented
    # code-block rule must not swallow it.
    "    - pr-branch: pr/nested-list-item",
    "  * pr-branch: pr/nested-star-item",
    # ...and a nested list item may carry a task-list checkbox
    "    - [x] pr-branch: pr/nested-done-checkbox",
    # a bold LABEL may precede the key (the label is decoration, not prose)
    "**Evidence:** pr-branch: pr/bold-label",
    "**PR branch:** pr-branch: pr/bold-label-colon",
    # an unchecked task-list checkbox is a list marker like any other
    "- [ ] pr-branch: pr/task-list-checkbox",
    # parenthesised assertion
    "(pr-branch: pr/paren-wrapped)",
    # slugs that merely START with the placeholder letters are real slugs
    "pr-branch: pr/na-guard",
    "pr-branch: pr/nav-fix",
    # the branch's own ref alongside the assertion: `refs/heads/<slug>` is the
    # ci_evidence grammar for THIS slug, not a rival ref.
    "pr-branch: pr/ref-suffix ref=refs/heads/pr/ref-suffix",
    "pr-branch: pr/ref-suffix (ref: refs/heads/pr/ref-suffix, head 5da82f6e)",
    # --- round 5: the ACCEPTED `(head <sha>, base <ref>, ...)` metadata form
    # must credit. The base ref names the branch the PR is proposed AGAINST, so
    # it is not a rival head; paths are citations, not refs.
    "pr-branch: pr/fix-thing (head 5da82f6e, base origin/main)",
    "pr-branch: pr/gate-pr-branch-base-ref-residuals (head 4dd450cd, "
    "base origin/master, MERGEABLE, 3 files +120/-8)",
    "pr-branch: pr/fix-thing (touches scripts/governance/gate_engine.py)",
    "pr-branch: pr/fix-thing (see scripts/governance/)",
    # --- round 6: a CITED N/A shape is a quotation, not this card's declaration
    'pr-branch: pr/fix-thing (the template says "pr-branch: N/A")',
    "pr-branch: pr/fix-thing (see docs/README.md)",
    # --- round 6b: an extension SHAPE is a path whatever the type, an unknown
    # root is still a root, and a question the card QUOTES is somebody else's.
    "pr-branch: pr/fix-thing (see docs/notes.org)",
    "pr-branch: pr/fix-thing (touches mymodule/main.py)",
    'pr-branch: pr/fix-thing (see "Why? Because.")',
)

# --- residual t_63f0ddb9: markdown's OTHER code-block idiom -- the 4-space /
# TAB indented block -- is a quotation too: the token is indented with NO list
# marker after the indent, which is exactly what separates it from a *nested
# list item* (`    - pr-branch: pr/x`), which stays credited (PR_BRANCH_GENUINE).
PR_BRANCH_INDENT_REFUSALS = (
    "    pr-branch: pr/fake-indent",
    "\t pr-branch: pr/fake-tab",
    "    pr-branch: pr/authority-reads-operator-relay-set  # quoted from t_x",
    # ...and a TAB-indented quotation with trailing prose
    "\tpr-branch: pr/fake-tab-prose \u2014 an example, not this card's branch",
)

# --- pre-existing credit leak found by the adversarial self-review of this
# change (both revisions credit it; see the PR): `RE_PR_BRANCH_NA` only inspects
# the text BEFORE the key, so the placeholder spelled as a SLUG
# (`pr-branch: pr/N/A`) asserted a branch named "N/A".
PR_BRANCH_SLUG_PLACEHOLDERS = (
    "pr-branch: pr/N/A",
    "pr-branch: pr/n/a",
    "pr-branch: pr/none",
    "pr-branch: pr/tbd",
)

PR_BRANCH_REFUSALS = (
    # t_a27d2142 c175 -- the live false pass
    "I am not writing a `pr-branch: pr/...` or a fabricated CI line: no "
    "evidence line here asserts something that does not exist.",
    # t_a27d2142 c175 -- the N/A declaration for the same gate
    "- **pr-branch: N/A** \u2014 D-135 \u00a723 wants `pr/<slug>`; the card body "
    "mandates the pre-existing branch `fix/wallet-destructive-confirm`.",
    # ...and an N/A declaration must not credit a sibling assertion on its line
    "- **pr-branch: N/A** (the real head ref is pr/foo)",
    # t_a27d2142 c177 -- the disclosure of the defect
    "A `pr-branch:` line should arguably be required to be a bare, unquoted "
    "assertion.",
    # t_5ecca442 c180 -- narrating the defect re-arms it
    "`RE_PR_BRANCH` matched `pr-branch: pr/...` inside comment 175's refusal.",
    "no `pr-branch: pr/...` line is asserted.",
    # a quoted, real-looking slug is still a quotation, not an assertion
    "no `pr-branch: pr/adr-0002-ndk-docs` line is asserted anywhere.",
    # t_2926e2c6 c166 -- a spec description, not an assertion
    "5. pr_branch_naming \u2014 requires a literal `pr-branch: pr/<slug>` line.",
    # a fenced refusal block is a quotation too
    "```\npr-branch: pr/authority-reads-operator-relay-set  # NOT written\n```",
    # unquoted refusal: nothing to hide behind
    "I am not writing a pr-branch: pr/wallet-destructive-confirm line.",
    # --- cold cross-family review (kimi-k3) bypass family: verb denylist (2a)
    "I decline to write pr-branch: pr/fix-thing",
    "I omit writing pr-branch: pr/fix-thing",
    "I skip writing pr-branch: pr/fix-thing",
    "I exclude the pr-branch: pr/fix-thing line",
    # --- bare "no <token>" without a matching verb (2b)
    "no pr-branch: pr/fix-thing line.",
    "No pr-branch: pr/fix-thing asserted.",
    # --- punctuation inside the negator window (2c)
    "I am not, repeat not, writing a pr-branch: pr/fix-thing",
    "I am not; will not; writing pr-branch: pr/fix-thing",
    # --- assertion then explicit disclaimer on the same line
    "pr-branch: pr/fix-thing (I decline to assert this)",
    "pr-branch: pr/fix-thing - not asserted on this card",
    # --- genuine-looking token embedded in prose (the documented trade-off)
    "Use `git checkout` then pr-branch: pr/fix-thing",
    # --- review-lane round (worker-base): blockquote/heading = quotation
    "> pr-branch: pr/quoted-from-another-card",
    "> - **pr-branch: pr/wallet-destructive-confirm** (quoted from c175)",
    "# pr-branch: pr/in-a-heading",
    "**pr-branch: pr/other-card-slug** \u2014 quoted from the other card, not this one",
    "pr-branch: pr/hypothetical-slug (hypothetical; would be this shape)",
    # --- round 3 (kimi-k3): the assertion left in place, truth appended.
    # Structural half: naming a different ref rejects the line whatever the prose.
    "pr-branch: pr/fake (actual head branch is fix/foo)",
    "pr-branch: pr/fake-slug # not the real branch",
    "pr-branch: pr/x (the real branch is fix/wallet-destructive-confirm)",
    # ...and the denylist half, for suffixes that contradict without naming one
    "pr-branch: pr/fix-thing (proposed)",
    "pr-branch: pr/fix-thing (planned)",
    "pr-branch: pr/fix-thing (fictional)",
    "pr-branch: pr/fix-thing (imaginary)",
    "pr-branch: pr/fix-thing (sample)",
    "pr-branch: pr/fix-thing (withheld)",
    "pr-branch: pr/fix-thing e.g. would be the shape",
    "pr-branch: pr/fix-thing (quoting upstream docs)",
    "pr-branch: pr/fix-thing \u2014 quote from the spec",
    "**pr-branch: pr/fix-thing?**",
    # --- residual t_63f0ddb9: markdown's OTHER code-block idiom. Appended from
    # the named tuple above so the refusal loop in the tests covers it.
    *PR_BRANCH_INDENT_REFUSALS,
    *PR_BRANCH_SLUG_PLACEHOLDERS,
)

# --- residual t_63f0ddb9: the lead-class widening must not re-open the refusal
# family. Each shape below is a refusal/negation that gains a *label*, a
# parenthesised frame or a checkbox prefix -- decoration the widened lead class
# now tolerates -- and must still be rejected.
PR_BRANCH_LEAD_GUARDS = (
    # a bold label that is itself a negation is not a label
    "**NOT an assertion:** pr-branch: pr/fake-not-asserted",
    "**Declined:** pr-branch: pr/fake-declined-label",
    "**Quoted from the other card:** pr-branch: pr/fake-quoted-label",
    # parens frame prose, they do not turn prose into an assertion
    "(no pr-branch: pr/fake-in-parens line is asserted)",
    "(I am not writing pr-branch: pr/fake-in-parens)",
    # a list marker after the indent means "not a quotation" -- it does NOT mean
    # "asserted": the key still has to be line-initial after the decoration
    "    - fix/foo is the real branch, not pr-branch: pr/fake-nested-prose",
    # a checkbox does not make a question an assertion
    "- [ ] pr-branch: pr/fake-checkbox-question?",
    # the same-branch ref exemption is width-limited: it covers
    # `refs/heads/<asserted>`, NOT a rival branch that merely ENDS with it
    "pr-branch: pr/fake (the real branch is fix/pr/fake)",
    # a label that itself declares the token is NOT a claim is not a label.
    # Found by an adversarial self-review of the widening (`adversarial.py`),
    # which enumerated the label vocabulary the new lead class made reachable.
    "**Hypothetical:** pr-branch: pr/fake-hypothetical-label",
    "**No line here:** pr-branch: pr/fake-no-line-label",
    "**Example only:** pr-branch: pr/fake-example-label",
    "**Illustrative:** pr-branch: pr/fake-illustrative-label",
    "**Placeholder:** pr-branch: pr/fake-placeholder-label",
    "**For example:** pr-branch: pr/fake-for-example-label",
    # --- round 5: an N/A declaration sharing the line, both orders; the
    # question phrased a dash away; ordinary disclaimers.
    "pr-branch: N/A; pr-branch: pr/foo",
    "pr-branch: pr/foo; pr-branch: N/A",
    "pr-branch: pr/fix-thing — is this the right branch?",
    "pr-branch: pr/fix-thing - is this the right branch?",
    "pr-branch: pr/fix-thing (should not be used)",
    "pr-branch: pr/fix-thing (ignore this)",
    # --- round 6: executed over-credits.
    "pr-branch: pr/fix-thing (is this the right branch?)",
    "pr-branch: pr/fix-thing (do not merge)",
    "pr-branch: pr/fix-thing (must not be used)",
    "pr-branch: pr/fake (base fix/foo)",
    "pr-branch: pr/fix-thing — is this the right branch? (I think so)",
    "pr-branch: pr/fake (fix/foo.py)",
    # --- round 6b: executed over-credits.
    "pr-branch: pr/fake (head fix/n/a)",
    "pr-branch: pr/fake (head refs/heads/fix/foo.py)",
    "pr-branch: pr/fix-thing (not this branch)",
)


def _pr_branch_from_text(text):
    """Mirror the derivation inside gate_engine.evaluate_task."""
    return (ge.pr_branch_asserted(text) if ge.RE_PR_REF.search(text) else None)


def test_pr_branch_round5_findings():
    """Round-5 cold review (deepseek-v4-flash): F2/F3/F4/F5, one check each.

    The corpus above covers the same ground; this names the findings so that a
    regression reports WHICH one broke instead of only a list index.
    """
    # F2 -- the ACCEPTED `(head <sha>, base <ref>)` form credits again; a rival
    # HEAD ref in the same suffix still does not (the rule is scoped to `base`).
    check("f2_head_base_credited", ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (head 5da82f6e, base origin/main)"))
    check("f2_path_citation_credited", ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (touches scripts/governance/gate_engine.py)"))
    check("f2_rival_head_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fake (actual head branch is fix/foo)"))
    check("f2_rival_slug_beside_base_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fake (base origin/main, actual head branch is fix/foo)"))
    # F3 -- a question one dash away from the slug; prose after a dash stays.
    check("f3_dash_question_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing — is this the right branch?"))
    check("f3_dash_prose_credited", ge.pr_branch_asserted(
        "- **pr-branch: pr/fix-thing** — the genuine head-branch name "
        "(D-135 §23; not a quoted example)."))
    # F4 -- disclaimers outside the denylist families the review executed.
    check("f4_should_not_be_used_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (should not be used)"))
    check("f4_ignore_this_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (ignore this)"))
    # F5 -- an N/A declaration sharing the line, in both orders.
    check("f5_na_then_slug_refused", not ge.pr_branch_asserted(
        "pr-branch: N/A; pr-branch: pr/foo"))
    check("f5_slug_then_na_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/foo; pr-branch: N/A"))


def test_pr_branch_round6_findings():
    """Round-6 cold review (deepseek-v4-flash, PR #171): one check per finding.

    F1/F2/F3/F4/F6 are refused-credit cases the round-5 rule let through; F5 is
    the fail-closed false negative the whole-line N/A search introduced. Each
    check names its finding so a regression reports WHICH one broke.
    """
    # F1 -- a question in a PARENTHETICAL, not behind the slug and not dash-led
    check("f1_parenthetical_question_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (is this the right branch?)"))
    # F2 -- the negation family: `do not merge`, `must not be used`
    check("f2_do_not_merge_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (do not merge)"))
    check("f2_must_not_be_used_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (must not be used)"))
    check("f2_should_not_be_used_still_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (should not be used)"))
    # F3 -- `base <ref>` is the base only inside the `head <sha>` clause; a lone
    # `(base fix/foo)` still names a rival ref
    check("f3_lone_base_ref_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fake (base fix/foo)"))
    check("f3_head_base_clause_credited", ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (head 5da82f6e, base origin/main)"))
    check("f3_rival_beside_base_clause_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fake (base origin/main, actual head branch is fix/foo)"))
    # F4 -- a dash-led question followed by prose
    check("f4_dash_question_with_prose_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing — is this the right branch? (I think so)"))
    # F5 -- CITEing the template's `"pr-branch: N/A"` is not declaring N/A
    check("f5_quoted_na_citation_credited", ge.pr_branch_asserted(
        'pr-branch: pr/fix-thing (the template says "pr-branch: N/A")'))
    check("f5_real_na_declaration_still_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/foo; pr-branch: N/A"))
    # F6 -- an extension-bearing slash-run is a path only when it looks like one
    check("f6_extension_laundered_ref_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fake (fix/foo.py)"))
    check("f6_rooted_path_credited", ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (see docs/README.md)"))
    check("f6_deep_path_credited", ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (touches scripts/governance/gate_engine.py)"))
    # the round-4 §5 trailing-slash directory form survives every change above
    check("f6_dir_citation_credited", ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (see scripts/governance/)"))


def test_pr_branch_round6b_findings():
    """Second round-6 cold review (deepseek-v4-flash): F1-F6.

    F1/F2/F3 are over-credits the round-6a rules introduced; F4/F5/F6 are
    fail-closed false negatives the same rules introduced.
    """
    # F1 -- the `N/A` mask must not fire inside a longer rival ref
    check("f1_n_a_inside_rival_ref_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fake (head fix/n/a)"))
    check("f1_standalone_n_a_still_masked", ge.pr_branch_asserted(
        'pr-branch: pr/fix-thing (the template says "pr-branch: N/A")'))
    check("f1_rival_beside_n_a_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fake (N/A - head is fix/foo)"))
    # F2 -- a ref namespace is a ref, whatever the filename shape says
    check("f2_ref_namespace_with_extension_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fake (head refs/heads/fix/foo.py)"))
    check("f2_ref_namespace_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fake (refs/heads/fix/wallet)"))
    check("f2_plain_path_still_credited", ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (touches scripts/governance/gate_engine.py)"))
    # F3 -- a disclaimed suffix needs no modal verb
    check("f3_bare_not_this_branch_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (not this branch)"))
    check("f3_genuine_not_a_quoted_example_credited", ge.pr_branch_asserted(
        "- **pr-branch: pr/fix-thing** — the head-branch name (not a quoted example)."))
    # F4/F5 -- the path exemption is an extension SHAPE, not a closed list and
    # not a root vocabulary
    check("f4_unlisted_extension_credited", ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (see docs/notes.org)"))
    check("f5_unknown_root_credited", ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (touches mymodule/main.py)"))
    check("f5_extensionless_rival_ref_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fake (actual head branch is fix/foo)"))
    # F6 -- a question the card QUOTES is not the card asking
    check("f6_quoted_question_mark_credited", ge.pr_branch_asserted(
        'pr-branch: pr/fix-thing (see "Why? Because.")'))
    check("f6_unquoted_question_refused", not ge.pr_branch_asserted(
        "pr-branch: pr/fix-thing (is this the right branch?)"))


def test_pr_branch_quoted_refusal_not_credited():
    # (a) quoted/negated refusals, including the exact sentence that passed
    for i, text in enumerate(PR_BRANCH_REFUSALS):
        check(f"pr_branch_refusal_not_asserted_{i}",
              not ge.pr_branch_asserted(text))
    refusal = PR_BRANCH_REFUSALS[0]
    check("pr_branch_refusal_regex_no_match",
          ge.RE_PR_BRANCH.search(refusal) is None)
    card_text = refusal + "\nPR #1320 branch fix/wallet-destructive-confirm\n"
    pb = _pr_branch_from_text(card_text)
    check("pr_branch_refusal_derived_false", pb is False)
    r = ge.evaluate("code", card_text, "deepseek-flash", GATES, ci_result=CI_OK,
                    secrets_hits=[], review_artifact=True, pr_branch=pb)
    check("pr_branch_refusal_gate_missing", "pr_branch_naming" in r["missing"])


def test_pr_branch_bare_assertion_credited():
    # (b) genuine assertions, incl. the accepted formats used by real cards
    for i, text in enumerate(PR_BRANCH_GENUINE):
        check(f"pr_branch_genuine_asserted_{i}", ge.pr_branch_asserted(text))
    # (c) the format the pre-existing unit test uses keeps its credit
    base = ("tests passed\nci_evidence repo=o/r head=abc1234\n"
            "reviewer_model: kimi-k3\nAPPROVED\npushed to origin/main\n"
            "secret-scan: clean (gitleaks 8.21.2)\n")
    card_text = base + "PR #4 pr-branch: pr/fix-thing\n"
    pb = _pr_branch_from_text(card_text)
    check("pr_branch_legacy_format_derived_true", pb is True)
    r = ge.evaluate("code", card_text, "glm-5.2", GATES, ci_result=CI_OK,
                    secrets_hits=[], review_artifact=True, pr_branch=pb)
    check("pr_branch_genuine_gate_passed", "pr_branch_naming" not in r["missing"])


# ---- D-135 §23 exemption list (t_3251294b) ---------------------------------
# `pr-branch-guard.sh` (the pre-push hook that D-135 names as the enforcer)
# exempts master/main/maintenance and the archive|dependabot|copilot|ci|release|
# hotfix prefixes, but the GATE required a literal `pr/<slug>`. A review card
# whose PR lives on an exempt branch — plebeian-pr-reviews:t_68620701 / PR #1347
# is `ci/e2e-gate-coverage` — therefore could only satisfy the gate by writing a
# line that is FALSE. The gate now mirrors the hook's list.
PR_BRANCH_EXEMPT_GENUINE = (
    "pr-branch: ci/e2e-gate-coverage",
    "pr-branch: ci/e2e-gate-coverage (D-135 §23 exemption; head 94129b49)",
    "- **pr-branch: dependabot/npm_and_yarn/lodash-4.17.21** — fleet-authored",
    "PR #4 pr-branch: release/v1.2.3",
    "pr-branch: hotfix/wallet-confirm",
    "pr-branch: copilot/fix-wallet",
    "pr-branch: archive/2026-08-rollup",
    "pr-branch: maintenance",
    "pr-branch: main",
    "pr-branch: master",
    "pr-branch: refs/heads/ci/e2e-gate-coverage",
)

PR_BRANCH_EXEMPT_REFUSALS = (
    # still not exempt: these need pr/
    "pr-branch: fix/wallet-destructive-confirm",
    "pr-branch: feature/thing",
    "pr-branch: ci",                 # bare prefix is not a branch
    "pr-branch: ci/",                # empty slug after the prefix
    "pr-branch: maintenance-mode",   # not the exempt exact name
    # the exemption must not disarm any of the existing rules
    "**pr-branch: ci/x?**",          # a question about a slug
    "pr-branch: ci/x (I decline to assert this)",
    "pr-branch: ci/x (actual head branch is fix/foo)",
    "# pr-branch: ci/in-a-heading",
    "> pr-branch: ci/quoted-from-another-card",
    "```\npr-branch: ci/in-a-fence\n```",
    "pr-branch: N/A",
    "no pr-branch: ci/x line is asserted.",
)


def test_pr_branch_exempt_assertions_credited():
    for i, text in enumerate(PR_BRANCH_EXEMPT_GENUINE):
        check(f"pr_branch_exempt_asserted_{i}", ge.pr_branch_asserted(text))
    for i, text in enumerate(PR_BRANCH_EXEMPT_REFUSALS):
        check(f"pr_branch_exempt_refused_{i}", not ge.pr_branch_asserted(text))
    card_text = ("tests passed\nci_evidence repo=o/r head=abc1234\n"
                 "reviewer_model: kimi-k3\nAPPROVED\npushed\n"
                 "PR #1347 pr-branch: ci/e2e-gate-coverage\n")
    pb = _pr_branch_from_text(card_text)
    check("pr_branch_exempt_derived_true", pb is True)
    r = ge.evaluate("code", card_text, "glm-5.2", GATES, ci_result=CI_OK,
                    secrets_hits=[], review_artifact=True, pr_branch=pb)
    check("pr_branch_exempt_gate_passed", "pr_branch_naming" not in r["missing"])


def test_pr_branch_exemptions_match_the_guard():
    """Single source of truth: the gate's exemption set must equal the pre-push
    guard's (scripts/git/pr-branch-guard.sh, D-135 §23). A list that drifts
    re-creates the unsatisfiable-gate defect this card is about."""
    guard = (Path(ge.__file__).resolve().parents[2]
             / "scripts" / "git" / "pr-branch-guard.sh")
    check("pr_branch_guard_present", guard.is_file())
    text = guard.read_text()
    m_exact = re.search(r'^EXEMPT_EXACT="([^"]*)"', text, re.M)
    m_prefix = re.search(r'^EXEMPT_PREFIX="([^"]*)"', text, re.M)
    check("pr_branch_guard_lists_exact", m_exact is not None)
    check("pr_branch_guard_lists_prefix", m_prefix is not None)
    check("pr_branch_exempt_exact_matches_guard",
          tuple(m_exact.group(1).split()) == tuple(ge.D135_EXEMPT_EXACT))
    check("pr_branch_exempt_prefix_matches_guard",
          tuple(m_prefix.group(1).split()) == tuple(ge.D135_EXEMPT_PREFIX))
    check("pr_branch_exempt_helper_semantics",
          ge.d135_exempt_branch("ci/x")
          and ge.d135_exempt_branch("main")
          and ge.d135_exempt_branch("refs/heads/release/v1")
          and not ge.d135_exempt_branch("fix/foo")
          and not ge.d135_exempt_branch("ci")
          and not ge.d135_exempt_branch("ci/")
          and not ge.d135_exempt_branch(""))


def test_pr_branch_lead_guards_still_rejected():
    """Residual t_63f0ddb9: the lead class must accept the decoration real cards
    use (bold label, task-list checkbox, parens, the branch's own ref suffix)
    WITHOUT re-opening the quoted-refusal family, and an INDENTED code block
    (markdown's other code-block idiom) must stay a quotation.

    Guards were derived by enumerating the negation/refusal phrasings that the
    widened lead class makes reachable -- each is asserted here so a later
    widening cannot silently credit one.
    """
    for i, text in enumerate(PR_BRANCH_LEAD_GUARDS):
        check(f"pr_branch_lead_guard_not_asserted_{i}",
              not ge.pr_branch_asserted(text))
        card_text = text + "\nPR #1337 branch fix/wallet-destructive-confirm\n"
        check(f"pr_branch_lead_guard_derived_false_{i}",
              _pr_branch_from_text(card_text) is False)
    for i, text in enumerate(PR_BRANCH_INDENT_REFUSALS):
        card_text = text + "\nPR #1337 branch fix/wallet-destructive-confirm\n"
        pb = _pr_branch_from_text(card_text)
        check(f"pr_branch_indent_derived_false_{i}", pb is False)
        r = ge.evaluate("code", card_text, "deepseek-flash", GATES,
                        ci_result=CI_OK, secrets_hits=[], review_artifact=True,
                        pr_branch=pb)
        check(f"pr_branch_indent_gate_missing_{i}",
              "pr_branch_naming" in r["missing"])
    # the widenings keep every genuine shape credited through the same path
    for i, text in enumerate(PR_BRANCH_GENUINE):
        card_text = text + "\nPR #1337\n"
        check(f"pr_branch_genuine_derived_true_{i}",
              _pr_branch_from_text(card_text) is True)


def test_pr_branch_lead_guards_still_rejected():
    """Residual t_63f0ddb9: the lead class must accept the decoration real cards
    use (bold label, task-list checkbox, parens, the branch's own ref suffix)
    WITHOUT re-opening the quoted-refusal family, and an INDENTED code block
    (markdown's other code-block idiom) must stay a quotation.

    The guards enumerate the negation/refusal phrasings that the widened lead
    class makes reachable; each is asserted here so a later widening cannot
    silently credit one.
    """
    for i, text in enumerate(PR_BRANCH_LEAD_GUARDS):
        check(f"pr_branch_lead_guard_not_asserted_{i}",
              not ge.pr_branch_asserted(text))
        card_text = text + "\nPR #1337 branch fix/wallet-destructive-confirm\n"
        check(f"pr_branch_lead_guard_derived_false_{i}",
              _pr_branch_from_text(card_text) is False)
    for i, text in enumerate(PR_BRANCH_INDENT_REFUSALS):
        card_text = text + "\nPR #1337 branch fix/wallet-destructive-confirm\n"
        pb = _pr_branch_from_text(card_text)
        check(f"pr_branch_indent_derived_false_{i}", pb is False)
        r = ge.evaluate("code", card_text, "deepseek-flash", GATES,
                        ci_result=CI_OK, secrets_hits=[], review_artifact=True,
                        pr_branch=pb)
        check(f"pr_branch_indent_gate_missing_{i}",
              "pr_branch_naming" in r["missing"])
    # the widenings keep every genuine shape credited through the same path
    for i, text in enumerate(PR_BRANCH_GENUINE):
        card_text = text + "\nPR #1337\n"
        check(f"pr_branch_genuine_derived_true_{i}",
              _pr_branch_from_text(card_text) is True)


def test_task_waiver_bypasses_gates():
    """A task listed in spec `task_waivers` returns verdict=waived and skips all
    code-tier gates, even when the completion evidence satisfies none of them
    (the D-116 consolidation / GH-Actions-routed ci_evidence case)."""
    import sqlite3, shutil
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        saved_boards = ge.BOARDS
        saved_gates_path = ge.GATES
        try:
            bdir = tmp / "boards" / "wv"
            bdir.mkdir(parents=True)
            db = bdir / "kanban.db"
            conn = sqlite3.connect(str(db))
            conn.execute(
                "create table tasks (id text primary key, title text, "
                "assignee text, status text, result text, completed_at, created_at)")
            conn.execute(
                "create table task_comments (task_id text, author text, "
                "body text, created_at)")
            conn.execute(
                "insert into tasks values "
                "('T1','integration','worker-wv','done',"
                "'some result that satisfies none of the gates',123,100)")
            conn.commit(); conn.close()
            ge.BOARDS = tmp / "boards"
            gates = {"tiers": {"code": {"enforce": "block",
                                        "require": ["tests_green",
                                                    "ci_evidence",
                                                    "cold_cross_family_review",
                                                    "review_artifact",
                                                    "secrets_clean",
                                                    "pr_branch_naming"]}},
                     "families": {"glm": "zhipu"},
                     "board_tiers": {},
                     "task_waivers": {"wv:T1": {"reason": "op decision",
                                                "operator": "Felix"}}}
            r = ge.evaluate_task("wv", "T1", gates)
            check("waiver_verdict", r["verdict"] == "waived")
            check("waiver_flag", r.get("waived") is True)
            check("waiver_missing_empty", r["missing"] == [])
            check("waiver_operator", r.get("waiver_operator") == "Felix")
        finally:
            ge.BOARDS = saved_boards
            ge.GATES = saved_gates_path


def test_no_live_drift_gate():
    # Use the repo spec (the live ~/.hermes/bot/gates.json is deployed by role 15).
    spec = ge.load_gates(ge.REPO_GATES)
    text = ("tests passed\nreviewer_model: reviewer/fam-b\nAPPROVED\npushed to origin/main")
    r = ge.evaluate("code", text, "author/fam-a", spec, ci_result=CI_OK, live_drift=[])
    check("no_live_drift_clean_passes", "no_live_drift" in r["passed"])
    r = ge.evaluate("code", text, "author/fam-a", spec, ci_result=CI_OK,
                    live_drift=["scripts/engine/zai_proxy.py"])
    check("no_live_drift_drift_blocks",
          "no_live_drift" in r["missing"] and r["verdict"] == "block")
    check("live_drift_paths_missing_empty",
          ge.live_drift_paths("/nonexistent/xyz-drift-state.json") == [])


# ---- tag extraction (D-137): quoted source must not declare a tier ---------
# A result/body that QUOTES source code containing a `Tags:`/`tags=` field (Go
# `Tags: nostr.Tags{`, a JSON/YAML `tags:`) used to be read as a tag
# declaration: the unanchored first-match regex captured a non-tag word,
# classify_tier missed tag_tiers and fell through to default_tier=code, so
# read-only recon cards were hard-blocked by the code-tier gates and
# re-dispatched on every gate tick (balloon/t_1359baab burned 6 dispatches).
# NOTE: the quoted Go line is TAB-indented, so a line anchor alone does NOT fix
# it; restricting the capture to the spec's tag_tiers keys is load-bearing.

TAG_SPEC = {
    "version": 1,
    "default_tier": "code",
    "tiers": {"code": {"enforce": "block", "require": ["tests_green"]},
              "docs": {"enforce": "advisory", "require": []}},
    "tag_tiers": {"docs": "docs", "light": "docs"},
    "board_tiers": {},
    "families": {"glm": "zhipu", "kimi": "moonshot", "deepseek": "deepseek"},
}

QUOTED_GO = ("\tsessionEvent := &nostr.Event{\n"
             "\t\tKind:      1022,\n"
             "\t\tTags: nostr.Tags{\n"
             "\t\t\t{\"p\", customerPubkey},\n"
             "\t\t},\n"
             "\t}\n")


def _tag_conn(tmp: Path):
    import sqlite3
    bdir = tmp / "boards" / "tb"
    bdir.mkdir(parents=True)
    conn = sqlite3.connect(str(bdir / "kanban.db"))
    conn.execute("create table tasks (id text primary key, title text, body text,"
                 " assignee text, result text, status text, completed_at integer,"
                 " created_at integer)")
    conn.execute("create table task_comments (task_id text, author text, body text,"
                 " created_at integer)")
    return conn


def _tag_task(conn, tid, body, result):
    conn.execute("insert into tasks values (?,?,?,?,?,'done',123,100)",
                 (tid, tid, body, "worker-base", result))
    conn.commit()


def test_board_tags_quoted_source_cannot_mistier():
    with tempfile.TemporaryDirectory() as d:
        conn = _tag_conn(Path(d))
        # (1) quoted Go FIRST, the real tag declaration trailing it: the old
        #     first-match heuristic read `Tags: nostr.Tags{` and reported code.
        _tag_task(conn, "t_quote_then_tag", "", QUOTED_GO + "\ntags: docs\n")
        # (2) no tag line anywhere -> default tier.
        _tag_task(conn, "t_quote_only", QUOTED_GO, QUOTED_GO)
        # (3) quoted JSON `tags=` blob, no tag declaration -> default tier.
        _tag_task(conn, "t_json", "", 'payload:\n  "tags": ["nostr","p"],\n')
        # (4) quoted YAML whose value is not a known tag -> dropped.
        _tag_task(conn, "t_yaml", "", "snippet:\n  tags: [a, b]\n")
        # (5) body quotes the Go source, result declares the tag.
        _tag_task(conn, "t_body_quote", QUOTED_GO, "sweep done\ntags: docs\n")
        # (6-9) plain behaviour that must not regress.
        _tag_task(conn, "t_none", "", "no tag declaration anywhere in this result")
        _tag_task(conn, "t_result_beats_body", "tags: light", "tags: docs")
        _tag_task(conn, "t_inline", "", "Applied tags: docs to the card body.")
        _tag_task(conn, "t_multi", "", "tags: docs, light\n")
        _tag_task(conn, "t_upper", "", "TAGS: DOCS\n")
        _tag_task(conn, "t_singular", "", "tag: docs\n")
        _tag_task(conn, "t_nearmiss", "", "tags: docsx\n")
        # (10) real fleet form: a slash-separated tier alias, often with a
        #      trailing em-dash gloss that must not be read as a tag.
        _tag_task(conn, "t_alias", "", "tags: docs/light\n")
        _tag_task(conn, "t_alias_gloss", "",
                  "tags: docs/light \u2014 read-only, precedent-backed survey\n")

        check("tags_tag_after_quoted_go",
              ge.board_tags(conn, "t_quote_then_tag", TAG_SPEC) == ["docs"])
        check("tags_quoted_go_only_no_tags",
              ge.board_tags(conn, "t_quote_only", TAG_SPEC) == [])
        check("tags_json_blob_no_tags", ge.board_tags(conn, "t_json", TAG_SPEC) == [])
        check("tags_yaml_unknown_value_no_tags",
              ge.board_tags(conn, "t_yaml", TAG_SPEC) == [])
        check("tags_body_quote_result_tag",
              ge.board_tags(conn, "t_body_quote", TAG_SPEC) == ["docs"])
        check("tags_absent_no_tags", ge.board_tags(conn, "t_none", TAG_SPEC) == [])
        check("tags_result_beats_body",
              ge.board_tags(conn, "t_result_beats_body", TAG_SPEC) == ["docs"])
        check("tags_inline_mention_not_a_declaration",
              ge.board_tags(conn, "t_inline", TAG_SPEC) == [])
        check("tags_multi_kept_in_order",
              ge.board_tags(conn, "t_multi", TAG_SPEC) == ["docs", "light"])
        check("tags_case_insensitive", ge.board_tags(conn, "t_upper", TAG_SPEC) == ["docs"])
        check("tags_singular_accepted",
              ge.board_tags(conn, "t_singular", TAG_SPEC) == ["docs"])
        check("tags_unknown_word_dropped",
              ge.board_tags(conn, "t_nearmiss", TAG_SPEC) == [])
        check("tags_slash_alias_expanded",
              ge.board_tags(conn, "t_alias", TAG_SPEC) == ["docs", "light"])
        check("tags_alias_gloss_stops_at_em_dash",
              ge.board_tags(conn, "t_alias_gloss", TAG_SPEC) == ["docs", "light"])

        check("tier_tag_after_quoted_go",
              ge.classify_tier("tb", ge.board_tags(conn, "t_quote_then_tag", TAG_SPEC),
                               TAG_SPEC) == "docs")
        check("tier_quoted_go_only_is_code",
              ge.classify_tier("tb", ge.board_tags(conn, "t_quote_only", TAG_SPEC),
                               TAG_SPEC) == "code")
        check("tier_json_blob_is_code",
              ge.classify_tier("tb", ge.board_tags(conn, "t_json", TAG_SPEC),
                               TAG_SPEC) == "code")
        check("tier_body_quote_is_docs",
              ge.classify_tier("tb", ge.board_tags(conn, "t_body_quote", TAG_SPEC),
                               TAG_SPEC) == "docs")
        check("tier_no_tags_is_default_code",
              ge.classify_tier("tb", ge.board_tags(conn, "t_none", TAG_SPEC),
                               TAG_SPEC) == "code")
        check("tier_nearmiss_is_code",
              ge.classify_tier("tb", ge.board_tags(conn, "t_nearmiss", TAG_SPEC),
                               TAG_SPEC) == "code")
        check("tier_slash_alias_is_docs",
              ge.classify_tier("tb", ge.board_tags(conn, "t_alias", TAG_SPEC),
                               TAG_SPEC) == "docs")
        conn.close()


# Cross-family review round 1 (glm-5.2, PR #118) findings F1/F2:
#  F1 the value must END at the first non-tag word, otherwise a trailing gloss
#     leaks tier words and can FABRICATE the advisory recon tier from prose;
#     the earlier em-dash test only passed because TAG_SPEC knows 2 keys.
#  F2 a fenced code block is a quotation, so a known tag inside it must not
#     declare a tier.
# These cases run against the LIVE tag_tiers set (11 keys, recon -> recon).
TAG_SPEC_LIVE = {
    "version": 1,
    "default_tier": "code",
    "tiers": {"code": {"enforce": "block", "require": ["tests_green"]},
              "docs": {"enforce": "advisory", "require": []},
              "recon": {"enforce": "advisory", "require": []}},
    "tag_tiers": {"docs": "docs", "documentation": "docs", "readme": "docs",
                  "typo": "docs", "changelog": "docs", "light": "docs",
                  "no-code": "docs", "recon": "recon", "measurement": "recon",
                  "read-only": "recon", "inventory": "recon"},
    "board_tiers": {},
    "families": {"glm": "zhipu", "kimi": "moonshot", "deepseek": "deepseek"},
}


def test_tag_extraction_gloss_and_fences():
    with tempfile.TemporaryDirectory() as d:
        conn = _tag_conn(Path(d))
        fenced = "```\ntags: docs\n```\n"
        tilded = "~~~\ntags: docs\n~~~\n"
        _tag_task(conn, "t_gloss_known", "",
                  "tags: docs/light \u2014 read-only, precedent-backed survey\n")
        _tag_task(conn, "t_gloss_unknown", "",
                  "tags: sweep-result \u2014 read-only inventory of x\n")
        _tag_task(conn, "t_gloss_dashes", "",
                  "tags: docs -- read-only inventory\n")
        _tag_task(conn, "t_fenced", "", fenced)
        _tag_task(conn, "t_tilded", "", tilded)
        _tag_task(conn, "t_fenced_then_decl", "", fenced + "tags: docs\n")
        _tag_task(conn, "t_decl_then_fence", "", "tags: docs\n" + fenced)
        _tag_task(conn, "t_unterminated", "tags: docs\n```\nquoted body", "")
        _tag_task(conn, "t_fenced_body", fenced, "tags: docs\n")

        live = TAG_SPEC_LIVE
        check("gloss_known_tags_not_leaked",
              ge.board_tags(conn, "t_gloss_known", live) == ["docs", "light"])
        check("gloss_unknown_declares_nothing",
              ge.board_tags(conn, "t_gloss_unknown", live) == [])
        check("gloss_dashes_not_leaked",
              ge.board_tags(conn, "t_gloss_dashes", live) == ["docs"])
        check("fenced_known_tag_declares_nothing",
              ge.board_tags(conn, "t_fenced", live) == [])
        check("tilde_fenced_known_tag_declares_nothing",
              ge.board_tags(conn, "t_tilded", live) == [])
        check("declaration_after_fence_honoured",
              ge.board_tags(conn, "t_fenced_then_decl", live) == ["docs"])
        check("fence_after_declaration_keeps_it",
              ge.board_tags(conn, "t_decl_then_fence", live) == ["docs"])
        check("unterminated_fence_keeps_prior_declaration",
              ge.board_tags(conn, "t_unterminated", live) == ["docs"])
        check("fenced_body_quotation_ignored",
              ge.board_tags(conn, "t_fenced_body", live) == ["docs"])

        # F1's headline: prose must not fabricate the advisory recon tier.
        check("tier_gloss_known_stays_docs",
              ge.classify_tier("tb", ge.board_tags(conn, "t_gloss_known", live),
                               live) == "docs")
        check("tier_gloss_unknown_is_default_code",
              ge.classify_tier("tb", ge.board_tags(conn, "t_gloss_unknown", live),
                               live) == "code")
        check("tier_fenced_is_default_code",
              ge.classify_tier("tb", ge.board_tags(conn, "t_fenced", live),
                               live) == "code")
        # And the recon keys must still resolve when genuinely declared.
        _tag_task(conn, "t_real_recon", "", "tags: read-only, inventory\n")
        check("real_recon_declaration_kept",
              ge.board_tags(conn, "t_real_recon", live) == ["read-only", "inventory"])
        check("tier_real_recon_is_recon",
              ge.classify_tier("tb", ge.board_tags(conn, "t_real_recon", live),
                               live) == "recon")
        conn.close()


# ---- consolidated (t_d94839f1): an ILLUSTRATIVE line must not credit -------
# A card that DOCUMENTS the shape of the evidence line it intends to produce
# (or quotes the defect) credited the `consolidated` gate, because
# RE_CONSOLIDATED is matched anywhere in the evidence text with a `\S+` URL
# value. Same family as the pr_branch_naming bug fixed in t_7589d2c1.
# Corpus below is quoted verbatim (read-only) from the live boards
# (hermes-for-friends:t_4112c589 c169, t_7e9ff5b1 c51), captured 2026-09-19.
CONSOLIDATED_ILLUSTRATIVE = (
    # t_4112c589 c169 -- the exact fenced illustration that falsely passed
    "While writing the correction comment I quoted, as an illustration of\n"
    "what option (C) would produce, these two lines inside a fenced block:\n"
    "```\n"
    "consolidated: pr https://github.com/OpenTollGate/"
    "tollgate-infrastructure-kit/pull/<N>\n"
    "pr-branch: pr/<slug>\n"
    "```",
    # t_4112c589 c169 -- the same lines with no prose lead-in at all
    "```\n"
    "consolidated: pr https://github.com/OpenTollGate/"
    "tollgate-infrastructure-kit/pull/<N>\n"
    "pr-branch: pr/<slug>\n"
    "```",
    # t_4112c589 c169 -- the repro transcript (a *mention* of the call)
    "consolidated_present('\u2026as illustration:\\nconsolidated: pr "
    "https://\u2026/pull/<N>\\n(hypothetical)') -> True",
    # t_7e9ff5b1 c51 -- the decision card quoting the placeholder
    "- `consolidated` is credited by the placeholder text `consolidated: pr "
    "https://github.com/OpenTollGate/tollgate-infrastructure-kit/pull/<N>` \u2014 "
    "an illustration of what option (C) *would* produce. **No such PR exists**",
    # documented shape with a CONCRETE-looking (but fabricated) value
    "Example evidence line:\nconsolidated: merged 0123abc",
    "```\nconsolidated: pr https://github.com/foo/bar/pull/999\n```\n"
    "(the line above is illustrative only \u2014 see the template)",
    # template variables / example hosts in the URL branch (`\S+` today)
    "consolidated: pr https://example.com/foo/bar/pull/12",
    "consolidated: pr https://github.com/foo/bar/pull/N",
    "consolidated: pr %s/foo/bar/pull/12",
    "consolidated: pr https://github.com/{{org}}/{{repo}}/pull/12",
    # a bare host (no repository path) is not a landed PR
    "consolidated: pr https://github.com",
)

CONSOLIDATED_GENUINE = (
    # balloon:t_fc9c3365 -- accepted fenced block, REAL merge sha
    "consolidated: merged a3c5bb4 (local main 41d4a58; origin/main "
    "deliberately untouched, still 13410b9)",
    # balloon:t_3c124b76 c193 -- bold list label, key inside a code span
    "* Consolidated: `consolidated: merged "
    "66ec4474f204a165ecb3592ee2dad62a148ba152` (PR #118 merged into "
    "`origin/master`).",
    # balloon:t_3c124b76 c195 -- line-initial, key inside a code span
    "`consolidated: merged 66ec4474f204a165ecb3592ee2dad62a148ba152` \u2014 "
    "PR #118 (branch `pr/t_3c124b76-gate-tag-closed-set`) merged into "
    "`origin/master`.",
    # tollgate-module-basic-go:t_3160942e c146 -- D-116 upstream PR form
    "`consolidated: pr https://github.com/FreedomTechFeed/feed/pull/10` \u2014 "
    "head `cafd650596ed00dc2b57890ffd6c247cc9d2df57`, OPEN, MERGEABLE.",
    # the plain bare forms
    "consolidated: merged deadbeef",
    "consolidated: pr https://github.com/foo/bar/pull/12",
    "- consolidated: merged 0a1b2c3d4e5f60718293a4b5c6d7e8f901234567",
)


def test_consolidated_illustrative_not_credited():
    for i, text in enumerate(CONSOLIDATED_ILLUSTRATIVE):
        check(f"consolidated_illustrative_not_credited_{i}",
              not ge.consolidated_present(text))
    # ...and it must reach the gate as MISSING for a code-tier card
    r = ge.evaluate("code", CONSOLIDATED_ILLUSTRATIVE[0], "deepseek-flash", GATES,
                    ci_result=CI_OK, secrets_hits=[], consolidated=False)
    check("consolidated_illustrative_gate_missing",
          "consolidated" in r["missing"])


def test_consolidated_real_evidence_credited():
    for i, text in enumerate(CONSOLIDATED_GENUINE):
        check(f"consolidated_genuine_credited_{i}", ge.consolidated_present(text))
    r = ge.evaluate("code", CONSOLIDATED_GENUINE[0], "deepseek-flash", GATES,
                    ci_result=CI_OK, secrets_hits=[], consolidated=True)
    check("consolidated_genuine_gate_passed", "consolidated" not in r["missing"])


# --- Regression (tollgate-module-basic-go:t_2d76f1b5 / t_a668f511): a push ----
# DENIAL must never credit `pushed_or_consolidated`. The pre-2026-10 pattern
# started with a bare `\bpushed?\b`, so the honest disclosure the gate exists to
# contradict credited ITSELF: live run 342 and re-confirmed run 358 reported
# `passed: [..., pushed_or_consolidated, ...]` on t_2d76f1b5 while the commit sat
# on no remote, and t_a668f511 (docs) passed on "nothing to commit or push".
# Corpus below: the two live false-pass sentences, the shapes a denial takes in
# the fleet corpus, and the assertion corpus that must KEEP its credit.
PUSH_DENIALS = (
    # t_2d76f1b5 -- the exact disclosure that credited the gate
    "this run pushed nothing, opened no PR, and merged nothing "
    "\u2014 treat that component as unearned",
    "this run pushed nothing",
    # t_a668f511 -- docs tier passed on this
    "read-only: there is nothing to commit or push on this card",
    "there is nothing to commit or push",
    # t_d4b25b87 / t_ae917903 / t_51949cc4 / t_2bd04e5b -- live fleets sentences
    "Not pushed; no hardware run.",
    "Nothing pushed, no remote written to \u2014 the commit exists only in the "
    "local worktree branch; no upstream PR opened.",
    "nothing was pushed because the task mandates read-only (no repo writes "
    "by design).",
    "Nothing was pushed and nothing was merged by this run.",
    "nothing staged, nothing committed, nothing pushed; repo untouched",
    "consolidated: n/a \u2014 nothing to push: 0 files created/modified/staged/"
    "committed in this run.",
    "no push was made",
    "the branch was never pushed to origin",
    "never pushed to any remote",
    "it was not pushed to origin",
    "we did not push",
    "no branch was pushed",
    "nothing has been pushed to the fork",
    "declined to push to origin",
    "skipped the push step",
    "pushed - N/A",
    "no PR was opened and nothing was pushed",
    "the deliverable was never pushed or merged",
    # ...and, the reverse trap: a denial must not credit via the PR arm either
    "PR #630 was not opened this run",
    # balloon:t_0d820e84 -- "Consolidated:" naming a COMMIT in a local-only repo
    # is a mention, not a landing: no push, no PR, no merge to a default branch
    # (the fleet's local-only push policy means it never will be). Deliberate
    # narrowing: the bare word `consolidated` used to credit this.
    "Consolidated: commit dd7ad3f in the local-only ~/reports repo.",
    # t_681c4809 cold review (deepseek-v4-pro, 2026-10-01) -- the negator sits
    # INSIDE the RE_PUSH_VERB span, so it escaped both the before-window and the
    # after-window and the denial was credited. Same class as "this run pushed
    # nothing", reached through the object of the verb.
    "pushed nothing to origin",
    "the run pushed nothing to origin",
    "pushed nothing to the fork",
    "I pushed nothing to origin",
    "pushed no ref to origin",
    "pushed none to origin",
    "pushed nothing",
    # ...and its after-window siblings
    "push skipped",
    "the push was skipped",
    "the push was declined",
    "the push was omitted",
    "push aborted",
    "the push was avoided",
    "push: n/a",
    # PR #287 round-2 cold review (worker-reviewer-glm, 2026-10-01) -- the
    # round-1 fix closed the in-match negator but the SAME defect class stayed
    # reachable through other arms:
    #   R1 [blocker] the `\bgit\s+push\s+\S` arm ate the FIRST CHARACTER of the
    #   following word ("git push f" + "ailed"), so the after-window never saw
    #   the negator intact. These are the natural way an honest worker discloses
    #   a FAILED PUSH, the exact corpus premise this gate defends.
    "git push failed",
    "git push rejected by remote",
    "git push denied by hook",
    "git push declined",
    "git push skipped",
    "git push refused",
    "git push aborted",
    "git push avoided",
    "git push not executed",
    #   R2 [major] the round-1 "no\s+\S" narrowing (which protects --no-verify)
    #   let a sentence-final denial credit -- the label form a worker writes
    #   when the push did NOT happen.
    "Pushed: no.",
    "pushed no.",
    #   R3 [minor] `nothing` was enumerated but its synonyms were not.
    "pushed nowhere",
    "pushed nope",
    # PR #287 round-3 cold review (2026-10-02) -- the round-2 delta (c17f1eee)
    # fixed the `git push <negator>` shape by letting the after-window see the
    # negator intact, but the window is only 12 chars: any negator that sits
    # BEHIND A FLAG (`--force was rejected` is 13 chars, `--no-verify rejected`
    # is 13, `--follow-tags rejected` is 14, `--force-with-lease rejected` is 20,
    # `--set-upstream origin rejected` is 24) fell outside it, so the same
    # honest disclosure credited again. All of these are denials.
    "git push --force was rejected",
    "git push --no-verify rejected",
    "git push --force was rejected by the pre-push hook",
    "git push --set-upstream origin rejected",
    "the git push --force was rejected",
    # ...two pre-existing siblings the round-1/round-2 windows also credited
    "git push --force-with-lease rejected",
    "git push --follow-tags rejected",
)

# Genuine push/PR/landing records taken verbatim from the fleet census (the
# `[+reason]` cards that a whole-line veto was measured to over-deny).
PUSH_GENUINE = (
    # admin:t_94b2b240 -- the `no --no-verify` on the SAME line is a flag on the
    # command, not a denial of the push
    "3. **Drift committed** ... no --no-verify. **Commit 94ae32d** (13 files) "
    "**pushed** origin/master 3ec483e..94ae32d.",
    # ngit-ci-dashboard:t_024918bd -- "reviewer=null" is a dispatcher detail
    "Gate 2.5 cold review t_c3eca8e4 APPROVED by kimi. "
    "HEAD==origin/main==2f3976d pushed.",
    # net4sats-mvp-v2:t_39d86a45 / t_e59a7057
    "Committed 866f64c, pushed, tested.",
    # proteomics:t_cd00082c
    "P3 merged to main (482c307) + pushed.",
    # hermes-for-friends:t_fed0231f
    "work complete on hermes-v2/tenant-bootstrap@c354d9b (pushed, awaiting merge).",
    # plain object-shaped forms
    "pushed to origin/main",
    "pushed pr/foo to fork",
    "pushed fix/foo",
    "I pushed main to origin",
    "branch feat-x pushed to origin",
    "branch pr/hostmode-shim pushed",
    "git push -u origin pr/hostmode-shim",
    "git push origin HEAD:main",
    "1e46e011 pushed to origin/master",
    # PR / landing references
    "https://github.com/OpenTollGate/tollgate-module-basic-go/pull/630",
    "PR #630",
    "1 open upstream PR: https://github.com/o/r/pull/630",
    "consolidated: merged a3c5bb4",
    "consolidated: pr https://github.com/FreedomTechFeed/feed/pull/10",
    "A pull request is open upstream.",
)


def test_pushed_denial_not_credited():
    for i, text in enumerate(PUSH_DENIALS):
        check(f"pushed_denial_not_asserted_{i}", not ge.pushed_asserted(text))
    # the live false pass, end to end through evaluate()
    r = ge.evaluate("code", PUSH_DENIALS[0], "tier/coding", GATES,
                    ci_result=CI_OK, secrets_hits=[], review_artifact=True)
    check("pushed_denial_gate_missing",
          "pushed_or_consolidated" in r["missing"])
    check("pushed_denial_gate_blocks", r["verdict"] == "block")
    # ...and the docs tier that passed on the sibling denial
    docs = ge.load_gates(ge.REPO_GATES)
    docs["tiers"]["docs"]["require"] = ["pushed_or_consolidated"]
    r2 = ge.evaluate("docs", PUSH_DENIALS[2], "tier/coding", docs)
    check("pushed_docs_denial_missing",
          "pushed_or_consolidated" in r2["missing"])


def test_pushed_assertion_credited():
    for i, text in enumerate(PUSH_GENUINE):
        check(f"pushed_genuine_asserted_{i}", ge.pushed_asserted(text))
    # the pre-existing suite's own evidence line keeps crediting
    base = ("tests passed\nci_evidence repo=o/r head=abc1234\n"
            "reviewer_model: kimi-k3\nAPPROVED\npushed to origin/main\n")
    r = ge.evaluate("code", base, "glm-5.2", GATES, ci_result=CI_OK,
                    secrets_hits=[], review_artifact=True, consolidated=True)
    check("pushed_genuine_gate_passed", "pushed_or_consolidated" not in r["missing"])
    # a structural PR reference is enough on its own
    check("pushed_pr_url_alone_credits",
          ge.pushed_asserted("1 open upstream PR: "
                             "https://github.com/o/r/pull/630"))


def test_pushed_negation_is_clause_local():
    """The veto must not reach across a clause boundary: a refusal in an earlier
    clause cannot disarm a later real assertion (the live fleet case is a line
    whose unrelated `no --no-verify` sat beside a real push)."""
    check("pushed_negation_clause_local_but",
          ge.pushed_asserted("no --no-verify; Commit 94ae32d pushed origin/master"))
    check("pushed_negation_clause_local_no_ci",
          ge.pushed_asserted("no CI yet; pushed to origin/main"))
    check("pushed_negation_not_crossing_period",
          ge.pushed_asserted("No PR was opened. HEAD==origin/main==2f3976d pushed."))
    check("pushed_negation_same_clause_denied",
          not ge.pushed_asserted("no branch was pushed"))
    # an in-span negator must not hide behind the verb's own object
    check("pushed_object_negation_denied",
          not ge.pushed_asserted("pushed nothing to origin"))
    # ...while a NEGATIVE WORD inside a ref name is not a negation at all
    check("pushed_ref_named_nothing_credited",
          ge.pushed_asserted("pushed fix/nothing-branch to origin"))
    check("pushed_object_credited",
          ge.pushed_asserted("pushed origin/master"))
    # a `no`-prefixed FLAG is not a denial of the push (the fleet's real
    # key-security:t_a60fb546 line): `--no-verify` / `--dry-run` must not deny
    check("pushed_flag_no_verify_credited",
          ge.pushed_asserted("git push --dry-run --no-verify origin HEAD"))
    check("pushed_flag_no_verify_after_credited",
          ge.pushed_asserted("pushed origin/master --no-verify"))
    # ...but a bare `no <noun>` after the verb IS a denial
    check("pushed_no_remote_denied",
          not ge.pushed_asserted("pushed no ref to origin"))
    # markdown emphasis must not hide the verb
    check("pushed_bold_emphasis_credited",
          ge.pushed_asserted("**pushed** origin/master"))


def test_pushed_flag_then_negator_denied():
    """PR #287 round-4: an explicit `git push` is a CLI tail, so a FLAG may sit
    between the verb and its negator. The 12-char after-window (which exists to
    keep negation clause-local) never reached one, so `git push --force was
    rejected` credited. Behavioural, on the real entry point."""
    for text in (
        "git push --force was rejected",
        "git push --no-verify rejected",
        "git push --force was rejected by the pre-push hook",
        "git push --set-upstream origin rejected",
        "the git push --force was rejected",
        "git push --force-with-lease rejected",
        "git push --follow-tags rejected",
    ):
        check(f"round4_flag_negator_denied_{text!r}",
              not ge.pushed_asserted(text))
    # ...while a genuine `git push` whose tail carries a `no`-prefixed FLAG and
    # no denial keeps its credit, and a non-git bare `pushed` is never widened
    # (so prose like "...pushed successfully but no PR" is not over-denied).
    check("round4_git_push_no_verify_flag_credited",
          ge.pushed_asserted("git push --dry-run --no-verify origin HEAD"))
    check("round4_git_push_plain_credited",
          ge.pushed_asserted("git push -u origin pr/foo"))
    check("round4_prose_negator_after_bare_pushed_credited",
          ge.pushed_asserted("pushed successfully but no PR"))


# ---- suggestion #4 audit (t_d94839f1): the sibling gates are pinned ---------
def test_review_published_url_is_placeholder_safe():
    """RE_GH_PR_URL pins the host and requires `pull/<digits>` -> an illustrated
    shape cannot credit review_published. Audit over the live fleet
    (2026-09-19): 153 cards / 214 URLs credited, 0 in an illustrative context."""
    for bad in ("https://github.com/o/r/pull/<N>", "github.com/o/r/pull/N",
                "github.com/o/r/pull/%s", "github.com/o/r/pull/{{n}}",
                "example.com/o/r/pull/12", "https://github.com/o/r/pulls/<N>"):
        check(f"review_published_placeholder_safe::{bad[:24]}",
              ge.RE_GH_PR_URL.search(bad) is None)
    for good in ("github.com/o/r/pull/12", "github.com/o/r/pull/12#issuecomment-9",
                 "https://github.com/OpenTollGate/tollgate-infrastructure-kit/pull/57"):
        check(f"review_published_real_url::{good[-12:]}",
              bool(ge.RE_GH_PR_URL.search(good)))


def test_review_published_rejects_bare_pr_mention():
    """t_daf12443: `review_published` is credited only by a POSTED-review anchor
    (`#issuecomment-`, `#pullrequestreview-`, `/reviews`, `/files#r`), never by a
    bare PR link — a bare link is a mention, not proof a review was published."""
    for bare in ("see https://github.com/o/r/pull/12 for context",
                 "github.com/o/r/pull/12",
                 "reviewed https://github.com/OpenTollGate/tollgate-infrastructure-kit/pull/57"):
        check(f"review_published_bare_mention::{bare[-16:]}",
              not ge.review_published_present("b", "t_x", bare))
    for anchored in ("https://github.com/o/r/pull/12#issuecomment-34",
                     "https://github.com/o/r/pull/12#pullrequestreview-56",
                     "https://github.com/o/r/pull/12/reviews",
                     "https://github.com/o/r/pull/12/files#r78"):
        check(f"review_published_anchored::{anchored[-16:]}",
              ge.review_published_present("b", "t_x", anchored))


def test_ci_evidence_head_is_concrete_hex():
    """parse_ci_evidence only accepts a 7..64-hex head, and the caller then
    verifies that head against the real CI -> a documented shape cannot credit.
    Live fleet: 35 ci_evidence lines, 0 non-hex heads."""
    for bad in ("ci_evidence repo=o/r head=<sha>",
                "ci_evidence repo=o/r head=SHA",
                "ci_evidence repo=o/r head=%s",
                "ci_evidence repo=o/r head=abc12"):
        check(f"ci_evidence_head_rejected::{bad[-12:]}",
              ge.parse_ci_evidence(bad) is None)
    ok = ge.parse_ci_evidence("ci_evidence repo=o/r head=abc1234 ref=refs/heads/x")
    check("ci_evidence_head_accepted", bool(ok) and ok["head"] == "abc1234")


def test_evaluate_task_quoted_source_tier():
    """End-to-end through evaluate_task (the gate_tick path): a read-only card
    whose result quotes Go source above a real `tags: docs` line evaluates as
    docs/advisory, while a card whose only `Tags:` occurrence is quoted source
    stays code/default."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        conn = _tag_conn(tmp)
        _tag_task(conn, "t_readonly", "", QUOTED_GO + "\ntags: docs\n")
        _tag_task(conn, "t_quoteonly", QUOTED_GO, QUOTED_GO)
        _tag_task(conn, "t_jsononly", "",
                  'payload:\n  "tags": ["nostr","p"],\n')
        conn.close()
        saved = ge.BOARDS
        try:
            ge.BOARDS = tmp / "boards"
            r = ge.evaluate_task("tb", "t_readonly", TAG_SPEC)
            check("eval_task_quoted_source_tier_docs", r["tier"] == "docs")
            check("eval_task_quoted_source_not_blocked", r["verdict"] != "block")
            check("eval_task_quoted_source_no_code_gates",
                  "tests_green" not in r["missing"])
            r2 = ge.evaluate_task("tb", "t_quoteonly", TAG_SPEC)
            check("eval_task_quoteonly_tier_code", r2["tier"] == "code")
            r3 = ge.evaluate_task("tb", "t_jsononly", TAG_SPEC)
            check("eval_task_jsononly_tier_code", r3["tier"] == "code")
        finally:
            ge.BOARDS = saved


# ---- cross-family review verdict must be ASSERTED (t_5400cebd defect 1) -----
# Measured 2026-09-24 on tollgate-module-basic-go:t_b7e4d2c0: the card evaluated
# cold_cross_family_review=passed while the only match for RE_APPROVE was an
# honest REFUSAL ("So there is no `APPROVED` and no `CHANGES-REQUESTED` from the
# reviewer, and none is asserted here.") plus a `reviewer_model: glm-5.3` line.
# Fixtures: (a) plain assertion still credits, (b) negated mention does not,
# (c) fenced quotation of another card does not, (d) CHANGES-REQUESTED only does
# not. (b) and (c) FAIL against the pre-fix engine — that is the point.
CF_REVIEW_HEAD = ("tests passed\n"
                  "ci_evidence repo=o/r head=abc1234def\n"
                  "pushed\n"
                  "reviewer_model: glm-5.3\n")

CF_APPROVED_ASSERTED = [
    "REVIEW_VERDICT: APPROVED\n",
    "verdict: APPROVED\n",
    "APPROVED\n",
    "APPROVED — no blocking findings\n",
    "REVIEW_VERDICT: APPROVED (glm-5.3, family zhipu != author deepseek)\n",
]

CF_APPROVED_QUOTED_OR_NEGATED = [
    # the exact refusal measured on t_b7e4d2c0
    "So there is no `APPROVED` and no `CHANGES-REQUESTED` from the reviewer, "
    "and none is asserted here.\n",
    "no APPROVED\n",
    "There is no APPROVED verdict from the reviewer.\n",
    "the reviewer has not APPROVED this head\n",
    "reviewer did not APPROVED\n",
    "isn't an APPROVED review\n",
    "never APPROVED\n",
    "without an APPROVED verdict\n",
    "none APPROVED\n",
    # participle forms: prose ABOUT a verdict is not a verdict. Found by
    # dogfooding this card's own completion text — the phrase this card's title
    # uses, "credits a NEGATED `APPROVED`", credited the gate on the engine
    # before these forms were rejected (the title is prose about the hole).
    "DEFECT 1 — negated/quoted APPROVED can no longer credit the gate\n",
    "a NEGATED `APPROVED` credits the gate\n",
    "quoted `APPROVED` from another card is not this card's verdict\n",
    "declined APPROVED\n",
    "a fenced APPROVED line is a quotation, not a verdict\n",
    "APPROVED is not asserted here\n",
]


def test_cross_family_review_requires_asserted_verdict():
    author = "deepseek-flash"  # family deepseek; glm-5.3 is zhipu
    # (a) genuine assertions keep their credit
    for i, tail in enumerate(CF_APPROVED_ASSERTED):
        r = ge.evaluate("code", CF_REVIEW_HEAD + tail, author, GATES,
                        ci_result=CI_OK, live_drift=[])
        check(f"cf_approved_asserted_{i}_credited",
              "cold_cross_family_review" in r["passed"])
    # (b)+(c) negated / quoted mentions must NOT credit
    for i, tail in enumerate(CF_APPROVED_QUOTED_OR_NEGATED):
        r = ge.evaluate("code", CF_REVIEW_HEAD + tail, author, GATES,
                        ci_result=CI_OK, live_drift=[])
        check(f"cf_quoted_or_negated_{i}_not_credited",
              "cold_cross_family_review" in r["missing"])
    # (c) a fenced quotation of another card's verdict is not this card's verdict
    fenced = CF_REVIEW_HEAD + ("Quoting the sibling card's review verbatim:\n"
                               "```\n"
                               "REVIEW_VERDICT: APPROVED\n"
                               "reviewer_model: glm-5.3\n"
                               "```\n"
                               "No verdict was issued for this head.\n")
    r = ge.evaluate("code", fenced, author, GATES, ci_result=CI_OK, live_drift=[])
    check("cf_fenced_quote_not_credited",
          "cold_cross_family_review" in r["missing"])
    # (d) CHANGES-REQUESTED only
    r = ge.evaluate("code", CF_REVIEW_HEAD + "REVIEW_VERDICT: CHANGES-REQUESTED\n",
                    author, GATES, ci_result=CI_OK, live_drift=[])
    check("cf_changes_requested_not_credited",
          "cold_cross_family_review" in r["missing"])
    # cross-family bookkeeping is unchanged by the strictness
    r = ge.evaluate("code", CF_REVIEW_HEAD + "REVIEW_VERDICT: APPROVED\n", author,
                    GATES, ci_result=CI_OK, live_drift=[])
    check("cf_cross_family_still_true", r["cross_family"] is True)


if __name__ == "__main__":
    test_family()
    test_classify()
    test_classify_recon_tier()
    test_classify_unknown_tier_fails_safe()
    test_evaluate_recon_advisory()
    test_evaluate_code_blocks_when_missing()
    test_evaluate_code_passes_with_cross_family_and_ci()
    test_evaluate_ci_not_green_blocks()
    test_evaluate_ci_absent_line_blocks()
    test_evaluate_ci_grandfather_lever()
    test_evaluate_same_family_review_rejected()
    test_evaluate_docs_advisory()
    test_parse_ci_evidence()
    test_spec_floor_and_fail_closed()
    test_run_ci_evidence_exit_map()
    test_enforce_since_ts()
    test_to_epoch()
    test_secrets_clean_gate()
    test_pr_branch_naming_gate()
    test_pr_branch_quoted_refusal_not_credited()
    test_pr_branch_bare_assertion_credited()
    test_pr_branch_round5_findings()
    test_pr_branch_round6_findings()
    test_pr_branch_round6b_findings()
    test_pr_branch_exempt_assertions_credited()
    test_pr_branch_exemptions_match_the_guard()
    test_pr_branch_lead_guards_still_rejected()
    test_scan_secrets_keyword_hex_rule()
    test_task_waiver_bypasses_gates()
    test_no_live_drift_gate()
    test_playbook_check_gate()
    test_board_tags_quoted_source_cannot_mistier()
    test_tag_extraction_gloss_and_fences()
    test_evaluate_task_quoted_source_tier()
    test_cross_family_review_requires_asserted_verdict()
    print(f"\n{PASS} checks passed")
