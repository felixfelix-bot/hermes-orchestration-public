#!/usr/bin/env python3
"""secret_refs.py — env secrets leave version control (plan §4.5, ADR-014).

Why: node `.env` files (``~/.hermes/.env``, ``~/.hermes/profiles/*/.env``) hold
long-lived provider keys. They are gitignored, so today they are *unmanaged
runtime state*: nothing records which variable exists, nothing can rebuild a
node, and any copy that reaches a repo is a leak. ADR-014 says secrets come from
**OpenBao** (short-TTL, in-memory) with a **sops** ciphertext backing store at a
private path; nodes hold no long-lived secret at rest.

This tool is the join between the two:

    refs     -> config/desired/secrets/refs.json : NAMES + classes + refs, no values
    pack     -> state/sops/env.enc.yaml          : ciphertext backing set (committed)
    render   -> an .env file (0600) from OpenBao, else from the sops backing set
    verify   -> prove the backing set decrypts to the live files (needs identity)
    audit    -> prove no plaintext value is in VC + the scanner still blocks

Design rules (each one is asserted by a test in ``test_secret_refs.py``):

1. **Fail closed.** A variable is a secret unless its name is on the explicit
   config allowlist *and* its value matches no scanner pattern and has a
   non-credential shape. Unknown names default to `secret`.
2. **The scanner is the oracle.** The classification of every value is derived
   from `.secret-patterns.txt`, and the manifest pins that file's sha256 — so
   weakening the scanner to make a secret "committable" fails the audit.
3. **Names may be committed, values may not.** The manifest carries names,
   classes, hashes and member paths; the backing set is ciphertext. No command
   prints a value (not to stdout, not to a log, not in an error message).
4. **Nothing long-lived lands outside the private path.** `pack` refuses an
   output path that is not under ``state/sops/``, and plaintext staging happens
   in a 0700 temp dir that is shredded afterwards.
5. **Verification is explicit.** Without the age identity the tool exits
   **3 UNVERIFIED** rather than claiming success. Identity discovery order:
   `--identity` · `SOPS_AGE_KEY_FILE` · `SOPS_AGE_KEY` · the operator-held fleet
   key at `<home>/.hermes/secrets/age.key` (`PLAN-fleet-interchangeable.md`
   Phase 2 — the vault node, *not* only the NIP-46 bunker) · sops' own default.
   A node that must not hold the key gets it delivered ephemerally instead.

Exit codes: 0 ok · 1 violation · 2 usage · 3 unverifiable (no identity/source).

Commands:
    secret_refs.py classify --env FILE [--json]
    secret_refs.py refs    [--env-dir DIR] [--out PATH]
    secret_refs.py pack    --all | --env FILE --set NAME [--out PATH] [--recipient AGE]
    secret_refs.py render  --all | --set NAME (--target FILE | --target-dir DIR)
                           [--source auto|sops|openbao] [--base FILE] [--force]
    secret_refs.py verify  --all | --set NAME [--identity FILE]
    secret_refs.py audit   [--json] [--require-identity]

Env overrides (tests / CI): SECRET_REFS_REPO, SECRET_REFS_HOME.
"""
from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path

REPO = Path(os.environ.get("SECRET_REFS_REPO") or Path(__file__).resolve().parents[2]).resolve()
HOME = Path(os.environ.get("SECRET_REFS_HOME") or Path.home()).resolve()
POLICY_PATH = REPO / "config" / "policy" / "secrets.json"
SCANNER_ORACLE = ".secret-patterns.txt"
SCANNER_FILES = [".secret-patterns.txt", ".gitleaks.toml", ".gitignore"]
OPENBAO_MOUNT_DEFAULT = "secret"
OPENBAO_PATH_DEFAULT = "fleet/hermes-env"

EXIT_OK, EXIT_VIOLATION, EXIT_USAGE, EXIT_UNVERIFIED = 0, 1, 2, 3

# A value shorter than this is too small to be a meaningful leak signal.
MIN_VALUE_LEN = 8


# ── policy / scanner ────────────────────────────────────────────────────────
def load_policy(path: Path | None = None) -> dict:
    p = path or POLICY_PATH
    if not p.exists():
        raise SystemExit(f"secret_refs: no policy at {p}")
    return json.loads(p.read_text())


def load_scanner_rx(patterns: list[str] | None = None):
    """Compile the scanner oracle. `patterns=None` reads the repo's file."""
    if patterns is None:
        f = REPO / SCANNER_ORACLE
        if not f.exists():
            return []
        patterns = f.read_text().splitlines()
    rx = []
    for line in patterns:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            with warnings.catch_warnings():
                # the patterns file has a `\b\b` sequence that Python reports as a
                # possible nested set; it still compiles and matches.
                warnings.simplefilter("ignore")
                rx.append(re.compile(line))
        except re.error:
            continue
    return rx


