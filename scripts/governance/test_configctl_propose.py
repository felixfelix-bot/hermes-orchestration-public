#!/usr/bin/env python3
"""TDD for configctl P3 (plan §4.3): propose = auto-commit + ledger; risky -> PR
branch; adaptive -> TTL (`--expires`).

The self-modifiers (dynamic_context_length_governor, compression_growth_governor,
compression_cost_governor) may only emit proposals, never write live config, so
`propose` has to be a complete publish path:

  * profile targets (`profile.<name>`) are stored as a committed DELTA file
    (single store: no key entry, no second copy in state.json);
  * adaptive/low-risk values carry a TTL record (config/desired/adaptive_ttl.json)
    so a later reconciler can expire them;
  * every accepted proposal is committed (pathspec-scoped, plumbing so the
    caller's working tree/HEAD is never switched) and appended to the ledger;
  * high-risk values never land on the current branch: they are committed on a
    `configctl/propose/<slug>` branch (PR-ready) and the working tree is left
    untouched.

Run: /usr/bin/python3 -m pytest scripts/governance/test_configctl_propose.py -q
"""
from __future__ import annotations

import ast
import calendar
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIGCTL = HERE / "configctl.py"
REPO = HERE.parents[1]
PY = sys.executable


# ── fixtures ────────────────────────────────────────────────────────────────
def _write_policy(repo: Path) -> None:
    (repo / "config" / "policy").mkdir(parents=True, exist_ok=True)
    (repo / "config" / "desired" / "profiles").mkdir(parents=True, exist_ok=True)
    (repo / "config" / "policy" / "managed.json").write_text(json.dumps({
        "version": 1,
        "deny_patterns": ["**api_key**", "**token**"],
        "targets": {"manager.config": {"path": "~/.hermes/config.yaml", "format": "yaml"}},
        "managed_keys": {"manager.config": ["model.*", "auxiliary.**", "compression.**"]},
        "profile_config": {
            "base": "config/desired/base/config.yaml",
            "deltas_dir": "config/desired/profiles",
            "live_dir": "~/.hermes/profiles",
            "live_glob": "*/config.yaml",
            "managed_keys": ["model.*", "compression.**"],
            "authority": "repo",
            "risk": "high",
            "missing_live": "skip",
        },
    }, indent=1))
    (repo / "config" / "policy" / "risk.json").write_text(json.dumps({
        "version": 1,
        "high_risk_patterns": ["model.default", "auxiliary.**", "agent.**"],
        "low_risk_patterns": ["model.context_length", "compression.threshold"],
        "default_risk": "high",
        "adaptive_ttl_default_hours": 24,
    }, indent=1))


def _mk_repo(tmp_path: Path, git: bool = True) -> Path:
    repo = tmp_path / "repo"
    _write_policy(repo)
    if git:
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "operator@example.com")
        _git(repo, "config", "user.name", "test")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _mk_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".hermes" / "profiles" / "worker-a").mkdir(parents=True, exist_ok=True)
    (home / ".hermes" / "config.yaml").write_text(
        "model:\n  default: deepseek/deepseek-flash\n  context_length: 262144\n"
        "compression:\n  threshold: 0.35\n")
    (home / ".hermes" / "profiles" / "worker-a" / "config.yaml").write_text(
        "model:\n  default: deepseek/deepseek-flash\n  context_length: 262144\n"
        "compression:\n  threshold: 0.6\n")
    return home


def _git(repo: Path, *args: str, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, env=env)


