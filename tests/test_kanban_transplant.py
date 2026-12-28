"""Tests for the kanban board transplant.

Two layers, deliberately:

* **pure logic** — workspace derivation, the idle/precondition gates, the
  post-condition comparison;
* **behaviour against a fake target CLI** — a miniature in-memory kanban store
  bound to the remote helper's ``call``/``path_exists``/``path_dirty`` seams.
  That store is what proves the *first* run creates a card, the *second* run
  reuses it, a dirty tree is refused before any mutation, and the read-back
  genuinely comes from the target's own ``show --json`` output.
"""
import json
import time
from pathlib import Path

import pytest

from scripts.fleet import kanban_transplant as kt
from scripts.fleet import kanban_transplant_remote as ktr


# ---------------------------------------------------------------------------
# A miniature target: an in-memory kanban board + repo tree, behind the seams
# ---------------------------------------------------------------------------
class FakeTargetCLI:
    def __init__(self, home="/home/peer", repos=None, board=None):
        self.home = home
        self.repos = dict(repos or {})        # name -> "clean" | "dirty"
        self.boards = set([board] if board else [])
        self.cards = {}                       # id -> dict
        self.clones = []
        self.commands = []
        self._n = 0

    # --- seams -----------------------------------------------------------
    def call(self, argv):
        self.commands.append(list(argv))
        if argv[:2] == ["git", "clone"]:
            name = Path(argv[3]).name
            self.repos[name] = "clean"
            self.clones.append(name)
            return ""
        if argv[0] == "rm":
            name = Path(argv[-1]).name
            self.repos.pop(name, None)
            self.clones = [c for c in self.clones if c != name]
            return ""
        assert argv[0] == "kanban", argv
        a = argv[1:]
        if a[:1] == ["boards"]:
            if a[1] == "list":
                return "\n".join("    %s   Name   counts" % b
                                 for b in sorted(self.boards))
            if a[1] == "create":
                self.boards.add(a[2])
                return ""
        if a[:1] == ["--board"]:
            board = a[1]
            rest = a[2:]
            if rest[0] == "list":
                tasks = [c for c in self.cards.values() if c["board"] == board]
                return json.dumps({"tasks": tasks})
            if rest[0] == "create":
                self._n += 1
                tid = "t_target%02d" % self._n
                # honour --idempotency-key exactly as the real CLI does
                key = _flag(rest, "--idempotency-key")
                for c in self.cards.values():
                    if key and c.get("idempotency_key") == key:
                        return json.dumps({"id": c["id"]})
                self.cards[tid] = {
                    "id": tid, "board": board, "title": rest[1],
                    "status": "ready",
                    "assignee": _flag(rest, "--assignee"),
                    "workspace_path": _normalise(_flag(rest, "--workspace") or ""),
                    "branch_name": _flag(rest, "--branch"),
                    "idempotency_key": key,
                }
                return json.dumps({"id": tid})
            if rest[0] == "show":
                c = self.cards[rest[1]]
                return json.dumps({"task": c})
            if rest[0] == "archive":
                # `archive <id>` hides a card; `archive --rm <id>` purges it.
                purge = rest[1] == "--rm"
                for tid in rest[2:] if purge else rest[1:]:
                    self.cards.pop(tid, None)
                return ""
        raise AssertionError("unhandled: %r" % (argv,))

    def path_exists(self, path):
        if path.endswith("/.hermes/profiles/worker-base"):
            return True
        if "/repos/" in path:
            return Path(path).name in self.repos
        return False

    def path_dirty(self, path):
        return self.repos.get(Path(path).name) == "dirty"


def _flag(args, name):
    return args[args.index(name) + 1] if name in args else None


def _normalise(workspace):
    """Mirror the real CLI: a `worktree:<path>` workspace is stored as <path>."""
    return workspace.split("worktree:", 1)[1] if workspace.startswith("worktree:") else workspace


def sample_card(**kw):
    base = dict(id="t_demo", title="Demo", body="body", assignee="worker-base",
                status="ready", priority=5,
                workspace_path="/home/origin/repos/demo/.worktrees/t_demo",
                branch_name="wt/t_demo", repo_url="https://example.invalid/demo.git",
                repo_name="demo")
    base.update(kw)
    return kt.Card(**base)


