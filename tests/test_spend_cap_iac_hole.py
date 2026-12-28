#!/usr/bin/env python3
"""t_a15f452f regression tests: the IaC hole that let SPEND_CAP_METERED survive
out of repo.

Review round 1 of pr/monitor-silent-on-green found the commit subject "deleted
SPEND_CAP_METERED end-to-end" OVERCLAIMS: writers of the token live OUTSIDE
~/hermes-orchestration, because state/fleet/managed_files.json mapped
scripts/engine -> ~/.hermes/bot with recurse:false and had no rule for the
nested proxy drop-in dir. So:

  * ~/.config/systemd/user/zai-proxy.service.d/  — role 29 deploys
    systemd/zai-proxy.service.d/*.conf here, but the top-level `systemd-units`
    rule only covers `systemd/*.service|*.timer`. The surviving
    spend-cap.conf lived on that UNMANAGED path.
  * ~/.hermes/bot/scripts/  — no rule covers the scripts subdir (UNMANAGED).
  * ~/.hermes/bot/config/   — no repo twin in this repo at all.

A repo-only test structurally cannot guard those paths. These tests pin the
three things the card asks for:

  1. the proxy drop-in dir becomes a managed, authority=repo rule that drift
     checking actually enforces;
  2. the out-of-repo paths are DECLARED out of scope (path + reason + owner) so
     the auditor's silence about them is honest rather than accidental, and the
     declaration itself is validated;
  3. a resurrected `Environment=...SPEND_CAP_METERED` writer is caught by the
     repo-wide secret/leak scan, while the live display caps
     (SPEND_CAP_MANAGER/WORKER, genuinely read by zai_proxy.py) and the
     explanatory prose that intentionally names the dead token are NOT flagged.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import managed_manifest as mm  # noqa: E402

MANIFEST = ROOT / "state" / "fleet" / "managed_files.json"
SECRET_SCANNER = ROOT / "scripts" / "security" / "scan_all_repos_for_secrets.sh"

# The two live paths the card names as structurally unguardable from this repo.
OUT_OF_REPO_LIVE_PATHS = (
    "~/.hermes/bot/scripts",
    "~/.hermes/bot/config",
)


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text())


# ── 1. the proxy drop-in dir must be a managed authority=repo rule ──────────


def test_proxy_dropin_dir_is_managed_by_a_repo_authority_rule():
    """role 29 deploys systemd/zai-proxy.service.d/*.conf -> the live drop-in
    dir. That dir held the surviving spend-cap.conf with the dead token, and no
    rule covered it, so drift there was invisible to repo_drift_check.py."""
    man = _manifest()
    entries = {m.repo_path: m for m in mm.expand(man, mm.repo_root())}
    dropin = "systemd/zai-proxy.service.d/spend-cap.conf"
    assert dropin in entries, (
        "the proxy drop-in dir is unmanaged again — the live spend-cap.conf "
        "that kept SPEND_CAP_METERED had no drift rule")
    entry = entries[dropin]
    assert entry.authority == "repo", entry.authority
    assert entry.live_path.endswith(
        "/.config/systemd/user/zai-proxy.service.d/spend-cap.conf"), entry.live_path


def test_every_repo_dropin_is_mapped_to_the_live_dropin_dir():
    """All canonical drop-ins role 29 converges must be covered, not just
    spend-cap: the same hole applies to whichever one drifts next."""
    man = _manifest()
    root = mm.repo_root()
    covered = {m.repo_path for m in mm.expand(man, root)
               if m.repo_path.startswith("systemd/zai-proxy.service.d/")}
    on_disk = {f"systemd/zai-proxy.service.d/{p.name}"
               for p in (root / "systemd" / "zai-proxy.service.d").glob("*.conf")}
    assert on_disk, "no drop-ins in the repo — test is stale"
    assert on_disk <= covered, f"unmanaged drop-ins: {sorted(on_disk - covered)}"


# ── 2. out-of-repo paths declared out of scope, with a reason ───────────────


def test_out_of_repo_paths_are_declared_with_a_reason():
    """A repo-only manifest ties ~/.hermes/bot/config and ~/.hermes/bot/scripts
    to no repo twin (they are tracked by the hermes-bot repo instead). Silence
    about them must be DECLARED, with a reason and an owner, or the guard
    promise is a lie."""
    declared = mm.load_out_of_scope(_manifest())
    assert declared, "no out-of-scope declaration in the manifest"
    paths = {d["path"] for d in declared}
    for want in OUT_OF_REPO_LIVE_PATHS:
        assert os.path.expanduser(want) in paths, f"{want} is not declared out of scope"
    for d in declared:
        assert d.get("reason", "").strip(), f"{d.get('id')}: empty reason"
        assert d.get("owner", "").strip(), f"{d.get('id')}: empty owner"


def test_manifest_validation_rejects_incomplete_out_of_scope_entries():
    man = _manifest()
    bad = json.loads(json.dumps(man))
    bad["out_of_scope"] = list(bad["out_of_scope"]) + [
        {"id": "no-reason", "path": "~/x", "owner": "someone"},
        {"id": "no-path", "reason": "r", "owner": "someone"},
        {"id": "no-owner", "path": "~/w", "reason": "r"},
        {"id": "dup", "path": "~/y", "reason": "r", "owner": "o"},
        {"id": "dup", "path": "~/z", "reason": "r", "owner": "o"},
    ]
    problems = mm.validate(bad)
    assert any("empty reason" in p for p in problems), problems
    assert any("missing path" in p for p in problems), problems
    assert any("empty owner" in p for p in problems), problems
    assert any("duplicate out-of-scope id" in p for p in problems), problems


# ── 3. no repo file re-declares the dead token ─────────────────────────────


def test_no_repo_file_declares_a_spend_cap_metered_environment_line():
    """Repo-side half of fix item 2: the token is dead (no reader,
    _check_global_spend_cap() returns (True, 0.0, inf) unconditionally), so no
    file in THIS repo may declare it as an Environment= directive. Prose and the
    scanner's own pattern that NAME the dead token are intentional remnants and
    stay allowed — the test matches an actual declaration (`[Service]`-style
    `Environment=SPEND_CAP_METERED=...`), not a mention."""
    decl = re.compile(r'^\s*Environment=["\']?SPEND_CAP_METERED=')
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files"],
        capture_output=True, text=True).stdout.splitlines()
    offenders = []
    for path in tracked:
        p = ROOT / path
        if not p.is_file():
            continue
        try:
            text = p.read_text(errors="ignore")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if decl.match(line):
                offenders.append(f"{path}:{i}: {line.strip()}")
    assert not offenders, (
        "an Environment=SPEND_CAP_METERED declaration is back in the repo:\n"
        + "\n".join(offenders))


# ── 4. the secret/leak scan must flag the resurrected token ────────────────


def _scanner_patterns_text() -> str:
    text = SECRET_SCANNER.read_text()
    block = re.search(r"^PATTERNS=\(\n((?:.*\n)*?)\)", text, re.M)
    assert block, "PATTERNS array not found in scan_all_repos_for_secrets.sh"
    return block.group(1)


def _spend_cap_pattern() -> str:
    """Just the SPEND_CAP entry of PATTERNS, so these tests measure the token's
    own pattern and not every other class in the array (a combined match would
    report unrelated hits — e.g. the generic `sk-` rule over ordinary prose)."""
    entries = [ln.strip().strip("'") for ln in _scanner_patterns_text().splitlines()
               if ln.strip() and not ln.strip().startswith("#")]
    spend = [e for e in entries if "SPEND_CAP" in e]
    assert len(spend) == 1, f"expected exactly one SPEND_CAP pattern, got {spend}"
    return spend[0]


def test_secret_scan_flags_a_resurrected_spend_cap_metered_writer():
    """Fix item 3: a resurrected token in any scanned tree (repo working tree or
    the out-of-repo trees the sweep also walks) must be caught by the class
    pass, so the guard promise is real and not just a repo-local test.

    Matched with the SAME engine the scanner uses (grep -E over the PATTERNS
    entry), so the test cannot pass on a pattern that only happens to work under
    Python's re."""
    body = _scanner_patterns_text()
    assert "SPEND_CAP" in body, (
        "the repo-wide secret scan no longer looks for SPEND_CAP writers — a "
        "resurrected Environment=SPEND_CAP_METERED line would go unnoticed")
    combined = _spend_cap_pattern()

    def hits(sample: str) -> bool:
        return subprocess.run(["grep", "-Eq", combined], input=sample,
                              text=True, capture_output=True).returncode == 0

    # a resurrected writer, in the shapes a drop-in or a deploy script emits
    # (systemd quotes a value with double quotes, never single)
    for sample in ("Environment=SPEND_CAP_METERED=25",
                   'Environment="SPEND_CAP_METERED=25"',
                   "         Environment=SPEND_CAP_METERED=25"):
        assert hits(sample), f"pattern misses: {sample!r}"
    # ...but NOT the live display caps (read by zai_proxy.py for /spend): a
    # fleet-wide false positive would make the nightly sweep useless
    for alive in ("Environment=SPEND_CAP_MANAGER=999999",
                  "Environment=SPEND_CAP_WORKER=3"):
        assert not hits(alive), f"false positive on: {alive!r}"
    # ...and NOT the explanatory prose / historical reports that legitimately
    # keep the token's name
    for benign in ("`SPEND_CAP_METERED=25` present but ignored — the metered",
                   "# SPEND_CAP_METERED was deleted 2026-09-08: it was retained",
                   'assert "SPEND_CAP_METERED=" not in role_expected_env()'):
        assert not hits(benign), f"false positive on: {benign!r}"
    # ...and NOT this repo's OWN prose, which names the token's dead directive
    # inline (a JSON note/reason, a docstring, a doc). These live in trees the
    # nightly sweep walks, so a mid-sentence name is a self-inflicted hit — the
    # EXACT false positive this pattern was first merged with (the sweep then
    # reports this repo every night until someone starts ignoring it). Only a
    # line-anchored directive — the shape systemd loads and a deploy heredoc
    # writes — is a writer.
    for prose in (
            'spend-cap.conf survived there carrying a dead '
            'Environment=SPEND_CAP_METERED=25 that no repo-only guard could see',
            'the stale Environment=SPEND_CAP_METERED=25 in it is mirrored '
            'in the hermes-bot repo for correction there',
            '    `Environment=SPEND_CAP_METERED=...`), not a mention.'):
        assert not hits(prose), f"false positive on repo prose: {prose!r}"
    # a real writer at a line start is caught in every shape a drop-in takes
    # (bare, double-quoted value, indented, and CRLF-terminated)
    for writer in ("Environment=SPEND_CAP_METERED=25",
                   'Environment="SPEND_CAP_METERED=25"',
                   "    Environment=SPEND_CAP_METERED=25",
                   "\tEnvironment=SPEND_CAP_METERED=0"):
        assert hits(writer), f"pattern misses real writer: {writer!r}"


def test_this_repos_own_files_do_not_trip_the_spend_cap_scan():
    """The nightly sweep walks THIS repo too (it is a git repo under $HOME), so
    the class pattern must not fire on the repo's own tracked files.

    The first cut of the pattern was `Environment=["]?SPEND_CAP_METERED=`, which
    matched the *prose* that names the dead directive — this repo's
    managed_files.json out-of-scope reasons and the regression test above — and
    the sweep would have reported hermes-orchestration as a SPEND_CAP leak every
    night. An alert nobody can clear is one nobody reads. Anchoring the directive
    to a line start keeps the writer coverage and drops the prose. Tested by
    grepping THIS repo's own tracked files with the SPEND_CAP entry alone."""
    combined = _spend_cap_pattern()
    # `git grep` (tracked files, git's own index) — the same corpus the sweep
    # reads, but fast enough to run on every invocation of this test.
    r = subprocess.run(["git", "-C", str(ROOT), "grep", "-lIE", "--", combined],
                       capture_output=True, text=True)
    offenders = [ln for ln in r.stdout.splitlines() if ln.strip()]
    assert r.returncode in (0, 1), f"grep error rc={r.returncode}: {r.stderr[:200]}"
    assert not offenders, (
        "this repo's own tracked files trip the SPEND_CAP class pass — the "
        "nightly sweep would report it as a leak:\n" + "\n".join(offenders))
