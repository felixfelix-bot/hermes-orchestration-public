"""Test: role 51-repo-first must install every manifest authority=repo file
that no other role deploys (the "orphan" reconcile gap, t_a7b71cae).

Background (2026-10-14 drift run): scripts/engine/session-lifecycle-profiles.txt
(engine-top rule) and scripts/fleet/bulk_lock_tripwire.py (fleet-scripts rule)
were DRIFTED_REPO_NEWER with NO owning role — no playbook converge could ever
reconcile them, so they stayed stale forever. Role 51 (repo-first enforcement)
is the correct home: its charter is installing the repo-first manifest surface.
"""
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
ROLE_TASKS = REPO / "roles" / "51-repo-first" / "tasks" / "main.yml"

# (repo src path, live dest under one of role 51's dirs)
ORPHANS = [
    ("scripts/engine/session-lifecycle-profiles.txt", "bot_dir", "session-lifecycle-profiles.txt"),
    ("scripts/fleet/bulk_lock_tripwire.py", "scripts_dir", "bulk_lock_tripwire.py"),
]


def _role51_copy_loop():
    doc = yaml.safe_load(ROLE_TASKS.read_text())
    for task in doc:
        if isinstance(task, dict) and "loop" in task and "copy" in task:
            return task["loop"]
    raise AssertionError("role 51 has no copy task with a loop")


@pytest.mark.parametrize("src,dest_dir,dest_name", ORPHANS)
def test_role51_installs_manifest_orphans(src, dest_dir, dest_name):
    loop = _role51_copy_loop()
    matches = [i for i in loop if i.get("src", "").endswith(src)]
    assert matches, (
        f"role 51 copy loop does not install {src}: no Ansible role deploys it, "
        "so a converge can never reconcile its drift (t_a7b71cae orphan gap)"
    )
    item = matches[0]
    assert dest_dir in item["dest"], f"dest {item['dest']!r} does not target {dest_dir}"
    assert item["dest"].endswith("/" + dest_name), f"dest {item['dest']!r} wrong leaf name"
    assert item.get("mode") in ("0644", "0755"), "mode missing"
