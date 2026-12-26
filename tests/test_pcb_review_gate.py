#!/usr/bin/env python3
"""Truth table for the Gate 2.10 board gates: `pcb_review` + `pcb_consult`.

references/pcb-review-gates.md (Gate 2.10) was advisory prose. These tests pin
the engine-enforced half: a card that DECLARES a board tag on its first `tags:`
line cannot complete without a post-completion reviewer verdict carrying real
counts, and every refusal fails CLOSED with the specific item named.

The properties under test, in the order the acceptance criteria state them:

  * the trigger is the card's own `tags:` line — prose about a board is not a
    board card, and an untagged card is untouched (the gate is N/A);
  * `artifact` must exist and carry >=100 bytes;
  * `drc`/`erc` are integers, and `0` is a VALUE, not a placeholder;
  * `netlist_parity` is `ok` or `diff:<n>`;
  * `reviewer_model` is a concrete served id whose FAMILY differs from the
    author's — `tier/*` is an alias, not an id, and an id the spec's families
    map cannot name is rejected, never given a fabricated family;
  * evidence is read ONLY from comments timestamped after `completed_at`
    (round-2 review R2-3: the RESULT has no timestamp of its own, so it can
    never prove it was written post-completion) — and a card with no
    completion timestamp has no qualifying surface at all;
  * no router target is hardcoded or asserted anywhere.
"""
from __future__ import annotations

import ast
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "governance"))
import gate_engine as ge  # type: ignore

GATES = ge.load_gates()
# The REPO TEMPLATE is asserted against, not the ambient spec: it is the artifact
# this change lands, and it is the one that must carry the new require entries.
TEMPLATE = ge.load_gates(ge.REPO_GATES)

CI_OK = {"verdict": "green", "exit": 0,
         "workflows": [{"workflow": "ci.yml", "conclusion": "success"}]}

BOARD = "pcb-gate-2.10"
TID = "t_pcb_e2e"
AUTHOR_MODEL = "deepseek/deepseek-v4-flash"      # family: deepseek
AUTHOR_PROFILE = "worker-pcb"
REVIEWER_MODEL = "kimi-k2.7-code"                # family: moonshot (cross-family)


# ── fixtures ─────────────────────────────────────────────────────────────────


def _artifact(tmp_path, name="verdict.md", size=512):
    p = tmp_path / name
    p.write_text("# board verdict\n" + "x" * max(0, size - 16))
    assert p.stat().st_size >= 100
    return str(p)


def _review_line(artifact, *, verdict="APPROVED", model=REVIEWER_MODEL,
                 profile="pcb-reviewer", drc="0", erc="0", parity="ok"):
    return (f"pcb_review: verdict={verdict} reviewer_model={model} "
            f"reviewer_profile={profile} artifact={artifact} "
            f"drc={drc} erc={erc} netlist_parity={parity}")


def _consult_line(artifact, *, verdict="APPROVED", model=REVIEWER_MODEL,
                  profile="pcb-consultant"):
    return (f"pcb_consult: verdict={verdict} reviewer_model={model} "
            f"reviewer_profile={profile} artifact={artifact}")


def _evidence(artifact, **kw):
    review_kw = {k: v for k, v in kw.items()
                 if k in ("verdict", "model", "drc", "erc", "parity")}
    consult_kw = {k: v for k, v in kw.items() if k in ("verdict", "model")}
    return (_review_line(artifact, **review_kw) + "\n"
            + _consult_line(artifact, **consult_kw) + "\n")


def _eval(text, *, author_model=AUTHOR_MODEL, author_profile=AUTHOR_PROFILE,
          pcb_declared=True, pcb_text=None, board="", task_id=""):
    """A code-tier card with every OTHER gate satisfied, so the verdict turns
    only on the Gate 2.10 predicates."""
    return ge.evaluate(
        "code", text, author_model, TEMPLATE,
        ci_result=CI_OK, secrets_hits=[], review_artifact=True,
        review_published=True, consolidated=True, review_benchmark_floor=True,
        pr_branch=True, live_drift=[], playbook_check=True, delivery_text="",
        visual_declared=False, visual_text="",
        pcb_declared=pcb_declared,
        pcb_text=text if pcb_text is None else pcb_text,
        author_profile=author_profile, board=board, task_id=task_id,
    )