def _run(repo: Path, home: Path, *args: str, extra_env=None):
    env = dict(os.environ, CONFIGCTL_REPO=str(repo), CONFIGCTL_HOME=str(home),
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    if extra_env:
        env.update(extra_env)
    return subprocess.run([PY, str(CONFIGCTL), *args], env=env,
                          capture_output=True, text=True)


def _propose(repo, home, *, target, key, value, actor="test", reason="unit",
             risk=None, expires=None, extra=()):
    args = ["propose", "--target", target, "--key", key, "--value", str(value),
            "--actor", actor, "--reason", reason]
    if risk:
        args += ["--risk", risk]
    if expires:
        args += ["--expires", expires]
    args += list(extra)
    return _run(repo, home, *args)


def _delta(repo: Path, name: str = "worker-a") -> Path:
    return repo / "config" / "desired" / "profiles" / f"{name}.delta.yaml"


def _ttl(repo: Path) -> dict:
    p = repo / "config" / "desired" / "adaptive_ttl.json"
    return json.loads(p.read_text()) if p.exists() else {}


def _ledger(repo: Path) -> list[dict]:
    p = repo / "config" / "changes.jsonl"
    if not p.exists():
        return []
    return [json.loads(ln) for ln in p.read_text().splitlines() if ln.strip()]


def _state(repo: Path) -> dict:
    return json.loads((repo / "config" / "desired" / "state.json").read_text())


# ── profile targets: one store (the committed delta) ────────────────────────
class TestProfileTarget:
    def test_records_delta_not_state_entry(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _propose(repo, home, target="profile.worker-a",
                     key="model.context_length", value=1000000)
        assert r.returncode == 0, r.stderr
        text = _delta(repo).read_text()
        assert "context_length: 1000000" in text
        entries = _state(repo).get("entries", []) if (repo / "config" / "desired"
                                                       / "state.json").exists() else []
        assert [e for e in entries if e["target"] == "profile.worker-a"] == []

    def test_delta_keeps_existing_keys(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        _delta(repo).write_text("profile: worker-a\ncompression:\n  threshold: 0.55\n")
        r = _propose(repo, home, target="profile.worker-a",
                     key="model.context_length", value=500000)
        assert r.returncode == 0, r.stderr
        text = _delta(repo).read_text()
        assert "context_length: 500000" in text
        assert "threshold: 0.55" in text          # untouched sibling key preserved

    def test_unknown_profile_target_is_refused(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        for bad in ("profile..", "profile.../x", "profile.a/b", "profile"):
            r = _propose(repo, home, target=bad, key="model.context_length", value=1)
            assert r.returncode == 2, (bad, r.returncode, r.stderr)

    def test_unmanaged_key_on_profile_refused(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _propose(repo, home, target="profile.worker-a",
                     key="model.api_key", value="x")
        assert r.returncode == 2
        assert not _delta(repo).exists()


# ── adaptive TTL ────────────────────────────────────────────────────────────
class TestExpires:
    def test_adaptive_default_ttl_from_policy(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        before = time.time()
        r = _propose(repo, home, target="profile.worker-a",
                     key="compression.threshold", value=0.42)
        assert r.returncode == 0, r.stderr
        rec = _ttl(repo)["entries"][0]
        assert rec["target"] == "profile.worker-a"
        assert rec["key"] == "compression.threshold"
        assert rec["previous"] == 0.6              # value the delta had before
        assert before + 23 * 3600 < rec["expires_at"] < before + 25 * 3600

    def test_explicit_hours(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        before = time.time()
        r = _propose(repo, home, target="profile.worker-a",
                     key="compression.threshold", value=0.42, expires="2")
        assert r.returncode == 0, r.stderr
        rec = _ttl(repo)["entries"][0]
        assert before + 3600 < rec["expires_at"] < before + 3 * 3600

    def test_explicit_iso(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _propose(repo, home, target="profile.worker-a",
                     key="compression.threshold", value=0.42,
                     expires="2030-01-02T03:04:05")
        assert r.returncode == 0, r.stderr
        rec = _ttl(repo)["entries"][0]
        want = calendar.timegm((2030, 1, 2, 3, 4, 5, 0, 0, 0))
        assert rec["expires_at"] == want

    def test_high_risk_key_has_no_ttl_record(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _propose(repo, home, target="manager.config", key="model.default",
                     value="zai/glm-5.2")
        assert r.returncode == 4, (r.returncode, r.stderr)
        assert _ttl(repo).get("entries", []) == []

    def test_revert_clears_ttl_record(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        _propose(repo, home, target="manager.config", key="compression.threshold",
                 value=0.42)
        assert _ttl(repo)["entries"], "precondition: ttl written"
        r = _run(repo, home, "revert", "--target", "manager.config",
                 "--key", "compression.threshold")
        assert r.returncode == 0, r.stderr
        assert _ttl(repo).get("entries") == []


# ── auto-commit + ledger ────────────────────────────────────────────────────
class TestCommit:
    def test_low_risk_is_committed_and_tree_clean(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
        r = _propose(repo, home, target="profile.worker-a",
                     key="model.context_length", value=1000000)
        assert r.returncode == 0, r.stderr
        head_after = _git(repo, "rev-parse", "HEAD").stdout.strip()
        assert head_after != head_before
        names = _git(repo, "show", "--pretty=", "--name-only", "HEAD").stdout.split()
        assert "config/desired/profiles/worker-a.delta.yaml" in names
        assert "config/changes.jsonl" in names
        # the published commit holds exactly what is on disk -> nothing left dirty
        dirty = _git(repo, "status", "--porcelain", "config").stdout.strip()
        assert dirty == "", dirty

    def test_commit_does_not_sweep_unrelated_changes(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        (repo / "unrelated.txt").write_text("mine\n")
        _git(repo, "add", "unrelated.txt")
        (repo / "other.txt").write_text("untracked\n")
        r = _propose(repo, home, target="profile.worker-a",
                     key="model.context_length", value=1000000)
        assert r.returncode == 0, r.stderr
        names = _git(repo, "show", "--pretty=", "--name-only", "HEAD").stdout.split()
        assert "unrelated.txt" not in names and "other.txt" not in names
        st = _git(repo, "status", "--porcelain").stdout
        assert "A  unrelated.txt" in st and "?? other.txt" in st

    def test_no_commit_flag_leaves_entry_uncommitted(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        r = _propose(repo, home, target="profile.worker-a",
                     key="model.context_length", value=1000000,
                     extra=("--no-commit",))
        assert r.returncode == 0, r.stderr
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head
        assert "1000000" in _delta(repo).read_text()

    def test_autocommit_off_env(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        r = _run(repo, home, "propose", "--target", "profile.worker-a",
                 "--key", "model.context_length", "--value", "1000000",
                 "--actor", "test", "--reason", "unit",
                 extra_env={"CONFIGCTL_AUTOCOMMIT": "0"})
        assert r.returncode == 0, r.stderr
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head
        assert "1000000" in _delta(repo).read_text()

    def test_ledger_records_provenance_and_commit(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _propose(repo, home, target="profile.worker-a",
                 key="model.context_length", value=1000000,
                 actor="ctx-governor", reason="model switch")
        rec = [e for e in _ledger(repo) if e.get("op") == "propose"][-1]
        assert rec["actor"] == "ctx-governor"
        assert rec["reason"] == "model switch"
        assert rec["risk"] == "low"
        assert rec["committed"] is True
        assert rec["commit"]
        # The entry rides INSIDE the commit it would have to name, so `commit` is
        # the commit the publish was based on and `branch` the ref it landed on:
        # (commit, branch) addresses the published commit exactly, and the entry
        # itself is verifiable as the last line of the committed ledger.
        assert rec["commit"] == head_before
        assert rec["branch"] == _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        committed = json.loads(_git(repo, "show", "HEAD:config/changes.jsonl")
                               .stdout.strip().splitlines()[-1])
        assert committed == rec

    def test_ledger_entry_survives_non_git_repo(self, tmp_path):
        repo, home = _mk_repo(tmp_path, git=False), _mk_home(tmp_path)
        r = _propose(repo, home, target="profile.worker-a",
                     key="model.context_length", value=1000000)
        assert r.returncode == 0, r.stderr
        assert _ledger(repo)[-1]["committed"] is False
        assert "1000000" in _delta(repo).read_text()


# ── batch publish (`commit`) for the all-profile sweeps ─────────────────────
class TestBatchCommit:
    def test_deferred_proposals_publish_as_one_commit(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
        for profile, value in (("worker-a", 1000000), ("worker-b", 200000)):
            (home / ".hermes" / "profiles" / profile).mkdir(parents=True, exist_ok=True)
            (home / ".hermes" / "profiles" / profile / "config.yaml").write_text(
                "model:\n  default: deepseek/deepseek-flash\n")
            r = _propose(repo, home, target=f"profile.{profile}",
                         key="model.context_length", value=value,
                         extra=("--no-commit",))
            assert r.returncode == 0, r.stderr
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_before

        r = _run(repo, home, "commit", "--message", "configctl: governor sweep")
        assert r.returncode == 0, r.stderr

        head_after = _git(repo, "rev-parse", "HEAD").stdout.strip()
        assert head_after != head_before
        names = _git(repo, "show", "--pretty=", "--name-only", "HEAD").stdout.split()
        assert "config/desired/profiles/worker-a.delta.yaml" in names
        assert "config/desired/profiles/worker-b.delta.yaml" in names
        assert "config/changes.jsonl" in names
        # the batch backfills the deferred entries, so nothing stays "pending"
        assert all(e["committed"] is True
                   for e in _ledger(repo) if e.get("op") == "propose")
        assert _git(repo, "status", "--porcelain", "config").stdout.strip() == ""
        # exactly one commit for the whole sweep
        assert _git(repo, "rev-list", "--count",
                    f"{head_before}..{head_after}").stdout.strip() == "1"

    def test_commit_with_nothing_pending_is_a_noop(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        r = _run(repo, home, "commit")
        assert r.returncode == 0, r.stderr
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head


# ── the shared client the governors import ─────────────────────────────────
class TestClient:
    """The governors' only write path: `configctl_client` (no live writes)."""

    @staticmethod
    def _client(monkeypatch, repo, home):
        sys.path.insert(0, str(REPO / "scripts" / "engine"))
        import configctl_client
        monkeypatch.setenv("CONFIGCTL_BIN", str(CONFIGCTL))
        monkeypatch.setenv("CONFIGCTL_REPO", str(repo))
        monkeypatch.setenv("CONFIGCTL_HOME", str(home))
        return configctl_client

    def test_propose_records_through_configctl(self, tmp_path, monkeypatch):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        client = self._client(monkeypatch, repo, home)
        res = client.propose("profile.worker-a", "compression.threshold", 0.42,
                             actor="compression_growth_governor", reason="unit",
                             expires_hours=168)
        assert res.ok, res.message
        assert "0.42" in _delta(repo).read_text()
        rec = _ttl(repo)["entries"][0]
        assert rec["expires_at"] > time.time() + 167 * 3600

    def test_missing_configctl_is_a_loud_refusal(self, tmp_path, monkeypatch):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        client = self._client(monkeypatch, repo, home)
        monkeypatch.setenv("CONFIGCTL_BIN", str(tmp_path / "nope" / "configctl.py"))
        res = client.propose("profile.worker-a", "compression.threshold", 0.42,
                             actor="unit", reason="unit")
        assert res.ok is False and res.code == 127
        assert not _delta(repo).exists(), "a failed propose must not write"

    def test_deferred_then_commit_round_trip(self, tmp_path, monkeypatch):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        client = self._client(monkeypatch, repo, home)
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        assert client.pending() == 0
        for value in (0.41, 0.42):
            assert client.propose("profile.worker-a", "compression.threshold", value,
                                  actor="unit", reason="unit", commit=False).ok
        assert client.pending() == 2
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head
        assert client.commit_pending("configctl: unit sweep").ok
        assert client.pending() == 0
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() != head
        assert client.commit_pending() is None      # nothing left to publish


# ── risky -> PR branch ──────────────────────────────────────────────────────
class TestRiskyGoesToBranch:
    def test_high_risk_never_touches_current_branch(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        state_before = (repo / "config" / "desired" / "state.json").read_text() \
            if (repo / "config" / "desired" / "state.json").exists() else ""
        r = _propose(repo, home, target="manager.config", key="model.default",
                     value="zai/glm-5.2", reason="risky bump")
        assert r.returncode == 4, (r.returncode, r.stderr)
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head
        state_after = (repo / "config" / "desired" / "state.json").read_text() \
            if (repo / "config" / "desired" / "state.json").exists() else ""
        assert state_after == state_before, "working tree must be untouched"
        assert _git(repo, "status", "--porcelain").stdout.strip() == ""

        branches = _git(repo, "for-each-ref", "--format=%(refname)",
                        "refs/heads/configctl/").stdout.split()
        assert len(branches) == 1, branches
        names = _git(repo, "show", "--pretty=", "--name-only", branches[0]).stdout.split()
        assert "config/desired/state.json" in names

    def test_high_risk_prints_pr_ready_handoff(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _propose(repo, home, target="manager.config", key="model.default",
                     value="zai/glm-5.2")
        out = r.stdout + r.stderr
        assert "PR-READY" in out
        assert "configctl/propose/" in out
        # the body an operator pastes is in the commit message itself
        branch = _git(repo, "for-each-ref", "--format=%(refname:short)",
                      "refs/heads/configctl/").stdout.split()[0]
        msg = _git(repo, "log", "-1", "--pretty=%B", branch).stdout
        assert "model.default" in msg and "zai/glm-5.2" in msg

    def test_high_risk_same_key_updates_the_same_branch(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        _propose(repo, home, target="manager.config", key="model.default", value="a/1")
        first = _git(repo, "for-each-ref", "--format=%(refname:short)",
                     "refs/heads/configctl/").stdout.split()[0]
        _propose(repo, home, target="manager.config", key="model.default", value="b/2")
        branches = _git(repo, "for-each-ref", "--format=%(refname:short)",
                        "refs/heads/configctl/").stdout.split()
        assert branches == [first]
        msg = _git(repo, "log", "-1", "--pretty=%B", first).stdout
        assert "b/2" in msg

    def test_high_risk_without_git_refuses_without_writing(self, tmp_path):
        repo, home = _mk_repo(tmp_path, git=False), _mk_home(tmp_path)
        r = _propose(repo, home, target="manager.config", key="model.default",
                     value="zai/glm-5.2")
        assert r.returncode == 5, (r.returncode, r.stderr)
        assert not (repo / "config" / "desired" / "state.json").exists()
        assert _ledger(repo) == []

    def test_high_risk_ledger_entry_travels_with_the_branch(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        _propose(repo, home, target="manager.config", key="model.default", value="a/1")
        branch = _git(repo, "for-each-ref", "--format=%(refname:short)",
                      "refs/heads/configctl/").stdout.split()[0]
        ledger_txt = _git(repo, "show", f"{branch}:config/changes.jsonl").stdout
        assert '"op": "propose"' in ledger_txt and '"risk": "high"' in ledger_txt
        assert not (repo / "config" / "changes.jsonl").exists()


# ── value-level secret guard (plumbing commits bypass git hooks) ────────────
class TestSecretGuard:
    def test_secret_shaped_value_refused(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        # Assembled, never written as one literal: it is a shape, not a key, and a
        # committed nsec-shaped literal trips the fleet's own literal gate.
        nsec_shaped = "nsec1" + "q" * 54
        r = _propose(repo, home, target="manager.config",
                     key="compression.threshold",
                     value=nsec_shaped)
        assert r.returncode == 6, (r.returncode, r.stderr)
        assert _ledger(repo) == []

    def test_numeric_value_still_accepted(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _propose(repo, home, target="manager.config", key="compression.threshold",
                     value="0.41")
        assert r.returncode == 0, r.stderr


# ── the proposal is only real once it renders (apply/drift round trip) ──────
class TestRender:
    def test_apply_renders_profile_proposal_to_live(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        _propose(repo, home, target="profile.worker-a",
                 key="model.context_length", value=1000000)
        assert _run(repo, home, "drift", "--target", "profile.worker-a",
                    "--json").returncode == 1
        r = _run(repo, home, "apply", "--target", "profile.worker-a")
        assert r.returncode == 0, r.stderr
        live = (home / ".hermes" / "profiles" / "worker-a" / "config.yaml").read_text()
        assert "context_length: 1000000" in live
        assert _run(repo, home, "drift", "--target", "profile.worker-a").returncode == 0

    def test_drift_json_names_the_key(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        _propose(repo, home, target="profile.worker-a",
                 key="model.context_length", value=1000000)
        out = _run(repo, home, "drift", "--target", "profile.worker-a", "--json").stdout
        assert "model.context_length" in out


# ── the converted self-modifiers must never shell out to `hermes config set` ─
class TestNoImperativeWrites:
    """Plan §4.3 — self-modifiers PROPOSE; none of them writes live config.

    Scope note (P3, 2026-09-23): the card named four targets. Three are the
    converted engines below. The fourth, `adaptive_model_tuner.py`, no longer
    exists — it was retired with the percentile tier router (ADR-011) and its
    `hermes config set` path went with it, so there is nothing left to convert.
    That absence is asserted here so a future re-add of the name cannot
    reintroduce an uncontrolled config writer.

    The sweep covers every runtime (non-test) python file under `scripts/`, not
    just the three names: a self-modifier that moves or is renamed must still
    fail this gate. `ALLOWLIST` is deliberately empty — an exemption has to be
    an explicit, reviewable edit here.

    Known limit (round-2 review): a pair assembled by string concatenation or an
    f-string (`"config " + "set"`) is not a literal sequence and is not caught.
    The AST tier covers the realistic spellings — tuple/list constants, unpacked
    constants, inline argv lists — and the anti-vacuity test pins that down.
    """

    CONVERTED = ("dynamic_context_length_governor", "compression_growth_governor",
                 "compression_cost_governor")
    RETIRED = ("adaptive_model_tuner", "threshold_tracker")
    ALLOWLIST: tuple[str, ...] = ()
    # The gate must not depend on ONE argv spelling: a config writer can reach
    # `hermes config set` through a tuple, an unpacked constant, a concatenation
    # or an f-string. So the source is scanned twice — once for the raw literal
    # forms, once with an AST walk over every literal list/tuple argv in the
    # file (which catches the unpacked/aliased spellings the substring scan
    # misses).
    RAW_PATTERNS = ('"config", "set"', "'config', 'set'",
                    '"hermes config set"', "'hermes config set'")
    ARGV_PAIRS = (("config", "set"),)          # the write itself: every literal
    CALL_ARG_PAIRS = (("hermes", "config"),)   # weaker: call arguments only

    @staticmethod
    def _runtime_py() -> list[Path]:
        return [p for p in sorted((REPO / "scripts").rglob("*.py"))
                if not p.name.startswith("test_") and p.name != "conftest.py"
                and "__pycache__" not in p.parts]

    @staticmethod
    def _argv_offenders(path: Path) -> list[str]:
        """Literal-argv token pairs in *path* that spell a config write.

        Two tiers, so unrelated literals cannot trip the gate: the ``config`` +
        ``set`` pair is the write itself and is scanned in EVERY literal sequence
        (the unpacked-constant spelling lives outside any call), while the weaker
        ``hermes`` + ``config`` pair is only scanned inside call arguments.
        """
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            return ["unparseable-source"]
        found = []

        def words_of(node) -> set:
            return {e.value for e in node.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)}

        for node in ast.walk(tree):
            if isinstance(node, (ast.List, ast.Tuple)):
                words = words_of(node)
                found += [f"{a}+{b}" for a, b in TestNoImperativeWrites.ARGV_PAIRS
                          if a in words and b in words]
            elif isinstance(node, ast.Call):
                args = [*node.args, *(kw.value for kw in node.keywords)]
                for arg in args:
                    if not isinstance(arg, (ast.List, ast.Tuple)):
                        continue
                    words = words_of(arg)
                    found += [f"{a}+{b}"
                              for a, b in TestNoImperativeWrites.CALL_ARG_PAIRS
                              if a in words and b in words]
        return sorted(set(found))

    @classmethod
    def _scan_file(cls, path: Path) -> list[str]:
        """Every reason *path* fails the gate (raw spellings + literal argv)."""
        text = path.read_text()
        found = [f"raw {pat}" for pat in cls.RAW_PATTERNS if pat in text]
        found += [f"argv {o}" for o in cls._argv_offenders(path)]
        return sorted(set(found))

    def test_no_runtime_script_spawns_hermes_config_set(self):
        offenders = []
        for p in self._runtime_py():
            rel = str(p.relative_to(REPO))
            if rel in self.ALLOWLIST:
                continue
            offenders += [f"{rel}: {why}" for why in self._scan_file(p)]
        assert offenders == []

    def test_converted_engines_never_invoke_the_hermes_binary(self):
        """Conversion means: no hermes CLI reference at all, not just one argv."""
        for name in self.CONVERTED:
            text = (REPO / "scripts" / "engine" / f"{name}.py").read_text()
            assert '"hermes"' not in text and "'hermes'" not in text, name

    def test_the_ratchet_catches_the_shapes_it_claims_to(self, tmp_path):
        """Anti-vacuity: a NEW uncontrolled writer must fail this gate.

        The previous gate only grepped the literal argv pair, so an unpacked
        constant (`[*CFG, ...]`) walked through it. These probes go through the
        SAME per-file scan the sweep uses, in spellings the raw grep misses.
        """
        probe = tmp_path / "probe.py"
        probe.write_text(
            "import subprocess\n"
            "CFG = ('hermes','--profile','p','config','set')\n"
            "def go(name, value):\n"
            "    subprocess.run([*CFG, 'compression.threshold', str(value)])\n")
        scan = self._scan_file(probe)
        assert any("config+set" in why for why in scan), scan
        inline = tmp_path / "inline.py"
        inline.write_text(
            "subprocess.run([\"hermes\", 'config', 'set', \"k\", \"v\"])\n")
        scan = self._scan_file(inline)
        assert any("config+set" in why for why in scan), scan
        assert any("hermes+config" in why for why in scan), scan
        # Round-4 review claimed a name-bound argv list walks through the gate.
        # It does not: the raw tier sees the pair wherever it is spelled, and the
        # AST tier sees the literal itself. Pinned here so the claim stays settled.
        named = tmp_path / "named.py"
        named.write_text(
            "import subprocess\n"
            "def go():\n"
            "    cmd = ['hermes','config','set']\n"
            "    subprocess.run([*cmd, 'compression.threshold', '0.4'])\n")
        scan = self._scan_file(named)
        assert any("config+set" in why for why in scan), scan

    def test_converted_engines_route_through_the_client(self):
        for name in self.CONVERTED:
            p = REPO / "scripts" / "engine" / f"{name}.py"
            assert p.exists(), p
            text = p.read_text()
            assert "configctl_client" in text, p
            assert "import subprocess" not in text, p

    def test_retired_self_modifiers_are_gone(self):
        for name in self.RETIRED:
            p = REPO / "scripts" / "engine" / f"{name}.py"
            assert not p.exists(), (
                f"{name}.py is retired (ADR-011); re-adding that name re-adds a "
                f"config writer outside configctl")


# ── rework driven by the cold cross-family review (2026-09-23) ──────────────
# Findings verified against the code, not taken on faith:
#  * [blocking] a failed publish must not leave a ledger that claims a commit;
#  * [blocking] publish() must not move a ref that moved underneath it (CAS);
#  * [minor] the batch commit must not sweep another agent's dirty files;
#  * [minor] a same-key collision between two governors must be LOUD;
#  * [minor] exit 4 (PR-ready) must not be reported as a failure by the client.
class _InProc:
    """Import configctl in-process (env-pinned) so publish() can be made to fail.

    A publish failure has no CLI-level trigger: git plumbing either works or the
    tree is corrupt. Patching the module symbol is the honest way to test what
    happens *after* a failed publish.
    """

    @staticmethod
    def load(monkeypatch, repo: Path, home: Path):
        import importlib.util
        monkeypatch.setenv("CONFIGCTL_REPO", str(repo))
        monkeypatch.setenv("CONFIGCTL_HOME", str(home))
        spec = importlib.util.spec_from_file_location("configctl_under_test", CONFIGCTL)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


class TestPublishIntegrity:
    def test_failed_publish_leaves_the_ledger_uncommitted(self, tmp_path, monkeypatch,
                                                          capsys):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        cc = _InProc.load(monkeypatch, repo, home)
        monkeypatch.setattr(cc, "publish", lambda *a, **k: None)
        rc = cc.main(["propose", "--target", "profile.worker-a", "--key",
                      "compression.threshold", "--value", "0.42",
                      "--actor", "unit", "--reason", "unit"])
        assert rc == 0, capsys.readouterr().err
        (entry,) = _ledger(repo)
        assert entry["committed"] is False
        assert entry["commit"] is None and entry["branch"] is None
        assert "commit failed" in capsys.readouterr().err
        # the desired state is still recorded: `apply` renders from it
        assert "threshold: 0.42" in _delta(repo).read_text()

    def test_publish_refuses_a_ref_that_moved_underneath_it(self, tmp_path, monkeypatch):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        cc = _InProc.load(monkeypatch, repo, home)
        stale = cc.head_sha()
        (repo / "config" / "policy" / "risk.json").write_text('{"version": 1}')
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "concurrent reconciler commit")
        moved = cc.head_sha()
        assert moved and moved != stale
        assert cc.publish({"config/desired/x.json": "{}\n"}, "stale publish",
                          base=stale) is None
        assert cc.head_sha() == moved      # the concurrent commit was not clobbered

    def test_commit_failure_keeps_the_pending_ledger_honest(self, tmp_path, monkeypatch,
                                                            capsys):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        cc = _InProc.load(monkeypatch, repo, home)
        assert cc.main(["propose", "--target", "profile.worker-a", "--key",
                        "compression.threshold", "--value", "0.41", "--actor", "unit",
                        "--reason", "unit", "--no-commit"]) == 0
        before = (repo / "config" / "changes.jsonl").read_text()
        monkeypatch.setattr(cc, "publish", lambda *a, **k: None)
        assert cc.main(["commit"]) == 1
        assert "commit failed" in capsys.readouterr().err
        assert (repo / "config" / "changes.jsonl").read_text() == before
        assert _ledger(repo)[0]["committed"] is False

    def test_commit_does_not_clobber_a_concurrent_ledger_write(self, tmp_path,
                                                               monkeypatch):
        """A propose that lands during the commit must survive the write-back."""
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        cc = _InProc.load(monkeypatch, repo, home)
        assert cc.main(["propose", "--target", "profile.worker-a", "--key",
                        "compression.threshold", "--value", "0.41", "--actor",
                        "unit", "--reason", "unit", "--no-commit"]) == 0
        real_publish = cc.publish

        def _publish_then_concurrent_propose(payload, message, **kwargs):
            sha = real_publish(payload, message, **kwargs)
            assert cc.main(["propose", "--target", "profile.worker-a", "--key",
                            "compression.threshold", "--value", "0.44", "--actor",
                            "other_governor", "--reason", "concurrent",
                            "--no-commit"]) == 0
            return sha

        monkeypatch.setattr(cc, "publish", _publish_then_concurrent_propose)
        assert cc.main(["commit"]) == 0
        entries = [e for e in _ledger(repo) if e.get("op") == "propose"]
        assert len(entries) == 2, entries                      # nothing clobbered
        assert [e["actor"] for e in entries] == ["unit", "other_governor"]
        assert entries[0]["committed"] is True                 # ours is stamped
        assert entries[1]["committed"] is False                # theirs stays pending


class TestCommitScope:
    def test_batch_commit_leaves_another_agents_files_alone(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        foreign = repo / "config" / "desired" / "profiles" / "foreign.delta.yaml"
        foreign.write_text("profile: foreign\ncompression:\n  threshold: 0.9\n")
        r = _propose(repo, home, target="profile.worker-a",
                     key="compression.threshold", value=0.42,
                     extra=("--no-commit",))
        assert r.returncode == 0, r.stderr
        c = _run(repo, home, "commit")
        assert c.returncode == 0, c.stderr
        names = _git(repo, "show", "--pretty=", "--name-only", "HEAD").stdout.split()
        assert "config/desired/profiles/worker-a.delta.yaml" in names, names
        assert "config/desired/profiles/foreign.delta.yaml" not in names, names
        assert foreign.exists()
        status = _git(repo, "status", "--porcelain").stdout
        assert "foreign.delta.yaml" in status, status

    def test_batch_commit_without_pending_proposals_is_a_noop(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        r = _run(repo, home, "commit")
        assert r.returncode == 0, r.stderr
        assert "nothing to commit" in r.stdout
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head


class TestCollisionIsLoud:
    """Two governors drive `compression.threshold`; last-writer-wins must be seen."""

    def test_a_second_actor_on_the_same_key_is_reported(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        _propose(repo, home, target="profile.worker-a", key="compression.threshold",
                 value=0.41, actor="compression_cost_governor")
        r = _propose(repo, home, target="profile.worker-a", key="compression.threshold",
                     value=0.45, actor="compression_growth_governor")
        assert r.returncode == 0, r.stderr
        assert "collision" in r.stderr
        assert "compression_cost_governor" in r.stderr

    def test_the_same_actor_is_not_a_collision(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        for value in (0.41, 0.42):
            r = _propose(repo, home, target="profile.worker-a",
                         key="compression.threshold", value=value, actor="unit")
            assert r.returncode == 0, r.stderr
            assert "collision" not in r.stderr, r.stderr

    def test_the_collision_window_is_configurable(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        _propose(repo, home, target="profile.worker-a", key="compression.threshold",
                 value=0.41, actor="other_governor")
        r = _propose(repo, home, target="profile.worker-a", key="compression.threshold",
                     value=0.42, actor="unit", extra=())
        assert "collision" in r.stderr
        args = ["propose", "--target", "profile.worker-a", "--key",
                "compression.threshold", "--value", "0.43", "--actor", "unit",
                "--reason", "unit"]
        off = _run(repo, home, *args, extra_env={"CONFIGCTL_COLLISION_WINDOW_S": "0"})
        assert off.returncode == 0, off.stderr
        assert "collision" not in off.stderr


class TestSecretGuardMessage:
    def test_refusal_names_the_shape_without_echoing_the_value(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        shaped = "sk-" + "A" * 32
        r = _propose(repo, home, target="manager.config",
                     key="compression.threshold", value=shaped)
        assert r.returncode == 6, (r.returncode, r.stderr)
        assert "secret-shaped" in r.stderr
        assert shaped not in (r.stdout + r.stderr)     # never echoed back
        assert _ledger(repo) == []


class TestClientPrReady:
    def test_exit_4_is_pr_ready_not_a_failure(self, tmp_path, monkeypatch):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        client = TestClient._client(monkeypatch, repo, home)
        res = client.Result(False, 4, "PR-READY", "")
        assert res.pr_ready is True and res.ok is False
        assert res.code == 4
        assert client.Result(False, 2, "", "not managed").pr_ready is False
