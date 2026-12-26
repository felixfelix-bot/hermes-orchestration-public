"""Tests for scripts/sync/state_sync.py.

Run with:  python3 -m pytest tests/test_state_sync.py -v

The tests build a synthetic live tree under tmp_path and point the sync engine
at it via ``live_root``, so nothing touches the real machine. crontab capture is
injected so no real ``crontab -l`` runs.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

# Make the repo root importable so `import state_sync` resolves.
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "sync"))

import state_sync as ss  # noqa: E402
import state_sync_watchdog as ss_watchdog  # noqa: E402


# --------------------------------------------------------------------------- #
# Exclusion filtering
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("name,is_dir,excluded", [
    (".env", False, True),
    (".env.production", False, True),
    ("auth.json", False, True),
    ("state.db", False, True),
    ("state.db-wal", False, True),
    ("gateway.lock", False, True),
    ("gateway.pid", False, True),
    ("models_dev_cache.json", False, True),
    ("secrets.key", False, True),
    ("skills-2026-09-15.tar.gz", False, True),
    ("bundle.tgz", False, True),
    # Board corruption-recovery shards (t_61679837; leak committed in 94ae32d):
    # fnmatch "*.bak" has no suffix semantics and does NOT match "*.bak-shm" /
    # "*.bak-wal". Exact names observed live on the tollgate-module-basic-go,
    # conwrt, auditable-voting and cost-gate-reform boards (2026-09-25).
    ("kanban.db.corrupt.87f6e6db97ac2347.bak-shm", False, True),  # in 94ae32d
    ("kanban.db.corrupt.87f6e6db97ac2347.bak-wal", False, True),  # in 94ae32d
    ("kanban.db.corrupt.26f1f37bd6abb196.bak-shm", False, True),
    ("kanban.db.corrupt.4e35770867d2b1c3.bak-wal", False, True),
    ("kanban.db.corrupt.6b788cd294cc0ae7.bak-shm", False, True),
    ("kanban.db.corrupt.d56476bd8f618003.bak-wal", False, True),
    ("kanban.db.corrupt.93b32bedd5c75f3c.bak-shm", False, True),  # conwrt
    ("kanban.db.corrupt.c2b45f6c93db38fb.bak-wal", False, True),  # auditable-voting
    ("kanban.db.corrupt.4af9f36b74c15000.bak-shm", False, True),  # cost-gate-reform
    ("kanban.db.corrupt.348c006eb977811a.bak", False, True),      # *.bak (covered)
    ("kanban.db.corrupt.5700daa833e3dc31.bak", False, True),
    # generic backup shard twins (any tool, any board) must not mirror either
    ("board.bak-shm", False, True),
    ("board.bak-wal", False, True),
    # the *.corrupt.* class future-proofs other recovery-artifact extensions
    ("kanban.db.corrupt.deadbeefdeadbeef.bak-journal", False, True),
    # non-secrets pass through
    ("zai_proxy.py", False, False),
    ("SOUL.md", False, False),
    ("profile.yaml", False, False),
    ("weekly-summary.md", False, False),
    # hyphenated 'corrupt' names are docs, not the *.corrupt.* artifact class
    ("corruption-report.md", False, False),
    # directories
    ("sessions", True, True),
    ("cache", True, True),
    (".curator_backups", True, True),
    (".hub", True, True),
    (".git", True, True),
    ("node_modules", True, True),
    ("__pycache__", True, True),
    ("attachments", True, True),
    ("memories", True, False),
    ("engine", True, False),
])
def test_is_excluded(name, is_dir, excluded):
    assert ss.StateSync.is_excluded(name, is_dir=is_dir) is excluded


# --------------------------------------------------------------------------- #
# Secret scanner (false positives must not abort the mirror)
# --------------------------------------------------------------------------- #
def test_scan_ignores_prose_sk_words():
    # ``sk-accounting`` / ``sk-management`` are English prose, not keys.
    assert ss.scan_text_for_secrets("cost sk-accounting and sk-management") == []


def test_scan_flags_long_sk_key():
    key = "sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2"
    hits = ss.scan_text_for_secrets(f"token={key}")
    assert any("sk-[A-Za-z0-9]{20,}" == pat for pat, _ in hits)


def test_scan_ignores_placeholder_run():
    # A run of one character is a template, never a real key.
    assert ss.scan_text_for_secrets("api sk-" + "x" * 20) == []


# Built from parts so this test file never carries a contiguous PEM header
# literal (which the commit-time hook scans for).
_PEM_HEAD = "-----BEGIN OPENSSH "
_PEM_TAIL = "PRIVATE KEY-----"


def test_scan_ignores_escaped_pem_in_docs():
    doc = "``" + _PEM_HEAD + _PEM_TAIL + r"\nb3Bl...`` corrupts the PEM"
    assert ss.scan_text_for_secrets(doc) == []


def test_scan_flags_real_pem_block():
    body = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtcn"
    end_head = _PEM_HEAD.replace("BEGIN ", "END ")
    block = _PEM_HEAD + _PEM_TAIL + "\n" + body + "\n" + end_head + _PEM_TAIL
    hits = ss.scan_text_for_secrets(block)
    assert any("PRIVATE KEY" in pat for pat, _ in hits)


# --------------------------------------------------------------------------- #
# YAML config sanitizer
# --------------------------------------------------------------------------- #
def test_sanitize_yaml_masks_secret_values():
    text = (
        "model:\n"
        "  default: gpt-4o\n"
        "  api_key: sk-LIVE-SECRET-123\n"
        "dashboard:\n"
        "  password_hash: $2b$10$abcdef\n"
        "  password: hunter2\n"
        "  secret: ssshhh\n"
        "  basic_auth:\n"
        "    access_token_env: BITWARDEN_TOKEN\n"
    )
    out = ss.sanitize_yaml_config(text)
    assert "sk-LIVE-SECRET-123" not in out
    assert "hunter2" not in out
    assert "ssshhh" not in out
    assert "$2b$10$abcdef" not in out
    assert "BITWARDEN_TOKEN" not in out
    assert "{{SECRET:api_key}}" in out
    assert "{{SECRET:password}}" in out
    assert "{{SECRET:secret}}" in out
    assert "{{SECRET:password_hash}}" in out
    assert "{{SECRET:access_token_env}}" in out
    # non-secret value preserved
    assert "default: gpt-4o" in out


def test_sanitize_yaml_drops_env_and_url_secret_lines():
    text = (
        "API_KEY=plaintext-key\n"
        "BOT_TOKEN=tok-123\n"
        "base_url: https://api.example.com/v1?key=topsecret\n"
        "base_url: https://api.openai.com/v1\n"
        "callback: https://app.example.com/cb?token=leaked\n"
    )
    out = ss.sanitize_yaml_config(text)
    assert "plaintext-key" not in out
    assert "tok-123" not in out
    assert "topsecret" not in out
    assert "leaked" not in out
    # plain url without secret query param survives
    assert "https://api.openai.com/v1" in out
    # the assignment lines are gone entirely
    assert "API_KEY=" not in out
    assert "BOT_TOKEN=" not in out


def test_sanitize_yaml_preserves_nonsecret_keyish_keys():
    """Keys that merely contain 'key'/'id' but aren't secrets must survive."""
    text = (
        "voice:\n"
        "  record_key: F6\n"
        "browser:\n"
        "  camofox:\n"
        "    session_key: abc\n"
        "oauth:\n"
        "  client_id: public-id\n"
        "tts:\n"
        "  voice_id: v1\n"
        "  model_id: m1\n"
    )
    out = ss.sanitize_yaml_config(text)
    assert "record_key: F6" in out
    assert "session_key: abc" in out
    assert "client_id: public-id" in out
    assert "voice_id: v1" in out
    assert "model_id: m1" in out
    assert "{{SECRET" not in out  # nothing should have been masked