def _board(tmp_path, *, body, result, pre=(), post=(), completed_at=None,
           created_at=None):
    """A minimal board DB: one `done` card, with comments that are explicit
    about which side of `completed_at` they sit on."""
    d = tmp_path / BOARD
    d.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(d / "kanban.db")
    c.execute(
        "create table tasks (id text primary key, title text, body text,"
        " assignee text, status text, priority integer, result text,"
        " completed_at integer, created_at integer)"
    )
    c.execute(
        "create table task_comments (id integer primary key autoincrement,"
        " task_id text, author text, body text, created_at integer)"
    )
    now = int(time.time())
    done = completed_at if completed_at is not None else now - 60
    # created_at must stay RECENT even when completed_at is absent (0): the
    # grandfather cutoff compares against completed_at OR created_at, and a
    # negative epoch would exempt the card from every gate for the wrong
    # reason.
    if created_at is None:
        created_at = done - 3600 if done else now - 3600
    c.execute(
        "insert into tasks values (?,?,?,?,?,?,?,?,?)",
        (TID, "Route the board", body, AUTHOR_PROFILE, "done", 0, result,
         done, done - 3600),
    )
    rows = [(TID, "manager", b, done - 600 - i) for i, b in enumerate(pre)]
    rows += [(TID, AUTHOR_PROFILE, b, done + 30 + i) for i, b in enumerate(post)]
    c.executemany(
        "insert into task_comments (task_id, author, body, created_at)"
        " values (?,?,?,?)", rows)
    c.commit()
    c.close()
    return BOARD, TID


def _evaluate_task(tmp_path, monkeypatch, **kw):
    monkeypatch.setattr(ge, "BOARDS", tmp_path)
    # The author family decides the cross-family rule; a synthetic assignee has
    # no profile config on disk, so pin the resolved default model explicitly.
    monkeypatch.setattr(ge, "profile_model", lambda _p: AUTHOR_MODEL)
    monkeypatch.delenv("GATES_ENFORCE_SINCE_TS", raising=False)
    board, tid = _board(tmp_path, **kw)
    return ge.evaluate_task(board, tid, TEMPLATE)


# ── the trigger ──────────────────────────────────────────────────────────────


def test_untagged_card_is_not_triggered(tmp_path):
    text = ("pytest: 42 passed\n"
            "ci_evidence repo=o/r head=abc1234 ref=refs/heads/pr/x\n"
            "reviewer_model: worker-reviewer-ds\nVERDICT: APPROVED\n"
            "pushed to origin/pr/x\n")
    r = _eval(text, pcb_declared=False)
    assert "pcb_review" not in r["missing"], "untriggered gate must not be missing"
    assert "pcb_review" not in r["passed"], "untriggered gate must not be silently passed"
    assert "pcb_consult" not in r["missing"] and "pcb_consult" not in r["passed"]


def test_every_board_tag_triggers():
    for tag in ("pcb", "PCBs", "schematic", "board", "boards", "kicad",
                "layout", "fab", "gerber", "gerbers"):
        assert ge.pcb_tagged(f"tags: {tag}\n"), tag
        assert ge.pcb_tagged(f"tags: docs/{tag}\n"), tag


def test_board_tag_mixed_with_tier_tags_triggers():
    assert ge.pcb_tagged("tags: pcb/fab -- board bring-up\n")


def test_prose_about_a_board_does_not_trigger():
    for text in (
        "This change updates the board layout file.",
        "We routed the pcb and wrote a gerber.",
        "tags: docs -- describes the schematic\n",      # annotation, not a tag
    ):
        assert not ge.pcb_tagged(text), text


