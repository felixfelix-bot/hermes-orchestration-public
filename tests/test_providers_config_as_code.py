"""The shipped providers.yaml must be the source of quota limits.

Before 2026-12-10 the file did not exist, so `_load_limits()` fell back to
hardcoded module constants: a quota decision driven by numbers no reviewer could
see. These tests pin the config-as-code contract:

  * the repo file exists, parses, and declares both window caps
  * the tracker reads them instead of the defaults
  * monthly is NOT declared (a 30d window contains the 7d one, so a monthly cap
    copied from the weekly one makes "monthly exhausted" arithmetic, not usage)
  * no reset timestamp is invented — we have no provider-issued one
"""
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
repo_cfg = REPO / "scripts" / "engine" / "config" / "providers.yaml"

sys.path.insert(0, str(REPO / "scripts" / "engine"))
sys.path.insert(0, str(REPO / "scripts" / "engine" / "src"))


def _tracker():
    return importlib.import_module("src.ollama_quota_tracker")


def test_providers_yaml_is_committed_with_both_window_caps():
    assert repo_cfg.is_file(), "scripts/engine/config/providers.yaml is not committed"
    oc = yaml.safe_load(repo_cfg.read_text())["ollama_cloud"]
    assert oc["included_quota_tokens_session"] > 0
    assert oc["included_quota_tokens_weekly"] > 0


def test_monthly_cap_is_not_declared():
    """Declaring monthly makes monthly_is_quota true; 30d contains 7d, so a
    weekly-sized monthly cap reads >100% permanently."""
    oc = yaml.safe_load(repo_cfg.read_text())["ollama_cloud"]
    assert "included_quota_tokens_monthly" not in oc


def test_no_reset_anchor_is_invented():
    oc = yaml.safe_load(repo_cfg.read_text())["ollama_cloud"]
    assert not [k for k in oc if "reset" in k]


def test_tracker_loads_limits_from_config_not_defaults(tmp_path):
    t = _tracker()
    cfg = tmp_path / "providers.yaml"
    cfg.write_text(yaml.safe_dump({"ollama_cloud": {
        "included_quota_tokens_session": 111_111,
        "included_quota_tokens_weekly": 222_222,
    }}))
    session, weekly, _monthly, monthly_is_quota = t._load_limits(str(cfg))
    assert session == 111_111
    assert weekly == 222_222
    assert monthly_is_quota is False


def test_tracker_falls_back_when_config_absent(tmp_path):
    t = _tracker()
    session, weekly, _monthly, monthly_is_quota = t._load_limits(str(tmp_path / "nope.yaml"))
    assert session == t.DEFAULT_SESSION_LIMIT
    assert weekly == t.DEFAULT_WEEKLY_LIMIT
    assert monthly_is_quota is False


def test_committed_config_matches_the_defaults_it_replaces():
    """The deployed file must not silently change routing: its caps equal the
    constants they replace, so shipping it is behaviour-preserving."""
    t = _tracker()
    session, weekly, _m, _q = t._load_limits(str(repo_cfg))
    assert session == t.DEFAULT_SESSION_LIMIT
    assert weekly == t.DEFAULT_WEEKLY_LIMIT


@pytest.mark.parametrize("existing", [False, True])
def test_real_ansible_check_apply_and_mismatch(tmp_path, existing):
    """Execute the actual role task slice, never a parallel implementation."""
    ansible = shutil.which("ansible-playbook")
    assert ansible, "Install ansible-core to execute the deploy regression test"
    tasks = yaml.safe_load((REPO / "roles/29-live-router/tasks/main.yml").read_text())
    start = next(i for i, t in enumerate(tasks) if t["name"] == "Ensure the router config dir exists")
    end = next(i for i, t in enumerate(tasks) if t["name"] == "Assert the deployed caps are usable AND match the repo source")
    selected = tasks[start:end + 1]
    target = tmp_path / "bot" / "config" / "providers.yaml"
    target.parent.parent.mkdir()
    if existing:
        target.parent.mkdir()
        target.write_text("ollama_cloud: {included_quota_tokens_session: 1, included_quota_tokens_weekly: 2}\n")
    before = target.read_bytes() if existing else None
    env = dict(os.environ, ANSIBLE_LOCAL_TEMP=str(tmp_path / "ansible-local"),
               ANSIBLE_REMOTE_TEMP=str(tmp_path / "ansible-remote"), ANSIBLE_NOCOLOR="1")

    def run(task_list, *flags):
        play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
                 "vars": {"repo_dir": str(REPO), "bot_dir": str(target.parent.parent),
                          "ansible_python_interpreter": sys.executable},
                 "tasks": task_list,
                 "handlers": [{"name": "router-reload", "ansible.builtin.debug": {"msg": "isolated handler"}}]}]
        playbook = tmp_path / "play.yml"
        playbook.write_text(yaml.safe_dump(play))
        return subprocess.run([ansible, "-i", "localhost,", str(playbook), *flags],
                              cwd=tmp_path, env=env, text=True, capture_output=True, timeout=90)

    syntax = run(selected, "--syntax-check")
    assert syntax.returncode == 0, syntax.stdout + syntax.stderr
    check = run(selected, "--check")
    assert check.returncode == 0, check.stdout + check.stderr
    assert (target.read_bytes() if target.exists() else None) == before
    apply = run(selected)
    assert apply.returncode == 0, apply.stdout + apply.stderr
    assert target.read_bytes() == repo_cfg.read_bytes()
    again = run(selected)
    assert again.returncode == 0, again.stdout + again.stderr
    assert "changed=0" in again.stdout
    target.write_text("ollama_cloud: {included_quota_tokens_session: 1, included_quota_tokens_weekly: 2}\n")
    verify_start = next(i for i, t in enumerate(selected)
                        if t["name"] == "Read back the deployed provider config")
    mismatch = run(selected[verify_start:])  # verify without repairing injected drift
    assert mismatch.returncode != 0
    assert "does not match the repo" in mismatch.stdout


def test_minimal_config_preserves_other_consumers(tmp_path):
    mapping = importlib.import_module("src.model_mapping")
    pricing = importlib.import_module("src.realtime_pricing")
    missing = str(tmp_path / "absent.yaml")
    assert mapping.load_model_map(repo_cfg) == mapping.load_model_map(missing)
    for provider in ("openrouter", "chutes", "zai"):
        assert pricing.published_model_rates(provider, str(repo_cfg)) == pricing.published_model_rates(provider, missing)