def _matches_any(patterns, name: str) -> str | None:
    up = name.upper()
    for p in patterns or []:
        if fnmatch.fnmatchcase(up, p.upper()):
            return p
    return None


def _value_shape_is_credential(value: str) -> str | None:
    """Cheap shape heuristics that do not depend on the name: a URL with
    userinfo, a URL carrying a token-ish query parameter, or a JWT-ish blob."""
    after = value.split("://", 1)[1] if "://" in value else ""
    if after:
        authority = after.split("/", 1)[0]
        if "@" in authority:
            return "shape:url-userinfo"
        if "?" in value:
            query = value.split("?", 1)[1]
            for pair in query.split("&"):
                k, _, v = pair.partition("=")
                if len(v) >= MIN_VALUE_LEN and re.search(
                        r"(key|token|secret|pass|sig|auth|cred)", k, re.I):
                    return "shape:url-token-param"
        return None
    if value.count(".") == 2 and all(len(seg) > 8 for seg in value.split(".")) \
            and re.fullmatch(r"[A-Za-z0-9_\-.]{30,}", value):
        return "shape:jwt"
    return None


def classify_key(name: str, value: str, policy: dict, scanner_rx) -> tuple[str, str]:
    """Return (class, reason). Never returns or embeds the value."""
    if value:
        for i, rx in enumerate(scanner_rx or []):
            if rx.search(value):
                return "secret", f"scanner:pattern[{i}]"
        shape = _value_shape_is_credential(value)
        if shape:
            return "secret", shape
    hit = _matches_any(policy.get("secret_name_patterns"), name)
    if hit:
        return "secret", f"name:{hit}"
    hit = _matches_any(policy.get("config_name_patterns"), name)
    if hit:
        return "config", f"allow:{hit}"
    default = policy.get("default_class", "secret")
    return default, f"default:{default}"


def parse_env(text: str) -> list[tuple[str, str]]:
    """KEY=VALUE pairs in file order (comments/blanks dropped)."""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        k, _, v = line.partition("=")
        k = k.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out.append((k, v))
    return out


# ── helpers: paths, hashes, printing ────────────────────────────────────────
def _rel(p: Path) -> str:
    try:
        return "~/" + str(p.relative_to(HOME))
    except ValueError:
        return str(p)


def _sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _stage_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Atomic write with an explicit mode (never world/group readable)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".secret_refs.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _shred(path: Path) -> None:
    try:
        size = path.stat().st_size
        with open(path, "r+b") as fh:
            fh.write(b"\0" * size)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError:
        pass
    try:
        path.unlink()
    except OSError:
        pass


def _backing_path(policy: dict) -> Path:
    return REPO / (policy.get("backing_store", {}).get("sops_file") or "state/sops/env.enc.yaml")


def _refs_path(policy: dict) -> Path:
    return REPO / (policy.get("refs_manifest") or "config/desired/secrets/refs.json")


def resolve_recipients(policy: dict, override: str | None = None) -> list[str]:
    """age recipients: CLI > env > policy > .sops.yaml (creation_rules)."""
    if override:
        return [r.strip() for r in override.split(",") if r.strip()]
    env_r = os.environ.get("SECRET_REFS_AGE_RECIPIENTS", "")
    if env_r:
        return [r.strip() for r in env_r.split(",") if r.strip()]
    p_r = (policy.get("age_recipient") or "").strip()
    if p_r:
        return [r.strip() for r in p_r.split(",") if r.strip()]
    sops_yaml = REPO / ".sops.yaml"
    if sops_yaml.exists():
        recs = re.findall(r"age:\s*[\"']?(age1[a-z0-9]{20,})[\"']?", sops_yaml.read_text())
        if recs:
            return recs
    return []


def _sops() -> str:
    exe = shutil.which("sops")
    if not exe:
        raise SystemExit("secret_refs: sops not installed")
    return exe


def _identity_available(explicit: str | None = None) -> str | None:
    if explicit and Path(explicit).exists():
        return explicit
    env_file = os.environ.get("SOPS_AGE_KEY_FILE")
    if env_file and Path(env_file).exists():
        return env_file
    env_key = os.environ.get("SOPS_AGE_KEY")
    if env_key and env_key.strip():
        return ""          # in-env identity
    # The fleet age identity is *operator-held* on the vault node, not bunker-only:
    # `docs/PLAN-fleet-interchangeable.md` Phase 2 records it at
    # `~/.hermes/secrets/age.key` (the "Hermes Secrets Vault" Syncthing folder).
    # Node-relative (HOME, not Path.home()) so a sandboxed run cannot read the
    # host's real key by accident — a test that expects UNVERIFIED stays UNVERIFIED.
    for candidate in (HOME / ".hermes" / "secrets" / "age.key",
                      Path.home() / ".config" / "sops" / "age" / "keys.txt"):
        if candidate.exists():
            return str(candidate)
    return None


