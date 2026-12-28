"""Inventory guard: a host's cron home must live under its own home_dir.

Found 2026-10-19 on a role-29 converge: node-b declared
``home_dir=/home/fleet`` but ``cron_hermes_home=/home/fleet/.hermes``
(copy-pasted from node-f, whose user is fleet). Role 82 tried to create
``/home/fleet/.hermes/scripts`` as fleet, failed with EACCES, and the
whole converge reported ``failed=1`` (rc=2) even though the router host
converged. This pins the invariant for every host that declares both vars.

The values are plain paths, so a regex per line is enough; the inventory also
carries quoted multi-word ssh args that a naive split would mangle.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INVENTORY = ROOT / "inventory.ini"

HOME_RE = re.compile(r"(?:^|\s)home_dir=(\S+)")
CRON_RE = re.compile(r"(?:^|\s)cron_hermes_home=(\S+)")


def _hosts():
    for line in INVENTORY.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "[")):
            continue
        home = HOME_RE.search(" " + stripped + " ")
        cron = CRON_RE.search(" " + stripped + " ")
        if home and cron:
            yield stripped.split()[0], home.group(1), cron.group(1)


def test_cron_hermes_home_is_under_home_dir():
    checked = 0
    for name, home, cron in _hosts():
        assert cron.startswith(home.rstrip("/") + "/"), (
            f"{name}: cron_hermes_home={cron} is not under home_dir={home}"
        )
        checked += 1
    assert checked >= 2, "inventory parse found no hosts to check"
