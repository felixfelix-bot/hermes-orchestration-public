#!/usr/bin/env python3
"""configctl client — the only config write path a self-modifier may use.

Plan §4.3: governors *propose*; they never write live config. `configctl`
(``scripts/governance/configctl.py`` in the canonical repo) records the value in
the committed desired state, stamps an adaptive TTL, appends the provenance
ledger and commits the result (or publishes a PR branch for a high-risk value).

Usage from a governor::

    import configctl_client

    res = configctl_client.propose(
        f"profile.{name}", "compression.threshold", round(value, 4),
        actor="compression_growth_governor", reason="growth=12.3",
        expires_hours=168, commit=False,      # batch: one commit per run
    )
    ...
    if configctl_client.pending():
        configctl_client.commit("configctl: growth governor sweep")

Exit codes come straight from configctl: 0 recorded, 2 refused/unmanaged,
4 PR-ready (high risk), 5 no git work tree, 6 secret-shaped value. A governor
treats anything non-zero as "not applied" and logs it; it never falls back to
writing live config itself.

Exit 4 is the one non-zero code that is not a failure: the high-risk value was
deliberately published on a PR branch instead of this branch. `Result.pr_ready`
marks it so a governor's log line matches what actually happened
(`describe()` is the one-liner to log).
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

DEFAULT_REPO = Path.home() / "hermes-orchestration"
DEFAULT_TIMEOUT = float(os.environ.get("CONFIGCTL_CLIENT_TIMEOUT", "60"))

_PENDING = 0


class Result(NamedTuple):
    """Outcome of one configctl invocation."""

    ok: bool
    code: int
    stdout: str
    stderr: str

    def __bool__(self) -> bool:  # `if result:` reads better at the call site
        return self.ok

    @property
    def pr_ready(self) -> bool:
        """Exit 4: published on a PR branch, NOT applied to this branch."""
        return self.code == 4

    @property
    def message(self) -> str:
        return (self.stderr.strip() or self.stdout.strip()).replace("\n", " ")


def describe(res: "Result") -> str:
    """One operator-facing line for a non-ok result.

    Exit 4 must never be logged as "failed": the proposal succeeded, it just
    went to a review branch instead of the current one.
    """
    if res.pr_ready:
        return (f"configctl: PR-READY (high risk, rc=4) — the value is NOT on "
                f"this branch, awaiting review: {res.message}")
    return f"configctl: failed (rc={res.code}): {res.message}"


def configctl_bin() -> Path:
    """The configctl entry point (override with CONFIGCTL_BIN)."""
    explicit = os.environ.get("CONFIGCTL_BIN")
    if explicit:
        return Path(explicit)
    repo = Path(os.environ.get("CONFIGCTL_REPO") or DEFAULT_REPO)
    return repo / "scripts" / "governance" / "configctl.py"


def available() -> bool:
    return configctl_bin().exists()


def pending() -> int:
    """Proposals written by this process that still need one batch commit."""
    return _PENDING


def reset() -> None:
    global _PENDING
    _PENDING = 0


def _run(args: list[str], timeout: float | None = None) -> Result:
    binary = configctl_bin()
    if not binary.exists():
        return Result(False, 127, "", f"configctl not found at {binary} "
                                      "(set CONFIGCTL_BIN)")
    try:
        proc = subprocess.run([sys.executable, str(binary), *args],
                              capture_output=True, text=True,
                              timeout=timeout or DEFAULT_TIMEOUT)
    except subprocess.TimeoutExpired:
        return Result(False, 124, "", f"configctl {' '.join(args)} timed out")
    except OSError as exc:  # interpreter missing, permission denied, ...
        return Result(False, 126, "", f"configctl could not run: {exc}")
    return Result(proc.returncode == 0, proc.returncode, proc.stdout, proc.stderr)


def propose(target: str, key: str, value, *, actor: str, reason: str,
            risk: str | None = None, expires_hours: float | str | None = None,
            commit: bool = True, timeout: float | None = None) -> Result:
    """Record ``target:key = value`` as a proposal.

    ``commit=False`` defers the git commit to a single :func:`commit` call —
    the governors sweep every profile in one run, and one commit per profile
    would flood the canon repo's history.
    """
    global _PENDING
    args = ["propose", "--target", str(target), "--key", str(key),
            "--value", str(value), "--actor", actor, "--reason", reason]
    if risk:
        args += ["--risk", str(risk)]
    if expires_hours is not None:
        args += ["--expires", str(expires_hours)]
    if not commit:
        args += ["--no-commit"]
    res = _run(args, timeout=timeout)
    if res.ok and not commit:
        _PENDING += 1
    return res


def commit(message: str | None = None, *, timeout: float = 120) -> Result:
    """Publish the proposals deferred with ``commit=False`` as ONE commit."""
    global _PENDING
    args = ["commit"]
    if message:
        args += ["--message", message]
    res = _run(args, timeout=timeout)
    if res.ok:
        _PENDING = 0
    return res


def commit_pending(message: str | None = None, **kwargs) -> Result | None:
    """Commit only when something is pending (None when there is nothing to do)."""
    if not _PENDING:
        return None
    return commit(message, **kwargs)
