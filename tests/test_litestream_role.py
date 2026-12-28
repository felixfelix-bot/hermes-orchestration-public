"""Tests for A5 Litestream continuous replication in role 24-disk-reaper.

Contract (docs/plans/PLAN-node-f-portability-and-3-2-1-order-2026-12-26.md A5):

* the dedicated playbook targets node-f only and refuses any non-node-f host;
* the release is pinned to a version + sha256 and downloaded with checksum
  verification;
* the replica lives under /data/fleet-store/litestream, never on the live DB;
* config is mode 0600, the user unit restarts on failure;
* the role reloads systemd --user, enables + restarts the unit and asserts it
  is active; no required task suppresses failures.
"""
from __future__ import annotations

import pathlib
import re

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/24-disk-reaper"
TASKS = ROLE / "tasks/litestream-replication.yml"
PLAYBOOK = ROOT / "playbook-litestream-replication.yml"
DEFAULTS = ROLE / "defaults/main.yml"


def _load(path: pathlib.Path):
    return yaml.safe_load(path.read_text())


def _flatten(tasks):
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        yield task
        for key in ("block", "rescue", "always"):
            if key in task:
                yield from _flatten(task[key])


def test_defaults_pin_litestream_version_and_checksum():
    d = _load(DEFAULTS)
    assert d["litestream_version"] == "0.5.21"
    assert re.fullmatch(r"[0-9a-f]{64}", d["litestream_sha256"])
    assert "{{ litestream_version }}" in d["litestream_download_url"]
    assert "litestream-{{ litestream_version }}-linux-x86_64.tar.gz" in d["litestream_download_url"]
    assert d["litestream_replica_root"] == "/data/fleet-store/litestream"
    paths = [db["path"] for db in d["litestream_dbs"]]
    assert any("profiles/manager/state.db" in p for p in paths)
    assert any("fleet_coordinator.db" in p for p in paths)
    for db in d["litestream_dbs"]:
        assert db["replica"].startswith("{{ litestream_replica_root }}/")
        assert db["path"] != db["replica"]


def test_playbook_targets_node-f_and_includes_the_tasks():
    play = _load(PLAYBOOK)[0]
    assert play["hosts"] == "node-f"
    blob = yaml.safe_dump(play)
    assert "fleet_node == 'node-f'" in blob
    assert any(
        t.get("ansible.builtin.include_role", {}).get("tasks_from")
        == "litestream-replication.yml"
        for t in play["tasks"]
    )


def test_tasks_install_checksum_verified_release():
    tasks = list(_flatten(_load(TASKS)))
    gets = [t for t in tasks if "ansible.builtin.get_url" in t]
    assert len(gets) == 1
    get = gets[0]["ansible.builtin.get_url"]
    assert get["checksum"] == "sha256:{{ litestream_sha256 }}"
    assert get["url"] == "{{ litestream_download_url }}"
    assert any("ansible.builtin.unarchive" in t for t in tasks)
    blob = TASKS.read_text()
    assert "{{ home_dir }}/.local/bin/litestream" in blob
    assert "~/.local/bin" not in blob


def test_config_template_is_0600_and_replication_only():
    tasks = list(_flatten(_load(TASKS)))
    config = [
        t["ansible.builtin.template"]
        for t in tasks
        if "ansible.builtin.template" in t
        and t["ansible.builtin.template"].get("src") == "litestream-hermes.yml.j2"
    ]
    assert len(config) == 1
    assert config[0]["mode"] == "0600"
    assert config[0]["dest"].endswith("/.config/litestream/hermes.yml")
    tpl = (ROLE / "templates/litestream-hermes.yml.j2").read_text()
    assert "dbs:" in tpl and "litestream_dbs" in tpl
    assert "replica:" in tpl
    # the replica root, not the live DB path, is what the template renders
    assert "litestream_replica_root" in (ROLE / "defaults/main.yml").read_text()


def test_service_unit_template_restarts_and_uses_installed_paths():
    tpl = (ROLE / "templates/litestream-hermes.service.j2").read_text()
    assert (
        "ExecStart=%h/.local/bin/litestream replicate -config "
        "%h/.config/litestream/hermes.yml" in tpl
    )
    assert "Restart=always" in tpl
    assert "WantedBy=default.target" in tpl


def test_no_required_task_suppresses_failures():
    blob = TASKS.read_text()
    assert "failed_when: false" not in blob
    assert "ignore_errors" not in blob


def test_role_reloads_enables_restarts_and_asserts_active():
    blob = TASKS.read_text()
    assert "systemctl --user daemon-reload" in blob
    assert "systemctl --user enable" in blob
    assert "is-active litestream-hermes.service" in blob
    assert "ansible.builtin.assert" in blob
    assert "ansible.builtin.meta: flush_handlers" in blob
    handlers = (ROLE / "handlers/main.yml").read_text()
    assert "restart litestream-hermes" in handlers
    assert "systemctl --user restart litestream-hermes.service" in handlers


def test_main_includes_litestream_tasks_only_for_node-f():
    blob = (ROLE / "tasks/main.yml").read_text()
    assert "litestream-replication.yml" in blob
    idx = blob.index("litestream-replication.yml")
    tail = blob[idx: idx + 400]
    assert "fleet_node == 'node-f'" in tail


def test_check_mode_does_not_turn_skipped_commands_into_inactive_service():
    """A dry run must not retry empty check-mode output until it fails."""
    tasks = {t.get("name"): t for t in _flatten(_load(TASKS))}
    query = tasks["Query litestream-hermes user unit state"]
    wait = tasks["Wait for litestream-hermes to report active"]
    assertion = tasks["Assert litestream-hermes is active"]

    # The read-only query is safe and useful in a dry run. Post-start checks
    # belong to the apply run: check mode cannot make an inactive unit active.
    assert query.get("check_mode") is False
    assert wait.get("when") == "not ansible_check_mode"
    assert assertion.get("when") == "not ansible_check_mode"