def test_sanitize_yaml_preserves_boolean_flags_under_secret_keys():
    """A bare boolean/null/number under a secret-named key is a config flag,
    not a secret, and must be preserved verbatim (regression: the live config
    has ``show_token_analytics: false`` and ``redact_secrets: true``)."""
    text = (
        "dashboard:\n"
        "  show_token_analytics: false\n"
        "security:\n"
        "  redact_secrets: true\n"
        "  retry_count: 3\n"
        "auxiliary:\n"
        "  api_key: \"sk-real-secret\"\n"   # real secret -> masked
        "  enabled: true\n"                # bool -> preserved
    )
    out = ss.sanitize_yaml_config(text)
    assert "show_token_analytics: false" in out
    assert "redact_secrets: true" in out
    assert "retry_count: 3" in out
    assert "enabled: true" in out
    assert "sk-real-secret" not in out
    assert "{{SECRET:api_key}}" in out


# --------------------------------------------------------------------------- #
# JSON sanitizer
# --------------------------------------------------------------------------- #
def test_sanitize_json_nested():
    data = {
        "jobs": [
            {"name": "watch", "token": "tok-xyz", "model": "gpt-4o"},
            {"name": "report", "api_key": "sk-abc",
             "config": {"client_secret": "cs-1", "keep": "me"}},
        ],
        "base_url": "https://api.example.com/v1",
        "endpoint": "https://api.example.com/v1?api_key=leaked",
    }
    out = ss.sanitize_json_text(json.dumps(data))
    parsed = json.loads(out)
    assert parsed["jobs"][0]["token"] == "{{SECRET:token}}"
    assert parsed["jobs"][0]["model"] == "gpt-4o"        # non-secret preserved
    masked_placeholder = "{{SECRET:" + "api_key}}"
    assert parsed["jobs"][1]["api_key"] == masked_placeholder
    assert parsed["jobs"][1]["config"]["client_secret"] == "{{SECRET:client_secret}}"
    assert parsed["jobs"][1]["config"]["keep"] == "me"
    assert parsed["base_url"] == "https://api.example.com/v1"
    # value with an embedded URL secret is masked (key itself is not secret-named)
    assert parsed["endpoint"] == "{{SECRET:url}}"