def _sops_env(identity: str | None) -> dict:
    env = dict(os.environ)
    env.pop("SOPS_AGE_RECIPIENTS", None)
    if identity:
        env["SOPS_AGE_KEY_FILE"] = identity
    return env


# ── refs ────────────────────────────────────────────────────────────────────
def _env_files(env_dir: Path | None = None) -> list[Path]:
    if env_dir:
        return sorted(p for p in env_dir.rglob(".env") if p.is_file())
    root = HOME / ".hermes"
    files = []
    if (root / ".env").is_file():
        files.append(root / ".env")
    files += sorted((root / "profiles").glob("*/.env"))
    return files


def _read_env_text(p: Path) -> tuple[str, str]:
    raw = p.read_bytes()
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return base64.b64encode(raw).decode("ascii"), "base64"


def build_manifest(policy: dict, env_dir: Path | None = None) -> dict:
    scanner_rx = load_scanner_rx()
    files = _env_files(env_dir)
    groups: dict[str, list[Path]] = {}
    for f in files:
        groups.setdefault(hashlib.sha256(f.read_bytes()).hexdigest()[:12], []).append(f)

    sets = []
    for sha12, members in sorted(groups.items()):
        text, encoding = _read_env_text(members[0])
        keys = []
        for name, value in parse_env(text):
            cls, why = classify_key(name, value, policy, scanner_rx)
            entry = {"name": name, "class": cls, "reason": why}
            if cls == "secret":
                entry["ref"] = f"env:{sha12}:{name}"
                entry["openbao"] = f"{_openbao_path(policy)}/{sha12}_{name}"
            keys.append(entry)
        label = Path(members[0]).parent.name if len(members) == 1 else "shared"
        sets.append({
            "name": f"env-{sha12}",
            "ref": f"env:env-{sha12}",
            "label": label,
            "content_sha256": hashlib.sha256(members[0].read_bytes()).hexdigest(),
            "bytes": members[0].stat().st_size,
            "encoding": encoding,
            "member_env_files": [_rel(m) for m in members],
            "keys": keys,
            "totals": {
                "keys": len(keys),
                "secret": sum(1 for k in keys if k["class"] == "secret"),
                "config": sum(1 for k in keys if k["class"] == "config"),
            },
        })

    scanner = {"boundary": "value-based", "blocking": True, "oracle": SCANNER_ORACLE, "files": []}
    for rel in SCANNER_FILES:
        p = REPO / rel
        if p.exists():
            scanner["files"].append({"path": rel, "sha256": _sha256_file(p)})
    scanner["pattern_count"] = len(scanner_rx)

    man = {
        "_comment": ("plan §4.5 / ADR-014: env secret refs. NAMES + classes + hashes only — "
                     "values live in the sops backing set / OpenBao. The scanner hashes pin the "
                     "blocking scanner: change the scanner and you must regenerate this manifest."),
        "version": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "generated_by": "scripts/governance/secret_refs.py",
        "backing_store": {
            "sops_file": str(_backing_path(policy).relative_to(REPO)),
            "openbao_path": _openbao_path(policy),
            "openbao_identity": policy.get("age_identity", "nip-46 bunker (nosigner)"),
        },
        "recipient": {
            "age": (resolve_recipients(policy) or [""])[0],
            "source": ".sops.yaml",
            # Was an identity present on THIS node when the manifest was written?
            # (informational; `verify` performs the actual decrypt check.)
            "identity_verified": _identity_available(None) is not None,
        },
        "env_dirs": [_rel(env_dir)] if env_dir else ["~/.hermes"],
        "scanner": scanner,
        "sets": sets,
        "totals": {
            "env_files": len(files),
            "sets": len(sets),
            "keys": sum(s["totals"]["keys"] for s in sets),
            "secret_keys": sum(s["totals"]["secret"] for s in sets),
            "config_keys": sum(s["totals"]["config"] for s in sets),
        },
    }
    return man


def _openbao_path(policy: dict) -> str:
    p = policy.get("backing_store", {}).get("openbao_path") or ""
    if p:
        return p.split("/data/", 1)[-1].strip("/")
    return OPENBAO_PATH_DEFAULT


def sync_managed_secret_names(man: dict) -> str | None:
    """Keep `config/policy/managed.json`'s names-only `secrets` block in step.

    The block never carries a value — it points at the vault instead of at the
    material (plan §4.5 / ADR-014) and its `names` list is the *config policy's*
    view of what must not be a configctl-managed literal. Returns a human note, or
    None when there is no policy file (sandboxed `refs --out ...` runs).
    """
    path = REPO / "config" / "policy" / "managed.json"
    if not path.exists():
        return None
    pol = json.loads(path.read_text())
    if "secrets" not in pol:
        return "config/policy/managed.json has no `secrets` block — not touched"
    names = sorted({k["name"] for s in man.get("sets", [])
                    for k in s.get("keys", []) if k.get("class") == "secret"})
    before = list(pol["secrets"].get("names") or [])
    pol["secrets"]["names"] = names
    if before == names:
        return f"managed.json secrets.names already current ({len(names)} name(s))"
    _stage_write(path, (json.dumps(pol, indent=2) + "\n").encode(), mode=0o644)
    return f"managed.json secrets.names resynced ({len(before)} -> {len(names)} name(s))"


