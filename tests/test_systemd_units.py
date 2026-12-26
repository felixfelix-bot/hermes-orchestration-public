#!/usr/bin/env python3
"""Lint the managed systemd units for boot-ordering cycles.

`After=default.target` on a unit that is itself pulled in by `default.target`
(or by `timers.target`) creates an ordering cycle. systemd breaks it by
silently deleting one of the jobs — on 2026-11-03 that job was
`lan-share-sidecar.service`, which left T14's router tunnel without a backend.
The cycle is never worth keeping: these timers/oneshots do not need to run
after the default target, and services that do are already ordered by
`basic.target`/`network-online.target`.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYSTEMD = ROOT / "systemd"


def _units() -> list[Path]:
    return [
        p
        for p in sorted(SYSTEMD.rglob("*"))
        if p.is_file() and not p.name.startswith(".")
    ]


def test_no_unit_orders_itself_after_default_target():
    bad: list[str] = []
    for path in _units():
        for lineno, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
            if line.strip() in {"After=default.target", "Before=default.target"}:
                bad.append(f"{path.relative_to(ROOT)}:{lineno}: {line.strip()}")
    assert bad == [], "ordering cycle(s) found:\n" + "\n".join(bad)


def test_lan_share_sidecar_starts_at_boot_without_a_cycle():
    unit = (SYSTEMD / "lan-share-sidecar.service").read_text()
    assert "WantedBy=default.target" in unit
    assert "After=default.target" not in unit