# --------------------------------------------------------------------------- #
# Fixture: synthetic live tree
# --------------------------------------------------------------------------- #
def _build_live(root: Path) -> Path:
    """Create a realistic live tree under ``root`` (the live_root)."""
    bot = root / ".hermes" / "bot"
    bot.mkdir(parents=True)
    (bot / "model_selector.py").write_text("# model routing\n")
    (bot / "nightly_llms_sweep.sh").write_text("#!/bin/bash\necho sweep\n")
    # excluded files that must NEVER be copied
    (bot / ".env").write_text("API_KEY=should-not-leak\n")
    (bot / "state.db").write_text("binary-ish")

    op = root / "scripts"
    op.mkdir(parents=True)
    (op / "flake_detection.py").write_text("# flake detector\n")
    (op / "ensure-worktree.sh").write_text("#!/bin/bash\n")

    mgr = root / ".hermes" / "profiles" / "manager"
    mgr.mkdir(parents=True)
    (mgr / "SOUL.md").write_text("# Manager SOUL\n")
    (mgr / "profile.yaml").write_text("name: manager\n")
    (mgr / "config.yaml").write_text(
        "model:\n  api_key: sk-LIVE-SECRET\n  default: glm-5\n")
    (mgr / "cron").mkdir()
    (mgr / "cron" / "jobs.json").write_text(json.dumps(
        {"jobs": [{"name": "x", "token": "tok-live"}]}))
    # t_e2f5577b: the DEFAULT home's cron store — the one the gateway ticks on
    # every host whose cron_hermes_home is ~/.hermes (all but node-a). It
    # used to be unsynced: the store that actually runs on this host class
    # existed in no repo snapshot.
    default_cron = root / ".hermes" / "cron"
    default_cron.mkdir(parents=True)
    default_cron.joinpath("jobs.json").write_text(json.dumps(
        {"jobs": [{"name": "fleet-tick", "token": "tok-live"}]}))
    sk = mgr / "skills"
    sk.mkdir()
    (sk / "demo").mkdir()
    (sk / "demo" / "SKILL.md").write_text("# demo\n")
    # large private dirs that must never be mirrored into the repo
    (sk / ".curator_backups" / "2026-09-01").mkdir(parents=True)
    (sk / ".curator_backups" / "2026-09-01" / "skills.tar.gz").write_text("blob")
    (sk / ".hub" / "index-cache").mkdir(parents=True)
    (sk / ".hub" / "index-cache" / "hermes-index.json").write_text("{}")
    mem = mgr / "memories"
    mem.mkdir()
    (mem / "MEMORY.md").write_text("# memory\n")
    (mem / "USER.md").write_text("# user\n")
    (mem / "projects.md").write_text("# projects\n")
    # excluded inside memories
    (mem / "MEMORY.md.lock").write_text("lock")
    (mem / "sessions").mkdir()
    (mem / "sessions" / "transcript.json").write_text("{}")
    (mem / "cache").mkdir()
    (mem / "cache" / "resp.json").write_text("{}")

    wb = root / ".hermes" / "profiles" / "worker-base"
    wb.mkdir(parents=True)
    (wb / "SOUL.md").write_text("# Worker SOUL\n")
    (wb / "profile.yaml").write_text("name: worker-base\n")

    reports = root / "reports"
    reports.mkdir()
    (reports / "weekly-summary-2026-06-27.md").write_text("# week\n")

    sysd = root / ".config" / "systemd" / "user"
    sysd.mkdir(parents=True)
    (sysd / "hermes-gateway.service").write_text("[Unit]\nDescription=gw\n")
    (sysd / "unrelated.service").write_text("[Unit]\n")  # pattern excludes this
    # The router unit is NOT hermes-* named: it must be mirrored explicitly.
    (sysd / "zai-proxy.service").write_text("[Unit]\nDescription=proxy\n")
    (sysd / "zai-proxy-shared.service").write_text("[Unit]\nDescription=shared\n")
    # The proxy's env gates live in drop-ins, not the unit.
    dropins = sysd / "zai-proxy.service.d"
    dropins.mkdir()
    (dropins / "spend-cap.conf").write_text(
        "[Service]\nEnvironment=SPEND_CAP_MANAGER=999999\n")
    (dropins / "resilience.conf").write_text(
        "[Unit]\nStartLimitIntervalSec=0\n")
    (dropins / "notes.txt").write_text("not a drop-in\n")  # only *.conf mirrored
    (dropins / "spend-cap.conf.bak").write_text("stale\n")  # not *.conf either

    # Kanban board carrying runtime corruption-recovery artifacts (t_61679837):
    # the live tollgate board accumulated 51 kanban.db.corrupt.* files from a
    # 00:13-05:00 recovery loop; the .bak-shm/.bak-wal twins leaked into the
    # mirror because fnmatch "*.bak" does not match them.
    kb = root / ".hermes" / "kanban" / "boards" / "tollgate-module-basic-go"
    kb.mkdir(parents=True)
    (kb / "board.json").write_text('{"slug": "tollgate-module-basic-go"}\n')
    (kb / "kanban.db").write_text("sqlite-pages")
    (kb / "kanban.db.corrupt.87f6e6db97ac2347.bak").write_text("page")
    (kb / "kanban.db.corrupt.87f6e6db97ac2347.bak-shm").write_text("shm-page")
    (kb / "kanban.db.corrupt.87f6e6db97ac2347.bak-wal").write_text("wal-page")
    (kb / "kanban.db.corrupt.26f1f37bd6abb196.bak-shm").write_text("shm-page")
    (kb / "kanban.db.corrupt.26f1f37bd6abb196.bak-wal").write_text("wal-page")

    return root


def _make_engine(live_root: Path, repo_root: Path, crontab_file: Path,
                 drop_command: bool = False) -> ss.StateSync:
    mappings = ss.default_mappings()
    if drop_command:
        # Restore structure tests drop the command mapping so the REAL crontab
        # binary is never invoked (crontab install is exercised separately with
        # a fake binary below).
        mappings = [m for m in mappings if m["kind"] != "command"]
    return ss.StateSync(
        repo_root=repo_root,
        live_root=live_root,
        crontab_cmd=["cat", str(crontab_file)],
        mappings=mappings,
    )


def _mappings_no_crontab() -> list[dict]:
    return [m for m in ss.default_mappings() if m["kind"] != "command"]


@pytest.fixture()
def env(tmp_path):
    live = _build_live(tmp_path / "live")
    repo = tmp_path / "repo"
    repo.mkdir()
    crontab_file = tmp_path / "crontab.txt"
    crontab_file.write_text("*/10 * * * * echo hi\n")
    engine = _make_engine(live, repo, crontab_file)
    return engine, live, repo, crontab_file