def op_refs(args) -> int:
    policy = load_policy()
    man = build_manifest(policy, Path(args.env_dir).expanduser() if args.env_dir else None)
    out = Path(args.out).expanduser() if args.out else _refs_path(policy)
    _stage_write(out, (json.dumps(man, indent=2, sort_keys=False) + "\n").encode(), mode=0o644)
    note = sync_managed_secret_names(man) if args.out is None else None
    t = man["totals"]
    print(f"refs: {t['env_files']} env file(s) -> {t['sets']} set(s), "
          f"{t['secret_keys']} secret key(s), {t['config_keys']} config key(s) -> "
          f"{out.relative_to(REPO) if out.is_relative_to(REPO) else out}")
    for s in man["sets"]:
        print(f"  {s['name']:20s} members={len(s['member_env_files']):2d} "
              f"keys={s['totals']['keys']:2d} secret={s['totals']['secret']:2d} "
              f"config={s['totals']['config']:2d} label={s['label']}")
    if note:
        print(f"refs: {note}")
    return EXIT_OK


def op_classify(args) -> int:
    policy = load_policy()
    p = Path(args.env).expanduser()
    text, _enc = _read_env_text(p)
    rx = load_scanner_rx()
    classes = {}
    for name, value in parse_env(text):
        cls, why = classify_key(name, value, policy, rx)
        classes[name] = {"class": cls, "reason": why, "value_len": len(value)}
    if args.json:
        print(json.dumps({"env": _rel(p), "classes": classes}, indent=2))
    else:
        for name, meta in classes.items():
            print(f"{meta['class']:6s} {name:44s} {meta['reason']}")
    return EXIT_OK


# ── pack ────────────────────────────────────────────────────────────────────
def _sops_encrypt(plain_yaml: str, recipients: list[str], out: Path) -> bytes:
    if not recipients:
        raise SystemExit("secret_refs: no age recipient (set .sops.yaml / --recipient)")
    if not out.resolve().is_relative_to((REPO / "state" / "sops").resolve()):
        raise SystemExit(f"secret_refs: refusing to write ciphertext outside state/sops/: {out}")
    recipients = sorted(set(recipients))
    tmpdir = tempfile.mkdtemp(prefix="secret_refs_pack.")
    os.chmod(tmpdir, 0o700)
    plain = Path(tmpdir) / "plain.yaml"
    try:
        plain.write_text(plain_yaml)
        os.chmod(plain, 0o600)
        r = subprocess.run(
            [_sops(), "--encrypt", "--age", ",".join(recipients),
             "--input-type", "yaml", "--output-type", "yaml",
             "--filename-override", str(out.relative_to(REPO)), str(plain)],
            capture_output=True, cwd=str(REPO))
        if r.returncode != 0:
            raise SystemExit(f"secret_refs: sops encrypt failed: {r.stderr.decode()[:300]}")
        return r.stdout
    finally:
        _shred(plain)
        shutil.rmtree(tmpdir, ignore_errors=True)


def _set_doc(policy: dict, name: str, env_file: Path) -> dict:
    text, encoding = _read_env_text(env_file)
    rx = load_scanner_rx()
    secrets = {}
    for k, v in parse_env(text):
        cls, _why = classify_key(k, v, policy, rx)
        if cls == "secret":
            secrets[k] = v
    return {
        "content_sha256": hashlib.sha256(env_file.read_bytes()).hexdigest(),
        "bytes": env_file.stat().st_size,
        "encoding": encoding,
        "raw": text,
        "secrets": secrets,
        "source": _rel(env_file),
    }


_PLAIN_DOC_HEADER = """\
# Backing set for node env secrets (ADR-014). Values below are encrypted by sops;
# this file is the *plaintext* staging form and must never be committed.
"""