def test_annotated_tags_line_does_not_trigger():
    """Review F1: an annotated tags line is prose after the boundary, not tags.

    `Board:`/`DECISION:` are annotation labels. TAG_TRIM would strip the colon
    and manufacture the tag `board`; the declaration must END there instead.
    The first line is the live shape (e80-bench:t_aaef19d4) that wedged a
    code-tier card end-to-end before the fix.
    """
    for text in (
        "tags: no-code | DECISION: option (a) merge-forward. Board: created"
        " t_f178b54c (2026-10-02), supersedes t_f178b54b\n",
        "tags: code | DECISION: option (a). Board: created t_x\n",
        "tags: code | layout: grid\n",
        "tags: docs/light -- read-only survey\n",
    ):
        assert not ge.pcb_tagged(text), text


def test_a_real_board_tag_after_a_tier_word_still_triggers():
    """The bound must not stop a board word that follows a genuine tag word."""
    for text in ("tags: code | pcb\n", "tags: code, pcb, fab\n",
                 "tags: docs/pcb\n", "tags: pcb/fab -- board bring-up\n"):
        assert ge.pcb_tagged(text), text


def test_board_tag_behind_an_unknown_tag_triggers():
    """Round-2 review R2-1: a comma (or `/`, `|`, `;`) is a LIST separator,
    not prose. The FIRST word of every slot is a declared tag even when the
    spec does not know it — the round-1 closed-vocabulary stop read
    `tags: test, pcb` as prose and silently skipped BOTH gates (fail-open)."""
    for text in ("tags: test, pcb\n",
                 "tags: hardware, pcb\n",
                 "tags: rtl, gerber\n",
                 "tags: infra | kicad\n",
                 "tags: bench; fab\n"):
        assert ge.pcb_tagged(text), text


def test_the_relaxation_is_still_bounded():
    """R2-1's fix must not reopen F1: within a slot, prose after the first
    word still ends the slot, and an annotation label still ends the line."""
    for text in ("tags: test the board notes\n",       # `board` behind prose
                 "tags: experiment | Board: created t_x\n",
                 "tags: no-code | DECISION: option (a) merge-forward."
                 " Board: created t_f178b54c\n"):
        assert not ge.pcb_tagged(text), text


def test_unknown_tag_before_board_tag_gates_end_to_end(tmp_path, monkeypatch):
    """The R2-1 hole through the production path: a card whose first tag is
    unknown to the spec still declares the board and, without evidence, is
    blocked by BOTH gates — not silently skipped."""
    board, tid = _board(tmp_path, body="tags: hardware, pcb\n",
                        result="Done.\n" + GREEN)
    monkeypatch.setattr(ge, "BOARDS", tmp_path)
    monkeypatch.setattr(ge, "profile_model", lambda _p: AUTHOR_MODEL)
    monkeypatch.delenv("GATES_ENFORCE_SINCE_TS", raising=False)
    r = ge.evaluate_task(board, tid, TEMPLATE)
    assert r["pcb_declared"] is True
    assert "pcb_review" in r["missing"] and "pcb_consult" in r["missing"]
    assert r["pcb_detail"]["pcb_review"] == "pcb_review_line_missing"


def test_quoted_tag_line_does_not_trigger():
    """A card that QUOTES a board tag line (or the skill's example) is not a
    board card — the same fence rule tag_tokens applies."""
    assert not ge.pcb_tagged("```\ntags: pcb\n```\n")


def test_requirement_is_wired_into_the_repo_template():
    require = TEMPLATE["tiers"]["code"]["require"]
    assert "pcb_review" in require and "pcb_consult" in require
    assert TEMPLATE["tiers"]["code"]["enforce"] == "block"


# ── fail closed, naming the item ─────────────────────────────────────────────


def test_tagged_card_without_lines_fails_closed():
    r = _eval("pytest: 42 passed\npushed to origin/pr/x", pcb_declared=True)
    assert r["verdict"] == "block"
    assert "pcb_review" in r["missing"] and "pcb_consult" in r["missing"]
    assert r["pcb_detail"]["pcb_review"] == "pcb_review_line_missing"
    assert r["pcb_detail"]["pcb_consult"] == "pcb_consult_line_missing"


GREEN = ("pytest: 42 passed\n"
         "ci_evidence repo=o/r head=abc1234 ref=refs/heads/pr/x\n"
         "secret-scan: clean (gitleaks 8.21.2)\n"
         "pushed to origin/pr/x\n")


