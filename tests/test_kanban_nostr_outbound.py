"""Tests for scripts/kanban/kanban_nostr_outbound.py (KANBAN_SYNC_PROTOCOL.md v1).

What this suite is protecting
=============================
The outbound half of the kanban⇄Nostr sync shipped as a one-way, human-gate-only
publisher. The upgrade has four failure modes that are silent in production and
therefore each get an explicit test here:

1. **Missed changes.** "Publish ALL board changes" means create/assign/status/
   complete must each emit exactly one event. A change detector that keys on the
   wrong watermark simply publishes nothing and looks healthy.
2. **Duplicate re-publish.** The script runs from cron. If a re-run re-announces
   already-published changes, the peer re-applies them forever. Idempotency is
   not optional.
3. **Phantom success.** `nak event` exits **0 even when every relay refuses the
   event** (verified 2026-10-23: refused port, damus 503, ngit "restricted" all
   rc=0). A publisher that trusts the exit code advances its cursor past changes
   that never landed -> permanent silent data loss. The confirmation logic is
   tested directly.
4. **Echo.** An inbound event applied locally must not be re-published. Origin
   is a tag, not the pubkey, because two fleet machines can share a key.

Tests are offline: the relay and the signer are replaced with in-process fakes,
so the suite never touches the network and never needs a real nsec.
"""
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from state.manager.scripts import kanban_nostr_outbound as ob  # noqa: E402


# ─── regression guards for the live-path defects found 2026-10-23 ────────────
#
# The 23 tests below all passed while the production path was broken, because
# every one of them replaced ``publish_event`` with a fake. These two tests
# exercise the REAL ``publish_event`` against a stub ``nak`` on PATH, which is
# the only way the confirmation logic gets covered at all.
#
#   defect A: strip_internal() removed ``_id``, so publish_event's confirmation
#             branch (``wire.get("_id") in blob``) was dead code -> a relay that
#             ACCEPTED the event was reported "unconfirmed" (seen live on damus).
#   defect B: sign_event() hashed the event while pubkey was still the "0"*64
#             placeholder, so the locally computed id never matched what nak
#             signed -> confirmation could never match even if A were fixed.

NAK_STUB = r"""#!/bin/sh
# Stub nak: emulates `nak event` output shapes measured on nak v0.18.6.
# $NAK_STUB_MODE = ok | restricted | refused | success_plus_noise
case "$NAK_STUB_MODE" in
  ok)         echo "connecting to wss://fake.relay... ok." >&2
              echo "publishing to fake.relay... success." >&2 ;;
  restricted) echo "connecting to wss://fake.relay... ok." >&2
              echo "publishing to fake.relay... failed: msg: restricted: nope" >&2 ;;
  refused)    echo "connecting to wss://fake.relay... connection refused" >&2
              echo "failed to connect to any of the given relays." >&2
              exit 3 ;;
  success_plus_noise)
              # nak can emit a FAILED line for one relay attempt and a success
              # line for another in the same process (it tries more than one
              # endpoint / retries internally). Measured live: a confirmed
              # publish logged "FAILED ...: publishing to relay.primal.net...
              # success." — the failure scanner matched a line that did not
              # describe the event's fate.
              echo "connecting to wss://fake.relay... ok." >&2
              echo "publishing to fake.relay... failed: msg: invalid: created_at too late" >&2
              echo "publishing to fake.relay... success." >&2 ;;
esac
# echo back the event nak would have produced, with the real (recomputed) id
cat >/dev/null
exit 0
"""


