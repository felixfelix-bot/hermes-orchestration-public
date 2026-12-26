#!/usr/bin/env python3
"""prune_state_snaps.py — the DAILY_KEEP=0 regression (2026-10-10).

`sorted(per_day)[-DAILY_KEEP:]` with DAILY_KEEP=0 is `sorted(per_day)[0:]` — the
WHOLE list — so "keep no daily snapshot" silently kept every calendar day. The
first test below pins the Python semantics that made the bug invisible to a
single-day fixture; the rest pin the contract on both branches.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import prune_state_snaps as prune  # noqa: E402

DAY = 86400.0


def _snaps(tmp_path: Path, day_offsets: list[int]) -> list[tuple[Path, float]]:
    """One snapshot per day offset, newest first: offset 0 is *today* 12:00 UTC.

    Anchored to noon so the fixture lands in a distinct UTC day no matter what
    time the suite runs (a bare ``now - n*DAY`` can straddle a day boundary and
    would have hidden this very bug behind a single-day fixture).
    """
    noon = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0,
                                              microsecond=0)
    out = []
    for i, off in enumerate(day_offsets):
        ts = (noon - timedelta(days=off)).timestamp()
        p = tmp_path / f"state.db.snap-{1000 + i}"
        p.write_bytes(b"x")
        os.utime(p, (ts, ts))
        out.append((p, ts))
    return out


def test_python_semantics_that_caused_the_bug():
    """The bug's premise, asserted so nobody re-introduces `[-n:]` with n=0."""
    assert sorted(["a", "b"])[-0:] == ["a", "b"] == sorted(["a", "b"])[0:]
    assert sorted(["a", "b"])[:0] == []


def test_daily_keep_zero_keeps_no_daily_snapshot(tmp_path):
    snaps = _snaps(tmp_path, [1, 2, 3])  # three UTC days
    keep = prune.select_keep(snaps, keep_recent=0, daily_keep=0)
    assert keep == set(), "DAILY_KEEP=0 must keep no daily snapshot"


def test_daily_keep_zero_still_honours_keep_recent(tmp_path):
    snaps = _snaps(tmp_path, [1, 2, 3])
    keep = prune.select_keep(snaps, keep_recent=1, daily_keep=0)
    assert keep == {snaps[0][0]}


def test_daily_keep_positive_keeps_newest_per_day(tmp_path):
    snaps = _snaps(tmp_path, [0, 1, 2, 3])
    keep = prune.select_keep(snaps, keep_recent=0, daily_keep=2)
    assert keep == {snaps[0][0], snaps[1][0]}


def test_all_days_is_the_explicit_opt_in(tmp_path):
    snaps = _snaps(tmp_path, [1, 2, 3])
    keep = prune.select_keep(snaps, keep_recent=0, daily_keep=0, all_days=True)
    assert keep == {p for p, _ in snaps}


def test_prune_dir_deletes_the_rest_and_the_sidecars(tmp_path):
    snaps = _snaps(tmp_path, [1, 2, 3])
    for p, _ in snaps[1:]:
        Path(str(p) + "-wal").write_bytes(b"w")
        Path(str(p) + "-shm").write_bytes(b"s")
    removed, freed = prune.prune_dir(tmp_path, keep_recent=1, daily_keep=0)
    assert removed == 2 and freed == 2
    assert [q.name for q, _ in prune.list_snaps(tmp_path)] == [snaps[0][0].name]
    for p, _ in snaps[1:]:
        assert not Path(str(p) + "-wal").exists()
        assert not Path(str(p) + "-shm").exists()


def test_sidecars_are_never_treated_as_snapshots(tmp_path):
    _snaps(tmp_path, [1])
    (tmp_path / "state.db.snap-9999-wal").write_bytes(b"w")
    (tmp_path / "state.db.snap-9999-shm").write_bytes(b"s")
    assert len(prune.list_snaps(tmp_path)) == 1


def test_cli_daily_keep_zero_deletes_everything(tmp_path, capsys):
    _snaps(tmp_path, [1, 2, 3])
    rc = prune.main(["0", "0", str(tmp_path)])
    assert rc == 0
    assert "removed=3" in capsys.readouterr().out
    assert prune.list_snaps(tmp_path) == []


def test_cli_all_days_keeps_every_day(tmp_path):
    _snaps(tmp_path, [1, 2, 3])
    assert prune.main(["0", "0", "--all-days", str(tmp_path)]) == 0
    assert len(prune.list_snaps(tmp_path)) == 3


def test_cli_rejects_bad_usage(tmp_path, capsys):
    assert prune.main(["1"]) == 2
    assert prune.main(["-1", "0", str(tmp_path)]) == 2
    assert prune.main(["1", "-2", str(tmp_path)]) == 2


# --- IaC coverage: the tool must be deployable from the repo -----------------
# Before 2026-10-10 it existed only in the live scripts dirs, so no converge
# could redeploy the fixed copy (and the live ~/.hermes/scripts dir is a deploy
# TARGET, not an authority). Role 23-state-health owns it now.

def test_role_23_installs_the_pruner_from_the_repo():
    import re

    tasks = (ROOT / "roles" / "23-state-health" / "tasks" / "main.yml").read_text()
    assert "prune_state_snaps.py" in tasks, (
        "role 23 must install prune_state_snaps.py from scripts/fleet/"
    )
    # It must be a repo->live copy of the fleet scripts dir, like its siblings.
    block = tasks.split("- name: Install self-heal + component-health scripts")[1]
    block = block.split("- name:")[0]
    assert "{{ repo_dir }}/scripts/fleet/" in block
    assert "prune_state_snaps.py" in block
    assert not re.search(r"src:\s*\S*prune_state_snaps\.py", block), (
        "the file must be installed via the {{ repo_dir }} loop, not a literal src"
    )


if __name__ == "__main__":
    import subprocess
    raise SystemExit(subprocess.call(["python3", "-m", "pytest", "-q", __file__]))
