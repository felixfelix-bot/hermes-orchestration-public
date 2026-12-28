#!/usr/bin/env python3
"""configctl.py — the single sanctioned writer for managed agent config.

Why: Hermes self-modifies config imperatively (`hermes config set` from the
Kalman/context governors, direct JSON/YAML writes), so live config was mutable
state with no desired-state source, no provenance, and no drift detection.

This tool makes managed config a *rendered artifact* of committed desired-state:

    propose("compression.threshold", 0.41)  -> desired-state + provenance ledger
    apply                                   -> live config := desired (idempotent)
    drift                                   -> live != desired  -> non-zero exit

Only keys listed in ``config/policy/managed.json`` may be written. Risk is
classified by ``config/policy/risk.json``: on divergence high-risk keys are
reverted (and PR'd), low-risk/adaptive keys may be adopted with a TTL+ledger.

P3 (plan §4.3) — ``propose`` is the complete publish path the self-modifiers
call, so no governor ever writes live config again:

  * **profile targets** (``profile.<name>``) are stored as a committed DELTA
    file (``config/desired/profiles/<name>.delta.yaml``) — one store per key, so
    the P1 file layer (which already renders base+delta into live) cannot report
    a phantom ``FILE_DRIFT`` for a value the key layer also claims;
  * **adaptive values** carry a TTL record in ``config/desired/adaptive_ttl.json``
    (``--expires HOURS|ISO``; low-risk defaults to
    ``risk.adaptive_ttl_default_hours``) recording the previous value, so a
    reconciler can expire the value back;
  * every accepted proposal is **auto-committed** (``--no-commit`` /
    ``CONFIGCTL_AUTOCOMMIT=0`` opt out) and appended to ``config/changes.jsonl``;
  * **high-risk values never land on the current branch**: they are committed on
    ``configctl/propose/<slug>`` and printed as a PR-ready handoff, leaving the
    caller's working tree and HEAD untouched;
  * the commit is built with git plumbing (temporary index + ``commit-tree``), so
    it never switches a branch under a running reconciler and never sweeps
    another agent's uncommitted work. Plumbing bypasses git hooks, so this tool
    runs its own value-level secret guard before publishing (configctl is the
    writer; the fleet's literal gate would otherwise never see these commits).

Commands:
    configctl.py list
    configctl.py drift   [--json] [--strict] [--target T]
    configctl.py files   [--json]
    configctl.py apply   [--dry-run] [--files-only|--keys-only]
    configctl.py seed    [--dry-run] [--target T]
    configctl.py propose --target T --key K --value V --actor A --reason R
                         [--risk auto|high|low] [--expires ISO|HOURS] [--no-commit]
    configctl.py commit  [--message M]
    configctl.py adopt   --target T --key K --actor A --reason R [--force]
    configctl.py revert  --target T --key K
    configctl.py clean-room [--json] [--render-only] [--allow-drift] [--keep DIR]
    configctl.py respond [--json] [--dry-run] [--no-commit] [--no-revert]
                         [--actor A] [--alert-always]

Exit codes: 0 committed/recorded, 1 drift/commit failed, 2 refused
(unmanaged/unknown target), 3 high-risk adopt refused, 4 PR-ready (high-risk
proposal on a branch), 5 cannot publish a high-risk proposal (no git work tree),
6 secret-shaped value.

An exit of 0 from ``propose`` means the value was RECORDED, not that a commit
exists: when the auto-commit fails the command says so on stderr and rewrites
the ledger entry to ``committed:false`` / ``commit:null``, so the ledger never
claims a commit that does not exist (``configctl commit`` publishes it later).
``publish`` moves a ref only with a compare-and-swap, so a reconciler that
commits in the meantime wins instead of being silently clobbered.

Ledger provenance: an entry records the commit the publish was based ON
(``commit`` = its parent) and the ref it landed on (``branch``), because a commit
cannot embed its own sha while carrying the entry that would name it. The pair
addresses the published commit exactly: ``git log <commit>..<branch>`` is one
commit per published proposal, and the entry is verifiable as the last line of
``HEAD:config/changes.jsonl``.

Tests: scripts/governance/test_configctl.py, test_configctl_files.py,
       test_configctl_propose.py
"""
from __future__ import annotations

import argparse
import calendar
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(os.environ.get("CONFIGCTL_REPO", Path(__file__).resolve().parents[2]))
CONFIG_DIR = REPO_ROOT / "config"
POLICY_DIR = CONFIG_DIR / "policy"
DESIRED_PATH = CONFIG_DIR / "desired" / "state.json"
LEDGER_PATH = CONFIG_DIR / "changes.jsonl"
TTL_PATH = CONFIG_DIR / "desired" / "adaptive_ttl.json"

# `profile.<name>` addresses one profile's config.yaml as a key-scoped target
# (the same name P1's file layer uses for the rendered base+delta doc).
PROFILE_TARGET_RE = re.compile(r"^profile\.([A-Za-z0-9][A-Za-z0-9._-]*)$")
PROPOSAL_REF_PREFIX = "configctl/propose/"

# Value-level guard. configctl publishes with git plumbing, which does not run
# the fleet's pre-commit hooks, so the writer itself has to refuse a
# secret-shaped value. Shapes only — the fleet's literal gate stays the
# authority for known-retired literals.
#
# Fail CLOSED, deliberately: the 64-char blob shape also matches a sha256 or a
# base64 digest, so a legitimate value can be refused. That costs one reviewed
# manual proposal (the same PR path a high-risk value takes anyway); the
# opposite error commits a key. There is no bypass flag. The refusal names the
# shape it matched and never echoes the value.
_SECRET_VALUE_SHAPES = (
    ("provider key (sk-...)", re.compile(r"(^|[^A-Za-z0-9_-])sk-[A-Za-z0-9]{20,}")),
    ("nostr secret key (nsec1...)",
     re.compile(r"nsec1[023456789acdefghjklmnpqrstuvwxyz]{20,}")),
    ("PEM private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("64-char blob (covers base64/hex digests too)",
     re.compile(r"\b[A-Za-z0-9+/]{64}\b")),
    ("hex-id.secret pair", re.compile(r"\b[0-9a-f]{32}\.[A-Za-z0-9]{10,}\b")),
    ("bearer token", re.compile(r"\bBearer [A-Za-z0-9._-]{20,}")),
)


# Sentinel: "the caller supplied no document". Distinct from ``None``, which
# means "the document was absent or unparseable" — a difference the clean-room
# comparator must see.
_UNSET = object()


# ── config loading ──────────────────────────────────────────────────────────
def _load_json(path: Path) -> dict:
    with open(path) as fh:
        return json.load(fh)


def load_policy() -> tuple[dict, dict]:
    return _load_json(POLICY_DIR / "managed.json"), _load_json(POLICY_DIR / "risk.json")


def load_desired() -> dict:
    if not DESIRED_PATH.exists():
        return {"version": 1, "entries": []}
    return _load_json(DESIRED_PATH)


def save_desired(state: dict) -> None:
    DESIRED_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = DESIRED_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(DESIRED_PATH)


def _ledger_home(path) -> str:
    """Rewrite an absolute HOME path to a ``~``-relative one for the ledger.

    The ledger is committed, and the repo home-path gate rejects NEW absolute
    home/host paths (historical exposure is grandfathered). configctl expands
    the live path, so a fresh apply_file entry would otherwise block the commit.
    """
    if path is None:
        return path
    home = os.path.expanduser("~").rstrip("/")
    p = str(path)
    if home and home != "~" and (p == home or p.startswith(home + "/")):
        return "~" + p[len(home):]
    return p


def append_ledger(entry: dict) -> None:
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LEDGER_PATH, "a") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


# ── P3 publish path (plan §4.3) ─────────────────────────────────────────────
# `propose` is the ONLY writer the self-modifiers call: it records the value in
# the committed desired state, stamps a TTL record for adaptive values, appends
# the provenance ledger, and publishes the result as ONE commit built with git
# plumbing (throwaway index + commit-tree). Plumbing means a governor can never
# switch a branch under a running reconciler and never sweeps another agent's
# staged or untracked work. High-risk values are published on
# `configctl/propose/<slug>` with the caller's HEAD and working tree untouched
# (PR-ready, exit 4).
#
# Ledger provenance: a commit cannot embed its own sha and the ledger entry
# rides inside the very commit it would have to name, so an entry records the
# commit the publish was based ON (`commit` = its parent) plus the ref it landed
# on (`branch`). The pair addresses the published commit exactly:
# `git log <commit>..<branch>` is one commit per published proposal, and the
# entry itself is verifiable as the last line of `HEAD:config/changes.jsonl`.
STATE_REL = str(DESIRED_PATH.relative_to(REPO_ROOT))
LEDGER_REL = str(LEDGER_PATH.relative_to(REPO_ROOT))
TTL_REL = str(TTL_PATH.relative_to(REPO_ROOT))
CONFIG_DIRS = ("config/desired", "config/changes.jsonl")
# How long a proposal of the same key by a DIFFERENT actor counts as a live
# collision (two governors driving one key inside one cron slot).
COLLISION_WINDOW_S = 3600


def _read_ledger_text() -> str | None:
    """The ledger text as it is on disk (None when the ledger does not exist)."""
    path = REPO_ROOT / LEDGER_REL
    return path.read_text() if path.exists() else None


def _ledger_entry(entry: dict, committed: bool, base: str | None,
                  branch: str | None) -> dict:
    return {"op": "propose", **entry, "committed": committed,
            "commit": base, "branch": branch}


def _collision_window_s() -> int:
    raw = os.environ.get("CONFIGCTL_COLLISION_WINDOW_S")
    if raw is None:
        return COLLISION_WINDOW_S
    try:
        return max(0, int(raw))
    except ValueError:
        return COLLISION_WINDOW_S


def _warn_collision(ledger_text: str | None, target: str, key: str,
                    actor: str | None) -> str | None:
    """Report a recent proposal of the same key by a DIFFERENT actor.

    ``compression_growth_governor`` and ``compression_cost_governor`` both drive
    ``compression.threshold`` from different signals, so inside one cron slot the
    second proposal overwrites the first. Arbitrating the two writers is a
    decision this tool does not own — a SILENT overwrite is what it does not
    accept. The collision goes to stderr and both actors are in the ledger, so
    the winner is auditable after the fact.
    """
    window = _collision_window_s()
    if window <= 0:
        return None
    now = int(time.time())
    others = []
    for line in ledger_lines(ledger_text):
        try:
            other = json.loads(line)
        except ValueError:
            continue
        if not isinstance(other, dict) or other.get("op") != "propose":
            continue
        if other.get("target") != target or other.get("key") != key:
            continue
        if actor is not None and other.get("actor") == actor:
            continue
        try:
            age = now - int(other.get("updated_at") or 0)
        except (TypeError, ValueError):
            continue
        if 0 <= age <= window:
            others.append(f"{other.get('actor') or 'unknown'} ({age}s ago)")
    if not others:
        return None
    message = (f"configctl: collision on {target}:{key} — also proposed by "
               f"{'; '.join(others)}; last writer wins (arbitration is a "
               f"separate decision; see {LEDGER_REL} for both actors)")
    print(message, file=sys.stderr)
    return message


def _git_env() -> dict:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "configctl")
    env.setdefault("GIT_AUTHOR_EMAIL", "configctl@localhost")
    env.setdefault("GIT_COMMITTER_NAME", env["GIT_AUTHOR_NAME"])
    env.setdefault("GIT_COMMITTER_EMAIL", env["GIT_AUTHOR_EMAIL"])
    return env


def _git(*args, input_text: str | None = None, env: dict | None = None):
    return subprocess.run(["git", *args], cwd=str(REPO_ROOT), input=input_text,
                          capture_output=True, text=True, env=env or _git_env())


def is_git_repo() -> bool:
    return _git("rev-parse", "--git-dir").returncode == 0


def head_sha() -> str | None:
    p = _git("rev-parse", "--verify", "HEAD")
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def current_branch() -> str | None:
    p = _git("rev-parse", "--abbrev-ref", "HEAD")
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def ref_sha(ref: str) -> str | None:
    p = _git("rev-parse", "--verify", ref)
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def git_show(rev, relpath: str) -> str | None:
    """The committed text of *relpath* at *rev* (None when absent/unreadable)."""
    if not rev:
        return None
    p = _git("show", f"{rev}:{relpath}")
    return p.stdout if p.returncode == 0 else None


def profile_name(target: str) -> str | None:
    """The profile a ``profile.<name>`` target addresses (None when malformed)."""
    m = PROFILE_TARGET_RE.match(target or "")
    return m.group(1) if m else None


def _hash_blob(text: str) -> str | None:
    p = _git("hash-object", "-w", "--stdin", input_text=text)
    sha = p.stdout.strip()
    return sha if p.returncode == 0 and sha else None