@pytest.fixture
def nak_stub(tmp_path, monkeypatch):
    """Put a stub `nak` on PATH and report its mode via $NAK_STUB_MODE."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    nak = bindir / "nak"
    nak.write_text(NAK_STUB)
    nak.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("NAK_STUB_MODE", "ok")
    return bindir


def test_publish_event_confirms_a_real_success(nak_stub, monkeypatch):
    """A relay that says 'success.' must be recorded as published.

    Fails on the pre-fix code: strip_internal() dropped _id, so the confirm
    branch could never fire and every accepted event looked unconfirmed.
    """
    ev = ob.build_task_event("node-f", "alpha", {"id": "t_1", "title": "x"}, 1000)
    signed = fake_sign(ev, "sk")
    res = ob.publish_event(signed, "wss://fake.relay", "sk")
    assert res.ok is True, f"accepted event reported {res.reason!r}"
    assert res.event_id == signed["id"]


def test_publish_event_flags_a_policy_rejection_as_hard(nak_stub, monkeypatch):
    """nak rc=0 with 'failed: restricted' must NOT be success, and is hard."""
    monkeypatch.setenv("NAK_STUB_MODE", "restricted")
    ev = ob.build_task_event("node-f", "alpha", {"id": "t_1", "title": "x"}, 1000)
    res = ob.publish_event(fake_sign(ev, "sk"), "wss://fake.relay", "sk")
    assert res.ok is False
    assert res.hard is True


def test_publish_event_treats_refused_connection_as_transient(nak_stub, monkeypatch):
    monkeypatch.setenv("NAK_STUB_MODE", "refused")
    ev = ob.build_task_event("node-f", "alpha", {"id": "t_1", "title": "x"}, 1000)
    with pytest.raises(ob.RelayUnreachable):
        ob.publish_event(fake_sign(ev, "sk"), "wss://fake.relay", "sk")


def test_signed_id_is_computed_over_the_real_pubkey():
    """defect B: the id must hash the FINAL pubkey, not the 0*64 placeholder.

    Otherwise the locally computed id can never equal what the relay accepted,
    and dedupe/confirmation are both built on a value that matches nothing.
    """
    ev = ob.build_task_event("node-f", "alpha", {"id": "t_1", "title": "x"}, 1000)
    signed = ob.sign_local(ev, "f" * 64)
    assert signed["pubkey"] == "f" * 64
    assert signed["id"] == ob.event_id(ob.strip_internal(signed))


def test_bytes_columns_do_not_abort_the_run(env):
    """A BLOB column must not raise TypeError and kill every board's sync.

    Real boards carry bytes in `body` (balloon/t_0f129db4,
    tollgate-module-basic-go/t_899378d5): json.dumps(bytes) raised TypeError and
    aborted the whole run, so NOTHING synced anywhere.
    """
    conn = env["conn"]
    conn.execute(
        "INSERT INTO tasks (id,title,body,status,created_by,created_at) "
        "VALUES ('t_b','bytes body',?,'todo','e2e',1000)",
        (b"## Urgency: soon\n\nCold, independent review \xe2\x80\x94 done",))
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                 "VALUES ('t_b','task.created','{}',1000)")
    conn.commit()

    res = run_outbound(env)                      # must not raise
    assert res.published == 1
    ev = env["relay"].accepted[0]
    body = json.loads(ev["content"])["body"]     # must be valid JSON text
    assert body.startswith("## Urgency: soon")
    assert "\u2014" in body                      # em-dash decoded, not mangled


def test_comment_bytes_body_is_jsonable(env):
    conn = env["conn"]
    add_task(conn, "t_1")
    conn.execute(
        "INSERT INTO task_comments (task_id,author,body,created_at) "
        "VALUES ('t_1','e2e',?,1500)", (b"bytes comment",))
    conn.commit()
    res = run_outbound(env)
    assert res.published >= 1
    bodies = [json.loads(e["content"]).get("body") for e in env["relay"].accepted]
    assert "bytes comment" in bodies


def test_exit_3_is_reachable_without_the_opt_in_flag(env):
    """protocol §8.3: exit 3 means 'no relay reachable' — it must not require
    a flag that main() never sets."""
    env["relay"].reject = {"connect"}
    add_task(env["conn"], "t_1")
    res = run_outbound(env, max_attempts=1)
    assert res.exit_code() == 3


# ─── fixtures ────────────────────────────────────────────────────────────────


def make_board_db(path: Path) -> sqlite3.Connection:
    """Minimal stand-in for a Hermes kanban.db (kernel-owned schema subset)."""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT,
            assignee TEXT, status TEXT NOT NULL, priority INTEGER DEFAULT 0,
            created_by TEXT, created_at INTEGER NOT NULL, started_at INTEGER,
            completed_at INTEGER, workspace_kind TEXT NOT NULL DEFAULT 'scratch',
            workspace_path TEXT, branch_name TEXT, tenant TEXT, result TEXT,
            idempotency_key TEXT, max_runtime_seconds INTEGER,
            skills TEXT, model_override TEXT, max_retries INTEGER,
            goal_mode INTEGER, goal_max_turns INTEGER, session_id TEXT,
            claim_lock TEXT, worker_pid INTEGER, last_heartbeat_at INTEGER,
            current_run_id INTEGER, consecutive_failures INTEGER DEFAULT 0
        );
        CREATE TABLE task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
            run_id INTEGER, kind TEXT NOT NULL, payload TEXT,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
            author TEXT, body TEXT, created_at INTEGER NOT NULL
        );
        CREATE TABLE task_links (
            parent_id TEXT NOT NULL, child_id TEXT NOT NULL
        );
        """
    )
    return conn


