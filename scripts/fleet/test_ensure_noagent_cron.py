#!/usr/bin/env python3
"""Tests for ensure_noagent_cron.py CLI-store consistency (t_e2f5577b round 2).

The hermes CLI resolves its cron store from the profile/home it runs under.
A --jobs store of the DEFAULT home must therefore be edited WITHOUT ``-p``
(and with HERMES_HOME pinned to that home), or the edit lands in the manager
profile store — the cross-store drift class this card exists to close.
"""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ensure_noagent_cron as m  # noqa: E402


def _fake_hermes(tmp: Path) -> Path:
    bin_dir = tmp / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "hermes"
    fake.write_text(
        "#!/bin/sh\n"
        "echo \"$@\" >> \"$RECORDED\"\n"
        "echo \"HERMES_HOME=$HERMES_HOME\" >> \"$RECORDED\"\n"
        "exit 0\n"
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return fake


def _store(tmp: Path, shape: str) -> Path:
    # shape: "default" -> <tmp>/.hermes/cron/jobs.json
    #        "manager" -> <tmp>/.hermes/profiles/manager/cron/jobs.json
    if shape == "default":
        p = tmp / ".hermes" / "cron" / "jobs.json"
    else:
        p = tmp / ".hermes" / "profiles" / shape / "cron" / "jobs.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"jobs": [
        {"id": "abc123", "name": "gov", "enabled": True, "no_agent": False},
    ]}))
    return p


def _run(tmp: Path, store: Path, fake: Path) -> tuple[int, Path]:
    recorded = tmp / "recorded.txt"
    os.environ["RECORDED"] = str(recorded)
    rc = m.main(["--jobs", str(store), "--job", "abc123:gov.sh",
                 "--hermes-bin", str(fake)])
    return rc, recorded


def test_default_home_store_edits_without_profile(tmp_path):
    fake = _fake_hermes(tmp_path)
    store = _store(tmp_path, "default")
    rc, recorded = _run(tmp_path, store, fake)
    assert rc == 0
    argv, env_line = recorded.read_text().strip().splitlines()
    assert "cron" in argv and "edit" in argv and "abc123" in argv
    assert "-p" not in argv.split(), argv
    assert env_line == f"HERMES_HOME={tmp_path / '.hermes'}", env_line


def test_profile_store_edits_with_derived_profile(tmp_path):
    fake = _fake_hermes(tmp_path)
    store = _store(tmp_path, "manager")
    rc, recorded = _run(tmp_path, store, fake)
    assert rc == 0
    argv, env_line = recorded.read_text().strip().splitlines()
    toks = argv.split()
    assert "-p" in toks and toks[toks.index("-p") + 1] == "manager", argv
    assert env_line == f"HERMES_HOME={tmp_path / '.hermes' / 'profiles' / 'manager'}", env_line


def test_missing_job_skipped_cleanly(tmp_path):
    fake = _fake_hermes(tmp_path)
    store = _store(tmp_path, "default")
    rc, _ = _run(tmp_path, store, fake)
    assert rc == 0


def test_already_no_agent_is_a_noop(tmp_path):
    fake = _fake_hermes(tmp_path)
    store = _store(tmp_path, "default")
    data = json.loads(store.read_text())
    data["jobs"][0]["no_agent"] = True
    data["jobs"][0]["script"] = "gov.sh"
    store.write_text(json.dumps(data))
    rc, recorded = _run(tmp_path, store, fake)
    assert rc == 0
    assert not recorded.exists(), "CLI must not run for an already-converted job"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
