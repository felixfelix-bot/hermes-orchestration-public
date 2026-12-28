"""Tests for the Roo Code import/prune operator tools (2026-11-28).

Roo Code keeps provider profiles in VS Code SecretStorage, so the supported
config path is an import file. These tests pin the generated schema (Roo's
`{providerProfiles:{apiConfigs,currentApiConfigName}}`) and the prune safety
rules (backup, VS Code must be closed, tasks/modes untouched).
"""
from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import stat
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
MAKEFILE = ROOT / "Makefile"
GEN = ROOT / "scripts/fleet/roo_code_profiles.py"
PRUNE = ROOT / "scripts/fleet/roo_code_prune_profiles.py"
DOC = ROOT / "docs/roo-code-local-models.md"

KEY = "supersecret-router-key-123"

ROUTER_MODELS = [
    {"id": "glm-5.3", "context_window": 1048576},
    {"id": "glm-5.2", "context_window": 1048576},
    {"id": "glm-4.5-flash", "context_window": 1048576},
    {"id": "glm-4.5-air", "context_window": 1048576},
    {"id": "kimi-k2.7-code", "context_window": 262144},
    {"id": "kimi-k3:cloud", "context_window": 262144},
    {"id": "kimi-k3", "context_window": 262144},
    {"id": "minimax-m3:cloud", "context_window": 1048576},
    {"id": "deepseek/deepseek-v4-flash", "context_window": 1048576},
    {"id": "deepseek/deepseek-v4-pro", "context_window": 1048576},
    {"id": "deepseek/deepseek-v4.1-flash-1017", "context_window": 1048576},
]