def test_valid_evidence_passes(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art) + GREEN)
    assert "pcb_review" in r["passed"] and "pcb_consult" in r["passed"]
    assert r["verdict"] == "pass", r["missing"]


def test_drc_and_erc_zero_are_values_not_placeholders(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art, drc="0", erc="0"))
    assert "pcb_review" in r["passed"]


def test_drc_placeholder_and_non_integers_are_rejected(tmp_path):
    art = _artifact(tmp_path)
    for bad in ("<int>", "n/a", "-1", "3.0", "five", ""):
        r = _eval(_evidence(art, drc=bad))
        assert "pcb_review" in r["missing"], bad
        assert r["pcb_detail"]["pcb_review"] in (
            "drc_not_an_integer", "drc_missing"), r["pcb_detail"]


def test_erc_placeholder_is_rejected(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art, erc="<n>"))
    assert r["pcb_detail"]["pcb_review"] == "erc_not_an_integer"


def test_netlist_parity_must_be_ok_or_diff_n(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art))
    assert "pcb_review" in r["passed"]
    for bad in ("parity-ok", "diff:", "diff:two", "unknown"):
        r = _eval(_evidence(art, parity=bad))
        assert "pcb_review" in r["missing"], bad
        assert r["pcb_detail"]["pcb_review"] == "netlist_parity_not_ok_or_diff_n"


def test_netlist_parity_diff_count_is_accepted(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art, parity="diff:3"))
    assert "pcb_review" in r["passed"]


# ── the artifact rule: exists and >=100 bytes ────────────────────────────────


def test_missing_artifact_is_rejected():
    r = _eval(_evidence("/nonexistent/path/verdict.md"))
    assert "pcb_review" in r["missing"]
    assert r["pcb_detail"]["pcb_review"] == "artifact_not_found"


def test_small_artifact_is_rejected(tmp_path):
    small = tmp_path / "tiny.md"
    small.write_text("no")
    r = _eval(_evidence(str(small)))
    assert "pcb_review" in r["missing"]
    assert r["pcb_detail"]["pcb_review"] == "artifact_too_small"


def test_boundary_artifact_of_exactly_100_bytes_passes(tmp_path):
    exact = tmp_path / "exact.md"
    exact.write_bytes(b"y" * 100)
    r = _eval(_evidence(str(exact)))
    assert "pcb_review" in r["passed"]


def test_placeholder_artifact_is_rejected():
    r = _eval(_evidence("<path>"))
    assert r["pcb_detail"]["pcb_review"] == "artifact_placeholder"


def test_url_artifact_needs_a_local_copy(tmp_path):
    """A URL alone cannot prove a size and the gate makes no network call, so
    it is credited only when a local copy >=100 bytes resolves."""
    url = "https://github.com/example-user/balloon-fresh/pull/17#issuecomment-1"
    r = _eval(_evidence(url))
    assert r["pcb_detail"]["pcb_review"] == "artifact_url_unverified"
    att = tmp_path / BOARD / "attachments" / TID
    att.mkdir(parents=True)
    (att / "verdict.md").write_text("# verdict\n" + "z" * 200)
    r2 = _eval(_evidence(url.replace("#issuecomment-1", "")))
    # the URL leaf is the PR number, not a file, so it stays unverified: the
    # rule is deliberately literal, never "some attachment existed".
    assert "pcb_review" in r2["missing"]


def test_url_artifact_with_local_copy_of_the_leaf_passes(tmp_path, monkeypatch):
    att = tmp_path / BOARD / "attachments" / TID
    att.mkdir(parents=True)
    (att / "verdict.md").write_text("# verdict\n" + "z" * 200)
    monkeypatch.setattr(ge, "BOARDS", tmp_path)
    r = _eval(_evidence("https://blossom.primal.net/verdict.md"),
              board=BOARD, task_id=TID)
    assert "pcb_review" in r["passed"], r["pcb_detail"]


def test_placeholder_host_is_rejected():
    r = _eval(_evidence("https://a.png/verdict.md"))
    assert r["pcb_detail"]["pcb_review"] == "artifact_url_placeholder_host"