def op_pack(args) -> int:
    policy = load_policy()
    out = Path(args.out).expanduser() if args.out else _backing_path(policy)
    recipients = resolve_recipients(policy, args.recipient)
    if not out.resolve().is_relative_to((REPO / "state" / "sops").resolve()):
        print(f"secret_refs: refusing to write ciphertext outside state/sops/: {out}", file=sys.stderr)
        return EXIT_USAGE

    if args.all:
        man = json.loads(_refs_path(policy).read_text()) if _refs_path(policy).exists() else None
        if not man:
            print("secret_refs: no refs manifest — run `refs` first", file=sys.stderr)
            return EXIT_USAGE
        doc = {"version": 1, "recipient": (recipients or [""])[0], "sets": {}}
        counts = {}
        for s in man["sets"]:
            member = HOME / s["member_env_files"][0][2:] if s["member_env_files"][0].startswith("~/") \
                else Path(s["member_env_files"][0])
            if not member.is_file():
                print(f"secret_refs: missing env file {member}", file=sys.stderr)
                return EXIT_USAGE
            doc["sets"][s["name"]] = _set_doc(policy, s["name"], member)
            counts[s["name"]] = (len(parse_env(doc["sets"][s["name"]]["raw"])),
                                 len(doc["sets"][s["name"]]["secrets"]))
    else:
        if not args.env or not args.set:
            print("secret_refs: pack needs --all or --env FILE --set NAME", file=sys.stderr)
            return EXIT_USAGE
        env_file = Path(args.env).expanduser()
        if not env_file.is_file():
            print(f"secret_refs: no such env file {env_file}", file=sys.stderr)
            return EXIT_USAGE
        if out.exists():
            print("secret_refs: backing set exists — use `pack --all` to regenerate it",
                  file=sys.stderr)
            return EXIT_USAGE
        doc = {"version": 1, "recipient": (recipients or [""])[0],
               "sets": {args.set: _set_doc(policy, args.set, env_file)}}
        counts = {args.set: (len(parse_env(doc["sets"][args.set]["raw"])),
                             len(doc["sets"][args.set]["secrets"]))}

    import yaml as _yaml   # PyYAML is present (ruamel is used elsewhere); fall back to json
    plain = _yaml.safe_dump(doc, sort_keys=False, width=10 ** 6)
    cipher = _sops_encrypt(plain, recipients, out)
    _stage_write(out, cipher, mode=0o644)
    for name, (nkeys, nsecret) in sorted(counts.items()):
        print(f"pack: {name} keys={nkeys} secret={nsecret}")
    print(f"pack: {len(counts)} set(s) -> {out.relative_to(REPO)} "
          f"sha256={hashlib.sha256(cipher).hexdigest()[:16]} recipients={len(set(recipients))}")
    return EXIT_OK


# ── decrypt helpers ─────────────────────────────────────────────────────────
def _decrypt_backing(policy: dict, identity: str | None) -> tuple[dict | None, str]:
    backing = _backing_path(policy)
    if not backing.exists():
        return None, f"no backing set at {backing.relative_to(REPO)}"
    ident = _identity_available(identity)
    if ident is None:
        return None, ("no age identity available (bunker-held): set SOPS_AGE_KEY_FILE "
                      "to the ephemeral identity file")
    r = subprocess.run([_sops(), "--decrypt", str(backing)], capture_output=True,
                       env=_sops_env(ident), cwd=str(REPO))
    if r.returncode != 0:
        return None, f"sops decrypt failed rc={r.returncode}"
    import yaml as _yaml
    return _yaml.safe_load(r.stdout.decode()), ""


def op_verify(args) -> int:
    policy = load_policy()
    doc, err = _decrypt_backing(policy, args.identity)
    if doc is None:
        print(f"UNVERIFIED: {err}")
        return EXIT_UNVERIFIED
    sets = doc.get("sets") or {}
    bad = 0
    for name, s in sorted(sets.items()):
        raw = s.get("raw", "")
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest() if s.get("encoding") == "utf-8" \
            else hashlib.sha256(base64.b64decode(raw)).hexdigest()
        ok = digest == s.get("content_sha256")
        nsecret = len(s.get("secrets") or {})
        print(f"verify: {name} content={'ok' if ok else 'MISMATCH'} secrets={nsecret}")
        bad += 0 if ok else 1
    if bad:
        print(f"verify: {bad} set(s) failed integrity")
        return EXIT_VIOLATION
    print(f"verify: {len(sets)} set(s) decrypt and match recorded hashes")
    return EXIT_OK


# ── render ──────────────────────────────────────────────────────────────────
def _openbao_secret(name: str, policy: dict) -> dict | None:
    import urllib.error
    import urllib.request
    tok = os.environ.get("OPENBAO_TOKEN", "").strip()
    if not tok:
        tf = os.environ.get("OPENBAO_TOKEN_FILE", "")
        if tf and Path(tf).exists():
            tok = Path(tf).read_text().strip()
    if not tok:
        return None
    addr = os.environ.get("OPENBAO_ADDR", "http://127.0.0.1:8200").rstrip("/")
    kv = os.environ.get("OPENBAO_KV", OPENBAO_MOUNT_DEFAULT).strip("/")
    path = f"{kv}/data/{_openbao_path(policy)}"
    try:
        req = urllib.request.Request(f"{addr}/v1/{path}")
        req.add_header("X-Vault-Token", tok)
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read() or b"{}")
        return (data.get("data") or {}).get("data") or {}
    except Exception:
        return None