def _fixture(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    key_file = tmp_path / "router.key"
    key_file.write_text(KEY + "\n")
    cfg = {
        "provider": {
            "zaiproxy": {
                "npm": "@ai-sdk/openai-compatible",
                "options": {
                    "baseURL": "http://127.0.0.1:9099/",
                    "apiKey": f"{{file:{key_file}}}",
                },
                "models": {"glm-5.3": {"name": "GLM 5.3"}},
            },
            "localllama": {
                "npm": "@ai-sdk/openai-compatible",
                "options": {
                    "baseURL": "http://127.0.0.1:8080/v1",
                    "apiKey": "local",
                },
                "models": {"qwen2.5-coder-14b": {"name": "local"}},
            },
        }
    }
    cfg_path = tmp_path / "opencode.json"
    cfg_path.write_text(json.dumps(cfg))
    models_path = tmp_path / "models.json"
    models_path.write_text(json.dumps({"object": "list", "data": ROUTER_MODELS}))
    return cfg_path, models_path


def _generate(tmp_path: pathlib.Path, *extra: str) -> subprocess.CompletedProcess:
    cfg, models = _fixture(tmp_path)
    out = tmp_path / "out/roo-code-settings.json"
    cmd = [
        sys.executable,
        str(GEN),
        "--config",
        str(cfg),
        "--models-json",
        str(models),
        "--out",
        str(out),
        *extra,
    ]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def test_generator_builds_all_router_models_plus_local(tmp_path):
    r = _generate(tmp_path)
    assert r.returncode == 0, r.stderr
    out = tmp_path / "out/roo-code-settings.json"
    payload = json.loads(out.read_text())
    profiles = payload["providerProfiles"]["apiConfigs"]

    expected = {
        "zaiproxy-glm-5.3",
        "zaiproxy-glm-5.2",
        "zaiproxy-glm-4.5-flash",
        "zaiproxy-glm-4.5-air",
        "zaiproxy-kimi-k2.7-code",
        "zaiproxy-kimi-k3-cloud",
        "zaiproxy-kimi-k3",
        "zaiproxy-minimax-m3-cloud",
        "zaiproxy-deepseek-v4-flash",
        "zaiproxy-deepseek-v4-pro",
        "zaiproxy-deepseek-v4.1-flash-1017",
        "local-qwen2.5-coder-14b",
    }
    assert set(profiles) == expected
    assert len(profiles) == 12
    assert payload["providerProfiles"]["currentApiConfigName"] == "zaiproxy-glm-5.3"

    glm = profiles["zaiproxy-glm-5.3"]
    assert glm["apiProvider"] == "openai"
    assert glm["openAiBaseUrl"] == "http://127.0.0.1:9099/v1"
    assert glm["openAiModelId"] == "glm-5.3"
    assert glm["openAiApiKey"] == KEY
    assert glm["openAiCustomModelInfo"]["contextWindow"] == 1048576
    assert glm["openAiCustomModelInfo"]["supportsPromptCache"] is False

    local = profiles["local-qwen2.5-coder-14b"]
    assert local["openAiBaseUrl"] == "http://127.0.0.1:8080/v1"
    assert local["openAiCustomModelInfo"]["contextWindow"] == 16384

    # the import file carries the router key; it must not be world-readable
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_dry_run_never_prints_the_key(tmp_path):
    r = _generate(tmp_path, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "12 profiles" in r.stdout
    assert KEY not in r.stdout + r.stderr
    assert not (tmp_path / "out/roo-code-settings.json").exists()


def test_profiles_have_stable_ids(tmp_path):
    _generate(tmp_path)
    first = json.loads((tmp_path / "out/roo-code-settings.json").read_text())
    again = tmp_path / "again"
    again.mkdir()
    _generate(again)
    second = json.loads((again / "out/roo-code-settings.json").read_text())
    ids = {n: p["id"] for n, p in first["providerProfiles"]["apiConfigs"].items()}
    assert ids == {n: p["id"] for n, p in second["providerProfiles"]["apiConfigs"].items()}


def _make_db(path: pathlib.Path) -> None:
    con = sqlite3.connect(path)
    con.execute("create table ItemTable (key TEXT PRIMARY KEY, value TEXT)")
    secret = (
        'secret://{"extensionId":"rooveterinaryinc.roo-cline",'
        '"key":"roo_cline_config_api_config"}'
    )
    con.execute("insert into ItemTable values (?, ?)", (secret, '{"type":"Buffer","data":[1]}'))
    state = {
        "listApiConfigMeta": [
            {"name": "ppq-glm5.1", "id": "6k20hpiji06", "apiProvider": "openai"},
            {"name": "sonnet", "id": "abc123", "apiProvider": "openai"},
        ],
        "currentApiConfigName": "ppq-glm5.1",
        "id": "6k20hpiji06",
        "apiProvider": "openai",
        "openAiBaseUrl": "https://api.ppq.ai/",
        "openAiModelId": "z-ai/glm-5.1",
        "openAiCustomModelInfo": {"contextWindow": 200000, "maxTokens": 32768},
        "taskHistory": [{"id": "task-1"}, {"id": "task-2"}],
        "customModes": [{"slug": "biochemist", "name": "Biochemist"}],
    }
    con.execute(
        "insert into ItemTable values (?, ?)",
        ("RooVeterinaryInc.roo-cline", json.dumps(state)),
    )
    con.commit()
    con.close()


def _prune(db: pathlib.Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(PRUNE), "--db", str(db), "--allow-running", *extra],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_prune_clears_profiles_but_keeps_user_data(tmp_path):
    db = tmp_path / "state.vscdb"
    _make_db(db)

    r = _prune(db)
    assert r.returncode == 0, r.stderr
    assert "backup:" in r.stdout
    backups = list(tmp_path.glob("state.vscdb.bak-roo-prune-*"))
    assert len(backups) == 1

    con = sqlite3.connect(db)
    secrets = con.execute(
        "select count(*) from ItemTable where key like 'secret://%roo_cline_config_api_config%'"
    ).fetchone()[0]
    state = json.loads(
        con.execute(
            "select value from ItemTable where key='RooVeterinaryInc.roo-cline'"
        ).fetchone()[0]
    )
    con.close()

    assert secrets == 0
    assert state["listApiConfigMeta"] == []
    assert state["currentApiConfigName"] == ""
    assert "openAiBaseUrl" not in state
    assert "openAiModelId" not in state
    assert "apiProvider" not in state
    # user work survives
    assert state["taskHistory"] == [{"id": "task-1"}, {"id": "task-2"}]
    assert state["customModes"][0]["slug"] == "biochemist"


def test_prune_dry_run_changes_nothing(tmp_path):
    db = tmp_path / "state.vscdb"
    _make_db(db)
    before = db.read_bytes()

    r = _prune(db, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "stored profiles: 2" in r.stdout
    assert db.read_bytes() == before
    assert not list(tmp_path.glob("state.vscdb.bak-roo-prune-*"))


def test_prune_refuses_when_vscode_is_running(tmp_path):
    db = tmp_path / "state.vscdb"
    _make_db(db)
    before = db.read_bytes()

    shim = tmp_path / "bin"
    shim.mkdir()
    fake = shim / "pgrep"
    fake.write_text("#!/bin/sh\necho 4242\n")
    fake.chmod(0o755)
    env = dict(os.environ, PATH=f"{shim}:{os.environ['PATH']}")

    r = subprocess.run(
        [sys.executable, str(PRUNE), "--db", str(db)],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert r.returncode == 1
    assert "VS Code is running" in r.stderr
    assert db.read_bytes() == before


def test_make_targets_exist_and_are_phony():
    body = MAKEFILE.read_text()
    for target, script in (
        ("roo-profiles", "roo_code_profiles.py"),
        ("roo-prune-profiles", "roo_code_prune_profiles.py"),
    ):
        assert f"{target}:" in body
        assert target in body.splitlines()[0], f"{target} missing from .PHONY"
        rule = body.split(f"{target}:", 1)[1].split("\n\n", 1)[0]
        assert script in rule


def test_runbook_exists():
    text = DOC.read_text()
    for needle in ("Roo Code: Import Settings", "make roo-prune-profiles", "make roo-profiles"):
        assert needle in text