# --------------------------------------------------------------------------- #
# Sync behaviour
# --------------------------------------------------------------------------- #
def test_sync_copies_expected_files(env):
    engine, live, repo, _ = env
    actions = engine.plan(dry_run=False)

    assert (repo / "scripts/engine/model_selector.py").exists()
    assert (repo / "scripts/engine/nightly_llms_sweep.sh").exists()
    assert (repo / "scripts/operator/flake_detection.py").exists()
    assert (repo / "scripts/operator/ensure-worktree.sh").exists()
    assert (repo / "state/manager/SOUL.md").exists()
    assert (repo / "state/manager/profile.yaml").exists()
    assert (repo / "state/manager/memories/MEMORY.md").exists()
    assert (repo / "state/manager/memories/USER.md").exists()
    assert (repo / "state/manager/memories/projects.md").exists()
    assert (repo / "state/manager/cron/jobs.json").exists()
    assert (repo / "state/hermes/cron/jobs.json").exists()
    assert (repo / "state/manager/config.sanitized.yaml").exists()
    assert (repo / "state/worker-base/SOUL.md").exists()
    assert (repo / "state/worker-base/profile.yaml").exists()
    assert (repo / "state/reports/weekly-summary-2026-06-27.md").exists()
    assert (repo / "state/crontab.txt").read_text() == "*/10 * * * * echo hi\n"
    assert (repo / "state/systemd/hermes-gateway.service").exists()
    # zai-proxy.service is the ROUTER unit; hermes-*.service alone dropped it.
    assert (repo / "state/systemd/zai-proxy.service").exists()
    assert (repo / "state/systemd/zai-proxy-shared.service").exists()
    # the proxy's env gates are drop-ins; an unmirrored drop-in is config that
    # exists on exactly one machine.
    assert (repo / "state/systemd/zai-proxy.service.d/spend-cap.conf").exists()
    assert (repo / "state/systemd/zai-proxy.service.d/resilience.conf").exists()
    assert (repo / "state/systemd/zai-proxy.service.d/spend-cap.conf").read_text() == (
        "[Service]\nEnvironment=SPEND_CAP_MANAGER=999999\n")
    # only *.conf drop-ins are core config: no backups, no stray notes
    assert not (repo / "state/systemd/zai-proxy.service.d/notes.txt").exists()
    assert not (repo / "state/systemd/zai-proxy.service.d/spend-cap.conf.bak").exists()
    # pattern hermes-*.service excludes the unrelated unit
    assert not (repo / "state/systemd/unrelated.service").exists()

    # at least one add happened
    assert any(a["action"] == "add" for a in actions)


def test_sync_respects_excludes(env):
    engine, live, repo, _ = env
    engine.plan(dry_run=False)
    # .env, *.db, *.lock never land in the repo
    assert not (repo / "scripts/engine/.env").exists()
    assert not (repo / "scripts/engine/state.db").exists()
    assert not (repo / "state/manager/memories/MEMORY.md.lock").exists()
    # sessions/ and cache/ directories never mirrored
    assert not (repo / "state/manager/memories/sessions").exists()
    assert not (repo / "state/manager/memories/cache").exists()
    # skills backups + hub cache never mirrored; real skill content is
    assert not (repo / "state/manager/skills/.curator_backups").exists()
    assert not (repo / "state/manager/skills/.hub").exists()
    assert (repo / "state/manager/skills/demo/SKILL.md").exists()


def test_sync_excludes_kanban_corruption_shards(env):
    """t_61679837: board corruption-recovery shards must never be mirrored.

    The tollgate board's recovery loop produced kanban.db.corrupt.<hash>.bak /
    .bak-shm / .bak-wal files; the -shm/-wal twins leaked into the mirror and
    were committed (94ae32d) because fnmatch "*.bak" has no suffix semantics.
    Pinned with the exact shard names observed live on 2026-09-25.
    """
    engine, live, repo, _ = env
    board = live / ".hermes" / "kanban" / "boards" / "tollgate-module-basic-go"
    mboard = repo / "state/kanban/boards/tollgate-module-basic-go"

    # the per-file copy gate reports skip-excluded for every shard name
    for shard in sorted(board.glob("kanban.db.corrupt.*")):
        act = engine._copy(shard, mboard / shard.name)
        assert act["action"] == "skip-excluded", shard.name

    # the tree walk prunes them: no plan action mentions them, dry or real
    for actions in (engine.plan(dry_run=True), engine.plan(dry_run=False)):
        leaking = [a for a in actions
                   if "kanban.db.corrupt" in (str(a.get("src", "")) + a.get("dst", ""))]
        assert leaking == []

    # the mirrored board keeps only its reproducible state
    assert (mboard / "board.json").exists()
    assert list(mboard.glob("kanban.db*")) == []


def test_sync_engine_only_missing(env):
    """Pre-existing repo-tracked engine scripts are not clobbered."""
    engine, live, repo, _ = env
    # pre-create a repo engine script that also exists in live bot/
    pre = repo / "scripts/engine/model_selector.py"
    pre.parent.mkdir(parents=True)
    pre.write_text("# REPO VERSION — do not overwrite\n")
    engine.plan(dry_run=False)
    # unchanged: not clobbered with the live version
    assert pre.read_text() == "# REPO VERSION — do not overwrite\n"
    # but the brand-new live script IS added
    assert (repo / "scripts/engine/nightly_llms_sweep.sh").exists()