# ── the reviewer identity ────────────────────────────────────────────────────


def test_same_family_reviewer_is_rejected(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art, model="deepseek/deepseek-v4-pro"))
    assert "pcb_review" in r["missing"]
    assert r["pcb_detail"]["pcb_review"] == "reviewer_model_same_family"


# ── the author's family: a tier PIN is an alias, not a family (review F2) ─────

TIER_AUTHOR = "tier/spatial-worker"          # what worker-pcb / worker-layout pin


def test_tier_pinned_author_resolves_to_a_real_pool():
    """The board-author profiles pin `tier/<name>`; the pool must come from the
    version-controlled registry, and every member must resolve to a real family
    (`family("tier/spatial-worker")` fabricated `tier/spatial` before the fix)."""
    cands = ge.tier_candidates(TIER_AUTHOR)
    assert cands, "the board-author tier must resolve from the repo registry"
    fams, why = ge._pcb_author_families(TIER_AUTHOR, TEMPLATE)
    assert why == "", why
    assert fams and "unknown" not in fams
    assert not any(f.startswith("tier/") for f in fams), fams
    assert ge.tier_candidates("tier/does-not-exist") == []
    assert ge.tier_candidates("glm-5.3") == []          # concrete ids never resolve


def test_tier_pinned_author_same_family_reviewer_is_rejected(tmp_path):
    """A reviewer whose family is ANY member of the author's pool is refused —
    the served member is unknown to the gate, so the rule must hold for all."""
    art = _artifact(tmp_path)
    for model in ("glm-5.3", "gpt-6-astra"):            # zhipu / openai members
        r = _eval(_evidence(art, model=model), author_model=TIER_AUTHOR)
        assert "pcb_review" in r["missing"], model
        assert r["pcb_detail"]["pcb_review"] == "reviewer_model_same_family", (
            model, r["pcb_detail"])


def test_tier_pinned_author_cross_family_reviewer_passes(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art, model="kimi-k2.7-code"), author_model=TIER_AUTHOR)
    assert "pcb_review" in r["passed"], r["pcb_detail"]
    assert "pcb_consult" in r["passed"], r["pcb_detail"]


def test_unresolvable_author_tier_fails_closed_named(tmp_path, monkeypatch):
    """An alias the registry cannot resolve fails CLOSED with a NAMED reason —
    never a silent pass against a fabricated family."""
    art = _artifact(tmp_path)
    monkeypatch.setattr(ge, "tier_candidates", lambda _a: [])
    r = _eval(_evidence(art), author_model=TIER_AUTHOR)
    assert "pcb_review" in r["missing"] and "pcb_consult" in r["missing"]
    assert r["pcb_detail"]["pcb_review"] == "author_family_unresolved"


def test_db_card_authored_by_a_tier_pinned_profile_enforces_the_family(
        tmp_path, monkeypatch):
    """End-to-end: the live shape is a board card whose assignee pins a tier.
    The evidence sits in a post-completion comment (R2-3: the result is no
    longer a pcb evidence surface)."""
    art = _artifact(tmp_path)
    monkeypatch.setattr(ge, "BOARDS", tmp_path)
    monkeypatch.setattr(ge, "profile_model", lambda _p: TIER_AUTHOR)
    monkeypatch.delenv("GATES_ENFORCE_SINCE_TS", raising=False)
    board, tid = _board(tmp_path, body="tags: pcb\n",
                        result="Board routed.\n",
                        post=[_evidence(art, model="glm-5.3")])
    r = ge.evaluate_task(board, tid, TEMPLATE)
    assert r["pcb_declared"] is True
    assert r["pcb_detail"]["pcb_review"] == "reviewer_model_same_family"