def add_task(conn, tid, **kw):
    cols = {
        "id": tid, "title": kw.get("title", f"task {tid}"),
        "body": kw.get("body", ""), "assignee": kw.get("assignee"),
        "status": kw.get("status", "todo"), "priority": 0,
        "created_by": "test", "created_at": kw.get("created_at", 1000),
        "started_at": kw.get("started_at"), "completed_at": kw.get("completed_at"),
        "workspace_kind": "scratch",
    }
    conn.execute(
        "INSERT INTO tasks (%s) VALUES (%s)"
        % (", ".join(cols), ", ".join("?" * len(cols))),
        list(cols.values()),
    )
    # every mutation writes an event row, as the kernel does
    conn.execute(
        "INSERT INTO task_events (task_id, kind, payload, created_at) "
        "VALUES (?, 'task.status_changed', '{}', ?)",
        (tid, kw.get("created_at", 1000)),
    )
    conn.commit()


class FakeRelay:
    """In-process relay double that enforces **NIP-33 replacement**.

    ``reject`` names the modes that fail: "connect" (transient) or
    "restricted" (policy, hard).

    ``accepted`` records every envelope the relay *received*; ``stored`` is what
    the relay still *holds* — kind 38010 is NIP-33 parameterized-replaceable, so
    a later event with the same ``(kind, pubkey, d)`` overwrites the earlier one.

    The predecessor double had no replacement rule: it appended every envelope
    to one list, so a suite of four transitions "proved" four events on the wire
    when a real relay kept one. Modelling the rule here is the whole point — a
    test that cannot see replacement cannot see the collapse it causes.
    """

    def __init__(self, reject=None):
        self.accepted = []
        self.stored = {}
        self.attempts = []
        self.reject = reject or set()

    def publish(self, event, relay_url, secret=None):
        self.attempts.append((relay_url, event["id"]))
        if "connect" in self.reject:
            raise ob.RelayUnreachable("connection refused")
        if "restricted" in self.reject:
            return ob.PublishResult(False, hard=True,
                                    reason="restricted: event not accepted")
        self.accepted.append(event)
        if event["kind"] == 38010:
            d = next((t[1] for t in event["tags"] if t[0] == "d"), "")
            key = (event["kind"], event["pubkey"], d)
            prev = self.stored.get(key)
            # NIP-33: keep the newest by created_at
            if prev is None or event["created_at"] >= prev["created_at"]:
                self.stored[key] = event
        else:
            self.stored[(event["kind"], event["id"], "")] = event
        return ob.PublishResult(True, event_id=event["id"])

    @property
    def held(self):
        """What the relay still holds after replacement."""
        return list(self.stored.values())


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated board dir + state file + faked signer/relay."""
    boards = tmp_path / "boards"
    (boards / "alpha").mkdir(parents=True)
    (boards / "art-jeff").mkdir(parents=True)          # excluded board
    state = tmp_path / "state" / "outbound.json"
    conn = make_board_db(boards / "alpha" / "kanban.db")
    priv = make_board_db(boards / "art-jeff" / "kanban.db")
    monkeypatch.setattr(ob, "BOARDS_DIR", str(boards))
    monkeypatch.setattr(ob, "STATE_FILE", str(state))
    relay = FakeRelay()
    monkeypatch.setattr(ob, "publish_event", relay.publish)
    monkeypatch.setattr(ob, "pubkey_for", lambda sk: "a" * 64)
    yield {"conn": conn, "priv": priv, "state": state, "relay": relay,
           "boards": boards, "tmp": tmp_path}
    conn.close()
    priv.close()


def fake_sign(ev, sk):
    """Local signer stand-in: id computed exactly as production does."""
    wire = ob.strip_internal(ev)
    wire["pubkey"] = "a" * 64
    return {**wire, "id": ob.event_id(wire), "sig": "f" * 128}


def run_outbound(env, **kw):
    kw.setdefault("max_attempts", 1)
    kw.setdefault("backoff_base", 0)
    return ob.run_outbound(secret_key="nsec1faketestkey",
                           relays=["wss://fake.relay"],
                           sign_event=fake_sign, **kw)


# ─── 1. change detection: one event per change ───────────────────────────────


def test_create_publishes_one_task_event(env):
    add_task(env["conn"], "t_1", title="make a thing")
    res = run_outbound(env)
    assert res.published == 1
    ev = env["relay"].accepted[0]
    tags = {t[0]: t[1] for t in ev["tags"]}
    assert ev["kind"] == 38010
    assert tags["op"] == "task"
    assert tags["b"] == "alpha"
    assert tags["t"] == "t_1"
    assert tags["origin"] == ob.machine_id()
    payload = json.loads(ev["content"])
    assert payload["id"] == "t_1"
    assert payload["title"] == "make a thing"


def test_assign_status_change_complete_each_publish_once(env):
    """create -> assign -> status -> complete = 4 separate changes, 4 events."""
    conn = env["conn"]
    add_task(conn, "t_1", created_at=1000)
    assert run_outbound(env).published == 1                      # create
    conn.execute("UPDATE tasks SET assignee='worker-7' WHERE id='t_1'")
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                 "VALUES ('t_1','task.assigned','{}',1010)")
    conn.commit()
    assert run_outbound(env).published == 1                      # assign
    conn.execute("UPDATE tasks SET status='running' WHERE id='t_1'")
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                 "VALUES ('t_1','task.started','{}',1020)")
    conn.commit()
    assert run_outbound(env).published == 1                      # status change
    conn.execute("UPDATE tasks SET status='done', completed_at=1030 "
                 "WHERE id='t_1'")
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                 "VALUES ('t_1','task.completed','{}',1030)")
    conn.commit()
    assert run_outbound(env).published == 1                      # complete

    assert len(env["relay"].accepted) == 4
    statuses = [json.loads(e["content"])["status"] for e in env["relay"].accepted]
    assert statuses == ["todo", "todo", "running", "done"]
    assignees = [json.loads(e["content"])["assignee"]
                 for e in env["relay"].accepted]
    assert assignees[0] is None and assignees[1] == "worker-7"


def test_each_transition_survives_nip33_replacement(env):
    """The load-bearing test: 4 changes must leave **4 events on the relay**.

    Kind 38010 is NIP-33 parameterized-replaceable, so the `d` tag is the
    identity that decides whether a later event overwrites an earlier one. A
    `d` that is constant per task collapses create/assign/status/complete onto a
    single relay slot: four publishes, one surviving event, three changes lost
    to the peer. `d` must therefore identify the *change*, not just the entity.
    """
    conn = env["conn"]
    add_task(conn, "t_1", created_at=1000)
    run_outbound(env)
    conn.execute("UPDATE tasks SET assignee='w7' WHERE id='t_1'")
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                 "VALUES ('t_1','task.assigned','{}',1010)")
    conn.commit()
    run_outbound(env)
    conn.execute("UPDATE tasks SET status='running' WHERE id='t_1'")
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                 "VALUES ('t_1','task.started','{}',1020)")
    conn.commit()
    run_outbound(env)
    conn.execute("UPDATE tasks SET status='done', completed_at=1030 "
                 "WHERE id='t_1'")
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                 "VALUES ('t_1','task.completed','{}',1030)")
    conn.commit()
    run_outbound(env)

    assert len(env["relay"].accepted) == 4, "publisher emitted 4 envelopes"
    held = env["relay"].held
    assert len(held) == 4, (
        f"NIP-33 collapse: 4 changes left only {len(held)} event(s) on the "
        "relay; the peer consumer lost the intermediate transitions")
    dts = sorted(int([t[1] for t in e["tags"] if t[0] == "ts"][0]) for e in held)
    assert dts == [1000, 1010, 1020, 1030]


def test_each_transition_has_a_distinct_dtag(env):
    """Distinct changes need distinct NIP-33 identities, all entity-scoped."""
    conn = env["conn"]
    add_task(conn, "t_1", created_at=1000)
    run_outbound(env)
    conn.execute("UPDATE tasks SET status='done' WHERE id='t_1'")
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                 "VALUES ('t_1','task.completed','{}',1030)")
    conn.commit()
    run_outbound(env)

    dtags = [[t[1] for t in e["tags"] if t[0] == "d"][0]
             for e in env["relay"].accepted]
    assert len(dtags) == 2
    assert dtags[0] != dtags[1], "two changes shared one NIP-33 d-tag"
    # still entity-addressable: every d-tag names the task and the board
    for d in dtags:
        assert d.startswith(f"{ob.machine_id()}:alpha:t_1")


def test_transition_kind_is_carried_in_the_payload(env):
    """The peer must learn WHICH transition fired, not just the final state.

    With a flat snapshot, an `assign` and a `status` change can carry identical
    payload bytes; the only thing distinguishing them is the kernel's event kind.
    """
    conn = env["conn"]
    add_task(conn, "t_1", created_at=1000)
    run_outbound(env)
    conn.execute("UPDATE tasks SET status='done', completed_at=1030 "
                 "WHERE id='t_1'")
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                 "VALUES ('t_1','task.completed','{}',1030)")
    conn.commit()
    run_outbound(env)

    kinds = [json.loads(e["content"]).get("ev")
             for e in env["relay"].accepted]
    assert all(k for k in kinds), f"payloads carry no transition kind: {kinds}"
    assert "completed" in kinds[-1] or "done" in kinds[-1]


def test_per_transition_dedupe_key_is_stable(env):
    """Re-running must not re-publish: the (d,ts) dedupe key must be per-change."""
    conn = env["conn"]
    now = int(time.time())
    add_task(conn, "t_1", created_at=now)
    run_outbound(env)
    conn.execute("UPDATE tasks SET status='done' WHERE id='t_1'")
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                 "VALUES ('t_1','task.completed','{}',?)", (now + 10,))
    conn.commit()
    run_outbound(env)
    before = json.loads(Path(ob.STATE_FILE).read_text())
    n_ids = len(before["alpha"]["published_ids"])
    assert n_ids == 2, f"dedupe collapsed 2 changes into {n_ids} key(s)"

    res = run_outbound(env)
    assert res.published == 0
    assert res.skipped == 0
    assert len(env["relay"].accepted) == 2


def test_heartbeat_only_change_publishes_nothing(env):
    """A task_events row with no logical change must not emit an event."""
    add_task(env["conn"], "t_1")
    run_outbound(env)
    before = len(env["relay"].accepted)
    env["conn"].execute("UPDATE tasks SET last_heartbeat_at=9999, worker_pid=42 "
                        "WHERE id='t_1'")
    env["conn"].execute("INSERT INTO task_events (task_id,kind,payload,created_at) "
                        "VALUES ('t_1','task.heartbeat','{}',5000)")
    env["conn"].commit()
    res = run_outbound(env)
    assert res.published == 0
    assert len(env["relay"].accepted) == before


def test_comment_and_link_publish(env):
    add_task(env["conn"], "t_1")
    run_outbound(env)
    env["conn"].execute("INSERT INTO task_comments (task_id,author,body,created_at)"
                        " VALUES ('t_1','node-f','looks good',2000)")
    env["conn"].execute("INSERT INTO task_links (parent_id,child_id) "
                        "VALUES ('t_0','t_1')")
    env["conn"].commit()
    res = run_outbound(env)
    assert res.published == 2
    ops = {t[1] for e in env["relay"].accepted for t in e["tags"] if t[0] == "op"}
    assert "comment" in ops and "link" in ops


# ─── 2. idempotency ──────────────────────────────────────────────────────────


def test_rerun_with_no_changes_publishes_nothing(env):
    add_task(env["conn"], "t_1")
    first = run_outbound(env)
    second = run_outbound(env)
    assert first.published == 1
    assert second.published == 0
    assert second.skipped == 0
    assert len(env["relay"].accepted) == 1


def test_cursor_regression_does_not_double_publish(env):
    """State file restored from backup / board rolled back -> dedupe on ids."""
    add_task(env["conn"], "t_1")
    run_outbound(env)
    state = json.loads(Path(ob.STATE_FILE).read_text())
    state["alpha"]["last_event_id"] = 0        # simulate stale/restored cursor
    Path(ob.STATE_FILE).write_text(json.dumps(state))
    res = run_outbound(env)
    assert res.published == 0
    assert res.failed == 0
    # Not re-published. The content hash (written only after a confirmed
    # publish) proves the change is already on the relay; the published_ids
    # entry proves it for the (d-tag, ts) pair. Either gate may catch it.
    assert len(env["relay"].accepted) == 1


def test_deduped_event_has_same_dtag_and_ts(env):
    """NIP-33 replacement identity must be stable across runs."""
    add_task(env["conn"], "t_1")
    run_outbound(env)
    e1 = env["relay"].accepted[0]
    t1 = {t[0]: t[1] for t in e1["tags"]}
    state = json.loads(Path(ob.STATE_FILE).read_text())
    state["alpha"]["last_event_id"] = 0
    Path(ob.STATE_FILE).write_text(json.dumps(state))
    run_outbound(env)
    assert len(env["relay"].accepted) == 1
    assert t1["d"].startswith(f"{ob.machine_id()}:alpha:t_1")
    # NIP-33 identity is stable across runs: the same change keeps its `d`-tag,
    # so a cursor regression overwrites rather than duplicating.
    assert t1["ts"] == "1000"


def test_state_file_survives_restart(env):
    add_task(env["conn"], "t_1")
    run_outbound(env)
    # a brand new process reads the same state file -> still no-op
    saved = json.loads(Path(ob.STATE_FILE).read_text())
    assert saved["alpha"]["last_event_id"] >= 1
    assert "t_1" in saved["alpha"]["task_hashes"]


# ─── 3. phantom success / failure handling ───────────────────────────────────


def test_rejected_relay_does_not_advance_cursor(env):
    """The load-bearing test: nak rc=0 despite refusal must not look published."""
    env["relay"].reject = {"restricted"}
    add_task(env["conn"], "t_1")
    res = run_outbound(env, max_attempts=1)
    assert res.published == 0
    assert res.failed == 1
    assert env["relay"].accepted == []
    state = json.loads(Path(ob.STATE_FILE).read_text())
    # cursor must NOT have moved past the unpublished change
    assert state.get("alpha", {}).get("last_event_id", 0) == 0
    env["relay"].reject = set()
    res2 = run_outbound(env)
    assert res2.published == 1          # retried successfully next run


def test_transient_failure_is_retried_then_succeeds(env):
    env["relay"].reject = {"connect"}
    add_task(env["conn"], "t_1")
    res = run_outbound(env, max_attempts=2, backoff_base=0)
    assert res.failed == 1
    assert res.published == 0
    env["relay"].reject = set()
    assert run_outbound(env).published == 1


def test_hard_failure_gives_nonzero_exit(env):
    env["relay"].reject = {"restricted"}
    add_task(env["conn"], "t_1")
    res = run_outbound(env, max_attempts=1)
    assert res.exit_code() == 1


def test_no_key_means_exit_2(env):
    add_task(env["conn"], "t_1")
    res = ob.run_outbound(secret_key=None, relays=["wss://fake.relay"])
    assert res.exit_code() == 2
    assert res.published == 0


def test_all_relays_unreachable_means_exit_3(env):
    env["relay"].reject = {"connect"}
    add_task(env["conn"], "t_1")
    res = run_outbound(env, max_attempts=1, all_relays_down_exit=True)
    assert res.exit_code() == 3


def test_clean_run_exits_zero(env):
    add_task(env["conn"], "t_1")
    assert run_outbound(env).exit_code() == 0
    assert run_outbound(env).exit_code() == 0


# ─── 4. echo suppression ─────────────────────────────────────────────────────


def test_own_origin_event_is_suppressed(env):
    ev = ob.build_task_event(
        machine="node-f", board="alpha", task={"id": "t_1", "title": "x"},
        ts=1000,
    )
    assert ob.is_foreign_event(ev, "node-f") is False
    assert ob.is_foreign_event(ev, "node-b") is True


def test_origin_tag_is_machine_not_pubkey(env):
    """Two machines sharing a key must still see each other's changes."""
    ev = ob.build_task_event(machine="node-f", board="alpha",
                             task={"id": "t_1"}, ts=1)
    tags = {t[0]: t[1] for t in ev["tags"]}
    assert tags["origin"] == "node-f"
    assert "pubkey" not in tags