def test_sync_skips_deleted_duplicates(env):
    """A manifest deleted_duplicates path is never re-created by the mirror."""
    engine, live, repo, _ = env
    rel = "scripts/engine/model_selector.py"
    engine.deleted_paths = {rel}
    engine.plan(dry_run=False)
    assert not (repo / rel).exists()
    # undeclared engine scripts still mirror normally
    assert (repo / "scripts/engine/nightly_llms_sweep.sh").exists()


def test_deleted_duplicates_loaded_from_manifest(tmp_path):
    """The default set comes from state/fleet/managed_files.json when present."""
    repo = tmp_path / "repo"
    (repo / "state" / "fleet").mkdir(parents=True)
    (repo / "state" / "fleet" / "managed_files.json").write_text(json.dumps({
        "deleted_duplicates": {"paths": ["scripts/engine/gone.py"]}}))
    engine = ss.StateSync(repo_root=repo, mappings=[])
    assert engine.deleted_paths == {"scripts/engine/gone.py"}


def test_sync_idempotent(env):
    engine, live, repo, _ = env
    first = engine.plan(dry_run=False)
    second = engine.plan(dry_run=False)
    assert any(a["action"] == "add" for a in first)
    # second run: zero add/update actions (all "unchanged")
    assert not [a for a in second if a["action"] in ("add", "update")]


def test_dry_run_writes_nothing(env):
    engine, live, repo, _ = env
    engine.plan(dry_run=True)
    # repo dir stays empty
    assert not any(repo.rglob("*"))


def test_sync_sanitizes_config_and_cron(env):
    engine, live, repo, _ = env
    engine.plan(dry_run=False)
    cfg = (repo / "state/manager/config.sanitized.yaml").read_text()
    assert "sk-LIVE-SECRET" not in cfg
    assert "{{SECRET:api_key}}" in cfg
    assert "default: glm-5" in cfg  # non-secret preserved
    jobs = (repo / "state/manager/cron/jobs.json").read_text()
    assert "tok-live" not in jobs
    assert "{{SECRET:token}}" in jobs
    dj = (repo / "state/hermes/cron/jobs.json").read_text()
    assert "fleet-tick" in dj
    assert "tok-live" not in dj
    assert "{{SECRET:token}}" in dj


def test_sync_no_secret_values_anywhere(env):
    """Acceptance proxy: none of the synced files contain a known live secret."""
    engine, live, repo, _ = env
    engine.plan(dry_run=False)
    leaks = []
    for f in repo.rglob("*"):
        if f.is_file():
            txt = f.read_text(errors="ignore")
            for needle in ("should-not-leak", "sk-LIVE-SECRET", "tok-live",
                           "binary-ish", "lock"):
                if needle in txt:
                    leaks.append((str(f), needle))
    assert leaks == []


def test_command_kind_label_matches_dry_run(env):
    """Regression: the command (crontab) mapping must label its action the same
    in --dry-run as in a real run, and flip to 'unchanged' once synced.

    Previously dst.exists() was evaluated *after* writing, so a freshly-written
    crontab was mislabeled 'update' in a real run while dry-run (no write) said
    'add' -- they disagreed by one row.
    """
    engine, live, repo, _ = env
    dry = [a for a in engine.plan(dry_run=True) if a["dst"] == "state/crontab.txt"][0]
    real = [a for a in engine.plan(dry_run=False) if a["dst"] == "state/crontab.txt"][0]
    assert dry["action"] == "add"
    assert real["action"] == "add"           # dry-run prediction == actual
    again = [a for a in engine.plan(dry_run=False) if a["dst"] == "state/crontab.txt"][0]
    assert again["action"] == "unchanged"    # idempotent


# --------------------------------------------------------------------------- #
# Restore behaviour
# --------------------------------------------------------------------------- #
def test_restore_creates_structure(tmp_path):
    """Restore from a populated repo into a fresh live sandbox."""
    live_src = _build_live(tmp_path / "live_src")
    repo = tmp_path / "repo"
    repo.mkdir()
    crontab_file = tmp_path / "c.txt"
    crontab_file.write_text("*/30 * * * * restored\n")

    # populate the repo by syncing from live_src first
    eng = _make_engine(live_src, repo, crontab_file)
    eng.plan(dry_run=False)

    # now restore into a brand-new empty sandbox
    fresh = tmp_path / "live_fresh"
    fresh.mkdir()
    restore_engine = ss.StateSync(
        repo_root=repo, live_root=fresh,
        crontab_cmd=["cat", str(crontab_file)],
        mappings=_mappings_no_crontab())
    restore_engine.run_restore()

    assert (fresh / ".hermes/bot/model_selector.py").exists()
    assert (fresh / ".hermes/bot/nightly_llms_sweep.sh").exists()
    assert (fresh / "scripts/flake_detection.py").exists()
    assert (fresh / ".hermes/profiles/manager/SOUL.md").exists()
    assert (fresh / ".hermes/profiles/manager/profile.yaml").exists()
    assert (fresh / ".hermes/profiles/manager/memories/MEMORY.md").exists()
    # Cron stores are BACKUP ONLY (one_way): restoring them repo->live would
    # revert runtime fields (deliver/enabled/next_run_at), so a rebuild must NOT
    # recreate them. They stay in the repo as a backup snapshot.
    assert not (fresh / ".hermes/profiles/manager/cron/jobs.json").exists()
    assert not (fresh / ".hermes/cron/jobs.json").exists()
    assert (fresh / ".hermes/profiles/worker-base/SOUL.md").exists()
    assert (fresh / "reports/weekly-summary-2026-06-27.md").exists()
    assert (fresh / ".config/systemd/user/hermes-gateway.service").exists()
    # the router unit + its env-gate drop-ins must survive a rebuild
    assert (fresh / ".config/systemd/user/zai-proxy.service").exists()
    assert (fresh / ".config/systemd/user/zai-proxy.service.d/spend-cap.conf").exists()