def test_annotated_gloss_on_a_code_card_does_not_block(tmp_path, monkeypatch):
    """The F1 wedge end-to-end: an unrelated code card whose tags-line gloss
    names a board must stay ungated (it was blocked permanently before)."""
    board, tid = _board(
        tmp_path, body="", result=(
            "tags: code | DECISION: option (a) merge-forward. Board: created"
            " t_f178b54c (2026-10-02), supersedes t_f178b54b\n"
            "pushed to origin/pr/x\n"))
    monkeypatch.setattr(ge, "BOARDS", tmp_path)
    monkeypatch.setattr(ge, "profile_model", lambda _p: AUTHOR_MODEL)
    monkeypatch.delenv("GATES_ENFORCE_SINCE_TS", raising=False)
    r = ge.evaluate_task(board, tid, TEMPLATE)
    assert r["pcb_declared"] is False, r.get("pcb_detail")
    assert "pcb_review" not in r["missing"] and "pcb_review" not in r["passed"]


def test_verdict_reports_the_resolved_pool_not_a_fabricated_family(tmp_path,
                                                                   monkeypatch):
    """The verdict JSON must not carry the fabricated `tier/spatial` again: it
    reports the resolved pool, and [] when the alias cannot be resolved."""
    art = _artifact(tmp_path)
    want = sorted({ge.family(c, TEMPLATE) for c in ge.tier_candidates(TIER_AUTHOR)})
    assert want, "the board-author tier must resolve from the repo registry"
    r = _eval(_evidence(art), author_model=TIER_AUTHOR)
    assert r["pcb_author_families"] == want, r["pcb_author_families"]
    assert not any("tier/" in f for f in r["pcb_author_families"])
    r2 = _eval(_evidence(art), author_model=AUTHOR_MODEL)
    assert r2["pcb_author_families"] == ["deepseek"]
    monkeypatch.setattr(ge, "tier_candidates", lambda _a: [])
    r3 = _eval(_evidence(art), author_model=TIER_AUTHOR)
    assert r3["pcb_author_families"] == []
    assert r3["pcb_detail"]["pcb_review"] == "author_family_unresolved"


def test_tier_alias_is_rejected_as_reviewer_model(tmp_path):
    art = _artifact(tmp_path)
    for kind, detail in (("pcb_review", "pcb_review"), ("pcb_consult", "pcb_consult")):
        text = (_review_line(art, model="tier/schematic-review") if kind == "pcb_review"
                else _consult_line(art, model="tier/schematic-review"))
        r = _eval(text)
        assert kind in r["missing"]
        assert r["pcb_detail"][detail] == "reviewer_model_is_tier_alias"


def test_placeholder_reviewer_model_is_rejected(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art, model="<concrete-id>"))
    assert r["pcb_detail"]["pcb_review"] == "reviewer_model_placeholder"


def test_unrecognized_reviewer_model_is_rejected_not_fabricated(tmp_path):
    """Round-2 review R2-2: an id the spec's `families` map cannot name is NOT
    a family of its own — `family()`'s prefix fallback (`banana` -> family
    `banana`) fabricated one, so any unrecognized id sailed through as a
    "cross-family" reviewer. Strict, fail-closed, named reason instead."""
    art = _artifact(tmp_path)
    for model in ("banana", "router/auto", "totally-new-model-x"):
        r = _eval(_evidence(art, model=model))
        assert "pcb_review" in r["missing"], model
        assert r["pcb_detail"]["pcb_review"] == "reviewer_model_family_unknown", (
            model, r["pcb_detail"])
        assert "pcb_consult" in r["missing"], model


def test_unrecognized_concrete_author_model_fails_closed_named(tmp_path):
    """R2-2 on the author side: a concrete author id the families map cannot
    name must fail closed (`author_family_unknown`), not fabricate a family
    the reviewer is then merely "different" from."""
    art = _artifact(tmp_path)
    for author in ("banana", "router/auto"):
        r = _eval(_evidence(art), author_model=author)
        assert "pcb_review" in r["missing"], author
        assert r["pcb_detail"]["pcb_review"] == "author_family_unknown", (
            author, r["pcb_detail"])