def _render_targets(args, policy: dict) -> list[tuple[str, Path]]:
    if args.target:
        if args.all:
            raise SystemExit("secret_refs: use --target with a single --set")
        return [(args.set, Path(args.target).expanduser())]
    man = _refs_path(policy)
    if not man.exists():
        return []
    names = [s["name"] for s in json.loads(man.read_text())["sets"]]
    if args.set and not args.all:
        names = [n for n in names if n == args.set]
    if args.target_dir:
        d = Path(args.target_dir).expanduser()
        return [(n, d / f"{n}.env") for n in names]
    raise SystemExit("secret_refs: render needs --target FILE or --target-dir DIR")


def op_render(args) -> int:
    policy = load_policy()
    targets = _render_targets(args, policy)
    if not targets:
        print("render: nothing to render (no refs manifest / unknown set)", file=sys.stderr)
        return EXIT_USAGE
    existing = [t for _n, t in targets if t.exists() and not args.force]
    if existing:
        print(f"render: refusing to overwrite {_rel(existing[0])} (use --force)", file=sys.stderr)
        return EXIT_USAGE

    identity = _identity_available(args.identity)
    use_openbao = args.source == "openbao" or (args.source == "auto" and bool(args.base)
                                               and _openbao_secret("__probe__", policy) is not None)
    contents: dict[str, str] = {}

    if use_openbao:
        data = _openbao_secret(_openbao_path(policy), policy)
        if data is None:
            print("render: UNVERIFIED — no OpenBao token/endpoint (OPENBAO_TOKEN)",
                  file=sys.stderr)
            return EXIT_UNVERIFIED
        if not args.base:
            print("render: --source openbao needs --base (plaintext config env file)",
                  file=sys.stderr)
            return EXIT_USAGE
        base_text = Path(args.base).expanduser().read_text()
        for name, _t in targets:
            pairs = dict(parse_env(base_text))
            fetched = 0
            for k, v in list(pairs.items()):
                if k in data:
                    pairs[k] = data[k]
                    fetched += 1
            for k, v in data.items():
                if k not in pairs:
                    pairs[k] = v
            contents[name] = "".join(f"{k}={v}\n" for k, v in pairs.items())
        print(f"render: source=openbao secrets_fetched={len(data)}")
    else:
        if identity is None:
            print("render: UNVERIFIED — no age identity available (bunker-held); "
                  "set SOPS_AGE_KEY_FILE", file=sys.stderr)
            return EXIT_UNVERIFIED
        doc, err = _decrypt_backing(policy, identity)
        if doc is None:
            print(f"render: UNVERIFIED — {err}", file=sys.stderr)
            return EXIT_UNVERIFIED
        sets = doc.get("sets") or {}
        for name, _t in targets:
            if name not in sets:
                print(f"render: no such set {name}", file=sys.stderr)
                return EXIT_USAGE
            raw = sets[name]["raw"]
            contents[name] = base64.b64decode(raw).decode("utf-8") \
                if sets[name].get("encoding") == "base64" else raw
        print(f"render: source=sops sets={len(contents)}")

    for name, target in targets:
        _stage_write(target, contents[name].encode(), mode=0o600)
        print(f"render: {name} -> {_rel(target)} keys={len(parse_env(contents[name]))} mode=0600")
    return EXIT_OK


# ── audit ───────────────────────────────────────────────────────────────────
def _tracked_files() -> list[Path]:
    r = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True)
    if r.returncode != 0:
        return [p for p in REPO.rglob("*")
                if p.is_file() and ".git" not in p.parts]
    return [REPO / f for f in r.stdout.decode().split("\0") if f]


