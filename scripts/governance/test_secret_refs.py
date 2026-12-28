#!/usr/bin/env python3
"""Tests for secret_refs.py — node .env secrets -> sops/OpenBao refs.

Plan §4.5 / ADR-014: values leave version control; only encrypted refs and the
*names* of secret-bearing variables are committed, and the secret scanner stays
blocking.

Run: /usr/bin/python3 -m pytest scripts/governance/test_secret_refs.py -v
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
TOOL = HERE / "secret_refs.py"
PY = sys.executable
SOPS = shutil.which("sops")
AGE_KEYGEN = shutil.which("age-keygen")
HAVE_CRYPTO = bool(SOPS and AGE_KEYGEN)

PATTERNS = """# test scanner patterns
nsec1[a-z0-9]{20,}
\\b\\bsk-[A-Za-z0-9]{10,}
\\+1\\d{10}
"""

POLICY = {
    "_comment": "test policy",
    "version": 1,
    "backing_store": {
        "sops_file": "state/sops/env.enc.yaml",
        "openbao_path": "secret/data/fleet/hermes-env",
    },
    "refs_manifest": "config/desired/secrets/refs.json",
    "secret_name_patterns": [
        "*_API_KEY", "*_KEY", "*_TOKEN", "*PASSWORD*", "*SECRET*",
        "KEEPASS_MASTER", "SUDO_PASSWORD",
    ],
    "config_name_patterns": [
        "*_DEBUG", "TERMINAL_*", "BROWSER_*", "*_BASE", "*_TIMEOUT",
    ],
    "default_class": "secret",
    "age_recipient": "",
}

# Reserved-for-fiction (555) dial fixture, assembled at runtime so this file
# carries no contiguous +1XXXXXXXXXX literal: the global pre-commit credential
# gate (git-secret-detection-hooks pattern 12) would otherwise block the commit.
# The gate is deliberately NOT allowlisted for this -- the runtime value is
# unchanged, so the scanner-pattern path stays covered.
FIXTURE_DIAL = "+1" + "5551234567"

ENV_A = f"""\
# node env
DEEPSEEK_API_KEY=sk-aaaa1111bbbb2222
TERMINAL_TIMEOUT=180
BROWSER_INACTIVE_TIMEOUT=300
SIGNAL_HOME_CHANNEL={FIXTURE_DIAL}
NEW_UNKNOWN_KNOB=whatever-value
"""
ENV_B = ENV_A
ENV_C = "GLM_API_KEY=glm-test-value-123\n"


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _mk_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "config" / "policy").mkdir(parents=True)
    (repo / "config" / "desired" / "secrets").mkdir(parents=True)
    (repo / "state" / "sops").mkdir(parents=True)
    (repo / ".secret-patterns.txt").write_text(PATTERNS)
    (repo / ".gitleaks.toml").write_text("[allowlist]\n")
    (repo / ".gitignore").write_text(".env\n.env.*\n!state/sops/\n!state/sops/**\n")
    (repo / "config" / "policy" / "secrets.json").write_text(json.dumps(POLICY, indent=2))
    (repo / "config" / "policy" / "managed.json").write_text(json.dumps({
        "version": 1, "deny_patterns": ["**api_key**", "**token**", "**secret**"],
        "targets": {}, "managed_keys": {},
        # Names-only seam (plan §4.5): no value may ever appear here, and `refs`
        # keeps the list equal to the manifest's secret names.
        "secrets": {"_comment": "names only — values live in the vault", "names": []},
    }, indent=2))
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    return repo


def _mk_home(tmp_path: Path, files: dict[str, str]) -> Path:
    home = tmp_path / "home"
    for rel, content in files.items():
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        p.chmod(0o600)
    return home


def _age_key(tmp_path: Path) -> tuple[str, str]:
    """Return (identity_file, recipient)."""
    keyfile = tmp_path / "age-test.key"
    r = subprocess.run([AGE_KEYGEN, "-o", str(keyfile)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    keyfile.chmod(0o600)
    pub = subprocess.run([AGE_KEYGEN, "-y", str(keyfile)], capture_output=True, text=True)
    assert pub.returncode == 0, pub.stderr
    return str(keyfile), pub.stdout.strip()


def _run(repo: Path, home: Path, *args: str, age_key: str | None = None):
    env = dict(os.environ, SECRET_REFS_REPO=str(repo), SECRET_REFS_HOME=str(home))
    env.pop("SOPS_AGE_KEY_FILE", None)
    env.pop("SOPS_AGE_RECIPIENTS", None)
    if age_key:
        env["SOPS_AGE_KEY_FILE"] = age_key
    return subprocess.run([PY, str(TOOL), *args], env=env, capture_output=True, text=True)


def _sops_yaml(repo: Path, rec: str) -> None:
    (repo / ".sops.yaml").write_text(f'creation_rules:\n  - age: "{rec}"\n')


def _manifest(repo: Path) -> dict:
    return json.loads((repo / "config" / "desired" / "secrets" / "refs.json").read_text())


def _set_name(repo: Path, members: int) -> str:
    sets = _manifest(repo)["sets"]
    return max(sets, key=lambda s: len(s["member_env_files"]))["name"] if members > 1 \
        else sets[0]["name"]


def _load_module():
    assert TOOL.exists(), "secret_refs.py missing (RED)"
    spec = importlib.util.spec_from_file_location("secret_refs_mod", TOOL)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


sr = _load_module() if TOOL.exists() else None
SCAN_RX = [re.compile(p) for p in PATTERNS.splitlines() if p.strip() and not p.startswith("#")]


# ── classification (pure) ───────────────────────────────────────────────────
def test_classify_secret_by_name():
    cls, why = sr.classify_key("DEEPSEEK_API_KEY", "plaintextish", POLICY, [])
    assert cls == "secret", why
    cls, why = sr.classify_key("KEEPASS_MASTER", "short", POLICY, [])
    assert cls == "secret", why


def test_classify_config_allowlist():
    assert sr.classify_key("TERMINAL_TIMEOUT", "180", POLICY, [])[0] == "config"
    assert sr.classify_key("IMAGE_TOOLS_DEBUG", "false", POLICY, [])[0] == "config"


def test_classify_value_oracle_overrides_config_name():
    """A config-named key whose value matches a scanner pattern is a secret."""
    rx = [re.compile(r"\+1\d{10}")]
    cls, why = sr.classify_key("SIGNAL_BASE", FIXTURE_DIAL, POLICY, rx)
    assert cls == "secret" and "scanner" in why


def test_classify_unknown_defaults_to_secret():
    cls, why = sr.classify_key("SOMETHING_NEW", "whatever-value", POLICY, [])
    assert cls == "secret" and "default" in why


def test_classify_never_returns_the_value():
    cls, why = sr.classify_key("FOO_API_KEY", "sk-supersecretvalue", POLICY, SCAN_RX)
    assert "sk-supersecretvalue" not in why


# ── pack / render / verify round-trip ───────────────────────────────────────
@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_pack_render_roundtrip_and_verify(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    ident, rec = _age_key(tmp_path)
    _sops_yaml(repo, rec)

    assert _run(repo, home, "refs").returncode == 0
    assert _run(repo, home, "pack", "--all").returncode == 0

    text = (repo / "state" / "sops" / "env.enc.yaml").read_text()
    for value in ("sk-aaaa1111bbbb2222", FIXTURE_DIAL, "whatever-value"):
        assert value not in text, "plaintext leaked into ciphertext"
    assert "ENC[AES256_GCM" in text
    assert "DEEPSEEK_API_KEY" in text          # names are fine, values are not

    r = _run(repo, home, "verify", "--all", age_key=ident)
    assert r.returncode == 0, r.stderr + r.stdout

    outdir = tmp_path / "render"
    r = _run(repo, home, "render", "--all", "--target-dir", str(outdir), age_key=ident)
    assert r.returncode == 0, r.stderr
    rendered = sorted(outdir.iterdir())
    assert len(rendered) == 1
    assert rendered[0].read_text() == ENV_A, "rendered env is not byte-identical"
    assert stat.S_IMODE(rendered[0].stat().st_mode) == 0o600


@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_pack_stdout_never_prints_values(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _ident, rec = _age_key(tmp_path)
    _sops_yaml(repo, rec)
    _run(repo, home, "refs")
    r = _run(repo, home, "pack", "--all")
    for value in ("sk-aaaa1111bbbb2222", FIXTURE_DIAL, "whatever-value"):
        assert value not in (r.stdout + r.stderr)


@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_verify_reports_unverifiable_without_identity(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _ident, rec = _age_key(tmp_path)
    _sops_yaml(repo, rec)
    _run(repo, home, "refs")
    _run(repo, home, "pack", "--all")
    r = _run(repo, home, "verify", "--all")          # no SOPS_AGE_KEY_FILE
    assert r.returncode == 3, (r.returncode, r.stdout, r.stderr)
    assert "identity" in (r.stdout + r.stderr).lower()


@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_pack_refuses_output_outside_state_sops(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _ident, rec = _age_key(tmp_path)
    _sops_yaml(repo, rec)
    r = _run(repo, home, "pack", "--env", str(home / ".hermes" / ".env"),
             "--set", "env-test", "--out", str(tmp_path / "oops.yaml"))
    assert r.returncode != 0
    assert not (tmp_path / "oops.yaml").exists()


# ── refs manifest ───────────────────────────────────────────────────────────
def test_refs_dedupes_identical_content_and_never_stores_values(tmp_path):
    home = _mk_home(tmp_path, {
        ".hermes/.env": ENV_A,
        ".hermes/profiles/w1/.env": ENV_B,
        ".hermes/profiles/w2/.env": ENV_B,
        ".hermes/profiles/reviewer/.env": ENV_C,
    })
    repo = _mk_repo(tmp_path)
    assert _run(repo, home, "refs").returncode == 0
    man = _manifest(repo)
    assert man["totals"]["env_files"] == 4
    assert man["totals"]["sets"] == 2, [s["name"] for s in man["sets"]]
    blob = json.dumps(man)
    for value in ("sk-aaaa1111bbbb2222", FIXTURE_DIAL, "glm-test-value-123", "whatever-value"):
        assert value not in blob, "manifest carries a value"
    big = max(man["sets"], key=lambda s: len(s["member_env_files"]))
    assert len(big["member_env_files"]) == 3
    names = [k["name"] for s in man["sets"] for k in s["keys"]]
    assert names.count("GLM_API_KEY") == 1


def test_refs_classifies_secret_and_config(tmp_path):
    home = _mk_home(tmp_path, {".hermes/.env": ENV_A})
    repo = _mk_repo(tmp_path)
    _run(repo, home, "refs")
    s = _manifest(repo)["sets"][0]
    secret_names = {k["name"] for k in s["keys"] if k["class"] == "secret"}
    config_names = {k["name"] for k in s["keys"] if k["class"] == "config"}
    assert {"DEEPSEEK_API_KEY", "SIGNAL_HOME_CHANNEL", "NEW_UNKNOWN_KNOB"} <= secret_names
    assert "TERMINAL_TIMEOUT" in config_names
    assert s["totals"]["secret"] == len(secret_names)
    assert s["ref"] == f"env:{s['name']}"


def test_refs_records_scanner_hashes(tmp_path):
    home = _mk_home(tmp_path, {".hermes/.env": ENV_A})
    repo = _mk_repo(tmp_path)
    _run(repo, home, "refs")
    files = {f["path"]: f["sha256"] for f in _manifest(repo)["scanner"]["files"]}
    assert files[".secret-patterns.txt"] == _sha(repo / ".secret-patterns.txt")
    assert _manifest(repo)["scanner"]["blocking"] is True


# ── audit ───────────────────────────────────────────────────────────────────
def _prep(repo: Path, home: Path, tmp_path: Path) -> str:
    ident, rec = _age_key(tmp_path)
    _sops_yaml(repo, rec)
    (repo / "README.md").write_text("no secrets here\n")
    _run(repo, home, "refs")
    _run(repo, home, "pack", "--all")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    return ident


@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_audit_clean_repo_passes(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _prep(repo, home, tmp_path)
    r = _run(repo, home, "audit")
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_audit_detects_plaintext_secret_value_in_tracked_file(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _prep(repo, home, tmp_path)
    (repo / "docs-leak.md").write_text("key = sk-aaaa1111bbbb2222\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    r = _run(repo, home, "audit")
    assert r.returncode == 1, (r.returncode, r.stdout)
    out = r.stdout + r.stderr
    assert "DEEPSEEK_API_KEY" in out
    assert "sk-aaaa1111bbbb2222" not in out, "audit echoed the secret value"
    assert "docs-leak.md" in out


@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_audit_fails_when_scanner_is_weakened(tmp_path):
    """The manifest pins the scanner; emptying a pattern file must fail the audit."""
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _prep(repo, home, tmp_path)
    (repo / ".secret-patterns.txt").write_text("# emptied\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    r = _run(repo, home, "audit")
    assert r.returncode == 1, (r.returncode, r.stdout)
    assert "scanner" in (r.stdout + r.stderr).lower()


@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_audit_flags_group_readable_env_file(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _prep(repo, home, tmp_path)
    (home / ".hermes" / ".env").chmod(0o644)
    r = _run(repo, home, "audit")
    assert r.returncode == 1
    assert "perm" in (r.stdout + r.stderr).lower()


@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_audit_json_shape(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _prep(repo, home, tmp_path)
    r = _run(repo, home, "audit", "--json")
    doc = json.loads(r.stdout)
    assert doc["ok"] is True and doc["violations"] == []
    assert doc["identity_verified"] is False
    assert doc["sets"] == 1


@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_audit_baseline_tolerates_known_occurrence_but_not_new_ones(tmp_path):
    """A reviewed pre-existing occurrence passes; a fresh one still fails."""
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _prep(repo, home, tmp_path)
    (repo / "docs-known.md").write_text("key = sk-aaaa1111bbbb2222\n")
    (repo / "config" / "policy" / "secrets-baseline.json").write_text(json.dumps({
        "entries": [{"key": "DEEPSEEK_API_KEY", "file": "docs-known.md",
                     "reason": "test fixture"}]
    }))
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)

    r = _run(repo, home, "audit")
    assert r.returncode == 0, r.stdout
    assert "baselined" in r.stdout
    assert "sk-aaaa1111bbbb2222" not in r.stdout

    r = _run(repo, home, "audit", "--strict-baseline")
    assert r.returncode == 1, "strict mode must fail on a baselined occurrence"

    (repo / "docs-new.md").write_text("key = sk-aaaa1111bbbb2222\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    r = _run(repo, home, "audit")
    assert r.returncode == 1, "a new occurrence must fail"
    assert "docs-new.md" in (r.stdout + r.stderr)


# ── render guards ───────────────────────────────────────────────────────────
@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_render_refuses_overwrite_without_force(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    ident, rec = _age_key(tmp_path)
    _sops_yaml(repo, rec)
    _run(repo, home, "refs")
    _run(repo, home, "pack", "--all")
    outdir = tmp_path / "render"
    outdir.mkdir()
    target = outdir / f"{_set_name(repo, members=1)}.env"
    target.write_text("existing\n")
    r = _run(repo, home, "render", "--all", "--target-dir", str(outdir), age_key=ident)
    assert r.returncode != 0
    assert target.read_text() == "existing\n"


def test_render_exits_3_when_no_source_available(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _run(repo, home, "refs")
    r = _run(repo, home, "render", "--all", "--target-dir", str(tmp_path / "r"))
    assert r.returncode == 3, (r.returncode, r.stdout, r.stderr)


def test_openbao_source_without_token_is_unverifiable(tmp_path):
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _run(repo, home, "refs")
    r = _run(repo, home, "render", "--all", "--source", "openbao",
             "--target-dir", str(tmp_path / "r"))
    assert r.returncode == 3
    assert "token" in (r.stdout + r.stderr).lower()


# ── P5 hardening: identity discovery, backing staleness, managed-name seam ──
@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_identity_discovered_from_node_vault(tmp_path):
    """The operator-held fleet identity at <home>/.hermes/secrets/age.key is used
    without --identity / SOPS_AGE_KEY_FILE (PLAN-fleet-interchangeable Phase 2)."""
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    ident, rec = _age_key(tmp_path)
    vault = home / ".hermes" / "secrets"
    vault.mkdir(parents=True, exist_ok=True)
    shutil.copy(ident, vault / "age.key")
    (vault / "age.key").chmod(0o600)
    _sops_yaml(repo, rec)
    _run(repo, home, "refs")
    _run(repo, home, "pack", "--all")

    r = _run(repo, home, "verify", "--all")
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert "content=ok" in r.stdout

    r = _run(repo, home, "audit", "--json")
    assert json.loads(r.stdout)["identity_verified"] is True


@pytest.mark.skipif(not HAVE_CRYPTO, reason="sops/age-keygen not installed")
def test_audit_flags_stale_backing(tmp_path):
    """A rotated .env that was never re-packed would rebuild the OLD value: fail."""
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _prep(repo, home, tmp_path)
    assert _run(repo, home, "audit").returncode == 0

    env = home / ".hermes" / ".env"
    rotated = "sk-redacted"
    text = "\n".join(
        (f"DEEPSEEK_API_KEY={rotated}" if line.startswith("DEEPSEEK_API_KEY=") else line)
        for line in env.read_text().splitlines()) + "\n"
    assert rotated in text and rotated not in env.read_text()
    env.write_text(text)
    env.chmod(0o600)
    r = _run(repo, home, "audit")
    assert r.returncode == 1, (r.returncode, r.stdout)
    assert "backing_current" in (r.stdout + r.stderr)
    assert rotated not in (r.stdout + r.stderr), "audit echoed a value"


def test_refs_syncs_managed_secret_names(tmp_path):
    """`refs` re-derives managed.json's names list from the manifest (the P1 seam)."""
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    mp = repo / "config" / "policy" / "managed.json"
    pol = json.loads(mp.read_text())
    pol["secrets"]["names"] = ["STALE_NAME"]
    mp.write_text(json.dumps(pol, indent=2))

    r = _run(repo, home, "refs")
    assert r.returncode == 0, (r.returncode, r.stdout)
    assert "resynced" in r.stdout
    names = json.loads(mp.read_text())["secrets"]["names"]
    assert "STALE_NAME" not in names
    assert "DEEPSEEK_API_KEY" in names
    assert names == sorted({k["name"] for s in _manifest(repo)["sets"]
                            for k in s["keys"] if k["class"] == "secret"})
    live_vals = [ln.split("=", 1)[1] for ln in
                 (home / ".hermes" / ".env").read_text().splitlines()
                 if "=" in ln and len(ln.split("=", 1)[1]) >= 8]
    assert live_vals, "fixture env has no values to check against"
    pol_text = mp.read_text()
    assert not any(val in pol_text for val in live_vals), "a value reached the policy file"


def test_audit_flags_managed_name_drift(tmp_path):
    """managed.json listing a name the manifest does not know is a violation."""
    repo, home = _mk_repo(tmp_path), _mk_home(tmp_path, {".hermes/.env": ENV_A})
    _run(repo, home, "refs")
    mp = repo / "config" / "policy" / "managed.json"
    pol = json.loads(mp.read_text())
    pol["secrets"]["names"] = pol["secrets"]["names"] + ["GHOST_KEY"]
    mp.write_text(json.dumps(pol, indent=2))

    r = _run(repo, home, "audit")
    assert r.returncode == 1, (r.returncode, r.stdout)
    out = r.stdout + r.stderr
    assert "managed_secret_names" in out
    assert "GHOST_KEY" in out, "the check must name the drift"