def test_unknown_tier_candidate_fails_closed_named(tmp_path, monkeypatch):
    """R2-2 on the pool side: a registry pool member the families map cannot
    name fails closed (`author_family_unresolved`), never silently skipped."""
    art = _artifact(tmp_path)
    monkeypatch.setattr(ge, "tier_candidates", lambda _a: ["banana", "glm-5.3"])
    r = _eval(_evidence(art), author_model=TIER_AUTHOR)
    assert "pcb_review" in r["missing"]
    assert r["pcb_detail"]["pcb_review"] == "author_family_unresolved"


def test_wrong_reviewer_profile_is_rejected(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_review_line(art, profile="pcb-consultant") + "\n" + _consult_line(art))
    assert r["pcb_detail"]["pcb_review"] == "reviewer_profile_not_pcb-reviewer"
    r2 = _eval(_review_line(art) + "\n" + _consult_line(art, profile="pcb-reviewer"))
    assert r2["pcb_detail"]["pcb_consult"] == "reviewer_profile_not_pcb-consultant"


def test_the_author_cannot_be_the_reviewer(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art), author_profile="pcb-reviewer")
    assert r["pcb_detail"]["pcb_review"] == "reviewer_profile_is_author"


def test_no_router_target_is_hardcoded():
    """Gate 2.10 must not assert Astra (or any tier) routing: the served id is
    recorded, never predicted.

    The scan is scoped to the pcb_* DEFINITIONS, not the whole file: sibling
    gate t_5a891d2f (`visual_consult`) legitimately names the visual consultant
    tier in its own code and comments, so a whole-file scan would fail on the
    merge for the wrong reason (found by the #349 merge check). All Gate 2.10
    code lives in top-level objects whose name carries `pcb`.
    """
    src = Path(ge.__file__).read_text()
    chunks = []
    for node in ast.parse(src).body:
        name = getattr(node, "name", "")
        if not name and isinstance(node, ast.Assign):
            name = ",".join(getattr(t, "id", "") for t in node.targets)
        if "pcb" in str(name).lower():
            chunks.append(ast.get_source_segment(src, node) or "")
    assert len(chunks) >= 10, f"pcb predicates must be top-level defs, found {len(chunks)}"
    blob = "\n".join(chunks).lower()
    for token in ("astra", "schematic-review", "gpt-6", "gpt-5.5", "gpt-5.6"):
        assert token not in blob, f"hardcoded router target in gate_engine: {token}"


def test_consult_line_is_concrete_and_cross_family(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_review_line(art) + "\n" + _consult_line(art, model="glm-5.3"))
    assert "pcb_consult" in r["passed"]


def test_consult_missing_fields_are_named(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_review_line(art) + "\n" + f"pcb_consult: verdict=APPROVED artifact={art}")
    assert r["pcb_detail"]["pcb_consult"] == "reviewer_model_missing"


def test_invalid_verdict_is_rejected(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art, verdict="LGTM"))
    assert r["pcb_detail"]["pcb_review"] == "verdict_invalid"
    assert r["pcb_detail"]["pcb_consult"] == "verdict_invalid"


def test_changes_requested_is_a_valid_verdict(tmp_path):
    art = _artifact(tmp_path)
    r = _eval(_evidence(art, verdict="CHANGES_REQUESTED"))
    assert "pcb_review" in r["passed"] and "pcb_consult" in r["passed"]


def test_sentence_final_punctuation_is_tolerated(tmp_path):
    """A real card writes the line inside a sentence: the token, not the period,
    is the evidence. Trailing punctuation is trimmed, and a placeholder still is
    not — `<int>.` is refused just like `<int>`."""
    art = _artifact(tmp_path)
    text = (_review_line(art).rstrip() + ".\n"
            + _consult_line(art).rstrip() + ".\n")
    r = _eval(text)
    assert "pcb_review" in r["passed"], r["pcb_detail"]
    assert "pcb_consult" in r["passed"], r["pcb_detail"]
    r2 = _eval(_evidence(art, drc="<int>") + "")
    assert r2["pcb_detail"]["pcb_review"] == "drc_not_an_integer"


# ── the fail-open class: instructions inside the card never satisfy ───────────