def publish(payload: dict, message: str, *, base: str | None = None,
            branch: str | None = None) -> str | None:
    """Publish ``{repo-relative path: full text}`` as ONE commit; return its sha.

    ``base`` is the commit the publish is applied to (default: HEAD). ``branch``
    publishes on that branch ref and leaves the working tree alone; otherwise the
    current branch moves and exactly the published paths are staged, so the tree
    is left clean without touching any other agent's index entries.
    """
    if not is_git_repo():
        return None
    if base is None:
        base = head_sha()
    fd, tmp_index = tempfile.mkstemp(prefix="configctl-index-")
    os.close(fd)
    os.unlink(tmp_index)          # let git create the index itself
    try:
        env = _git_env()
        env["GIT_INDEX_FILE"] = tmp_index
        r = _git("read-tree", base, env=env) if base else _git("read-tree", "--empty", env=env)
        if r.returncode:
            return None
        for rel, text in sorted(payload.items()):
            blob = _hash_blob(text)
            if not blob:
                return None
            r = _git("update-index", "--add", "--cacheinfo", f"100644,{blob},{rel}", env=env)
            if r.returncode:
                return None
        t = _git("write-tree", env=env)
        if t.returncode:
            return None
        tree = t.stdout.strip()
        args = ["commit-tree", tree]
        if base:
            args += ["-p", base]
        c = _git(*args, "-m", message)
        if c.returncode:
            return None
        sha = c.stdout.strip()
    finally:
        try:
            os.unlink(tmp_index)
        except OSError:
            pass
    if not sha:
        return None
    # Compare-and-swap (`git update-ref <ref> <new> <old>`): a ref that is no
    # longer at the commit this publish was built on makes the update FAIL
    # instead of orphaning whatever landed there in the meantime. Without CAS a
    # concurrent reconciler commit is silently replaced and its work is lost.
    if branch:
        ref = f"refs/heads/{branch}"
        have = ref_sha(ref)
        args = ["update-ref", ref, sha, have or ""]   # "" = must not exist
        if _git(*args).returncode:
            print(f"configctl: {ref} moved while publishing (nothing published)",
                  file=sys.stderr)
            return None
        return sha
    args = ["update-ref", "HEAD", sha] + ([base] if base else [])
    if _git(*args).returncode:
        print("configctl: HEAD moved while publishing (nothing published; "
              "re-run the proposal)", file=sys.stderr)
        return None
    # Keep the REAL index in step with the published paths. No GIT_INDEX_FILE on
    # purpose: the working tree already holds exactly this content, so `git
    # status` stays clean and no other agent's index entry is touched. Only the
    # paths this publish carried are re-pointed.
    for rel, text in sorted(payload.items()):
        blob = _hash_blob(text)
        if blob:
            _git("update-index", "--add", "--cacheinfo", f"100644,{blob},{rel}")
    return sha


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("", "0", "false", "no", "off")


def _write_text(rel: str, text: str) -> None:
    path = REPO_ROOT / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".configctl.tmp")
    tmp.write_text(text)
    tmp.replace(path)


def _yaml_load(text: str):
    from ruamel.yaml import YAML
    return YAML(typ="safe").load(text)


def _yaml_text(doc) -> str:
    from io import StringIO
    from ruamel.yaml import YAML
    y = YAML()
    y.preserve_quotes = True
    buf = StringIO()
    y.dump(doc, buf)
    return buf.getvalue()


def _state_text(state: dict) -> str:
    return json.dumps(state, indent=2, sort_keys=True) + "\n"


def _ttl_text(ttl: dict) -> str:
    return json.dumps(ttl, indent=2, sort_keys=True) + "\n"


def ledger_lines(text: str | None) -> list[str]:
    return [ln for ln in (text or "").splitlines() if ln.strip()]


def ledger_text_with(text: str | None, entry: dict) -> str:
    lines = ledger_lines(text)
    lines.append(json.dumps(entry, sort_keys=True))
    return "\n".join(lines) + "\n"


def parse_expires(spec) -> int | None:
    """``--expires`` -> epoch seconds. HOURS (int/float) or ISO-8601 (naive = UTC)."""
    if spec is None or spec == "":
        return None
    s = str(spec).strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return int(time.time() + float(s) * 3600)
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def secret_shaped(value) -> bool:
    return secret_shape_name(value) is not None


def secret_shape_name(value) -> str | None:
    """The NAME of the secret shape *value* matches (None when it is clean)."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    for name, pattern in _SECRET_VALUE_SHAPES:
        if pattern.search(text):
            return name
    return None


def propose_slug(target: str, key: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", f"{target}-{key}").strip("-.")[:120]


def delta_relpath(managed: dict, target: str) -> str | None:
    """The committed delta file for ``profile.<name>`` (one store per key)."""
    m = PROFILE_TARGET_RE.match(target or "")
    if not m:
        return None
    pc = managed.get("profile_config") or {}
    ddir = str(pc.get("deltas_dir") or "config/desired/profiles").rstrip("/")
    return f"{ddir}/{m.group(1)}.delta.yaml"


def load_ttl() -> dict:
    if not TTL_PATH.exists():
        return {"version": 1, "entries": []}
    try:
        doc = _load_json(TTL_PATH)
    except _parse_errors():
        return {"version": 1, "entries": []}
    return doc if isinstance(doc, dict) else {"version": 1, "entries": []}


def ttl_upsert(ttl: dict, rec: dict) -> None:
    entries = ttl.setdefault("entries", [])
    for i, e in enumerate(entries):
        if e.get("target") == rec["target"] and e.get("key") == rec["key"]:
            entries[i] = rec
            return
    entries.append(rec)


def ttl_prune(ttl: dict, target: str, key: str) -> int:
    entries = ttl.get("entries") or []
    before = len(entries)
    ttl["entries"] = [e for e in entries
                      if not (e.get("target") == target and e.get("key") == key)]
    return before - len(ttl["entries"])


def _flat_value(doc, key: str):
    try:
        return get_path(doc or {}, key)
    except _parse_errors() + (KeyError, TypeError):
        return None


def previous_value(managed: dict, target: str, key: str, delta_text: str | None):
    """The value this key effectively holds right now (delta override, else live).

    Recorded in the TTL record so a reconciler can expire an adaptive value back
    to what it replaced.
    """
    if PROFILE_TARGET_RE.match(target or ""):
        if delta_text:
            try:
                doc = _yaml_load(delta_text)
            except _parse_errors():
                doc = None
            if isinstance(doc, dict):
                cur = _flat_value(doc, key)
                if cur is not None:
                    return cur
        spec = profile_target_spec(managed, target)
        if not spec:
            return None
        try:
            live = read_doc(expand_live(spec["path"], _home()), "yaml")
        except _parse_errors():
            return None
        return _flat_value(live, key)
    spec = (managed.get("targets") or {}).get(target)
    if not spec:
        return None
    try:
        doc = read_target(resolve_target_path(managed, target), spec.get("format", "json"))
    except _parse_errors():
        return None
    return _flat_value(doc, key)


def _proposal_message(entry: dict) -> str:
    return (f"configctl: propose {entry['target']}:{entry['key']} = "
            f"{entry['value']!r} (risk={entry['risk']})\n\n"
            f"actor: {entry['actor']}\n"
            f"reason: {entry['reason']}\n")


# ── file-level desired state (P1 §4.1) ──────────────────────────────────────
# Key-scoped entries above cover individual managed keys. Whole-file targets
# (router registries, cron jobs, systemd drop-ins, board definitions, per-profile
# config) are covered by `file_targets` / `file_trees` / `profile_config` in
# managed.json: each target names the committed desired file AND the live file it
# renders to. `mode` decides how the two are compared:
#
#   exact    — desired doc must equal live doc (json/yaml semantically, i.e. key
#              order and whitespace are irrelevant; text is compared after
#              trailing-whitespace normalisation). Extra live keys are drift.
#   subset   — only the keys DECLARED in the desired doc are policy; extra live
#              keys are ignored (adaptive files a governor rewrites) and any
#              `ignore` globs are skipped too.
#   registry — per-file entries that live may legitimately add (kanban boards):
#              declared entries are compared field-by-field, live entries with no
#              desired counterpart are reported as UNDECLARED (informational).
#   cron     — jobs.desired.json compared against the cron store on
#              enabled/no_agent/script/schedule only (prompt/runtime fields are
#              not policy).
#
# `authority` decides the *response* to drift: `repo` = the committed file wins
# (drift fails the gate; `apply` renders desired -> live); `live` = the node
# wins (drift is reported as ADOPT_PENDING and only `adopt`/`seed` refreshes the
# repo copy, never a revert). `risk` gates `adopt` of an `authority=repo` target.
_IGNORE_LITERAL = ("updated_at", "last_checked", "samples_used", "p_amber_used_pct_raw")


def semantic_equal(a, b) -> bool:
    """Structural equality: key order and formatting are irrelevant, list order
    is significant, int/float are compared numerically (95 == 95.0)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(semantic_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(semantic_equal(x, y) for x, y in zip(a, b))
    return a == b


def normalized_text(text: str) -> str:
    """Strip trailing whitespace per line and trailing blank lines: systemd
    drop-ins and other text configs are compared on content, not cosmetics."""
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines) + "\n" if lines else ""