def test_restore_skips_one_way_sanitized_config(tmp_path):
    """config.sanitized.yaml must NOT be restored onto the live config.yaml
    (it has no secrets and would wipe live credentials)."""
    live_src = _build_live(tmp_path / "live_src")
    repo = tmp_path / "repo"
    repo.mkdir()
    cf = tmp_path / "c.txt"
    cf.write_text("x\n")
    eng = _make_engine(live_src, repo, cf)
    eng.plan(dry_run=False)

    fresh = tmp_path / "live_fresh"
    fresh.mkdir()
    re_eng = ss.StateSync(repo_root=repo, live_root=fresh,
                          crontab_cmd=["cat", str(cf)],
                          mappings=_mappings_no_crontab())
    re_eng.run_restore()

    # live config.yaml should not exist (sanitized config is one-way)
    assert not (fresh / ".hermes/profiles/manager/config.yaml").exists()
    assert not (fresh / ".hermes/profiles/manager/config.sanitized.yaml").exists()


# --------------------------------------------------------------------------- #
# Crontab restore (safe: fake crontab binary via PATH override)
# --------------------------------------------------------------------------- #
def test_restore_installs_crontab(tmp_path, monkeypatch):
    """The command mapping's restore path installs the repo crontab snapshot via
    the ``crontab`` binary. Verified with a fake binary so the real user crontab
    is never touched."""
    live = _build_live(tmp_path / "live")
    repo = tmp_path / "repo"
    repo.mkdir()
    cf = tmp_path / "c.txt"
    cf.write_text("*/30 * * * * restored-job\n")
    eng = _make_engine(live, repo, cf)
    eng.plan(dry_run=False)  # populate state/crontab.txt

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    marker = tmp_path / "installed.txt"
    fake_crontab = fake_bin / "crontab"
    fake_crontab.write_text(f"#!/bin/sh\ncp \"$1\" {marker}\n")
    fake_crontab.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

    fresh = tmp_path / "live_fresh"
    fresh.mkdir()
    re_eng = ss.StateSync(repo_root=repo, live_root=fresh,
                          crontab_cmd=["cat", str(cf)])
    re_eng.run_restore()

    assert marker.exists()
    assert marker.read_text() == "*/30 * * * * restored-job\n"


# --------------------------------------------------------------------------- #
# Git commit
# --------------------------------------------------------------------------- #
def _init_git(repo: Path):
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"],
                   check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "tester"],
                   check=True)


# --------------------------------------------------------------------------- #
# Reconcile decision (pure function)
# --------------------------------------------------------------------------- #
def test_reconcile_decision_up_to_date():
    assert ss.reconcile_decision("abc", "abc", "abc") == "up-to-date"


def test_reconcile_decision_fast_forward():
    # remote is the merge base -> local is ahead, plain push works
    assert ss.reconcile_decision("local", "base", "base") == "fast-forward"


def test_reconcile_decision_remote_ahead():
    # local is the merge base -> remote is ahead, pull --ff-only then push
    assert ss.reconcile_decision("base", "remote", "base") == "remote-ahead"


def test_reconcile_decision_diverged():
    # neither side is the merge base -> both have unique commits
    assert ss.reconcile_decision("local", "remote", "base") == "diverged"


# --------------------------------------------------------------------------- #
# Publish: diverged remote reconcile + loud failure
# --------------------------------------------------------------------------- #
def _make_remote_bare(tmp_path: Path, name: str) -> Path:
    """Create a bare remote repo with one commit on master."""
    remote = tmp_path / name
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    return remote


def _seed_remote(remote: Path, tmp_path: Path, filename: str, content: str):
    """Clone the bare remote, add a commit, push it back."""
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "t@t"],
                   check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "tester"],
                   check=True)
    (seed / filename).write_text(content)
    subprocess.run(["git", "-C", str(seed), "add", filename], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-qm", f"seed {filename}"],
                   check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "master"],
                   check=True)


def test_publish_reconciles_diverged_remote(tmp_path):
    """Two clones, one commit each on a shared remote -> publish merges both,
    no commits lost, and the remote ends up with both."""
    remote = _make_remote_bare(tmp_path, "remote.git")
    _seed_remote(remote, tmp_path, "base.txt", "base\n")

    # Clone A: local state-sync repo, gets one commit.
    repo_a = tmp_path / "repo_a"
    subprocess.run(["git", "clone", "-q", str(remote), str(repo_a)], check=True)
    subprocess.run(["git", "-C", str(repo_a), "config", "user.email", "t@t"],
                   check=True)
    subprocess.run(["git", "-C", str(repo_a), "config", "user.name", "tester"],
                   check=True)
    (repo_a / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(repo_a), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo_a), "commit", "-qm", "local A"],
                   check=True)

    # Clone B: diverges the remote with its own commit.
    repo_b = tmp_path / "repo_b"
    subprocess.run(["git", "clone", "-q", str(remote), str(repo_b)], check=True)
    subprocess.run(["git", "-C", str(repo_b), "config", "user.email", "t@t"],
                   check=True)
    subprocess.run(["git", "-C", str(repo_b), "config", "user.name", "tester"],
                   check=True)
    (repo_b / "b.txt").write_text("b\n")
    subprocess.run(["git", "-C", str(repo_b), "add", "b.txt"], check=True)
    subprocess.run(["git", "-C", str(repo_b), "commit", "-qm", "remote B"],
                   check=True)
    subprocess.run(["git", "-C", str(repo_b), "push", "-q", "origin", "master"],
                   check=True)

    # Now repo_a is diverged from origin/master. Publish from repo_a.
    engine = ss.StateSync(repo_root=repo_a, live_root=tmp_path / "live",
                          mappings=_mappings_no_crontab())
    engine._publish()

    # Remote must contain both commits' content.
    fresh = tmp_path / "verify"
    subprocess.run(["git", "clone", "-q", str(remote), str(fresh)], check=True)
    assert (fresh / "a.txt").read_text() == "a\n"
    assert (fresh / "b.txt").read_text() == "b\n"
    assert (fresh / "base.txt").read_text() == "base\n"


