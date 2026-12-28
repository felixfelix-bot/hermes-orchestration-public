"""Tests for cron_agent_guard.nonconforming + cron_expiry.expired."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cron_agent_guard as g  # noqa: E402
import cron_expiry as e  # noqa: E402


def test_nonconforming_flags_enabled_agent_jobs():
    jobs = [
        {"name": "allowed-agent", "enabled": True, "no_agent": False},
        {"name": "rogue-agent", "enabled": True, "no_agent": False},
        {"name": "fine-script", "enabled": True, "no_agent": True},
        {"name": "disabled-agent", "enabled": False, "no_agent": False},
    ]
    bad = g.nonconforming(jobs, {"allowed-agent"})
    assert bad == ["rogue-agent"], bad


def test_expired_uses_field_and_config_map():
    now = 1_700_000_000.0
    jobs = [
        {"name": "past-field", "enabled": True, "expires_at": "2023-01-01"},
        {"name": "future-field", "enabled": True, "expires_at": "2099-01-01"},
        {"name": "past-map", "enabled": True},
        {"name": "past-disabled", "enabled": False, "expires_at": "2001-01-01"},
    ]
    expiries = {"past-map": "2020-01-01"}
    names = e.expired(jobs, expiries, now)
    assert "past-field" in names and "past-map" in names
    assert "future-field" not in names
    assert "past-disabled" not in names


def test_parse_handles_iso_and_bad():
    assert e._parse("2023-01-01") is not None
    assert e._parse("2023-01-01T00:00:00Z") is not None
    assert e._parse("nonsense") is None
    assert e._parse(None) is None


# PR #179 retro review, advisory F5 (card balloon/t_984a469f): cron_expiry must
# fail closed with a named message like cron_agent_guard, instead of raising an
# uncaught FileNotFoundError. cron_expiry is the FIRST ExecStart= of
# systemd/cron-governance.service, so its exit status decides whether the guard
# line ever runs.
# ---------------------------------------------------------------------------
import json  # noqa: E402
import sys as _sys  # noqa: E402


def test_missing_store_fails_closed_with_a_named_message(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "no-such-home" / "cron" / "jobs.json"
    monkeypatch.setattr(_sys, "argv", ["cron_expiry.py", "--jobs", str(missing)])
    rc = e.main()                      # must not raise (was FileNotFoundError/rc=1)
    err = capsys.readouterr().err
    assert rc == 0, rc
    assert str(missing) in err, err
    assert "no action" in err, err
    assert "store not audited" in err, err


def test_unreadable_store_fails_closed(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "jobs.json"
    bad.write_text("{not json")
    monkeypatch.setattr(_sys, "argv", ["cron_expiry.py", "--jobs", str(bad)])
    rc = e.main()
    err = capsys.readouterr().err
    assert rc == 0, rc
    assert str(bad) in err, err
    assert "store not audited" in err, err


def test_the_pair_fails_closed_the_same_way_on_a_missing_store(tmp_path, monkeypatch, capsys):
    """cron_expiry and cron_agent_guard must agree on the missing-store contract:
    named message on stderr, no action, exit 0 (so the second ExecStart runs)."""
    allow = tmp_path / "allow.json"
    allow.write_text(json.dumps({"allow": []}))
    missing = tmp_path / "nope" / "cron" / "jobs.json"

    monkeypatch.setattr(_sys, "argv",
                        ["cron_expiry.py", "--jobs", str(missing)])
    rc_e = e.main()
    err_e = capsys.readouterr().err

    monkeypatch.setattr(_sys, "argv",
                        ["cron_agent_guard.py", "--allowlist", str(allow),
                         "--jobs", str(missing)])
    rc_g = g.main()
    err_g = capsys.readouterr().err

    assert (rc_e, rc_g) == (0, 0), (rc_e, rc_g)
    for err in (err_e, err_g):
        assert str(missing) in err, err
        assert "not audited" in err, err


def test_apply_backup_failure_changes_nothing(tmp_path, monkeypatch, capsys):
    """--apply must not touch the store if the backup copy fails: the write is
    preceded by the backup, and the failure is named rather than tracebacked."""
    store = tmp_path / "jobs.json"
    store.write_text(json.dumps({"jobs": [
        {"name": "stale-job", "enabled": True, "expires_at": "2020-01-01"}]}))
    before = store.read_text()
    monkeypatch.setattr(_sys, "argv", ["cron_expiry.py", "--apply", "--now", "2030-01-01",
                                       "--jobs", str(store)])

    def boom(*_a, **_k):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(e.shutil, "copy2", boom)
    rc = e.main()
    err = capsys.readouterr().err
    assert rc == 1, rc
    assert "store NOT modified" in err, err
    assert store.read_text() == before, "the store was modified after a failed backup"


# ── t_e2f5577b: the jobs-store default must be the OWNING home's store ──────
# A guard whose default store does not exist on the host silently enforces
# nothing (node-b: profiles/manager/cron/jobs.json absent -> the hard agent
# allowlist audited zero jobs while the deployed timer kept reporting success).
import json  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402


def _run_guard_script(script: str, env_extra: dict) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "HERMES_HOME"}
    env.update(env_extra)
    return subprocess.run([sys.executable, str(HERE / script)], capture_output=True,
                          text=True, env=env, timeout=60)


def _make_home(tmp_path, with_store: bool):
    home = tmp_path / "hermes-home"
    if with_store:
        (home / "cron").mkdir(parents=True)
        (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": []}))
    return home


def test_agent_guard_jobs_default_is_the_owning_home_store(tmp_path):
    """With HERMES_HOME set (gateway/ensure_cron semantics) the default --jobs
    must be <that home>/cron/jobs.json — and must NOT probe any manager
    profile path, which on a default-home host is a store nothing ticks."""
    home = _make_home(tmp_path, with_store=False)
    p = _run_guard_script("cron_agent_guard.py", {"HERMES_HOME": str(home)})
    want = str(home / "cron" / "jobs.json")
    assert want in (p.stdout + p.stderr), (p.stdout, p.stderr)
    assert "profiles/manager" not in (p.stdout + p.stderr)


def test_agent_guard_jobs_default_falls_back_to_real_hermes(tmp_path):
    """No HERMES_HOME (systemd unit without environment): the store is
    <real ~/.hermes>/cron/jobs.json (the [all:vars] default-home host model)."""
    home = tmp_path / "fallback-home"
    (home / ".hermes" / "cron").mkdir(parents=True)
    p = _run_guard_script("cron_agent_guard.py", {"HOME": str(home)})
    want = str(home / ".hermes" / "cron" / "jobs.json")
    assert want in (p.stdout + p.stderr), (p.stdout, p.stderr)


def test_expiry_jobs_default_is_the_owning_home_store(tmp_path):
    home = _make_home(tmp_path, with_store=False)
    p = _run_guard_script("cron_expiry.py", {"HERMES_HOME": str(home)})
    want = str(home / "cron" / "jobs.json")
    assert want in (p.stdout + p.stderr), (p.stdout, p.stderr)
    assert "profiles/manager" not in (p.stdout + p.stderr)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