def flatten(obj, prefix: str = ""):
    """Yield (dotted.key, leaf) pairs; list indices become path segments."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from flatten(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from flatten(v, f"{prefix}.{i}" if prefix else str(i))
    else:
        yield prefix, obj


def is_ignored(key: str, patterns) -> bool:
    return any(key_matches(p, key) for p in (patterns or ()))


def key_is_managed(patterns, key: str) -> bool:
    return any(key_matches(p, key) for p in (patterns or ()))


def deep_merge(base, override):
    """Recursive merge used to render profile config = base + delta."""
    if not isinstance(base, dict) or not isinstance(override, dict):
        return override
    out = dict(base)
    for k, v in override.items():
        out[k] = deep_merge(out[k], v) if k in out else v
    return out


def expand_live(raw: str, home: str) -> Path:
    """Resolve a live path against CONFIGCTL_HOME.

    Every ``~/...`` root is remapped, not just ``~/.hermes``: the systemd tree
    lives at ``~/.config/systemd/user`` and a test/clean-room run must be able to
    point the whole surface at a scratch home."""
    if raw.startswith("~/.hermes"):
        raw = raw.replace("~/.hermes", os.path.join(home, ".hermes"), 1)
    elif raw.startswith("~/"):
        raw = os.path.join(home, raw[2:])
    else:
        raw = os.path.expanduser(raw)
    return Path(raw)


def read_doc(path: Path, fmt: str):
    """Read a json/yaml/text document; text comes back as a string."""
    if fmt == "text":
        return path.read_text() if path.exists() else None
    if not path.exists():
        return None
    if fmt == "json":
        return _load_json(path)
    from ruamel.yaml import YAML
    yaml = YAML(typ="safe")
    with open(path) as fh:
        return yaml.load(fh)


def write_doc(path: Path, fmt: str, doc) -> None:
    """Atomic write; text is written normalised (the comparison's own shape)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".configctl.tmp")
    if fmt == "text":
        tmp.write_text(doc if isinstance(doc, str) else str(doc))
    elif fmt == "json":
        tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
    else:
        from ruamel.yaml import YAML
        yaml = YAML()
        yaml.preserve_quotes = True
        with open(tmp, "w") as fh:
            yaml.dump(doc, fh)
    tmp.replace(path)


def _live_pattern(pattern: str, relpath: str) -> str:
    p = Path(relpath)
    return (pattern.replace("{relpath}", relpath)
                   .replace("{stem}", p.stem)
                   .replace("{name}", p.name))


def _stem_for_live(relpath_live: str) -> str:
    """Inverse of {stem}: the entity a live entry is keyed by (board slug for
    ``boards/<slug>/board.json``, file stem for a flat layout)."""
    p = Path(relpath_live)
    return p.parent.name if len(p.parts) > 1 else p.stem


def tree_entries(tree: dict, repo: Path, home: str):
    """Yield (name, desired_relpath, desired_path, live_path) for DECLARED files."""
    ddir = repo / tree["desired_dir"]
    live_dir = expand_live(tree["live_dir"], home)
    pattern = tree.get("live_pattern", "{relpath}")
    if not ddir.is_dir():
        return
    for f in sorted(ddir.rglob("*")):
        if not f.is_file() or f.name.endswith(".configctl.tmp"):
            continue
        relpath = str(f.relative_to(ddir))
        # A {stem}-keyed tree maps <entity>.<ext> -> <entity>/<live name>, so the
        # target name is the entity (board slug), not the file name.
        entity = Path(relpath).stem if "{stem}" in pattern else relpath
        yield (f"{tree['id']}:{entity}", relpath, str(Path(tree["desired_dir"]) / relpath),
               str(live_dir / _live_pattern(pattern, relpath)))


def tree_live_entries(tree: dict, repo: Path, home: str):
    """Yield (name, desired_relpath, desired_path, live_path) for LIVE files
    matching ``live_glob`` (bootstrap + undeclared detection).

    ``live_glob`` is a single pattern or a LIST of patterns: the real systemd
    tree needs ``*.service``/``*.timer`` AND ``*.d/*.conf`` drop-ins, and one
    glob cannot express both. Entries are de-duplicated and path-sorted so
    seeding is deterministic."""
    live_dir = expand_live(tree["live_dir"], home)
    globs = tree.get("live_glob")
    if isinstance(globs, str):
        globs = [globs]
    if not (globs and live_dir.is_dir()):
        return
    ddir_tpl = tree.get("desired_for_live", "{relpath}")
    matches: dict[str, Path] = {}
    for glob in globs:
        for f in live_dir.glob(glob):
            if f.is_file():
                matches[str(f.relative_to(live_dir))] = f
    for relpath_live in sorted(matches):
        f = matches[relpath_live]
        stem = _stem_for_live(relpath_live)
        desired_rel = (ddir_tpl.replace("{relpath}", relpath_live)
                                .replace("{stem}", stem)
                                .replace("{name}", f.name))
        name = f"{tree['id']}:{Path(desired_rel).stem if '{stem}' in (tree.get('live_pattern') or '') else desired_rel}"
        yield (name, desired_rel, str(Path(tree["desired_dir"]) / desired_rel), str(f))


def load_file_specs(repo: Path, home: str, managed: dict | None = None) -> dict:
    """Expand managed.json's file_targets/file_trees/profile_config into a flat
    {name: spec} map. Desired paths are repo-relative; live paths are absolute.

    Trees also register a ``<id>`` root spec so ``seed`` can bootstrap a tree
    whose desired directory is still empty (live is the only source then)."""
    if managed is None:
        managed, _ = load_policy()
    specs: dict[str, dict] = {}

    for name, spec in (managed.get("file_targets") or {}).items():
        specs[name] = {**spec, "name": name, "kind": "file",
                       "live": str(expand_live(spec["live"], home))}

    for tid, tree in (managed.get("file_trees") or {}).items():
        tree = {**tree, "id": tid}
        specs[tid] = {**tree, "name": tid, "kind": "tree-root",
                      "live": str(expand_live(tree["live_dir"], home))}
        for name, relpath, dpath, lpath in tree_entries(tree, repo, home):
            specs[name] = {**tree, "name": name, "kind": "tree",
                           "live_dir": str(expand_live(tree["live_dir"], home)),
                           "desired": dpath, "live": lpath, "desired_relpath": relpath}

    pc = managed.get("profile_config") or {}
    if pc:
        ddir = repo / pc["deltas_dir"]
        base_path = repo / pc["base"]
        base = read_doc(base_path, "yaml") if base_path.exists() else {}
        specs["profile_config"] = {**pc, "name": "profile_config", "kind": "profile-root",
                                   "live": str(expand_live(pc["live_dir"], home))}
        if ddir.is_dir():
            for f in sorted(ddir.glob("*.delta.yaml")):
                pname = f.name[: -len(".delta.yaml")]
                delta = read_doc(f, "yaml") or {}
                delta.pop("profile", None)
                rendered = deep_merge(base or {}, delta)
                specs[f"profile.{pname}"] = {
                    **pc, "name": f"profile.{pname}", "kind": "profile",
                    "mode": "subset", "format": "yaml",
                    "managed_keys": pc.get("managed_keys") or ["**"],
                    "rendered": rendered,
                    "desired": str(Path(pc["deltas_dir"]) / f.name),
                    "live": str(expand_live(pc["live_dir"], home) / pname / "config.yaml"),
                    "base": pc["base"],
                }
    return specs


_PROFILE_SENTINEL = object()


def _profile_flat(doc, managed: dict, mkeys: list) -> dict:
    """A live profile config reduced to its MANAGED keys only.

    The deny_patterns sweep is deliberately applied here as well as in
    ``is_managed``: a broad ``model.*`` managed pattern must never drag a
    ``model.api_key`` into the repo."""
    deny = managed.get("deny_patterns") or []
    out = {}
    for key, value in flatten(doc or {}):
        if any(key_matches(p, key) for p in deny):
            continue
        if not key_is_managed(mkeys, key):
            continue
        out[key] = value
    return out


def profile_live_state(pc: dict, managed: dict, home: str) -> tuple[dict, dict]:
    """({profile: {flat managed key: value}}, {profile: unreadable_live report}).

    A live profile ``config.yaml`` is written by the profile's own gateway, so it
    can be torn (ruamel ScannerError) at the moment a scan reads it. The profile
    is skipped and reported instead of raising: one unparseable profile must not
    abort the whole ``drift``/``seed`` run — the same degrade ``file_diffs``
    applies to a declared file target.
    """
    live_dir = expand_live(pc["live_dir"], home)
    if not live_dir.is_dir():
        return {}, {}
    glob = pc.get("live_glob") or "*/config.yaml"
    mkeys = pc.get("managed_keys") or ["**"]
    out, unreadable = {}, {}
    for f in sorted(live_dir.glob(glob)):
        if not f.is_file():
            continue
        try:
            doc = read_doc(f, "yaml")
        except _parse_errors() as exc:
            name = f.parent.name
            unreadable[name] = {"target": f"profile.{name}", "kind": "unreadable_live",
                                "live_path": str(f),
                                "actual": f"{exc.__class__.__name__}: {exc}"}
            continue
        out[f.parent.name] = _profile_flat(doc, managed, mkeys)
    return out, unreadable


def profile_live_entries(pc: dict, managed: dict, home: str) -> dict:
    """{profile: {flat managed key: value}} for every READABLE live profile."""
    return profile_live_state(pc, managed, home)[0]


def undeclared_profiles(pc: dict, managed: dict, repo: Path, home: str) -> list[dict]:
    """Live profiles with no committed delta (a roster that grows at runtime).

    Informational only, exactly like a live-only board: a worker that spins up a
    per-PR profile router must not turn nightly drift red. A profile whose live
    config cannot be parsed is the exception — it is returned as
    ``unreadable_live`` drift (broken live state, not a roster addition)."""
    per, unreadable = profile_live_state(pc, managed, home)
    reports = list(unreadable.values())
    if not pc.get("report_undeclared"):
        return reports
    ddir = repo / pc["deltas_dir"]
    declared = {f.name[: -len(".delta.yaml")] for f in ddir.glob("*.delta.yaml")} \
        if ddir.is_dir() else set()
    live_dir = expand_live(pc["live_dir"], home)
    return reports + [{"target": f"profile.{name}", "kind": "undeclared",
                       "live_path": str(live_dir / name / "config.yaml")}
                      for name in sorted(per)
                      if name not in declared]


def _modal(values: list):
    """The most common value; ties break deterministically on its JSON shape."""
    counts: dict[str, tuple[int, object]] = {}
    for v in values:
        k = json.dumps(v, sort_keys=True, default=str)
        n, orig = counts.get(k, (0, v))
        counts[k] = (n + 1, orig)
    best = sorted(counts.items(), key=lambda kv: (-kv[1][0], kv[0]))[0]
    return best[1][1]


def seed_profiles(pc: dict, managed: dict, repo: Path, home: str,
                  dry_run: bool = False) -> tuple[int, int]:
    """Materialise the template+deltas model from live. -> (written, unreadable).

    ``base/config.yaml`` holds only keys present in EVERY live profile (with the
    modal value) so that render(base, delta) reproduces each profile exactly --
    a base carrying a key some profile lacks would read as ``missing_key`` drift
    the moment it is rendered. Each delta holds that profile's deviations.

    A live profile config that does not parse is skipped and counted, never
    silently treated as "no keys": the remaining profiles are still seeded and
    the caller exits non-zero, exactly like ``op_seed`` does for a torn file
    target."""
    per, unreadable = profile_live_state(pc, managed, home)
    for name in sorted(unreadable):
        rep = unreadable[name]
        print(f"[error] profile.{name}: unreadable live {rep['live_path']} "
              f"({rep['actual']}) — skipped", file=sys.stderr)
    failures = len(unreadable)
    if not per:
        print(f"[skip] profile_config: no live profile configs under {pc['live_dir']}")
        return 0, failures
    common = set.intersection(*[set(v) for v in per.values()])
    base_flat = {k: _modal([per[n][k] for n in per]) for k in sorted(common)}
    base_doc: dict = {}
    for k, v in base_flat.items():
        set_path(base_doc, k, v)
    written = 0
    if dry_run:
        print(f"[dry] seed profile_config base <- {len(base_flat)} shared keys "
              f"({len(per)} profiles)")
        for name in sorted(per):
            print(f"[dry] seed profile.{name} -> {pc['deltas_dir']}/{name}.delta.yaml")
        return 1 + len(per), failures   # "would write" count: dry-run is not a no-op
    write_doc(repo / pc["base"], "yaml", base_doc)
    append_ledger({"op": "seed_file", "target": "profile_config",
                   "desired": pc["base"], "live": pc["live_dir"],
                   "keys": len(base_flat), "profiles": len(per)})
    written += 1
    for name in sorted(per):
        delta = {k: v for k, v in per[name].items()
                 if base_flat.get(k, _PROFILE_SENTINEL) != v}
        doc: dict = {"profile": name}
        for k, v in sorted(delta.items()):
            set_path(doc, k, v)
        rel = str(Path(pc["deltas_dir"]) / f"{name}.delta.yaml")
        write_doc(repo / rel, "yaml", doc)
        written += 1
    print(f"configctl: seeded profile_config base + {len(per)} deltas")
    return written, failures



def _parse_errors() -> tuple:
    """Exception types meaning "this document is not parseable".

    ruamel's YAMLError is not a ValueError, so it is resolved lazily (importing
    ruamel is expensive and optional for json-only targets).
    """
    types = [ValueError, OSError]
    try:
        from ruamel.yaml.error import YAMLError
        types.append(YAMLError)
    except Exception:  # pragma: no cover - ruamel present wherever yaml is used
        pass
    return tuple(types)


def file_diffs(spec: dict, repo: Path, home: str, desired_doc=_UNSET) -> list[dict]:
    """Compare one file target's desired state against live.

    A live file that exists but does not parse is reported as
    ``unreadable_live`` drift instead of raising: live files are written by
    governors, and a torn write (verified on this host 2026-09-23:
    ``~/.hermes/bot/adaptive_max_in_progress.json`` is not valid JSON) used to
    abort the whole inventory/seed run with a bare traceback, so no other
    surface could even be inspected.
    """
    try:
        return _file_diffs(spec, repo, home, desired_doc)
    except _parse_errors() as exc:
        return [{"target": spec["name"], "kind": "unreadable_live",
                 "live_path": spec.get("live"), "desired": spec.get("desired"),
                 "actual": f"{exc.__class__.__name__}: {exc}"}]


def _file_diffs(spec: dict, repo: Path, home: str, desired_doc=_UNSET) -> list[dict]:
    """Compare one file target's desired state against live.

    ``desired_doc`` overrides the desired side (P4 clean-room: compare the
    RENDERED config against live instead of the repo's source document).
    """
    name, mode = spec["name"], spec.get("mode", "exact")
    desired_path = repo / spec["desired"]
    live_path = Path(spec["live"])
    fmt = spec.get("format", "json")
    ignore = list(spec.get("ignore") or [])
    out: list[dict] = []

    # ``missing_live: skip`` marks a surface that legitimately may not exist on
    # this host (a retired router file, a delta for a profile that was retired):
    # absent live is not drift, it is out of scope. Without it, a missing live
    # file is reported so the gate can see a half-applied host.
    if spec.get("missing_live") == "skip" and not live_path.exists():
        return out

    if mode == "cron":
        want = read_doc(desired_path, "json") if desired_doc is _UNSET else desired_doc
        if want is None:
            return [{"target": name, "kind": "no_desired", "live_path": str(live_path)}]
        live = read_doc(live_path, "json")
        if live is None:
            return [{"target": name, "kind": "missing_live", "live_path": str(live_path)}]
        jobs = live.get("jobs", live) if isinstance(live, dict) else live
        by_id = {j.get("id"): j for j in jobs if isinstance(j, dict)}
        for jid, w in (want.get("jobs") or {}).items():
            job = by_id.get(jid)
            if job is None:
                out.append({"target": name, "kind": "missing_job", "key": jid,
                            "desired": w.get("name"), "actual": None})
                continue
            want_fields = {"enabled": bool(w.get("enabled", True)),
                           "no_agent": bool(w.get("no_agent", False))}
            if "script" in w:
                want_fields["script"] = w["script"]
            if "schedule" in w:
                sched = w["schedule"]
                want_fields["schedule.expr"] = (sched.get("expr") if isinstance(sched, dict)
                                                else sched)
            for field, wv in want_fields.items():
                live_v = get_path(job, field)
                if field == "schedule.expr":
                    live_v = get_path(job, "schedule.expr")
                if not semantic_equal(live_v, wv):
                    out.append({"target": name, "kind": "job_field", "key": f"{jid}:{field}",
                                "desired": wv, "actual": live_v})
        return out

    if desired_doc is not _UNSET:
        want_doc = desired_doc
    elif spec.get("rendered") is not None:
        want_doc = spec["rendered"]
    else:
        want_doc = read_doc(desired_path, fmt)
    if want_doc is None:
        return [{"target": name, "kind": "no_desired", "live_path": str(live_path)}]

    live_doc = read_doc(live_path, fmt)
    if live_doc is None:
        return [{"target": name, "kind": "missing_live", "live_path": str(live_path)}]

    if mode == "exact":
        if fmt == "text":
            if normalized_text(want_doc) != normalized_text(live_doc):
                out.append({"target": name, "kind": "content",
                            "desired": spec["desired"], "actual": str(live_path)})
        elif not semantic_equal(want_doc, live_doc):
            out.append({"target": name, "kind": "content",
                        "desired": spec["desired"], "actual": str(live_path)})
        return out

    # subset / registry: only declared keys are policy
    managed_keys = spec.get("managed_keys")
    live_flat = dict(flatten(live_doc))
    seen_list_roots: set = set()
    for key, wv in flatten(want_doc):
        if is_ignored(key, ignore):
            continue
        if managed_keys and not key_is_managed(managed_keys, key):
            continue
        # A managed LIST is compared/replaced atomically at its root: flatten()
        # emits a leaf per index, but subset apply cannot delete trailing
        # indices, so index-wise policy would silently keep a superset list.
        root = _list_root(key)
        if root != key and isinstance(get_path(want_doc, root), list):
            if root in seen_list_roots:
                continue
            seen_list_roots.add(root)
            want_list = get_path(want_doc, root)
            live_list = get_path(live_doc, root)
            if live_list is None:
                out.append({"target": name, "kind": "missing_key", "key": root,
                            "desired": want_list, "actual": None})
            elif not semantic_equal(live_list, want_list):
                out.append({"target": name, "kind": "key", "key": root,
                            "desired": want_list, "actual": live_list})
            continue
        if key not in live_flat:
            out.append({"target": name, "kind": "missing_key", "key": key,
                        "desired": wv, "actual": None})
        elif not semantic_equal(live_flat[key], wv):
            out.append({"target": name, "kind": "key", "key": key,
                        "desired": wv, "actual": live_flat[key]})
    return out


def undeclared_entries(specs: dict, spec: dict, repo: Path, home: str) -> list[dict]:
    """Live entries a tree's desired dir does not declare (boards created at
    runtime). Informational only — never a drift failure."""
    if not (spec.get("report_undeclared") and spec.get("live_glob")):
        return []
    declared = {s["desired"] for s in specs.values() if s.get("kind") == "tree"}
    out = []
    for name, _rel, dpath, lpath in tree_live_entries(spec, repo, home):
        if dpath not in declared:
            out.append({"target": name, "kind": "undeclared", "live_path": lpath})
    return out


def undeclared_cron(spec: dict, repo: Path, home: str) -> list[dict]:
    """Live cron jobs the desired file does not declare.

    The live roster (185 jobs and growing, created/paused by the fleet) is far
    wider than the declared scheduling policy, so this is reported as ONE
    summary entry (the full id list rides in --json) and never fails the gate.

    The cron store is the most frequently rewritten file in the fleet, so a torn
    ``jobs.json`` is expected: it degrades to ``unreadable_live`` drift instead
    of killing the run (the nightly gate runs full ``drift`` unattended)."""
    if not spec.get("report_undeclared") or spec.get("mode") != "cron":
        return []
    want = read_doc(repo / spec["desired"], "json") or {}
    try:
        raw = read_doc(Path(spec["live"]), "json")
    except _parse_errors() as exc:
        return [{"target": spec["name"], "kind": "unreadable_live",
                 "live_path": spec["live"],
                 "actual": f"{exc.__class__.__name__}: {exc}"}]
    if not isinstance(raw, dict):
        return []
    declared = set((want.get("jobs") or {}).keys())
    jobs = raw.get("jobs", raw)
    if not isinstance(jobs, list):
        return []
    extra = sorted(str(j["id"]) for j in jobs
                   if isinstance(j, dict) and isinstance(j.get("id"), str)
                   and j["id"] not in declared)
    if not extra:
        return []
    return [{"target": spec["name"], "kind": "undeclared", "count": len(extra),
             "jobs": extra}]


def _selected(name: str, targets) -> bool:
    if not targets:
        return True
    tid = name.split(":")[0]
    return any(t in (name, tid) or name.startswith(t + ":") for t in targets)


def _merge_scan_entry(entry: dict, drift: list, undecl: list) -> None:
    """Route a scan-path entry into the drift or undeclared bucket.

    An ``unreadable_live`` report is drift — a live file that exists but cannot
    be parsed is broken state, exactly as ``file_diffs`` reports it — unless the
    declared-file sweep already reported the same target, in which case it is a
    duplicate of that line."""
    if entry.get("kind") == "unreadable_live":
        if not any(d["target"] == entry["target"] and d.get("kind") == "unreadable_live"
                   for d in drift):
            drift.append(entry)
    else:
        undecl.append(entry)


def compute_file_state(specs: dict, repo: Path, home: str, targets=None):
    """Return (file_drift, adopt_pending, undeclared) for the selected specs."""
    drift, pending, undecl = [], [], []
    for name, spec in sorted(specs.items()):
        if spec.get("kind") in ("tree-root", "profile-root") or not _selected(name, targets):
            continue
        diffs = file_diffs(spec, repo, home)
        if not diffs:
            continue
        if spec.get("authority", "repo") == "live":
            pending.extend(diffs)
        else:
            drift.extend(diffs)
    seen_undecl = set()
    for spec in specs.values():
        if spec.get("kind") != "tree-root" or not _selected(spec["name"], targets):
            continue
        tid = spec["name"].split(":")[0]
        if tid in seen_undecl:
            continue
        seen_undecl.add(tid)
        undecl.extend(undeclared_entries(specs, spec, repo, home))
    managed, _ = load_policy()
    for spec in specs.values():
        if spec.get("kind") != "profile-root" or not _selected(spec["name"], targets):
            continue
        for entry in undeclared_profiles(spec, managed, repo, home):
            _merge_scan_entry(entry, drift, undecl)
    for name, spec in sorted(specs.items()):
        if spec.get("mode") == "cron" and _selected(name, targets):
            for entry in undeclared_cron(spec, repo, home):
                _merge_scan_entry(entry, drift, undecl)
    return drift, pending, undecl


# ── pure helpers (unit-tested) ──────────────────────────────────────────────
def key_matches(pattern: str, key: str) -> bool:
    """fnmatch over a dotted key path where `*` stays within a segment and
    `**` spans segments."""
    if pattern in ("**", "*"):
        return pattern == "**" or "." not in key
    rx = re.escape(pattern)
    rx = rx.replace(r"\*\*", "\x00")   # placeholder
    rx = rx.replace(r"\*", "[^.]*")
    rx = rx.replace("\x00", ".*")
    return re.fullmatch(rx, key) is not None


def profile_target_spec(managed: dict, target: str) -> dict | None:
    """``profile.<name>`` -> a key-scoped spec for ``~/.hermes/profiles/<name>``.

    The pattern is strict on purpose: the name becomes a filesystem path, so a
    traversal attempt (``profile.../x``, ``profile.a/b``) must resolve to
    nothing rather than to a file outside ~/.hermes/profiles.
    """
    m = PROFILE_TARGET_RE.match(target or "")
    if not m:
        return None
    name = m.group(1)
    if name in (".", "..") or ".." in name or "/" in name or name.endswith("."):
        return None
    pc = managed.get("profile_config") or {}
    return {
        "name": target,
        "path": f"~/.hermes/profiles/{name}/config.yaml",
        "format": "yaml",
        "profile": name,
        "managed_keys": list(pc.get("managed_keys") or ["model.*", "compression.**",
                                                        "agent.max_turns"]),
    }


def target_spec(managed: dict, target: str) -> dict | None:
    """The spec for a target: a static ``managed.targets`` entry or a dynamic
    per-profile target. ``None`` means unmanageable."""
    spec = (managed.get("targets") or {}).get(target)
    if spec is not None:
        return spec
    return profile_target_spec(managed, target)


def managed_patterns(managed: dict, target: str) -> list:
    pats = (managed.get("managed_keys") or {}).get(target)
    if pats:
        return list(pats)
    spec = target_spec(managed, target)
    return list((spec or {}).get("managed_keys") or [])


def is_managed(managed: dict, target: str, key: str) -> bool:
    # Never manage secret-bearing keys, even if a broad pattern would match.
    for p in managed.get("deny_patterns") or []:
        if key_matches(p, key):
            return False
    pats = managed_patterns(managed, target)
    if not pats:
        return False
    return any(key_matches(p, key) for p in pats)



def classify_risk(risk: dict, target: str, key: str) -> str:
    for p in risk.get("low_risk_patterns") or []:
        if key_matches(p, key):
            return "low"
    for p in risk.get("high_risk_patterns") or []:
        if key_matches(p, key):
            return "high"
    return risk.get("default_risk", "high")


def get_path(doc, key: str):
    cur = doc
    for part in key.split("."):
        if isinstance(cur, list):
            idx = int(part)
            cur = cur[idx]
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
        if cur is None:
            return None
    return cur


def _list_root(key: str) -> str:
    """The root path of a flattened LIST leaf (``a.b.2`` -> ``a.b``).

    configctl treats a managed list atomically at its root: ``flatten`` emits a
    leaf per index, but a subset apply cannot remove trailing indices, so
    index-wise policy would silently leave a superset list live."""
    parts = key.split(".")
    while len(parts) > 1 and parts[-1].isdigit():
        parts.pop()
    return ".".join(parts)


def set_path(doc, key: str, value) -> None:
    parts = key.split(".")
    cur = doc
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def resolve_target_path(target_cfg: dict, target: str) -> Path:
    spec = target_spec(target_cfg, target)
    if not spec:
        raise KeyError(f"unknown target {target!r}")
    raw = spec["path"]
    home = os.environ.get("CONFIGCTL_HOME") or os.path.expanduser("~")
    if raw.startswith("~/.hermes"):
        raw = raw.replace("~/.hermes", os.path.join(home, ".hermes"), 1)
    else:
        raw = os.path.expanduser(raw)
    return Path(raw)


def read_target(path: Path, fmt: str):
    if not path.exists():
        return {}
    if fmt == "json":
        return _load_json(path)
    from ruamel.yaml import YAML
    yaml = YAML()
    with open(path) as fh:
        return yaml.load(fh) or {}


def write_target(path: Path, fmt: str, doc) -> None:
    if fmt == "json":
        path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
        return
    from ruamel.yaml import YAML
    yaml = YAML()
    yaml.preserve_quotes = True
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as fh:
        yaml.dump(doc, fh)
    tmp.replace(path)


def compute_drift(entries: list[dict], target_cfg: dict) -> list[dict]:
    """Return [{target,key,desired,actual}] for every entry whose live value
    differs from desired-state (or whose target/key can't be read)."""
    out = []
    for e in entries:
        try:
            path = resolve_target_path(target_cfg, e["target"])
            spec = target_spec(target_cfg, e["target"]) or {}
            doc = read_target(path, spec.get("format", "json"))
            actual = get_path(doc, e["key"])
        except Exception as exc:  # noqa: BLE001
            out.append({**e, "actual": None, "error": str(exc)})
            continue
        if actual != e.get("value"):
            out.append({**e, "actual": actual})
    return out


# ── operations ──────────────────────────────────────────────────────────────
def _repo() -> Path:
    return REPO_ROOT


def _home() -> str:
    return os.environ.get("CONFIGCTL_HOME") or os.path.expanduser("~")


def _load_yaml_rt(path: Path):
    from ruamel.yaml import YAML
    y = YAML()
    y.preserve_quotes = True
    if not path.exists():
        return {}
    with open(path) as fh:
        return y.load(fh) or {}


def _dump_yaml_rt(path: Path, doc) -> None:
    from ruamel.yaml import YAML
    y = YAML()
    y.preserve_quotes = True
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".configctl.tmp")
    with open(tmp, "w") as fh:
        y.dump(doc, fh)
    tmp.replace(path)


