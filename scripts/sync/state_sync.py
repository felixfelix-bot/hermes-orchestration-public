#!/usr/bin/env python3
"""state_sync.py — Sync live Hermes state files into the hermes-orchestration repo.

The hermes-orchestration repo is the single source of truth for reproducible
Hermes state. This tool copies live state files INTO the repo directory
structure, sanitizes secrets, and creates a git commit when anything changed.

MODES
  (default)        sync: copy live state -> repo, then git commit if changed.
  --dry-run        show what *would* be copied/changed, write nothing.
  --restore        copy repo state -> live locations (bootstrap a new machine).
  --diff           show the git diff of synced paths since the last sync commit.

SECRETS
  .env / auth.json / *.db / sessions/ / cache/ / *.lock / *.pid /
  models_dev_cache.json are never synced (EXCLUDE_PATTERNS + EXCLUDE_DIRS).
  config.yaml is sanitized to config.sanitized.yaml before being committed.
  The manager config's mirror additionally carries a DELEGATION-FAMILY check: a
  ``delegation.model`` that resolves to the profile's OWN model family (or no pin
  at all, so children inherit it) is printed as DRIFT, because a reviewer reading
  the committed twin would otherwise see a same-family delegation lane that
  ``state/fleet/delegation_policy.json`` is there to prevent.
  Rotated credential literals (retired vault master, published nsecs, API keys)
  are redacted to RETRIEVE_FROM_VAULT before any copy, using a mode-600 rule
  file kept OUTSIDE the repo ($HERMES_CRED_RULES or ~/secrets/cred-scan-rules.json).
  Every run prints a CRED-AUDIT line: hits in the would-be-written content and
  hits remaining in the synced repo tree. Both must be 0.

The tool is stdlib-only so it runs under plain ``python3`` (cron/ansible safe).
Run the test suite with: python3 -m pytest tests/test_state_sync.py -v
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import time
import sys
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------------------- #
# Exclusion rules
# --------------------------------------------------------------------------- #
# Basenames (fnmatch) of files that must NEVER be synced. These are secrets or
# large runtime artifacts. The .gitignore is the backstop; this is the gate.
EXCLUDE_PATTERNS = [
    ".env",
    ".env.*",
    "auth.json",
    "*.db",
    "*.db-shm",
    "*.db-wal",
    "*.lock",
    "*.pid",
    "*.kdbx",
    "*.key",
    "*.bak",
    # Board corruption-recovery shards are named kanban.db.corrupt.<hash>.bak /
    # .bak-shm / .bak-wal. fnmatch has no suffix semantics: "*.bak" does NOT
    # match "*.bak-shm"/"*.bak-wal", so those twins leaked into the mirror and
    # were committed (94ae32d; t_61679837). The explicit pair mirrors the
    # *.db-shm / *.db-wal entries for any backup tool; "*.corrupt.*" covers the
    # whole recovery-artifact family whatever trailing extension it grows.
    "*.bak-shm",
    "*.bak-wal",
    "*.corrupt.*",
    "*.tar.gz",
    "*.tgz",
    "models_dev_cache.json",
    # Client-material guard (Phase O, 2026-09-26): client reports/letters must
    # NEVER be synced into a fleet repo. Content-only — process skills are fine.
    "*chiefmonkey*",
    "plebeian-letter-*",
    "plebeian-weekly-*",
]
# Directory basenames that are never descended into / mirrored. The hidden
# curator/hub dirs hold large weekly skills archives and an index cache; VCS and
# package dirs hold vendored trees. None belong in the reproducibility mirror.
EXCLUDE_DIRS = {
    "sessions", "cache", "logs", "workspaces",
    ".curator_backups", ".hub", ".git", "node_modules", "__pycache__",
    "venv", ".venv",
    # Kanban task attachments (screenshots, evidence, and sometimes live API
    # keys such as per-friend routstr credentials) are runtime artifacts, not
    # reproducibility state. The managed-file manifest already exempts
    # ``**/attachments/**``; the mirror must honour the same boundary.
    "attachments",
}

# --------------------------------------------------------------------------- #
# Secret detection / sanitization
# --------------------------------------------------------------------------- #
# A YAML/JSON *key* is treated as secret-bearing if it matches one of these.
# Deliberately precise so that non-secret keys that merely contain "key"
# (record_key, session_key, foreign_key, model_id, client_id, voice_id) are
# preserved while real secrets (api_key, password, *_token, *_secret) are masked.
SECRET_KEY_RE = re.compile(
    r"(?:api[_-]?key|apikey|api[_-]?secret|secret|password|passwd|token"
    r"|access[_-]?token|private[_-]?key|access[_-]?key|client[_-]?secret"
    r"|bearer|credentials?)",
    re.IGNORECASE,
)
# env-style assignment line: ``FOO_TOKEN=bar`` / ``api_key = x`` -> drop the line.
ENV_ASSIGN_SECRET_RE = re.compile(
    r"^\s*[\w.\-]*(?:token|key|secret|password|passwd)[\w.\-]*\s*=",
    re.IGNORECASE,
)
# inline secret inside a URL query string: ``?api_key=`` / ``&token=`` -> drop line.
URL_PARAM_SECRET_RE = re.compile(
    r"[?&]\w*(?:token|key|secret|password|passwd)\w*\s*=",
    re.IGNORECASE,
)
# A ``key: value`` YAML mapping line (indented key, colon, then the value).
YAML_KV_RE = re.compile(r"^(?P<indent>\s*)(?P<key>[\w.\-]+):(?P<val>.*)$")


# Values that are obviously config flags, not secrets. A real secret is always
# an opaque string; a bare boolean / null / number under a secret-named key
# (e.g. ``show_token_analytics: false``, ``redact_secrets: true``) must be
# preserved verbatim so the sanitized config stays semantically valid.
_SCALAR_NON_SECRET_RE = re.compile(
    r"^(?:true|false|yes|no|on|off|null|none|~|-?\d+(?:\.\d+)?)$", re.IGNORECASE)


def _is_scalar_non_secret(raw_value: str) -> bool:
    """True if a YAML value is a bare boolean/null/number (never a secret)."""
    v = raw_value.strip().strip('"').strip("'")
    return bool(_SCALAR_NON_SECRET_RE.match(v))


def sanitize_yaml_config(text: str) -> str:
    """Return a secret-stripped copy of a YAML config string.

    Rules (in priority order, per the state-sync spec):
      1. Lines containing an env-style secret assignment (``token=``, ``key=``,
         ``secret=``, ``password=``) are REMOVED entirely.
      2. Lines whose value embeds a secret in a URL query string
         (``?api_key=...``) are REMOVED entirely.
      3. ``key: value`` lines whose KEY is secret-bearing AND whose value is an
         opaque string have their VALUE replaced with ``{{SECRET:<key>}}``.
         Bare booleans/numbers/null are left intact (they are config flags, not
         secrets) so the file remains valid on restore.
    """
    out: list[str] = []
    for raw in text.splitlines(keepends=True):
        nl = "\n" if raw.endswith("\n") else ""
        line = raw.rstrip("\n")
        # Rule 1 & 2: drop the whole line.
        if ENV_ASSIGN_SECRET_RE.search(line) or URL_PARAM_SECRET_RE.search(line):
            continue
        # Rule 3: mask secret-bearing YAML values (skip scalar non-secrets).
        m = YAML_KV_RE.match(line)
        if m and m.group("val").strip() and SECRET_KEY_RE.search(m.group("key")):
            if not _is_scalar_non_secret(m.group("val")):
                key = m.group("key")
                placeholder = "{{SECRET:" + key + "}}"
                line = f"{m.group('indent')}{key}: {placeholder}"
        out.append(line + nl)
    return "".join(out)


def _sanitize_json_obj(obj):
    """Recursively mask secret-bearing values inside a parsed JSON object."""
    if isinstance(obj, dict):
        masked: dict = {}
        for k, v in obj.items():
            if SECRET_KEY_RE.search(str(k)):
                masked[k] = "{{SECRET:" + str(k) + "}}"
            else:
                masked[k] = _sanitize_json_obj(v)
        return masked
    if isinstance(obj, list):
        return [_sanitize_json_obj(x) for x in obj]
    if isinstance(obj, str) and URL_PARAM_SECRET_RE.search(obj):
        return "{{SECRET:url}}"
    return obj


def sanitize_json_text(text: str) -> str:
    """Parse JSON, mask secrets, and re-dump deterministically (indent=2)."""
    obj = json.loads(text)
    return json.dumps(_sanitize_json_obj(obj), indent=2, ensure_ascii=False) + "\n"


# --------------------------------------------------------------------------- #
# Rotated-credential literal redaction (CRED-H2 / H6, 2026-09-18)
# --------------------------------------------------------------------------- #
# The live -> repo mirror must never import a rotated credential literal. The
# literal VALUES are deliberately NOT committed in this repo (committing them
# would reproduce the leak this work is closing); they are read at runtime from
# a mode-600 file outside the checkout, default ``~/secrets/cred-scan-rules.json``:
#
#   {"rules": [{"id": "<name>", "literal": "<value>",
#               "replacement": "RETRIEVE_FROM_VAULT"}, ...]}
#
# Override with $HERMES_CRED_RULES or --cred-rules. A missing, unreadable,
# malformed or EMPTY rule file is FATAL (cold cross-family review round 1,
# 2026-09-18, finding B1): a mirror that ran without the literal set would import
# exactly the credentials the 2026-09-16 rotation removed, so the sync ABORTS
# instead of degrading to no-redaction. Redaction is only disabled by an
# explicitly injected ``cred_rules=[]``, which is what keeps the non-rule-file
# tests hermetic.
DEFAULT_CRED_RULES_PATH = "~/secrets/cred-scan-rules.json"
CRED_PLACEHOLDER = "RETRIEVE_FROM_VAULT"


class CredRulesUnavailable(RuntimeError):
    """The rotated-credential literal set could not be loaded - refuse to run.

    Raised for a missing / unreadable / malformed rule file and for a file that
    yields no usable rules. Callers must abort: nothing may be copied, because a
    copy without the literal set is exactly the re-import path CRED-H2 closes.
    """


def load_credential_rules(path: str | None = None) -> list[dict]:
    """Load the rotated-credential literal set; raise CredRulesUnavailable."""
    raw_path = path or os.environ.get("HERMES_CRED_RULES") or DEFAULT_CRED_RULES_PATH
    p = Path(os.path.expanduser(raw_path))
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CredRulesUnavailable(
            f"credential rule set {p} not found - refusing to run: a copy without "
            f"the literal set would import rotated credentials") from exc
    except Exception as exc:  # unreadable / malformed -> fail closed
        raise CredRulesUnavailable(
            f"credential rule set {p} unusable ({exc}) - refusing to run: a copy "
            f"without the literal set would import rotated credentials") from exc
    rules: list[dict] = []
    for entry in data.get("rules", []):
        literal = entry.get("literal")
        if not literal:
            continue
        rules.append({
            "id": str(entry.get("id") or literal[:10]),
            "literal": str(literal),
            "replacement": str(entry.get("replacement") or CRED_PLACEHOLDER),
            "literal_bytes": str(literal).encode("utf-8"),
            # Optional per-rule scope. ``"db_scan": false`` marks a literal that is
            # out of scope for the state-DB scrub (a documentation / e2e fixture
            # that is published on purpose - see the cred-exempt table and the CRED-H6
            # DoD item 5) while the redaction path here still redacts it before any
            # copy into the repo, so narrowing never widens what may be published.
            # Consumers that do not care about scope simply ignore the field.
            "db_scan": bool(entry.get("db_scan", True)),
        })
    if not rules:
        raise CredRulesUnavailable(
            f"credential rule set {p} defines no usable rules - refusing to run "
            f"with an empty literal set")
    # Longest first so a literal that embeds another is redacted as a whole.
    return sorted(rules, key=lambda r: len(r["literal"]), reverse=True)


def redact_literals(text: str, rules: list[dict]) -> tuple[str, dict[str, int]]:
    """Replace every credential literal in ``text``; return (text, hits_by_id)."""
    hits: dict[str, int] = {}
    for r in rules:
        n = text.count(r["literal"])
        if n:
            hits[r["id"]] = hits.get(r["id"], 0) + n
            text = text.replace(r["literal"], r["replacement"])
    return text, hits


def literal_hits(raw: bytes, rules: list[dict]) -> dict[str, int]:
    """Count credential literals in raw bytes; return {rule_id: occurrences}."""
    hits: dict[str, int] = {}
    for r in rules:
        n = raw.count(r["literal_bytes"])
        if n:
            hits[r["id"]] = hits.get(r["id"], 0) + n
    return hits


# --------------------------------------------------------------------------- #
# Sync mapping table
# --------------------------------------------------------------------------- #
# Each mapping describes one source -> destination copy. ``src`` paths beginning
# with ``~/`` are resolved against the live root (real $HOME for sync, a sandbox
# for tests/restore). ``dst`` paths are relative to the repo root.
#
# kinds:
#   file              copy a single file verbatim
#   tree              mirror a directory recursively (respecting excludes)
#   glob              copy files matching patterns from a directory
#   command           capture stdout of a command (e.g. ``crontab -l``) to a file
#   sanitize-yaml     read a YAML config, strip secrets, write .sanitized.yaml
#   sanitize-json     read JSON, strip secrets, write result
def default_mappings() -> list[dict]:
    return [
        # Bot infrastructure scripts -> engine (do NOT clobber repo-tracked ones).
        {
            "name": "bot->engine",
            "kind": "glob",
            "src": "~/.hermes/bot",
            "patterns": ["*.py", "*.sh"],
            "dst": "scripts/engine",
            "only_missing": True,
        },
        # Operator scripts -> operator/.
        {
            "name": "operator",
            "kind": "glob",
            "src": "~/scripts",
            "patterns": ["*"],
            "dst": "scripts/operator",
        },
        # Manager profile state.
        {"name": "manager-SOUL", "kind": "file",
         "src": "~/.hermes/profiles/manager/SOUL.md", "dst": "state/manager/SOUL.md"},
        {"name": "manager-profile", "kind": "file",
         "src": "~/.hermes/profiles/manager/profile.yaml", "dst": "state/manager/profile.yaml"},
        {"name": "manager-memories", "kind": "tree",
         "src": "~/.hermes/profiles/manager/memories", "dst": "state/manager/memories"},
        # BACKUP ONLY (one_way). The cron store is runtime state, not config:
        # it carries per-job history (last_status, next_run_at) and field values
        # that the desired-state applier legitimately mutates at runtime
        # (deliver, enabled). Restoring it repo->live silently reverts those --
        # observed 2026-10-09: the Pricing health monitor reverted
        # deliver=local -> origin (the documented quota-on-delivery bug) because
        # the repo snapshot predated the change. Snapshot it forward, never back.
        {"name": "manager-cron", "kind": "sanitize-json", "one_way": True,
         "src": "~/.hermes/profiles/manager/cron/jobs.json", "dst": "state/manager/cron/jobs.json"},
        # The DEFAULT home's cron store — the store the gateway ticks on every
        # host whose cron home is ~/.hermes ([all:vars]; all but node-a, whose
        # cron_hermes_home override makes the manager PROFILE store above the
        # live one). t_e2f5577b: syncing only the manager store left the store
        # that actually runs on this host class in no repo snapshot.
        {"name": "default-home-cron", "kind": "sanitize-json", "one_way": True,
         "src": "~/.hermes/cron/jobs.json", "dst": "state/hermes/cron/jobs.json"},
        {"name": "manager-config", "kind": "sanitize-yaml",
         "src": "~/.hermes/profiles/manager/config.yaml", "dst": "state/manager/config.sanitized.yaml",
         "delegation_family_check": True},
        # Manager scripts (source code only — excludes data/cache/binaries).
        {"name": "manager-scripts", "kind": "glob",
         "src": "~/.hermes/profiles/manager/scripts", "patterns": ["*.py", "*.sh"],
         "dst": "state/manager/scripts"},
        # Worker template profile state.
        {"name": "worker-SOUL", "kind": "file",
         "src": "~/.hermes/profiles/worker-base/SOUL.md", "dst": "state/worker-base/SOUL.md"},
        {"name": "worker-profile", "kind": "file",
         "src": "~/.hermes/profiles/worker-base/profile.yaml", "dst": "state/worker-base/profile.yaml"},
        # Generated reports.
        {"name": "reports", "kind": "glob",
         "src": "~/reports", "patterns": ["*.md"], "dst": "state/reports"},
        # System crontab snapshot.
        {"name": "crontab", "kind": "command",
         "cmd": ["crontab", "-l"], "dst": "state/crontab.txt"},
        # Systemd user units. The proxy's own units are NOT hermes-* named, so
        # they need an explicit pattern: without it the mirror silently drops the
        # router units and a rebuild cannot reconstruct the node. Wildcard covers
        # zai-proxy.service and zai-proxy-shared.service.
        {"name": "systemd", "kind": "glob",
         "src": "~/.config/systemd/user",
         "patterns": ["hermes-*.service", "zai-proxy*.service"],
         "dst": "state/systemd"},
        # The proxy's env gates do NOT live in the unit: systemd reads them from
        # drop-ins at zai-proxy.service.d/*.conf (pricing phases, resilience,
        # spend cap). They are the router's real runtime config, so they are
        # mirrored too — an unmirrored drop-in is a config that only exists on
        # one machine. Separate glob because the walk is non-recursive.
        {"name": "systemd-proxy-dropins", "kind": "glob",
         "src": "~/.config/systemd/user/zai-proxy.service.d",
         "patterns": ["*.conf"],
         "dst": "state/systemd/zai-proxy.service.d"},
        # Manager skills (SKILL.md + references/templates).
        {"name": "manager-skills", "kind": "tree",
         "src": "~/.hermes/profiles/manager/skills", "dst": "state/manager/skills"},
        # Kanban board definitions (board.json only — NOT the runtime DBs). Tree
        # walk auto-excludes *.db, *.bak, *.bak-shm/-wal, *.corrupt.* shards,
        # *.lock, and logs/workspaces dirs.
        {"name": "kanban-boards", "kind": "tree",
         "src": "~/.hermes/kanban/boards", "dst": "state/kanban/boards"},
    ]


# Mappings that are one-way (sanitized output) and therefore skipped on restore.
_ONE_WAY = {"sanitize-yaml"}
# sanitize-json is reversible enough to restore (it just has placeholders).

# Patterns that must never appear in synced files.  Matches .secret-patterns.txt
# but duplicated here so state_sync is self-contained (no file lookup at runtime).
SECRET_SCAN_PATTERNS = [
    re.compile(r"nsec1[a-z0-9]{20,}"),
    # Real API keys are long. ``sk-accounting`` / ``sk-acceptance`` are prose and
    # were flooding the gate; require >=20 chars after the prefix.
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"sk-or-v1-[a-z0-9]{20,}"),
    re.compile(r"[0-9a-f]{32}\.[A-Za-z0-9]{8,}"),
    # A real PEM/OpenSSH key has an actual newline then a long base64 body.
    # Documentation writes the escape ``\n`` on one line (``-----\nb3Bl...``) and
    # is not a live key, so it must not abort the mirror.
    # Built from adjacent string literals (the compiled pattern is identical)
    # so this source line never carries a contiguous PEM header literal — the
    # commit-time secret hook greps whole staged files and would otherwise
    # flag its own detection pattern (same convention as the tests below).
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE" r" KEY-----[ \t]*\n[A-Za-z0-9+/=\s]{60,}"),
    re.compile(r"syt\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"ghp_[A-Za-z0-9]{30,}"),
]


def _is_placeholder_match(match: str) -> bool:
    """True for obvious placeholders that are not real secrets.

    e.g. a key-shaped token whose body is a single repeated character is a doc
    template, never a key. Real secrets have high-entropy mixed characters.
    """
    return bool(re.search(r"(.)\1{7,}", match))


def _top_block_keys(text: str, block: str) -> dict[str, str]:
    """``{key: value}`` for a top-level mapping's OWN child keys only.

    Same conservative line logic as ``scripts/fleet/delegation_family_apply.py``'s
    ``parse_yaml_block`` — a nested ``extra_body.model`` decoy must never be read
    as the real pin. Kept local on purpose: this module is stdlib-only and must not
    depend on the role-15-deployed applier.
    """
    lines = (text or "").splitlines()
    start = None
    for i, ln in enumerate(lines):
        if re.match(rf"^{re.escape(block)}\s*:\s*(#.*)?$", ln):
            start = i
            break
    if start is None:
        return {}
    out: dict[str, str] = {}
    for ln in lines[start + 1:]:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        indent = len(ln) - len(ln.lstrip())
        if indent == 0:
            break                      # the next top-level key ends the block
        if indent != 2:
            continue                   # nested/idiosyncratic indent — not our key
        m = re.match(r"^\s+([A-Za-z_][\w.-]*)\s*:\s*(.*)$", ln)
        if not m:
            continue
        value = _split_inline_comment(m.group(2))[0]
        out[m.group(1)] = _unquote_scalar(value.strip())
    return out


def _split_inline_comment(raw: str) -> tuple[str, str]:
    """('value', ' # comment') — comment split honours quotes (mirrors the applier)."""
    out: list[str] = []
    quote, i = "", 0
    while i < len(raw):
        ch = raw[i]
        if quote:
            if ch == quote:
                if i + 1 < len(raw) and raw[i + 1] == quote:
                    out.append(ch)
                    i += 1
                else:
                    quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (not out or out[-1] in " \t"):
            return "".join(out), raw[i:]
        out.append(ch)
        i += 1
    return "".join(out), ""


def _unquote_scalar(s: str) -> str:
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    return s


#: Fallback family table, used when the host has no ``bot/gates.json``. Mirrors the
#: subset of the live ``families`` block the delegation lanes actually use.
_FALLBACK_FAMILIES = {
    "glm": "zhipu", "kimi": "moonshot", "qwen": "alibaba", "deepseek": "deepseek",
    "gpt": "openai", "o1": "openai", "o3": "openai", "claude": "anthropic",
    "gemini": "google", "llama": "meta", "mistral": "mistral", "grok": "xai",
}


def model_family(model: str, hermes_home: Path | None = None) -> str:
    """Family for a model id — the resolution shape of ``gate_engine.family``.

    The family table comes from ``<hermes_home>/bot/gates.json`` when present (the
    same file the gate engine reads), else from :data:`_FALLBACK_FAMILIES`. A model
    whose family cannot be resolved returns ``""`` — never a guessed token, so a
    caller cannot fire on a vacuously equal ``unknown == unknown``.
    """
    m = (model or "").lower().strip()
    if not m:
        return ""
    table = _family_table(hermes_home)
    for key in sorted(table, key=len, reverse=True):
        if m.startswith(key) or f"/{key}" in m or f"-{key}" in m:
            return table[key]
    return ""


def _family_table(hermes_home: Path | None) -> dict:
    """``families`` from ``<hermes_home>/bot/gates.json``, else the fallback table."""
    if hermes_home is not None:
        try:
            doc = json.loads((Path(hermes_home) / "bot" / "gates.json").read_text())
            fams = {str(k): str(v) for k, v in (doc.get("families") or {}).items()}
            if fams:
                return fams
        except Exception:
            pass
    return dict(_FALLBACK_FAMILIES)


def delegation_lane_mismatches(text: str, name: str,
                              hermes_home: Path | None = None) -> list[dict]:
    """Flag a config whose delegation lane resolves to the profile's OWN family.

    WHY (kanban t_cf5722c1, hole 1 item 2). ``state/manager/config.sanitized.yaml``
    is the *committed* live->repo mirror of the manager profile config, so a
    reviewer reads it as if it were the live pin — measured 2026-09-28 it still
    recorded ``delegation.model: deepseek-flash`` against a live ``glm-5.3``: the
    mirror advertised the exact same-family delegation lane that
    ``state/fleet/delegation_policy.json`` (converged by
    ``scripts/fleet/delegation_family_apply.py``) exists to prevent.

    The sanitizer below regenerates the mirror, so it heals on the next sync; this
    assertion is what makes the disagreement loud in between, instead of leaving a
    stale trap in the repo looking authoritative. It is a *consistency* guard, not
    a second family policy: it deliberately does NOT read
    ``delegation_policy.json`` (a role-15-deployed file this stdlib-only
    module must not depend on) — it compares the ``delegation`` block against the
    ``model`` block of the SAME document, which is exactly D-128 §4's invariant
    ("a different LLM family than the author"), minus the reviewer-lane escape.
    """
    deleg = _top_block_keys(text, "delegation")
    if not deleg:
        return []                      # nothing pinned, nothing to compare
    own_model = _top_block_keys(text, "model").get("default", "")
    own_family = model_family(own_model, hermes_home)
    if not own_family:
        return []                      # unresolvable -> never a vacuous report
    lane = deleg.get("model", "")
    inherited = not lane               # no pin at all -> children inherit the parent
    eff_family = own_family if inherited else model_family(lane, hermes_home)
    if eff_family != own_family:
        return []
    how = ("no delegation.model pin — children inherit the parent model"
           if inherited else f"pinned delegation.model={lane}")
    return [{
        "target": name,
        "kind": "delegation_family",
        "why": (f"delegation lane family '{eff_family}' == the profile's own family "
                f"'{own_family}' ({how}); every delegate_task child runs in the "
                f"author's family, so a delegated review can never satisfy the cold "
                f"cross-family review gate (D-128 §4) — see "
                f"state/fleet/delegation_policy.json"),
        "own_model": own_model,
        "own_family": own_family,
        "delegation_model": lane,
    }]


def scan_text_for_secrets(text: str) -> list[tuple[str, str]]:
    """Return list of (pattern_name, matched_snippet) for secrets found in text."""
    hits = []
    for pat in SECRET_SCAN_PATTERNS:
        for m in pat.finditer(text):
            # Only single-line tokens can be placeholder runs; base64 PEM bodies
            # legitimately contain long runs (e.g. of ``A``) and must not be
            # dismissed.
            if "\n" not in m.group() and _is_placeholder_match(m.group()):
                continue
            snippet = m.group()[:30] + "..." if len(m.group()) > 30 else m.group()
            hits.append((pat.pattern, snippet))
    return hits


SYNC_COMMIT_PREFIX = "state-sync:"


def reconcile_decision(local_head: str, remote_head: str, merge_base: str) -> str:
    """Classify the relationship between local HEAD and the remote branch.

    Pure function (no network) so the reconcile decision is unit-testable.

    Returns one of:
      "up-to-date"    — local == remote; nothing to publish.
      "fast-forward"  — remote is an ancestor of local; a plain push works.
      "remote-ahead"  — local is an ancestor of remote; pull --ff-only then push.
      "diverged"      — both sides have unique commits; a merge is required.
    """
    if local_head == remote_head:
        return "up-to-date"
    if merge_base == remote_head:
        return "fast-forward"
    if merge_base == local_head:
        return "remote-ahead"
    return "diverged"



# --------------------------------------------------------------------------- #
# Core engine
# --------------------------------------------------------------------------- #
def _load_deleted_duplicates(repo_root: Path) -> set[str]:
    """Repo paths declared deliberately absent in the managed-file manifest.

    t_0abdbcbc: a superseded twin (e.g. ``scripts/engine/state_sync.py``) must
    not be re-created by the mirror. ``bot->engine`` uses ``only_missing``, so a
    deleted twin looks "new" on every sync and is copied straight back; the
    manifest already names these paths, so honour it here.
    """
    manifest = repo_root / "state" / "fleet" / "managed_files.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return set((data.get("deleted_duplicates") or {}).get("paths") or [])


class StateSync:
    def __init__(
        self,
        repo_root: Path,
        live_root: Path | None = None,
        mappings: list[dict] | None = None,
        crontab_cmd: list[str] | None = None,
        cred_rules: list[dict] | None = None,
        cred_rules_path: str | None = None,
        restore_force: bool = False,
        hermes_home: Path | None = None,
        deleted_paths: set[str] | None = None,
    ):
        self.repo_root = Path(repo_root).resolve()
        self.deleted_paths = (
            set(deleted_paths) if deleted_paths is not None
            else _load_deleted_duplicates(self.repo_root))
        self.live_root = Path(live_root or Path.home()).resolve()
        # Hermes data root for the delegation-family drift assertion (the family
        # table lives in <hermes_home>/bot/gates.json). Defaults to the mirror's
        # own source root, so the production cron needs no new flag.
        self.hermes_home = Path(hermes_home) if hermes_home is not None \
            else self.live_root / ".hermes"
        self.mappings = mappings if mappings is not None else default_mappings()
        # crontab command is injectable so tests stay hermetic.
        self.crontab_cmd = crontab_cmd
        # --restore safety: never overwrite an existing live file by default,
        # so a restore cannot clobber authored work. --restore-force opts in.
        self.restore_force = restore_force
        # Credential literal set: injected, or loaded from the mode-600
        # out-of-repo rule file. [] disables redaction (tests).
        self.cred_rules: list[dict] = (
            cred_rules if cred_rules is not None
            else load_credential_rules(cred_rules_path))

    # ---- path resolution -------------------------------------------------- #
    def resolve_live(self, src: str) -> Path:
        """Resolve a ``~/...`` source path against the configured live root."""
        if src.startswith("~/"):
            return self.live_root / src[2:]
        return Path(os.path.expanduser(src))

    def resolve_repo(self, dst: str) -> Path:
        return self.repo_root / dst

    # ---- exclusion -------------------------------------------------------- #
    @staticmethod
    def is_excluded(name: str, is_dir: bool = False) -> bool:
        if is_dir and name in EXCLUDE_DIRS:
            return True
        return any(fnmatch.fnmatch(name, pat) for pat in EXCLUDE_PATTERNS)

    def _walk_files(self, root: Path) -> list[Path]:
        """Yield files under ``root`` that are not excluded (preorder, prune dirs)."""
        results: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(root):
            # prune excluded dirs in-place so os.walk doesn't descend
            dirnames[:] = [d for d in dirnames if not self.is_excluded(d, is_dir=True)]
            for fn in filenames:
                if self.is_excluded(fn):
                    continue
                results.append(Path(dirpath) / fn)
        return results

    # ---- transforms ------------------------------------------------------- #
    @staticmethod
    def _transform_for(kind: str):
        if kind == "sanitize-yaml":
            return ("text", sanitize_yaml_config)
        if kind == "sanitize-json":
            return ("text", sanitize_json_text)
        return (None, None)  # verbatim (binary-safe) copy

    # ---- single-file copy with change detection --------------------------- #
    def _copy(self, src: Path, dst: Path, transform=None, dry_run=False,
              only_missing=False) -> dict:
        """Copy src->dst, applying an optional text transform.

        Returns an action dict describing what happened (or would happen).
        ``only_missing`` skips the copy when dst already exists (used for the
        engine mapping so repo-tracked scripts are never clobbered).
        """
        rel_dst = dst.relative_to(self.repo_root)
        name = src.name
        if str(rel_dst) in self.deleted_paths:
            return {"action": "skip-deleted-duplicate", "src": str(src),
                    "dst": str(rel_dst)}
        if self.is_excluded(name):
            return {"action": "skip-excluded", "src": str(src), "dst": str(rel_dst)}
        if only_missing and dst.exists():
            return {"action": "skip-exists", "src": str(src), "dst": str(rel_dst)}
        # Compute the content that *would* be written.
        if transform is not None:
            new_bytes = transform(src.read_text(encoding="utf-8")).encode("utf-8")
        else:
            new_bytes = src.read_bytes()
        # CRED-H2/H6: strip rotated credential literals BEFORE the copy, and
        # refuse the copy entirely for a binary file that carries one.
        new_bytes, cred = self._redact_bytes(new_bytes)
        if cred.get("cred_binary_hits"):
            return {"action": "skip-cred-literal", "src": str(src), "dst": str(rel_dst),
                    "cred_binary_hits": cred["cred_binary_hits"]}
        extra = {}
        if cred.get("cred_hits"):
            extra = {"cred_hits": cred["cred_hits"],
                     "cred_remaining": cred.get("cred_remaining", {})}
        existed = dst.exists()
        if existed and dst.read_bytes() == new_bytes:
            return {"action": "unchanged", "src": str(src), "dst": str(rel_dst),
                    "transform": transform is not None, **extra}
        tag = "update" if existed else "add"
        if dry_run:
            return {"action": tag, "src": str(src), "dst": str(rel_dst),
                    "transform": transform is not None or bool(extra), **extra}
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(new_bytes)
        return {"action": tag, "src": str(src), "dst": str(rel_dst),
                "transform": transform is not None or bool(extra), **extra}

    # ---- expand a mapping into individual copy actions --------------------- #
    def _expand(self, mapping: dict, dry_run: bool) -> list[dict]:
        kind = mapping["kind"]
        actions: list[dict] = []

        if kind == "command":
            dst = self.resolve_repo(mapping["dst"])
            cmd = self.crontab_cmd if self.crontab_cmd is not None else mapping["cmd"]
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, check=False)
                content = proc.stdout
                if proc.returncode != 0 and not content:
                    return [{"action": "skip-missing", "src": " ".join(cmd),
                             "dst": mapping["dst"], "note": proc.stderr.strip() or "no output"}]
            except FileNotFoundError as exc:
                return [{"action": "skip-missing", "src": " ".join(cmd),
                         "dst": mapping["dst"], "note": str(exc)}]
            new_bytes = content.encode("utf-8")
            new_bytes, cred = self._redact_bytes(new_bytes)
            extra = {}
            if cred.get("cred_hits"):
                extra = {"cred_hits": cred["cred_hits"],
                         "cred_remaining": cred.get("cred_remaining", {})}
            existed = dst.exists()
            if existed and dst.read_bytes() == new_bytes:
                return [{"action": "unchanged", "src": " ".join(cmd),
                         "dst": mapping["dst"], **extra}]
            if not dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(new_bytes)
            return [{"action": "update" if existed else "add",
                     "src": " ".join(cmd), "dst": mapping["dst"], **extra}]

        src = self.resolve_live(mapping["src"])
        dst_dir = self.resolve_repo(mapping["dst"])
        transform_kind, transform = self._transform_for(kind)
        is_transformed = kind in ("sanitize-yaml", "sanitize-json")

        if not src.exists():
            return [{"action": "skip-missing", "src": mapping["src"], "dst": mapping["dst"]}]

        if kind == "file" or is_transformed:
            dst = dst_dir
            action = self._copy(src, dst, transform=transform, dry_run=dry_run)
            actions.append(action)
            # Delegation-family twin guard (kanban t_cf5722c1, hole 1 item 2). The
            # manager config's committed mirror must not advertise a same-family
            # delegation lane: the sanitizer regenerates it every sync, but between
            # syncs a stale repo twin reads to a reviewer as the live pin. Reported
            # as an explicit drift action (visible in --dry-run), never silently.
            if (action["action"] in ("add", "update")
                    and mapping.get("delegation_family_check")):
                for mis in delegation_lane_mismatches(
                        src.read_text(encoding="utf-8"), mapping["dst"], self.hermes_home):
                    print(f"DRIFT {mis['kind']}: {mis['target']} — {mis['why']}", flush=True)
                    actions.append({"action": "drift", "src": str(src),
                                    "dst": mapping["dst"], **mis})
            return actions

        if kind == "glob":
            only_missing = mapping.get("only_missing", False)
            for pat in mapping["patterns"]:
                for entry in sorted(src.iterdir()):
                    if not entry.is_file():
                        continue
                    if not fnmatch.fnmatch(entry.name, pat):
                        continue
                    if self.is_excluded(entry.name):
                        actions.append({"action": "skip-excluded",
                                        "src": str(entry),
                                        "dst": str((dst_dir / entry.name).relative_to(self.repo_root))})
                        continue
                    actions.append(self._copy(entry, dst_dir / entry.name,
                                              transform=None, dry_run=dry_run,
                                              only_missing=only_missing))
            return actions

        if kind == "tree":
            for f in self._walk_files(src):
                rel = f.relative_to(src)
                actions.append(self._copy(f, dst_dir / rel, transform=None,
                                          dry_run=dry_run))
            return actions

        raise ValueError(f"unknown mapping kind: {kind}")

    # ---- public commands -------------------------------------------------- #
    def plan(self, dry_run: bool) -> list[dict]:
        actions: list[dict] = []
        for m in self.mappings:
            actions.extend(self._expand(m, dry_run=dry_run))
        return actions

    def run_dry_run(self) -> int:
        actions = self.plan(dry_run=True)
        self._print_plan(actions)
        self._print_cred_audit(actions)
        # CRED-H6: a dry run must also show whether the mirror tree itself is
        # clean, because a dirty tree would block the next real sync's commit.
        self._print_repo_scrub(self.redact_repo_tree(dry_run=True))
        return 0

    def run_sync(self, commit: bool = True) -> int:
        actions = self.plan(dry_run=False)
        changed = [a for a in actions if a["action"] in ("add", "update")]
        # CRED-H6: heal literals already inside the mirror tree BEFORE the
        # commit gate runs, otherwise a stale literal blocks every sync.
        self._print_repo_scrub(self.redact_repo_tree(dry_run=False))
        self._print_plan(actions)
        self._print_cred_audit(actions)
        print("")
        if not changed:
            print("No changes; nothing to commit.")
            return 0
        if commit:
            n = self.git_commit(len(changed))
            if n is not None:
                print(f"Committed {len(changed)} file(s).")
        else:
            print(f"--no-commit: {len(changed)} file(s) changed, not committed.")
        return 0

    def run_restore(self) -> int:
        """Copy repo state -> live locations. Skips one-way (sanitized) mappings
        and never touches excluded files like .env / auth.json."""
        actions: list[dict] = []
        for m in self.mappings:
            if m.get("one_way") or m["kind"] in _ONE_WAY:
                actions.append({"action": "skip-one-way", "src": m["dst"], "dst": m.get("src", "")})
                continue
            actions.extend(self._expand_restore(m))
        self._print_plan(actions, reverse=True)
        return 0

    def _expand_restore(self, mapping: dict) -> list[dict]:
        kind = mapping["kind"]
        repo_dst = self.resolve_repo(mapping["dst"])

        if kind == "command":
            # crontab: install repo snapshot into the live crontab.
            if not repo_dst.exists():
                return [{"action": "skip-missing", "src": mapping["dst"], "dst": "crontab"}]
            try:
                subprocess.run(["crontab", str(repo_dst)], check=True)
                return [{"action": "restore", "src": mapping["dst"], "dst": "crontab"}]
            except (subprocess.CalledProcessError, FileNotFoundError) as exc:
                return [{"action": "skip-missing", "src": mapping["dst"], "dst": "crontab",
                         "note": str(exc)}]

        # All non-command mappings carry a ``src`` (the live path). Guard once.
        live_src_root = self.resolve_live(mapping["src"])

        if kind in ("file", "sanitize-json"):
            if not repo_dst.exists():
                return [{"action": "skip-missing", "src": mapping["dst"], "dst": mapping["src"]}]
            if self.is_excluded(live_src_root.name):
                return [{"action": "skip-excluded", "src": mapping["dst"], "dst": str(live_src_root)}]
            live_src_root.parent.mkdir(parents=True, exist_ok=True)
            if live_src_root.exists() and live_src_root.read_bytes() == repo_dst.read_bytes():
                return [{"action": "unchanged", "src": mapping["dst"], "dst": str(live_src_root)}]
            if live_src_root.exists() and not self.restore_force:
                return [{"action": "skip-exists", "src": mapping["dst"], "dst": str(live_src_root)}]
            shutil.copy2(repo_dst, live_src_root)
            return [{"action": "restore", "src": mapping["dst"], "dst": str(live_src_root)}]

        actions: list[dict] = []

        if kind == "glob":
            # mirror the repo dir back into the live source dir
            if not repo_dst.is_dir():
                return [{"action": "skip-missing", "src": mapping["dst"], "dst": mapping["src"]}]
            for entry in sorted(repo_dst.iterdir()):
                if not entry.is_file() or self.is_excluded(entry.name):
                    continue
                live = live_src_root / entry.name
                live.parent.mkdir(parents=True, exist_ok=True)
                rel = str(entry.relative_to(self.repo_root))
                if live.exists() and live.read_bytes() == entry.read_bytes():
                    actions.append({"action": "unchanged", "src": rel, "dst": str(live)})
                elif live.exists() and not self.restore_force:
                    actions.append({"action": "skip-exists", "src": rel, "dst": str(live)})
                else:
                    shutil.copy2(entry, live)
                    actions.append({"action": "restore", "src": rel, "dst": str(live)})
            return actions

        if kind == "tree":
            if not repo_dst.is_dir():
                return [{"action": "skip-missing", "src": mapping["dst"], "dst": mapping["src"]}]
            for f in self._walk_files(repo_dst):
                rel_path = f.relative_to(repo_dst)
                live = live_src_root / rel_path
                live.parent.mkdir(parents=True, exist_ok=True)
                rel = str(f.relative_to(self.repo_root))
                if live.exists() and live.read_bytes() == f.read_bytes():
                    actions.append({"action": "unchanged", "src": rel, "dst": str(live)})
                elif live.exists() and not self.restore_force:
                    actions.append({"action": "skip-exists", "src": rel, "dst": str(live)})
                else:
                    shutil.copy2(f, live)
                    actions.append({"action": "restore", "src": rel, "dst": str(live)})
            return actions

        raise ValueError(f"unknown mapping kind: {kind}")

    def run_diff(self) -> int:
        """Show the git diff of synced paths since the last sync commit."""
        last = self._last_sync_commit()
        if last:
            print(f"# last sync commit: {last}")
        else:
            print("# no prior state-sync commit found")
        paths = self.synced_repo_paths()
        cmd = ["git", "-C", str(self.repo_root), "--no-pager", "diff", "HEAD", "--"] + paths
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.stdout.strip():
            print(proc.stdout)
        else:
            print("# working tree clean for synced paths")
        return 0

    def synced_repo_paths(self) -> list[str]:
        """Unique top-level repo dirs touched by sync, for git add/diff scoping."""
        tops: set[str] = set()
        for m in self.mappings:
            dst = m["dst"]
            tops.add(dst.split("/")[0])
        return sorted(tops)

    # ---- git -------------------------------------------------------------- #
    def _last_sync_commit(self) -> str | None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.repo_root), "log", "-1", "--format=%h %s",
                 f"--grep=^{re.escape(SYNC_COMMIT_PREFIX)}"],
                capture_output=True, text=True, check=True)
            line = proc.stdout.strip()
            return line or None
        except subprocess.CalledProcessError:
            return None

    def git_commit(self, n_updated: int) -> int | None:
        """Stage synced paths and commit if there are staged changes.

        Returns the commit count (1) on success, None if nothing was staged.
        Aborts if secrets are detected in staged files.
        """
        stage_paths = self.synced_repo_paths()
        add = ["git", "-C", str(self.repo_root), "add", "--"] + stage_paths
        subprocess.run(add, check=True, capture_output=True)
        # confirm something is actually staged (idempotency backstop)
        status = subprocess.run(
            ["git", "-C", str(self.repo_root), "status", "--porcelain"],
            capture_output=True, text=True, check=True)
        if not status.stdout.strip():
            return None

        # SECRET SCAN: abort commit if any staged file contains a secret pattern.
        # This is the last-resort gate that prevents state_sync from publishing keys.
        staged_files = subprocess.run(
            ["git", "-C", str(self.repo_root), "diff", "--cached", "--name-only"],
            capture_output=True, text=True, check=True).stdout.strip().split("\n")
        violations = []
        for sf in staged_files:
            sf = sf.strip()
            if not sf:
                continue
            fpath = self.repo_root / sf
            if not fpath.is_file():
                continue
            try:
                content = fpath.read_text(errors="ignore")
            except Exception:
                continue
            hits = list(scan_text_for_secrets(content))
            # CRED-H2/H6: the literal set is the gate that matters - a rotated
            # credential must never be committed by the mirror, whatever the
            # generic regexes make of it.
            for rid, n in literal_hits(fpath.read_bytes(), self.cred_rules).items():
                hits.append((f"cred-literal:{rid}", f"{n} occurrence(s)"))
            if hits:
                violations.append((sf, hits))
        if violations:
            print("ABORTED: secret patterns detected in staged files:", flush=True)
            for sf, hits in violations:
                for pat, snippet in hits:
                    print(f"  {sf}: pattern={pat} match={snippet}", flush=True)
            # Unstage everything so the working tree is not left half-committed.
            subprocess.run(["git", "-C", str(self.repo_root), "reset", "HEAD", "--"] + stage_paths,
                           capture_output=True)
            return None

        ts = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
        msg = f"{SYNC_COMMIT_PREFIX} {ts} — {n_updated} files updated"
        subprocess.run(["git", "-C", str(self.repo_root), "commit", "-m", msg],
                       check=True, capture_output=True)
        # Publish: fetch the remote first so we can reconcile divergence before
        # pushing. A bare `git push` on a diverged branch is rejected
        # (non-fast-forward) and the old code only printed a WARNING, so the cron
        # "succeeded" while nothing was published and the two lines drifted apart
        # for weeks. Now we reconcile (merge computed in the object DB so the
        # live dirty worktree is never touched) and, if the push still fails,
        # raise so the cron/systemd layer turns it into a loud alert.
        self._publish()
        return 1

    def _publish(self) -> None:
        """Publish while preserving any live uncommitted worktree edit.

        The inner path rebases the state branch and then ``reset --hard``s the
        worktree; both would drop an operator's uncommitted edit when origin
        also changed the file. Live local work always wins (t_45e602b5), so the
        bytes are snapshotted here and restored around the whole publish.
        """
        live = self._snapshot_live_worktree_edits()
        try:
            self._publish_inner()
        finally:
            self._restore_live_worktree_edits(live)

    def _snapshot_live_worktree_edits(self) -> dict[str, bytes]:
        """Tracked files whose worktree content differs from HEAD (live work)."""
        repo = str(self.repo_root)
        out = subprocess.run(
            ["git", "-C", repo, "diff", "--name-only", "HEAD", "--"],
            capture_output=True, text=True, check=True).stdout
        snap: dict[str, bytes] = {}
        for rel in (ln.strip() for ln in out.splitlines()):
            if not rel:
                continue
            p = self.repo_root / rel
            if p.is_file() and not p.is_symlink():
                snap[rel] = p.read_bytes()
        return snap

    def _restore_live_worktree_edits(self, snap: dict[str, bytes]) -> None:
        """Put back any snapshot bytes the publish path clobbered."""
        for rel, data in snap.items():
            p = self.repo_root / rel
            if p.is_file() and not p.is_symlink() and p.read_bytes() == data:
                continue
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
                print(f"WARNING: restored live edit to '{rel}' clobbered by publish",
                      flush=True)
            except OSError as exc:
                print(f"WARNING: could not restore live edit to '{rel}': {exc}",
                      flush=True)

    def _publish_inner(self) -> None:
        """Fetch origin, reconcile divergence, and push. Raises on failure."""
        repo = str(self.repo_root)
        branch = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, check=True).stdout.strip()
        remote_ref = f"origin/{branch}"

        # No remote configured -> local-only repo, nothing to publish.
        remotes = subprocess.run(
            ["git", "-C", repo, "remote"], capture_output=True, text=True,
            check=True).stdout.split()
        if "origin" not in remotes:
            print("no 'origin' remote configured — commit is local only", flush=True)
            return

        # 1. Fetch the remote so we can see what it has that we lack.
        subprocess.run(["git", "-C", repo, "fetch", "origin"],
                       check=True, capture_output=True)

        # Linearize the state branch on top of master, then push the BRANCH.
        # The state worktree commits to `state/<node>`; rebasing it onto
        # origin/master lets the manager fast-forward. Conflicts are almost
        # always regenerated state -> abort and alert, never hand-merge.
        base = "origin/master"
        on_master = subprocess.run(
            ["git", "-C", repo, "merge-base", "--is-ancestor", base, "HEAD"],
            capture_output=True).returncode == 0
        if on_master:
            print(f"{branch} already on {base}", flush=True)
        else:
            rb = subprocess.run(
                ["git", "-C", repo, "-c", "rebase.autoStash=true",
                 "rebase", base], capture_output=True, text=True)
            if rb.returncode != 0:
                subprocess.run(["git", "-C", repo, "rebase", "--abort"],
                               capture_output=True)
                raise RuntimeError(
                    "state branch rebase onto origin/master conflicted — "
                    "regenerate state and retry:\n" + (rb.stderr or rb.stdout))
            print(f"rebased {branch} onto {base}", flush=True)

        # 2. Deletion guard (t_45e602b5): never publish from a checkout whose
        #    index stages a deletion of a path HEAD has while the worktree
        #    never had it — that is exactly the phantom-tombstone state the
        #    next git_commit() would commit and push. Fail loudly instead.
        self._assert_no_phantom_deletions()

        # 3. Push with retry (ngit relays can be flaky). A failed push is a
        #    hard error — never a silent WARNING — so the cron/systemd layer
        #    alerts instead of pretending the state was published.
        last_err = ""
        for attempt in range(3):
            r = subprocess.run(["git", "-C", repo, "push", "origin", branch],
                               capture_output=True, text=True)
            if r.returncode == 0:
                # Leave the state worktree as clean scratch for the next tick.
                subprocess.run(["git", "-C", repo, "reset", "--hard", "HEAD"],
                               capture_output=True)
                return
            last_err = (r.stderr or r.stdout).strip()
            time.sleep(10 * (attempt + 1))
        raise RuntimeError(
            f"git push failed after 3 attempts — state is local only: {last_err}")

    def _assert_no_phantom_deletions(self) -> None:
        """Refuse to publish from a checkout that stages a deletion of a path
        HEAD has while the worktree never had it (t_45e602b5).

        ``git_commit()`` commits the whole index, so such a staged 'D' would
        go out with the next commit as a tombstone for remote work. Deletions
        of files that still exist in the worktree are live local work (the
        next ``git add`` stages their content back) and are allowed through.
        """
        repo = str(self.repo_root)
        out = subprocess.run(
            ["git", "-C", repo, "diff", "--cached", "--name-only",
             "--no-renames", "--diff-filter=D", "HEAD"],
            capture_output=True, text=True, check=True).stdout
        phantom = [
            p for p in (ln.strip() for ln in out.splitlines())
            if p and not (self.repo_root / p).exists()
            and not (self.repo_root / p).is_symlink()]
        if phantom:
            raise RuntimeError(
                "refusing to push: the index stages deletion of path(s) HEAD "
                "has that the worktree never had — the next commit would "
                "delete remote work; reconcile the checkout first: "
                + ", ".join(phantom))


    # ---- repo-tree healing (CRED-H6) -------------------------------------- #
    def redact_repo_tree(self, dry_run: bool = False,
                         max_bytes: int = 8 * 1024 * 1024) -> list[dict]:
        """Strip credential literals from files already inside the mirror tree.

        The copy path (``_copy``/``_expand``) only protects content the mirror is
        about to write. A literal can still sit inside the repository itself —
        committed before the redaction existed, or re-created by a fresh
        checkout / merge / ``restore`` — and ``git_commit``'s literal gate would
        then block every later sync commit. The mirror heals its own synced
        subtrees instead of stalling, which is also what makes a fresh clone of
        the tip come up clean.

        Text files are rewritten in place (mode preserved); a binary file that
        carries a literal is reported and left untouched. Files larger than
        ``max_bytes`` are not scanned (same bound as ``repo_literal_scan``).
        Returns one entry per changed/skipped file; clean files are omitted.
        """
        results: list[dict] = []
        if not self.cred_rules:
            return results
        for top in self.synced_repo_paths():
            base = self.repo_root / top
            if not base.is_dir():
                continue
            for f in self._walk_files(base):
                rel = str(f.relative_to(self.repo_root))
                try:
                    if f.stat().st_size > max_bytes:
                        continue
                    raw = f.read_bytes()
                except OSError as exc:
                    results.append({"action": "error", "path": rel,
                                    "error": str(exc)})
                    continue
                new, info = self._redact_bytes(raw)
                if info.get("cred_binary_hits"):
                    results.append({"action": "skip-cred-binary", "path": rel,
                                    "hits": info["cred_binary_hits"]})
                    continue
                if not info.get("cred_hits"):
                    continue
                entry = {"path": rel, "hits": info["cred_hits"],
                         "remaining": info.get("cred_remaining") or {}}
                if dry_run:
                    entry["action"] = "would-redact"
                else:
                    mode = f.stat().st_mode & 0o7777
                    f.write_bytes(new)
                    f.chmod(mode)
                    entry["action"] = "redacted"
                results.append(entry)
        return results

    def repo_scrub_summary(self, results: list[dict]) -> dict:
        """Aggregate a ``redact_repo_tree`` pass for printing / assertions."""
        redacted = [r for r in results if r["action"] == "redacted"]
        would = [r for r in results if r["action"] == "would-redact"]
        skipped = [r for r in results if r["action"] == "skip-cred-binary"]
        errors = [r for r in results if r["action"] == "error"]
        return {
            "redacted_files": len(redacted),
            "would_redact_files": len(would),
            "redacted_occurrences": sum(sum(r.get("hits", {}).values())
                                        for r in redacted + would),
            "remaining_after": sum(sum((r.get("remaining") or {}).values())
                                   for r in redacted + would),
            "skipped_binary_files": len(skipped),
            "skipped": skipped,
            "errors": errors,
        }

    def _print_repo_scrub(self, results: list[dict]) -> None:
        s = self.repo_scrub_summary(results)
        print(f"CRED-REPO-SCRUB redacted_files={s['redacted_files']} "
              f"would_redact_files={s['would_redact_files']} "
              f"redacted_occurrences={s['redacted_occurrences']} "
              f"remaining_after={s['remaining_after']} "
              f"skipped_binary_files={s['skipped_binary_files']}")
        for item in s["skipped"]:
            print(f"  SKIPPED-CRED-REPO {item['path']}: {item['hits']}")
        for item in s["errors"]:
            print(f"  ERROR-CRED-REPO {item['path']}: {item['error']}")

    # ---- credential redaction / audit (CRED-H2 / H6) ---------------------- #
    def _redact_bytes(self, raw: bytes) -> tuple[bytes, dict]:
        """Redact credential literals from content about to be written.

        Returns ``(new_bytes, info)``. ``info['cred_hits']`` counts occurrences
        redacted out; ``info['cred_remaining']`` re-counts them in the OUTPUT
        (must always be empty - that is the proof, not a promise);
        ``info['cred_binary_hits']`` marks a non-text file carrying a literal,
        which must not be mirrored at all.
        """
        info: dict = {}
        if not self.cred_rules:
            return raw, info
        text: str | None = None
        if b"\x00" not in raw:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = None
        if text is None:
            hits = literal_hits(raw, self.cred_rules)
            if hits:
                info["cred_binary_hits"] = hits
            return raw, info
        text, hits = redact_literals(text, self.cred_rules)
        if hits:
            raw = text.encode("utf-8")
        info["cred_hits"] = hits
        info["cred_remaining"] = literal_hits(raw, self.cred_rules)
        return raw, info

    def credential_summary(self, actions: list[dict]) -> dict:
        """Aggregate the credential audit for a planned/executed sync."""
        would_write = [a for a in actions if a["action"] in ("add", "update")]
        hits: dict[str, int] = {}
        remaining: dict[str, int] = {}
        redacted_files = 0
        skipped: list[dict] = []
        for a in actions:
            if a.get("cred_hits"):
                redacted_files += 1
                for k, v in a["cred_hits"].items():
                    hits[k] = hits.get(k, 0) + v
            for k, v in (a.get("cred_remaining") or {}).items():
                remaining[k] = remaining.get(k, 0) + v
            if a.get("cred_binary_hits"):
                skipped.append({"dst": a.get("dst"), "hits": a["cred_binary_hits"]})
        return {
            "rules": len(self.cred_rules),
            "would_write_files": len(would_write),
            "redacted_files": redacted_files,
            "redacted_occurrences": sum(hits.values()),
            "post_redaction_hits": sum(remaining.values()),
            "skipped_binary_files": len(skipped),
            "skipped": skipped,
        }

    def repo_literal_scan(self, max_bytes: int = 8 * 1024 * 1024
                          ) -> tuple[int, dict[str, dict]]:
        """Scan the synced repo subtrees for credential literals (current state)."""
        scanned = 0
        found: dict[str, dict] = {}
        if not self.cred_rules:
            return scanned, found
        for top in self.synced_repo_paths():
            base = self.repo_root / top
            if not base.exists():
                continue
            for f in self._walk_files(base):
                try:
                    if f.stat().st_size > max_bytes:
                        continue
                    raw = f.read_bytes()
                except OSError:
                    continue
                scanned += 1
                h = literal_hits(raw, self.cred_rules)
                if h:
                    found[str(f.relative_to(self.repo_root))] = h
        return scanned, found

    def _print_cred_audit(self, actions: list[dict]) -> None:
        s = self.credential_summary(actions)
        print("")
        print(f"CRED-AUDIT rules={s['rules']} would_write_files={s['would_write_files']} "
              f"redacted_files={s['redacted_files']} "
              f"redacted_occurrences={s['redacted_occurrences']} "
              f"post_redaction_hits={s['post_redaction_hits']} "
              f"skipped_binary_files={s['skipped_binary_files']}")
        for item in s["skipped"]:
            print(f"  SKIPPED-CRED {item['dst']}: {item['hits']}")
        scanned, found = self.repo_literal_scan()
        print(f"CRED-AUDIT repo_tree_files={scanned} repo_tree_hits={len(found)}")
        for path, h in sorted(found.items()):
            print(f"  REPO-HIT {path}: {h}")

    # ---- reporting -------------------------------------------------------- #
    @staticmethod
    def _print_plan(actions: list[dict], reverse: bool = False) -> None:
        arrow = "<-" if reverse else "->"
        counts: dict[str, int] = {}
        for a in actions:
            counts[a["action"]] = counts.get(a["action"], 0) + 1
            note = f"   [{a['note']}]" if a.get("note") else ""
            tf = " (sanitized)" if a.get("transform") else ""
            cred = ""
            if a.get("cred_hits"):
                cred = " CRED-REDACTED" + "".join(
                    f" {k}:{v}" for k, v in sorted(a["cred_hits"].items()))
            elif a.get("cred_binary_hits"):
                cred = " CRED-BINARY-BLOCKED"
            print(f"  {a['action']:<13} {a['src']}\n              {arrow} {a['dst']}{tf}{cred}{note}")
        print("")
        summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
        print(f"Summary: {summary or 'nothing'}")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _default_repo_root() -> Path:
    # The state worktree (I1) sets HERMES_ORCHESTRATION_REPO so the sync commits
    # on state/<node> instead of the primary. Honor it explicitly.
    env = os.environ.get("HERMES_ORCHESTRATION_REPO")
    if env:
        return Path(env).expanduser().resolve()
    # scripts/sync/state_sync.py -> repo root is three parents up.
    return Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="state_sync.py",
        description="Sync live Hermes state into the hermes-orchestration repo.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="show planned actions without writing anything")
    mode.add_argument("--restore", action="store_true",
                      help="copy repo state -> live locations (bootstrap)")
    mode.add_argument("--diff", action="store_true",
                      help="show git diff of synced paths since last sync")
    p.add_argument("--repo-root", default=None,
                   help="repo root (default: this script's repo)")
    p.add_argument("--live-root", default=None,
                   help="live root for ~/ paths (default: $HOME; sandbox for tests)")
    p.add_argument("--no-commit", action="store_true",
                   help="sync without creating a git commit")
    p.add_argument("--cred-rules", default=None,
                   help="credential literal rule set (default: $HERMES_CRED_RULES "
                        "or ~/secrets/cred-scan-rules.json)")
    p.add_argument("--restore-force", action="store_true",
                   help="restore: overwrite existing live files (default: only "
                        "create missing ones, so a restore cannot clobber live work)")
    args = p.parse_args(argv)

    repo_root = Path(args.repo_root) if args.repo_root else _default_repo_root()
    live_root = Path(args.live_root) if args.live_root else None

    sync = StateSync(repo_root=repo_root, live_root=live_root,
                     cred_rules_path=args.cred_rules,
                     restore_force=args.restore_force)

    try:
        if args.diff:
            return sync.run_diff()
        if args.dry_run:
            return sync.run_dry_run()
        if args.restore:
            return sync.run_restore()
        return sync.run_sync(commit=not args.no_commit)
    except Exception as exc:  # surface a clean message for cron consumers
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