def plan_for(cards=None, board="ctx"):
    return kt.build_plan(board, cards or [sample_card()], "node-e")


# ---------------------------------------------------------------------------
# Pure logic
# ---------------------------------------------------------------------------
def test_plan_paths_are_target_local_and_leak_nothing():
    plan = plan_for()
    text = json.dumps(plan.to_dict())
    assert "/home/origin" not in text
    assert "~/repos/demo/.worktrees/t_demo" in text
    # payload sent to the target carries no local home either
    assert "/home/origin" not in json.dumps(plan.payload("/home/peer"))


def test_remote_workspace_uses_the_target_home_only():
    card = {"id": "t_demo", "repo_name": "demo"}
    assert ktr.workspace_for(card, "/home/peer") == \
        "/home/peer/repos/demo/.worktrees/t_demo"
    assert ktr.workspace_for(card, "/root") == \
        "/root/repos/demo/.worktrees/t_demo"


def test_hermes_cli_is_resolved_without_path_assumptions(tmp_path, monkeypatch):
    """No `hermes` on PATH, but the conventional location exists."""
    monkeypatch.setattr(ktr.shutil, "which", lambda _: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    cand = tmp_path / ".local/bin/hermes"
    cand.parent.mkdir(parents=True)
    cand.write_text("#!/bin/sh\n")
    assert ktr.hermes_argv() == [str(cand)]
    # nothing anywhere -> a clear refusal, not a traceback
    cand.unlink()
    monkeypatch.setattr(ktr, "HERMES_CANDIDATES", ())
    with pytest.raises(ktr.Refused, match="no hermes CLI"):
        ktr.hermes_argv()


def test_parse_json_stream_tolerates_a_preamble():
    assert ktr.parse_json_stream('classified [] -> soon\n{"a": 1}') == {"a": 1}
    assert ktr.parse_json_stream('  [1, 2]') == [1, 2]
    with pytest.raises(ktr.Refused):
        ktr.parse_json_stream("no json here")


def test_resolve_peer_reads_fleet_json(tmp_path):
    cfg = tmp_path / "fleet.json"
    cfg.write_text(json.dumps({
        "peers": [{"name": "node-e", "hosts": ["10.0.0.1", "fd00::1"],
                   "user": "peer", "key": "~/.ssh/id_fleet"}],
        "caps": {"max_load_per_cpu": 0.8},
    }))
    peer = kt.resolve_peer("node-e", cfg)
    assert peer == {"name": "node-e", "host": "10.0.0.1", "user": "peer",
                    "key": "~/.ssh/id_fleet", "max_load_per_cpu": 0.8}
    with pytest.raises(ValueError):
        kt.resolve_peer("nope", cfg)


def test_fleet_json_is_the_real_config_and_names_the_peers():
    """The deliverable must not hardcode hosts — it must read fleet.json."""
    data = json.loads(kt.FLEET_JSON.read_text())
    names = {p["name"] for p in data["peers"]}
    assert "node-e" in names and "node-f" in names
    assert all(p.get("key") for p in data["peers"])


# ---------------------------------------------------------------------------
# Behaviour against the fake target
# ---------------------------------------------------------------------------
def test_dry_run_reports_live_target_but_mutates_nothing():
    class ProbeOnly:
        def __init__(self):
            self.calls = []

        def probe(self):
            self.calls.append("probe")
            return {"load": 0.1, "cpus": 4, "load_per_cpu": 0.025,
                    "idle": True, "home": "/home/peer"}

        def apply_plan(self, payload):
            raise AssertionError("dry run shipped a mutation plan")

    t = ProbeOnly()
    assert plan_for().execute(t, dry_run=True) is None
    assert t.calls == ["probe"]


def test_busy_target_is_refused():
    class Busy:
        def probe(self):
            return {"load": 8.0, "cpus": 4, "load_per_cpu": 2.0, "idle": False,
                    "home": "/home/peer"}

        def apply_plan(self, payload):
            raise AssertionError("must not mutate a busy target")

    with pytest.raises(RuntimeError, match="not idle"):
        plan_for().execute(Busy())
    # ...unless explicitly overridden
    with pytest.raises(AssertionError):
        plan_for().execute(Busy(), require_idle=False)


def test_a_cap_below_the_probe_default_still_refuses():
    """The refusal must key off the cap, not the probe's hardcoded idle flag.

    `caps.max_load_per_cpu` may be stricter than the remote probe's own 0.75
    `idle` threshold. If the gate is conditioned on `not probe["idle"]`, a cap
    below 0.75 can never fire and the configured limit silently loosens.
    """
    class MildlyBusy:
        def probe(self):
            # 0.72 < the probe's own 0.75 threshold (so `idle` is True), but
            # >= a stricter 0.7 cap that the operator configured.
            return {"load": 2.88, "cpus": 4, "load_per_cpu": 0.72, "idle": True,
                    "home": "/home/peer"}

        def apply_plan(self, payload):
            raise AssertionError("must not mutate a target over a strict cap")

    with pytest.raises(RuntimeError, match="not idle"):
        plan_for().execute(MildlyBusy(), max_load_per_cpu=0.7)


def test_first_run_creates_card_and_second_run_is_idempotent():
    fake = FakeTargetCLI()
    plan = plan_for()
    first = ktr.apply(plan.payload(fake.home), fake.call, fake.path_exists,
                      fake.path_dirty)
    assert len(fake.cards) == 1
    assert list(fake.cards.values())[0]["workspace_path"] == \
        "/home/peer/repos/demo/.worktrees/t_demo"
    # observed values come from the fake CLI's own `show --json`
    obs = first["observed"][0]
    assert obs["status"] == "ready"
    assert obs["assignee"] == "worker-base"
    assert obs["target_id"] in fake.cards

    second = ktr.apply(plan.payload(fake.home), fake.call, fake.path_exists,
                       fake.path_dirty)
    assert len(fake.cards) == 1, "second run duplicated the card"
    assert fake.clones == ["demo"], "second run re-cloned the repo"
    assert second["observed"][0]["target_id"] == obs["target_id"]


def test_apply_reports_a_clone_and_a_board_only_on_the_first_run():
    fake = FakeTargetCLI()
    plan = plan_for()
    first = ktr.apply(plan.payload(fake.home), fake.call, fake.path_exists,
                      fake.path_dirty)
    assert first["board_existed"] is False
    assert first["repos"]["demo"]["existed"] is True   # after the clone
    assert any("boards create" in a for a in first["actions"])
    second = ktr.apply(plan.payload(fake.home), fake.call, fake.path_exists,
                       fake.path_dirty)
    assert second["board_existed"] is True
    assert not any("boards create" in a for a in second["actions"])


def test_dirty_tree_is_refused_before_any_mutation():
    fake = FakeTargetCLI(repos={"demo": "dirty"})
    with pytest.raises(ktr.Refused, match="dirty tree"):
        ktr.apply(plan_for().payload(fake.home), fake.call, fake.path_exists,
                  fake.path_dirty)
    assert not fake.cards, "refusal happened after creating a card"
    assert not fake.clones
    assert not fake.boards, "refusal happened after creating the board"


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------
class _RollbackTarget:
    """Target-shaped adapter: probe() + rollback_plan() over a fake CLI."""

    def __init__(self, fake):
        self.fake = fake

    def probe(self):
        return {"load": 0.1, "cpus": 4, "load_per_cpu": 0.025, "idle": True,
                "home": self.fake.home}

    def rollback_plan(self, payload):
        return ktr.rollback(payload, self.fake.call, self.fake.path_exists,
                            self.fake.path_dirty)


def test_rollback_removes_the_card_and_the_clone_and_leaves_no_survivor():
    fake = FakeTargetCLI()
    plan = plan_for()
    ktr.apply(plan.payload(fake.home), fake.call, fake.path_exists, fake.path_dirty)
    assert fake.cards and fake.clones == ["demo"]

    res = plan.rollback(_RollbackTarget(fake))
    assert [c["source_id"] for c in res["removed_cards"]] == ["t_demo"]
    assert res["removed_repos"] == [{"repo": "demo", "path": "/home/peer/repos/demo"}]
    assert res["survivors"] == []
    assert not fake.cards, "card survived the rollback"
    assert not fake.clones, "clone survived the rollback"


def test_rollback_refuses_a_card_under_an_unexpired_claim():
    fake = FakeTargetCLI()
    plan = plan_for()
    ktr.apply(plan.payload(fake.home), fake.call, fake.path_exists, fake.path_dirty)
    card = list(fake.cards.values())[0]
    card["status"] = "running"
    card["claim_expires"] = time.time() + 600        # the worker is alive

    res = plan.rollback(_RollbackTarget(fake))
    assert res["removed_cards"] == []
    assert "unexpired claim" in res["skipped"][0]["reason"]
    assert fake.cards, "a live worker's card was rolled back without --force"
    # ...and with --force the operator's explicit override wins
    res = plan.rollback(_RollbackTarget(fake), force=True)
    assert res["removed_cards"] and not fake.cards


def test_rollback_reclaims_a_stale_running_card():
    """Observed live 2026-10-11: status ``running``, worker pid gone, claim expired.

    That is a dead worker's leftover row, not live work - it must be removable
    without --force.
    """
    fake = FakeTargetCLI()
    plan = plan_for()
    ktr.apply(plan.payload(fake.home), fake.call, fake.path_exists, fake.path_dirty)
    card = list(fake.cards.values())[0]
    card["status"] = "running"
    card["claim_expires"] = time.time() - 60         # the claim lapsed

    res = plan.rollback(_RollbackTarget(fake))
    assert res["skipped"] == []
    assert [c["source_id"] for c in res["removed_cards"]] == ["t_demo"]
    assert not fake.cards


def test_rollback_preserves_a_dirty_clone_instead_of_destroying_it():
    fake = FakeTargetCLI()
    plan = plan_for()
    ktr.apply(plan.payload(fake.home), fake.call, fake.path_exists, fake.path_dirty)
    fake.repos["demo"] = "dirty"

    res = plan.rollback(_RollbackTarget(fake))
    assert not res["removed_repos"]
    assert "dirty" in res["kept_repos"][0]["reason"]
    assert fake.repos["demo"] == "dirty", "a dirty clone was deleted"


def test_rollback_keeps_a_repo_another_card_still_uses():
    fake = FakeTargetCLI()
    plan = plan_for()
    ktr.apply(plan.payload(fake.home), fake.call, fake.path_exists, fake.path_dirty)
    # a second, unrelated card on the same board points into the same clone
    fake.cards["t_other"] = {"id": "t_other", "board": "ctx", "status": "ready",
                             "workspace_path": "/home/peer/repos/demo/.worktrees/t_other",
                             "idempotency_key": None, "assignee": "worker-base"}

    res = plan.rollback(_RollbackTarget(fake))
    assert not res["removed_repos"]
    assert "another card" in res["kept_repos"][0]["reason"]
    assert fake.repos["demo"] == "clean"


def test_missing_worker_profile_is_refused():
    fake = FakeTargetCLI()
    fake.path_exists = lambda p: False
    with pytest.raises(ktr.Refused, match="worker profile"):
        ktr.apply(plan_for().payload(fake.home), fake.call, fake.path_exists,
                  fake.path_dirty)
    assert not fake.cards


def test_apply_observes_what_the_target_reports_not_the_plan():
    """The read-back must be target-derived: corrupt the store and it shows."""
    fake = FakeTargetCLI()
    plan = plan_for()
    fake.call(["kanban", "boards", "create", "ctx"])
    tid = json.loads(fake.call(["kanban", "--board", "ctx", "create", "Demo",
                                "--assignee", "worker-base",
                                "--workspace", "worktree:/x",
                                "--idempotency-key", "transplant:t_demo",
                                "--json"]))["id"]
    # the target's card carries a workspace the plan never asked for
    fake.cards[tid]["workspace_path"] = "/somewhere/else"
    obs = ktr.observe(fake.call, "ctx", tid)
    assert obs["workspace_path"] == "/somewhere/else"


def _target(status, workspace="/home/peer/repos/demo/.worktrees/t_demo",
            branch="wt/t_demo", home="/home/peer", sid="t_demo"):
    class T:
        def probe(self):
            return {"load": 0.1, "cpus": 4, "load_per_cpu": 0.025, "idle": True,
                    "home": home}

        def apply_plan(self, payload):
            return {"board": "ctx", "target_home": home, "observed": [
                {"source_id": sid, "target_id": "t_target01", "status": status,
                 "assignee": "worker-base", "workspace_path": workspace,
                 "branch_name": branch}]}

    return T()


def test_postcondition_accepts_a_target_owned_status_change():
    """A source card at `done` lands as `ready` on the target; that is policy.

    The live run of 2026-10-11 created the card correctly and reported exactly
    this, so the check must not fail on it — but the drift must be RECORDED.
    """
    plan = plan_for()
    plan.cards[0].status = "done"
    result = plan.execute(_target("ready"))
    assert result["observed"][0]["status_drift"] == {"source": "done",
                                                    "target": "ready"}


def test_postcondition_rejects_a_status_the_target_never_uses():
    with pytest.raises(RuntimeError, match="is not a status the target uses"):
        plan_for().execute(_target("banana"))


def test_postcondition_rejects_a_branch_other_than_the_planned_one():
    with pytest.raises(RuntimeError, match="observed branch"):
        plan_for().execute(_target("ready", branch="wt/something-else"))


def test_postcondition_mismatch_fails_loudly():
    with pytest.raises(RuntimeError, match="post-condition mismatch"):
        plan_for().execute(_target("ready",
                                   workspace="/home/peer/repos/demo/.worktrees/WRONG"))


def test_postcondition_rejects_an_origin_home_in_the_target_report():
    with pytest.raises(RuntimeError, match="home"):
        plan_for().execute(_target("ready", home="/home/origin"))


def test_postcondition_rejects_a_missing_card():
    class EmptyTarget:
        def probe(self):
            return {"load": 0.1, "cpus": 4, "load_per_cpu": 0.025, "idle": True,
                    "home": "/home/peer"}

        def apply_plan(self, payload):
            return {"board": "ctx", "target_home": "/home/peer", "observed": []}

    with pytest.raises(RuntimeError, match="reported cards"):
        plan_for().execute(EmptyTarget())


# ---------------------------------------------------------------------------
# Source read
# ---------------------------------------------------------------------------
def test_load_cards_derives_repo_from_a_worktree_path(tmp_path):
    board = tmp_path / "boards" / "b"
    board.mkdir(parents=True)
    import sqlite3
    con = sqlite3.connect(board / "kanban.db")
    con.execute("create table tasks (id text, title text, body text, assignee text,"
                " status text, priority int, workspace_path text, branch_name text)")
    con.execute("insert into tasks values ('t_1','T','B','worker-base','ready',1,"
                "'/home/x/repos/myrepo/.worktrees/t_1','wt/t_1')")
    con.commit()
    con.close()
    cards = kt.load_cards("b", ["t_1"], db_root=tmp_path / "boards")
    assert [c.repo_name for c in cards] == ["myrepo"]
    assert cards[0].repo_url == "https://github.com/myrepo.git"


def test_load_cards_falls_back_to_the_card_id_for_scratch_workspaces(tmp_path):
    board = tmp_path / "boards" / "b"
    board.mkdir(parents=True)
    import sqlite3
    con = sqlite3.connect(board / "kanban.db")
    con.execute("create table tasks (id text, title text, body text, assignee text,"
                " status text, priority int, workspace_path text, branch_name text)")
    con.execute("insert into tasks values ('t_9','T','B','worker-base','ready',1,"
                "NULL,'wt/t_9')")
    con.commit()
    con.close()
    (card,) = kt.load_cards("b", ["t_9"], db_root=tmp_path / "boards")
    assert card.repo_name == "t_9"
    # a scratch workspace has no repo behind it: URL falls back to the board
    # slug rather than a bogus github.com/<card-id>.git
    assert card.repo_url == "https://github.com/b.git"
    assert kt._derive_repo(Path(""), "t_9", "b") == ("t_9", None)


def test_load_cards_rejects_absent_ids(tmp_path):
    board = tmp_path / "boards" / "b"
    board.mkdir(parents=True)
    with pytest.raises(ValueError, match="absent"):
        kt.load_cards("b", ["t_missing"], db_root=tmp_path / "boards")