def _upsert_entry(state: dict, entry: dict) -> None:
    entries = state.setdefault("entries", [])
    for i, e in enumerate(entries):
        if e["target"] == entry["target"] and e["key"] == entry["key"]:
            entries[i] = entry
            return
    entries.append(entry)


def _cron_projection(live) -> dict:
    """Reduce a live cron store to the DECLARATIVE desired shape.

    jobs.json is not config: it carries prompts, delivery history, run status and
    other runtime state, and the fleet's prompts have historically embedded
    credentials. Only the scheduling contract (id -> name/enabled/no_agent/
    script/schedule) may ever be committed, so seeding a cron target can never
    copy a prompt into version control."""
    jobs = live.get("jobs", live) if isinstance(live, dict) else live
    out = {}
    for job in jobs or []:
        if not isinstance(job, dict) or not job.get("id"):
            continue
        want = {"name": job.get("name"),
                "enabled": bool(job.get("enabled", True)),
                "no_agent": bool(job.get("no_agent", False))}
        if job.get("script"):
            want["script"] = job["script"]
        if job.get("schedule") is not None:
            want["schedule"] = job["schedule"]
        elif job.get("schedule_display"):
            want["schedule"] = job["schedule_display"]
        out[job["id"]] = want
    return {"jobs": out}


