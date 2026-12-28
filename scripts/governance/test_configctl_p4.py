#!/usr/bin/env python3
"""Tests for configctl P4 — clean-room rebuild + drift auto-response (plan §4.4).

Covered contract:

  (a) clean-room  — render the managed config from committed desired state ALONE
      (no live reads) into a throwaway HOME, twice, and prove:
        * the two renders are byte-identical        (deterministic rebuild)
        * every declared target renders             (nothing is lossy/undeclared)
        * the render equals live for authority=repo (identical managed config)
        * no secret literal is required by the render (repo+secrets only)
  (b) wiring      — `scripts/governance/configctl-drift.sh` delegates drift /
      respond / clean-room, the nightly sweep runs it, and the pre-deploy
      converge path gates on it.
  (c) respond     — high-risk divergence  -> revert live + alert + ledger;
      low-risk/adaptive divergence -> adopt into desired state + commit.

Run: /usr/bin/python3 -m pytest scripts/governance/test_configctl_p4.py -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO_SRC = HERE.parents[1]
CONFIGCTL = HERE / "configctl.py"
DRIFT_SH = HERE / "configctl-drift.sh"
PY = sys.executable


def _load():
    spec = importlib.util.spec_from_file_location("configctl_p4_mod", CONFIGCTL)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cc = _load()


# ── fixtures ────────────────────────────────────────────────────────────────
MANAGED = {
    "version": 1,
    "deny_patterns": ["**api_key**", "**token**", "**secret**"],
    "targets": {
        "manager.config": {"path": "~/.hermes/config.yaml", "format": "yaml"},
    },
    "managed_keys": {"manager.config": ["model.*", "compression.**"]},
    "file_targets": {
        "router.registry": {
            "desired": "config/desired/router/registry.json",
            "live": "~/.hermes/bot/registry.json",
            "format": "json", "mode": "exact", "authority": "repo", "risk": "high",
        },
        "router.policy": {
            "desired": "config/desired/router/policy.json",
            "live": "~/.hermes/bot/policy.json",
            "format": "json", "mode": "subset", "authority": "repo", "risk": "low",
            "ignore": ["updated_at"],
        },
        "router.pool": {
            "desired": "config/desired/router/pool.json",
            "live": "~/.hermes/bot/pool.json",
            "format": "json", "mode": "exact", "authority": "live", "risk": "low",
        },
        "cron.jobs": {
            "desired": "config/desired/cron/jobs.desired.json",
            "live": "~/.hermes/profiles/manager/cron/jobs.json",
            "format": "json", "mode": "cron", "authority": "repo", "risk": "high",
            "report_undeclared": True,
        },
    },
    "file_trees": {
        "systemd.user": {
            "desired_dir": "config/desired/systemd",
            "live_dir": "~/.config/systemd/user",
            "live_pattern": "{relpath}", "live_glob": "*.service",
            "format": "text", "mode": "exact", "authority": "repo", "risk": "high",
            "report_undeclared": True,
        },
    },
    "profile_config": {
        "base": "config/desired/base/config.yaml",
        "deltas_dir": "config/desired/profiles",
        "live_dir": "~/.hermes/profiles",
        "live_glob": "*/config.yaml",
        "managed_keys": ["model.*", "compression.**", "agent.max_turns"],
        "authority": "repo", "risk": "high",
        "report_undeclared": True, "missing_live": "skip",
    },
}

RISK = {
    "version": 1,
    "high_risk_patterns": ["model.default", "model.provider", "cron.**", "systemd.**"],
    "low_risk_patterns": ["compression.threshold", "model.context_length"],
    "default_risk": "high",
    "adaptive_ttl_default_hours": 24,
}

REGISTRY = {"glm-5.2": 1048576, "deepseek-flash": 1048576}
POLICY = {"escalate_amber_pct": 60.9, "escalate_red_pct": 95.0}
POOL = {"reviewers": ["worker-reviewer-glm"], "require_cross_family": True}
CRON_DESIRED = {"jobs": {"df828ede38b6": {"name": "provider-probe",
                                          "schedule": "*/10 * * * *",
                                          "no_agent": True, "enabled": True}}}
UNIT = "[Service]\nEnvironment=SPEND_CAP=25\n"
BASE_YAML = ("model:\n  provider: zai\n  base_url: http://localhost:9099\n"
             "compression:\n  threshold: 0.35\n")
DELTA_YAML = "profile: worker-admin\nmodel:\n  default: deepseek-flash\nagent:\n  max_turns: 60\n"

STATE = {"version": 1, "entries": [
    {"target": "manager.config", "key": "model.default",
     "value": "deepseek/deepseek-flash", "risk": "high", "actor": "seed",
     "reason": "seed", "updated_at": 1, "expires": None},
    {"target": "manager.config", "key": "compression.threshold",
     "value": 0.35, "risk": "low", "actor": "seed",
     "reason": "seed", "updated_at": 1, "expires": None},
]}

LIVE_CONFIG_YAML = ("model:\n  default: deepseek/deepseek-flash\n"
                    "  context_length: 262144\ncompression:\n  threshold: 0.35\n")
LIVE_PROFILE_YAML = ("model:\n  provider: zai\n  base_url: http://localhost:9099\n"
                     "  default: deepseek-flash\n  context_length: 1048576\n"
                     "compression:\n  threshold: 0.35\n"
                     "agent:\n  max_turns: 60\nterminal:\n  backend: local\n")


def _w(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _mk_repo(tmp_path: Path) -> Path:
    """A committed repo: policy + desired state + a git commit (P4 must commit)."""
    repo = tmp_path / "repo"
    _w(repo / "config" / "policy" / "managed.json", json.dumps(MANAGED, indent=2))
    _w(repo / "config" / "policy" / "risk.json", json.dumps(RISK, indent=2))
    _w(repo / "config" / "desired" / "state.json", json.dumps(STATE, indent=2, sort_keys=True))
    _w(repo / "config" / "desired" / "router" / "registry.json", json.dumps(REGISTRY, indent=2))
    _w(repo / "config" / "desired" / "router" / "policy.json", json.dumps(POLICY, indent=2))
    _w(repo / "config" / "desired" / "router" / "pool.json", json.dumps(POOL, indent=2))
    _w(repo / "config" / "desired" / "cron" / "jobs.desired.json",
       json.dumps(CRON_DESIRED, indent=2))
    _w(repo / "config" / "desired" / "systemd" / "zai-proxy.service.d" / "spend-cap.conf", UNIT)
    _w(repo / "config" / "desired" / "base" / "config.yaml", BASE_YAML)
    _w(repo / "config" / "desired" / "profiles" / "worker-admin.delta.yaml", DELTA_YAML)
    _w(repo / "config" / "changes.jsonl", "")
    (repo / "scripts" / "governance").mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "-m", "init desired state"], check=True)
    return repo


def _mk_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    _w(home / ".hermes" / "config.yaml", LIVE_CONFIG_YAML)
    _w(home / ".hermes" / "bot" / "registry.json", json.dumps(REGISTRY, indent=4))
    _w(home / ".hermes" / "bot" / "policy.json",
       json.dumps({**POLICY, "updated_at": 1790000000}, indent=2))
    _w(home / ".hermes" / "bot" / "pool.json",
       json.dumps({**POOL, "reviewers": ["worker-reviewer-glm", "worker-reviewer-ds"]}, indent=2))
    _w(home / ".hermes" / "profiles" / "manager" / "cron" / "jobs.json", json.dumps({
        "jobs": [{"id": "df828ede38b6", "name": "provider-probe", "enabled": True,
                  "no_agent": True, "script": None,
                  "schedule": {"kind": "cron", "expr": "*/10 * * * *",
                               "display": "*/10 * * * *"}}]}, indent=2))
    _w(home / ".config" / "systemd" / "user" / "zai-proxy.service.d" / "spend-cap.conf", UNIT)
    _w(home / ".hermes" / "profiles" / "worker-admin" / "config.yaml", LIVE_PROFILE_YAML)
    return home


def _run(repo: Path, home: Path, *args, env_extra=None, cwd=None):
    env = dict(os.environ, CONFIGCTL_REPO=str(repo), CONFIGCTL_HOME=str(home))
    env.pop("CONFIGCTL_AUTOCOMMIT", None)
    env.update(env_extra or {})
    p = subprocess.run([PY, str(CONFIGCTL), *args], capture_output=True, text=True,
                       env=env, cwd=str(cwd or repo))
    return p.returncode, p.stdout, p.stderr


def _json(out: str) -> dict:
    return json.loads(out)


@pytest.fixture()
def tree(tmp_path):
    return _mk_repo(tmp_path), _mk_home(tmp_path)


# ── (a) clean-room ──────────────────────────────────────────────────────────
def test_clean_room_reproduces_identical_managed_config(tree):
    repo, home = tree
    rc, out, err = _run(repo, home, "clean-room", "--json")
    doc = _json(out)
    assert err == "" or "Traceback" not in err
    assert doc["ok"] is True, doc
    assert doc["deterministic"] is True
    assert doc["render_sha"] == doc["render_sha_second"]
    assert doc["live_drift"] == []
    by_target = {t["target"]: t for t in doc["targets"]}
    for name in ("router.registry", "router.policy", "cron.jobs", "systemd.user:zai-proxy.service.d/spend-cap.conf",
                 "profile.worker-admin"):
        assert by_target[name]["status"] == "match", by_target.get(name)
    assert rc == 0


def test_clean_room_does_not_read_live(tree, tmp_path):
    """A fresh machine (empty HOME) must still render every declared target."""
    repo, _home = tree
    empty = tmp_path / "fresh-home"
    empty.mkdir()
    rc, out, _ = _run(repo, empty, "clean-room", "--json")
    doc = _json(out)
    assert doc["ok"] is True, doc
    assert doc["deterministic"] is True
    rendered = [t for t in doc["targets"] if t["status"] in ("match", "missing_live")]
    assert {"router.registry", "router.policy", "cron.jobs", "profile.worker-admin"} <= \
        {t["target"] for t in rendered}
    assert rc == 0


def test_clean_room_keep_writes_the_render(tree, tmp_path):
    repo, home = tree
    keep = tmp_path / "render"
    rc, out, _ = _run(repo, home, "clean-room", "--keep", str(keep), "--json")
    assert rc == 0
    assert (keep / ".hermes" / "bot" / "registry.json").is_file()
    assert (keep / ".hermes" / "profiles" / "worker-admin" / "config.yaml").is_file()
    assert (keep / ".config" / "systemd" / "user" / "zai-proxy.service.d"
            / "spend-cap.conf").is_file()
    assert _json(out)["render_dir"] == str(keep)


def test_clean_room_reports_live_drift_as_failure(tree):
    repo, home = tree
    _w(home / ".hermes" / "bot" / "registry.json",
       json.dumps({**REGISTRY, "glm-5.2": 131072}, indent=2))
    rc, out, _ = _run(repo, home, "clean-room", "--json")
    doc = _json(out)
    assert doc["ok"] is False and rc == 1
    assert any(d["target"] == "router.registry" for d in doc["live_drift"])
    assert {t["target"]: t["status"] for t in doc["targets"]}["router.registry"] == "live_drift"


def test_clean_room_allow_drift_reports_but_passes(tree):
    repo, home = tree
    _w(home / ".hermes" / "bot" / "registry.json", json.dumps({**REGISTRY, "x": 1}, indent=2))
    rc, out, _ = _run(repo, home, "clean-room", "--json", "--allow-drift")
    doc = _json(out)
    assert rc == 0 and doc["ok"] is False and doc["live_drift"]


def test_clean_room_render_only_ignores_live(tree):
    repo, home = tree
    _w(home / ".hermes" / "bot" / "registry.json", json.dumps({"broken": True}, indent=2))
    rc, out, _ = _run(repo, home, "clean-room", "--json", "--render-only")
    doc = _json(out)
    assert rc == 0 and doc["ok"] is True and doc["live_drift"] == []
    assert doc["mode"] == "render-only"


def test_clean_room_flags_unrenderable_target(tree):
    repo, home = tree
    (repo / "config" / "desired" / "router" / "registry.json").unlink()
    rc, out, _ = _run(repo, home, "clean-room", "--json")
    doc = _json(out)
    assert rc == 1 and doc["ok"] is False
    assert any(u["target"] == "router.registry" for u in doc["unrenderable"])
    assert {t["target"]: t["status"] for t in doc["targets"]}["router.registry"] == "unrenderable"


def test_clean_room_flags_unrenderable_profile(tree):
    """A live profile with managed keys but no committed delta is a lossy repo."""
    repo, home = tree
    _w(home / ".hermes" / "profiles" / "retired" / "config.yaml",
       "model:\n  default: glm-4.7\n")
    rc, out, _ = _run(repo, home, "clean-room", "--json", "--allow-drift")
    doc = _json(out)
    assert rc == 1 and doc["ok"] is False
    assert any(u["target"] == "profile.retired" for u in doc["unrenderable"]), doc["unrenderable"]


def test_clean_room_flags_secret_literal_without_echoing_it(tree):
    repo, home = tree
    literal = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    _w(repo / "config" / "desired" / "router" / "registry.json",
       json.dumps({"key": literal}, indent=2))
    rc, out, err = _run(repo, home, "clean-room", "--json")
    doc = _json(out)
    assert rc == 1 and doc["ok"] is False
    assert doc["secret_shaped"], doc
    assert literal not in out and literal not in err, "the finding must not echo the literal"


def test_clean_room_is_deterministic_under_dict_order_shuffling(tree):
    """Two renders of the same desired state are byte-identical (canonical writes)."""
    repo, home = tree
    rc, out, _ = _run(repo, home, "clean-room", "--json", "--render-only")
    doc = _json(out)
    assert rc == 0 and doc["render_sha"] == doc["render_sha_second"]
    assert doc["deterministic"] is True


def test_clean_room_text_mode_drift_is_detected(tree):
    repo, home = tree
    _w(home / ".config" / "systemd" / "user" / "zai-proxy.service.d" / "spend-cap.conf",
       "[Service]\nEnvironment=SPEND_CAP=99\n")
    rc, out, _ = _run(repo, home, "clean-room", "--json")
    doc = _json(out)
    assert rc == 1
    assert any(d["target"].endswith("spend-cap.conf") for d in doc["live_drift"])


# ── (c) respond ─────────────────────────────────────────────────────────────
def _alert_stub(tmp_path: Path) -> tuple[Path, Path]:
    log = tmp_path / "alert.log"
    stub = tmp_path / "alert-stub.sh"
    stub.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> " + str(log) + "\n")
    stub.chmod(0o755)
    return stub, log


def test_respond_reverts_high_risk_key_drift_and_alerts(tree, tmp_path):
    repo, home = tree
    stub, log = _alert_stub(tmp_path)
    _w(home / ".hermes" / "config.yaml",
       "model:\n  default: rogue/model\n  context_length: 262144\n"
       "compression:\n  threshold: 0.35\n")
    rc, out, err = _run(repo, home, "respond", "--json",
                        env_extra={"CONFIGCTL_ALERT": str(stub)})
    doc = _json(out)
    assert rc == 0, (out, err)
    actions = {a["action"]: a for a in doc["actions"]}
    assert actions["revert"]["target"] == "manager.config"
    assert actions["revert"]["key"] == "model.default"
    assert "rogue/model" not in (home / ".hermes" / "config.yaml").read_text()
    assert "deepseek/deepseek-flash" in (home / ".hermes" / "config.yaml").read_text()
    assert doc["alert"] == "posted"
    text = log.read_text()
    assert "configctl-drift" in text and "manager.config" in text
    ledger = [json.loads(l) for l in
              (repo / "config" / "changes.jsonl").read_text().splitlines() if l.strip()]
    assert any(e.get("action") == "revert" and e.get("key") == "model.default" for e in ledger)


def test_respond_adopts_low_risk_key_drift_and_commits(tree, tmp_path):
    repo, home = tree
    stub, log = _alert_stub(tmp_path)
    _w(home / ".hermes" / "config.yaml",
       "model:\n  default: deepseek/deepseek-flash\n  context_length: 262144\n"
       "compression:\n  threshold: 0.5\n")
    rc, out, err = _run(repo, home, "respond", "--json",
                        env_extra={"CONFIGCTL_ALERT": str(stub)})
    doc = _json(out)
    assert rc == 0, (out, err)
    actions = {a["action"]: a for a in doc["actions"]}
    assert actions["adopt"]["key"] == "compression.threshold"
    assert actions["adopt"]["value"] == 0.5
    assert actions["adopt"]["expires"], "adaptive adopt must carry a TTL"
    state = json.loads((repo / "config" / "desired" / "state.json").read_text())
    entry = [e for e in state["entries"] if e["key"] == "compression.threshold"][0]
    assert entry["value"] == 0.5
    assert entry["expires"], entry
    assert doc["committed"], doc
    # committed clean: the adopt landed in a commit and the tree is not left dirty
    dirty = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                           capture_output=True, text=True).stdout.strip()
    assert dirty == ""
    subject = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%s"],
                             capture_output=True, text=True).stdout
    assert "configctl" in subject
    # a low-risk adopt is routine: it must not alert
    assert doc["alert"] in ("suppressed", "unconfigured", "disabled") or not log.exists()


def test_respond_reverts_high_risk_file_drift(tree, tmp_path):
    repo, home = tree
    stub, log = _alert_stub(tmp_path)
    _w(home / ".hermes" / "bot" / "registry.json",
       json.dumps({**REGISTRY, "glm-5.2": 7}, indent=2))
    _w(home / ".hermes" / "bot" / "policy.json", json.dumps(POLICY, indent=2))
    rc, out, err = _run(repo, home, "respond", "--json",
                        env_extra={"CONFIGCTL_ALERT": str(stub)})
    doc = _json(out)
    assert rc == 0, (out, err)
    actions = {a["action"]: a for a in doc["actions"]}
    assert actions["revert_file"]["target"] == "router.registry"
    live = json.loads((home / ".hermes" / "bot" / "registry.json").read_text())
    assert live == REGISTRY
    assert "configctl-drift" in log.read_text()


def test_respond_adopts_low_risk_file_drift_from_live(tree, tmp_path):
    repo, home = tree
    stub, log = _alert_stub(tmp_path)
    _w(home / ".hermes" / "bot" / "policy.json",
       json.dumps({**POLICY, "escalate_amber_pct": 42.0}, indent=2))
    rc, out, err = _run(repo, home, "respond", "--json",
                        env_extra={"CONFIGCTL_ALERT": str(stub)})
    doc = _json(out)
    assert rc == 0, (out, err)
    actions = {a["action"]: a for a in doc["actions"]}
    assert actions["adopt_file"]["target"] == "router.policy"
    desired = json.loads((repo / "config" / "desired" / "router" / "policy.json").read_text())
    assert desired["escalate_amber_pct"] == 42.0
    assert doc["committed"]


def test_respond_adopts_authority_live_pending(tree, tmp_path):
    """authority=live divergence is ADOPT_PENDING by policy, not drift."""
    repo, home = tree
    stub, _log = _alert_stub(tmp_path)
    rc, out, err = _run(repo, home, "respond", "--json",
                        env_extra={"CONFIGCTL_ALERT": str(stub)})
    doc = _json(out)
    assert rc == 0, (out, err)
    actions = {a["action"]: a for a in doc["actions"]}
    assert actions["adopt_file"]["target"] == "router.pool"
    desired = json.loads((repo / "config" / "desired" / "router" / "pool.json").read_text())
    assert desired["reviewers"] == ["worker-reviewer-glm", "worker-reviewer-ds"]


def test_respond_noop_when_clean(tree, tmp_path):
    repo, home = tree
    stub, log = _alert_stub(tmp_path)
    # "Clean" has to include the authority=live pool: the fixture ships a live
    # pool that differs from desired, which respond adopts (refresh the repo
    # copy). Align it so this test really measures the no-op path.
    _w(home / ".hermes" / "bot" / "pool.json", json.dumps(POOL, indent=2))
    rc, out, err = _run(repo, home, "respond", "--json",
                        env_extra={"CONFIGCTL_ALERT": str(stub)})
    doc = _json(out)
    assert rc == 0, (out, err)
    assert doc["actions"] == []
    assert doc["alert"] == "disabled" or not log.exists()
    assert "rogue" not in out


def test_respond_dry_run_writes_nothing(tree, tmp_path):
    repo, home = tree
    _w(home / ".hermes" / "config.yaml",
       "model:\n  default: rogue/model\ncompression:\n  threshold: 0.5\n")
    # The fixture's live pool diverges from desired BY DESIGN (authority=live ->
    # respond refreshes the repo copy; see test_respond_adopts_authority_live_pending).
    # Align it here so this test counts only the drift it created: 1 revert + 1 adopt.
    _w(home / ".hermes" / "bot" / "pool.json", json.dumps(POOL, indent=2))
    before_state = (repo / "config" / "desired" / "state.json").read_text()
    before_live = (home / ".hermes" / "config.yaml").read_text()
    rc, out, err = _run(repo, home, "respond", "--json", "--dry-run")
    doc = _json(out)
    assert rc == 1, (out, err)
    assert len(doc["actions"]) == 2
    assert (repo / "config" / "desired" / "state.json").read_text() == before_state
    assert (home / ".hermes" / "config.yaml").read_text() == before_live
    assert not (repo / "config" / "changes.jsonl").read_text().strip()


def test_respond_no_commit_leaves_desired_state_uncommitted(tree, tmp_path):
    repo, home = tree
    _w(home / ".hermes" / "bot" / "policy.json",
       json.dumps({**POLICY, "escalate_amber_pct": 42.0}, indent=2))
    rc, out, err = _run(repo, home, "respond", "--json", "--no-commit")
    doc = _json(out)
    assert rc == 0, (out, err)
    assert doc["committed"] is None
    dirty = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                           capture_output=True, text=True).stdout
    assert "config/desired/router/policy.json" in dirty


def test_respond_no_revert_opt_out_refuses_high_risk(tree, tmp_path):
    repo, home = tree
    _w(home / ".hermes" / "config.yaml",
       "model:\n  default: rogue/model\ncompression:\n  threshold: 0.35\n")
    rc, out, err = _run(repo, home, "respond", "--json", "--no-revert")
    doc = _json(out)
    assert doc["refused"] == 1
    assert "rogue/model" in (home / ".hermes" / "config.yaml").read_text()
    assert rc == 1


# ── (b) wiring: wrapper + nightly sweep + pre-deploy gate ───────────────────
def test_drift_wrapper_delegates(tree, tmp_path):
    repo, home = tree
    _w(repo / "scripts" / "governance" / "configctl.py", CONFIGCTL.read_text())
    env = {"CONFIGCTL_REPO": str(repo), "CONFIGCTL_HOME": str(home),
           "CONFIGCTL_PY": PY, "CONFIGCTL_ALERT": ""}
    run = lambda *a: subprocess.run(["bash", str(DRIFT_SH), *a], capture_output=True,
                                    text=True, env=dict(os.environ, **env))
    clean = run()
    assert clean.returncode == 0, clean.stderr
    _w(home / ".hermes" / "bot" / "registry.json", json.dumps({"nope": 1}, indent=2))
    drifted = run()
    assert drifted.returncode == 1
    assert "DRIFT" in (drifted.stdout + drifted.stderr).upper()
    responded = run("--respond")
    assert responded.returncode == 0, (responded.stdout, responded.stderr)
    assert json.loads((home / ".hermes" / "bot" / "registry.json").read_text()) == REGISTRY
    assert run("--clean-room").returncode == 0
    assert run("--clean-room", "--render-only").returncode == 0
    assert run("--bogus-flag").returncode == 2


def test_drift_wrapper_defaults_to_canonical_repo():
    text = DRIFT_SH.read_text()
    assert "CONFIGCTL_REPO" in text and "--respond" in text and "--clean-room" in text


def test_nightly_sweep_runs_the_config_drift_gate(tmp_path):
    """Run the real sweep with a sandbox HOME + a stub gate; assert it is wired."""
    sweep = REPO_SRC / "scripts" / "engine" / "nightly_sweep.sh"
    assert sweep.is_file()
    sandbox = tmp_path / "sweep-home"
    bot = sandbox / ".hermes" / "bot"
    gate = sandbox / "hermes-orchestration" / "scripts" / "governance" / "configctl-drift.sh"
    calls = tmp_path / "gate-calls.log"
    bot.mkdir(parents=True)
    gate.parent.mkdir(parents=True)
    gate.write_text("#!/usr/bin/env bash\necho \"$*\" >> " + str(calls) + "\nexit 3\n")
    gate.chmod(0o755)
    p = subprocess.run(["bash", str(sweep)], capture_output=True, text=True,
                       env=dict(os.environ, HOME=str(sandbox)))
    out = p.stdout + p.stderr
    assert "configctl" in out.lower(), out
    assert "drift" in out.lower(), out
    assert calls.exists() and "--respond" in calls.read_text(), (
        "nightly sweep must call the config drift gate with --respond")
    assert p.returncode != 0, "an unresolved drift gate must fail the sweep"


def test_pre_deploy_converge_gates_on_drift(tmp_path):
    """run-converge.sh must run the drift gate BEFORE ansible and skip on failure."""
    script = REPO_SRC / "scripts" / "fleet" / "run-converge.sh"
    text = script.read_text()
    assert "configctl-drift.sh" in text
    assert text.index("configctl-drift.sh") < text.index("ansible-playbook"), \
        "the drift gate must run before the playbook"


def test_pre_deploy_gate_blocks_deploy_end_to_end(tmp_path):
    """A stub repo + stub ansible: unresolved drift must skip the deploy."""
    script = REPO_SRC / "scripts" / "fleet" / "run-converge.sh"
    repo = tmp_path / "repo"
    bare = tmp_path / "origin.git"
    (repo / "scripts" / "governance").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
    _w(repo / "inventory.ini", "[hermes]\n")
    _w(repo / "playbook-live-router.yml", "- hosts: hermes\n  tasks: []\n")
    gate = repo / "scripts" / "governance" / "configctl-drift.sh"
    gate.write_text("#!/usr/bin/env bash\nexit 1\n")
    gate.chmod(0o755)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "master"], check=True)

    bindir = tmp_path / "bin"
    bindir.mkdir()
    ansible_calls = tmp_path / "ansible.log"
    stub = bindir / "ansible-playbook"
    stub.write_text("#!/usr/bin/env bash\necho called >> " + str(ansible_calls) + "\n")
    stub.chmod(0o755)

    env = dict(os.environ, HOME=str(tmp_path / "home"),
               HERMES_CONVERGE_REPO=str(repo),
               HERMES_CONVERGE_LOG=str(tmp_path / "converge.log"),
               PATH=f"{bindir}:{os.environ['PATH']}")
    (tmp_path / "home").mkdir()
    p = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env)
    assert not ansible_calls.exists(), (
        f"deploy must not run while the drift gate fails: {p.stdout}{p.stderr}")
    assert "drift" in (tmp_path / "converge.log").read_text().lower()
    # MINOR 9: a skipped deploy must be distinguishable from a successful
    # converge, or a persistently broken gate looks like a healthy cron.
    assert p.returncode == 3, f"a gate-refused (skipped) deploy must exit 3: {p.returncode}"

    gate.write_text("#!/usr/bin/env bash\nexit 0\n")
    p2 = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env)
    assert ansible_calls.exists(), f"clean gate must allow the deploy: {p2.stdout}{p2.stderr}"
    assert p2.returncode == 0, p2.stdout + p2.stderr


# ── rework round 2 (cold-review findings, card t_68e54141) ──────────────────
def _align_live_pool(home: Path) -> None:
    """Align the authority=live pool, so a run measures only the drift it made."""
    _w(home / ".hermes" / "bot" / "pool.json", json.dumps(POOL, indent=2))


def test_respond_reports_unmatched_divergence_in_the_ledger(tree):
    """MAJOR 1a: a no-source divergence is reported, never silently dropped.

    Plan §4.4: the repo holds no opinion on a target with no committed source or
    no readable live value, so nothing may be mutated there — but the run must
    still leave an auditable ``changes.jsonl`` record instead of exiting 0 with
    no trace at all.
    """
    repo, home = tree
    _align_live_pool(home)
    live_registry = home / ".hermes" / "bot" / "registry.json"
    live_registry.unlink()                     # high-risk target, no live file
    desired_registry = repo / "config" / "desired" / "router" / "registry.json"
    before_desired = desired_registry.read_text()

    rc, out, err = _run(repo, home, "respond", "--json")
    doc = _json(out)
    assert rc == 0, (out, err)
    assert doc["actions"] == [], doc["actions"]
    assert [(u["target"], u["kind"]) for u in doc["unmatched"]] == [
        ("router.registry", "no_actionable_desired")]
    assert not live_registry.exists(), "reporting must not invent a live file"
    assert desired_registry.read_text() == before_desired, "reporting must not mutate desired"

    ledger = [json.loads(line) for line in
              (repo / "config" / "changes.jsonl").read_text().splitlines() if line.strip()]
    reports = [e for e in ledger if e.get("op") == "report"]
    assert reports, f"unmatched divergence must land in changes.jsonl: {ledger}"
    assert reports[0]["target"] == "router.registry", reports[0]
    assert reports[0]["kind"] == "no_actionable_desired", reports[0]
    assert reports[0]["actor"], reports[0]


def test_respond_unmatched_survives_rc_0_on_stdout(tree):
    """MAJOR 1a/1b: the UNMATCHED line reaches the caller on the rc-0 path."""
    repo, home = tree
    _align_live_pool(home)
    (home / ".hermes" / "bot" / "registry.json").unlink()
    rc, out, err = _run(repo, home, "respond")
    assert rc == 0, (out, err)
    assert "UNMATCHED router.registry" in out, out
    assert "1 unmatched" in out.splitlines()[-1], out


def test_nightly_sweep_surfaces_unmatched_reports_on_success(tmp_path):
    """MAJOR 1b: an rc-0 respond reporting unmatched must still be visible.

    A no-source divergence exits 0, so the sweep may not discard the gate output
    on the success path (plan §4.4: reported, never silently dropped).
    """
    sweep = REPO_SRC / "scripts" / "engine" / "nightly_sweep.sh"
    sandbox = tmp_path / "sweep-home"
    bot = sandbox / ".hermes" / "bot"
    gate = sandbox / "hermes-orchestration" / "scripts" / "governance" / "configctl-drift.sh"
    bot.mkdir(parents=True)
    gate.parent.mkdir(parents=True)
    gate.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "--respond" ]; then\n'
        '  echo "UNMATCHED router.registry (missing_live) — repo holds no source to act on"\n'
        '  echo "configctl respond: 0 action(s), 0 refused, 1 unmatched, committed=no alert=suppressed"\n'
        "fi\n"
        "exit 0\n")
    gate.chmod(0o755)
    p = subprocess.run(["bash", str(sweep)], capture_output=True, text=True,
                       env=dict(os.environ, HOME=str(sandbox)))
    out = p.stdout + p.stderr
    assert "UNMATCHED router.registry" in out, out
    assert p.returncode == 0, out


def test_respond_adopt_file_stamps_expiry(tree, tmp_path):
    """MAJOR 2: an adopt_file carries the same TTL bookkeeping as a key adopt."""
    from datetime import datetime, timezone
    repo, home = tree
    stub, _log = _alert_stub(tmp_path)
    _w(home / ".hermes" / "bot" / "policy.json",
       json.dumps({**POLICY, "escalate_amber_pct": 42.0}, indent=2))
    rc, out, err = _run(repo, home, "respond", "--json",
                        env_extra={"CONFIGCTL_ALERT": str(stub)})
    doc = _json(out)
    assert rc == 0, (out, err)
    action = [a for a in doc["actions"]
              if a["action"] == "adopt_file" and a["target"] == "router.policy"][0]
    assert action["expires"], action
    ledger = [json.loads(line) for line in
              (repo / "config" / "changes.jsonl").read_text().splitlines() if line.strip()]
    entry = [e for e in ledger
             if e.get("op") == "adopt_file" and e.get("target") == "router.policy"][0]
    assert entry["expires"], entry
    hours = (datetime.fromisoformat(entry["expires"])
             - datetime.now(timezone.utc)).total_seconds() / 3600
    assert 20 < hours < 28, (entry["expires"], hours)


def test_respond_does_not_duplicate_unmatched_entries(tree):
    """MINOR 5: a target already handled above is not re-appended as unmatched."""
    repo, home = tree
    _align_live_pool(home)
    (home / ".hermes" / "bot" / "registry.json").unlink()
    rc, out, err = _run(repo, home, "respond", "--json")
    doc = _json(out)
    assert rc == 0, (out, err)
    kinds = sorted(u["kind"] for u in doc["unmatched"] if u["target"] == "router.registry")
    assert kinds == ["no_actionable_desired"], (
        f"drift kinds already handled must not be re-reported: {doc['unmatched']}")


def test_clean_room_unions_asymmetric_unrenderable_sets(monkeypatch, capsys, tree):
    """MINOR 4: a render-A-only failure must be reported, not crash render B's pass.

    ``unrenderable = bad_a if len(bad_a) >= len(bad_b) else bad_b`` drops a target
    that failed only in the non-selected render; it is then absent from
    unrend_names and ``docs_a[name]`` raises an uncaught KeyError.
    """
    repo, home = tree
    real = cc._render_targets
    calls: list[int] = []

    def fake(specs, repo_, home_, root):
        rows, bad, docs = real(specs, repo_, home_, root)
        calls.append(1)
        if len(calls) == 1:
            # render A alone fails on router.policy
            rows = [r for r in rows if r["target"] != "router.policy"]
            docs.pop("router.policy", None)
            bad = [{"target": "router.policy", "kind": "unparseable_desired"}]
        else:
            # render B carries MORE bad entries than A, none of them router.policy
            bad = [{"target": "router.registry", "kind": "no_desired"},
                   {"target": "cron.jobs", "kind": "no_desired"}]
        return rows, bad, docs

    monkeypatch.setattr(cc, "_render_targets", fake)
    monkeypatch.setattr(cc, "REPO_ROOT", repo)
    monkeypatch.setattr(cc, "CONFIG_DIR", repo / "config")
    monkeypatch.setattr(cc, "POLICY_DIR", repo / "config" / "policy")
    monkeypatch.setattr(cc, "DESIRED_PATH", repo / "config" / "desired" / "state.json")
    monkeypatch.setattr(cc, "LEDGER_PATH", repo / "config" / "changes.jsonl")
    monkeypatch.setattr(cc, "_home", lambda: str(home))

    rc = cc.op_clean_room(as_json=True)
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err, captured.err
    doc = json.loads(captured.out)
    assert doc["deterministic"] is False
    assert doc["ok"] is False and rc == 1
    assert any(u["target"] == "router.policy" for u in doc["unrenderable"]), doc["unrenderable"]


def test_clean_room_honours_posix_ere_allowlist(tree, tmp_path):
    """MINOR 7: the allowlist is matched with grep -E, as the scanner does.

    A POSIX class (``[[:alnum:]]``) is honoured by grep -E but mis-parsed by
    Python's ``re``, so a Python-side match silently drops the allowlist line and
    reports an allowlisted secret as a defect (over-strict).
    """
    repo, home = tree
    literal = "sk-" + "A1b2C3d4E5f6G7h8"
    _w(repo / "config" / "desired" / "router" / "registry.json",
       json.dumps({"key": literal}, indent=2))
    allow = tmp_path / "allow.txt"
    allow.write_text("sk-[[:alnum:]]{16}\n")
    rc, out, err = _run(repo, home, "clean-room", "--json", "--render-only",
                        env_extra={"SECRET_SCAN_ALLOWLIST": str(allow)})
    doc = _json(out)
    assert doc["secret_shaped"] == [], doc["secret_shaped"]
    assert rc == 0, (out, err)
    assert literal not in out and literal not in err, "the finding must not echo the literal"


def test_drift_wrapper_forwards_documented_options(tree):
    """MINOR 6: documented options must not be refused (rc 2) by the wrapper."""
    repo, home = tree
    _w(repo / "scripts" / "governance" / "configctl.py", CONFIGCTL.read_text())
    env = {"CONFIGCTL_REPO": str(repo), "CONFIGCTL_HOME": str(home),
           "CONFIGCTL_PY": PY, "CONFIGCTL_ALERT": ""}

    def run(*args):
        return subprocess.run(["bash", str(DRIFT_SH), *args], capture_output=True,
                              text=True, env=dict(os.environ, **env))

    clean = run("--target", "router.registry")
    assert clean.returncode == 0, (clean.stdout, clean.stderr)
    strict = run("--strict")
    assert strict.returncode in (0, 1), (strict.stdout, strict.stderr)

    # --actor/--reason must reach configctl, or an automated action is unattributable
    _w(home / ".hermes" / "bot" / "registry.json", json.dumps({"nope": 1}, indent=2))
    targeted = run("--target", "router.registry")
    assert targeted.returncode == 1, (targeted.stdout, targeted.stderr)
    responded = run("--respond", "--actor", "worker-admin", "--reason", "nightly attribution")
    assert responded.returncode == 0, (responded.stdout, responded.stderr)
    ledger = [json.loads(line) for line in
              (repo / "config" / "changes.jsonl").read_text().splitlines() if line.strip()]
    entry = [e for e in ledger if e.get("action") == "revert_file"][-1]
    assert entry["actor"] == "worker-admin", entry
    assert entry["reason"] == "nightly attribution", entry


def test_respond_refuses_when_another_responder_holds_the_lock(tree, tmp_path):
    """MINOR 8: the desired-state read-modify-write is serialised by a real lock.

    Without it, a concurrent nightly sweep + converge can lose an adopt. A second
    responder must refuse rather than reconcile while the lock is held.
    """
    import time
    repo, home = tree
    holder_src = tmp_path / "hold_lock.py"
    holder_src.write_text(
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('cc', {str(CONFIGCTL)!r})\n"
        "cc = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(cc)\n"
        "with cc._desired_lock():\n"
        "    print('held', flush=True)\n"
        "    import time; time.sleep(4)\n")
    env = dict(os.environ, CONFIGCTL_REPO=str(repo), CONFIGCTL_HOME=str(home))
    holder = subprocess.Popen([PY, str(holder_src)], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held", (
            "the holder must acquire the responder lock")
        _w(home / ".hermes" / "bot" / "registry.json", json.dumps({"nope": 1}, indent=2))
        rc, out, err = _run(repo, home, "respond", "--json",
                            env_extra={"CONFIGCTL_LOCK_TIMEOUT": "0.5"})
        assert rc == 1, (out, err)
        assert "lock" in err.lower(), err
        live = json.loads((home / ".hermes" / "bot" / "registry.json").read_text())
        assert live != REGISTRY, "a refused responder must not touch live"
    finally:
        holder.wait(timeout=60)
    # once released, the same run reconciles
    rc, out, err = _run(repo, home, "respond", "--json")
    assert rc == 0, (out, err)
    assert json.loads((home / ".hermes" / "bot" / "registry.json").read_text()) == REGISTRY