def test_excluded_board_is_never_published(env):
    add_task(env["priv"], "t_secret", title="client work for jeff")
    res = run_outbound(env)
    assert res.published == 0
    assert "art-jeff" not in json.dumps(env["relay"].accepted)
    assert not any("art-jeff" in json.dumps(e) for e in env["relay"].accepted)


# ─── 5. protocol shape ───────────────────────────────────────────────────────


def test_event_matches_protocol_required_tags(env):
    add_task(env["conn"], "t_1")
    run_outbound(env)
    ev = env["relay"].accepted[0]
    tags = {t[0] for t in ev["tags"]}
    assert {"d", "b", "op", "origin", "ts", "t"} <= tags


def test_dtag_is_machine_board_entity(env):
    """`d` stays entity-addressable, and now also identifies the change."""
    add_task(env["conn"], "t_1")
    run_outbound(env)
    d = [t[1] for t in env["relay"].accepted[0]["tags"] if t[0] == "d"][0]
    assert d.startswith(f"{ob.machine_id()}:alpha:t_1")


def test_ts_is_logical_not_publish_time(env):
    add_task(env["conn"], "t_1", created_at=1234)
    run_outbound(env)
    ts = int([t[1] for t in env["relay"].accepted[0]["tags"]
              if t[0] == "ts"][0])
    assert ts == 1234


