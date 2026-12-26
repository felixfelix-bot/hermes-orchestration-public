#!/usr/bin/env python3
"""E2E: gate_tick blocks a code task without CI evidence, passes one with it (D-132)."""
from __future__ import annotations

import os
import sqlite3
import stat
import sys
import tempfile
import time
from pathlib import Path

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


SCHEMA = """
create table tasks (id text primary key, title text, body text, assignee text,
                    result text, status text, completed_at integer, created_at integer);
create table task_comments (task_id text, author text, body text, created_at integer);
"""

SPEC = {"version": 1, "default_tier": "code",
        "tiers": {"code": {"enforce": "block", "coverage_threshold": 80,
                           "require": ["tests_green", "ci_evidence",
                                       "cold_cross_family_review",
                                       "pushed_or_consolidated"],
                           "review": {"required": True, "cross_family": True},
                           "ci_evidence": {"timeout": 20}},
                  "docs": {"enforce": "advisory", "require": ["pushed_or_consolidated"]}},
        "tag_tiers": {"docs": "docs"},
        "families": {"glm": "zhipu", "kimi": "moonshot", "deepseek": "deepseek"}}


def make_tool(tmp: Path, rc: int) -> str:
    marker = tmp / "tool_calls.log"
    p = tmp / "ngit_ci_evidence.py"
    p.write_text("#!/usr/bin/env python3\n"
                 "import sys\n"
                 f"open({str(marker)!r}, 'a').write('call\\n')\n"
                 "sys.stdout.write('[]')\n"
                 f"sys.exit({rc})\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def main():
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        (home / "bot").mkdir(parents=True)
        (home / "bot" / "gates.json").write_text(__import__("json").dumps(SPEC))
        prof = home / "profiles" / "worker-base"
        prof.mkdir(parents=True)
        (prof / "config.yaml").write_text("model:\n  default: glm-5.2\n")
        board = home / "kanban" / "boards" / "b1"
        board.mkdir(parents=True)
        db = board / "kanban.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(SCHEMA)
        now = int(time.time())
        # NOTE: the `secret-scan: clean` attestation is required by
        # MANDATORY_CODE_GATES (D-128 §19.2 / _apply_floor). Without it this
        # E2E failed at check "good_not_blocked" on unmodified HEAD — a stale
        # fixture, repaired here so the gate_tick E2E actually runs.
        good = ("pytest: 3 passed\n"
                "ci_evidence repo=o/r head=abc1234def ref=refs/heads/main\n"
                "FULL_REVIEW: /tmp/review-t_good.md\n"
                "reviewer_model: kimi-k3\nAPPROVED\npushed to origin/main\n"
                "secret-scan: clean (gitleaks 8.21.2)\n"
                "consolidated: merged abc1234def\n")
        conn.execute("insert into tasks values (?,?,?,?,?,?,?,?)",
                     ("t_good", "good", good, "worker-base", good, "done", now, now - 100000))
        conn.execute("insert into tasks values (?,?,?,?,?,?,?,?)",
                     ("t_bad", "bad", "no evidence at all", "worker-base",
                      "no evidence at all", "done", now, now - 100000))
        conn.execute("insert into tasks values (?,?,?,?,?,?,?,?)",
                     ("t_old", "old", "no evidence at all", "worker-base",
                      "no evidence at all", "done", now - 2000, now - 2000))
        # D-137: a read-only card whose result QUOTES Go source containing a
        # `Tags:` field must still tier as docs from its own declaration (the
        # unanchored first-match regex used to capture "nostr" -> tier=code ->
        # hard block -> re-dispatch loop; balloon/t_1359baab, 2026-09-18).
        quoted_go = ("\tsessionEvent := &nostr.Event{\n"
                     "\t\tKind:      1022,\n"
                     "\t\tTags: nostr.Tags{\n"
                     "\t\t\t{\"p\", customerPubkey},\n"
                     "\t\t},\n"
                     "\t}\n")
        recon = ("GO-SIDE SWEEP (READ-ONLY RECON)\n"
                 "Quoted verbatim from src/merchant/merchant.go:\n"
                 + quoted_go + "\ntags: docs\n")
        conn.execute("insert into tasks values (?,?,?,?,?,?,?,?)",
                     ("t_quote_recon", "recon", recon, "worker-base", recon,
                      "done", now, now - 100000))
        # ... and quoted source ALONE must not fabricate a tier: default code.
        conn.execute("insert into tasks values (?,?,?,?,?,?,?,?)",
                     ("t_quote_only", "quote only", quoted_go, "worker-base",
                      quoted_go, "done", now, now - 100000))
        # F2 (review round 1): a FENCED quotation of another card's declaration
        # is still a quotation -> default code, not docs.
        fenced = "the parent result said:\n```\ntags: docs\n```\n"
        conn.execute("insert into tasks values (?,?,?,?,?,?,?,?)",
                     ("t_fenced_only", "fenced only", fenced, "worker-base",
                      fenced, "done", now, now - 100000))
        conn.commit()
        conn.close()
        # a non-kanban db must be skipped, not crash the tick
        bad_board = home / "kanban" / "boards" / "b_notkanban"
        bad_board.mkdir(parents=True)
        sqlite3.connect(str(bad_board / "kanban.db")).close()

        os.environ["HERMES_HOME"] = str(home)
        os.environ["NGIT_CI_EVIDENCE_BIN"] = make_tool(home, 0)
        os.environ["GATES_ENFORCE_SINCE_TS"] = str(now - 1000)
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "governance"))
        import gate_engine as ge  # noqa: E402
        import gate_tick as gt  # noqa: E402

        gates = ge.load_gates()
        check("spec_has_ci", "ci_evidence" in gates["tiers"]["code"]["require"])
        changes = gt.tick([], 1440, gates)
        by_id = {c.get("id"): c for c in changes}
        check("bad_blocked", by_id.get("t_bad", {}).get("verdict") == "block")
        check("bad_missing_ci", "ci_evidence" in by_id.get("t_bad", {}).get("missing", []))
        check("good_not_blocked", by_id.get("t_good", {}).get("verdict") != "block")
        check("quote_recon_tier_docs", by_id.get("t_quote_recon", {}).get("tier") == "docs")
        check("quote_recon_not_blocked",
              by_id.get("t_quote_recon", {}).get("verdict") != "block")
        check("quote_only_tier_code", by_id.get("t_quote_only", {}).get("tier") == "code")
        check("quote_only_blocked", by_id.get("t_quote_only", {}).get("verdict") == "block")
        check("fenced_only_tier_code", by_id.get("t_fenced_only", {}).get("tier") == "code")
        check("fenced_only_blocked", by_id.get("t_fenced_only", {}).get("verdict") == "block")

        conn = sqlite3.connect(str(db))
        st = dict(conn.execute("select id,status from tasks").fetchall())
        bodies = [r[0] for r in conn.execute(
            "select body from task_comments where task_id='t_bad'").fetchall()]
        conn.close()
        check("bad_status_blocked", st.get("t_bad") == "blocked")
        check("old_status_done", st.get("t_old") == "done")
        check("quote_recon_status_done", st.get("t_quote_recon") == "done")
        check("quote_only_status_blocked", st.get("t_quote_only") == "blocked")
        check("fenced_only_status_blocked", st.get("t_fenced_only") == "blocked")
        check("old_grandfathered",
              json_state().get("b1:t_old", {}).get("verdict") == "grandfathered")
        check("bad_comment", any("BLOCKED" in b and "ci_evidence" in b for b in bodies))

        marker = home / "tool_calls.log"
        check("tool_invoked", marker.exists() and marker.read_text().count("call") >= 1)

        # Simulate the head changing -> the pass is re-evaluated (not stale).
        conn = sqlite3.connect(str(db))
        newgood = good.replace("abc1234def", "9999999abc")
        conn.execute("update tasks set result=?, body=? where id='t_good'", (newgood, newgood))
        conn.commit(); conn.close()
        changes2 = gt.tick([], 1440, gates)
        check("head_change_no_crash", isinstance(changes2, list))
        check("head_change_state_head",
              json_state().get("b1:t_good", {}).get("head") == "9999999abc")

    print(f"\n{PASS} checks passed")


def test_gate_tick_e2e():
    """pytest entry point for the script-style E2E above.

    PR #287 round-3 minor: this module already had ``main()`` + an
    ``if __name__ == "__main__"`` guard, so it ran as a SCRIPT -- but it defined
    no ``test_*`` function, so ``pytest`` collected **0** tests from it and the
    "suite" only ever exercised ``test_gate_engine.py``. This wrapper runs the
    script in a FRESH interpreter (a subprocess, not an in-process ``main()``
    call): ``gate_engine`` freezes ``HERMES``/``BOARDS``/``GATES`` at import, so
    in a shared pytest process a sibling test's earlier import would leave the
    E2E pointed at the real fleet instead of its temp fixture.
    """
    import subprocess
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve())],
        capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "checks passed" in proc.stdout, proc.stdout + proc.stderr


def json_state() -> dict:
    import os
    from pathlib import Path
    import json
    return json.loads((Path(os.environ["HERMES_HOME"]) / "bot" / "gate_tick_state.json")
                      .read_text())


if __name__ == "__main__":
    main()