def _cron_adapter():
    """The cron desired-state applier that owns the jobs.json write path."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fleet"))
    import apply_cron_desired_state as acds  # noqa: PLC0415
    return acds


def _apply_file(spec: dict, repo: Path) -> list[dict]:
    """Render desired -> live for one file target. Returns the applied diffs."""
    diffs = file_diffs(spec, repo, _home())
    if not diffs:
        return []
    mode = spec.get("mode", "exact")
    fmt = spec.get("format", "json")
    lpath = Path(spec["live"])
    dpath = repo / spec["desired"]

    if mode == "cron":
        want = read_doc(dpath, "json") or {}
        try:
            jobs = read_doc(lpath, "json")
        except _parse_errors() as exc:
            # Defence in depth: op_apply already skips an unreadable target, and
            # this branch must never write a store it cannot read (applying a
            # desired state onto a torn roster would drop every live job).
            print(f"[skip] {spec['name']}: unreadable live {lpath} "
                  f"({exc.__class__.__name__}: {exc}) — not applying", file=sys.stderr)
            return []
        if jobs is None:
            return diffs
        changes = _cron_adapter().apply_desired(want, jobs)
        if changes:
            write_doc(lpath, "json", jobs)
        return diffs

    # A live file that does not exist yet IS actionable: apply's contract is to
    # converge desired -> live, and materialising a newly declared surface is the
    # whole point of the authority=repo / mode=exact surfaces (the systemd tree
    # included). ``missing_live`` used to fall through the filter below, so apply
    # printed "[apply] <target>:missing_live <- desired", counted the change and
    # wrote a ledger row, while writing NOTHING -- a brand-new managed file could
    # never be created, and the false success hid it. Verified live 2026-10-10:
    # agentmemory.service and codex-quota-bridge.{service,timer} were all
    # reported applied at rc=0 and none of them existed on disk.
    #
    # With no live file there is nothing to reconcile against, so the desired
    # document IS the complete document and is rendered verbatim, for every mode.
    missing = [d for d in diffs if d.get("kind") == "missing_live"]
    if missing:
        if spec.get("missing_live") == "skip":
            return []               # legitimately absent on this host (see _file_diffs)
        want = spec.get("rendered")
        if want is None:
            want = read_doc(dpath, fmt)
        if want is None:
            return []               # no desired doc to render: nothing to write
        write_doc(lpath, fmt, normalized_text(want) if fmt == "text" else want)
        return missing

    actionable = [d for d in diffs if d["kind"] in ("content", "key", "missing_key")]
    if not actionable:
        return []
    if mode == "exact":
        want = spec.get("rendered")
        if want is None:
            want = read_doc(dpath, fmt)
        write_doc(lpath, fmt, normalized_text(want) if fmt == "text" else want)
        return actionable
    doc = _load_yaml_rt(lpath) if fmt == "yaml" else (read_doc(lpath, fmt) or {})
    for d in actionable:
        set_path(doc, d["key"], d["desired"])
    if fmt == "yaml":
        _dump_yaml_rt(lpath, doc)
    else:
        write_doc(lpath, fmt, doc)
    return actionable


def _desired_from_live(spec: dict, repo: Path, seed: bool) -> tuple:
    """Build the desired doc from live (adopt/seed). Returns (path, doc) or None."""
    mode = spec.get("mode", "exact")
    fmt = spec.get("format", "json")
    lpath = Path(spec["live"])
    dpath = repo / spec["desired"]
    if not lpath.exists():
        return None
    if mode == "cron":
        return (dpath, _cron_projection(read_doc(lpath, "json") or {}))
    if mode == "exact":
        doc = read_doc(lpath, fmt)
        return (dpath, normalized_text(doc) if fmt == "text" else doc)

    live = read_doc(lpath, fmt) or {}
    current = None if seed else (read_doc(dpath, fmt) if dpath.exists() else None)
    ignore = list(spec.get("ignore") or [])
    mkeys = spec.get("managed_keys")
    live_flat = dict(flatten(live))
    if current is not None:
        declared = [k for k, _ in flatten(current)]
    else:
        declared = [k for k in live_flat
                    if not is_ignored(k, ignore) and (not mkeys or key_is_managed(mkeys, k))]
    doc = current if current is not None else {}
    for k in declared:
        if k in live_flat:
            set_path(doc, k, live_flat[k])
    return (dpath, doc)


def op_files(as_json: bool = False) -> int:
    specs = load_file_specs(REPO_ROOT, _home())
    rows = []
    for name, spec in sorted(specs.items()):
        if spec.get("kind") == "tree-root":
            declared = len([1 for n in specs if n.startswith(name + ":")])
            glob = spec.get("live_glob") or "*"
            # live_glob is a string OR a list (systemd needs *.service + *.d/*.conf).
            globs = ",".join(glob) if isinstance(glob, list) else glob
            rows.append({"target": name, "mode": f"tree({spec.get('mode', 'exact')})",
                         "format": spec.get("format"),
                         "authority": spec.get("authority", "repo"),
                         "risk": spec.get("risk", "high"),
                         "desired": spec["desired_dir"] + "/**",
                         "live": spec["live"] + "/" + globs,
                         "desired_exists": True,
                         "live_exists": Path(spec["live"]).exists(),
                         "declared": declared})
            continue
        if spec.get("kind") == "profile-root":
            declared = len([1 for n in specs if n.startswith("profile.")])
            rows.append({"target": name, "mode": "profiles(base+delta)",
                         "format": "yaml",
                         "authority": spec.get("authority", "repo"),
                         "risk": spec.get("risk", "high"),
                         "desired": spec["base"] + " + " + spec["deltas_dir"] + "/*.delta.yaml",
                         "live": spec["live"] + "/<profile>/config.yaml",
                         "desired_exists": True,
                         "live_exists": Path(spec["live"]).exists(),
                         "declared": declared})
            continue
        rows.append({"target": name, "mode": spec.get("mode", "exact"),
                     "format": spec.get("format"), "authority": spec.get("authority", "repo"),
                     "risk": spec.get("risk", "high"),
                     "desired": spec["desired"], "live": _ledger_home(spec["live"]),
                     "desired_exists": (REPO_ROOT / spec["desired"]).exists(),
                     "live_exists": Path(spec["live"]).exists()})
    if as_json:
        print(json.dumps(rows, indent=2))
        return 0
    for r in rows:
        print(f"{r['target']:<52} {str(r['mode']):<8} {r['authority']:<4} "
              f"desired={r['desired']} live={r['live']}")
    declared = len([r for r in rows if ":" in r["target"]])
    print(f"configctl: {len(rows)} file targets ({declared} declared files)")
    return 0


def op_seed(targets=None, dry_run: bool = False) -> int:
    """Bootstrap desired files from live (no risk gate: writes only the repo).

    A tree root seed enumerates the live side (``live_glob``) so a tree with no
    committed desired files yet can be created from scratch."""
    specs = load_file_specs(REPO_ROOT, _home())
    sel = [s for n, s in sorted(specs.items()) if _selected(n, targets)]
    if targets and not sel:
        print(f"configctl: no file target matches {targets}", file=sys.stderr)
        return 2
    n = 0
    failures = 0
    for spec in sel:
        if spec.get("kind") == "profile-root":
            wrote, bad = seed_profiles(spec, load_policy()[0], REPO_ROOT, _home(), dry_run)
            n += wrote
            failures += bad
            continue
        if spec.get("kind") == "tree-root":
            if not spec.get("live_glob"):
                print(f"[skip] {spec['name']}: tree has no live_glob (nothing to enumerate)")
                continue
            for tname, _rel, dpath, lpath in tree_live_entries(spec, REPO_ROOT, _home()):
                if not _selected(tname, targets or [spec["name"]]):
                    continue
                abs_dpath = REPO_ROOT / dpath
                rel = Path(dpath)
                if dry_run:
                    print(f"[dry] seed {tname} -> {rel}")
                    continue
                try:
                    doc = read_doc(Path(lpath), spec.get("format", "json"))
                except _parse_errors() as exc:
                    failures += 1
                    print(f"[error] {tname}: unreadable live {lpath} "
                          f"({exc.__class__.__name__}: {exc})", file=sys.stderr)
                    continue
                write_doc(abs_dpath, spec.get("format", "json"), doc)
                append_ledger({"op": "seed_file", "target": tname, "desired": str(rel),
                               "live": lpath})
                n += 1
            print(f"configctl: seeded {n} entries for {spec['name']}")
            continue
        try:
            built = _desired_from_live(spec, REPO_ROOT, seed=True)
        except _parse_errors() as exc:
            failures += 1
            print(f"[error] {spec['name']}: unreadable live {spec['live']} "
                  f"({exc.__class__.__name__}: {exc})", file=sys.stderr)
            continue
        if not built:
            print(f"[skip] {spec['name']}: live file missing ({spec['live']})")
            continue
        dpath, doc = built
        if dry_run:
            print(f"[dry] seed {spec['name']} -> {dpath.relative_to(REPO_ROOT)}")
            continue
        write_doc(dpath, spec.get("format", "json"), doc)
        append_ledger({"op": "seed_file", "target": spec["name"],
                       "desired": str(dpath.relative_to(REPO_ROOT)), "live": _ledger_home(spec["live"])})
        print(f"configctl: seeded {spec['name']} -> {dpath.relative_to(REPO_ROOT)}")
        n += 1
    if failures:
        print(f"configctl: {failures} live source(s) unreadable — nothing seeded for them; "
              f"fix the live file (torn write) or reclassify the target", file=sys.stderr)
        return 1
    return 0 if n or not targets else 2


def op_apply(dry_run: bool = False, files_only: bool = False, keys_only: bool = False,
             targets=None) -> int:
    managed, _ = load_policy()
    target_cfg = managed
    state = load_desired()
    changed = 0
    failures = 0
    if not files_only:
        for e in state.get("entries", []):
            if targets and e["target"] not in targets:
                continue
            path = resolve_target_path(target_cfg, e["target"])
            spec = target_spec(target_cfg, e["target"]) or {}
            doc = read_target(path, spec.get("format", "json"))
            if get_path(doc, e["key"]) == e.get("value"):
                continue
            changed += 1
            print(f"[{'dry' if dry_run else 'apply'}] {e['target']}:{e['key']} "
                  f"-> {e.get('value')!r}")
            if not dry_run:
                set_path(doc, e["key"], e.get("value"))
                write_target(path, spec["format"], doc)
    if not keys_only:
        specs = load_file_specs(REPO_ROOT, _home(), managed)
        for name, spec in sorted(specs.items()):
            if spec.get("kind") in ("tree-root", "profile-root") \
                    or not _selected(name, targets):
                continue
            if spec.get("authority", "repo") == "live":
                continue                    # live wins; refresh the repo via adopt/seed
            diffs = file_diffs(spec, _repo(), _home())
            if not diffs:
                continue
            # A live file that exists but does not parse is never written to (and
            # never ledgered as applied): report it, skip it, keep converging the
            # rest of the surfaces. One torn governor write must not stop the run.
            unreadable = [d for d in diffs if d.get("kind") == "unreadable_live"]
            if unreadable:
                failures += 1
                print(f"[skip] {name}: unreadable live {spec['live']} "
                      f"({unreadable[0].get('actual')}) — target not applied; "
                      f"fix the live file and re-run", file=sys.stderr)
                continue
            changed += len(diffs)
            for d in diffs:
                detail = d.get("key") or d.get("kind")
                print(f"[{'dry' if dry_run else 'apply'}] {name}:{detail} "
                      f"{d.get('desired')!r} <- desired")
            if not dry_run:
                applied = _apply_file(spec, _repo())
                if len(applied) != len(diffs):
                    # Never ledger a write that did not happen. The surface
                    # reported drift but apply rendered nothing (no desired doc,
                    # or an unexpected kind): say so instead of printing success.
                    # This silence is exactly what hid the missing_live bug.
                    print(f"[warn] {name}: {len(diffs) - len(applied)} diff(s) "
                          f"reported but not applied (nothing rendered)",
                          file=sys.stderr)
                append_ledger({"op": "apply_file", "target": name,
                               "desired": spec["desired"], "live": _ledger_home(spec["live"]),
                               "diffs": len(applied)})
    if changed == 0 and not failures:
        print("configctl: no changes")
    if failures:
        print(f"configctl: {failures} target(s) skipped — live file unreadable (torn "
              f"write); nothing written to them", file=sys.stderr)
        return 1
    return 0


def op_drift(as_json: bool = False, targets=None, strict: bool = False) -> int:
    managed, _ = load_policy()
    state = load_desired()
    entries = [e for e in state.get("entries", [])
               if not targets or e["target"] in targets]
    drift = compute_drift(entries, managed)
    specs = load_file_specs(REPO_ROOT, _home(), managed)
    file_drift, adopt_pending, undeclared = compute_file_state(specs, REPO_ROOT, _home(), targets)
    if as_json:
        print(json.dumps({"key_drift": drift, "file_drift": file_drift,
                          "adopt_pending": adopt_pending, "undeclared": undeclared},
                         indent=2, default=str))
    elif not (drift or file_drift or adopt_pending or undeclared):
        print("configctl: no drift")
    else:
        for d in drift:
            print(f"DRIFT {d['target']}:{d['key']} desired={d.get('value')!r} "
                  f"actual={d.get('actual')!r}")
        for d in file_drift:
            if d.get("kind") == "unreadable_live":
                print(f"FILE_DRIFT {d['target']} unreadable_live "
                      f"live={d.get('live_path')} reason={d.get('actual')}")
                continue
            print(f"FILE_DRIFT {d['target']} {d.get('key') or d['kind']} "
                  f"desired={d.get('desired')!r} actual={d.get('actual')!r}")
        for d in adopt_pending:
            print(f"ADOPT_PENDING {d['target']} {d.get('key') or d['kind']} "
                  f"desired={d.get('desired')!r} actual={d.get('actual')!r}")
        for d in undeclared:
            if "count" in d:
                print(f"UNDECLARED {d['target']} {d['count']} live job(s) not declared "
                      f"(see --json)")
            else:
                print(f"UNDECLARED {d['target']} live={d.get('live_path')}")
    failed = bool(drift or file_drift or (strict and adopt_pending))
    return 1 if failed else 0


def op_propose(args) -> int:
    """Record a desired value and publish it (the self-modifiers' only writer)."""
    managed, risk = load_policy()
    target, key = args.target, args.key
    rel_delta = delta_relpath(managed, target)
    if (rel_delta is None and target_spec(managed, target) is None) \
            or not is_managed(managed, target, key):
        print(f"configctl: {target}:{key} is not managed", file=sys.stderr)
        return 2
    value = _coerce(args.value)
    shape = secret_shape_name(value)
    if shape:
        # Named, never echoed: the value may BE a key.
        print(f"configctl: refusing secret-shaped value for {target}:{key} "
              f"(matches {shape}); a false positive goes through a reviewed PR, "
              f"not through a guard bypass", file=sys.stderr)
        return 6
    r = args.risk if args.risk != "auto" else classify_risk(risk, target, key)
    expires_at = parse_expires(args.expires)
    if args.expires and expires_at is None:
        print(f"configctl: unparseable --expires {args.expires!r}", file=sys.stderr)
        return 2
    autocommit = _env_flag("CONFIGCTL_AUTOCOMMIT") and not getattr(args, "no_commit", False)
    entry = {"target": target, "key": key, "value": value, "risk": r,
             "actor": args.actor, "reason": args.reason,
             "updated_at": int(time.time()), "expires": args.expires}

    if r == "high":
        return _propose_risky(managed, entry, rel_delta, args)

    # ── low/adaptive: the value lands on the current branch (through git) ────
    base = head_sha() if is_git_repo() else None
    branch = current_branch() if is_git_repo() else None
    payload: dict[str, str] = {}
    disk_delta = (REPO_ROOT / rel_delta).read_text() if rel_delta and \
        (REPO_ROOT / rel_delta).exists() else None
    if rel_delta:
        # One store per key: a profile proposal is a committed DELTA, never a
        # state.json entry — two stores for one key is a phantom FILE_DRIFT.
        payload[rel_delta] = _delta_text(str(profile_name(target)), key, value, disk_delta)
    else:
        state = load_desired()
        _upsert_entry(state, entry)
        payload[STATE_REL] = _state_text(state)

    default_ttl = risk.get("adaptive_ttl_default_hours")
    if expires_at is None and default_ttl:
        expires_at = int(time.time() + float(default_ttl) * 3600)
    if expires_at is not None:
        ttl = load_ttl()
        ttl_upsert(ttl, {"target": target, "key": key,
                         "previous": previous_value(managed, target, key, disk_delta),
                         "value": value, "risk": r, "actor": args.actor,
                         "reason": args.reason, "expires_at": expires_at,
                         "updated_at": int(time.time())})
        payload[TTL_REL] = _ttl_text(ttl)

    committed = False
    commit_sha = None
    commit = autocommit and is_git_repo()
    prior = _read_ledger_text()
    _warn_collision(prior, target, key, args.actor)
    payload[LEDGER_REL] = ledger_text_with(
        prior, _ledger_entry(entry, commit, base, branch))

    if commit:
        commit_sha = publish(payload, _proposal_message(entry), base=base)
        committed = commit_sha is not None
        if not committed:
            # A ledger may never claim a commit that does not exist. The value
            # itself IS recorded (apply renders from the desired state and
            # `configctl commit` publishes it later), so the entry is rewritten
            # as uncommitted BEFORE it reaches disk.
            payload[LEDGER_REL] = ledger_text_with(
                prior, _ledger_entry(entry, False, None, None))
            print(f"configctl: propose RECORDED but the commit failed for "
                  f"{target}:{key}; the ledger stays committed:false — run "
                  f"`configctl commit` to publish it", file=sys.stderr)
    # Written last, so what lands on disk is what actually happened.
    for rel, text in payload.items():
        _write_text(rel, text)
    if committed:
        tail = "commit " + commit_sha[:12]
    elif commit:
        # stdout as well as stderr: a batch caller may swallow stderr.
        tail = "uncommitted — run `configctl commit` to publish"
    else:
        tail = "uncommitted (deferred by --no-commit)"
    print(f"configctl: proposed {target}:{key} = {value!r} (risk={r}, {tail})")
    return 0


def _delta_text(name: str, key: str, value, base_text: str | None) -> str:
    """The committed delta document with *key* set (the ``profile:`` marker first)."""
    doc = None
    if base_text:
        try:
            doc = _yaml_load(base_text)
        except _parse_errors():
            doc = None
    if not isinstance(doc, dict):
        doc = {}
    if "profile" not in doc:
        doc = {"profile": name, **doc}
    set_path(doc, key, value)
    return _yaml_text(doc)


def _propose_risky(managed: dict, entry: dict, rel_delta: str | None, args) -> int:
    """Publish a high-risk proposal on ``configctl/propose/<slug>`` (PR-ready).

    Nothing is written to the caller's working tree or HEAD: the payload is built
    from the published commit and committed straight into the branch ref, so a
    high-risk value can never appear on the branch a running reconciler reads.
    Exit 4 = PR-ready, 5 = cannot publish (no work tree).
    """
    if not is_git_repo():
        print("configctl: high-risk proposals need a git work tree to publish a PR "
              "branch (nothing written)", file=sys.stderr)
        return 5
    branch = PROPOSAL_REF_PREFIX + propose_slug(entry["target"], entry["key"])
    base = ref_sha(f"refs/heads/{branch}") or head_sha()
    payload: dict[str, str] = {}
    if rel_delta:
        payload[rel_delta] = _delta_text(str(profile_name(entry["target"])), entry["key"],
                                         entry["value"], git_show(base, rel_delta))
    else:
        raw = git_show(base, STATE_REL)
        try:
            state = json.loads(raw) if raw else {"version": 1, "entries": []}
        except ValueError:
            state = {"version": 1, "entries": []}
        _upsert_entry(state, entry)
        payload[STATE_REL] = _state_text(state)
    ledger = {"op": "propose", **entry, "committed": True,
              "commit": base, "branch": branch}
    payload[LEDGER_REL] = ledger_text_with(git_show(base, LEDGER_REL), ledger)

    sha = publish(payload, _proposal_message(entry), base=base, branch=branch)
    if sha is None:
        print("configctl: could not publish the high-risk proposal (nothing written)",
              file=sys.stderr)
        return 5
    print(f"configctl: PR-READY (high risk) {entry['target']}:{entry['key']} = "
          f"{entry['value']!r}")
    print(f"  branch : {branch} ({sha[:12]})")
    print(f"  publish: git push <remote> {branch}")
    print(f"  review : actor={entry['actor']} reason={entry['reason']}")
    return 4


def op_commit(args) -> int:
    """Commit the proposals ``propose --no-commit`` left pending, as ONE commit.

    The self-modifiers sweep every profile in a single run, so they suppress the
    per-proposal commit and publish the batch here instead of writing one commit
    per profile.

    Scope: exactly the desired-state paths the pending proposals own. A
    ``git status`` sweep of ``config/desired`` would drag a different agent's
    in-flight edits into this commit, and the ledger is only written to disk
    after the commit exists (a failed publish must not leave ``committed:true``
    claiming a commit that is not there).
    """
    if not is_git_repo():
        print("configctl: not a git work tree", file=sys.stderr)
        return 5
    base = head_sha()
    branch = current_branch()
    text = _read_ledger_text() or ""
    lines = ledger_lines(text)
    pending = 0
    entries: list[dict] = []
    out_lines = []
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:
            out_lines.append(ln)
            continue
        if isinstance(e, dict) and e.get("committed") is False:
            e["committed"] = True
            e["commit"] = base
            e["branch"] = branch
            pending += 1
            entries.append(e)
            ln = json.dumps(e, sort_keys=True)
        out_lines.append(ln)
    if not pending:
        print("configctl: nothing to commit")
        return 0
    managed, _risk = load_policy()
    text_new = "\n".join(out_lines) + "\n"
    payload: dict[str, str] = {LEDGER_REL: text_new}
    for rel in _pending_paths(managed, entries):
        payload[rel] = (REPO_ROOT / rel).read_text()
    sha = publish(payload, args.message or "configctl: commit pending proposals",
                  base=base)
    if not sha:
        print("configctl: commit failed (nothing published; the ledger entries "
              "stay committed:false)", file=sys.stderr)
        return 1
    # Only now is `committed: true` a true statement. A `propose` that landed
    # between the read above and the publish would be clobbered by this write, so
    # the fresh text is re-stamped instead: the concurrent entry survives and the
    # entries this commit published keep the commit that published them.
    #
    # This NARROWS the window, it does not close it: there is no lock file, so a
    # propose landing between this re-read and the write below still takes the
    # file. Nothing is lost when it does — its entry stays committed:false and the
    # next `configctl commit` republishes the entries whose stamps it dropped.
    fresh = _read_ledger_text() or ""
    if fresh != text:
        text_new, unstamped = _merge_ledger_stamps(fresh, entries, base, branch)
        print("configctl: ledger changed while committing; merged with the "
              "concurrent entry", file=sys.stderr)
        if unstamped:
            print(f"configctl: {unstamped} published entr(ies) could not be "
                  f"re-stamped on the fresh ledger; they stay committed:false "
                  f"and the next `configctl commit` republishes them",
                  file=sys.stderr)
    _write_text(LEDGER_REL, text_new)
    print(f"configctl: committed {len(payload)} path(s) "
          f"({pending} pending proposal(s)) as {sha[:12]}")
    return 0


def _pending_paths(managed: dict, entries: list[dict]) -> list[str]:
    """The desired-state files the pending proposals own — and nothing else.

    Deliberately NOT a ``git status`` sweep of ``config/desired``: that would
    commit a different agent's in-flight edits along with our own.

    The TTL file counts as owned when it holds a record for a pending
    ``target:key`` — the ledger entry carries the ``--expires`` SPEC (often None
    because the policy default supplied the real expiry), so the record itself is
    the only reliable witness that this sweep touched the TTL store.
    """
    try:
        ttl = load_ttl()
    except (OSError, ValueError):
        ttl = {}
    records = ttl.get("entries") if isinstance(ttl, dict) else None
    ttl_keys = {(r.get("target"), r.get("key")) for r in records or []
                if isinstance(r, dict)}
    paths = set()
    for e in entries:
        paths.add(delta_relpath(managed, str(e.get("target") or "")) or STATE_REL)
        if (e.get("target"), e.get("key")) in ttl_keys:
            paths.add(TTL_REL)
    return sorted(p for p in paths if (REPO_ROOT / p).is_file())


def _stamp_key(entry: dict) -> tuple:
    """Identity of a ledger entry, ignoring the fields a commit stamps.

    ``(target, key, updated_at)`` is NOT an identity — two proposals of the same
    key inside one second share all three — so the whole entry minus the stamp
    fields is what identifies it.
    """
    return tuple(sorted((k, json.dumps(v, sort_keys=True)) for k, v in entry.items()
                        if k not in ("committed", "commit", "branch")))


def _merge_ledger_stamps(text: str, entries: list[dict], base: str | None,
                         branch: str | None) -> tuple[str, int]:
    """Re-apply our commit stamps to ledger text a concurrent write refreshed.

    ``op_commit`` reads the ledger, publishes a commit built from it, then writes
    it back. A ``propose`` landing in that window would be clobbered by the write,
    so the FRESH text is stamped instead of the read copy.

    Returns ``(text, unstamped)`` — the count of published entries no fresh line
    could be identified with. A silent zero-match would hide a stamp that never
    landed, so the caller reports it.
    """
    wanted = {_stamp_key(e) for e in entries}
    out = []
    stamped = set()
    for line in ledger_lines(text):
        try:
            e = json.loads(line)
        except ValueError:
            out.append(line)
            continue
        if isinstance(e, dict):
            key = _stamp_key(e)
            if key in wanted:
                e["committed"] = True
                e["commit"] = base
                e["branch"] = branch
                line = json.dumps(e, sort_keys=True)
                stamped.add(key)
        out.append(line)
    # Set difference, not `len(wanted) - matched`: a key stamped more than once
    # would otherwise cancel out a key that was never stamped at all.
    return "\n".join(out) + "\n", len(wanted - stamped)


def op_adopt(args) -> int:
    managed, risk = load_policy()
    specs = load_file_specs(REPO_ROOT, _home(), managed)
    if not args.key and (args.target in specs or args.target.split(":")[0] in
                         {n.split(":")[0] for n in specs}):
        matched = [s for n, s in specs.items()
                   if _selected(n, [args.target]) and s.get("kind") != "tree-root"]
        if not matched:
            print(f"configctl: no file target matches {args.target}", file=sys.stderr)
            return 2
        rc = 0
        for spec in matched:
            if spec.get("risk", "high") == "high" and spec.get("authority", "repo") != "live" \
                    and not args.force:
                print(f"configctl: refusing to adopt high-risk {spec['name']} "
                      "(use propose + PR, or --force)", file=sys.stderr)
                rc = 3
                continue
            try:
                built = _desired_from_live(spec, REPO_ROOT, seed=False)
            except _parse_errors() as exc:
                print(f"[error] {spec['name']}: unreadable live {spec['live']} "
                      f"({exc.__class__.__name__}: {exc}) — not adopted",
                      file=sys.stderr)
                rc = 1
                continue
            if not built:
                print(f"configctl: no live file for {spec['name']}", file=sys.stderr)
                rc = 2
                continue
            dpath, doc = built
            write_doc(dpath, spec.get("format", "json"), doc)
            append_ledger({"op": "adopt_file", "target": spec["name"],
                           "desired": str(dpath.relative_to(REPO_ROOT)), "live": _ledger_home(spec["live"]),
                           "actor": args.actor, "reason": args.reason})
            print(f"configctl: adopted {spec['name']} <- {spec['live']}")
        return rc

    if not is_managed(managed, args.target, args.key):
        print(f"configctl: {args.target}:{args.key} is not managed", file=sys.stderr)
        return 2
    r = classify_risk(risk, args.target, args.key)
    if r == "high" and not args.force:
        print(f"configctl: refusing to adopt high-risk {args.target}:{args.key} "
              "(use propose + PR, or --force)", file=sys.stderr)
        return 3
    path = resolve_target_path(managed, args.target)
    spec = managed["targets"][args.target]
    actual = get_path(read_target(path, spec["format"]), args.key)
    entry = {"target": args.target, "key": args.key, "value": actual, "risk": r,
             "actor": args.actor, "reason": args.reason,
             "updated_at": int(time.time()), "expires": args.expires}
    state = load_desired()
    _upsert_entry(state, entry)
    save_desired(state)
    append_ledger({"op": "adopt", **entry})
    print(f"configctl: adopted {args.target}:{args.key} = {actual!r}")
    return 0


def op_revert(args) -> int:
    state = load_desired()
    match = [e for e in state.get("entries", [])
             if e["target"] == args.target and e["key"] == args.key]
    if not match:
        print("configctl: no desired entry to revert to", file=sys.stderr)
        return 2
    managed, _ = load_policy()
    e = match[0]
    path = resolve_target_path(managed, e["target"])
    spec = target_spec(managed, e["target"]) or {}
    doc = read_target(path, spec.get("format", "json"))
    set_path(doc, e["key"], e["value"])
    write_target(path, spec.get("format", "json"), doc)
    append_ledger({"op": "revert", **e})
    # A reverted value is no longer adaptive: drop its TTL record so a later
    # reconciler cannot expire it back to the value it just replaced.
    ttl = load_ttl()
    if ttl_prune(ttl, args.target, args.key):
        _write_text(TTL_REL, _ttl_text(ttl))
    print(f"configctl: reverted {e['target']}:{e['key']} -> {e['value']!r}")
    return 0


# ── §4.4 (a) clean-room rebuild ─────────────────────────────────────────────
_FALLBACK_SECRET_PATTERNS = (
    r"nsec1[a-z0-9]{20,}",
    r"\b\bsk-[A-Za-z0-9]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY",
    r"Bearer [A-Za-z0-9._~+/-]{20,}",
)


def _secret_regex(repo: Path) -> str:
    """The commit scanner's patterns as ONE ``grep -E`` expression.

    Same source as ``scripts/security/secret_scan.sh`` (``.secret-patterns.txt``
    via grep -E) so the rebuild gate can never disagree with the commit gate
    about what a secret looks like. Those patterns are POSIX ERE
    (``[[:space:]]``), which Python ``re`` mis-parses as a character class, hence
    the subprocess in ``_scan_render_for_secrets``.
    """
    pf = repo / ".secret-patterns.txt"
    pats: list[str] = []
    if pf.exists():
        pats = [ln.strip() for ln in pf.read_text().splitlines()]
    pats = [p for p in pats if p and not p.startswith("#")]
    return "|".join(pats or _FALLBACK_SECRET_PATTERNS)


def _secret_allowlist(home: str) -> list[str]:
    """The same allowlist the scanner honours (env override included)."""
    raw = (os.environ.get("SECRET_SCAN_ALLOWLIST")
           or str(Path(home) / ".secret-scan-allowlist.txt"))
    p = Path(raw)
    if not p.is_file():
        return []
    return [ln.strip() for ln in p.read_text().splitlines()
            if ln.strip() and not ln.strip().startswith("#")]


def _secret_allowlist_expr(allow: list[str]) -> str | None:
    """The allowlist as ONE ``grep -E`` expression — the scanner's own engine.

    ``scripts/security/scan_all_repos_for_secrets.sh`` applies its allowlist with
    ``grep -vE``, so a line that scanner honours must be honoured here too. Python
    ``re`` mis-parses POSIX-ERE constructs (``sk-[[:alnum:]]{16}`` compiles as a
    character class of literal letters/n/digits), so a Python-side match silently
    dropped the allowlist line and reported an allowlisted value as a defect. A
    pattern neither engine can use is reported on stderr, never dropped in
    silence.
    """
    if not allow:
        return None
    valid, unusable = [], []
    for pattern in allow:
        probe = subprocess.run(["grep", "-qE", pattern], input="", text=True,
                               capture_output=True)
        (valid if probe.returncode in (0, 1) else unusable).append(pattern)
    for pattern in unusable:
        print(f"configctl: secret-scan allowlist pattern ignored (not a valid ERE): "
              f"{pattern}", file=sys.stderr)
    return "|".join(f"({p})" for p in valid) if valid else None


def _grep_matches(expr: str, text: str) -> bool:
    """``grep -E`` match against one line — POSIX ERE, as the scanner matches."""
    return subprocess.run(["grep", "-qE", expr], input=text, text=True,
                          capture_output=True).returncode == 0


def _scan_render_for_secrets(repo: Path, rendered: list[dict], allow: list[str]) -> list[dict]:
    """Rendered files that only exist because a secret literal is committed.

    A finding deliberately carries NO matched text: the gate that hunts secrets
    must never be the thing that prints them (target + line number only).
    """
    expr = _secret_regex(repo)
    allow_expr = _secret_allowlist_expr(allow)
    findings: list[dict] = []
    for row in rendered:
        path = Path(row["path"])
        if not path.is_file():
            continue
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        proc = subprocess.run(["grep", "-nE", expr], input=text, text=True,
                              capture_output=True)
        for line in (proc.stdout or "").splitlines():
            lineno, _, matched = line.partition(":")
            if not lineno.isdigit():
                continue
            if "EPHEMERAL-KEY" in matched or "SECRET-OK" in matched:
                continue
            if allow_expr and _grep_matches(allow_expr, matched):
                continue
            findings.append({"target": row["target"], "kind": "secret_shaped",
                             "desired": row["relpath"], "line": int(lineno),
                             "scanner": ".secret-patterns.txt (grep -E)"})
            break
    return findings


def _render_place(root: Path, live: str, home: str) -> Path:
    """Where one target's live path lands inside the throwaway render HOME."""
    lp, hp = Path(live), Path(home)
    try:
        return root / lp.relative_to(hp)
    except ValueError:
        # A live path outside HOME (a fixture, a mounted config): park it under
        # ext/ rather than letting Path's absolute-operand rule escape the root.
        if lp.is_absolute():
            return root / "ext" / Path(*lp.parts[1:])
        return root / "ext" / lp


def _render_targets(specs: dict, repo: Path, home: str, root: Path) -> tuple:
    """Render every declared target from COMMITTED desired state into ``root``.

    Never reads live: this is the half of the gate that proves the repo alone is
    sufficient. Returns (rows, unrenderable, docs) with rows of
    {target, relpath, path, sha} and docs mapping target -> rendered document
    (used by the live comparison so it compares what was RENDERED, not whatever
    the repo happens to hold a moment later).
    """
    rows: list[dict] = []
    bad: list[dict] = []
    docs: dict = {}
    for name, spec in sorted(specs.items()):
        if spec.get("kind") in ("tree-root", "profile-root"):
            continue
        fmt = spec.get("format", "json")
        if spec.get("kind") == "profile":
            doc = spec.get("rendered")
            if not isinstance(doc, dict):
                bad.append({"target": name, "kind": "no_desired", "desired": spec.get("base")})
                continue
        else:
            dpath = repo / spec["desired"]
            doc = None
            if dpath.exists():
                try:
                    doc = read_doc(dpath, fmt)
                except _parse_errors() as exc:
                    bad.append({"target": name, "kind": "unparseable_desired",
                                "desired": spec["desired"],
                                "actual": exc.__class__.__name__})
                    continue
            if doc is None:
                bad.append({"target": name, "kind": "no_desired", "desired": spec.get("desired")})
                continue
        if fmt == "text":
            doc = normalized_text(doc)
        target_path = _render_place(root, spec["live"], home)
        write_doc(target_path, fmt, doc)
        docs[name] = doc
        rows.append({"target": name, "relpath": str(target_path.relative_to(root)),
                     "path": str(target_path),
                     "sha": hashlib.sha256(target_path.read_bytes()).hexdigest()})
    return rows, bad, docs


def _render_digest(rows: list[dict]) -> str:
    """One digest over every rendered file, order-independent by relpath."""
    h = hashlib.sha256()
    for row in sorted(rows, key=lambda r: r["relpath"]):
        h.update(row["relpath"].encode())
        h.update(b"\0")
        h.update(row["sha"].encode())
        h.update(b"\n")
    return h.hexdigest()


def op_clean_room(as_json: bool = False, render_only: bool = False,
                  allow_drift: bool = False, keep: str | None = None) -> int:
    """Rebuild the managed config from repo+secrets into a throwaway HOME.

    ``ok`` requires: every declared target renders (nothing lossy), two renders
    are byte-identical (deterministic), no rendered file needs a secret literal,
    and -- in the full form -- no ``authority: repo`` target diverges from live.
    ``--render-only`` proves the repo side without ever touching live (CI);
    ``--allow-drift`` exits 0 despite live divergence, because reconciling live is
    ``respond``'s job, not a rebuild defect (the nightly sweep uses that form).
    """
    managed, _risk = load_policy()
    home = _home()
    specs = load_file_specs(REPO_ROOT, home, managed)
    tmps: list[Path] = []
    try:
        if keep:
            root_a = Path(keep).expanduser()
            if root_a.exists() and not root_a.is_dir():
                print(f"configctl: --keep {keep} is not a directory", file=sys.stderr)
                return 2
            root_a.mkdir(parents=True, exist_ok=True)
        else:
            root_a = Path(tempfile.mkdtemp(prefix="configctl-cleanroom-a-"))
            tmps.append(root_a)
        root_b = Path(tempfile.mkdtemp(prefix="configctl-cleanroom-b-"))
        tmps.append(root_b)

        rows_a, bad_a, docs_a = _render_targets(specs, REPO_ROOT, home, root_a)
        rows_b, bad_b, _docs_b = _render_targets(specs, REPO_ROOT, home, root_b)
        sha_a, sha_b = _render_digest(rows_a), _render_digest(rows_b)
        deterministic = (sha_a == sha_b
                         and len(rows_a) == len(rows_b)
                         and {b["target"] for b in bad_a} == {b["target"] for b in bad_b})
        # UNION of the two renders' failures, not the larger list: a target that
        # failed in only ONE render is absent from the other's bad set, so
        # picking one list dropped it from unrenderable — it was then reported as
        # rendered and the docs_a lookup below raised an uncaught KeyError
        # (review round 2, MINOR 4).
        unrenderable: list[dict] = [dict(u) for u in bad_a]
        _names = {u["target"] for u in unrenderable}
        for u in bad_b:
            if u["target"] not in _names:
                unrenderable.append(dict(u))
                _names.add(u["target"])
        secret_shaped = _scan_render_for_secrets(REPO_ROOT, rows_a, _secret_allowlist(home))

        live_drift: list[dict] = []
        targets: list[dict] = []
        if render_only:
            good = {r["target"] for r in rows_a}
            targets = [{"target": n, "status": "rendered" if n in good else "unrenderable"}
                       for n in sorted(n for n, s in specs.items()
                                       if s.get("kind") not in ("tree-root", "profile-root"))]
        else:
            # Key-scoped desired entries. A target whose live file is absent is
            # not drift here: "not rendered on this host" (see missing_live).
            for e in load_desired().get("entries", []):
                spec = (managed.get("targets") or {}).get(e["target"])
                if not spec:
                    continue
                lpath = resolve_target_path(managed, e["target"])
                if not lpath.exists():
                    continue
                try:
                    actual = get_path(read_target(lpath, spec["format"]), e["key"])
                except Exception as exc:  # noqa: BLE001
                    actual = f"<unreadable: {exc.__class__.__name__}>"
                if actual != e.get("value"):
                    live_drift.append({"target": e["target"], "key": e["key"], "kind": "key",
                                       "desired": e.get("value"), "actual": actual,
                                       "risk": e.get("risk")})
            # A live profile carrying managed keys but no committed delta is a
            # lossy repo: the rebuild cannot produce that profile at all.
            for pc in [s for n, s in specs.items() if s.get("kind") == "profile-root"]:
                for pname, flat in sorted(profile_live_entries(pc, managed, home).items()):
                    if flat and f"profile.{pname}" not in specs:
                        unrenderable.append(
                            {"target": f"profile.{pname}", "kind": "undeclared_profile",
                             "live_path": str(Path(pc["live"]) / pname / "config.yaml")})
            unrend_names = {u["target"] for u in unrenderable}
            for name, spec in sorted(specs.items()):
                if spec.get("kind") in ("tree-root", "profile-root"):
                    continue
                if name in unrend_names:
                    targets.append({"target": name, "status": "unrenderable"})
                    continue
                # The union above keeps any target that failed in EITHER render
                # out of this loop; docs_a.get(_UNSET) is the belt-and-braces
                # guard so an asymmetric render can never raise KeyError here.
                diffs = file_diffs(spec, REPO_ROOT, home,
                                   desired_doc=docs_a.get(name, _UNSET))
                if not Path(spec["live"]).exists():
                    targets.append({"target": name, "status": "missing_live"})
                elif spec.get("authority", "repo") == "live":
                    # The node wins: divergence is ADOPT_PENDING, never drift.
                    targets.append({"target": name,
                                    "status": "adopt_pending" if diffs else "match"})
                elif diffs:
                    targets.append({"target": name, "status": "live_drift"})
                    live_drift.extend(diffs)
                else:
                    targets.append({"target": name, "status": "match"})

        defects = (not deterministic) or bool(unrenderable) or bool(secret_shaped)
        ok = (not defects) and (render_only or not live_drift)
        rc = 0 if (ok or (allow_drift and not defects)) else 1
        doc = {"cmd": "clean-room", "mode": "render-only" if render_only else "full",
               "ok": ok, "deterministic": deterministic, "render_sha": sha_a,
               "render_sha_second": sha_b, "targets": targets,
               "unrenderable": unrenderable, "secret_shaped": secret_shaped,
               "live_drift": live_drift, "kept": bool(keep), "rc": rc}
        if keep:
            doc["render_dir"] = keep
        if as_json:
            print(json.dumps(doc, indent=2, default=str))
        else:
            print(f"configctl clean-room: mode={doc['mode']} targets={len(targets)} "
                  f"rendered={len(rows_a)} sha={sha_a[:12]} deterministic={deterministic}")
            for u in unrenderable:
                print(f"UNRENDERABLE {u['target']} ({u.get('kind')}) "
                      f"source={u.get('desired') or u.get('live_path')}")
            for s in secret_shaped:
                print(f"SECRET_SHAPED {s['target']} line={s['line']} — the render needs "
                      f"a secret literal (value withheld)")
            for d in live_drift:
                ident = f"{d['target']}:{d['key']}" if d.get("key") else d["target"]
                print(f"LIVE_DRIFT {ident} desired={d.get('desired')!r} actual={d.get('actual')!r}")
            if ok:
                print("configctl clean-room: OK — repo+secrets rebuilds the managed config")
            else:
                print("configctl clean-room: DRIFT — the rebuild diverges from live"
                      if not defects else
                      "configctl clean-room: DEFECT — the repo does not rebuild itself")
        return rc
    finally:
        for d in tmps:
            shutil.rmtree(d, ignore_errors=True)


# ── §4.4 (c) auto-response ──────────────────────────────────────────────────
def _iso_expiry(hours: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(
        microsecond=0).isoformat()


def _alert_target() -> str | None:
    """The alert sink, env-configured only.

    Deliberately no default: an unattended responder must never post to an
    operator channel the caller did not name, so a mis-wired gate stays silent
    instead of spamming (and a test run can never page the operator).
    """
    return (os.environ.get("CONFIGCTL_ALERT") or "").strip() or None


def _post_alert(text: str) -> str:
    cmd = _alert_target()
    if not cmd:
        return "unconfigured"
    try:
        proc = subprocess.run([cmd, text], capture_output=True, text=True, timeout=120)
    except Exception:  # noqa: BLE001
        return "failed"
    return "posted" if proc.returncode == 0 else "failed"


def _commit_repo_paths(repo: Path, message: str, paths: list[Path]) -> tuple:
    """Commit the repo side of an automatic adoption. Returns (sha, error)."""
    if not (repo / ".git").exists():
        return None, "not a git repository"
    rels = []
    for p in paths:
        try:
            rels.append(str(Path(p).relative_to(repo)))
        except ValueError:
            rels.append(str(p))
    add = subprocess.run(["git", "-C", str(repo), "add", "--", *sorted(set(rels))],
                         capture_output=True, text=True, timeout=120)
    if add.returncode != 0:
        return None, f"git add failed: {add.stderr.strip()[:200]}"
    staged = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--quiet"],
                            capture_output=True, text=True, timeout=120)
    if staged.returncode == 0:
        return None, None            # nothing staged: no commit to make
    commit = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=configctl",
         "-c", "user.email=configctl@localhost", "commit", "-q", "-m", message],
        capture_output=True, text=True, timeout=300)
    if commit.returncode != 0:
        return None, f"git commit failed: {(commit.stderr or commit.stdout).strip()[:300]}"
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
                         capture_output=True, text=True, timeout=60).stdout.strip()
    return (sha or None), None


