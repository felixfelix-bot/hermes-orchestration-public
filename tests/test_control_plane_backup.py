#!/usr/bin/env python3
"""Tests for control_plane_backup.py — restic backup of the control-plane bundle.

Run:
  python3 -m pytest tests/test_control_plane_backup.py -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fleet" / "control_plane_backup.py"

pytestmark = pytest.mark.skipif(
    shutil.which("restic") is None or shutil.which("git") is None,
    reason="restic and git are required",
)


def _load_module():
    spec = importlib.util.spec_from_file_location("control_plane_backup", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _make_db(path: Path, rows: int = 3) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, content TEXT)")
        conn.executemany(
            "INSERT INTO messages(content) VALUES (?)",
            [(f"message {i}",) for i in range(rows)],
        )
        conn.commit()
    finally:
        conn.close()


def _git(cwd: Path, *args: str) -> None:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="operator@example.com",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="operator@example.com",
    )
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )


def _make_bare_kanban(home: Path) -> Path:
    work = home.parent / "kanban-work"
    work.mkdir(parents=True, exist_ok=True)
    _git(work, "init", "-q", "-b", "master")
    (work / "boards").mkdir()
    (work / "boards" / "index.json").write_text('{"boards": []}\n')
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "initial boards")
    bare = home / "hermes-kanban-bare"
    bare.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(work), str(bare)],
        check=True,
        capture_output=True,
        text=True,
    )
    return bare


def _sandbox(tmp_path: Path) -> dict[str, Path]:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".hermes/profiles/manager").mkdir(parents=True)
    _make_db(home / ".hermes/profiles/manager/state.db", rows=4)
    _make_db(home / ".hermes/bot/fleet_coordinator.db", rows=2)
    _make_db(home / ".hermes/kanban/boards/alpha/kanban.db", rows=1)

    (home / ".hermes/keys").mkdir(parents=True)
    (home / ".hermes/keys/fleet-age.key").write_text("key-material\n")
    (home / ".hermes/config.yaml").write_text("log_level: info\n")
    (home / ".hermes/cron").mkdir()
    (home / ".hermes/cron/jobs.tab").write_text("job\n")
    (home / ".hermes/bot/coordinator_backup.yaml").write_text("keep: 12\n")
    # Live SQLite sidecars are transient and can vanish between restic's scan
    # and open; the consistent DB copies staged by snapshot_sqlite supersede them.
    (home / ".hermes/bot/fleet_coordinator.db-shm").write_bytes(b"volatile")
    (home / ".hermes/bot/fleet_coordinator.db-wal").write_bytes(b"volatile")
    (home / ".hermes/bot/backups").mkdir(parents=True)
    (home / ".hermes/bot/backups/old.bin").write_bytes(b"do-not-include")
    (home / ".hermes/bot/fleet_lkg").mkdir(parents=True)
    (home / ".hermes/bot/fleet_lkg/last-good.bin").write_bytes(b"bulk-cache")
    (home / ".local/share/signal-cli").mkdir(parents=True)
    (home / ".local/share/signal-cli/account.db").write_text("signal state\n")
    (home / ".local/share/signal-cli/attachments").mkdir()
    (home / ".local/share/signal-cli/attachments/big.bin").write_bytes(b"bulk")
    (home / ".hermes/kanban/boards/alpha/attachments").mkdir()
    (home / ".hermes/kanban/boards/alpha/attachments/f.bin").write_bytes(b"bulk")
    (home / ".hermes/kanban/boards/alpha/workspaces/wt").mkdir(parents=True)
    (home / ".hermes/kanban/boards/alpha/workspaces/wt/big.bin").write_bytes(b"bulk")
    (home / ".ssh").mkdir()
    (home / ".ssh/id_ed25519").write_text("not-a-real-key\n")
    (home / ".config/systemd/user").mkdir(parents=True)
    (home / ".config/systemd/user/hermes-gateway.service").write_text("[Unit]\n")
    (home / "secrets").mkdir()
    (home / "secrets/token.txt").write_text("token\n")

    # ~/hermes-orchestration is a symlink on the real hosts; the backup must
    # resolve it and record the mapping so a restore can recreate the link.
    real_repo = home / "repos/hermes-orchestration"
    (real_repo / "inventory").mkdir(parents=True)
    (real_repo / "inventory/hosts.yml").write_text("node-f: {}\n")
    os.symlink(real_repo, home / "hermes-orchestration")
    _make_bare_kanban(home)

    fips = tmp_path / "etc-fips"
    fips.mkdir()
    (fips / "fips.yaml").write_text("node: test\n")
    (fips / "fips.yaml").chmod(0o600)
    (fips / "fips.key").write_text("secret-key\n")
    (fips / "fips.key").chmod(0o600)

    return {
        "home": home,
        "fips": fips,
        "staging": tmp_path / "staging",
        "repo": tmp_path / "repo",
        "replica": tmp_path / "replica",
        "log": tmp_path / "backup.log",
    }


def _run(
    sb: dict[str, Path],
    *extra: str,
    password: str = "test-password",
    path_prefix: Path | None = None,
    include_staging: bool = True,
    staging_root: Path | None = None,
):
    env = dict(os.environ)
    env.pop("RESTIC_PASSWORD_FILE", None)
    env.pop("RESTIC_FROM_PASSWORD_FILE", None)
    env["RESTIC_PASSWORD"] = password
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}:{env['PATH']}"
    cmd = [
        sys.executable,
        str(SCRIPT),
        "--home",
        str(sb["home"]),
        "--fips-dir",
        str(sb["fips"]),
        "--primary",
        str(sb["repo"]),
        "--log",
        str(sb["log"]),
        "--json",
        *extra,
    ]
    if include_staging:
        cmd[cmd.index("--primary"):cmd.index("--primary")] = [
            "--staging-root",
            str(staging_root or sb["staging"]),
        ]
    return subprocess.run(cmd, capture_output=True, text=True, env=env)


def _restic(repo: Path, password: str, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["RESTIC_PASSWORD"] = password
    return subprocess.run(
        ["restic", "-r", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
    )


def _drill(repo: Path, tmp_root: Path, *extra: str):
    env = dict(os.environ)
    env.pop("RESTIC_PASSWORD_FILE", None)
    env.pop("RESTIC_FROM_PASSWORD_FILE", None)
    env["RESTIC_PASSWORD"] = "test-password"
    cmd = [
        sys.executable,
        str(ROOT / "scripts" / "fleet" / "control_plane_restore_drill.py"),
        "--repo",
        str(repo),
        "--tmp-root",
        str(tmp_root),
        "--json",
        *extra,
    ]
    return subprocess.run(cmd, capture_output=True, text=True, env=env)


def _init_repo(repo: Path, password: str = "test-password") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    proc = _restic(repo, password, "init")
    assert proc.returncode == 0, proc.stderr


def test_snapshot_sqlite_is_consistent_and_readable(tmp_path):
    mod = _load_module()
    src = tmp_path / "state.db"
    _make_db(src, rows=5)
    dst = tmp_path / "stage" / "manager-state.db"

    info = mod.snapshot_sqlite(src, dst)

    assert info["tables"] >= 1
    conn = sqlite3.connect(str(dst))
    try:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 5
    finally:
        conn.close()


def test_backup_stages_databases_and_bundles_kanban_repo(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    proc = _run(sb, "--no-prune")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
    assert summary["snapshot_id"]
    assert summary["replicas"] == {}

    # The staged, consistent DB copies exist in the snapshot.
    listing = _restic(sb["repo"], "test-password", "ls", "latest").stdout
    assert "db/manager-state.db" in listing
    assert "db/bot/fleet_coordinator.db" in listing
    assert "db/boards/alpha/kanban.db" in listing
    assert "db/kanban-bare.bundle" in listing
    assert ".hermes/keys/fleet-age.key" in listing
    assert ".hermes/config.yaml" in listing
    assert ".local/share/signal-cli/account.db" in listing
    assert "etc-fips/fips.yaml" in listing
    # The symlinked repo is stored at its resolved path.
    assert "repos/hermes-orchestration/inventory/hosts.yml" in listing
    # Transient SQLite sidecars are not needed when the DB was staged through
    # the online backup API. Their absence makes restic runs deterministic.
    assert "fleet_coordinator.db-shm" not in listing
    assert "fleet_coordinator.db-wal" not in listing
    # Bulk local snapshots/caches/attachments are excluded.
    assert "old.bin" not in listing
    assert "last-good.bin" not in listing
    assert "attachments/big.bin" not in listing
    assert "attachments/f.bin" not in listing
    assert "workspaces/wt/big.bin" not in listing
    # Staging directory is cleaned up after a successful run.
    assert not list(sb["staging"].glob("control-plane-*"))

    # Restore the snapshot and read the staged manager DB.
    restore = tmp_path / "restore"
    res = _restic(sb["repo"], "test-password", "restore", "latest", "--target", str(restore))
    assert res.returncode == 0, res.stderr
    staged = list(restore.rglob("db/manager-state.db"))
    assert len(staged) == 1
    conn = sqlite3.connect(str(staged[0]))
    try:
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 4
    finally:
        conn.close()

    # The kanban git bundle restores to a usable bundle with refs.
    bundle = list(restore.rglob("db/kanban-bare.bundle"))
    assert len(bundle) == 1
    heads = subprocess.run(
        ["git", "bundle", "list-heads", str(bundle[0])],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "refs/heads/master" in heads

    # The manifest records the symlink mapping and FIPS restore metadata.
    manifest = json.loads(list(restore.rglob("manifest.json"))[0].read_text())
    assert manifest["symlinks"][str(sb["home"] / "hermes-orchestration")] == str(
        sb["home"] / "repos/hermes-orchestration"
    )
    assert manifest["fips"]["staged_via_sudo"] is False
    assert manifest["fips"]["restore_owner"] == "root:root"
    assert manifest["fips"]["restore_mode"] == "0600"
    assert manifest["databases"]


def test_backup_copies_snapshot_to_replica(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    _init_repo(sb["replica"])
    proc = _run(sb, "--no-prune", "--replica", str(sb["replica"]))
    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
    entry = summary["replicas"][str(sb["replica"])]
    assert entry["ok"] is True and entry["snapshot_id"] and entry["tree"]

    snaps = json.loads(
        _restic(sb["replica"], "test-password", "snapshots", "--json").stdout
    )
    assert [s["short_id"] for s in snaps] == [entry["snapshot_id"]]
    assert snaps[0]["tree"] == entry["tree"]


def test_prune_and_replica_copy_are_scoped_to_this_host(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    _init_repo(sb["replica"])
    other = tmp_path / "other-host-data.txt"
    other.write_text("other host\n")
    res = _restic(
        sb["repo"],
        "test-password",
        "backup",
        str(other),
        "--host",
        "node-a",
        "--tag",
        "fleet-critical",
    )
    assert res.returncode == 0, res.stderr

    # Prune is enabled here: it must scope forget to this host's control-plane
    # snapshots and replication must copy only this snapshot.
    proc = _run(sb, "--replica", str(sb["replica"]))
    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True

    primary = json.loads(
        _restic(sb["repo"], "test-password", "snapshots", "--json").stdout
    )
    assert any(
        s["hostname"] == "node-a" and "fleet-critical" in s.get("tags", [])
        for s in primary
    )
    replica = json.loads(
        _restic(sb["replica"], "test-password", "snapshots", "--json").stdout
    )
    assert len(replica) == 1
    assert replica[0]["short_id"] == summary["replicas"][str(sb["replica"])]["snapshot_id"]
    assert "node-a" not in [s["hostname"] for s in replica]


def test_backup_reports_and_copies_its_own_snapshot_not_a_newer_one(tmp_path):
    """A concurrent same-host backup must not hijack this run's prune/copy."""
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    _init_repo(sb["replica"])
    real = shutil.which("restic")
    assert real

    decoy = tmp_path / "concurrent-run.txt"
    decoy.write_text("snapshot from a concurrent control-plane backup\n")
    shim_dir = tmp_path / "shim-bin"
    shim_dir.mkdir()
    shim = shim_dir / "restic"
    shim.write_text(
        "#!/bin/sh\n"
        'REAL="%s"\n'
        'repo=""\n'
        'if [ "$1" = "-r" ]; then repo="$2"; fi\n'
        '"$REAL" "$@"\n'
        'rc=$?\n'
        'if [ "$rc" -eq 0 ] && [ -n "$repo" ]; then\n'
        '  case "$*" in\n'
        '    *" backup "*)\n'
        '      host=""\n'
        '      prev=""\n'
        '      for a in "$@"; do\n'
        '        if [ "$prev" = "--host" ]; then host="$a"; fi\n'
        '        prev="$a"\n'
        '      done\n'
        '      if [ -n "$host" ]; then\n'
        '        "$REAL" -r "$repo" backup "%s" --host "$host" \\\n'
        '          --tag control-plane --quiet >/dev/null 2>&1\n'
        '      fi\n'
        '      ;;\n'
        '  esac\n'
        'fi\n'
        'exit $rc\n' % (real, decoy)
    )
    shim.chmod(0o755)

    # The shim lands a second, newer same-host control-plane snapshot right
    # after our backup command returns.
    proc = _run(
        sb,
        "--no-prune",
        "--replica",
        str(sb["replica"]),
        path_prefix=shim_dir,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True, summary

    primary = json.loads(
        _restic(sb["repo"], "test-password", "snapshots", "--json").stdout
    )
    cp = [s for s in primary if "control-plane" in s.get("tags", [])]
    assert len(cp) == 2, cp
    newest = max(cp, key=lambda s: s["time"])
    # The decoy really is the newest same-host control-plane snapshot, so the
    # old "newest snapshot" logic would have reported/copied it.
    assert newest["short_id"] != summary["snapshot_id"]
    ours = next(s for s in cp if s["short_id"] == summary["snapshot_id"])
    assert ours["tree"] != newest["tree"]
    assert decoy.name in _restic(sb["repo"], "test-password", "ls", newest["id"]).stdout
    assert decoy.name not in _restic(
        sb["repo"], "test-password", "ls", ours["id"]
    ).stdout

    entry = summary["replicas"][str(sb["replica"])]
    assert entry["ok"] is True, entry
    assert entry["tree"] == ours["tree"]

    replica = json.loads(
        _restic(sb["replica"], "test-password", "snapshots", "--json").stdout
    )
    assert len(replica) == 1
    assert replica[0]["tree"] == ours["tree"]
    replica_ls = _restic(sb["replica"], "test-password", "ls", "latest").stdout
    assert decoy.name not in replica_ls


def test_backup_snapshot_id_parsed_from_backup_json():
    mod = _load_module()
    stdout = (
        '{"message_type":"status","percent_done":0.5}\n'
        '{"message_type":"summary","files_new":3,"snapshot_id":"'
        + "a" * 64
        + '"}\n'
    )
    snap = mod._snapshot_from_backup_output(stdout)
    assert snap is not None
    assert snap["id"] == "a" * 64
    assert snap["short_id"] == "a" * 8
    assert mod._snapshot_from_backup_output('{"message_type":"status"}\n') is None
    assert mod._snapshot_from_backup_output("") is None


def test_dry_run_plans_without_creating_repo(tmp_path):
    sb = _sandbox(tmp_path)
    repo = tmp_path / "dry-run-repo"
    env = dict(os.environ)
    env["RESTIC_PASSWORD"] = "test-password"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--home",
            str(sb["home"]),
            "--fips-dir",
            str(sb["fips"]),
            "--staging-root",
            str(sb["staging"]),
            "--primary",
            str(repo),
            "--log",
            str(sb["log"]),
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["dry_run"] is True
    assert summary["snapshot_id"] is None
    assert any(p.endswith("manager/state.db") for p in summary["planned_databases"])
    assert any(p.endswith("hermes-kanban-bare") for p in summary["planned_paths"])
    assert not repo.exists()
    assert not list(sb["staging"].glob("control-plane-*"))


def test_missing_optional_paths_are_skipped(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    shutil.rmtree(sb["home"] / ".local/share/signal-cli")
    proc = _run(sb, "--no-prune")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
    listing = _restic(sb["repo"], "test-password", "ls", "latest").stdout
    assert "signal-cli" not in listing


def test_missing_kanban_repo_is_an_error(tmp_path):
    """The kanban origin bundle is required, matching the restore drill."""
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    _init_repo(sb["replica"])
    shutil.rmtree(sb["home"] / "hermes-kanban-bare")
    proc = _run(sb, "--no-prune", "--replica", str(sb["replica"]))
    assert proc.returncode != 0
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert any("kanban repo not found" in e for e in summary["errors"])
    snaps = json.loads(
        _restic(sb["repo"], "test-password", "snapshots", "--json").stdout or "[]"
    )
    assert snaps == []


def test_empty_kanban_repo_bundle_is_an_error(tmp_path):
    """A bare repo with no refs produces no usable bundle -> fail."""
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    shutil.rmtree(sb["home"] / "hermes-kanban-bare")
    _git(sb["home"], "init", "-q", "--bare", "hermes-kanban-bare")
    proc = _run(sb, "--no-prune")
    assert proc.returncode != 0
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert any("kanban bundle" in e for e in summary["errors"])


def test_symlinked_required_fips_file_is_an_error(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    real = tmp_path / "real-fips.key"
    real.write_text("secret-key\n")
    (sb["fips"] / "fips.key").unlink()
    (sb["fips"] / "fips.key").symlink_to(real)
    proc = _run(sb, "--no-prune")
    assert proc.returncode != 0
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert any("symlink" in e for e in summary["errors"])


def test_sudo_staged_symlinked_fips_file_is_an_error(tmp_path, monkeypatch, capsys):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    fips = sb["fips"]
    real = tmp_path / "real-fips.key"
    real.write_text("secret-key\n")
    (fips / "fips.key").unlink()
    (fips / "fips.key").symlink_to(real)
    # Trigger the sudo path: unreadable active file.
    (fips / "fips.yaml").chmod(0o000)

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    fake_sudo = fake_bin / "sudo"
    fake_sudo.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "-n" ] && shift\n'
        '[ "$1" = "chown" ] && exit 0\n'
        'exec "$@"\n'
    )
    fake_sudo.chmod(0o755)

    mod = _load_module()
    monkeypatch.setattr(mod, "DEFAULT_FIPS_SOURCES", (str(fips),))
    monkeypatch.delenv("RESTIC_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("RESTIC_FROM_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("RESTIC_PASSWORD", "test-password")
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{fake_bin}:{old_path}"
    try:
        rc = mod.main(
            [
                "--home", str(sb["home"]),
                "--fips-dir", str(fips),
                "--staging-root", str(sb["staging"]),
                "--primary", str(sb["repo"]),
                "--log", str(sb["log"]),
                "--no-prune",
                "--json",
            ]
        )
    finally:
        os.environ["PATH"] = old_path
    out = capsys.readouterr().out
    assert rc != 0, out
    summary = json.loads(out)
    assert summary["ok"] is False
    assert any(
        "not a regular file" in e or "is a symlink" in e
        for e in summary["errors"]
    )


def test_restore_drill_fips_helper_rejects_symlink(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "control_plane_restore_drill",
        ROOT / "scripts" / "fleet" / "control_plane_restore_drill.py",
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)

    real = tmp_path / "real.key"
    real.write_text("k\n")
    real.chmod(0o600)
    link = tmp_path / "fips.key"
    link.symlink_to(real)
    assert mod._fips_file_problem(link) == "is a symlink"
    good = tmp_path / "good.key"
    good.write_text("k\n")
    good.chmod(0o600)
    assert mod._fips_file_problem(good) is None
    assert mod._fips_file_problem(tmp_path / "missing.key") == "missing"
    loose = tmp_path / "loose.yaml"
    loose.write_text("y\n")
    loose.chmod(0o644)
    assert "mode" in mod._fips_file_problem(loose)


def test_static_fips_file_with_non_0600_mode_is_an_error(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    (sb["fips"] / "fips.key").chmod(0o644)
    proc = _run(sb, "--no-prune")
    assert proc.returncode != 0
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert any("mode" in e and "0600" in e for e in summary["errors"])
    snaps = json.loads(
        _restic(sb["repo"], "test-password", "snapshots", "--json").stdout or "[]"
    )
    assert snaps == []


def test_fips_dir_missing_required_files_is_an_error(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    (sb["fips"] / "fips.key").unlink()
    proc = _run(sb, "--no-prune")
    assert proc.returncode != 0
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert any("missing required files" in e and "fips.key" in e for e in summary["errors"])
    snaps = json.loads(
        _restic(sb["repo"], "test-password", "snapshots", "--json").stdout or "[]"
    )
    assert snaps == []


def test_missing_fips_dir_is_an_error(tmp_path):
    """The control-plane bundle needs /etc/fips; absence is not optional."""
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    shutil.rmtree(sb["fips"])
    proc = _run(sb, "--no-prune")
    assert proc.returncode != 0
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert any("FIPS dir" in e for e in summary["errors"])
    snaps = json.loads(
        _restic(sb["repo"], "test-password", "snapshots", "--json").stdout or "[]"
    )
    assert snaps == []


@pytest.mark.parametrize("pattern", ["db", "manifest.json", "etc-fips", "fips.yaml"])
def test_excluding_required_staged_content_fails_the_run(tmp_path, pattern):
    """Exclusions that drop staged DBs/manifest/FIPS must not report success."""
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    _init_repo(sb["replica"])
    proc = _run(
        sb,
        "--no-prune",
        "--replica",
        str(sb["replica"]),
        "--exclude",
        pattern,
    )
    assert proc.returncode != 0, proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert any("is missing" in e or "not have been excluded" in e for e in summary["errors"])
    replica = json.loads(
        _restic(sb["replica"], "test-password", "snapshots", "--json").stdout or "[]"
    )
    assert replica == []


def test_snapshot_id_selects_this_hosts_control_plane_snapshot(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    # An unrelated older backup from another host in the same repo.
    other = tmp_path / "other-host-data.txt"
    other.write_text("other host\n")
    res = _restic(
        sb["repo"],
        "test-password",
        "backup",
        str(other),
        "--host",
        "node-a",
        "--tag",
        "fleet-critical",
    )
    assert res.returncode == 0, res.stderr

    proc = _run(sb, "--no-prune", "--host", "node-f-test")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
    snaps = json.loads(
        _restic(sb["repo"], "test-password", "snapshots", "--json").stdout
    )
    chosen = [s for s in snaps if s["short_id"] == summary["snapshot_id"]]
    assert len(chosen) == 1
    assert chosen[0]["hostname"] == "node-f-test"
    assert "control-plane" in chosen[0]["tags"]


def test_restore_drill_rejects_decoy_manifest_in_extra_path(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    decoy_dir = sb["home"] / "decoy" / "control-plane-evil"
    decoy_dir.mkdir(parents=True)
    (decoy_dir / "manifest.json").write_text(
        json.dumps({"bundle": "control-plane", "host": "node-f", "databases": []})
    )
    proc = _run(sb, "--no-prune", "--extra-path", str(sb["home"] / "decoy"))
    assert proc.returncode == 0, proc.stderr + proc.stdout

    drill = _drill(sb["repo"], tmp_path)
    assert drill.returncode == 1
    report = json.loads(drill.stdout)
    assert report["ok"] is False
    assert any(c["name"] == "manifest unique" and not c["ok"] for c in report["checks"])


def test_restore_drill_passes_on_backup(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    proc = _run(sb, "--no-prune")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    backup = json.loads(proc.stdout)

    env = dict(os.environ)
    env["RESTIC_PASSWORD"] = "test-password"
    drill_script = ROOT / "scripts" / "fleet" / "control_plane_restore_drill.py"
    drill = subprocess.run(
        [
            sys.executable,
            str(drill_script),
            "--repo",
            str(sb["repo"]),
            "--tmp-root",
            str(tmp_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert drill.returncode == 0, drill.stderr + drill.stdout
    report = json.loads(drill.stdout)
    assert report["ok"] is True
    assert report["snapshot_id"] == backup["snapshot_id"]
    assert all(c["ok"] for c in report["checks"])
    assert report.get("target_removed") is True


def test_restore_drill_selects_requested_host(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    proc = _run(sb, "--no-prune")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    backup = json.loads(proc.stdout)

    # A newer control-plane snapshot from another host must not shadow ours.
    other = tmp_path / "other-host.txt"
    other.write_text("other host\n")
    res = _restic(
        sb["repo"],
        "test-password",
        "backup",
        str(other),
        "--host",
        "other-host",
        "--tag",
        "control-plane",
    )
    assert res.returncode == 0, res.stderr

    drill = _drill(sb["repo"], tmp_path, "--host", backup["host"])
    assert drill.returncode == 0, drill.stderr + drill.stdout
    report = json.loads(drill.stdout)
    assert report["ok"] is True
    assert report["snapshot_id"] == backup["snapshot_id"]
    assert report["host"] == backup["host"]
    assert any(
        c["name"] == "manifest host matches requested host" and c["ok"]
        for c in report["checks"]
    )


def test_restore_drill_refuses_existing_target_and_leaves_it_intact(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    assert _run(sb, "--no-prune").returncode == 0

    target = tmp_path / "important"
    target.mkdir()
    sentinel = target / "keep.txt"
    sentinel.write_text("do not delete\n")

    drill = _drill(sb["repo"], tmp_path, "--target", str(target))
    assert drill.returncode == 1
    report = json.loads(drill.stdout)
    assert report["ok"] is False
    assert any("--target exists" in e for e in report["errors"])
    assert sentinel.read_text() == "do not delete\n"
    assert target.is_dir()


def test_restore_drill_never_deletes_caller_supplied_target(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    assert _run(sb, "--no-prune").returncode == 0

    target = tmp_path / "drill-out"
    drill = _drill(sb["repo"], tmp_path, "--target", str(target))
    assert drill.returncode == 0, drill.stderr + drill.stdout
    report = json.loads(drill.stdout)
    assert report["ok"] is True
    assert report.get("target_removed") is not True
    assert target.is_dir()
    assert list(target.rglob("manifest.json"))


def test_restore_drill_reports_missing_restored_path_without_traceback(tmp_path):
    sb = _sandbox(tmp_path)
    shutil.rmtree(sb["home"] / ".ssh")
    _init_repo(sb["repo"])
    proc = _run(sb, "--no-prune")
    assert proc.returncode == 0, proc.stderr + proc.stdout

    drill = _drill(sb["repo"], tmp_path)
    assert drill.returncode == 1
    report = json.loads(drill.stdout)
    assert report["ok"] is False
    assert any("restored .ssh" in e for e in report["errors"])
    assert "Traceback" not in drill.stderr
    assert "Traceback" not in drill.stdout


def test_default_staging_dir_is_not_excluded_by_backups_pattern(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    proc = _run(sb, "--no-prune", include_staging=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
    listing = _restic(sb["repo"], "test-password", "ls", "latest").stdout
    # Regression: the old default staging root was under .hermes/backups/,
    # which --exclude backups matched, silently dropping all staged DBs.
    assert "control-plane-stage" in listing
    assert "db/manager-state.db" in listing
    assert "manifest.json" in listing
    assert not list((sb["home"] / ".hermes/control-plane-stage").glob("control-plane-*"))


def test_extra_path_and_exclude_are_configurable(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    extra = tmp_path / "extra-data"
    extra.mkdir()
    (extra / "notes.txt").write_text("keep me\n")
    (extra / "skip.tmp").write_text("drop me\n")
    proc = _run(
        sb,
        "--no-prune",
        "--extra-path",
        str(extra),
        "--exclude",
        "*.skipme",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert str(extra) in summary["planned_paths"]
    listing = _restic(sb["repo"], "test-password", "ls", "latest").stdout
    assert "extra-data/notes.txt" in listing
    assert "skip.tmp" not in listing


def test_backup_fails_when_restic_backup_has_no_snapshot_summary(tmp_path):
    """No summary id means we cannot prove which snapshot this run created."""
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    _init_repo(sb["replica"])
    real = shutil.which("restic")
    assert real

    shim_dir = tmp_path / "shim-bin"
    shim_dir.mkdir()
    shim = shim_dir / "restic"
    shim.write_text(
        "#!/bin/sh\n"
        'REAL="__REAL__"\n'
        'case "$*" in\n'
        '  *" backup "*)\n'
        '    out=$("$REAL" "$@"); rc=$?\n'
        '    printf "%s\\n" "$out" | grep -v \'"message_type":"summary"\'\n'
        '    exit $rc\n'
        '    ;;\n'
        'esac\n'
        'exec "$REAL" "$@"\n'.replace("__REAL__", real)
    )
    shim.chmod(0o755)

    proc = _run(sb, "--no-prune", "--replica", str(sb["replica"]), path_prefix=shim_dir)
    assert proc.returncode != 0
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert any("no snapshot summary" in e for e in summary["errors"]), summary["errors"]
    assert summary.get("snapshot_id") in (None, "")
    assert summary["replicas"] == {}
    replica = json.loads(
        _restic(sb["replica"], "test-password", "snapshots", "--json").stdout or "[]"
    )
    assert replica == []


def test_staging_root_under_excluded_backups_dir_is_rejected(tmp_path):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    bad_root = sb["home"] / ".hermes/backups/control-plane"

    proc = _run(sb, "--no-prune", staging_root=bad_root)
    assert proc.returncode != 0
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert any("--exclude 'backups'" in e for e in summary["errors"])
    # Nothing was staged or backed up.
    assert not bad_root.exists()
    snaps = json.loads(
        _restic(sb["repo"], "test-password", "snapshots", "--json").stdout or "[]"
    )
    assert snaps == []


def test_excluding_static_fips_key_fails_the_run(tmp_path):
    sb = _sandbox(tmp_path)
    key = sb["fips"] / "fips.key"
    key.write_text("secret-key-material\n")
    key.chmod(0o600)
    _init_repo(sb["repo"])
    _init_repo(sb["replica"])
    proc = _run(sb, "--no-prune", "--replica", str(sb["replica"]), "--exclude", "fips.key")
    assert proc.returncode != 0, proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert any("fips.key" in e for e in summary["errors"])


def test_stage_fips_refuses_source_outside_allowlist(tmp_path):
    mod = _load_module()
    fips = tmp_path / "etc-fips"
    fips.mkdir()
    (fips / "fips.yaml").write_text("node: test\n")
    (fips / "fips.yaml").chmod(0o600)
    (fips / "fips.key").write_text("secret-key\n")
    (fips / "fips.key").chmod(0o600)
    stage = tmp_path / "stage"
    stage.mkdir()

    with pytest.raises(RuntimeError, match="allowlist"):
        mod.stage_fips_via_sudo(
            fips,
            stage / "fips",
            staging_root=stage,
            allowed_sources=(Path("/etc/fips"),),
        )
    assert not (stage / "fips").exists()


def test_stage_fips_refuses_dest_outside_staging_root(tmp_path):
    mod = _load_module()
    fips = tmp_path / "etc-fips"
    fips.mkdir()
    (fips / "fips.yaml").write_text("node: test\n")
    (fips / "fips.yaml").chmod(0o600)
    (fips / "fips.key").write_text("secret-key\n")
    (fips / "fips.key").chmod(0o600)
    stage = tmp_path / "stage"
    stage.mkdir()

    with pytest.raises(RuntimeError, match="outside staging root"):
        mod.stage_fips_via_sudo(
            fips,
            tmp_path / "elsewhere" / "fips",
            staging_root=stage,
            allowed_sources=(fips,),
        )


def test_stage_fips_refuses_symlinked_source(tmp_path):
    mod = _load_module()
    real = tmp_path / "real-fips"
    real.mkdir()
    (real / "fips.yaml").write_text("node: test\n")
    link = tmp_path / "link-fips"
    link.symlink_to(real)
    stage = tmp_path / "stage"
    stage.mkdir()

    with pytest.raises(RuntimeError, match="symlink"):
        mod.stage_fips_via_sudo(
            link,
            stage / "fips",
            staging_root=stage,
            allowed_sources=(link,),
        )


def test_root_only_fips_is_staged_via_sudo(tmp_path, monkeypatch, capsys):
    sb = _sandbox(tmp_path)
    _init_repo(sb["repo"])
    fips = sb["fips"]
    (fips / "fips.key").write_text("secret-key-material\n")
    (fips / "fips.yaml.bak-old").write_text("old backup\n")
    # Make the active files unreadable to the backup user (root-only on node-f).
    (fips / "fips.yaml").chmod(0o000)
    (fips / "fips.key").chmod(0o000)

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    fake_sudo = fake_bin / "sudo"
    fake_sudo.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "-n" ] && shift\n'
        '[ "$1" = "chown" ] && exit 0\n'
        'if [ "$1" = "cp" ]; then\n'
        '  for a in "$@"; do prev="$prev2"; prev2="$a"; done\n'
        '  chmod -R u+r "$prev" 2>/dev/null\n'
        'fi\n'
        'exec "$@"\n'
    )
    fake_sudo.chmod(0o755)

    # The privileged path only accepts /etc/fips; tests point that constant at
    # the sandbox directory and run the module in-process.
    mod = _load_module()
    monkeypatch.setattr(mod, "DEFAULT_FIPS_SOURCES", (str(fips),))
    monkeypatch.delenv("RESTIC_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("RESTIC_FROM_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("RESTIC_PASSWORD", "test-password")
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{fake_bin}:{old_path}"
    try:
        rc = mod.main(
            [
                "--home", str(sb["home"]),
                "--fips-dir", str(sb["fips"]),
                "--staging-root", str(sb["staging"]),
                "--primary", str(sb["repo"]),
                "--log", str(sb["log"]),
                "--no-prune",
                "--json",
            ]
        )
    finally:
        os.environ["PATH"] = old_path
    assert rc == 0, capsys.readouterr().out
    summary = json.loads(capsys.readouterr().out)
    assert summary["ok"] is True
    assert summary["fips"]["staged_via_sudo"] is True
    assert "fips.yaml" in summary["fips"]["files"]
    assert "fips.key" in summary["fips"]["files"]

    listing = _restic(sb["repo"], "test-password", "ls", "latest").stdout
    assert "fips/fips.yaml" in listing
    assert "fips/fips.key" in listing
    assert "fips.yaml.bak-old" not in listing
    # The root-only originals were not handed to restic directly.
    assert "etc-fips/fips.yaml" not in listing

    restore = tmp_path / "restore"
    res = _restic(sb["repo"], "test-password", "restore", "latest", "--target", str(restore))
    assert res.returncode == 0, res.stderr
    restored_key = list(restore.rglob("fips/fips.key"))
    assert len(restored_key) == 1
    assert (restored_key[0].stat().st_mode & 0o777) == 0o600
    manifest = json.loads(list(restore.rglob("manifest.json"))[0].read_text())
    assert manifest["fips"]["staged_via_sudo"] is True
    assert manifest["fips"]["restore_owner"] == "root:root"
    assert manifest["fips"]["restore_mode"] == "0600"
    assert manifest["fips"]["restore_path"] == str(fips)
