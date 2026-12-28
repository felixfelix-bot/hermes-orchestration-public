#!/usr/bin/env python3
"""Tests for configctl file-level desired state (P1, plan §4.1).

Covers: whole-file router targets, per-profile base+delta render, cron desired
jobs, systemd drop-ins (text), kanban board registry, authority=live targets.

Run: /usr/bin/python3 -m pytest scripts/governance/test_configctl_files.py -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIGCTL = HERE / "configctl.py"
PY = sys.executable


def _load():
    spec = importlib.util.spec_from_file_location("configctl_files_mod", CONFIGCTL)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cc = _load()


# ── fixtures ────────────────────────────────────────────────────────────────
MANAGED = {
    "version": 1,
    "deny_patterns": ["**api_key**", "**token**"],
    "targets": {
        "manager.config": {"path": "~/.hermes/config.yaml", "format": "yaml"},
    },
    "managed_keys": {"manager.config": ["model.*"]},
    "file_targets": {
        "router.model_context_registry": {
            "desired": "config/desired/router/model_context_registry.json",
            "live": "~/.hermes/bot/model_context_registry.json",
            "format": "json", "mode": "exact",
            "authority": "repo", "risk": "high",
        },
        "router.pressure_policy": {
            "desired": "config/desired/router/pressure_policy.json",
            "live": "~/.hermes/bot/pressure_policy.json",
            "format": "json", "mode": "subset",
            "ignore": ["updated_at", "samples_used"],
            "authority": "repo", "risk": "low",
        },
        "router.reviewer_pool": {
            "desired": "config/desired/router/reviewer_pool.json",
            "live": "~/.hermes/bot/reviewer_pool.json",
            "format": "json", "mode": "exact",
            "authority": "live", "risk": "low",
        },
        "cron.jobs": {
            "desired": "config/desired/cron/jobs.desired.json",
            "live": "~/.hermes/profiles/manager/cron/jobs.json",
            "format": "json", "mode": "cron",
            "authority": "repo", "risk": "high", "report_undeclared": True,
        },
    },
    "file_trees": {
        "systemd.user": {
            "desired_dir": "config/desired/systemd",
            "live_dir": "~/.config/systemd/user",
            "live_pattern": "{relpath}",
            "live_glob": "*.d/*.conf",
            "format": "text", "mode": "exact",
            "authority": "repo", "risk": "high",
        },
        "kanban.boards": {
            "desired_dir": "config/desired/kanban/boards",
            "live_dir": "~/.hermes/kanban/boards",
            "live_pattern": "{stem}/board.json",
            "live_glob": "*/board.json",
            "desired_for_live": "{stem}.json",
            "format": "json", "mode": "registry",
            "report_undeclared": True,
            "authority": "repo", "risk": "high",
        },
    },
    "profile_config": {
        "base": "config/desired/base/config.yaml",
        "deltas_dir": "config/desired/profiles",
        "live_dir": "~/.hermes/profiles",
        "managed_keys": ["model.*", "compression.**", "agent.max_turns"],
        "authority": "repo", "risk": "high",
    },
}

RISK = {
    "version": 1,
    "high_risk_patterns": ["cron.**", "systemd.**", "boards.**"],
    "low_risk_patterns": ["compression.threshold"],
    "default_risk": "high",
}


def _w(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _mk_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _w(repo / "config" / "policy" / "managed.json", json.dumps(MANAGED, indent=2))
    _w(repo / "config" / "policy" / "risk.json", json.dumps(RISK, indent=2))
    # whole-file desired state
    _w(repo / "config" / "desired" / "router" / "model_context_registry.json",
       json.dumps({"glm-5.2": 1048576, "deepseek-flash": 1048576}, indent=2))
    _w(repo / "config" / "desired" / "router" / "pressure_policy.json",
       json.dumps({"escalate_amber_pct": 60.9, "escalate_red_pct": 95.0}, indent=2))
    _w(repo / "config" / "desired" / "router" / "reviewer_pool.json",
       json.dumps({"reviewers": ["worker-reviewer-glm"], "require_cross_family": True}, indent=2))
    # cron desired
    _w(repo / "config" / "desired" / "cron" / "jobs.desired.json", json.dumps({
        "jobs": {
            "df828ede38b6": {"name": "provider-probe", "schedule": "*/10 * * * *",
                             "no_agent": True, "enabled": True},
        }
    }, indent=2))
    # systemd drop-in (text)
    _w(repo / "config" / "desired" / "systemd" / "zai-proxy.service.d" / "spend-cap.conf",
       "[Service]\nEnvironment=SPEND_CAP=25\n")
    # boards registry
    _w(repo / "config" / "desired" / "kanban" / "boards" / "admin.json",
       json.dumps({"slug": "admin", "name": "Admin", "repo": "hermes-orchestration",
                   "archived": False}))
    # per-profile base + delta
    _w(repo / "config" / "desired" / "base" / "config.yaml",
       "model:\n  provider: zai\n  base_url: http://localhost:9099\ncompression:\n  threshold: 0.35\n")
    _w(repo / "config" / "desired" / "profiles" / "worker-admin.delta.yaml",
       "profile: worker-admin\nmodel:\n  default: deepseek-flash\nagent:\n  max_turns: 60\n")
    return repo


def _mk_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    _w(home / ".hermes" / "config.yaml", "model:\n  default: deepseek/deepseek-flash\n")
    # live router files
    _w(home / ".hermes" / "bot" / "model_context_registry.json",
       json.dumps({"deepseek-flash": 1048576, "glm-5.2": 1048576}, indent=4))
    _w(home / ".hermes" / "bot" / "pressure_policy.json",
       json.dumps({"escalate_amber_pct": 60.9, "escalate_red_pct": 95.0,
                   "updated_at": 1790000000, "samples_used": 448}, indent=2))
    _w(home / ".hermes" / "bot" / "reviewer_pool.json",
       json.dumps({"reviewers": ["worker-reviewer-glm", "worker-reviewer-ds"],
                   "require_cross_family": True}, indent=2))
    # live cron job (enabled flips to false -> drift)
    _w(home / ".hermes" / "profiles" / "manager" / "cron" / "jobs.json", json.dumps({
        "jobs": [{
            "id": "df828ede38b6", "name": "provider-probe", "enabled": False,
            "no_agent": True, "script": None,
            "schedule": {"kind": "cron", "expr": "*/10 * * * *", "display": "*/10 * * * *"},
        }]
    }, indent=2))
    # live systemd drop-in, extra blank line + trailing space (normalises equal)
    _w(home / ".config" / "systemd" / "user" / "zai-proxy.service.d" / "spend-cap.conf",
       "[Service]\nEnvironment=SPEND_CAP=25\n\n")
    # live board: declared board differs (repo), plus an undeclared board
    _w(home / ".hermes" / "kanban" / "boards" / "admin" / "board.json",
       json.dumps({"slug": "admin", "name": "Admin", "repo": None, "archived": False}))
    _w(home / ".hermes" / "kanban" / "boards" / "newboard" / "board.json",
       json.dumps({"slug": "newboard", "name": "New", "repo": None, "archived": False}))
    # live profile config
    _w(home / ".hermes" / "profiles" / "worker-admin" / "config.yaml",
       "model:\n  default: deepseek-flash\n  provider: zai\n  base_url: http://localhost:9099\n"
       "  context_length: 1048576\nagent:\n  max_turns: 60\n"
       "compression:\n  threshold: 0.35\nterminal:\n  backend: local\n")
    return home


def _run(repo: Path, home: Path, *args: str):
    env = dict(os.environ, CONFIGCTL_REPO=str(repo), CONFIGCTL_HOME=str(home))
    return subprocess.run([PY, str(CONFIGCTL), *args], env=env, capture_output=True, text=True)


class TestFilesCommand:
    """`configctl files` must survive a tree whose live_glob is a LIST.

    Real managed.json declares an audit-list glob for systemd
    (`*.service`, `*.timer`, ..., `*.d/*.conf`); op_files concatenated it
    straight onto the live dir and raised TypeError, so the whole inventory
    command was dead against the real policy.
    """

    def test_files_reports_tree_with_list_glob(self, tmp_path):
        repo = _mk_repo(tmp_path)
        m = json.loads((repo / "config" / "policy" / "managed.json").read_text())
        m["file_trees"]["systemd.user"]["live_glob"] = [
            "*.service", "*.timer", "*.d/*.conf"]
        _w(repo / "config" / "policy" / "managed.json", json.dumps(m, indent=2))
        home = _mk_home(tmp_path)
        r = _run(repo, home, "files")
        assert r.returncode == 0, r.stderr
        assert "systemd.user" in r.stdout
        assert "*.d/*.conf" in r.stdout
        j = _run(repo, home, "files", "--json")
        assert j.returncode == 0, j.stderr
        rows = {row["target"]: row for row in json.loads(j.stdout)}
        assert "*.service" in rows["systemd.user"]["live"]

    def test_files_reports_profile_root(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "files", "--json")
        assert r.returncode == 0, r.stderr
        rows = {row["target"]: row for row in json.loads(r.stdout)}
        row = rows["profile_config"]
        assert row["mode"] == "profiles(base+delta)"
        assert "config/desired/base/config.yaml" in row["desired"]


class TestUnreadableLive:
    """A torn write by a live governor must not kill the inventory/seed run.

    Live 2026-09-23: ``~/.hermes/bot/adaptive_max_in_progress.json`` is present
    but not valid JSON, and a bare ``configctl seed`` died with a
    JSONDecodeError traceback before it reached ``router.*``/``systemd`` — i.e.
    one corrupt runtime file made the whole P1 layer unusable.
    """

    def _corrupt(self, home: Path) -> None:
        # truncated write: valid prefix, no closing brace
        (home / ".hermes" / "bot" / "pressure_policy.json").write_text(
            '{"escalate_amber_pct": 60.9,')

    def test_seed_reports_unreadable_live_and_continues(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        self._corrupt(home)
        r = _run(repo, home, "seed")
        msg = r.stdout + r.stderr
        assert r.returncode == 1, msg
        assert "unreadable" in msg.lower()
        assert "router.pressure_policy" in msg
        # the remaining declared targets were still seeded
        assert (repo / "config" / "desired" / "router" /
                "model_context_registry.json").exists()

    def test_drift_flags_unreadable_live_instead_of_traceback(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        self._corrupt(home)
        r = _run(repo, home, "drift")
        assert r.returncode == 1
        assert "unreadable_live" in r.stdout
        assert "Traceback" not in r.stderr

    def test_apply_does_not_touch_unreadable_live(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        self._corrupt(home)
        before = (home / ".hermes" / "bot" / "pressure_policy.json").read_text()
        r = _run(repo, home, "apply", "--files-only", "--target", "router.pressure_policy")
        assert "Traceback" not in r.stderr
        assert (home / ".hermes" / "bot" / "pressure_policy.json").read_text() == before


# ── pure compare helpers ────────────────────────────────────────────────────
class TestCompare:
    def test_json_compare_ignores_key_order_and_whitespace(self):
        a = {"b": 1, "a": [1, 2]}
        b = {"a": [1, 2], "b": 1}
        assert cc.semantic_equal(a, b)
        assert not cc.semantic_equal({"a": [1, 2]}, {"a": [2, 1]})

    def test_text_compare_normalises_trailing_whitespace(self):
        assert cc.normalized_text("a=1  \n\n") == cc.normalized_text("a=1\n")

    def test_flatten_keys(self):
        flat = dict(cc.flatten({"a": {"b": 1}, "c": [1, {"d": 2}]}))
        assert flat["a.b"] == 1 and flat["c.1.d"] == 2

    def test_ignore_globs(self):
        assert cc.is_ignored("updated_at", ["updated_at"])
        assert cc.is_ignored("a.updated_at", ["**updated_at**"])
        assert not cc.is_ignored("escalate_amber_pct", ["updated_at"])


# ── spec expansion ──────────────────────────────────────────────────────────
class TestSpecs:
    def test_file_targets_expand(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        specs = cc.load_file_specs(repo, str(home), managed=MANAGED)
        assert "router.model_context_registry" in specs
        assert specs["router.model_context_registry"]["mode"] == "exact"
        # tree expands to per-file entries with {stem} live mapping
        boards = [k for k in specs if k.startswith("kanban.boards:")]
        assert boards == ["kanban.boards:admin"]
        assert specs["kanban.boards:admin"]["live"].endswith("boards/admin/board.json")
        # profiles expand to profile.<name>
        assert "profile.worker-admin" in specs
        assert specs["profile.worker-admin"]["live"].endswith("profiles/worker-admin/config.yaml")
        assert specs["profile.worker-admin"]["mode"] == "subset"
        assert specs["profile.worker-admin"]["desired"] == "config/desired/profiles/worker-admin.delta.yaml"


# ── drift ───────────────────────────────────────────────────────────────────
class TestFileDrift:
    def test_files_command_lists_targets(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "files")
        assert r.returncode == 0, r.stderr
        assert "router.model_context_registry" in r.stdout
        assert "kanban.boards:admin" in r.stdout
        assert "profile.worker-admin" in r.stdout

    def test_exact_json_drift_is_order_insensitive(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "drift")
        # registry: same mapping, different order + indent -> NOT drift
        assert "router.model_context_registry" not in r.stdout
        # suite still exits 1 for the real drifts below
        assert r.returncode == 1

    def test_subset_mode_ignores_undeclared_and_ignored_keys(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "drift", "--target", "router.pressure_policy")
        assert r.returncode == 0, r.stdout
        assert "no drift" in r.stdout.lower()

    def test_subset_mode_detects_declared_key_change(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        live = home / ".hermes" / "bot" / "pressure_policy.json"
        doc = json.loads(live.read_text())
        doc["escalate_red_pct"] = 99.5
        live.write_text(json.dumps(doc))
        r = _run(repo, home, "drift", "--target", "router.pressure_policy")
        assert r.returncode == 1
        assert "escalate_red_pct" in r.stdout

    def test_cron_drift_and_systemd_text_drift(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "drift")
        assert "cron.jobs" in r.stdout and "enabled" in r.stdout
        # systemd differs only by trailing blank line -> no drift
        assert "systemd.user:zai-proxy.service.d/spend-cap.conf" not in r.stdout

    def test_board_registry_drift_and_undeclared_board_is_informational(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "drift")
        assert "kanban.boards:admin" in r.stdout and "repo" in r.stdout
        assert "UNDECLARED kanban.boards:newboard" in r.stdout
        # undeclared boards must not be the cause of a failure
        r2 = _run(repo, home, "drift", "--target", "kanban.boards:newboard")
        assert r2.returncode == 0

    def test_authority_live_is_adopt_pending_not_failure(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "drift", "--target", "router.reviewer_pool")
        assert r.returncode == 0, r.stdout
        assert "ADOPT_PENDING" in r.stdout
        # --strict turns it into a failure
        r2 = _run(repo, home, "drift", "--target", "router.reviewer_pool", "--strict")
        assert r2.returncode == 1

    def test_missing_desired_file_is_drift(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        (repo / "config" / "desired" / "router" / "pressure_policy.json").unlink()
        r = _run(repo, home, "drift", "--target", "router.pressure_policy")
        assert r.returncode == 1
        assert "no_desired" in r.stdout or "NO_DESIRED" in r.stdout

    def test_profile_render_subset_drift(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "drift", "--target", "profile.worker-admin")
        assert r.returncode == 0, r.stdout          # base+delta == live managed keys
        cfg = home / ".hermes" / "profiles" / "worker-admin" / "config.yaml"
        cfg.write_text(cfg.read_text().replace("threshold: 0.35", "threshold: 0.9")
                       if "threshold" in cfg.read_text() else
                       cfg.read_text() + "compression:\n  threshold: 0.9\n")
        r2 = _run(repo, home, "drift", "--target", "profile.worker-admin")
        assert r2.returncode == 1 and "compression.threshold" in r2.stdout

    def test_drift_json_shape(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "drift", "--json")
        doc = json.loads(r.stdout)
        assert "key_drift" in doc and "file_drift" in doc and "adopt_pending" in doc
        names = {d["target"] for d in doc["file_drift"]}
        assert "cron.jobs" in names and "kanban.boards:admin" in names


# ── apply / adopt ───────────────────────────────────────────────────────────
class TestFileApply:
    def test_apply_converges_exact_subset_text_and_cron(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "apply", "--files-only")
        assert r.returncode == 0, r.stderr
        # subset apply must preserve undeclared live keys
        live = json.loads((home / ".hermes" / "bot" / "pressure_policy.json").read_text())
        assert live["updated_at"] == 1790000000
        assert live["escalate_red_pct"] == 95.0
        # cron adapter converged enabled back to true
        jobs = json.loads((home / ".hermes" / "profiles" / "manager" / "cron" / "jobs.json").read_text())
        assert jobs["jobs"][0]["enabled"] is True
        # board field converged
        board = json.loads((home / ".hermes" / "kanban" / "boards" / "admin" / "board.json").read_text())
        assert board["repo"] == "hermes-orchestration"
        # authority=live target untouched by apply
        pool = json.loads((home / ".hermes" / "bot" / "reviewer_pool.json").read_text())
        assert "worker-reviewer-ds" in pool["reviewers"]
        # drift except the live-authority target is now clean
        r2 = _run(repo, home, "drift", "--json")
        doc = json.loads(r2.stdout)
        assert not doc["file_drift"], doc["file_drift"]

    def test_apply_dry_run_writes_nothing(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        before = (home / ".hermes" / "kanban" / "boards" / "admin" / "board.json").read_text()
        assert _run(repo, home, "apply", "--files-only", "--dry-run").returncode == 0
        assert (home / ".hermes" / "kanban" / "boards" / "admin" / "board.json").read_text() == before

    def test_adopt_file_copies_live_into_desired_and_ledgers(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "adopt", "--target", "router.reviewer_pool",
                 "--actor", "test", "--reason", "live is edit-to-taste")
        assert r.returncode == 0, r.stderr
        pool = json.loads((repo / "config" / "desired" / "router" / "reviewer_pool.json").read_text())
        assert "worker-reviewer-ds" in pool["reviewers"]
        ledger = (repo / "config" / "changes.jsonl").read_text()
        assert '"op": "adopt_file"' in ledger
        assert _run(repo, home, "drift", "--target", "router.reviewer_pool").returncode == 0

    def test_adopt_high_risk_file_requires_force(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "adopt", "--target", "router.model_context_registry",
                 "--actor", "test", "--reason", "live wins")
        assert r.returncode == 3
        r2 = _run(repo, home, "adopt", "--target", "router.model_context_registry",
                  "--actor", "test", "--reason", "live wins", "--force")
        assert r2.returncode == 0, r2.stderr

    def test_profile_apply_writes_only_rendered_keys(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        cfg = home / ".hermes" / "profiles" / "worker-admin" / "config.yaml"
        cfg.write_text(cfg.read_text().replace("max_turns: 60", "max_turns: 5"))
        assert _run(repo, home, "apply", "--target", "profile.worker-admin").returncode == 0
        text = cfg.read_text()
        assert "max_turns: 60" in text
        assert "terminal:" in text            # undeclared keys preserved
        assert _run(repo, home, "drift", "--target", "profile.worker-admin").returncode == 0

    def test_seed_file_target_from_live(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        (repo / "config" / "desired" / "router" / "pressure_policy.json").unlink()
        r = _run(repo, home, "seed", "--target", "router.pressure_policy")
        assert r.returncode == 0, r.stderr
        doc = json.loads((repo / "config" / "desired" / "router" / "pressure_policy.json").read_text())
        assert doc["escalate_red_pct"] == 95.0
        assert "updated_at" not in doc        # ignored keys are not seeded as policy

    def test_seed_tree_root_bootstraps_from_live_glob(self, tmp_path):
        """A tree with no committed desired files is bootstrapped from live."""
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        import shutil
        shutil.rmtree(repo / "config" / "desired" / "kanban" / "boards")
        shutil.rmtree(repo / "config" / "desired" / "systemd")
        r = _run(repo, home, "seed", "--target", "kanban.boards", "--target", "systemd.user",
                 "--dry-run")
        assert "admin.json" in r.stdout and "spend-cap.conf" in r.stdout, r.stdout
        assert not (repo / "config" / "desired" / "kanban" / "boards").exists()
        r2 = _run(repo, home, "seed", "--target", "kanban.boards", "--target", "systemd.user")
        assert r2.returncode == 0, r2.stderr
        assert (repo / "config" / "desired" / "kanban" / "boards" / "admin.json").exists()
        assert (repo / "config" / "desired" / "systemd" / "zai-proxy.service.d"
                / "spend-cap.conf").exists()
        # unmatched --target is a usage error, not a silent success
        assert _run(repo, home, "seed", "--target", "nope.nothing").returncode == 2


# ── declared surfaces harder than the happy path (real-fleet shapes) ────────
# The live fleet has: systemd trees with BOTH units and .d/*.conf drop-ins (one
# glob cannot express that), router files a governor owns (repo desired must not
# fight it), profile deltas for profiles that may not exist yet, and a profile
# roster that grows at runtime.
EXT_MANAGED = {
    "version": 1,
    "deny_patterns": ["**api_key**", "**token**", "**secret**", "**password**"],
    "targets": {},
    "managed_keys": {},
    "file_targets": {
        "router.retired_pool": {
            "desired": "config/desired/router/retired_pool.json",
            "live": "~/.hermes/bot/retired_pool.json",
            "format": "json", "mode": "exact", "missing_live": "skip",
            "authority": "repo", "risk": "low",
        },
    },
    "file_trees": {
        "systemd.user": {
            "desired_dir": "config/desired/systemd",
            "live_dir": "~/.config/systemd/user",
            "live_pattern": "{relpath}",
            "live_glob": ["*.service", "*.timer", "*.d/*.conf"],
            "format": "text", "mode": "exact",
            "authority": "repo", "risk": "high", "report_undeclared": True,
        },
    },
    "profile_config": {
        "base": "config/desired/base/config.yaml",
        "deltas_dir": "config/desired/profiles",
        "live_dir": "~/.hermes/profiles",
        "live_glob": "*/config.yaml",
        # delegation.* is managed (kanban t_cf5722c1, hole 1 item 1): the lane pin
        # is non-secret config-as-code, not a live-only hand edit.
        "managed_keys": ["model.*", "compression.**", "agent.max_turns",
                         "delegation.model", "delegation.provider",
                         "delegation.base_url", "delegation.max_concurrent_children"],
        "authority": "repo", "risk": "high", "report_undeclared": True,
    },
}

PROFILE_CFGS = {
    "manager": "model:\n  default: tier/coding-worker\n  provider: zai\n"
               "  base_url: http://localhost:9099\nagent:\n  max_turns: 60\n"
               "compression:\n  threshold: 0.35\n",
    "worker-a": "model:\n  default: deepseek-flash\n  provider: zai\n"
                "  base_url: http://localhost:9099\nagent:\n  max_turns: 60\n"
                "compression:\n  threshold: 0.35\n",
    "worker-b": "model:\n  default: tier/coding-worker\n  provider: zai\n"
                "  base_url: http://localhost:9099\n  context_length: 1048576\n"
                "agent:\n  max_turns: 60\ncompression:\n  threshold: 0.35\n",
}


def _mk_ext_repo(tmp_path: Path, *, profiles=("worker-a",)) -> Path:
    repo = tmp_path / "repo"
    _w(repo / "config" / "policy" / "managed.json", json.dumps(EXT_MANAGED, indent=2))
    _w(repo / "config" / "policy" / "risk.json", json.dumps(RISK, indent=2))
    for p in profiles:
        _w(repo / "config" / "desired" / "profiles" / f"{p}.delta.yaml",
           f"profile: {p}\nmodel:\n  default: deepseek-flash\n")
    _w(repo / "config" / "desired" / "router" / "retired_pool.json",
       json.dumps({"task_id": "t_dead", "reviewer": "worker-reviewer-glm"}, indent=2))
    _w(repo / "config" / "desired" / "systemd" / "hermes-weekly.service",
       "[Unit]\nDescription=weekly\n")
    _w(repo / "config" / "desired" / "systemd" / "fleet-health.service.d" / "no-buzz.conf",
       "[Service]\nEnvironment=BUZZ=0\n")
    return repo


def _mk_ext_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    for name, text in PROFILE_CFGS.items():
        _w(home / ".hermes" / "profiles" / name / "config.yaml", text)
    _w(home / ".config" / "systemd" / "user" / "hermes-weekly.service",
       "[Unit]\nDescription=weekly\n")
    _w(home / ".config" / "systemd" / "user" / "fleet-health.service.d" / "no-buzz.conf",
       "[Service]\nEnvironment=BUZZ=0\n")
    return home


class TestCronDesiredShape:
    """The cron store is NOT config-shaped: it carries prompts, run history and
    per-job runtime state. Only the declarative scheduling fields may ever reach
    the repo, and the live roster is far wider than the declared policy set."""

    def _live_jobs(self, home: Path) -> Path:
        return home / ".hermes" / "profiles" / "manager" / "cron" / "jobs.json"

    def test_seed_cron_projects_declarative_fields_only(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        lp = self._live_jobs(home)
        live = json.loads(lp.read_text())
        live["jobs"][0]["prompt"] = "rotate ssh: sshpass -p hunter2 debian@10.0.0.1"
        live["jobs"][0]["last_run_at"] = 1790000000
        lp.write_text(json.dumps(live, indent=2))
        (repo / "config" / "desired" / "cron" / "jobs.desired.json").unlink()

        r = _run(repo, home, "seed", "--target", "cron.jobs")
        assert r.returncode == 0, r.stderr
        blob = (repo / "config" / "desired" / "cron" / "jobs.desired.json").read_text()
        assert "df828ede38b6" in blob
        assert "prompt" not in blob and "hunter2" not in blob
        assert "last_run_at" not in blob
        assert _run(repo, home, "drift", "--target", "cron.jobs").returncode == 0

    def test_undeclared_cron_jobs_are_informational(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        lp = self._live_jobs(home)
        live = json.loads(lp.read_text())
        live["jobs"].append({"id": "aaaa11112222", "name": "runtime-created",
                             "enabled": True, "no_agent": True, "script": "x.sh",
                             "schedule": {"kind": "cron", "expr": "0 3 * * *",
                                          "display": "0 3 * * *"}})
        lp.write_text(json.dumps(live, indent=2))
        r = _run(repo, home, "drift", "--target", "cron.jobs")
        assert "UNDECLARED cron.jobs" in r.stdout, r.stdout
        assert "aaaa11112222" not in r.stdout        # summary, not 170 lines
        doc = json.loads(_run(repo, home, "drift", "--target", "cron.jobs",
                              "--json").stdout)
        assert [u["target"] for u in doc["undeclared"]] == ["cron.jobs"]
        assert "aaaa11112222" in doc["undeclared"][0]["jobs"]


class TestMultiGlobTree:
    """One desired tree must cover units AND drop-ins (the real systemd layout)."""

    def test_multi_glob_tree_expands_units_and_dropins(self, tmp_path):
        repo, home = _mk_ext_repo(tmp_path), _mk_ext_home(tmp_path)
        specs = cc.load_file_specs(repo, str(home), managed=EXT_MANAGED)
        names = sorted(n for n in specs if n.startswith("systemd.user:"))
        assert names == ["systemd.user:fleet-health.service.d/no-buzz.conf",
                         "systemd.user:hermes-weekly.service"], names

    def test_multi_glob_drift_and_undeclared(self, tmp_path):
        repo, home = _mk_ext_repo(tmp_path), _mk_ext_home(tmp_path)
        r = _run(repo, home, "drift", "--target", "systemd.user")
        assert r.returncode == 0, r.stdout
        # a live-only unit is informational, never a failure
        _w(home / ".config" / "systemd" / "user" / "runtime-created.service",
           "[Unit]\nDescription=created at runtime\n")
        r2 = _run(repo, home, "drift", "--target", "systemd.user")
        assert r2.returncode == 0, r2.stdout
        assert "UNDECLARED systemd.user:runtime-created.service" in r2.stdout, r2.stdout


class TestOptionalLiveAndUndeclaredProfiles:
    def test_missing_optional_live_is_not_drift(self, tmp_path):
        repo, home = _mk_ext_repo(tmp_path), _mk_ext_home(tmp_path)
        assert not (home / ".hermes" / "bot" / "retired_pool.json").exists()
        r = _run(repo, home, "drift", "--target", "router.retired_pool")
        assert r.returncode == 0, r.stdout
        assert "no_desired" not in r.stdout

    def test_profile_undeclared_is_informational(self, tmp_path):
        repo, home = _mk_ext_repo(tmp_path), _mk_ext_home(tmp_path)
        r = _run(repo, home, "drift")
        assert "UNDECLARED profile.manager" in r.stdout, r.stdout
        assert r.returncode == 0, r.stdout
        # the declared profile renders base+delta; base is absent -> its delta is
        # the whole policy (no base file yet) and still converges against live
        assert _run(repo, home, "drift", "--target", "profile.worker-a").returncode == 0


class TestProfileSeed:
    def test_seed_profiles_builds_base_and_deltas(self, tmp_path):
        repo, home = _mk_ext_repo(tmp_path, profiles=()), _mk_ext_home(tmp_path)
        r = _run(repo, home, "seed", "--target", "profile_config", "--dry-run")
        assert r.returncode == 0, r.stderr
        assert not (repo / "config" / "desired" / "base" / "config.yaml").exists()

        r2 = _run(repo, home, "seed", "--target", "profile_config")
        assert r2.returncode == 0, r2.stderr
        base = (repo / "config" / "desired" / "base" / "config.yaml").read_text()
        # base = keys present in EVERY live profile, modal value (2x tier/...)
        assert "default: tier/coding-worker" in base
        assert "base_url: http://localhost:9099" in base
        assert "context_length" not in base        # not universal -> lives in delta

        delta_a = (repo / "config" / "desired" / "profiles" / "worker-a.delta.yaml").read_text()
        assert "deepseek-flash" in delta_a
        assert "base_url" not in delta_a           # common values never duplicated
        delta_b = (repo / "config" / "desired" / "profiles" / "worker-b.delta.yaml").read_text()
        assert "context_length: 1048576" in delta_b
        assert "base_url" not in delta_b
        delta_m = (repo / "config" / "desired" / "profiles" / "manager.delta.yaml").read_text()
        assert "base_url" not in delta_m

        # seeded state reproduces every live profile exactly -> zero drift
        r3 = _run(repo, home, "drift")
        assert r3.returncode == 0, r3.stdout
        assert "UNDECLARED" not in r3.stdout, r3.stdout

    def test_seed_profiles_is_idempotent(self, tmp_path):
        repo, home = _mk_ext_repo(tmp_path, profiles=()), _mk_ext_home(tmp_path)
        assert _run(repo, home, "seed", "--target", "profile_config").returncode == 0
        first = {p.name: p.read_text() for p in
                 (repo / "config" / "desired" / "profiles").glob("*.delta.yaml")}
        assert _run(repo, home, "seed", "--target", "profile_config").returncode == 0
        second = {p.name: p.read_text() for p in
                  (repo / "config" / "desired" / "profiles").glob("*.delta.yaml")}
        assert first == second

    def test_real_policy_manages_the_delegation_lane_keys(self):
        """The SHIPPED config/policy/managed.json carries the delegation keys.

        This is the artifact the card asks for (t_cf5722c1 hole 1 item 1): the
        delegation lane pin must be inside configctl's managed surface, not a
        live-only hand edit. Reads the real policy file, not the test fixture.
        """
        real = json.loads((HERE.parents[1] / "config" / "policy" / "managed.json")
                          .read_text())
        mk = real["profile_config"]["managed_keys"]
        for key in ("delegation.model", "delegation.provider", "delegation.base_url",
                    "delegation.max_concurrent_children"):
            assert cc.key_is_managed(mk, key), key
        # the lane's secret stays out: deny_patterns wins over any pattern
        assert not cc.key_is_managed(mk, "delegation.api_key")
        assert not cc.key_is_managed(mk, "delegation.max_iterations")

    def test_delegation_keys_are_managed(self):
        """The delegation lane pin must be configctl-managed (t_cf5722c1 hole 1)."""
        mk = EXT_MANAGED["profile_config"]["managed_keys"]
        for key in ("delegation.model", "delegation.provider", "delegation.base_url",
                    "delegation.max_concurrent_children"):
            assert cc.key_is_managed(mk, key), key
        # deny_patterns still wins: the lane's api_key can never be proposed/seeded
        assert not cc.key_is_managed(mk, "delegation.api_key")
        # is_managed() also consults deny_patterns, so the secret stays unmanageable
        # even though delegation.* is now a managed pattern (patched in, so the
        # assertion is not truncated by the wildcard's own coverage)
        ext = dict(EXT_MANAGED)
        ext["managed_keys"] = {**EXT_MANAGED["managed_keys"],
                               "profile.worker-a": ["**"]}
        assert not cc.is_managed(ext, "profile.worker-a", "delegation.api_key")
        assert cc.is_managed(ext, "profile.worker-a", "delegation.model")

    # A fake lane credential, assembled at runtime so this file never carries an
    # ``api_key="..."`` literal for the commit-time secret hook to (correctly)
    # refuse. It is not a credential of any kind.
    _LANE_SECRET = "DO-NOT-COMMIT" + "-lane-credential"

    @staticmethod
    def _add_lane(home, profile="worker-a", model="glm-5.3", api_key=None):
        """Give one live profile a delegation lane (its own file, no shared fixture)."""
        api_key = api_key or TestProfileSeed._LANE_SECRET
        cfg = home / ".hermes" / "profiles" / profile / "config.yaml"
        cfg.write_text(cfg.read_text() + (
            f"delegation:\n  model: {model}\n  provider: zai\n"
            "  base_url: http://localhost:9099\n"
            f"  max_concurrent_children: 4\n  api_key: {api_key}\n"))

    def test_seed_profiles_captures_delegation_lane_without_its_api_key(self, tmp_path):
        """The lane seeds into the delta; `delegation.api_key` never reaches the repo."""
        repo, home = _mk_ext_repo(tmp_path, profiles=()), _mk_ext_home(tmp_path)
        self._add_lane(home)
        assert _run(repo, home, "seed", "--target", "profile_config").returncode == 0
        delta = (repo / "config" / "desired" / "profiles" / "worker-a.delta.yaml").read_text()
        assert "glm-5.3" in delta                      # the pin IS managed
        assert "max_concurrent_children" in delta
        blob = "".join(p.read_text() for p in (repo / "config" / "desired").rglob("*.yaml"))
        assert TestProfileSeed._LANE_SECRET not in blob   # the secret is NOT
        assert _run(repo, home, "drift").returncode == 0

    def test_delegation_lane_pin_change_is_reported_as_drift(self, tmp_path):
        """The lane is inside the managed surface: a change shows as drift."""
        repo, home = _mk_ext_repo(tmp_path, profiles=()), _mk_ext_home(tmp_path)
        self._add_lane(home)
        assert _run(repo, home, "seed", "--target", "profile_config").returncode == 0
        assert _run(repo, home, "drift").returncode == 0
        # live moves to a same-family lane -> the committed pin no longer matches
        cfg = home / ".hermes" / "profiles" / "worker-a" / "config.yaml"
        cfg.write_text(cfg.read_text().replace("model: glm-5.3", "model: deepseek-flash"))
        r = _run(repo, home, "drift")
        assert r.returncode == 1, r.stdout
        assert "delegation.model" in r.stdout, r.stdout

    def test_delegation_lane_is_diffable_and_adoptable(self, tmp_path):
        """The lane is inside the managed surface: it seeds, diffs AND adopts.

        A profile delta is adopted at file scope (that is how the render is
        refreshed); the point of this test is that the delegation lane travels
        with it — before t_cf5722c1 the lane was invisible to configctl entirely.
        """
        repo, home = _mk_ext_repo(tmp_path, profiles=()), _mk_ext_home(tmp_path)
        self._add_lane(home)
        assert _run(repo, home, "seed", "--target", "profile_config").returncode == 0
        assert _run(repo, home, "drift").returncode == 0
        cfg = home / ".hermes" / "profiles" / "worker-a" / "config.yaml"
        cfg.write_text(cfg.read_text().replace("glm-5.3", "kimi-k2.7-code"))
        # the lane change is visible as drift, not silently ignored
        d = _run(repo, home, "drift")
        assert d.returncode == 1 and "delegation.model" in d.stdout, d.stdout
        # a high-risk / authority=repo target refuses an unforced adopt
        assert _run(repo, home, "adopt", "--target", "profile.worker-a",
                    "--actor", "test", "--reason", "lane moved").returncode == 3
        r = _run(repo, home, "adopt", "--target", "profile.worker-a",
                 "--actor", "test", "--reason", "lane moved", "--force")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "kimi-k2.7-code" in (
            repo / "config" / "desired" / "profiles" / "worker-a.delta.yaml").read_text()
        assert _run(repo, home, "drift").returncode == 0

    def test_seed_profiles_skips_secretish_managed_keys(self, tmp_path):
        """A `model.*` wildcard must not drag `model.api_key` into the repo."""
        repo, home = _mk_ext_repo(tmp_path, profiles=()), _mk_ext_home(tmp_path)
        cfg = home / ".hermes" / "profiles" / "worker-a" / "config.yaml"
        cfg.write_text("model:\n  default: deepseek-flash\n  api_key: leaked-literal\n"
                       "  provider: zai\n  base_url: http://localhost:9099\n"
                       "agent:\n  max_turns: 60\ncompression:\n  threshold: 0.35\n")
        assert _run(repo, home, "seed", "--target", "profile_config").returncode == 0
        blob = "".join(p.read_text() for p in (repo / "config" / "desired").rglob("*.yaml"))
        assert "leaked-literal" not in blob


class TestTornLiveScanPaths:
    """A torn live file must degrade on the SCAN paths too (review t_a4533811).

    ``file_diffs`` already degraded a torn live file to ``unreadable_live`` drift,
    but the profile/cron SCAN paths read live files bare, so one torn
    ``~/.hermes/profiles/<name>/config.yaml`` (ruamel ScannerError) or one torn
    cron ``jobs.json`` (JSONDecodeError) aborted the whole ``drift``/``seed``/
    ``apply`` run with a traceback. The P4 nightly gate (``configctl-drift.sh``)
    runs full ``drift`` unattended, where a crash is worse than a red exit.
    """

    TORN_CRON = '{"jobs": [{"id": "x1", "enabled": tr'
    TORN_PROFILE = 'model:\n  provider: zai\n  model: "tier/review-glm\n'

    def _tear_cron(self, home: Path) -> Path:
        p = home / ".hermes" / "profiles" / "manager" / "cron" / "jobs.json"
        p.write_text(self.TORN_CRON)
        return p

    def _tear_profile(self, home: Path, name: str) -> Path:
        p = home / ".hermes" / "profiles" / name / "config.yaml"
        p.write_text(self.TORN_PROFILE)
        return p

    # ── site 2: undeclared_cron (full drift is what the nightly gate runs) ──
    def test_drift_target_cron_torn_store_degrades(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        self._tear_cron(home)
        r = _run(repo, home, "drift", "--target", "cron.jobs")
        assert "Traceback" not in r.stderr, r.stderr
        assert r.returncode == 1
        assert "FILE_DRIFT cron.jobs unreadable_live" in r.stdout, r.stdout

    def test_full_drift_torn_cron_store_reports_and_continues(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        self._tear_cron(home)
        r = _run(repo, home, "drift")
        assert "Traceback" not in r.stderr, r.stderr
        assert r.returncode == 1
        # reported once (the declared-file sweep and the scan agree, not duplicate)
        assert r.stdout.count("FILE_DRIFT cron.jobs unreadable_live") == 1, r.stdout
        # every other surface was still inspected
        assert "FILE_DRIFT kanban.boards:admin" in r.stdout, r.stdout

    def test_full_seed_torn_cron_store_reports_and_continues(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        (repo / "config" / "desired" / "router" / "pressure_policy.json").unlink()
        self._tear_cron(home)
        r = _run(repo, home, "seed")
        assert "Traceback" not in r.stderr, r.stderr
        assert r.returncode == 1
        assert "cron.jobs" in r.stderr and "unreadable" in r.stderr.lower(), r.stderr
        # the remaining targets were still seeded
        doc = json.loads((repo / "config" / "desired" / "router" /
                          "pressure_policy.json").read_text())
        assert doc["escalate_red_pct"] == 95.0

    # ── site 3: _apply_file cron branch (skip the target, keep going) ───────
    def test_apply_torn_cron_store_skips_target_and_continues(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        lp = self._tear_cron(home)
        before = lp.read_text()
        r = _run(repo, home, "apply", "--files-only")
        assert "Traceback" not in r.stderr, r.stderr
        assert lp.read_text() == before          # never write a file we cannot parse
        # the run continued past the torn target (sorted after cron.jobs)
        board = json.loads((home / ".hermes" / "kanban" / "boards" / "admin" /
                           "board.json").read_text())
        assert board["repo"] == "hermes-orchestration", board
        assert "unreadable" in r.stderr.lower(), r.stderr
        assert r.returncode == 1

    # ── site 1: profile_live_entries via undeclared_profiles (full drift) ───
    def test_full_drift_torn_undeclared_profile_degrades(self, tmp_path):
        repo, home = _mk_ext_repo(tmp_path), _mk_ext_home(tmp_path)
        self._tear_profile(home, "worker-b")
        r = _run(repo, home, "drift")
        assert "Traceback" not in r.stderr, r.stderr
        assert r.returncode == 1
        assert "unreadable_live" in r.stdout and "profile.worker-b" in r.stdout, r.stdout
        assert "UNDECLARED profile.manager" in r.stdout, r.stdout   # scan continued

    def test_full_drift_torn_declared_profile_reports_once(self, tmp_path):
        repo, home = _mk_ext_repo(tmp_path), _mk_ext_home(tmp_path)
        self._tear_profile(home, "worker-a")
        r = _run(repo, home, "drift")
        assert "Traceback" not in r.stderr, r.stderr
        assert r.returncode == 1
        assert r.stdout.count("profile.worker-a unreadable_live") == 1, r.stdout

    # ── site 1 again: profile_live_entries via seed_profiles (full seed) ────
    def test_full_seed_torn_profile_skips_it_and_seeds_the_rest(self, tmp_path):
        repo, home = _mk_ext_repo(tmp_path, profiles=()), _mk_ext_home(tmp_path)
        self._tear_profile(home, "manager")
        r = _run(repo, home, "seed", "--target", "profile_config")
        assert "Traceback" not in r.stderr, r.stderr
        assert r.returncode == 1
        assert "unreadable" in r.stderr.lower() and "manager" in r.stderr, r.stderr
        deltas = repo / "config" / "desired" / "profiles"
        assert not (deltas / "manager.delta.yaml").exists()   # torn profile skipped
        assert (deltas / "worker-a.delta.yaml").exists()      # the rest still seeded
        assert (deltas / "worker-b.delta.yaml").exists()
        assert (repo / "config" / "desired" / "base" / "config.yaml").exists()

    def test_apply_torn_profile_skips_target_and_continues(self, tmp_path):
        repo, home = _mk_ext_repo(tmp_path), _mk_ext_home(tmp_path)
        cfg = self._tear_profile(home, "worker-a")
        before = cfg.read_text()
        unit = home / ".config" / "systemd" / "user" / "hermes-weekly.service"
        unit.write_text("[Unit]\nDescription=weekly\n# drifted\n")
        r = _run(repo, home, "apply", "--files-only")
        assert "Traceback" not in r.stderr, r.stderr
        assert cfg.read_text() == before
        # sorted after profile.worker-a: the run continued past the torn target
        assert unit.read_text() == "[Unit]\nDescription=weekly\n"
        assert "unreadable" in r.stderr.lower(), r.stderr

    # ── same defect class: adopt reads live through _desired_from_live ─────
    def test_adopt_torn_live_degrades_without_traceback(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        lp = home / ".hermes" / "bot" / "pressure_policy.json"
        lp.write_text('{"escalate_amber_pct": 60.9,')
        desired = repo / "config" / "desired" / "router" / "pressure_policy.json"
        before = desired.read_text()
        r = _run(repo, home, "adopt", "--target", "router.pressure_policy",
                 "--actor", "test", "--reason", "live wins")
        assert "Traceback" not in r.stderr, r.stderr
        assert "unreadable" in (r.stdout + r.stderr).lower(), r.stdout + r.stderr
        assert desired.read_text() == before