class LockTimeout(RuntimeError):
    """Another responder holds the desired-state lock."""


def _lock_path() -> Path:
    """Lock file for the responder's desired-state read-modify-write.

    Deliberately OUTSIDE the repo: this is machine-local coordination, not
    versioned state — and an untracked file inside the repo would dirty the tree
    that the very next step commits.
    """
    return Path(_home()) / ".hermes" / "configctl" / "respond.lock"


@contextmanager
def _desired_lock(timeout: float | None = None):
    """Exclusive lock around ``respond``'s desired-state read-modify-write.

    The nightly sweep (scripts/engine/nightly_sweep.sh) and the pre-deploy
    converge gate (scripts/fleet/run-converge.sh) can fire at the same time; both
    load state.json, both adopt live values, and whichever saves last silently
    drops the other's adopt. Serialise them. ``timeout`` defaults to
    CONFIGCTL_LOCK_TIMEOUT seconds (30): rather than reconciling unlocked, the
    responder refuses with :class:`LockTimeout`.
    """
    if timeout is None:
        try:
            timeout = float(os.environ.get("CONFIGCTL_LOCK_TIMEOUT", "30"))
        except ValueError:
            timeout = 30.0
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    deadline = time.monotonic() + max(timeout, 0.0)
    locked = False
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockTimeout(
                        f"another responder holds {path} (waited {timeout:.1f}s) — "
                        "refusing to reconcile unlocked") from None
                time.sleep(0.05)
        yield
    finally:
        try:
            if locked:
                fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


