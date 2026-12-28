#!/usr/bin/env python3
"""Tests for the converge queue (pr/converge-queue).

converge_request.sh enqueues a deploy request; converge_drain.sh (the single
owner) coalesces identical requests and runs deploy.sh once per distinct one.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRAIN = ROOT / "scripts" / "fleet" / "converge_drain.sh"
REQ = ROOT / "scripts" / "fleet" / "converge_request.sh"


def test_scripts_present():
    assert REQ.is_file() and DRAIN.is_file()


def test_drain_coalesces_identical_requests(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes" / "state").mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    log = tmp_path / "deploy.log"
    stub = repo / "scripts" / "deploy.sh"
    stub.write_text(f'#!/usr/bin/env bash\necho "$*" >> {log}\n')
    stub.chmod(0o755)
    qdir = tmp_path / "q"
    qdir.mkdir()

    env = dict(os.environ, HOME=str(home),
               HERMES_ORCH_REPO=str(repo), CONVERGE_QUEUE_DIR=str(qdir),
               CONVERGE_QUIET_S="0")

    for _ in range(3):
        subprocess.run(["bash", str(REQ), "playbook-a.yml", "--limit", "node-a"],
                       env=env, check=True)
    subprocess.run(["bash", str(REQ), "playbook-b.yml", "--no-check"], env=env, check=True)

    r = subprocess.run(["bash", str(DRAIN)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr

    lines = sorted(l for l in log.read_text().splitlines() if l.strip())
    assert lines == ["playbook-a.yml --limit node-a", "playbook-b.yml --no-check"], lines
    assert list(qdir.glob("*.req")) == [], "queue not drained"


def test_drain_publishes_results(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes" / "state").mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    stub = repo / "scripts" / "deploy.sh"
    stub.write_text("#!/usr/bin/env bash\necho STUB-RAN\n")
    stub.chmod(0o755)
    qdir = tmp_path / "q"
    qdir.mkdir()
    env = dict(os.environ, HOME=str(home),
               HERMES_ORCH_REPO=str(repo), CONVERGE_QUEUE_DIR=str(qdir),
               CONVERGE_QUIET_S="0")

    subprocess.run(["bash", str(REQ), "playbook-a.yml"], env=env, check=True)
    subprocess.run(["bash", str(DRAIN)], env=env, check=True)

    sig = subprocess.run(
        ["bash", "-c", "printf '%s\\037' playbook-a.yml | sha256sum | awk '{print $1}'"],
        capture_output=True, text=True, check=True).stdout.strip()
    done = qdir / "results" / f"{sig}.done"
    tail = qdir / "results" / f"{sig}.tail"
    assert done.is_file(), "drain did not publish a result"
    body = done.read_text()
    assert "ts=" in body and "rc=0" in body, body
    assert "STUB-RAN" in tail.read_text()


def test_drain_noop_when_empty(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes" / "state").mkdir(parents=True)
    env = dict(os.environ, HOME=str(home), CONVERGE_QUEUE_DIR=str(tmp_path / "q"),
               CONVERGE_QUIET_S="0")
    r = subprocess.run(["bash", str(DRAIN)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
