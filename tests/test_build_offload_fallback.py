#!/usr/bin/env python3
"""Behavioral contract: the local fallback of build-offload.sh runs IN the tree.

Discovered live on 2026-10-01 (card t_76804557): with no runner reachable,
`build-offload.sh <src> go vet ./...` fell back to LOCAL execution but exec'd in
the CALLER's cwd, not $SRC — `go vet ./...` ran in $HOME and failed with
"directory prefix . does not contain main module" in 0.5 s. The fallback is the
dispatcher's acceptance-(b) path (PLAN-load-and-dispatch Phase 4): it must be a
working substitute for the runner path, which always cds into the staged tree
(hermes-build-run does `cd $d`). A fallback that runs the command in the wrong
directory is not a fallback — it is a silent red.

This test forces the fallback (BUILD_RUNNER_FORCE that matches no runner ⇒ no SSH,
no rsync) from an unrelated cwd and asserts the command's view of the filesystem
is the source tree.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fleet" / "build-offload.sh"


def _run_fallback(tmp: Path, command: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, BUILD_RUNNER_FORCE="__no_such_runner__")
    return subprocess.run(
        ["bash", str(SCRIPT), str(tmp), "bash", "-c", command],
        cwd="/",  # deliberately unrelated to the tree
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_fallback_runs_in_the_source_tree():
    with tempfile.TemporaryDirectory(prefix="bo-fallback-") as td:
        tmp = Path(td)
        (tmp / "marker.txt").write_text("tree\n")
        proc = _run_fallback(tmp, 'pwd > pwd.out; cat marker.txt > seen.txt; exit 7')
        assert "no free runner" in proc.stderr, proc.stderr
        assert proc.returncode == 7  # the command's own exit code survives
        assert (tmp / "pwd.out").read_text().strip() == str(tmp)
        assert (tmp / "seen.txt").read_text().strip() == "tree"


def test_fallback_is_used_by_dispatcher_line_not_silently_green():
    """The fallback must ANNOUNCE itself on stderr (ADR evidence rule)."""
    with tempfile.TemporaryDirectory(prefix="bo-fallback-") as td:
        tmp = Path(td)
        proc = _run_fallback(tmp, 'exit 0')
        assert proc.returncode == 0
        assert proc.stderr.count("no free runner") == 1


# --------------------------------------------------------------------------- #
# round-1 review: PATH shadowing (B4), leaked stages, discarded return codes
# --------------------------------------------------------------------------- #
def test_runner_path_does_not_shadow_the_pinned_toolchain():
    # B4: `$HOME/.bun/bin` came BEFORE `/usr/local/bin` in REMOTE_PATH, so a
    # hand-installed bun shadowed the pinned one for every dispatched command,
    # while the role's absolute-path probe still read back the pinned binary —
    # the drift was invisible.
    match = re.search(r'^REMOTE_PATH="([^"]*)"\s*$', SCRIPT.read_text(), re.M)
    assert match, "REMOTE_PATH not found in the dispatcher"
    path = match.group(1)
    assert ".bun/bin" not in path, "a hand-installed bun must not shadow the pinned one"
    assert "/usr/local/bin" in path, "the pinned prefix must be on the runner PATH"
    # the pinned prefix must precede the inherited PATH (the last resort)
    assert path.index("/usr/local/bin") < path.index("$PATH")


def test_dispatcher_reaps_the_remote_stage_on_exit():
    # A failed install/build/command must not leave /srv/hermes-build/<label>
    # (node_modules included) behind to fill the runner's disk. The EXIT trap
    # covers how the dispatcher exits; hermes-build-reap covers a SIGKILLed one.
    text = SCRIPT.read_text()
    assert re.search(r"trap\s+cleanup_remote_stage\s+EXIT", text), (
        "no EXIT trap: a failed run leaks the staged tree"
    )
    assert "rm -rf '$RDIR'" in text


def test_frozen_install_is_never_silently_downgraded():
    # A plain `bun install` fallback can rewrite bun.lock; --sync-back then copies
    # it into the caller's worktree (dirty tree -> deploy refusal). Only a tree
    # with no lockfile may use the non-frozen form, and a failed install must fail
    # the offload instead of being ignored.
    text = SCRIPT.read_text()
    assert "bun install --frozen-lockfile" in text
    assert "|| ssh" not in text, "the discarded-rc downgrade fallback is still present"
    block = text[text.index("bun install on runner"):text.index("workspace build on runner")]
    assert "bun.lock" in block, "the lockfile guard is missing"
    plain = block.index('bun install"')
    assert "test -f" in block[:plain], (
        "the non-frozen install must be gated on the tree having no lockfile"
    )


def test_workspace_build_failure_is_not_discarded():
    text = SCRIPT.read_text()
    block = text[text.index("workspace build on runner"):]
    assert re.search(r"if ! ssh .*bun run", block, re.S), "workspace-build rc is discarded"

