"""rp5_shadow_health.py must distinguish "could not run" from "ran and failed".

2026-10-09: the watchdog alerted

  rp5-shadow-health: WARN could not append evidence: OSError(5, 'Input/output error')
  rp5-shadow-health: verdict transition FAIL->ERROR (failed criteria: spawn:OSError)

The real condition was NOT local disk trouble and NOT a routing failure: REPO was
hardcoded to /home/fleet/merchant-routing-engine, a symlink onto a dead sshfs
mount of the node node-b. A dead FUSE remote returns EIO on every access, so the
validator could not spawn and evidence could not be appended.

Three defects are pinned here:
  1. REPO was hardcoded to a path that can resolve onto a REMOTE node's disk.
     A local cron must never execute code off another machine.
  2. "Validator could not run" was recorded as the verdict ERROR, so a missing
     remote looked like a broken routing stack and produced a FAIL->ERROR edge.
  3. The raw OSError(5) became the delivered headline.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "state" / "manager" / "scripts" / "rp5_shadow_health.py"


def _load(tmp_path: Path):
    """Import the module fresh with state/evidence redirected into tmp_path."""
    spec = importlib.util.spec_from_file_location("rp5_shadow_health_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    mod.STATE = tmp_path / "state.json"
    mod.EVIDENCE = tmp_path / "evidence" / "rp5_shadow_evidence.jsonl"
    return mod


def _fake_repo(tmp_path: Path, *, exit_code: int = 0, criteria: str = "") -> Path:
    """A local repo tree whose validator we fully control."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "rp5_validate.py").write_text(
        "import sys\nprint(%r)\nsys.exit(%d)\n" % (criteria, exit_code)
    )
    return repo


def _point_at(mod, repo: Path) -> None:
    mod.REPO = repo
    mod.VALIDATOR = repo / "scripts" / "rp5_validate.py"


# ---------------------------------------------------------------- defect 1

def test_default_repo_is_local_and_never_a_remote_mount(tmp_path, monkeypatch):
    """The default tree must be local - not a symlink onto /mnt/<node>."""
    monkeypatch.delenv("RP5_REPO", raising=False)
    mod = _load(tmp_path)
    default = str(mod.DEFAULT_REPO)
    assert "/mnt/" not in default, (
        "DEFAULT_REPO points at a network mount %r; a local cron must not execute "
        "code off another node's disk" % default
    )
    assert default.startswith("/home/"), "unexpected default %r" % default


def test_repo_is_overridable_by_environment(tmp_path, monkeypatch):
    custom = tmp_path / "custom-tree"
    monkeypatch.setenv("RP5_REPO", str(custom))
    mod = _load(tmp_path)
    assert str(mod.REPO) == str(custom)


# ---------------------------------------------------------------- defect 2

def test_unreachable_repo_is_a_skip_not_an_error_verdict(tmp_path, capsys):
    mod = _load(tmp_path)
    _point_at(mod, tmp_path / "does-not-exist")   # stands in for the dead remote

    rc = mod.main()
    out = capsys.readouterr().out

    assert rc == 0
    assert "spawn:OSError" not in out, "an unreachable tree must not read as a spawn crash"
    assert "ERROR" not in out, (
        "'validator could not run' must NOT be recorded as the ERROR verdict - that "
        "is what turned a missing remote into a FAIL->ERROR routing alarm"
    )
    assert "UNAVAILABLE" in out
    assert json.loads(mod.STATE.read_text())["verdict"] == "UNAVAILABLE"


def test_unavailable_reports_once_then_goes_silent(tmp_path, capsys):
    mod = _load(tmp_path)
    _point_at(mod, tmp_path / "gone")

    mod.main()
    first = capsys.readouterr().out
    mod.main()
    second = capsys.readouterr().out

    assert first.strip(), "the first unavailable tick must say something"
    assert second == "", "a persisting unavailable state must not re-alert every tick"


def test_recovery_from_unavailable_alerts_once_then_is_silent(tmp_path, capsys):
    mod = _load(tmp_path)
    _point_at(mod, tmp_path / "gone")
    mod.main()
    capsys.readouterr()

    _point_at(mod, _fake_repo(tmp_path, exit_code=0))
    mod.main()
    recovered = capsys.readouterr().out
    mod.main()
    after = capsys.readouterr().out

    assert recovered.strip(), "recovery must be announced once"
    assert "PASS" in recovered
    assert after == "", "a steady PASS must be silent"


# ---------------------------------------------------------------- defect 3 + no weakening

def test_real_validator_failure_still_alerts(tmp_path, capsys):
    """The fix must not mute genuine failures."""
    mod = _load(tmp_path)
    _point_at(mod, _fake_repo(tmp_path, exit_code=1, criteria="(b) latency FAIL"))

    mod.main()
    out = capsys.readouterr().out

    assert "FAIL" in out
    st = json.loads(mod.STATE.read_text())
    assert st["verdict"] == "FAIL" and st["failed"] == ["b"]


def test_raw_oserror_is_never_the_delivered_headline(tmp_path, capsys):
    mod = _load(tmp_path)
    _point_at(mod, tmp_path / "gone")
    mod.main()
    out = capsys.readouterr().out.strip()
    headline = out.splitlines()[0] if out else ""
    assert "Input/output error" not in headline
    assert "OSError(5" not in headline


def test_evidence_entry_is_marked_skipped_when_unavailable(tmp_path, capsys):
    mod = _load(tmp_path)
    _point_at(mod, tmp_path / "gone")
    mod.main()
    capsys.readouterr()
    lines = [json.loads(l) for l in mod.EVIDENCE.read_text().splitlines() if l.strip()]
    assert lines, "an unavailable tick must still leave a trail"
    assert lines[-1].get("skipped") is True


def test_repo_on_a_network_mount_is_refused_without_touching_it(tmp_path, capsys):
    """The original incident: a symlink onto a stale sshfs mount of another node.

    A stat there does not fail fast, it hangs, so the guard must decide from mount
    metadata alone. This test fails (or hangs) if the guard ever probes the path.
    """
    dead = "/mnt/node-b-lexar/cw-offload/merchant-routing-engine"
    # Read the mount table as TEXT - never stat the dead path, that is the very
    # thing that hangs.
    if "/mnt/node-b-lexar" not in Path("/proc/self/mountinfo").read_text():
        import pytest
        pytest.skip("the dead sshfs mount is no longer present on this host")
    mod = _load(tmp_path)
    mod.REPO = Path(dead)
    mod.VALIDATOR = Path(dead) / "scripts" / "rp5_validate.py"

    rc = mod.main()
    out = capsys.readouterr().out

    assert rc == 0, "the tick must COMPLETE - a hung mount must not stall it"
    assert "UNAVAILABLE" in out
    assert "network mount" in out
    assert "Input/output error" not in out.splitlines()[0]


# ---------------------------------------------------------------- deployability

def test_script_is_installed_by_a_role_not_hand_placed():
    """Guard against the live-only defect this fix also had to correct.

    rp5_shadow_health.py was tracked in the repo but referenced by NO role, so it
    only existed live and nothing would ever converge it. A tracked monitor script
    that no role installs is a latent divergence.
    """
    defaults = (REPO_ROOT / "roles" / "52-monitor-integrity" / "defaults" / "main.yml").read_text()
    assert "rp5_shadow_health.py" in defaults, (
        "rp5_shadow_health.py must be listed in monitor_integrity_repaired_scripts, "
        "otherwise the fix never reaches the host that runs the cron"
    )