def test_task_payload_excludes_runtime_columns(env):
    add_task(env["conn"], "t_1")
    env["conn"].execute("UPDATE tasks SET worker_pid=99, claim_lock='x' "
                        "WHERE id='t_1'")
    env["conn"].commit()
    run_outbound(env)
    payload = json.loads(env["relay"].accepted[0]["content"])
    assert "worker_pid" not in payload
    assert "claim_lock" not in payload


def test_seed_does_not_publish(env):
    add_task(env["conn"], "t_1")
    n = ob.seed()
    assert n == 1
    assert env["relay"].accepted == []
    assert run_outbound(env).published == 0     # seeded => already announced


def test_local_event_id_computed_before_publish(env):
    """Idempotency is a local property; the id must not depend on the relay."""
    add_task(env["conn"], "t_1")
    run_outbound(env)
    ev = env["relay"].accepted[0]
    assert len(ev["id"]) == 64
    assert ev["id"] == ob.event_id(ob.strip_internal(ev))


# ─── 6. default relay set (live-verified, 2026-10-24) ────────────────────────


def test_default_relays_exclude_the_nip34_git_relay():
    """ngit.dev is a NIP-34 git relay: it rejects every kanban event.

    A live run against the real board set measured 0 published / N hard
    failures with the predecessor default (damus + ngit.dev), every rejection
    `restricted: Event event must reference an accepted repository`. A default
    that cannot accept the event class it is configured for is a defect, so the
    git relay must not be in the kanban publisher's default set.
    """
    assert "wss://relay.ngit.dev" not in ob.DEFAULT_RELAYS
    assert ob.DEFAULT_RELAYS, "a default with no relay is not a default"


