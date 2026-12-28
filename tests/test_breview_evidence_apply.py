"""breview_evidence_apply: build + (optionally) post merged-PR consolidated evidence."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import breview_evidence_apply as bea  # noqa: E402


def test_plan_only_merged():
    rows = [{"bucket": "B_review", "board": "b", "id": "t1"},
            {"bucket": "B_review", "board": "b", "id": "t2"},
            {"bucket": "A_waiver_candidate", "board": "b", "id": "t3"}]

    def ev(b, i):
        return {"t1": "see https://github.com/o/r/pull/5",
                "t2": "see https://github.com/o/r/pull/6"}[i]

    def gh(u):
        return ("MERGED", "deadbeef", "2026-01-01") if u.endswith("/5") \
            else ("OPEN", None, None)

    items = bea.plan(rows, evidence_fn=ev, gh_fn=gh)
    assert [it["id"] for it in items] == ["t1"]
    assert items[0]["comment"] == ("consolidated: pr https://github.com/o/r/pull/5 "
                                   "— MERGED deadbeef (2026-01-01)")


def test_apply_dry_and_real():
    items = [{"board": "b", "id": "t1", "url": "u", "merge_sha": "s",
              "comment": "consolidated: pr u — MERGED s"}]
    dry = bea.apply(items, apply=False)
    assert dry[0]["applied"] is False
    calls = []
    real = bea.apply(items, apply=True,
                     comment_fn=lambda b, t, c: (calls.append((b, t, c)) or (True, "ok")))
    assert calls == [("b", "t1", "consolidated: pr u — MERGED s")]
    assert real[0]["applied"] is True