def test_card_body_instructions_do_not_satisfy(tmp_path, monkeypatch):
    """The delivery_evidence regression: the card's own body carries the exact
    evidence lines (as instructions), the result carries nothing. Must FAIL."""
    art = _artifact(tmp_path)
    body = ("tags: pcb/fab\n\nPost exactly this line:\n" + _evidence(art))
    r = _evaluate_task(tmp_path, monkeypatch, body=body,
                       result="Done — followed the instructions.\n")
    assert "pcb_review" in r["missing"] and "pcb_consult" in r["missing"]
    assert r["pcb_declared"] is True, "the tag IS declared, so the gate applies"
    assert r["pcb_detail"]["pcb_review"] == "pcb_review_line_missing"


def test_pre_completion_comment_does_not_satisfy(tmp_path, monkeypatch):
    art = _artifact(tmp_path)
    r = _evaluate_task(tmp_path, monkeypatch, body="tags: pcb\n",
                       result="Board routed.\n", pre=[_evidence(art)])
    assert "pcb_review" in r["missing"]


def test_post_completion_comment_satisfies(tmp_path, monkeypatch):
    art = _artifact(tmp_path)
    r = _evaluate_task(tmp_path, monkeypatch, body="tags: pcb\n",
                       result="Board routed; review pending.\n",
                       post=[_evidence(art)])
    assert "pcb_review" in r["passed"] and "pcb_consult" in r["passed"]


def test_evidence_in_the_result_does_not_satisfy(tmp_path, monkeypatch):
    """Round-2 review R2-3: the RESULT has no independent timestamp, so lines
    in it can never prove they were written AFTER completion — the round-1
    code credited the result unconditionally. The evidence must come from a
    comment the DB timestamps after `completed_at`."""
    art = _artifact(tmp_path)
    r = _evaluate_task(tmp_path, monkeypatch, body="tags: gerber\n",
                       result="Done.\n" + _evidence(art))
    assert r["pcb_declared"] is True
    assert "pcb_review" in r["missing"] and "pcb_consult" in r["missing"]
    assert r["pcb_detail"]["pcb_review"] == "pcb_review_line_missing"
    # …and the same evidence in a post-completion comment does satisfy:
    r2 = _evaluate_task(tmp_path / "second", monkeypatch, body="tags: gerber\n",
                        result="Done.\n", post=[_evidence(art)])
    assert "pcb_review" in r2["passed"] and "pcb_consult" in r2["passed"]


def test_no_completion_timestamp_fails_closed(tmp_path, monkeypatch):
    """R2-3: a card with completed_at absent has NO qualifying surface — there
    is nothing to prove any line was written after completion, so both gates
    fail closed with a named reason instead of reading the result."""
    art = _artifact(tmp_path)
    r = _evaluate_task(tmp_path, monkeypatch, body="tags: pcb\n",
                       result="Done.\n" + _evidence(art),
                       completed_at=0)
    assert r["pcb_declared"] is True
    assert "pcb_review" in r["missing"] and "pcb_consult" in r["missing"]
    assert r["pcb_detail"]["pcb_review"] == "pcb_completion_timestamp_missing"


def test_prefilled_result_is_not_post_completion_evidence(tmp_path, monkeypatch):
    """R2-3's sharpest form: even a card WITH a completion timestamp must not
    be credited by lines that sit in the result — the result predates the
    completion write by construction (it is written when the run finishes)."""
    art = _artifact(tmp_path)
    r = _evaluate_task(tmp_path, monkeypatch, body="tags: pcb\n",
                       result="Done.\n" + _evidence(art))
    assert "pcb_review" in r["missing"]
    assert r["pcb_detail"]["pcb_review"] == "pcb_review_line_missing"


def test_untagged_db_card_is_not_gated(tmp_path, monkeypatch):
    art = _artifact(tmp_path)
    r = _evaluate_task(tmp_path, monkeypatch, body="Plain code card.\n",
                       result="Done.\n" + _evidence(art))
    assert r["pcb_declared"] is False
    assert "pcb_review" not in r["missing"] and "pcb_review" not in r["passed"]


if __name__ == "__main__":
    rc = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            print("SKIP", name, "(needs pytest fixtures)")
    print("run with pytest:", Path(__file__).name)
    sys.exit(rc)