def op_respond(as_json: bool = False, dry_run: bool = False, no_commit: bool = False,
               no_revert: bool = False, actor: str = "configctl-respond",
               reason: str | None = None, alert_always: bool = False) -> int:
    """Auto-response to managed-config divergence (plan §4.4).

    high-risk (authority=repo) -> render desired over live + alert
    low-risk / adaptive        -> adopt live into desired, TTL, commit
    authority=live             -> adopt live into desired, commit (the node wins)

    Every branch lands in ``config/changes.jsonl``, so an automatic revert is as
    auditable as a manual proposal. Divergence the repo cannot act on (no
    committed source, unreadable live) is reported in ``unmatched`` — and
    recorded in the ledger as an ``{op: report}`` entry — instead of being
    counted as handled: the repo holds no opinion there, so there is nothing for
    a revert to restore and nothing for a deploy to clobber.

    The whole run happens under :func:`_desired_lock`: the nightly sweep and the
    pre-deploy converge gate can fire concurrently, and an unserialised
    read-modify-write of state.json loses one side's adopt.
    """
    try:
        with _desired_lock():
            return _respond_locked(as_json, dry_run, no_commit, no_revert, actor, reason,
                                   alert_always)
    except LockTimeout as exc:
        print(f"configctl respond: {exc}", file=sys.stderr)
        return 1