def test_publish_raises_on_unreachable_remote(tmp_path):
    """A deliberately unreachable remote must raise (loud), never return
    silently as if the push succeeded."""
    remote = _make_remote_bare(tmp_path, "remote.git")
    _seed_remote(remote, tmp_path, "base.txt", "base\n")

    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"],
                   check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "tester"],
                   check=True)
    (repo / "x.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(repo), "add", "x.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "local x"],
                   check=True)

    # Point origin at an unreachable URL.
    subprocess.run(
        ["git", "-C", str(repo), "remote", "set-url", "origin",
         "https://127.0.0.1:1/nonexistent.git"], check=True)

    engine = ss.StateSync(repo_root=repo, live_root=tmp_path / "live",
                          mappings=_mappings_no_crontab())
    # Loud failure: either the fetch or the push raises — never a silent return.
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        engine._publish()


def test_git_commit_message(tmp_path):
    live = _build_live(tmp_path / "live")
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git(repo)
    cf = tmp_path / "c.txt"
    cf.write_text("y\n")
    eng = _make_engine(live, repo, cf)

    rc = eng.run_sync(commit=True)
    assert rc == 0

    log = subprocess.run(
        ["git", "-C", str(repo), "log", "--format=%s"],
        capture_output=True, text=True, check=True).stdout
    assert log.strip().startswith("state-sync:")
    assert "files updated" in log

    # second sync: no new commit (idempotent, no empty commits)
    n_before = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--count", "HEAD"],
        capture_output=True, text=True, check=True).stdout.strip()
    eng.run_sync(commit=True)
    n_after = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--count", "HEAD"],
        capture_output=True, text=True, check=True).stdout.strip()
    assert n_before == n_after


# --------------------------------------------------------------------------- #
# State-sync watchdog (belt-and-braces)
# --------------------------------------------------------------------------- #
def test_watchdog_unpublished_alert_silent_when_in_sync():
    # 0 ahead -> no alert regardless of age
    assert ss_watchdog.unpublished_alert(0, 999999) is None


def test_watchdog_unpublished_alert_silent_when_recent():
    # ahead but younger than threshold -> no alert
    assert ss_watchdog.unpublished_alert(3, 3600) is None


def test_watchdog_unpublished_alert_fires_when_stale():
    alert = ss_watchdog.unpublished_alert(3, 7 * 3600)
    assert alert is not None
    assert "3 commit(s) unpushed" in alert


def test_watchdog_stale_alert_silent_when_no_pending():
    assert ss_watchdog.stale_alert(999999, False) is None


def test_watchdog_stale_alert_silent_when_recent():
    assert ss_watchdog.stale_alert(3600, True) is None


def test_watchdog_stale_alert_fires_when_stale_with_pending():
    alert = ss_watchdog.stale_alert(30 * 3600, True)
    assert alert is not None
    assert "no sync commit" in alert


# Delegation-family twin guard (kanban t_cf5722c1, hole 1 item 2)
# --------------------------------------------------------------------------- #
# ``state/manager/config.sanitized.yaml`` is the committed live->repo mirror of
# the manager profile config, so a reviewer reads it as if it were the live pin.
# Measured 2026-09-28 it still recorded ``delegation.model: deepseek-flash``
# against a live ``glm-5.3`` — the mirror advertised the exact same-family
# delegation lane the delegation-family policy exists to prevent. These tests pin
# the assertion that makes that disagreement loud, and the rule that it never
# fires on an unresolvable family (no vacuous ``unknown == unknown``).
_LANE_OWN = "deepseek/deepseek-flash"          # family: deepseek
_LANE_OK = "glm-5.3"                           # family: zhipu (cross-family)
_LANE_TRAP = "deepseek-flash"                  # family: deepseek (the trap)


def test_delegation_lane_mismatch_flags_same_family_pin():
    text = f"model:\n  default: {_LANE_OWN}\ndelegation:\n  model: {_LANE_TRAP}\n"
    out = ss.delegation_lane_mismatches(text, "state/manager/config.sanitized.yaml")
    assert len(out) == 1
    assert out[0]["kind"] == "delegation_family"
    assert out[0]["own_family"] == "deepseek"
    assert out[0]["delegation_model"] == _LANE_TRAP


def test_delegation_lane_mismatch_silent_when_lane_is_cross_family():
    text = f"model:\n  default: {_LANE_OWN}\ndelegation:\n  model: {_LANE_OK}\n"
    assert ss.delegation_lane_mismatches(text, "x") == []


def test_delegation_lane_mismatch_flags_absent_pin_via_inheritance():
    """No pin at all means children inherit the parent model — still the trap."""
    text = f"model:\n  default: {_LANE_OWN}\ndelegation:\n  provider: zai\n"
    out = ss.delegation_lane_mismatches(text, "x")
    assert len(out) == 1
    assert out[0]["delegation_model"] == ""
    assert "inherit the parent model" in out[0]["why"]