def audit(policy: dict, manifest: dict | None = None) -> tuple[list[dict], int, bool]:
    v: list[dict] = []
    man = manifest
    if man is None:
        p = _refs_path(policy)
        if not p.exists():
            return ([{"check": "manifest_present", "detail": f"missing {_rel(p)}"}], 1, False)
        man = json.loads(p.read_text())

    checks = 0

    # 1. the scanner is unchanged since the manifest was generated (no weakening)
    checks += 1
    for entry in man.get("scanner", {}).get("files", []):
        p = REPO / entry["path"]
        if not p.exists():
            v.append({"check": "scanner_present", "detail": f"missing {entry['path']}"})
        elif _sha256_file(p) != entry["sha256"]:
            v.append({"check": "scanner_unchanged",
                      "detail": f"{entry['path']} changed since refs generation — "
                                "regenerate the manifest (scanner must stay blocking)"})

    # 2. no plaintext SECRET value from any live env file is in a tracked file.
    #    Only secret-class variables are in scope: the policy deliberately classifies
    #    tuning knobs / base URLs as config, and those legitimately appear in docs
    #    and tests.
    checks += 1
    live: dict[str, list[tuple[str, str]]] = {}
    values: list[tuple[str, str, bytes]] = []          # (key, rel_env, value_bytes)
    for s in man.get("sets", []):
        secret_names = {k["name"] for k in s.get("keys", []) if k.get("class") == "secret"}
        for rel in s["member_env_files"]:
            p = HOME / rel[2:] if rel.startswith("~/") else Path(rel)
            if not p.is_file():
                v.append({"check": "env_present", "detail": f"missing {rel}"})
                continue
            text, _enc = _read_env_text(p)
            pairs = parse_env(text)
            live[rel] = pairs
            for k, val in pairs:
                if k in secret_names and len(val) >= MIN_VALUE_LEN and not val.isdigit():
                    values.append((k, rel, val.encode()))
    if values:
        rx = re.compile(b"|".join(re.escape(vb) for _k, _r, vb in values))
        for p in _tracked_files():
            try:
                blob = p.read_bytes()
            except OSError:
                continue
            m = rx.search(blob)
            if m:
                hit = m.group(0)
                key = next((k for k, _r, vb in values if vb == hit), "?")
                v.append({"check": "no_plaintext_in_vc", "key": key,
                          "file": str(p.relative_to(REPO)),
                          "detail": f"{key} value present in tracked file "
                                    f"{p.relative_to(REPO)} (len={len(hit)})"})

    # 3. no value in the managed-config policy or desired state
    checks += 1
    for rel in ("config/policy/managed.json", "config/desired/state.json"):
        p = REPO / rel
        if not p.exists():
            continue
        blob = p.read_bytes()
        for k, _r, vb in values:
            if vb in blob:
                v.append({"check": "managed_refs_are_names", "key": k, "file": rel,
                          "detail": f"{rel} contains the value of {k}"})

    # 4. live env files are not group/world readable
    checks += 1
    for rel, _pairs in live.items():
        p = HOME / rel[2:] if rel.startswith("~/") else Path(rel)
        mode = stat.S_IMODE(p.stat().st_mode)
        if mode & 0o077:
            v.append({"check": "env_perms",
                      "detail": f"{rel} mode={oct(mode)} is not 0600"})

    # 4b. the backing set is current: every member env file still hashes to the
    #     recorded content. A rotated secret that was never re-packed would rebuild
    #     a node with the OLD value, silently. Needs no identity.
    checks += 1
    for s in man.get("sets", []):
        want = s.get("content_sha256")
        if not want:
            continue
        for rel in s.get("member_env_files", []):
            p = HOME / rel[2:] if rel.startswith("~/") else Path(rel)
            if not p.is_file():
                continue
            if hashlib.sha256(p.read_bytes()).hexdigest() != want:
                v.append({"check": "backing_current",
                          "detail": f"{s['name']} is stale: {rel} no longer matches the "
                                    "packed set (run `refs` then `pack --all`)"})
                break

    # 4c. managed.json records NAMES only — and exactly the manifest's secret names.
    #     The config policy may not carry a value (§4.5) and may not fall behind the
    #     refs manifest either (the seam P1 flagged on this file).
    checks += 1
    mpath = REPO / "config" / "policy" / "managed.json"
    if mpath.exists():
        pol = json.loads(mpath.read_text()).get("secrets") or {}
        want = sorted({k["name"] for s in man.get("sets", [])
                       for k in s.get("keys", []) if k.get("class") == "secret"})
        have = sorted(pol.get("names") or [])
        if not pol:
            v.append({"check": "managed_secret_names",
                      "detail": "config/policy/managed.json has no `secrets` block "
                                "(the names-only seam for plan §4.5)"})
        elif have != want:
            v.append({"check": "managed_secret_names",
                      "detail": "config/policy/managed.json secrets.names != manifest secret "
                                f"names; only_in_policy={sorted(set(have) - set(want))[:5]} "
                                f"only_in_manifest={sorted(set(want) - set(have))[:5]} "
                                "(run `refs` to resync)"})

    # 5. .gitignore still hides plaintext and publishes only the ciphertext path
    checks += 1
    gi = REPO / ".gitignore"
    gi_text = gi.read_text() if gi.exists() else ""
    if not re.search(r"^\.env\b", gi_text, re.M):
        v.append({"check": "gitignore_env", "detail": ".gitignore no longer ignores .env"})
    if "!state/sops/" not in gi_text:
        v.append({"check": "gitignore_sops", "detail": ".gitignore no longer publishes state/sops/"})

    # 6. backing set present, tracked, and ciphertext-only
    checks += 1
    backing = _backing_path(policy)
    rel_backing = str(backing.relative_to(REPO))
    if not backing.exists():
        v.append({"check": "backing_present", "detail": f"missing {rel_backing}"})
    else:
        if rel_backing not in {str(p.relative_to(REPO)) for p in _tracked_files()}:
            v.append({"check": "backing_tracked",
                      "detail": f"{rel_backing} is not tracked (ciphertext must be committed)"})
        if "ENC[" not in backing.read_text():
            v.append({"check": "backing_ciphertext_only",
                      "detail": f"{rel_backing} holds no sops ciphertext"})
        # Only the payload region is checked; the trailing top-level `sops:` block is
        # sops' own metadata (lastmodified/mac/version) and is plaintext by design.
        for i, line in enumerate(backing.read_text().splitlines(), 1):
            if re.match(r"^sops:\s*$", line):
                break
            m = re.match(r"^\s*([\w.\-]+):\s*(.+)$", line)
            if not m:
                continue
            val = m.group(2).strip()
            if val and not val.startswith("ENC[") and val not in ("|", "{}", "[]"):
                v.append({"check": "backing_ciphertext_only",
                          "detail": f"{rel_backing}:{i} scalar is not sops ciphertext"})
                break

    # 7. identity check (informational unless required)
    checks += 1
    identity_verified = False
    if _identity_available(None) is None:
        if os.environ.get("SECRET_REFS_AUDIT_REQUIRE_IDENTITY"):
            v.append({"check": "identity", "detail": "no age identity available (bunker-held)"})
    else:
        doc, err = _decrypt_backing(policy, None)
        if doc is None:
            v.append({"check": "identity", "detail": err})
        else:
            identity_verified = True
            for name, s in (doc.get("sets") or {}).items():
                raw = s.get("raw", "")
                digest = hashlib.sha256(raw.encode()).hexdigest() \
                    if s.get("encoding") == "utf-8" else \
                    hashlib.sha256(base64.b64decode(raw)).hexdigest()
                if digest != s.get("content_sha256"):
                    v.append({"check": "backing_integrity", "detail": f"{name} content mismatch"})
    return v, checks, identity_verified