def _respond_locked(as_json: bool, dry_run: bool, no_commit: bool, no_revert: bool,
                    actor: str, reason: str | None, alert_always: bool) -> int:
    """op_respond's body. Called with the desired-state lock held."""
    managed, risk = load_policy()
    home = _home()
    reason = reason or "configctl respond: automatic drift response"
    ttl = int(risk.get("adaptive_ttl_default_hours") or 24)
    actions: list[dict] = []
    unmatched: list[dict] = []
    alerted: list[str] = []
    repo_paths: list[Path] = []
    refused = 0

    state = load_desired()
    for e in compute_drift(state.get("entries", []), managed):
        target, key = e["target"], e["key"]
        r = classify_risk(risk, target, key)
        live_value = e.get("actual")
        if "error" in e or live_value is None:
            unmatched.append({"target": target, "key": key, "kind": "unreadable_live",
                              "error": e.get("error", "live value is None")})
            continue
        if r == "high":
            if no_revert:
                refused += 1
                actions.append({"action": "refuse_revert", "target": target, "key": key,
                                "risk": r, "value": e.get("value"), "actual": live_value})
                continue
            if dry_run:
                actions.append({"action": "revert", "target": target, "key": key, "risk": r,
                                "value": e.get("value"), "actual": live_value})
                continue
            spec = managed["targets"][target]
            path = resolve_target_path(managed, target)
            doc = read_target(path, spec["format"])
            set_path(doc, key, e.get("value"))
            write_target(path, spec["format"], doc)
            entry = {"target": target, "key": key, "value": e.get("value"), "risk": r,
                     "actor": actor, "reason": reason, "updated_at": int(time.time()),
                     "expires": e.get("expires")}
            append_ledger({"op": "revert", "action": "revert", **entry, "actual": live_value})
            actions.append({"action": "revert", "target": target, "key": key, "risk": r,
                            "value": e.get("value"), "actual": live_value})
            alerted.append(f"{target}:{key}")
        else:
            entry = {"target": target, "key": key, "value": live_value, "risk": r,
                     "actor": actor, "reason": reason, "updated_at": int(time.time()),
                     "expires": _iso_expiry(ttl)}
            if dry_run:
                actions.append({"action": "adopt", "target": target, "key": key, "risk": r,
                                "value": live_value, "expires": entry["expires"]})
                continue
            _upsert_entry(state, entry)
            save_desired(state)
            append_ledger({"op": "adopt", "action": "adopt", **entry})
            repo_paths.extend([DESIRED_PATH, LEDGER_PATH])
            actions.append({"action": "adopt", "target": target, "key": key, "risk": r,
                            "value": live_value, "expires": entry["expires"]})

    specs = load_file_specs(REPO_ROOT, home, managed)
    by_name = {s["name"]: s for s in specs.values()}
    file_drift, adopt_pending, _undecl = compute_file_state(specs, REPO_ROOT, home)
    per_target: dict[str, int] = {}
    for d in file_drift:
        per_target[d["target"]] = per_target.get(d["target"], 0) + 1
    handled: set[str] = set()      # targets the passes below already acted on

    def _adopt_file(spec: dict, why: str) -> None:
        built = _desired_from_live(spec, REPO_ROOT, seed=False)
        if not built:
            unmatched.append({"target": spec["name"], "kind": "no_live"})
            return
        dpath, doc = built
        rel = str(dpath.relative_to(REPO_ROOT))
        # Same TTL bookkeeping as a key-scoped adopt: an adopted file is the
        # node's value held until the repo re-asserts itself, so its ledger entry
        # has to carry the expiry the key path stamps (review round 2, MAJOR 2).
        expires = _iso_expiry(ttl)
        if dry_run:
            actions.append({"action": "adopt_file", "target": spec["name"], "desired": rel,
                            "authority": spec.get("authority", "repo"), "reason": why,
                            "expires": expires})
            return
        write_doc(dpath, spec.get("format", "json"), doc)
        repo_paths.extend([dpath, LEDGER_PATH])
        append_ledger({"op": "adopt_file", "action": "adopt_file", "target": spec["name"],
                       "desired": rel, "live": _ledger_home(spec["live"]), "actor": actor,
                       "reason": why, "updated_at": int(time.time()),
                       "expires": expires})
        actions.append({"action": "adopt_file", "target": spec["name"], "desired": rel,
                        "authority": spec.get("authority", "repo"), "reason": why,
                        "expires": expires})

    # authority=live divergence (ADOPT_PENDING): refresh the repo copy, no revert.
    for d in adopt_pending:
        spec = by_name.get(d["target"])
        if spec:
            handled.add(d["target"])
            _adopt_file(spec, "authority=live: the node wins (ADOPT_PENDING)")

    for name in sorted(per_target):
        spec = by_name.get(name)
        if not spec:
            continue
        handled.add(name)
        n = per_target[name]
        if spec.get("risk", "high") == "high":
            if no_revert:
                refused += 1
                actions.append({"action": "refuse_revert", "target": name, "risk": "high",
                                "diffs": n, "reason": "--no-revert"})
                continue
            if dry_run:
                actions.append({"action": "revert_file", "target": name, "diffs": n})
                continue
            applied = _apply_file(spec, REPO_ROOT)
            if not applied:
                unmatched.append({"target": name, "kind": "no_actionable_desired",
                                  "diffs": n})
                continue
            append_ledger({"op": "revert_file", "action": "revert_file", "target": name,
                           "desired": spec.get("desired"), "live": _ledger_home(spec.get("live")),
                           "diffs": len(applied), "actor": actor, "reason": reason,
                           "updated_at": int(time.time())})
            actions.append({"action": "revert_file", "target": name, "diffs": len(applied)})
            alerted.append(name)
        else:
            _adopt_file(spec, "low-risk divergence: live is the new desired")

    # Divergence kinds the repo cannot act on: reported, never silently dropped.
    # Targets the passes above already handled are excluded: re-appending them
    # reported one divergence twice, with contradictory kinds (MINOR 5).
    for d in file_drift:
        if d["target"] in handled:
            continue
        if d.get("kind") in ("no_desired", "missing_live", "unreadable_live"):
            unmatched.append({"target": d["target"], "kind": d["kind"]})

    # Unmatched divergence leaves no action to audit, so it would otherwise be
    # invisible (plan §4.4: reported, never silently dropped). Record it in the
    # ledger and commit that record; live and desired are NOT touched — the repo
    # holds no source to act on there.
    reported: list[dict] = []
    if unmatched and not dry_run:
        for u in unmatched:
            entry = {"op": "report", "action": "unmatched", **u, "actor": actor,
                     "reason": reason, "updated_at": int(time.time())}
            append_ledger(entry)
            reported.append(entry)
        repo_paths.append(LEDGER_PATH)

    committed, commit_error = (None, None)
    if repo_paths and not dry_run and not no_commit:
        adopted = len([a for a in actions if a["action"].startswith("adopt")])
        summary = f"adopt {adopted} divergence(s)"
        if reported:
            summary += f", report {len(reported)} unmatched"
        committed, commit_error = _commit_repo_paths(
            REPO_ROOT, f"configctl: respond — {summary} "
                       f"({time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())})",
            repo_paths)

    alert = "disabled"
    if dry_run:
        alert = "suppressed"
    elif alerted or refused or alert_always:
        alert = _post_alert("configctl-drift: " + ", ".join(
            [f"{a} reverted" for a in alerted]
            + ([f"{refused} high-risk divergence(s) refused (--no-revert)"] if refused else []))
            + f" on {os.uname().nodename}; ledger=config/changes.jsonl")
    elif commit_error or unmatched:
        alert = "suppressed" if not commit_error else _post_alert(
            f"configctl-drift: automatic adopt could not be committed — {commit_error}")
    rc = 0
    if dry_run:
        rc = 1 if actions else 0
    elif refused or commit_error:
        rc = 1

    doc = {"cmd": "respond", "actions": actions, "unmatched": unmatched,
           "reported": len(reported), "refused": refused, "alert": alert,
           "committed": committed, "commit_error": commit_error, "dry_run": dry_run,
           "actor": actor, "alerted": alerted, "rc": rc}
    if as_json:
        print(json.dumps(doc, indent=2, default=str))
    else:
        for a in actions:
            ident = f"{a['target']}:{a['key']}" if a.get("key") else a["target"]
            print(f"{a['action'].upper()} {ident} {a.get('value', a.get('diffs', ''))}")
        for u in unmatched:
            print(f"UNMATCHED {u['target']} ({u['kind']}) — repo holds no source to act on")
        print(f"configctl respond: {len(actions)} action(s), {refused} refused, "
              f"{len(unmatched)} unmatched, committed={committed or 'no'} alert={alert}")
    return rc


def op_list() -> int:
    state = load_desired()
    for e in state.get("entries", []):
        print(f"{e['target']}:{e['key']} = {e.get('value')!r} "
              f"[{e.get('risk')}] {e.get('actor','')}: {e.get('reason','')}")
    return 0


def _coerce(s: str):
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return s


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("files").add_argument("--json", action="store_true")
    d = sub.add_parser("drift")
    d.add_argument("--json", action="store_true")
    d.add_argument("--target", action="append", default=None,
                   help="restrict to a target (repeatable)")
    d.add_argument("--strict", action="store_true",
                   help="treat authority=live ADOPT_PENDING as failure")
    a = sub.add_parser("apply")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--files-only", action="store_true")
    a.add_argument("--keys-only", action="store_true")
    a.add_argument("--target", action="append", default=None)
    s = sub.add_parser("seed")
    s.add_argument("--target", action="append", default=None)
    s.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("propose")
    p.add_argument("--target", required=True); p.add_argument("--key", required=True)
    p.add_argument("--value", required=True); p.add_argument("--actor", required=True)
    p.add_argument("--reason", required=True); p.add_argument("--risk", default="auto")
    p.add_argument("--expires", default=None)
    p.add_argument("--no-commit", action="store_true",
                   help="write the desired state + ledger without publishing "
                        "(CONFIGCTL_AUTOCOMMIT=0 does the same for a whole run)")
    cm = sub.add_parser("commit")
    cm.add_argument("--message", default=None,
                    help="commit message for the batch (default: configctl: commit "
                         "pending proposals)")
    ad = sub.add_parser("adopt")
    ad.add_argument("--target", required=True)
    ad.add_argument("--key", default=None,
                    help="key for key-scoped adopt; omit to adopt a whole file target")
    ad.add_argument("--actor", required=True); ad.add_argument("--reason", required=True)
    ad.add_argument("--expires", default=None); ad.add_argument("--force", action="store_true")
    rv = sub.add_parser("revert")
    rv.add_argument("--target", required=True); rv.add_argument("--key", required=True)
    cr = sub.add_parser("clean-room")
    cr.add_argument("--json", action="store_true")
    cr.add_argument("--render-only", action="store_true",
                    help="prove the repo renders; never read live (CI form)")
    cr.add_argument("--allow-drift", action="store_true",
                    help="exit 0 on live divergence (render defects still fail)")
    cr.add_argument("--keep", default=None,
                    help="write the render here instead of a throwaway dir")
    rp = sub.add_parser("respond")
    rp.add_argument("--json", action="store_true")
    rp.add_argument("--dry-run", action="store_true")
    rp.add_argument("--no-commit", action="store_true")
    rp.add_argument("--no-revert", action="store_true")
    rp.add_argument("--actor", default="configctl-respond")
    rp.add_argument("--reason", default=None)
    rp.add_argument("--alert-always", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "list":
        return op_list()
    if args.cmd == "files":
        return op_files(args.json)
    if args.cmd == "drift":
        return op_drift(args.json, args.target, args.strict)
    if args.cmd == "apply":
        return op_apply(args.dry_run, args.files_only, args.keys_only, args.target)
    if args.cmd == "seed":
        return op_seed(args.target, args.dry_run)
    if args.cmd == "propose":
        return op_propose(args)
    if args.cmd == "commit":
        return op_commit(args)
    if args.cmd == "adopt":
        return op_adopt(args)
    if args.cmd == "revert":
        return op_revert(args)
    if args.cmd == "clean-room":
        return op_clean_room(args.json, args.render_only, args.allow_drift, args.keep)
    if args.cmd == "respond":
        return op_respond(args.json, args.dry_run, args.no_commit, args.no_revert,
                          args.actor, args.reason, args.alert_always)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