def test_relay_resolution_precedence(monkeypatch):
    """CLI > KANBAN_SYNC_RELAYS > NOSTR_RELAYS > default (protocol §7)."""
    monkeypatch.setenv("KANBAN_SYNC_RELAYS", "wss://env.example")
    monkeypatch.setenv("NOSTR_RELAYS", "wss://fallback.example")
    assert ob.resolve_relays(cli=["wss://cli.example"]) == ["wss://cli.example"]
    assert ob.resolve_relays() == ["wss://env.example"]
    monkeypatch.delenv("KANBAN_SYNC_RELAYS")
    assert ob.resolve_relays() == ["wss://fallback.example"]
    monkeypatch.delenv("NOSTR_RELAYS")
    assert ob.resolve_relays() == ob.DEFAULT_RELAYS


# ─── 7. the parser must not read the event body as relay status ──────────────


def test_task_body_containing_failed_does_not_falsely_fail_a_success(monkeypatch):
    """A task whose TEXT contains 'failed:' must not turn a success into a failure.

    Live-measured 2026-10-24: a real backlog flush logged
        FAILED task node-f:admin:t_8647a2d0#248: publishing to relay.primal.net... success.
    The relay had ACCEPTED the event — the failure scanner was matching the
    event's own content. publish_event scanned stdout+stderr, and stdout carries
    the signed event JSON, i.e. untrusted task body/result text. This fleet's
    boards are full of 'FAILED: ...' report text, so the false-negative rate is
    not hypothetical: those changes were counted failed, left out of
    published_ids, and re-published (with a wasted retry cycle) every run.
    """
    import json as _json
    monkeypatch.setattr(ob, "nak_bin", lambda: "/bin/echo")
    body = "FAILED: gate did not pass — see failed: retry later"

    class R:
        returncode = 0
        stdout = _json.dumps({"content": _json.dumps({"body": body}),
                              "tags": [["d", "x"]]})
        stderr = "connecting to wss://fake.relay... ok.\npublishing to fake.relay... success.\n"

    monkeypatch.setattr(ob.subprocess, "run", lambda *a, **k: R())
    ev = ob.build_task_event("node-f", "alpha",
                             {"id": "t_1", "title": "x", "body": body}, 1000)
    res = ob.publish_event(ob.sign_local(ev, "0" * 64), "wss://fake.relay", "sk")
    assert res.ok is True, f"accepted event misread as failure: {res.reason!r}"


def test_success_line_wins_over_a_failed_line_for_another_attempt(monkeypatch):
    """The dead 'success_plus_noise' stub mode: success must win the parse.

    nak can print a failure line and a success line in one process. Success is
    the verdict for the event we sent, so it must be decided first.
    """
    monkeypatch.setattr(ob, "nak_bin", lambda: "/bin/echo")

    class R:
        returncode = 0
        stdout = '{"id":"' + "a" * 64 + '"}'
        stderr = ("connecting to wss://fake.relay... ok.\n"
                  "publishing to fake.relay... failed: msg: invalid: created_at too late\n"
                  "publishing to fake.relay... success.\n")

    monkeypatch.setattr(ob.subprocess, "run", lambda *a, **k: R())
    ev = ob.build_task_event("node-f", "alpha", {"id": "t_1"}, 1000)
    res = ob.publish_event(ob.sign_local(ev, "0" * 64), "wss://fake.relay", "sk")
    assert res.ok is True, f"success line ignored: {res.reason!r}"