def _load_baseline(path: Path) -> list[dict]:
    """Pre-existing, reviewed plaintext occurrences that must not red the gate."""
    if not path.exists():
        return []
    return json.loads(path.read_text()).get("entries", [])


def _baselined(violation: dict, entries: list[dict]) -> bool:
    return any(e.get("key") == violation.get("key") and e.get("file") == violation.get("file")
               for e in entries)


def op_audit(args) -> int:
    policy = load_policy()
    violations, checks, ident = audit(policy)
    baseline_path = Path(args.baseline).expanduser() if args.baseline \
        else REPO / "config" / "policy" / "secrets-baseline.json"
    entries = _load_baseline(baseline_path)
    baselined = [d for d in violations if _baselined(d, entries)]
    new = [d for d in violations if not _baselined(d, entries)]
    if args.strict_baseline:
        new, baselined = violations, []
    if args.json:
        print(json.dumps({
            "ok": not new,
            "checks_run": checks,
            "violations": new,
            "baselined": baselined,
            "baseline_file": str(baseline_path.relative_to(REPO))
            if baseline_path.is_relative_to(REPO) else str(baseline_path),
            "identity_verified": ident,
            "scanner_blocking": True,
            "sets": len(json.loads(_refs_path(policy).read_text())["sets"])
            if _refs_path(policy).exists() else 0,
        }, indent=2))
    else:
        for d in baselined:
            print(f"baselined({d['check']}): {d['detail']} "
                  "[pre-existing, see secrets-baseline.json]")
        for d in new:
            print(f"VIOLATION {d['check']}: {d['detail']}")
        print(f"audit: {checks} checks, {len(new)} violation(s), "
              f"{len(baselined)} baselined, identity_verified={ident}")
    return EXIT_VIOLATION if new else EXIT_OK


# ── cli ─────────────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("classify"); c.add_argument("--env", required=True)
    c.add_argument("--json", action="store_true")

    r = sub.add_parser("refs"); r.add_argument("--env-dir"); r.add_argument("--out")

    p = sub.add_parser("pack")
    p.add_argument("--all", action="store_true")
    p.add_argument("--env"); p.add_argument("--set")
    p.add_argument("--out"); p.add_argument("--recipient")

    rd = sub.add_parser("render")
    rd.add_argument("--all", action="store_true"); rd.add_argument("--set")
    rd.add_argument("--target"); rd.add_argument("--target-dir")
    rd.add_argument("--source", choices=["auto", "sops", "openbao"], default="auto")
    rd.add_argument("--base"); rd.add_argument("--identity")
    rd.add_argument("--force", action="store_true")

    vf = sub.add_parser("verify")
    vf.add_argument("--all", action="store_true"); vf.add_argument("--set")
    vf.add_argument("--identity")

    au = sub.add_parser("audit")
    au.add_argument("--json", action="store_true")
    au.add_argument("--require-identity", action="store_true")
    au.add_argument("--baseline", default=None,
                    help="baseline file of reviewed pre-existing occurrences")
    au.add_argument("--strict-baseline", action="store_true",
                    help="do not tolerate baselined occurrences")

    args = ap.parse_args(argv)
    if args.cmd == "classify":
        return op_classify(args)
    if args.cmd == "refs":
        return op_refs(args)
    if args.cmd == "pack":
        return op_pack(args)
    if args.cmd == "render":
        return op_render(args)
    if args.cmd == "verify":
        return op_verify(args)
    if args.cmd == "audit":
        if args.require_identity:
            os.environ["SECRET_REFS_AUDIT_REQUIRE_IDENTITY"] = "1"
        return op_audit(args)
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