def test_delegation_lane_mismatch_reads_only_the_blocks_own_indent():
    """A nested ``extra_body.model`` decoy must never be read as the real pin."""
    text = (f"model:\n  default: {_LANE_OWN}\ndelegation:\n  max_iterations: 10\n"
            f"  extra_body:\n    model: {_LANE_TRAP}\n")
    out = ss.delegation_lane_mismatches(text, "x")
    assert out and out[0]["delegation_model"] == ""


def test_delegation_lane_mismatch_never_fires_on_unresolvable_family():
    """An unknown family must NOT be reported (no vacuous unknown == unknown)."""
    assert ss.delegation_lane_mismatches(
        "model:\n  default: zz-1\ndelegation:\n  model: zz-2\n", "x") == []
    assert ss.delegation_lane_mismatches("delegation:\n  model: zz-2\n", "x") == []


def test_delegation_lane_mismatch_ignores_config_without_the_block():
    assert ss.delegation_lane_mismatches(f"model:\n  default: {_LANE_OWN}\n", "x") == []


def test_delegation_lane_mismatch_honours_quotes_and_inline_comments():
    text = (f'model:\n  default: "{_LANE_OWN}"  # own lane\n'
            f"delegation:\n  model: {_LANE_TRAP} # the trap\n")
    out = ss.delegation_lane_mismatches(text, "x")
    assert out and out[0]["delegation_model"] == _LANE_TRAP


def test_delegation_lane_mismatch_uses_the_live_family_table(tmp_path):
    """``bot/gates.json`` wins over the built-in fallback table."""
    hh = tmp_path / ".hermes"
    (hh / "bot").mkdir(parents=True)
    (hh / "bot" / "gates.json").write_text(json.dumps(
        {"families": {"deepseek": "deepseek", "glm": "acme"}}))
    # Under the built-in table this would be flagged (glm -> zhipu != deepseek);
    # under the host's table glm resolves to 'acme' -> cross-family, silent.
    text = f"model:\n  default: {_LANE_OWN}\ndelegation:\n  model: {_LANE_OK}\n"
    assert ss.delegation_lane_mismatches(text, "x", hh) == []
    assert ss.model_family(_LANE_OK, hh) == "acme"
    # a broken gates.json degrades to the fallback rather than raising
    (hh / "bot" / "gates.json").write_text("{not json")
    assert ss.model_family(_LANE_OK, hh) == "zhipu"


def test_sync_reports_delegation_family_drift_for_the_manager_twin(tmp_path):
    """The stale twin is surfaced as an explicit drift action in the plan."""
    live = tmp_path / "live"
    mgr = live / ".hermes" / "profiles" / "manager"
    mgr.mkdir(parents=True)
    (mgr / "config.yaml").write_text(
        f"model:\n  default: {_LANE_OWN}\ndelegation:\n  model: {_LANE_TRAP}\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    engine = ss.StateSync(
        repo_root=repo, live_root=live,
        mappings=[m for m in ss.default_mappings() if m["name"] == "manager-config"],
    )
    actions = engine.plan(dry_run=True)
    drift = [a for a in actions if a["action"] == "drift"]
    assert len(drift) == 1, actions
    assert drift[0]["kind"] == "delegation_family"
    assert drift[0]["target"] == "state/manager/config.sanitized.yaml"


def test_sync_delegation_check_silent_for_a_converged_manager_config(tmp_path):
    """The converged live config (own deepseek, lane glm/zhipu) reports no drift."""
    live = tmp_path / "live"
    mgr = live / ".hermes" / "profiles" / "manager"
    mgr.mkdir(parents=True)
    (mgr / "config.yaml").write_text(
        f"model:\n  default: {_LANE_OWN}\ndelegation:\n  model: {_LANE_OK}\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    engine = ss.StateSync(
        repo_root=repo, live_root=live,
        mappings=[m for m in ss.default_mappings() if m["name"] == "manager-config"],
    )
    # non-vacuous: the helper resolves the converged lane as cross-family, and the
    # mapping really was processed (an add/update action exists to carry the check)
    assert ss.model_family(_LANE_OK) == "zhipu"
    assert ss.model_family(_LANE_OWN) == "deepseek"
    assert ss.delegation_lane_mismatches(
        f"model:\n  default: {_LANE_OWN}\ndelegation:\n  model: {_LANE_OK}\n", "x") == []
    actions = engine.plan(dry_run=True)
    assert any(a["action"] in ("add", "update") for a in actions), actions
    assert [a for a in actions if a["action"] == "drift"] == []


def test_sync_never_writes_the_delegation_drift_into_the_mirror(tmp_path):
    """The guard is an assertion, not a writer: the sanitizer output is unchanged."""
    live = tmp_path / "live"
    mgr = live / ".hermes" / "profiles" / "manager"
    mgr.mkdir(parents=True)
    (mgr / "config.yaml").write_text(
        f"model:\n  default: {_LANE_OWN}\ndelegation:\n  model: {_LANE_TRAP}\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    engine = ss.StateSync(
        repo_root=repo, live_root=live,
        mappings=[m for m in ss.default_mappings() if m["name"] == "manager-config"],
    )
    # non-vacuous: the trap IS detected for this input, yet is not written through
    assert ss.delegation_lane_mismatches(
        f"model:\n  default: {_LANE_OWN}\ndelegation:\n  model: {_LANE_TRAP}\n", "x")
    engine.plan(dry_run=False)
    mirror = (repo / "state" / "manager" / "config.sanitized.yaml").read_text()
    assert f"model: {_LANE_TRAP}" in mirror      # the live pin is mirrored verbatim
    assert "DRIFT" not in mirror
