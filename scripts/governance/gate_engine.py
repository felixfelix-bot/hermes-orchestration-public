#!/usr/bin/env python3
"""gate_engine.py — D-128 tiered quality-gate evaluation (pure + CLI).

Classifies a task into a tier (code | docs), then evaluates the completion
evidence against the tier's required gates:

  tests_green            a passing test/smoke run is recorded
  cold_cross_family_review  an ASSERTED APPROVED review by a *different* model family
  pushed_or_consolidated a push / PR / consolidation branch is recorded
  coverage               optional coverage % >= threshold

`code` tier is enforced (block); `docs` is advisory. Unknown ⇒ code (fail safe).

Pure functions are unit-tested (tests/test_gate_engine.py). CLI:
  gate_engine.py evaluate --board B --task T [--json]
  gate_engine.py classify --board B [--tags a,b] [--json]
  gate_engine.py family --model glm-5.3
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

def _resolve_hermes() -> Path:
    """Resolve the Hermes data root, tolerating HERMES_HOME pointing at a profile.

    A profile dir (``<root>/profiles/<name>``) would otherwise send BOARDS and
    GATES to the wrong place — the 'gate never fires' bug. If HERMES_HOME looks
    like a profile, fall back to the ``.hermes`` root.
    """
    env = os.environ.get("HERMES_HOME")
    if env:
        p = Path(env).expanduser()
        if "profiles" in p.parts:
            i = p.parts.index("profiles")
            root = Path(*p.parts[:i]) if i else Path(os.sep)
            return root
        return p
    return Path(os.path.expanduser("~/.hermes"))


HERMES = _resolve_hermes()
BOARDS = HERMES / "kanban" / "boards"
PROFILES = HERMES / "profiles"
GATES = HERMES / "bot" / "gates.json"
DEFAULT_GATES = Path(__file__).resolve().parent / "gates.default.json"
REPO_GATES = Path(__file__).resolve().parents[2] / "scripts" / "governance" / "gates.default.json"


def live_drift_paths(state_path: str | Path | None = None) -> list[str]:
    """Unmanaged live edits to authority=repo files (Phase L / L4).

    Written by the repo-drift-check timer (`repo_drift_state.json`). Absent or
    unreadable => [] (fail-open: never block merely because the auditor hasn't
    run). Non-empty => a card cannot complete until live matches origin/master.
    """
    p = Path(os.path.expanduser(str(state_path))) if state_path else Path(
        os.path.expanduser(os.environ.get("REPO_DRIFT_STATE")
                           or str(HERMES / "bot" / "repo_drift_state.json")))
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return []
    d = data.get("drifted") if isinstance(data, dict) else None
    return [str(x) for x in d] if isinstance(d, list) else []

# Fail-closed sentinel: an unreadable/invalid spec must block, never pass.
GATES_FAIL_CLOSED = {
    "version": 1,
    "default_tier": "code",
    "__spec_error__": True,
    "tiers": {
        "code": {"enforce": "block",
                 "require": ["gates_spec", "tests_green", "ci_evidence",
                             "cold_cross_family_review", "pushed_or_consolidated"]},
        "docs": {"enforce": "advisory", "require": ["pushed_or_consolidated"]},
    },
    "families": {},
}

# CI-evidence contract (D-132). Task evidence must carry one canonical line:
#   ci_evidence repo=<owner/repo> head=<sha> [ref=<ref>]
RE_CI_LINE = re.compile(r"^\s*ci[_ ]evidence\b.*$", re.I | re.M)
RE_CI_REPO = re.compile(r"\brepo\s*[:=]\s*([A-Za-z0-9._/@-]+)", re.I)
RE_CI_HEAD = re.compile(r"\bhead\s*[:=]\s*([0-9a-fA-F]{7,64})\b")
RE_CI_REF = re.compile(r"\bref\s*[:=]\s*(\S+)")

CI_GREEN, CI_RED, CI_NO_RESULTS, CI_UNAVAILABLE = (
    "green", "red", "no_results", "unavailable")

# process-lifetime cache keyed by (bin, repo, head, ref)
_CI_CACHE: dict = {}

RE_TEST = [
    re.compile(r"\b\d+\s+passed\b", re.I),
    re.compile(r"\btests?\s+pass(?:ed|ing)?\b", re.I),
    re.compile(r"\ball\s+tests?\s+green\b", re.I),
    re.compile(r"\bexit(?:_code)?[\s:=]+0\b", re.I),
    re.compile(r"\b(?:pytest|npm test|cargo test|go test|bun test)\b.*\b(?:ok|pass|green)\b", re.I),
]
RE_COVERAGE = re.compile(r"(?:coverage[\s:=]*|)(\d{1,3}(?:\.\d+)?)\s*%", re.I)
RE_APPROVE = re.compile(r"\bAPPROVED\b")
RE_MODEL = re.compile(r"(?:reviewer[_\s-]*model|model)\s*[:=]\s*([A-Za-z0-9._:\-/]+)", re.I)
# pushed_or_consolidated (D-128 floor): a push / PR / consolidation IS recorded.
#
# History. The original pattern's first arm was a bare `\bpushed?\b`, so any
# prose carrying the word "push" credited the gate -- including the honest
# denial the gate exists to contradict. Measured live on this board: run 342 and
# re-confirmed run 358, `evaluate --board tollgate-module-basic-go --task
# t_2d76f1b5` reported `passed: [..., pushed_or_consolidated, ...]` while the
# commit was on NO remote and the card's own disclosure said "this run pushed
# nothing, opened no PR, and merged nothing". That inverts an honest worker's
# disclosure into a passing gate, which is worse than a miss: the card reaches
# the code floor's push component with nothing landed, and an auditor reading
# `passed` is misled. The docs-tier sibling (t_a668f511) read
# `passed: [pushed_or_consolidated]` on "there is nothing to commit or push".
#
# This is the same defect class `pr_branch_asserted()` (below) was written for:
# a bare pattern cannot tell an ASSERTION from a quotation, a mention, or a
# refusal. `pushed` therefore gets the same treatment -- `pushed_asserted()` is
# the only entry point, and the bare pattern is gone.
#
# RE_PUSH_VERB (object-shaped) -- a push VERB carrying a push OBJECT:
#   `pushed <ref>`, `pushed to <remote>`, `git push -u <remote> <branch>`,
#   `<sha> pushed`, `<ref> pushed`, `branch ... pushed`.
# RE_PUSH_PR_REF (structural) -- a GitHub PR reference (`/pull/<N>`, `PR #<N>`,
#   the words `pull request`). A denial cannot forge one: "no PR" names no
#   number. This replaces the old bare `\bconsolidat(?:ed|ion)\b` /
#   `\bgithub\.com/\S+` arms, which credited any sentence merely CONTAINING the
#   word -- including "consolidated: n/a -- nothing to push".
# RE_PUSH_BARE -- the plain verb/noun, the widest path. A real fleet card records
#   a push in prose of every shape ("Commit 94ae32d (13 files) pushed
#   origin/master", "P3 merged to main (482c307) + pushed.", "HEAD==origin/main==
#   2f3976d pushed."), so the bare word stays credited -- but only when its own
#   clause does not deny it.
#
# The `consolidated:` half of the floor is NOT re-implemented here: it already
# has an authoritative hardened matcher, `consolidated_present()`, which rejects
# illustrative/fenced examples and template variables. Duplicating it was tried
# and re-credited the very illustrative cases its own suite denies
# (CONSOLIDATED_ILLUSTRATIVE), so the fallback delegates to it instead.
#
# Negation handling is the heart of this fix. Every arm is vetted by ONE
# clause-local check, `_push_denied()`, deliberately not a whole-line veto: a
# whole-line veto was measured against the live fleet (506 cards with evidence)
# and denied 12 cards' genuine credit, because unrelated negations share the
# line ("no --no-verify" beside a real push; "reviewer=null" beside
# "HEAD==origin/main==2f3976d pushed"). The check therefore looks for a denial
# either in the <=40 chars of the SAME clause before the match (the window stops
# at the last `,` `;` `.`, so "no CI, but pushed to origin" keeps its credit) or
# in the <=12 chars immediately after it (`pushed nothing`). A match that SPANS
# its own negator ("branch was never pushed") is caught separately.
#
# Fenced blocks are NOT skipped: real accepted evidence is routinely fenced (see
# CONSOLIDATED_GENUINE in tests/test_gate_engine.py), so pruning fences would
# cost genuine credit.
# Same shape as RE_PR_REF (defined below for the PR machinery); spelled out
# here so the push arms stay self-contained.
RE_PUSH_PR_REF = re.compile(
    r"github\.com/\S+/(?:pull|pulls)/\d+|\bPR\s*#?\d+|\bpull request\b", re.I)
_REMOTE_NAME = r"(?:origin|upstream|fork|mirror|ngit|tsc-fork)"
RE_PUSH_VERB = re.compile(
    # `push(ed) [-u|-f|--set-upstream|--force] [to] <ref-like | named remote>`
    r"\bpush(?:ed)?\s+(?:-u\s+|--set-upstream\s+|--force\s+|-f\s+|to\s+)?"
    r"(?:[A-Za-z0-9._-]+/[A-Za-z0-9._/-]+|refs/[A-Za-z0-9._/-]+"
    r"|\b" + _REMOTE_NAME + r"\b)"
    # `push(ed) ... to <ref | named remote>` -- "pushed main to origin"
    r"|\bpush(?:ed)?\s+(?:[A-Za-z0-9._/-]+\s+){0,2}?to\s+"
    r"[A-Za-z0-9._/-]+\b"
    # `<sha> pushed` / `<ref> pushed` / `branch ... pushed`
    r"|\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\s+pushed\b"
    r"|\b[A-Za-z0-9._-]+/[A-Za-z0-9._/-]+\s+pushed\b"
    r"|\bbranch\b[^\n]{0,60}?\bpushed\b"
    # an explicit git push invocation. PR #287 round-2 cold review
    # (worker-reviewer-glm, 2026-10-01): this arm used to end `\s+\S`, and the
    # single `\S` consumed the FIRST CHARACTER of the next word -- `git push
    # failed` matched as `git push f`, leaving `ailed` for the after-window, so
    # the most natural way an honest worker discloses a failed push credited
    # the gate. The `\b` alone lets the after-window see the negator intact
    # (`git push failed` -> " failed" matches `fail\w*`). The `\S` only ever
    # LOOKED narrower: `git push --force rejected by remote` still denies
    # (the `\S` ate `-`, not the negator), so no genuine shape depended on it.
    r"|\bgit\s+push\b",
    re.I)
# Round-4 minor: this was `\bpushed?\b`, i.e. "pushe" + optional "d", which
# matched `pushed`/`pushe` but NEVER the bare noun/verb `push`. `push(?:ed)?`
# matches both (`consolidated: n/a -- nothing to push` had no bare match at all).
RE_PUSH_BARE = re.compile(r"\bpush(?:ed)?\b", re.I)
_PUSH_NEG = (
    r"\b(?:not|never|no|nor|nothing|nowhere|nope|none|without|cannot|can't"
    r"|unable"
    r"|fail(?:ed|s)?|fail(?:ure|ures)|reject(?:ed|s)?|deni(?:ed|es|al)"
    r"|declin(?:e|ed|es)|refus(?:e|ed|es)|skip(?:ped|s)?|omit(?:ted|s)?"
    r"|avoid(?:ed|s)?|abstain(?:ed|s)?|withh(?:eld|old)"
    r"|didn't|doesn't|don't|wasn't|weren't|isn't|aren't|hasn't|haven't"
    r"|hadn't|won't)\b"
    r"|\b(?:did|does|do|was|were|is|are|has|have|had)\s+not\b"
    r"|\bn\s*/\s*a\b")
RE_PUSH_DENIAL = re.compile(_PUSH_NEG, re.I)
RE_PUSH_NEG_BEFORE = re.compile(_PUSH_NEG + r"[^,;.\n]{0,20}$", re.I)
# The after-window body, shared by the prose window and the CLI window below.
_PUSH_NEG_AFTER = (
    r"(?<![\w./-])(?:\bnothing\b|\bn\s*/\s*a\b|\bnone\b|\bno\s+\S"
    r"|\bno(?:where|pe)\b"
    # PR #287 round-2 (R2): a sentence-final bare `no` -- `Pushed: no.`,
    # `pushed no.` -- is the label form a worker writes when the push did NOT
    # happen, but the round-1 `no\s+\S` narrowing (which protects
    # `--no-verify`) needs a FOLLOWING word and so never saw it. The lookahead
    # fails on `--no-verify` on purpose: the char after `no` there is `-`,
    # which is neither clause punctuation nor whitespace nor end-of-line, so
    # `git push --dry-run --no-verify origin HEAD` keeps its credit.
    r"|\bno\b(?=[.,;:!?)\]]?(?:\s|$))"
    r"|not\s+pushed|never\s+pushed|no\s+push|\bnot\b|declin\w*|refus\w*|fail\w*"
    r"|deni\w*|reject\w*|withh(?:eld|old)|avoid\w*|abort\w*|skip\w*|omit\w*)")
# Prose after-window: 12 chars, clause-local. The `(?<![\w./-])` guard (round-4)
# stops a negator EMBEDDED in a token from counting: `nothing` in
# `fix/nothing-branch` and `no` in `--no-verify` are not negations.
RE_PUSH_NEG_AFTER = re.compile(r"^[^,;.\n]{0,12}?" + _PUSH_NEG_AFTER, re.I)
# PR #287 round-4 cold review (2026-10-02): the round-2 delta (`c17f1eee`) fixed
# `git push <negator>` but kept a 12-char after-window, and the bare
# `\bgit\s+push\b` arm matches only the two words -- so a negator sitting BEHIND
# A FLAG was never seen, and `pushed_asserted()` credited the denial:
#   `git push --force was rejected`              (negator 13 chars past the verb)
#   `git push --no-verify rejected`              (13)
#   `git push --follow-tags rejected`            (14)
#   `git push --force-with-lease rejected`       (20)
#   `git push --set-upstream origin rejected`    (24)
# An explicit `git push` is a COMMAND LINE, so a flag (and its argument) may sit
# between the verb and its negator; the window is therefore widened to 40. It
# stays clause-local (`[^,;.\n]` still cannot cross `,`/`;`/`.`/newline), and it
# is applied ONLY when the match is an explicit `git push` (see `_push_denied`),
# so prose that merely CONTAINS "pushed" is never widened -- the fleet line
# `pushed successfully but no PR` must keep crediting.
RE_PUSH_NEG_AFTER_GIT = re.compile(r"^[^,;.\n]{0,40}?" + _PUSH_NEG_AFTER, re.I)
# `\bgit\s+push\b` as a whole match, so `_push_denied` can tell an explicit CLI
# invocation from a prose `pushed`. `RE_GIT_BEFORE` catches the bare `push` token
# of the same invocation by looking for the `git ` that precedes it.
RE_GIT_PUSH = re.compile(r"\bgit\s+push\b", re.I)
RE_GIT_BEFORE = re.compile(r"\bgit\s+$")
# The push VERB's own object, read from inside the matched span. An arm like
# RE_PUSH_VERB legitimately matches `pushed to <remote>`, so it also matches
# `pushed NOTHING to <remote>` — a denial whose negator sits INSIDE the match and
# therefore escapes both the before-window and the after-window. (Cold review of
# PR #287, deepseek-v4-pro, 2026-10-01: "pushed nothing to origin" credited.)
# Anchored at `^\s*` so only an IMMEDIATE negative object denies: `pushed
# origin/master`, `pushed to origin` and `pushed fix/nothing-branch` still credit.
# `nowhere` / `nope` (round-2, R3): `nothing` was enumerated but its synonyms
# were not, so "pushed nowhere" / "pushed nope" still credited.
RE_PUSH_OBJECT_NEG = re.compile(
    r"^\s*(?:\bnothing\b|\bnone\b|\bno\b|\bno(?:where|pe)\b"
    r"|\bn\s*/\s*a\b|\bnot\b)", re.I)
# The push verb token itself, so the object it governs can be read from the span.
RE_PUSH_TOKEN = re.compile(r"\bpush(?:ed)?\b", re.I)


def _push_denied(line: str, start: int, end: int) -> bool:
    """True when the push evidence at [start,end) is denied in its own clause.

    The before-window stops at the last clause separator, so
    "no CI, but pushed to origin" keeps its credit while "no branch was pushed",
    "never pushed to origin" and "this run pushed nothing" do not.
    """
    before = line[max(0, start - 40):start]
    cut = max((before.rfind(c) for c in ",;."), default=-1)
    if cut >= 0:
        before = before[cut + 1:]
    if RE_PUSH_NEG_BEFORE.search(before):
        return True
    # A match that SPANS its own negator would hide it from the before-window:
    # check the matched span up to the push token ("branch was never pushed"),
    # and the object the verb governs ("pushed nothing to origin").
    span = line[start:end]
    last = None
    for vm in RE_PUSH_TOKEN.finditer(span):
        last = vm
    if last is not None:
        if last.start() > 0 and RE_PUSH_DENIAL.search(span[:last.start()]):
            return True
        if RE_PUSH_OBJECT_NEG.search(span[last.end():]):
            return True
    # An explicit `git push` is a CLI invocation: widen the after-window so a
    # flag between the verb and its negator is seen (PR #287 round-4). Prose
    # matches keep the 12-char window, and both are clause-local.
    window = (RE_PUSH_NEG_AFTER_GIT if _is_explicit_git_push(line, start, end)
              else RE_PUSH_NEG_AFTER)
    return bool(window.search(line[end:]))


def _is_explicit_git_push(line: str, start: int, end: int) -> bool:
    """True when the match at [start,end) is an explicit `git push` invocation.

    Either the span IS the git arm (`\\bgit\\s+push\\b` matched whole), or the
    match is the bare `push`/`pushed` token the git arm's verb re-matches --
    identified by an immediately preceding `git ` (`the git push`, not `digit`).
    """
    if RE_GIT_PUSH.fullmatch(line[start:end]):
        return True
    return bool(RE_GIT_BEFORE.search(line[max(0, start - 8):start]))


def pushed_asserted(text: str = "") -> bool:
    """True only when `text` RECORDS a push / PR / merge (D-128 floor).

    Callers must use this instead of any bare `push` search: the word alone
    cannot tell an assertion from a denial, and the pre-2026-10 pattern credited
    "this run pushed nothing" (tollgate-module-basic-go:t_2d76f1b5, runs 342 /
    358) and "there is nothing to commit or push" (t_a668f511). The four credit
    paths and the negation rule are documented at the patterns above.
    """
    for raw in (text or "").splitlines():
        # strip markdown emphasis so `**pushed** origin/master` is still a push
        line = raw.replace("*", "").replace("`", "")
        for rx in (RE_PUSH_VERB, RE_PUSH_PR_REF):
            for m in rx.finditer(line):
                if not _push_denied(line, m.start(), m.end()):
                    return True
        for m in RE_PUSH_BARE.finditer(line):
            if not _push_denied(line, m.start(), m.end()):
                return True
    # The `consolidated:` evidence line is the other half of the floor component
    # and already has its own hardened matcher (concrete value, not illustrative).
    return consolidated_present(text)

# secrets_clean (§19.2): the task must attest a clean secret scan AND the gate
# independently re-scans the task evidence + attachments. Attestation line:
#   secret-scan: clean (gitleaks 8.21.2)   |   secret-scan: clean (regex fallback)
RE_SECRET_CLEAN = re.compile(r"secret-scan:\s*clean", re.I)
RE_SECRET_TOOL = re.compile(r"secret-scan:\s*clean\s*\(([^)]*)\)", re.I)

# High-signal detectors, kept in-code (not read from disk) so the gate works no
# matter where gate_engine is installed. The keyword-anchored 64-hex rule is the
# §22.5 gap-closer (bare 64-hex keys otherwise match nothing).
SECRET_DETECTORS = (
    re.compile(r"nsec1[a-z0-9]{20,}"),
    re.compile(r"sk-(?:or-v1-)?[A-Za-z0-9-]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE" r" KEY"),
    re.compile(r"(?i)(?:nsec[_ -]?hex|private[_ -]?key|mnemonic|secret[_ -]?key)"
               r"[^\n:=`]{0,15}?[:=]\s*[\"'` ]?[0-9a-f]{64}\b"),
)
# Known non-secret placeholders / all-zero keys (allowlisted by value).
SECRET_ALLOWLIST = re.compile(
    r"nsec1(?:mock|qqqqq|deleg|coord|local|u70xp|vl029)[0-9A-Za-z]*"
    r"|\b0{64}\b", re.I)


def _read(p, d=None):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return d


def _to_epoch(v) -> int:
    """Coerce a task timestamp to unix seconds.

    Boards are inconsistent: integers, floats, and ISO-8601 text all appear.
    Unknown/empty values yield 0.
    """
    if v is None:
        return 0
    if isinstance(v, bool):
        return 0
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip()
    if not s:
        return 0
    try:
        return int(float(s))
    except ValueError:
        pass
    try:
        return int(_dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0


def enforce_since_ts(gates: dict | None = None) -> int:
    """Global grandfather cutoff (unix secs). 0 = enforce for all tasks.

    Resolution order: spec top-level ``enforce_since_ts`` then the
    ``GATES_ENFORCE_SINCE_TS`` env var (set by the cron wrapper from
    inventory). Tasks whose effective time predates the cutoff are exempt
    from *all* gates (D-132 grandfather addendum).
    """
    g = gates or load_gates()
    v = g.get("enforce_since_ts")
    if v is None:
        v = os.environ.get("GATES_ENFORCE_SINCE_TS")
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


# Gates that can never be dropped from the code tier, even by an edited spec.
# `ci_evidence` is non-negotiable (D-132): a code task's review must consume CI.
# `review_artifact` is non-negotiable (D-128 §20): a review must be written to a
# file/attachment so a truncated chat message never forces a token-wasting re-run.
MANDATORY_CODE_GATES = ("ci_evidence", "review_artifact", "review_published",
                        "consolidated", "review_benchmark_floor",
                        "secrets_clean", "pr_branch_naming", "no_live_drift")

RE_FULL_REVIEW = re.compile(r"FULL_REVIEW\s*[:=]\s*(\S+)", re.I)

# delivery_evidence (D-144): the delivery-tier counterpart of ci_evidence.
# A code card proves it passes CI; a delivery-only card has no code to prove, so
# it must prove the artifact PUBLISHED somewhere a human can open — a PR comment
# or review, a release, a blob/commit, or a raw artifact URL. Prose asserting
# "delivered" is not evidence.
#
# HARDENED 2026-10-06 (cold cross-family review of PR #10, merged 2ac12fd). The
# first version was ONE regex applied to the AGGREGATE evidence blob (result +
# the last 30 comments) and it credited three things it must not:
#   * the card's own INSTRUCTIONS — "post the evidence to <PR URL>" is a
#     sentence about what to do, and the card D-144 exists for is exactly that
#     shape, so the gate was satisfied by the URL in its own task text (the
#     `/pull/1` incident card was one dispatch away from false credit);
#   * a FAILURE report — "could not post to …/pull/12" matched `/pull/\d+`;
#   * `\S+\.(?:mp4|png|webm)` unanchored, so `http://a.png` and any bare
#     filename matched, and `…invalid/x/blob/y` credited the `/blob/` branch.
# The shape now: a host-anchored URL with a real path, on a host that could
# resolve, evaluated ONLY against `delivery_evidence_text()`.
RE_DELIVERY_URL = re.compile(
    r"https?://(?P<host>(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,})"
    r"(?::\d+)?(?P<path>/[^\s<>\"')\] ]*)", re.I)

# The path shapes only a PUBLISHED artifact carries.
RE_DELIVERY_PATH = re.compile(
    r"/pull/\d+|/releases?(?:/|$)|/blob/|/commit/|/issues?/\d+|/discussions?/\d+"
    r"|/merge_requests/\d+|/-\/\S+"
    r"|/[0-9a-f]{32,}(?:$|[?#])"
    r"|/[\w.-]+\.(?:mp4|webm|mov|mkv|png|jpe?g|webp)(?:$|[?#])", re.I)

# Hosts that can never name a published artifact: the RFC-2606 documentation
# names (example/invalid/localhost), the RFC-6761 special-use TLDs, and a host
# whose last label is a FILE EXTENSION — `https://a.png/x.mp4` is the tell, and
# it is the class the review's `http://a.png` counterexample belongs to. Same
# fail-safe rule RE_CONSOLIDATED already applies to merge URLs.
RE_PLACEHOLDER_HOST = re.compile(
    r"(?:^|\.)(?:example|invalid|localhost)(?:\.|$)"
    r"|\.(?:local|test|internal)$"
    r"|\.(?:mp4|webm|mov|mkv|png|jpe?g|webp|gif|txt|md)$", re.I)

# A URL carrying a format placeholder is a documented SHAPE, not a link.
RE_TEMPLATED_URL = re.compile(r"%s|\$\{|<[A-Za-z_]|\{[A-Za-z_]|\.\.\.")

# Raw-content hosts: the artifact IS the path, so there is no /blob/-style
# marker to look for — only "a path deep enough to name a file".
RE_RAW_CONTENT_HOST = re.compile(
    r"^(?:raw\.githubusercontent\.com|raw\.github\.com|"
    r"objects\.githubusercontent\.com)$", re.I)

# Hosts where the HOST ITSELF names the artifact and the path is an opaque id:
# a gist, or a Nostr event viewer (njump is the fleet's usual link shape for a
# published note). Blossom is covered by the content-addressed path pattern
# above — it serves /<sha256> with no file extension at all.
RE_ARTIFACT_HOST = re.compile(
    r"^(?:gist\.github\.com|njump\.me|njump\.to|nostr\.band|iris\.to|"
    r"primal\.net|blossom\.[A-Za-z0-9.-]+)$", re.I)


# A URL quoted inside a FAILURE report is not evidence: "Blocked: could not post
# to …/pull/12" names exactly the URL a success would, so the URL shape alone
# cannot tell them apart and a negation has to be read as well.
#
# SCOPE (cold review of #11): the window is the text immediately BEFORE the URL,
# not its line. Line scope was evaded by a single newline ("failed to publish
# the artifact\n<URL>" credited) and simultaneously killed a retried success
# whose line narrated the earlier failure. A preceding window fixes both: only
# the clause that INTRODUCES the URL can disqualify it. 100 chars, deliberately
# generous (fail closed), and it may cross a newline on purpose.
DELIVERY_NEGATION_WINDOW = 100

# The lexicon must cover how failure is actually written. `\w+n['’]t` catches
# every contraction (wasn't, didn't, hasn't, couldn't, won't) — the first
# version enumerated them and missed most.
RE_DELIVERY_NEGATION = re.compile(
    r"\b(?:\w+n['’]t|cannot|unable to|fail(?:ed|ure|s)?|blocked|denied|refused|"
    r"no write access|not yet|"
    r"(?:could|did|was|were|is|are|has|have|had|do|does|will|would) not|"
    r"not (?:posted|published|delivered|uploaded|attached|committed))\b", re.I)


def delivery_evidence_present(text: str) -> bool:
    """True when ``text`` carries a URL that proves an artifact was PUBLISHED.

    Regex-only by design: this runs per tick for every board and must never make
    a network call. Residual limit, stated not implied — a hand-typed
    bogus-but-plausible host (``https://acme-notreal.com/x.mp4``) is not
    detectable without a DNS/HTTP lookup and is NOT caught here. What IS caught
    is the classes the review falsified: a filename with no host at all, a host
    that cannot resolve, a templated URL, and a URL quoted inside the failure
    report that says it was NOT posted.
    """
    text = text or ""
    for m in RE_DELIVERY_URL.finditer(text):
        if RE_TEMPLATED_URL.search(m.group(0)):
            continue
        if RE_DELIVERY_NEGATION.search(
                text[max(0, m.start() - DELIVERY_NEGATION_WINDOW):m.start()]):
            continue
        host = m.group("host") or ""
        path = m.group("path") or ""
        if RE_PLACEHOLDER_HOST.search(host):
            continue
        if RE_RAW_CONTENT_HOST.match(host) and path.count("/") >= 2:
            return True
        if RE_ARTIFACT_HOST.match(host) and path.count("/") >= 1:
            return True
        if RE_DELIVERY_PATH.search(path):
            return True
    return False


def delivery_evidence_text(conn: sqlite3.Connection, task_id: str,
                           result: str | None, completed_at) -> str:
    """The surfaces a card CANNOT pre-fill: its own RESULT, plus the comments
    written AFTER it completed.

    Scoping is the fix for the review's first finding. The aggregate evidence
    blob (``evidence_text``) leads with the card's own instructions, so a card
    whose text says "post the evidence to <PR URL>" credited the delivery gate
    with the sentence telling the worker what to do — which is precisely the
    card D-144 was written for. A pre-completion comment is instruction surface
    or work-in-progress; the RESULT, and any comment posted after completion,
    are the card's claim that the artifact exists.
    """
    parts = [result or ""]
    cut = _to_epoch(completed_at)
    if cut:
        try:
            for body, created in conn.execute(
                    "select coalesce(body,''), created_at from task_comments"
                    " where task_id=?", (task_id,)):
                c = _to_epoch(created)
                # >= on purpose (cold review of #11): completing and commenting
                # land in the same unix second when a worker does both in one
                # turn, and a strict > silently dropped that evidence. Residual,
                # stated: a comment written in that same second is treated as
                # post-completion even if it predates the completion write by
                # milliseconds. The RESULT is the primary surface; this is the
                # follow-up-comment convenience path.
                if c and c >= cut:
                    parts.append(body or "")
        except sqlite3.Error:
            pass
    return "\n".join(parts)

def pcb_evidence_text(conn: sqlite3.Connection, task_id: str,
                      completed_at) -> str:
    """The ONLY surface Gate 2.10 evidence may come from: comments the DB
    timestamps at or after `completed_at` (round-2 review R2-3).

    Deliberately narrower than `delivery_evidence_text`, whose first element is
    the card's RESULT: the result column carries no timestamp of its own, so a
    line inside it can never prove it was written AFTER completion — the card
    is written by the worker before the gate ever runs, and a sandbox card
    with `completed_at=0` and both lines already in `result` passed both pcb
    gates. A comment row has its own `created_at`, which is exactly the proof
    AC3 asks for. Same-second comments are included (the documented >= rule).
    No completion timestamp => no qualifying surface at all (empty string).
    """
    cut = _to_epoch(completed_at)
    if not cut:
        return ""
    parts: list[str] = []
    try:
        for body, created in conn.execute(
                "select coalesce(body,''), created_at from task_comments"
                " where task_id=?", (task_id,)):
            c = _to_epoch(created)
            if c and c >= cut:
                parts.append(body or "")
    except sqlite3.Error:
        pass
    return "\n".join(parts)


# A *published* review: a concrete GitHub PR review or comment URL for the PR
# under review (e.g. .../pull/1318 or .../pull/1318#issuecomment-5691681965).
RE_GH_PR_URL = re.compile(
    r"github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/pull/\d+(?:#[\w-]+)?", re.I)

# t_daf12443: a bare PR link is a MENTION, not proof a review was published.
# `review_published` must be credited only by GitHub's OWN anchor for a posted
# comment/review — an anchor exists only once something was actually posted:
#   #issuecomment-<id>       an issue-level PR comment
#   #pullrequestreview-<id>  a submitted review
#   /reviews                 the PR's reviews list
#   /files#r<id>             an inline review comment
RE_GH_REVIEW_ANCHOR = re.compile(
    r"github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/pull/\d+"
    r"(?:#(?:issuecomment|pullrequestreview|discussion_r)-?\d+"
    r"|/reviews(?:#[\w-]+)?"
    r"|/files#r\d+)",
    re.I)

# Consolidated (done == landed): a merge SHA into the default branch, or (fork /
# third-party repos) a single open upstream PR URL (D-116). A bare push no longer
# satisfies completion.
#
# t_d94839f1: credited by an ILLUSTRATIVE line. The pattern used to be
# `consolidated\s*[:=]\s*(?:merged?\s+[0-9a-f]{7,40}|pr\s+https?://\S+)`, matched
# ANYWHERE in the evidence blob, so a card that merely DOCUMENTED the shape of
# the evidence it intended to produce credited the fleet's "done == landed"
# gate. hermes-for-friends:t_4112c589 comment 169 quoted, as an illustration of
# what option (C) would emit:
#     consolidated: pr https://github.com/OpenTollGate/…/pull/<N>
# No such PR existed, and the next `gate_engine.py evaluate` passed
# `consolidated` for that card (its sibling `pr_branch_naming` stayed missing —
# that gate had already been hardened the same way in t_7589d2c1/t_63f0ddb9).
#
# Two rules, both empirical over the live fleet (174 boards / 5972 tasks,
# 2026-09-19; every genuine evidence line on every board still credits):
#   1. a CONCRETE value: merge sha hex, or a URL that is really
#      `host/owner/repo/pull/<digits>` on a host that can host a PR. A bare
#      host, a `%s`/`{{var}}`/`<var>`/`N` template, or example.com/.invalid/
#      localhost is a documented shape, not a landed PR.
#   2. not in an ILLUSTRATIVE context: the line itself, the line immediately
#      above it, or the line immediately below it carrying an illustration
#      marker ("as an illustration", "Example evidence line:", "(hypothetical)",
#      …). Scoped to the adjacent lines on purpose: the wording of a refusal
#      elsewhere in a long comment must not disarm a real assertion.
RE_CONSOLIDATED = re.compile(
    r"consolidated\s*[:=]\s*(?:merged?\s+[0-9a-f]{7,40}"
    r"|pr\s+https?://[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}"
    r"/[^\s/]+/[^\s/]+/(?:pull|pulls)/\d+)", re.I)
# A template variable / documented shape standing where a concrete value must
# be (`<N>`, `<slug>`, `{{org}}`, `%s`, `PR_URL`, `…/pull/N`).
RE_CONSOLIDATED_PLACEHOLDER = re.compile(
    r"[<>{}]|%s|%\(|\bPR_URL\b|\bN/?A\b|/N\b|/N/|\bplaceholder\b|\bTODO\b"
    r"|\bslug\b|\bsha\b|\bSHA\b|\bHEAD\b|\bnumeric\b", re.I)
# A host that cannot host the PR being cited.
RE_CONSOLIDATED_FAKE_HOST = re.compile(
    r"https?://(?:example\.(?:com|org|net)|localhost|[\w.-]*\.(?:invalid|test|example))"
    r"(?::\d+)?(?:/|$)", re.I)
# The illustration markers. Deliberately NOT a bare `example\b`: real accepted
# cards write "(D-116; not a quoted example)" next to genuine evidence.
RE_CONSOLIDATED_ILLUSTRATIVE = re.compile(
    r"illustrat\w*|hypothetical\w*|placeholder|pretend\w*|made[- ]up|fictional"
    r"|imaginary|\bsample\b|as an example|example\s+(?:only|evidence|line)"
    r"|^\s*example\b|e\.g\.|for\s+instance|would\s+(?:produce|be|look|read)"
    r"|should\s+(?:be|read)|non-?existent|not\s+real|the\s+shape\s+of"
    r"|\btemplate\b|intend\w*\s+to|documenting|to\s+be\s+produced", re.I)

# Review benchmark floor: the review must record which model produced it
# (D-115 reviewer_model) and, optionally, its family tier.
RE_REVIEWER_MODEL = re.compile(
    r"reviewer[_\s-]*model\s*[:=]\s*([A-Za-z0-9._:/@-]+)", re.I)
RE_REVIEW_TIER = re.compile(r"review[_\s-]*tier\s*[:=]\s*(tier/[A-Za-z0-9._-]+)", re.I)

# pr_branch_naming (D-135 §23): when a task references an open PR, its branch
# must be `pr/<slug>`; evidence line `pr-branch: pr/<slug>`.
RE_PR_REF = re.compile(
    r"github\.com/\S+/(?:pull|pulls)/\d+|\bPR\s*#?\d+|\bpull request\b", re.I)
# D-135 §23 exemption list — the SINGLE SOURCE OF TRUTH is the pre-push guard
# (scripts/git/pr-branch-guard.sh: EXEMPT_EXACT / EXEMPT_PREFIX, "the only thing
# that decides whether a push may skip the pr/ prefix"). The gate mirrors it and
# tests/test_gate_engine.py::test_pr_branch_exemptions_match_the_guard pins the
# two lists together, so neither can drift.
#
# Why the gate needs it at all (plebeian-pr-reviews:t_3251294b): D-135 exempts
# master/main/maintenance and the archive|dependabot|copilot|ci|release|hotfix
# prefixes, but `pr_branch_naming` accepted only a literal `pr/<slug>`. A review
# card whose PR head really is `ci/e2e-gate-coverage` (t_68620701 / PR #1347)
# therefore had exactly two ways to pass: write a FALSE `pr/...` line, or take a
# per-card waiver that skips all eleven code-tier gates. Both are worse than
# reading the same exemption list the hook already enforces.
D135_EXEMPT_EXACT = ("master", "main", "maintenance")
D135_EXEMPT_PREFIX = ("archive", "dependabot", "copilot", "ci", "release",
                      "hotfix")


def d135_exempt_branch(branch: str = "") -> bool:
    """True when `branch` may skip the `pr/<slug>` rule (D-135 §23).

    Mirrors pr-branch-guard.sh `_is_exempt()`: an exact exempt name, or one
    whose LEADING segment is an exempt prefix with a non-empty remainder
    (`ci/x` yes; bare `ci` and `ci/` no — fail closed, since neither is a
    branch). An optional `refs/heads/` lead is stripped so a card may cite the
    full ref name. Case-sensitive, like git branch names and the hook.
    """
    b = (branch or "").strip().strip("`").strip()
    if b.startswith("refs/heads/"):
        b = b[len("refs/heads/"):]
    if b in D135_EXEMPT_EXACT:
        return True
    head, sep, rest = b.partition("/")
    return bool(sep) and head in D135_EXEMPT_PREFIX and bool(rest.strip("/"))


RE_PR_BRANCH = re.compile(
    r"pr-branch\s*[:=]\s*`?(pr/(?=[A-Za-z0-9])[A-Za-z0-9._/-]*[A-Za-z0-9/])",
    re.I)
# The same key, but capturing whatever branch-shaped token follows; the VALUE is
# then judged by d135_exempt_branch() rather than by the pattern, so the D-135
# list lives in exactly one place (above) and the regex cannot disagree with it.
RE_PR_BRANCH_EXEMPT = re.compile(
    r"pr-branch\s*[:=]\s*`?([A-Za-z0-9][A-Za-z0-9._/-]*)", re.I)
# A `pr-branch:` token is an ASSERTION only when it is a *bare, line-initial*
# evidence line. A quotation is not a claim, and neither is prose that declines
# to make one. plebeian:t_a27d2142 comment 175 read "I am not writing a
# <inline-code pr-branch token>" and a raw prose search credited
# `pr_branch_naming` on a card whose branch was not `pr/<slug>`
# (plebeian:t_7589d2c1, D-135 §23).
#
# RE_ASSERT_LEAD is the ONLY thing allowed to precede the key on its line:
# emphasis/bullet decoration, list numbering, a date, or a PR reference.
# Refusal prose ("I am not writing …", "no … line is asserted", "I decline
# to …") cannot be built out of those tokens, so no phrasing of a refusal can
# credit the gate — while every accepted form real cards already use stays
# green:
#   pr-branch: pr/<slug>
#   pr-branch: pr/<slug> (head <sha>, base <ref>, …)
#   - **pr-branch: pr/<slug>** — <prose>
#   PR #4 pr-branch: pr/<slug>
# `>` (blockquote) and `#` (heading) are deliberately NOT allowed: they are the
# markdown idioms for *quoting someone else*/describing, not asserting, so
# "> pr-branch: pr/other-card-slug — quoted from t_x" and
# "# pr-branch: pr/in-a-heading" must not credit this card's floor gate.
# Deliberate trade-off: a genuine assertion written *inside* a line of prose
# ("Use `x` then pr-branch: pr/y") is NOT credited. The gate wants an evidence
# line, not a sentence; the fix for an honest card is to put the line on its
# own line. Verified against every task on every board (5878) — see
# tests/test_gate_engine.py.
#
# Residual t_63f0ddb9 (both directions, decided against the whole-fleet sweep):
# * INDENTED code blocks (4+ spaces / tab, no list marker after the indent) are
#   quotations too. A nested list item is indented but keeps its marker, so
#   `    - pr-branch: pr/x` stays credited while `    pr-branch: pr/x` does not.
# * the lead class was over-strict on shapes real evidence uses: a bold label
#   (`**Evidence:** pr-branch: pr/x`), a task-list checkbox (`- [ ] pr-branch:
#   pr/x`), an opening paren (`(pr-branch: pr/x)`) and the branch's own ref in
#   the suffix (`pr-branch: pr/x ref=refs/heads/pr/x`) are all assertions. The
#   first three only ADD decoration; the last one is why _names_other_ref()
#   exempts a ref that resolves to the asserted slug. Every widening is paired
#   with a guard test (PR_BRANCH_LEAD_GUARDS) so a refusal cannot ride in on it.
RE_ASSERT_LEAD = re.compile(
    r"^(?:[\s*_+-]+|\d+[.)]|\d{4}-\d{2}-\d{2}(?:T[\d:]+Z?)?"
    r"|\bPR\s*#?\d+\b|\bpull\s+request\b|\[[ xX]\]|\(\s*)+",
    re.I)
# A bold LABEL may precede the key: `**Evidence:** pr-branch: pr/<slug>`. The
# label body must not itself carry the key -- `**pr-branch: pr/x**` is the
# *emphasis* form of the assertion, which RE_ASSERT_LEAD's decoration class
# already handles -- so the negative lookahead stops the label swallowing it.
# (The lookahead scans the label body only: `[^*_\n]*` cannot cross the closing
# delimiter.)
RE_EMPH_LABEL = re.compile(
    r"^(?:\*\*|__)(?![^*_\n]*\bpr-branch\b)[^*_\n]{1,60}(?:\*\*|__)[:.]?\s*",
    re.I)
# Every decoration the widened lead class now tolerates must still leave a
# REFUSAL a refusal: a prefix that is itself a negation/declined claim is not a
# label, so `**NOT an assertion:** pr-branch: pr/x` credits nothing.
RE_PREFIX_REFUSAL = re.compile(
    r"\b(?:not|no|never|without)\b[^\n]{0,40}?"
    r"\b(?:assert\w*|claim\w*|writ\w*|stat\w*|add\w*|includ\w*|line|evidence)\b"
    r"|\b(?:declin\w*|omit\w*|skip\w*|exclud\w*|refus\w*|avoid\w*)\b"
    r"|\b(?:quot\w*|quote)\b|\bN/?A\b|\bnot\s+the\s+(?:real|actual|true)\b"
    # non-assertion markers: the label itself declares the token is not a claim
    # (`**Hypothetical:** pr-branch: pr/x`). Found by adversarial self-review of
    # the widening -- without this branch a label carried any non-claim in.
    r"|\b(?:hypothetical\w*|illustrative|placeholder|pretend\w*|made[- ]up"
    r"|fictional|imaginary|sample|for\s+example|example\s+only|would\s+be"
    r"|should\s+be|e\.g\.|non-?existent|not\s+real|superseded)\b",
    re.I)

# markdown's OTHER code-block idiom: a line indented with 4+ spaces or a tab and
# carrying NO list marker after the indent is an indented code block, i.e. a
# QUOTATION -- the token is shown, not asserted. A nested list item is indented
# as well but keeps its marker (`    - pr-branch: pr/x`), so it stays credited.
RE_INDENTED_CODE = re.compile(r"^(?:\t| {4,})")
RE_LIST_MARKER = re.compile(r"(?:[-*+]|\d+[.)])(?:\s|$)")


def _indented_quotation(line: str) -> bool:
    """True when `line` is an indented code block (4+ spaces / tab, no marker)."""
    m = RE_INDENTED_CODE.match(line)
    return bool(m) and RE_LIST_MARKER.match(line[m.end():]) is None
RE_FENCE = re.compile(r"^\s*(?:```|~~~)")
RE_CODE_SPAN = re.compile(r"`+[^`]*`+")
RE_URL = re.compile(r"https?://\S+")
# A double-quoted span or a code span: a quotation, i.e. not this card's own
# claim. Used by the whole-line `N/A` search, so that a genuine assertion may
# CITE the template's `"pr-branch: N/A"` shape without being demoted for it.
RE_QUOTED_SPAN = re.compile(r'"[^"]*"|`[^`]*`')
# The `N/A` placeholder value is not a branch name. The suffix scan reads a
# slash-run as a ref, and `N/A` IS a slash-run, so the honest card that CITED
# the template's `"pr-branch: N/A"` shape (`pr-branch: pr/fix-thing (the
# template says "pr-branch: N/A")`) was demoted for quoting the placeholder.
# Masked before the rival-ref scan - deliberately ONLY the placeholder: quoted
# spans are not masked there, because a rival ref stays a rival ref however it
# is quoted (`("actual head branch is fix/foo")` must still be rejected).
#
# Bounded by lookarounds: the mask must not fire INSIDE a longer rival ref
# (`(head fix/n/a)` must not have its `n/a` rewritten to `fix/ `, which then
# matched no ref at all and credited). The placeholder is a standalone token.
RE_NA_PLACEHOLDER = re.compile(
    r"(?<![A-Za-z0-9._/-])n\s*/\s*a(?![A-Za-z0-9._/-])", re.I)
# A `base <ref>` metadata value — `(head 5da82f6e, base origin/main)`: the ref
# after the word `base` names the BASE the PR is proposed against, not a rival
# head branch. `_names_other_ref()` masks it out before the rival-ref scan; the
# module's contract lists `(head <sha>, base <ref>, …)` as an ACCEPTED form.
#
# The mask is scoped to that clause: the shape is recognised by its `head <sha>`
# half, and only then is a following `base <ref>` masked. A lone `(base fix/foo)`
# is NOT the accepted shape and is read as a ref - otherwise any rival head
# could be laundered by writing `base` in front of it.
RE_BASE_REF = re.compile(r"\bbase\s+[A-Za-z0-9._/-]+", re.I)
RE_HEAD_SHA = re.compile(r"\bhead\s*[:=]?\s*[0-9a-f]{7,40}\b", re.I)

# A branch/ref-like slash-RUN: `fix/foo`, `pr/x`, `refs/heads/fix/foo`. Matched
# whole (not pair-by-pair) so `_names_other_ref` can ask whether the run as a
# whole is a PATH citation rather than a ref.
RE_REF_TOKEN = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+")
RE_HAS_LETTER = re.compile(r"[A-Za-z]")
# A slash-run whose last segment looks like a FILENAME is a path cited in prose,
# not a branch (`scripts/governance/gate_engine.py`, `docs/adr/0002.md`,
# `docs/notes.org`) - a path citation is not a ref.
#
# POLICY: a run is a PATH, and so exempt, when its last segment carries a file
# extension SHAPE - a dot followed by 1-8 alphanumerics, at least one letter. A
# SHAPE and not a closed list, because a list is a promise to enumerate every
# file type the fleet will ever cite. A trailing-slash directory citation is
# exempt too (see the caller).
#
# Checked AFTER the ref-namespace override: a run rooted at a git ref namespace
# OR at one of this fleet's branch namespaces is a REF whatever it ends in.
# `refs/heads/fix/foo.py` and `fix/foo.py` are refs, not path citations, and the
# extension shape alone would have laundered the first past the floor gate.
RE_PATH_EXT = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")
# A ref namespace: git's, plus this fleet's branch namespaces (`pr/`, `fix/`,
# `feat/`, ...). A run rooted here is a REF, not a path, whatever its last
# segment looks like.
RE_REF_NAMESPACE = re.compile(
    r"^(?:refs|heads|remotes|tags|origin|upstream|fork"
    r"|pr|fix|feat|feature|hotfix|bugfix|chore|refactor|revert|wip)/",
    re.I)
# An `N/A` value credits nothing, even when a real-looking slug shares the line.
RE_PR_BRANCH_NA = re.compile(
    r"pr-branch\s*[:=]\s*(?:n\s*/?\s*a\b|none\b|tbd\b|-)", re.I)
# ...and neither does the same placeholder spelled as a SLUG: `pr/N/A` asserts a
# branch called "N/A". The check above only sees the text BEFORE the key, so this
# form slipped through in every revision before t_63f0ddb9 (found by the
# adversarial self-review of this change; 0 cards in the fleet use it).
RE_PR_SLUG_PLACEHOLDER = re.compile(r"^(?:n/?a|none|tbd|nil)$", re.I)
# A bare assertion followed by an explicit disclaimer ("(I decline to assert
# this)") is not an assertion. Kept narrow on purpose: real cards write
# "(D-135 §23; not a quoted example)" AFTER the token, which must stay credited.
RE_PR_BRANCH_DISCLAIMED = re.compile(
    r"(?:declin\w*|omit\w*|skip\w*|exclud\w*|refus\w*|avoid\w*)\s+(?:to\s+)?"
    r"(?:assert\w*|claim\w*|writ\w*|stat\w*|add\w*|includ\w*)"
    r"|(?:not|no|never)\s+(?:\w+\s+){0,3}?(?:asserted|claimed|written|stated|added)\b"
    # trailing QUOTATION: "— quoted from the other card", NOT the real card's
    # "...(D-135 §23; not a quoted example)", which must stay credited.
    r"|\bquot(?:ed|ing)\s+(?:from|verbatim|upstream|elsewhere|the\s+spec"
    r"|docs|the\s+other|another|a\s+different)\b"
    # trailing HYPOTHETICAL / non-assertion marker. "example" is deliberately
    # absent: the real accepted form on t_d43504b1 ends
    # "(...; not a quoted example)".
    r"|\(\s*(?:proposed|planned|fictional|imaginary|sample|placeholder"
    r"|hypothetical|illustrative|pretend\w*|withheld|declined|refused"
    r"|superseded)\b"
    r"|\b(?:hypothetical\w*|illustrative|placeholder|pretend\w*|made[- ]up"
    r"|non-?existent|not\s+real)\b"
    # suffixes that contradict the assertion without naming another branch
    # (defense in depth; the structural half is _names_other_ref)
    r"|\bnot\s+the\s+(?:real|actual|true)\b"
    r"|\b(?:real|actual|true)\s+(?:head|branch|ref|slug)\b"
    r"|\b(?:actual|real)\s+head\s+branch\b"
    r"|\be\.g\."
    r"|\bfor\s+example\b|\bwould\s+be\b|\bshould\s+be\b|\bas\s+quoted\b"
    r"|\bquot\w*\s+from\b"
    # Ordinary DISCLAIMERS that fall outside every family above. Executed cases,
    # not a guess list: `(should not be used)`, `(ignore this)` both credited
    # before this line existed. Bounded on purpose — a denylist of prose can
    # never be complete, and the structural half (_names_other_ref) stays the
    # primary defence. An ALLOWLIST is deliberately NOT used: it would demote
    # the accepted forms real cards write.
    r"|\b(?:do\s+not|don'?t|does\s+not|doesn'?t|did\s+not|didn'?t"
    r"|must\s+not|mustn'?t|should\s+not|shouldn'?t|shall\s+not|shan'?t"
    r"|will\s+not|won'?t|would\s+not|wouldn'?t|can\s+not|cannot"
    r"|can'?t|could\s+not|couldn'?t|is\s+not|isn'?t|are\s+not"
    r"|aren'?t|was\s+not|wasn'?t|were\s+not|weren'?t|never)"
    r"\s+(?:be\s+)?(?:use|merge|land|credit|count|assert|claim|write"
    r"|include|add|follow|reference)\w*"
    r"|\bnot\s+to\s+be\s+\w+"
    # `(not this branch)` credited - the family needed a modal, and this
    # disclaimer has none. Bounded to a demonstrative/definite determiner +
    # noun, so the accepted real card's `(not a quoted example)` keeps crediting.
    r"|\bnot\s+(?:this|the|that|these|those)\s+\w+"
    r"|\bignore\s+(?:this|that|it|these|those)\b"
    r"|\bdisregard\b",
    re.I)

# playbook_check (D-143): a card that changes a playbook or a fleet role must
# carry the pre-merge playbook check's own verdict. scripts/ci/check_playbooks.sh
# runs the SAME ansible `--check` the deploy enforces (scripts/deploy.sh has a
# mandatory --check pre-flight) and prints `playbook_check: pass`. Without this,
# a broken task (bad loop-item shape, a 404 URL, retries/delay inside module
# args) is only discovered when a deploy aborts the WHOLE playbook — blocking
# every governance change behind it. `--syntax-check` cannot see any of them.
# Conditional (only when the card references a playbook/role change), exactly
# like pr_branch_naming: unrelated code work is never blocked.
RE_PLAYBOOK_REF = re.compile(
    r"\bplaybook[\w.-]*\.ya?ml\b|\broles/\d+[\w-]*/|\broles/[\w-]+/tasks/", re.I)
RE_PLAYBOOK_OK = re.compile(r"playbook_check\s*[:=]\s*pass\b", re.I)


# visual_review (D-128 visual/spatial gate, 2026-10-06). Declaration-gated:
# a card triggers this gate ONLY by explicitly declaring a visual artefact via
# a `visual_artifact: <path>` line whose extension names a known visual/spatial
# surface, or by a `visual` tag. The gate then requires a cross-family openai
# visual verdict on the scoped verdict surface (result + post-completion
# comments), copied from delivery_evidence's scoping discipline.
#
# Fixed extension set: bitmaps, vectors, EDA/PCB, CAD interchange, graphviz.
VISUAL_ARTIFACT_EXTS = (
    ".png", ".svg", ".pdf", ".jpg", ".jpeg", ".webp",
    ".gbr", ".kicad_pcb", ".dxf", ".stl", ".step", ".dot",
)
RE_VISUAL_ARTIFACT = re.compile(
    r"^\s*visual_artifact\s*[:=]\s*(\S+)", re.I | re.M)
RE_VISUAL_REVIEW = re.compile(
    r"\bvisual_review\s*[:=]\s*(APPROVED|CHANGES_REQUESTED|PARTIAL)\b", re.I)
# STRICT key, unlike the legacy RE_MODEL which allows `reviewer model:` (space)
# and bare `model:`. The visual provenance line must be the exact token
# `visual_reviewer_model:` so prose cannot credit the gate.
RE_VISUAL_REVIEWER_MODEL = re.compile(
    r"\bvisual_reviewer_model\s*[:=]\s*([A-Za-z0-9._:/@-]+)", re.I)

# 2026-10-10: circuit-board / EDA cards are spatial reviews too. A card carrying
# any of these tags (a known tag_tiers key) triggers the visual_review gate, which
# requires an OpenAI-family (gpt-6-astra) spatial verdict.
VISUAL_TRIGGER_TAGS = {"visual", "pcb", "schematic", "eda", "circuit", "layout"}


def playbook_check_present(text: str) -> bool:
    """True when the card carries the pre-merge playbook check's own verdict.

    Fenced code is stripped first so a *quoted* evidence line cannot credit the
    gate (same hardening as pr_branch_naming / consolidated).
    """
    return bool(RE_PLAYBOOK_OK.search(strip_code_fences(text or "")))


def _visual_path_valid(path: str) -> bool:
    """A visual_artifact declaration names a file, never a placeholder URL."""
    if not path:
        return False
    lower = path.lower()
    # Reject URLs (placeholder host `http://a.png` is the canonical trap).
    if "://" in lower:
        return False
    # Directory paths without a file extension are not artefacts.
    if lower.endswith(("/", "\\")):
        return False
    return lower.endswith(VISUAL_ARTIFACT_EXTS)


def visual_artifact_declared(text: str = "", tags: list[str] | None = None) -> bool:
    """True when the card explicitly declares a visual/spatial artefact.

    Two valid declarations:
      * a `visual` entry in the card's tag line (must be a known tag_tiers key);
      * a line-anchored `visual_artifact: <path>` whose extension is in the fixed
        visual surface set and is not a URL / placeholder.

    A mere filename in prose ("update plot.png") does NOT trigger this gate.
    """
    if tags and any(t.strip().lower() in VISUAL_TRIGGER_TAGS for t in tags):
        return True
    for m in RE_VISUAL_ARTIFACT.finditer(text or ""):
        if _visual_path_valid(m.group(1)):
            return True
    return False


# ── spatial_tag_decision (2026-10-16) ───────────────────────────────────────
# The visual/pcb gates above are DECLARATION-GATED: a card with no tag and no
# `visual_artifact:` line is silently N/A, so nothing forces the manager to
# CONSIDER whether a card is a spatial/board card. That is the gap this gate
# closes for the boards where spatial review matters (balloon, esp32-balloon-
# integration, proteomics): on those boards a card must EITHER declare a
# spatial/board trigger (a trigger tag, or a `visual_artifact:` line) OR record
# an explicit reasoned opt-out `spatial_tag: none`. Missing both BLOCKS with a
# named reason, so the manager has to make the decision instead of defaulting
# to "no review". Inert on every other board (scoped by gates spec key
# `spatial_decision_boards`), so it can never spam unrelated cards.
RE_SPATIAL_TAG_NONE = re.compile(
    r"^[ \t>*+\-#]*spatial_tag[ \t]*[:=][ \t]*none\b", re.I | re.M)


def spatial_decision_boards(gates: dict | None = None) -> set[str]:
    """Lowercased boards where the spatial-tag decision is mandatory."""
    g = gates if isinstance(gates, dict) else load_gates()
    return {str(b).strip().lower() for b in (g.get("spatial_decision_boards") or [])}


def spatial_tag_decided(text: str = "", tags: list[str] | None = None,
                        gates: dict | None = None) -> bool:
    """True when a spatial-board card made its tag decision explicit.

    A pass is EITHER a spatial/board trigger declaration (a trigger tag or a
    valid `visual_artifact:` line — the same signal that fires visual_review)
    OR an explicit reasoned opt-out `spatial_tag: none`. Anything else blocks.
    """
    if visual_artifact_declared(text, tags):
        return True
    return bool(RE_SPATIAL_TAG_NONE.search(strip_code_fences(text or "")))


# ── spatial_capability (2026-10-17) ─────────────────────────────────────────
# The PRODUCTION-side sibling that closes the gap the review side left open: a
# spatial-board card that DECLARES a spatial artifact must have been PRODUCED by
# a spatial-capable author lane — not merely reviewed by one. The declaration
# signal is the same one visual_review uses (a trigger tag / `visual_artifact:`);
# a reasoned `spatial_tag: none` opt-out is exempt. The verdict and the shadow/
# enforce mode come from state/fleet/capability_routing.yaml via
# scripts/fleet/spatial_capability.py (shadow logs the intended refusal without
# blocking; enforce blocks). evaluate_task computes applicability + verdict (the
# pure engine stays I/O-free); this module only names the waiver line.
RE_SPATIAL_CAPABILITY_WAIVER = re.compile(
    r"^[ \t>*+\-#]*spatial_capability_waiver[ \t]*[:=][ \t]*(\S.{0,200})",
    re.I | re.M)


def spatial_capability_waiver(text: str) -> str | None:
    """A declared-reason waiver for the spatial_capability gate, or None.

    A card may waive the floor only with an explicit, non-empty reason — the
    fleet's "every exemption must be DECLARED" rule. Fenced code is stripped so
    a quoted example cannot credit a waiver.
    """
    m = RE_SPATIAL_CAPABILITY_WAIVER.search(strip_code_fences(text or ""))
    return m.group(1).strip() if m else None


def spatial_capability_verdict(board: str, declaration_text: str,
                               tags: list[str] | None, author_model: str,
                               gates: dict | None = None) -> dict:
    """Compute the spatial_capability gate inputs for a card.

    Returns {applicable, ok, shadow, reason, class_name}. `applicable` is True
    only on a scoped board carrying a spatial trigger; `ok` is the capability
    floor result (or a declared waiver); `shadow` is True in shadow mode (the
    gate never blocks, but a refusal is still recorded for telemetry). Fails
    CLOSED (applicable + not ok) on any internal error on a scoped board.
    """
    try:
        _here = Path(__file__).resolve().parent
        _home = Path.home() / ".hermes"
        for _c in (_here, _here.parent / "fleet", _home / "scripts",
                   _home / "bot" / "governance"):
            if str(_c) not in sys.path:
                sys.path.insert(0, str(_c))
    except Exception:
        pass
    # The gates' own spatial_decision_boards is a second scope source, so the
    # gate can scope even if the module/policy is unavailable (cold review R4/R5).
    fallback_scoped = {str(b).strip().lower()
                       for b in ((gates or {}).get("spatial_decision_boards") or [])}
    # Last-resort: read the policy YAML directly for scoped_boards, so a board
    # scoped ONLY by the policy is still known when the module cannot import
    # (cold review R7). Board slugs, not model ids — no model-literal ratchet.
    try:
        import yaml as _yaml
        _here = Path(__file__).resolve()
        _cands = [b / "state" / "fleet" / "capability_routing.yaml"
                  for b in (_here.parent, *_here.parents[:6])]
        _cands.append(Path.home() / ".hermes" / "bot" / "capability_routing.yaml")
        for _p in _cands:
            if _p.is_file():
                _d = _yaml.safe_load(_p.read_text()) or {}
                fallback_scoped |= {str(x).strip().lower()
                                    for x in (_d.get("scoped_boards") or [])}
                break
    except Exception:
        pass
    _board = board.strip().lower()
    _fail_closed = {"applicable": True, "ok": False, "shadow": True,
                    "reason": "capability config unavailable on a scoped board",
                    "class_name": ""}

    def _inert(reason):
        return {"applicable": False, "ok": True, "shadow": True,
                "reason": reason, "class_name": ""}

    try:
        import spatial_capability as sc
    except Exception:
        return dict(_fail_closed) if _board in fallback_scoped else _inert(
            "spatial_capability unavailable")
    try:
        policy = sc.load_policy()
    except Exception:
        policy = {}
    # Scope = the UNION of the policy board list and the gates fallback list, so
    # a board scoped by EITHER is audited (cold review R5).
    scoped = (sc.scoped_boards(policy) if policy else set()) | fallback_scoped
    if _board not in scoped:
        return _inert("board not scoped")
    if not policy:
        return dict(_fail_closed)
    try:
        bench, tiers = sc.load_bench_and_tiers()
    except Exception:
        return dict(_fail_closed)
    triggered = visual_artifact_declared(declaration_text, tags)
    opted_out = bool(RE_SPATIAL_TAG_NONE.search(
        strip_code_fences(declaration_text or "")))
    cls = sc.class_for_triggered_card(policy, triggered=triggered,
                                      opted_out=opted_out)
    if cls == "non_spatial":
        return {"applicable": False, "ok": True, "shadow": True,
                "reason": "non-spatial", "class_name": cls}
    mode = sc.mode(policy)
    axes = sc.required_axes(policy, cls)
    if not axes:
        # A scoped, triggered card whose class has NO configured floor is a
        # CONFIG error, not a pass — fail CLOSED, and do so BEFORE the waiver so
        # a broken policy is never masked by a waiver (cold review Q4/R3).
        return {"applicable": True, "ok": False, "shadow": mode != "enforce",
                "reason": f"no capability floor configured for class {cls!r}",
                "class_name": cls}
    waiver = spatial_capability_waiver(declaration_text)
    if waiver:
        return {"applicable": True, "ok": True, "shadow": mode != "enforce",
                "reason": f"waived: {waiver}", "class_name": cls}
    try:
        ok = sc.capability_ok(author_model, axes, bench=bench, tiers=tiers)
    except Exception:
        ok = False
    return {"applicable": True, "ok": ok, "shadow": mode != "enforce",
            "reason": "" if ok else f"lane {author_model!r} lacks {axes}",
            "class_name": cls}





def visual_review_ok(text: str, author_model: str, gates: dict) -> bool:
    """True when the scoped verdict surface carries a valid visual review.

    Requirements:
      * `visual_review:` with an allowed verdict token;
      * `visual_reviewer_model:` with a concrete model id whose family differs
        from the author's family and maps to the openai family.

    The regexes are strict: the legacy `reviewer model:` (space) laxity is NOT
    reproduced here, and a bare `model:` does not satisfy the provenance line.
    """
    verdict = RE_VISUAL_REVIEW.search(text or "")
    model_m = RE_VISUAL_REVIEWER_MODEL.search(text or "")
    if not verdict or not model_m:
        return False
    author_fam = family(author_model, gates)
    model_fam = family(model_m.group(1), gates)
    if author_fam == "unknown" or model_fam == "unknown":
        return False
    if model_fam == author_fam:
        return False
    return model_fam == "openai"


# ---------------------------------------------------------------------------
# pcb_review / pcb_consult (Gate 2.10, references/pcb-review-gates.md).
#
# The board-specific sibling of visual_review. A card is a BOARD card only when
# it DECLARES a board tag on its first `tags:` line; a mention of "board" in
# prose neither triggers nor satisfies anything. A triggered card must carry
# machine evidence lines with real counts and a cross-family reviewer identity:
#
#   pcb_review: verdict=<APPROVED|CHANGES_REQUESTED> reviewer_model=<concrete id>
#     reviewer_profile=pcb-reviewer artifact=<path|URL> drc=<int> erc=<int>
#     netlist_parity=<ok|diff:n>
#   pcb_consult: verdict=<...> reviewer_model=<concrete id>
#     reviewer_profile=pcb-consultant artifact=<path|URL>
#
# The lines are read ONLY from the timestamped post-completion surface
# (comments the DB dates at/after `completed_at` — R2-3: the RESULT has no
# timestamp of its own and can never prove it was written after completion),
# so the card's own instructions can never satisfy the gate — the D-144
# fail-open class. Everything fails CLOSED and names the exact missing/invalid
# item (`pcb_detail`), never a silent pass.
#
# This predicate deliberately does NOT hardcode or assert any router target.
# The board-review tier's listed candidates were all unroutable on 2026-10-06
# (a live pcb-consultant probe served the profile's own fallback), and its
# resolution is the router lane's business — so the gate records whatever
# concrete model id the reviewer identity names and only enforces the family
# rule plus "not a tier alias". The AUTHOR side is different: a fleet profile
# pins `tier/<name>`, so the alias is resolved to its in-repo registry pool
# (`tier_candidates`) and the reviewer must differ from EVERY member; reading it
# as a family would fabricate `tier/<x>` and make the rule nominal (review F2).
PCB_TAG_RE = re.compile(
    r"\b(?:pcbs?|schematics?|boards?|kicad|layouts?|fab|gerbers?)\b", re.I)
RE_PCB_REVIEW = re.compile(r"\bpcb_review\s*[:=]\s*(.*)$", re.I | re.M)
RE_PCB_CONSULT = re.compile(r"\bpcb_consult\s*[:=]\s*(.*)$", re.I | re.M)
PCB_VERDICTS = ("APPROVED", "CHANGES_REQUESTED")
# 0 is a COUNT, not a placeholder: any non-negative integer counts, and nothing
# else (`<int>`, `n/a`, `3.0`, `-1` are all rejected).
RE_PCB_COUNT = re.compile(r"^\d+$")
RE_PCB_NETLIST = re.compile(r"^(?:ok|diff:\d+)$", re.I)
# The fleet writes a tag gloss after a dash run: `tags: docs/light -- read-only
# survey`. The gloss is annotation, not tags, so it is cut before the tokens are
# read — otherwise `tags: docs -- describes the schematic` would look like a
# board declaration. A `|`/`;` annotation is NOT cut here: it can legitimately
# separate tags (`tags: code | pcb`), and the slot walk below already stops at
# the first annotation label, so cutting there would drop a real board tag.
RE_PCB_GLOSS = re.compile(r"\s*(?:—+|-{2,})\s*")
# A LIST separator between tag slots: `tags: test, pcb` is two declared tags,
# not prose (round-2 review R2-1). Whitespace is deliberately NOT one: inside a
# slot, words after the first are prose unless they are themselves tag words
# (`tags: test the board notes` stops at `the` and never sees `board`).
RE_PCB_SLOT_SEP = re.compile(r"[,/|;]+")
# A `key=value` TOKEN (not a scan): scanning with a permissive value pattern let
# `drc= erc=0` swallow the next pair as drc's value, which mis-named the missing
# item. Splitting first keeps each pair independent.
RE_PCB_KV_TOKEN = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)=([^\s]*)")
# A value carrying a format placeholder is the documented SHAPE of the line,
# not evidence that a run happened.
RE_PCB_PLACEHOLDER = re.compile(
    r"<[^>]*>|\{[^}]*\}|%s|\$\{|\b(?:tbd|todo|n/?a|none|nil|placeholder"
    r"|unknown|example)\b", re.I)
PCB_MIN_ARTIFACT_BYTES = 100
# The reviewer identities Gate 2.10 owns — a board must not be reviewed by the
# profile that authored it, and the consultant is not a delegate_task target.
PCB_REVIEWER_PROFILE = "pcb-reviewer"
PCB_CONSULTANT_PROFILE = "pcb-consultant"


def pcb_tag_words(text: str) -> list[str]:
    """Words on the card's FIRST line-anchored `tags:` declaration, lowercased.

    Fenced code is stripped first (the rule `tag_tokens` already uses), so a card
    that QUOTES another card's tag line — or the skill's own example — is not a
    board card. Unlike `tag_tokens` the value is NOT restricted to the closed
    `tag_tiers` set: board tags (`pcb`, `fab`, `gerber`, …) are deliberately not
    tier keys, so declaring one must not move a card off the code tier.

    The value is a LIST OF SLOTS split on `,`/`/`/`|`/`;` (round-2 review
    R2-1). The FIRST word of every slot is a DECLARED tag — even one the spec
    does not know (`tags: test, pcb` declares both) — because a list separator
    is how a card says "and another tag". Words after the first in a slot
    continue the slot only while they stay in the closed vocabulary {spec tag,
    tier name, board word}; the first stray word ends that slot as prose.
    An annotation label (`Board:`, `DECISION:`, `key=value`) still ends the
    WHOLE declaration, checked before TAG_TRIM so the colon cannot manufacture
    the tag `board` (review F1: `tags: code | DECISION: option (a). Board:
    created t_x` wedged unrelated code cards). A trailing dash-run gloss is
    cut first and can neither trigger nor satisfy the gate.
    """
    m = RE_TAG_DECL.search(strip_code_fences(text or ""))
    if not m:
        return []
    g = load_gates()
    known = set(known_tags(g))
    # A declaration word may also be a TIER name (`tags: code | pcb`, and `code`
    # is the most common first token on this board): the tier vocabulary is what
    # classifies a card, so it is plausible in a tag list. Without it a real
    # board declaration that leads with a tier word would stop being detected.
    known |= {str(k).strip().lower() for k in (g.get("tiers") or {})}
    value = RE_PCB_GLOSS.split(m.group(1), 1)[0]
    words: list[str] = []
    for slot in RE_PCB_SLOT_SEP.split(value):
        slot = slot.strip()
        if not slot:
            continue
        first = True
        for raw in slot.split():
            raw = raw.strip()
            if not raw:
                continue
            # Checked BEFORE TAG_TRIM: `Board:`/`DECISION:`/`k=v` is annotation,
            # and trimming the punctuation first is exactly what manufactured
            # `board`. Ends the whole declaration, not just the slot.
            if raw.endswith(":") or "=" in raw:
                return words
            tok = raw.strip(TAG_TRIM).lower()
            if not tok:
                continue
            if first or (tok in known or PCB_TAG_RE.search(tok)):
                if tok not in words:
                    words.append(tok)
                first = False
            else:
                # Prose inside a slot ends the SLOT; later slots may still
                # declare tags (`tags: experiment done | pcb`).
                break
    return words


def pcb_tagged(text: str) -> bool:
    """True when the card's first `tags:` line names a board surface."""
    return any(PCB_TAG_RE.search(w) for w in pcb_tag_words(text))


# Trailing punctuation a sentence-final evidence line picks up ("…drc=5, erc=0.")
# is trimmed from every value; no valid token ends in any of these, so trimming
# cannot launder a placeholder.
_PCB_VALUE_TRIM = ",;)]}."


def _pcb_kv(tail: str) -> dict:
    """`key=value` pairs on an evidence line (trailing punctuation trimmed)."""
    out = {}
    for tok in (tail or "").split():
        m = RE_PCB_KV_TOKEN.match(tok)
        if m:
            out[m.group(1).lower()] = m.group(2).strip().strip(_PCB_VALUE_TRIM)
    return out


def _pcb_local_artifact(basename: str, board: str = "", task_id: str = "") -> bool:
    """A locally resolvable copy of a named artifact, >=100 bytes.

    Two deliberately narrow surfaces: the card's own attachments dir (already
    per-task) and ~/reports/reviews — and in the latter the candidate name must
    carry the task id, so a same-named verdict from ANOTHER card can never
    credit this one. This is what lets a URL be a *published* artifact without
    the gate ever making a network call.
    """
    if not basename or not task_id:
        return False

    def _hit(d, need_task_id: bool = False) -> bool:
        """True when `d` holds this artifact at >=100 bytes."""
        try:
            if not d.is_dir():
                return False
            for f in d.iterdir():
                if need_task_id and task_id not in f.name:
                    continue
                if f.name != basename and not f.name.endswith("-" + basename):
                    continue
                try:
                    if f.is_file() and f.stat().st_size >= PCB_MIN_ARTIFACT_BYTES:
                        return True
                except OSError:
                    continue
        except OSError:
            pass
        return False

    if board and _hit(BOARDS / board / "attachments" / task_id):
        return True
    # ~/reports/reviews is shared: the candidate name must carry the task id.
    return _hit(Path(os.path.expanduser("~/reports/reviews")), need_task_id=True)


def _pcb_artifact_ok(artifact: str, board: str = "", task_id: str = "") -> str:
    """'' when the artifact is real and non-trivial; else the specific reason.

    A PATH must exist on disk and carry >=100 bytes — a verdict without an
    artifact is not evidence. A URL is shape-validated (host-anchored, no
    placeholder host, an artifact-shaped path) AND must resolve to a local copy
    >=100 bytes: the gate runs per tick and never makes a network call (the same
    rule `delivery_evidence_present` states), so a URL alone can prove nothing
    about size. Both branches fail CLOSED.
    """
    a = (artifact or "").strip()
    if not a:
        return "artifact_missing"
    if RE_PCB_PLACEHOLDER.search(a) or RE_TEMPLATED_URL.search(a):
        return "artifact_placeholder"
    if "://" in a:
        m = RE_DELIVERY_URL.search(a)
        if not m:
            return "artifact_url_malformed"
        host = m.group("host") or ""
        path = m.group("path") or ""
        if RE_PLACEHOLDER_HOST.search(host):
            return "artifact_url_placeholder_host"
        if not (RE_DELIVERY_PATH.search(path) or RE_RAW_CONTENT_HOST.match(host)
                or RE_ARTIFACT_HOST.match(host)):
            return "artifact_url_not_an_artifact"
        leaf = path.rstrip("/").rsplit("/", 1)[-1]
        if _pcb_local_artifact(leaf, board, task_id):
            return ""
        return "artifact_url_unverified"
    p = Path(os.path.expanduser(a))
    try:
        if p.is_file():
            return ("" if p.stat().st_size >= PCB_MIN_ARTIFACT_BYTES
                    else "artifact_too_small")
    except OSError:
        return "artifact_unreadable"
    if _pcb_local_artifact(p.name, board, task_id):
        return ""
    return "artifact_not_found"


def _pcb_family(model: str, gates: dict) -> str:
    """STRICT family resolution for Gate 2.10 (round-2 review R2-2).

    `family()` is the fleet's lenient resolver and its prefix fallback is right
    for the gates that only need "different enough" — but for THIS gate the
    reviewer id is the identity evidence, and the fallback fabricates a family
    from any nonempty input (`banana` -> family `banana`, `router/auto` ->
    family `router`), so an arbitrary string sailed through as a "concrete
    cross-family reviewer". Here a family may be named ONLY by the spec's
    `families` map; anything else is NOT a family and the caller fails closed.
    """
    families = (gates or {}).get("families") or {}
    m = (model or "").lower()
    if not m:
        return ""
    for key in sorted(families, key=len, reverse=True):
        if m.startswith(key) or f"/{key}" in m or f"-{key}" in m:
            return families[key]
    return ""


def _pcb_author_families(author_model: str, gates: dict) -> tuple[set[str], str]:
    """(families the AUTHOR may be served, '') — or (set(), named reason).

    A fleet profile pins `model.default: tier/<name>`, which is an ALIAS, not a
    family: `family("tier/spatial-worker")` used to fabricate `tier/spatial`, so
    the cross-family rule could never fire for a real board author (review F2).
    A tier alias is resolved to its in-repo registry pool (candidates + the
    fallback) and the reviewer must differ from EVERY member, because the gate
    cannot know which member the router served. Unresolvable input — an alias
    the registry cannot resolve, a pool member the families map cannot name, a
    concrete author id nobody recognizes — fails CLOSED with a named reason
    instead of comparing against a made-up family (round-2 review R2-2).
    """
    m = (author_model or "").strip()
    if not m:
        return set(), "author_family_unknown"
    if not m.lower().startswith("tier/"):
        fam = _pcb_family(m, gates)
        return ({fam}, "") if fam else (set(), "author_family_unknown")
    cands = tier_candidates(m)
    if not cands:
        return set(), "author_family_unresolved"
    fams: set[str] = set()
    for c in cands:
        f = _pcb_family(c, gates)
        if not f:
            # A pool member the families map cannot name could be the served
            # one — a partially resolved pool never relaxes the rule.
            return set(), "author_family_unresolved"
        fams.add(f)
    return fams, ""


def _pcb_model_reason(model: str, author_model: str, gates: dict) -> str:
    """'' when the reviewer model may review this author; else the reason."""
    m = (model or "").strip().strip("\"'")
    if not m:
        return "reviewer_model_missing"
    if RE_PCB_PLACEHOLDER.search(m):
        return "reviewer_model_placeholder"
    if m.lower().startswith("tier/"):
        # A tier is not a model id: the SERVED id has to be recorded.
        return "reviewer_model_is_tier_alias"
    fam = _pcb_family(m, gates)
    if not fam:
        # R2-2: an unrecognized id is not a family of its own — fail closed,
        # never `family()`'s fabricated-prefix family.
        return "reviewer_model_family_unknown"
    author_fams, why = _pcb_author_families(author_model, gates)
    if why:
        return why
    if fam in author_fams:
        return "reviewer_model_same_family"
    return ""


_PCB_LINE = {
    "pcb_review": (RE_PCB_REVIEW, PCB_REVIEWER_PROFILE),
    "pcb_consult": (RE_PCB_CONSULT, PCB_CONSULTANT_PROFILE),
}
_PCB_REQUIRED = {
    "pcb_review": ("verdict", "reviewer_model", "reviewer_profile", "artifact",
                   "drc", "erc", "netlist_parity"),
    "pcb_consult": ("verdict", "reviewer_model", "reviewer_profile", "artifact"),
}


def pcb_evidence(kind: str, text: str, author_model: str,
                 gates: dict | None = None, author_profile: str | None = None,
                 board: str = "", task_id: str = "") -> tuple[bool, str]:
    """(ok, reason) for one Gate-2.10 evidence line (`pcb_review`/`pcb_consult`).

    `text` MUST be the post-completion surface (result + comments after
    `completed_at`) — this function does no scoping of its own, and every caller
    that reads an instruction surface would re-open the D-144 fail-open hole.
    Returns (False, "<exact item>") when anything is missing, invalid, templated
    or same-family, so the block message is actionable.
    """
    g = gates if isinstance(gates, dict) else load_gates()
    line_re, want_profile = _PCB_LINE[kind]
    required = _PCB_REQUIRED[kind]
    text = text or ""
    if not line_re.search(text):
        return False, f"{kind}_line_missing"
    worst = f"{kind}_line_missing"
    for m in line_re.finditer(text):
        kv = _pcb_kv(m.group(1))
        bad = ""
        for key in required:
            if key not in kv:
                bad = f"{key}_missing"
                break
        if bad:
            worst = bad
            continue
        if kv["verdict"].strip().strip(_PCB_VALUE_TRIM).upper() not in PCB_VERDICTS:
            worst = "verdict_invalid"
            continue
        prof = kv["reviewer_profile"].strip().strip("\"'").lower()
        if prof != want_profile:
            worst = f"reviewer_profile_not_{want_profile}"
            continue
        if author_profile and prof == str(author_profile).strip().lower():
            worst = "reviewer_profile_is_author"
            continue
        bad = _pcb_model_reason(kv["reviewer_model"], author_model, g)
        if bad:
            worst = bad
            continue
        if kind == "pcb_review":
            if not RE_PCB_COUNT.match(kv["drc"]):
                worst = "drc_not_an_integer"
                continue
            if not RE_PCB_COUNT.match(kv["erc"]):
                worst = "erc_not_an_integer"
                continue
            if not RE_PCB_NETLIST.match(kv["netlist_parity"]):
                worst = "netlist_parity_not_ok_or_diff_n"
                continue
        bad = _pcb_artifact_ok(kv["artifact"], board, task_id)
        if bad:
            worst = bad
            continue
        return True, ""
    return False, worst


# A full ref path (one or more slashes). RE_REF_TOKEN cannot express this: it
# splits `refs/heads/pr/x` into `refs/heads` and `pr/x`.
RE_FULL_REF = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+")
# Ref-path prefixes that do not name a *different* branch when what follows them
# is the asserted slug (`refs/heads/pr/x` IS the branch `pr/x`).
_REF_PREFIXES = ("refs/heads/", "refs/remotes/origin/", "remotes/origin/",
                 "refs/", "heads/", "origin/")


def _same_branch_ref(token: str, asserted: str) -> bool:
    """True when ref path `token` resolves to the asserted `pr/<slug>`."""
    t = (token or "").lower()
    for pre in _REF_PREFIXES:
        if t.startswith(pre):
            t = t[len(pre):]
            break
    return t == (asserted or "").lower()


def _question_in_suffix(suffix: str) -> bool:
    """True when the suffix ASKS about the slug instead of asserting one.

    A slug followed by `?` is a question ABOUT a slug, not an assertion of one.
    The markdown decoration may sit between the slug and the question mark —
    `**pr-branch: pr/x**?`, `pr-branch: pr/x*?`, `pr-branch: pr/x (?)` — so
    testing `suffix.startswith("?")` only caught the adjacent form. A question
    may also be phrased after a dash clause or inside a parenthetical.

    Read off the suffix as a whole instead of as a list of clause shapes: a
    suffix that contains a QUESTION MARK asks about the slug. URLs and code
    spans are masked first (a `?` can be a query string), and the accepted
    metadata shape `(head <sha>, base <ref>, …)` contains none, so every
    genuine form stays credited while every question shape is refused.
    Fail-closed on purpose — but a question the card merely QUOTES is someone
    else's question, so quoted spans are masked too.
    """
    s = RE_CODE_SPAN.sub(" ", RE_URL.sub(" ", suffix or ""))
    s = RE_QUOTED_SPAN.sub(" ", s)
    return "?" in s


def _names_other_ref(suffix: str, asserted: str | None = None) -> bool:
    """True when the text AFTER an asserted slug names a *different* branch/ref.

    Structural half of the suffix rule (cross-family review round 3): the
    surviving form of the original t_a27d2142 defect is the assertion left in
    place with the truth appended — `pr-branch: pr/fake (actual head branch is
    fix/foo)`. No denylist of phrasings can cover that, because the deciding
    token is the *other branch name*, not the surrounding prose.

    URLs are exempt (a card may cite the PR a metadata clause refers to), and a
    `+51/-0` diffstat is not a ref (both sides need a letter).

    A PATH citation is not a ref either. The run is judged whole, so
    `scripts/governance/gate_engine.py` and `docs/notes.org` (last segment is a
    filename) and `scripts/governance/` (directory, trailing slash) are prose,
    while `fix/foo`, `refs/heads/fix/wallet` and `refs/heads/fix/foo.py` still
    name a rival ref whatever the wording around them. A ref namespace is tested
    before the filename exemption, so an extension cannot launder a ref.

    A `base <ref>` clause is masked out before the scan — it names the base of
    the PR, not a rival head — but only when the accepted `head <sha>` half of
    that metadata clause is present.

    A ref that RESOLVES TO THE ASSERTED SLUG is the same branch, not a rival:
    `refs/heads/pr/x` in the suffix of `pr-branch: pr/x` is the ci_evidence
    grammar for the very ref being asserted, so it must stay credited. The
    exemption is exact (a known ref prefix stripped, then equality), so
    `fix/pr/x` -- another branch that merely *ends* with the slug -- is still a
    rival, and the original t_a27d2142 shape stays rejected.
    """
    masked = RE_URL.sub(" " * 1, suffix or "")
    # `base <ref>` names the base of the PR, not a rival head: mask it out
    # before the scan - but only inside the accepted metadata clause, recognised
    # by its `head <sha>` half. A bare `(base fix/foo)`, or `(actual head branch
    # is fix/foo)`, still names a rival ref and is still rejected.
    masked = RE_NA_PLACEHOLDER.sub(" ", masked)
    if RE_HEAD_SHA.search(masked):
        masked = RE_BASE_REF.sub(" ", masked)
    if asserted:
        masked = RE_FULL_REF.sub(
            lambda m: (" " * len(m.group(0)))
            if _same_branch_ref(m.group(0), asserted) else m.group(0),
            masked)
    for m in RE_REF_TOKEN.finditer(masked):
        run = m.group(0)
        # `docs/governance/` — a trailing slash means it is a directory
        if masked[m.end():m.end() + 1] == "/":
            continue
        lhs, rhs = run.split("/", 1)
        if not (RE_HAS_LETTER.search(lhs) and RE_HAS_LETTER.search(rhs)):
            continue
        # `refs/heads/fix/foo.py` — a ref namespace wins over the path rule,
        # whatever the last segment looks like.
        if RE_REF_NAMESPACE.match(run):
            return True
        # `.../gate_engine.py`, `docs/notes.org` — a filename is a path, not a
        # branch (shape rather than list).
        if RE_PATH_EXT.search(rhs.rsplit("/", 1)[-1].rstrip(".")):
            continue
        return True
    return False



def _balanced_fence_lines(lines: list[str]) -> set[int]:
    """Line indices inside a *balanced* ``` / ~~~ block.

    A dangling (unclosed) fence is ignored rather than swallowing every line
    after it, so evidence aggregated from several comments cannot be blinded
    by one unrelated comment's syntax error.
    """
    idx = [i for i, ln in enumerate(lines) if RE_FENCE.match(ln)]
    inside: set[int] = set()
    for a, b in zip(idx[0::2], idx[1::2]):
        inside.update(range(a + 1, b))
    return inside


def _quoted_at(line: str, start: int) -> bool:
    """True when the key at `start` is inside a code span that began earlier.

    A span that starts AT the value (`pr-branch: `pr/x``) is a value in code,
    not a quoted assertion, and stays credited.
    """
    for s in RE_CODE_SPAN.finditer(line):
        if s.start() <= start - 1 < s.end():
            return True
    return False


def _assert_lead(line: str) -> int:
    """End offset of the decoration allowed before the `pr-branch:` key.

    A bold label (`**Evidence:** pr-branch: pr/x`) is decoration when the label
    body does not itself contain the key; otherwise the generic decoration class
    (bullets, emphasis, list numbering, a date, a PR reference, a task-list
    checkbox, an opening paren) applies.
    """
    m = RE_EMPH_LABEL.match(line)
    if m:
        return m.end()
    m = RE_ASSERT_LEAD.match(line)
    return m.end() if m else 0


def pr_branch_asserted(text: str = "") -> bool:
    """True only when `text` ASSERTS a conforming branch (D-135 §23).

    Conforming = `pr/<slug>`, or a branch D-135 exempts from the prefix
    (`d135_exempt_branch`: master/main/maintenance + archive|dependabot|copilot|
    ci|release|hotfix prefixes). Callers must use this instead of
    `RE_PR_BRANCH.search`: the pattern alone cannot tell an assertion from a
    quotation or from a sentence that declines the claim. The token must be
    line-initial (after markdown decoration, list numbering, a date, a PR
    reference, a task-list checkbox, an opening paren or a bold label), outside
    a balanced code fence OR an indented code block, not a quoted key, not
    introduced by refusal prose in its label, not an `N/A` declaration, not a
    question, not disclaimed after the fact, and must not nominate a DIFFERENT
    branch in its suffix - except in the two shapes the contract lists as
    accepted: the `(head <sha>, base <ref>, …)` metadata clause and a genuine
    path citation.
    """
    lines = (text or "").splitlines()
    fenced = _balanced_fence_lines(lines)
    for i, line in enumerate(lines):
        if i in fenced or _indented_quotation(line):
            continue
        lead = _assert_lead(line)
        for pat in (RE_PR_BRANCH, RE_PR_BRANCH_EXEMPT):
            for m in pat.finditer(line):
                if m.start() != lead:
                    continue
                # The D-135 exemption list decides the value, not the pattern.
                if pat is RE_PR_BRANCH_EXEMPT and not d135_exempt_branch(m.group(1)):
                    continue
                if _quoted_at(line, m.start()):
                    continue
                prefix = line[:m.start()]
                # an `N/A` / `none` / `tbd` / `-` declaration for the key credits
                # nothing -- "even when a real-looking slug shares the line" -- so
                # the declaration is looked for on the WHOLE line, not only before
                # the token. Quoted spans are masked first: quoting the shape is
                # CITEing the template, not declaring N/A. A prefix (label) that
                # is itself a refusal credits nothing either.
                if (RE_PR_BRANCH_NA.search(RE_QUOTED_SPAN.sub(" ", line))
                        or RE_PREFIX_REFUSAL.search(prefix)):
                    continue
                # ...and a slug that IS the placeholder asserts no branch
                if RE_PR_SLUG_PLACEHOLDER.match(m.group(1).split("/", 1)[-1]):
                    continue
                suffix = line[m.end():]
                # a slug followed by `?` is a question about a slug, not an
                # assertion (the `?` may sit behind markdown decoration)
                if _question_in_suffix(suffix):
                    continue
                if RE_PR_BRANCH_DISCLAIMED.search(suffix):
                    continue
                if _names_other_ref(suffix, m.group(1).lower()):
                    continue
                return True
    return False


def review_artifact_present(board: str, task_id: str, text: str = "") -> bool:
    """True when a non-trivial review artifact exists for the task (D-128 §20)."""
    adir = BOARDS / board / "attachments" / task_id
    if adir.is_dir():
        try:
            for f in adir.iterdir():
                if f.is_file() and f.suffix.lower() in (".md", ".txt", ".json"):
                    if f.stat().st_size >= 100:
                        return True
        except OSError:
            pass
    rep = Path(os.path.expanduser("~/reports/reviews"))
    if (list(rep.glob(f"{board}-{task_id}*")) or list(rep.glob(f"*{task_id}*"))):
        return True
    return bool(RE_FULL_REVIEW.search(text or ""))


def review_published_present(board: str, task_id: str, text: str = "") -> bool:
    """True when the review was PUBLISHED to the PR, not merely drafted.

    D-128 §20 requires a review *artifact* on disk; this stronger completion-
    integrity check additionally requires a GitHub review/comment URL for the PR
    in the task result/comments or the artifact. Closes the silent-`done` gap
    where a card completed with a local draft and nothing on the PR
    (t_0f5112de: offload-held, then marked done with no publish).
    """
    blob = text or ""
    try:
        adir = BOARDS / board / "attachments" / task_id
        if adir.is_dir():
            for f in sorted(adir.iterdir()):
                if f.is_file() and f.suffix.lower() in (".md", ".txt", ".json"):
                    try:
                        blob += "\n" + f.read_text(errors="replace")
                    except OSError:
                        continue
    except OSError:
        pass
    rep = Path(os.path.expanduser("~/reports/reviews"))
    try:
        for f in list(rep.glob(f"{board}-{task_id}*")) + list(rep.glob(f"*{task_id}*")):
            try:
                blob += "\n" + f.read_text(errors="replace")
            except OSError:
                continue
    except OSError:
        pass
    return bool(RE_GH_REVIEW_ANCHOR.search(blob))


def consolidated_present(text: str = "") -> bool:
    """True when the task records consolidation to the default branch.

    Accepts `consolidated: merged <sha>` (our own repos) or
    `consolidated: pr <url>` (fork/third-party, D-116 single open upstream PR).
    A bare push/PR mention does NOT satisfy this gate.

    Since t_d94839f1 the value must be CONCRETE (no `<N>` / `{{var}}` / `%s` /
    example host, no bare host) and the line must not sit in an ILLUSTRATIVE
    context — an evidence line that merely documents the shape of the line the
    card intends to produce, or quotes this very defect, credits nothing. The
    context check looks at the match's line plus its immediate neighbours
    (instructions can precede or follow a fenced illustration).
    """
    lines = (text or "").splitlines()
    blanks = re.compile(r"^\s*$")
    for i, line in enumerate(lines):
        for m in RE_CONSOLIDATED.finditer(line):
            value = m.group(0)
            if RE_CONSOLIDATED_PLACEHOLDER.search(value):
                continue
            if RE_CONSOLIDATED_FAKE_HOST.search(value):
                continue
            ctx = [line]
            for step in (-1, 1):
                j = i + step
                while 0 <= j < len(lines) and (blanks.match(lines[j])
                                               or RE_FENCE.match(lines[j])):
                    j += step          # a fence marker is not context
                if 0 <= j < len(lines):
                    ctx.append(lines[j])
            if any(RE_CONSOLIDATED_ILLUSTRATIVE.search(c) for c in ctx):
                continue
            return True
    return False


_CODING_ORDER = {"economy": 0, "solid": 1, "pro": 2}
_TOOL_ORDER = {"ok": 0, "good": 1, "strong": 2}


def _load_bench_tiers() -> tuple[dict | None, dict | None]:
    """(benchmarks, tiers) from ~/.hermes/bot/*.yaml; (None, None) on failure."""
    try:
        import yaml  # noqa: PLC0415
    except Exception:
        return None, None
    bot = Path(os.path.expanduser("~/.hermes/bot"))
    try:
        bench = yaml.safe_load((bot / "model_benchmarks.yaml").read_text()) or {}
        tiers = yaml.safe_load((bot / "model_tiers.yaml").read_text()) or {}
        return bench, tiers
    except Exception:
        return None, None


def review_benchmark_floor_ok(model: str, tier_name: str | None = None
                              ) -> bool | None:
    """True when *model* meets its review tier's benchmark minima.

    Reads the model's benchmark entry (context/coding_class/tool_use) and the
    tier minima from `model_benchmarks.yaml` / `model_tiers.yaml`. Returns None
    when the files or the tier are unavailable (cannot evaluate -> skip, so an
    unprovisioned node is not wedged).
    """
    if not model:
        return False
    bench, tiers = _load_bench_tiers()
    if bench is None or tiers is None:
        return None
    models = bench.get("models") or {}
    rec = models.get(model)
    if rec is None:  # try reported_as aliases (provider-native slugs)
        for _mid, r in models.items():
            if model in (r.get("reported_as") or []):
                rec = r
                break
    if rec is None:
        return False  # no benchmark entry -> no provenance -> fail the floor
    tier = (tiers.get("tiers") or {}).get(tier_name or "")
    if not isinstance(tier, dict):
        return None  # unknown tier -> cannot evaluate
    min_cc = _CODING_ORDER.get(str(tier.get("min_coding_class", "solid")).lower(), 1)
    min_tu = _TOOL_ORDER.get(str(tier.get("min_tool_use", "good")).lower(), 1)
    min_ctx = int(tier.get("min_context", 0) or 0)
    cc = _CODING_ORDER.get(str(rec.get("coding_class", "economy")).lower(), 0)
    tu = _TOOL_ORDER.get(str(rec.get("tool_use", "ok")).lower(), 0)
    ctx = int(rec.get("context_window", 0) or 0)
    return cc >= min_cc and tu >= min_tu and ctx >= min_ctx


def scan_secrets(text: str) -> list[str]:
    """Redacted descriptors of secret-like strings found in ``text`` (§19.2).

    Independent re-scan so a fabricated ``secret-scan: clean`` line cannot pass.
    Returns ``[]`` when clean.
    """
    if not text:
        return []
    clean = SECRET_ALLOWLIST.sub("", text)
    hits = []
    for pat in SECRET_DETECTORS:
        for m in pat.finditer(clean):
            s = m.group(0)
            hits.append(f"{pat.pattern[:16]}…{s[:6]}…")
    return hits


def _attachment_text(board: str, task_id: str) -> str:
    """Concatenate text-like attachment bodies for a task (for secret scanning)."""
    adir = BOARDS / board / "attachments" / task_id
    if not adir.is_dir():
        return ""
    parts = []
    try:
        for f in sorted(adir.iterdir()):
            if f.is_file() and f.suffix.lower() in (
                    ".md", ".txt", ".json", ".log", ".diff", ".patch", ".env"):
                try:
                    parts.append(f.read_text(errors="replace"))
                except OSError:
                    continue
    except OSError:
        return ""
    return "\n".join(parts)


def _apply_floor(g: dict) -> dict:
    tiers = g.setdefault("tiers", {})
    code = tiers.get("code")
    if isinstance(code, dict):
        req = code.get("require")
        if not isinstance(req, list):
            req = []
        for gate in MANDATORY_CODE_GATES:
            if gate not in req:
                req.append(gate)
        code["require"] = req
        code["enforce"] = "block"
    return g


def _valid_spec(g: dict) -> bool:
    """A usable spec must define a 'code' tier with a non-empty require list."""
    tiers = g.get("tiers")
    if not isinstance(tiers, dict) or not isinstance(tiers.get("code"), dict):
        return False
    req = tiers["code"].get("require")
    return isinstance(req, list) and len(req) > 0


def _candidates(path: Path | str | None) -> list:
    out = []
    if path:
        out.append(Path(path).expanduser())
    out += [
        Path(os.environ.get("NGIT_GATES_SPEC", "")).expanduser()
        if os.environ.get("NGIT_GATES_SPEC") else None,
        GATES,                                              # $HERMES_HOME/bot/gates.json
        Path(os.path.expanduser("~/.hermes/bot/gates.json")),
        DEFAULT_GATES,                                      # module-adjacent
        REPO_GATES,                                         # repo checkout
    ]
    return [c for c in out if c]


def load_gates(path: Path | str = GATES) -> dict:
    """Fail-closed spec resolution (D-132).

    Tries each candidate in order and returns the first *valid* spec. If none
    parse/validate, returns ``GATES_FAIL_CLOSED`` (``__spec_error__``) so the
    caller blocks instead of silently enforcing nothing.
    """
    for cand in _candidates(path):
        g = _read(cand)
        if isinstance(g, dict) and _valid_spec(g):
            return _apply_floor(g)
    g = dict(GATES_FAIL_CLOSED)
    g["_tried"] = [str(c) for c in _candidates(path)]
    return g


def family(model: str, gates: dict | None = None) -> str:
    """Map a model id to an LLM family (D-115 cross-family check)."""
    families = (gates or {}).get("families") or load_gates().get("families", {})
    m = (model or "").lower()
    if not m:
        return "unknown"
    for key in sorted(families, key=len, reverse=True):
        if m.startswith(key) or f"/{key}" in m or f"-{key}" in m:
            return families[key]
    return m.split("-")[0].split(":")[0] or "unknown"


def profile_model(profile: str) -> str:
    cfg = PROFILES / (profile or "") / "config.yaml"
    try:
        text = cfg.read_text()
    except OSError:
        return ""
    m = re.search(r"^\s*default:\s*([A-Za-z0-9._:\-/]+)", text, re.M)
    return m.group(1).strip() if m else ""


def tier_candidates(alias: str) -> list[str]:
    """Model ids a ``tier/<name>`` alias may resolve to, from the tier registry.

    The registry is version-controlled at ``state/fleet/model_tiers.yaml``, so the
    pool is read from the REPO — no router state, no network, no live drift: the
    tier's ``candidates`` plus its ``fallback_model`` (the documented
    empty-pool path, model_tiers.yaml:13). Returns ``[]`` for a non-alias, an
    unknown tier, or an unreadable file; callers treat that as fail-closed.
    """
    name = (alias or "").strip()
    if not name.lower().startswith("tier/"):
        return []
    try:
        import yaml  # noqa: PLC0415
    except Exception:
        return []
    path = (Path(__file__).resolve().parents[2]
            / "state" / "fleet" / "model_tiers.yaml")
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except Exception:
        return []
    tier = (data.get("tiers") or {}).get(name)
    if not isinstance(tier, dict):
        return []
    out = [str(c).strip() for c in (tier.get("candidates") or []) if str(c).strip()]
    fb = str(tier.get("fallback_model") or "").strip()
    if fb and fb not in out:
        out.append(fb)
    return out


def parse_yaml_block(text: str, block: str) -> dict:
    """Top-level ``block:`` mapping as {key: scalar} — keys at the child indent only.

    Deliberately minimal (no YAML dependency, no nested maps): it reads the flat
    blocks we own, e.g. ``delegation:`` in a profile config, and returns {} when
    the block is absent. Used by the delegation-family guard
    (kanban t_3a5dfa5b): ``delegate_task`` children inherit the parent model
    unless ``delegation.model`` pins a lane, so the family of THAT pin decides
    whether a delegated review can ever satisfy D-128 §4.

    Only keys at the block's own child indent are returned — a nested
    ``delegation.extra_body.model`` is never mistaken for the pin. A flow-style
    ``delegation: {...}`` header yields {}, because this reader cannot express it
    (callers that must not guess use delegation_family_apply.parse_yaml_block,
    which raises).
    """
    out: dict[str, str] = {}
    lines = (text or "").splitlines()
    header = re.compile(rf"^{re.escape(block)}\s*:\s*(.*)$")
    idx = None
    for i, ln in enumerate(lines):
        m = header.match(ln)
        if not m:
            continue
        if m.group(1).strip() and not m.group(1).strip().startswith("#"):
            return {}                     # flow style — not representable here
        idx = i
        break
    if idx is None:
        return out
    for ln in lines[idx + 1:]:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if not ln[0].isspace():
            break
        if len(ln) - len(ln.lstrip()) != 2:
            continue                      # nested/odd indent — not this block's key
        m = re.match(r"^\s+([A-Za-z_][\w.-]*)\s*:\s*(.*?)(?:\s+#.*)?\s*$", ln)
        if not m:
            continue
        raw = m.group(2).strip()
        if not raw and not _has_quoted_empty(ln):
            continue                      # a mapping key with nested children, not a scalar
        out[m.group(1)] = raw.strip("'\"")
    return out


def _has_quoted_empty(line: str) -> bool:
    """True for ``key: ''`` — an explicitly empty scalar (vs a nested mapping key)."""
    return bool(re.match(r"^\s+[A-Za-z_][\w.-]*\s*:\s*(''|\"\")\s*(#.*)?$", line))


def profile_delegation(profile: str) -> dict:
    """A profile's top-level ``delegation:`` block ({} when absent)."""
    cfg = PROFILES / (profile or "") / "config.yaml"
    try:
        text = cfg.read_text()
    except OSError:
        return {}
    return parse_yaml_block(text, "delegation")


def parse_ci_evidence(text: str) -> dict | None:
    """Parse the canonical CI-evidence line into {repo, head, ref}.

    Returns None when the contract line is absent or lacks repo/head.
    """
    m = RE_CI_LINE.search(text or "")
    if not m:
        return None
    line = m.group(0)
    repo = RE_CI_REPO.search(line)
    head = RE_CI_HEAD.search(line)
    if not repo or not head:
        return None
    ref = RE_CI_REF.search(line)
    return {
        "repo": repo.group(1),
        "head": head.group(1).lower(),
        "ref": ref.group(1) if ref else None,
    }


def ci_evidence_bin(gates: dict | None = None) -> str:
    g = gates or {}
    spec = ((g.get("tiers") or {}).get("code", {}) or {}).get("ci_evidence", {}) or {}
    return (spec.get("bin") or g.get("ci_evidence_bin")
            or os.environ.get("NGIT_CI_EVIDENCE_BIN")
            or shutil.which("ngit_ci_evidence.py")
            or str(Path(os.path.expanduser("~/.hermes/scripts/ngit_ci_evidence.py"))))


def run_ci_evidence(ev: dict, gates: dict | None = None,
                    bin_path: str | None = None,
                    timeout: int | None = None) -> dict:
    """Invoke ngit_ci_evidence.py for the exact head and classify the result.

    Exit map (see the tool): 0 green | 1 red | 2,4 no_results | 3,5 unavailable.
    Any non-green result is a failure to be reported as a missing gate.
    """
    g = gates or load_gates()
    spec = ((g.get("tiers") or {}).get("code", {}) or {}).get("ci_evidence", {}) or {}
    bin_path = bin_path or ci_evidence_bin(g)
    outer = int(timeout or spec.get("timeout") or 180)
    inner = max(5, min(outer - 10, int(spec.get("nak_timeout") or 120)))
    key = (bin_path, ev.get("repo"), ev.get("head"), ev.get("ref"))
    if key in _CI_CACHE:
        return _CI_CACHE[key]

    if not os.path.exists(bin_path) and not shutil.which(bin_path):
        res = {"verdict": CI_UNAVAILABLE, "exit": None, "workflows": [],
               "error": f"ci evidence tool not found: {bin_path}"}
        _CI_CACHE[key] = res
        return res

    cmd = [bin_path, ev["repo"], "--commit", ev["head"], "--json",
           "--require-conclusion", "--timeout", str(inner)]
    spec_limit = int(spec["limit"]) if spec.get("limit") else None
    if spec_limit:
        cmd += ["--limit", str(spec_limit)]
    if ev.get("ref"):
        cmd += ["--ref", ev["ref"]]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=outer, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        res = {"verdict": CI_UNAVAILABLE, "exit": None, "workflows": [],
               "error": str(exc)}
        _CI_CACHE[key] = res
        return res

    rc = proc.returncode
    verdict = {0: CI_GREEN, 1: CI_RED, 2: CI_NO_RESULTS, 4: CI_NO_RESULTS}.get(rc)
    if verdict is None:
        verdict = CI_UNAVAILABLE
    workflows = []
    try:
        parsed = json.loads(proc.stdout or "[]")
        if isinstance(parsed, list):
            for r in parsed:
                if isinstance(r, dict):
                    workflows.append({"workflow": r.get("workflow", ""),
                                      "conclusion": r.get("conclusion", "unknown"),
                                      "commit": r.get("commit", "")})
    except ValueError:
        pass
    res = {"verdict": verdict, "exit": rc, "workflows": workflows,
           "error": "" if verdict != CI_UNAVAILABLE else (proc.stderr or "").strip()}
    _CI_CACHE[key] = res
    return res


def _tier_defined(g: dict, name) -> bool:
    """True when ``name`` names a tier that actually exists in the spec (D-165)."""
    return isinstance(name, str) and name in (g.get("tiers") or {})


def classify_tier(board: str, tags: list[str] | None = None,
                  gates: dict | None = None,
                  task_id: str | None = None) -> str:
    """Resolve the gate tier for a (board, tags[, task]) triple.

    Resolution order: ``card_tiers["board:task_id"]`` → ``board_tiers[board]`` →
    first matching ``tag_tiers[tag]`` → ``default_tier``. A name that does not
    exist in ``tiers`` is IGNORED and the next source is tried, so a typo in the
    spec can never resolve to an empty tier (which would silently pass every
    gate) — D-165 hardening.

    ``card_tiers`` (2026-10-21) is the precise fix for the misclassified-recon
    population: a read-only card ("probe the CLI flags") on a code board can
    never produce ci_evidence/cold-review, and re-tiering the WHOLE board would
    also cover that board's real code work. Keys MUST be ``board:task_id`` — a
    bare task id never matches (cross-board collision).
    """
    g = gates or load_gates()
    if task_id:
        card_tier = (g.get("card_tiers") or {}).get(f"{board}:{task_id}")
        if _tier_defined(g, card_tier):
            return str(card_tier)
    board_tier = (g.get("board_tiers") or {}).get(board)
    if _tier_defined(g, board_tier):
        return str(board_tier)
    tag_map = g.get("tag_tiers") or {}
    for t in (tags or []):
        t = t.strip().lower()
        tag_tier = tag_map.get(t)
        if _tier_defined(g, tag_tier):
            return str(tag_tier)
    default = g.get("default_tier", "code")
    return str(default) if _tier_defined(g, default) else "code"


# Tag extraction (D-137 fix). A tag declaration counts only when it is
# line-anchored AND the declared word is one of the active spec's `tag_tiers`
# keys. The previous unanchored `re.search(...)` took the FIRST `tags?:`/`tags=`
# anywhere in body||result, so a card that QUOTED source code containing such a
# field (Go `Tags: nostr.Tags{`, JSON/YAML `tags:`) captured a non-tag word,
# missed `tag_tiers`, fell through to `default_tier=code`, and applied the
# block-enforcing code-tier gates to read-only work — after which the card was
# re-queued and re-run on every gate tick (balloon/t_1359baab, 6 dispatches on
# 2026-09-18). NOTE: the quoted Go line is tab-indented, so anchoring alone does
# NOT fix this; restricting the capture to the closed tag_tiers set is what
# makes quoted code harmless. Two further holes a cold cross-family review
# (glm-5.2, PR #118) found in the first cut are closed here: a trailing gloss can
# no longer leak tier words (the value ends at the first non-tag word) and
# fenced code blocks are stripped before scanning.
RE_TAG_DECL = re.compile(r"^[ \t>*+\-#]*tags?[ \t]*[:=][ \t]*(.+)$", re.I | re.M)
# `/`, `|`, `;` are real separators in card tag lines: `tags: docs/light`
# (docs tier alias) is the most common declaration on this fleet.
RE_TAG_SEP = re.compile(r"[,\s/|;]+")
RE_FENCE = re.compile(r"(```+|~~~+)")
TAG_TRIM = "`\"'[]{}()<>.,;:"


def known_tags(gates: dict | None = None) -> set[str]:
    """Lowercased closed set of tags the active spec can classify (tag_tiers)."""
    g = gates if isinstance(gates, dict) else load_gates()
    return {str(k).strip().lower() for k in (g.get("tag_tiers") or {})}


def strip_code_fences(text: str) -> str:
    """Drop fenced code blocks so a QUOTED declaration cannot declare a tier.

    Fleet completions start with `tags: docs`, so a meta/governance card that
    pastes another card's result inside a fence would otherwise inherit its
    tier (cross-family review F2, 2026-09-18). Unfenced text is returned
    unchanged; an unterminated fence drops only its own body.
    """
    out: list[str] = []
    fence: str | None = None
    for line in (text or "").splitlines():
        m = RE_FENCE.match(line.strip())
        if fence is None:
            if m:
                fence = m.group(1)[0] * 3
                continue
            out.append(line)
        elif m and m.group(1).startswith(fence):
            fence = None
    return "\n".join(out)


# ---- cross-family review verdict: an ASSERTION, not an occurrence -----------
# (t_5400cebd defect 1.) `RE_APPROVE.search(text)` alone credited the gate on a
# NEGATED or QUOTED mention. Measured 2026-09-24: tollgate-module-basic-go
# :t_b7e4d2c0 evaluated cold_cross_family_review=**passed** while the only
# matching text was an honest refusal —
#   "So there is no `APPROVED` and no `CHANGES-REQUESTED` from the reviewer,
#    and none is asserted here."
# — plus a `reviewer_model: glm-5.3` line in the same comment. The same class of
# hole was already closed for the PR-branch floor (`pr_branch_asserted`, "a
# QUOTED REFUSAL cannot credit this floor gate") and twice for tags (D-137);
# the review gate kept it. Credit now requires an asserted verdict:
#   * fenced code is stripped first (a card quoting another card's verdict is
#     not issuing one) — the same rule `tag_tokens()` uses;
#   * a negation that BINDS to the token rejects it (filler-limited, so
#     `no CHANGES-REQUESTED, APPROVED` still credits);
#   * a trailing non-assertion (`APPROVED is not asserted here`) rejects it.
# Trailing prose never rejects: `APPROVED — no blocking findings` stays credited.
# The negation window also covers PARTICIPLE/RELATIONAL forms (`negated`,
# `quoted`, `fenced`, `refused`, `declined`, `retracted`, `withheld`, `absent`,
# `missing`): prose ABOUT a verdict is not a verdict. Found by dogfooding this
# card's own completion text — the phrase from this card's title, "credits a
# NEGATED `APPROVED`", credited the gate on the first cut of this fix (see
# tests/test_gate_engine.py fixture `cf_quoted_or_negated_9`).
RE_APPROVE_NEG = re.compile(
    r"(?:\b(?:no|not|never|without|none|neither|nor|nothing|nobody"
    r"|negat(?:ed|es|ion|ing)|quote[sd]?|fenced|refused|declined|retracted"
    r"|rescinded|withheld|absent|missing"
    r"|isn't|isnt|aren't|arent|wasn't|wasnt|weren't|werent"
    r"|doesn't|doesnt|didn't|didnt|don't|dont|hasn't|hasnt|haven't|havent)\b)"
    r"(?:[\s:`'\"*_()\[\].,;—–-]*"
    r"(?:an?|any|the|yet|been|be|is|was|were|verdict|review|reviewed|reviewer"
    r"|approval|sign-?off|issued|given|from|by)\b){0,3}"
    r"[\s:`'\"*_()\[\].,;—–-]*$",
    re.I)
RE_APPROVE_NON_ASSERTED_AFTER = re.compile(
    r"^\s*(?:(?:is|was|were|has|had|does|do|did)\b\s*)?(?:not|never|no)\b"
    r"(?:\s+\w+){0,2}?\s+(?:asserted|claimed|stated|issued|given|present|real"
    r"|actual|correct)\b"
    r"|^\s*\?\s*$"
    r"|^\s*[—–-]\s*(?:an?\s+)?(?:example|hypothetical|illustrative|placeholder"
    r"|quoted\s+from)\b",
    re.I)


def approve_asserted(text: str = "") -> bool:
    """True only when `text` ASSERTS an APPROVED review verdict (t_5400cebd).

    Callers must use this instead of `RE_APPROVE.search()`: a bare pattern
    cannot tell an assertion from a negation ("there is no `APPROVED`") or from
    a quotation (a fenced copy of another card's verdict). Fenced blocks are
    removed first, then each remaining line is checked for a token that is
    neither negated in its prefix nor disclaimed in its suffix.
    """
    stripped = strip_code_fences(text)
    for line in stripped.splitlines():
        for m in RE_APPROVE.finditer(line):
            if RE_APPROVE_NEG.search(line[:m.start()]):
                continue
            if RE_APPROVE_NON_ASSERTED_AFTER.search(line[m.end():]):
                continue
            return True
    return False


def tag_tokens(text: str, known: set[str]) -> list[str]:
    """Tag words declared on a line-anchored `tags:`/`tags=` line, in order.

    A declaration is a list of words drawn from ``known`` (the spec's tag_tiers
    keys), separated by ``,``/whitespace/``/``/``|``/``;``. The value ENDS at the
    first word that is not a known tag, so a trailing gloss cannot leak tier
    words: `tags: docs/light -- read-only survey` -> ['docs', 'light'], and
    `tags: sweep-result -- read-only inventory` -> [] instead of fabricating the
    advisory recon tier (review F1). Fenced code blocks are removed first
    (F2). Returns [] when the text carries no declaration.
    """
    out: list[str] = []
    for m in RE_TAG_DECL.finditer(strip_code_fences(text)):
        for raw in RE_TAG_SEP.split(m.group(1)):
            tok = raw.strip().strip(TAG_TRIM).lower()
            if not tok:
                continue
            if tok not in known:
                break
            if tok not in out:
                out.append(tok)
    return out


def board_tags(conn: sqlite3.Connection, task_id: str,
               gates: dict | None = None) -> list[str]:
    """Best-effort tag extraction from the task result, then body (light heuristic).

    ``result`` is consulted before ``body`` so the completion message's own
    declaration outranks a body that quotes source code; only line-anchored
    declarations of a known ``tag_tiers`` key count (see ``tag_tokens``).
    """
    try:
        row = conn.execute(
            "select coalesce(result,''), coalesce(body,'') from tasks where id=?",
            (task_id,)).fetchone()
    except sqlite3.Error:
        return []
    known = known_tags(gates)
    if not known:
        return []
    # Completion evidence is commonly published as a kanban comment rather
    # than copied into the result field.  Inspect the same bounded comment
    # window used by evidence_text(), after the task fields so an explicit
    # result declaration retains precedence over older instructions in the
    # body or comments.
    texts = list(row if row else ())
    try:
        texts.extend(body or "" for (body,) in conn.execute(
            "select body from task_comments where task_id=? "
            "order by created_at desc limit 30",
            (task_id,),
        ))
    except sqlite3.Error:
        pass
    for text in texts:
        tags = tag_tokens(text or "", known)
        if tags:
            return tags
    return []


def evidence_text(conn: sqlite3.Connection, task_id: str, result: str | None) -> str:
    parts = [result or ""]
    try:
        for (body,) in conn.execute(
            "select body from task_comments where task_id=? order by created_at desc limit 30",
            (task_id,)):
            parts.append(body or "")
    except sqlite3.Error:
        pass
    return "\n".join(parts)


def _has(patterns, text: str) -> bool:
    return any(p.search(text) for p in patterns) if isinstance(patterns, list) else bool(patterns.search(text))


def evaluate(tier: str, text: str, author_model: str,
             gates: dict | None = None, ci_result: dict | None = None,
             ci_required: bool = True, review_artifact: bool | None = None,
             review_published: bool | None = None,
             consolidated: bool | None = None,
             review_benchmark_floor: bool | None = None,
             secrets_hits: list | None = None, pr_branch: bool | None = None,
             live_drift: list | None = None,
             playbook_check: bool | None = None,
             delivery_text: str | None = None,
             visual_declared: bool = False,
             visual_text: str | None = None,
             pcb_declared: bool = False,
             pcb_text: str | None = None,
             pcb_completion: bool = True,
             spatial_decision_required: bool = False,
             spatial_tag_decided: bool = True,
             spatial_capability_applicable: bool = False,
             spatial_capability_ok: bool = True,
             spatial_capability_shadow: bool = True,
             spatial_capability_reason: str = "",
             author_profile: str | None = None,
             board: str = "", task_id: str = "") -> dict:
    """Return {tier, verdict, passed, missing, cross_family}."""
    g = gates or load_gates()
    if g.get("__spec_error__"):
        return {"tier": tier, "verdict": "block", "passed": [], "missing": ["gates_spec"],
                "cross_family": None, "author_family": family(author_model, g)}
    spec = (g.get("tiers") or {}).get(tier, {})
    require = spec.get("require", [])

    passed, missing = [], []
    # Gate 2.10 detail: why the pcb_* line was refused (fail-closed named item).
    pcb_detail: dict[str, str] = {}
    # Families the author could have been served (Gate 2.10 cross-family rule).
    pcb_author_fams: list[str] = []
    if "tests_green" in require:
        (passed if _has(RE_TEST, text) else missing).append("tests_green")
    if "pushed_or_consolidated" in require:
        (passed if pushed_asserted(text) else missing).append("pushed_or_consolidated")

    # delivery_evidence (D-144): a delivery-only card must show a PUBLISHED
    # artifact URL. Without this the card inherited the code tier and was asked
    # for tests_green/ci_evidence/consolidated — structurally unsatisfiable for
    # a card whose whole job is "post the thing". gate_tick then blocked a `done`
    # card, the offload layer re-ran it, it finished `done` again, and the cycle
    # repeated every tick at priority 85, burning a worker session each pass.
    #
    # Deliberately scoped (see delivery_evidence_text) and FAIL CLOSED: the
    # aggregate blob leads with the card's own instructions, so reading it here
    # would credit the gate with the sentence "post the evidence to <PR URL>".
    # A caller that passes nothing therefore gets `missing`, never a pass.
    if "delivery_evidence" in require:
        (passed if delivery_evidence_present(delivery_text or "")
         else missing).append("delivery_evidence")

    ci = ci_result
    if "ci_evidence" in require and ci_required:
        ev = parse_ci_evidence(text)
        if not ev:
            missing.append("ci_evidence")
        elif ci is None:
            missing.append("ci_evidence")
        elif ci.get("verdict") == CI_GREEN:
            passed.append("ci_evidence")
        else:
            missing.append("ci_evidence")

    cross_family = None
    rev = spec.get("review") or {}
    if rev.get("required"):
        # A4 (2026-10-16, pr/xfamily-openai-fallback): DEDICATED-FIELD FILTERING
        # — credit only via the `reviewer_model:` field, not any `model:` mention.
        # This removes the bare-`model:` false-positive vector; it is NOT
        # served-model provenance (binding credit to response metadata is the
        # deferred header-binding work). Scanning RE_MODEL let prose or an
        # unrelated model id credit a cross-family review.
        models = RE_REVIEWER_MODEL.findall(text)
        author_fam = family(author_model, g)
        cf_ok = False
        for m in models:
            if family(m, g) not in (author_fam, "unknown") and author_fam != "unknown":
                cf_ok = True
                break
        # approve_asserted() (not RE_APPROVE.search) so that a NEGATED or
        # QUOTED `APPROVED` cannot credit this gate (t_5400cebd; the measured
        # refusal on t_b7e4d2c0 was credited by the bare pattern).
        if approve_asserted(text) and cf_ok:
            passed.append("cold_cross_family_review")
        else:
            missing.append("cold_cross_family_review")
        cross_family = cf_ok

    if "coverage" in require:
        thr = float(spec.get("coverage_threshold", 0) or 0)
        covs = [float(x) for x in RE_COVERAGE.findall(text)]
        (passed if covs and max(covs) >= thr else missing).append("coverage")

    # review_artifact (D-128 §20): filesystem/DB check, so only enforced when the
    # caller supplies the result (evaluate_task does; pure unit tests may omit it).
    if "review_artifact" in require and review_artifact is not None:
        (passed if review_artifact else missing).append("review_artifact")

    # review_published (completion integrity): a PR review must be POSTED, not
    # just drafted. Only enforced when the caller supplies the result — which
    # evaluate_task does only for tasks that reference a PR.
    if "review_published" in require and review_published is not None:
        (passed if review_published else missing).append("review_published")

    # consolidated (done == landed): the branch must be merged to the default
    # branch (our repos) or have exactly one open upstream PR (fork/third-party).
    if "consolidated" in require and consolidated is not None:
        (passed if consolidated else missing).append("consolidated")

    # review_benchmark_floor (N5): a review must be produced by a model meeting
    # its family tier's benchmark minima. Only enforced for review tasks.
    if "review_benchmark_floor" in require and review_benchmark_floor is not None:
        (passed if review_benchmark_floor else missing).append("review_benchmark_floor")

    # secrets_clean (§19.2): attestation line AND an independent clean re-scan.
    if "secrets_clean" in require and secrets_hits is not None:
        (passed if (RE_SECRET_CLEAN.search(text) and not secrets_hits)
         else missing).append("secrets_clean")

    # pr_branch_naming (D-135 §23): only evaluated when a PR is referenced
    # (caller passes None when the task has no PR).
    if "pr_branch_naming" in require and pr_branch is not None:
        (passed if pr_branch else missing).append("pr_branch_naming")

    # playbook_check (D-143): only evaluated when the card references a playbook
    # or fleet-role change (caller passes None otherwise), so unrelated code
    # work is never blocked.
    if "playbook_check" in require and playbook_check is not None:
        (passed if playbook_check else missing).append("playbook_check")

    # visual_review (D-128 visual/spatial gate): declaration-gated. A card
    # without a `visual` tag or a `visual_artifact:` line is untouched (the gate
    # is N/A). A triggered card must produce a valid cross-family openai visual
    # verdict on its scoped verdict surface (result + post-completion comments),
    # never on its own instructions (D-144 scoping trap).
    if "visual_review" in require:
        if visual_declared:
            (passed if visual_review_ok(visual_text, author_model, g)
             else missing).append("visual_review")

    # spatial_tag_decision (2026-10-16): on the spatial boards (balloon,
    # esp32-balloon-integration, proteomics) the manager MUST make the tag
    # decision explicit — a trigger declaration (tag / visual_artifact:) or a
    # reasoned `spatial_tag: none` opt-out. Missing both FAILS CLOSED with a
    # named reason. Only applies when the caller says the board requires it
    # (spatial_decision_required), and only when the card is on such a board.
    if "spatial_tag_decision" in require and spatial_decision_required:
        (passed if spatial_tag_decided else missing).append("spatial_tag_decision")

    # spatial_capability (2026-10-17): the PRODUCTION-side gate. On a scoped
    # board, a card that declares a spatial artifact must have been produced by
    # a spatial-capable author lane. apply_task computes applicability + verdict;
    # in SHADOW mode the gate always passes (so it never blocks a live board)
    # but a refusal is still recorded in the result for telemetry. In ENFORCE it
    # blocks with the named reason.
    if "spatial_capability" in require and spatial_capability_applicable:
        if spatial_capability_shadow or spatial_capability_ok:
            passed.append("spatial_capability")
        else:
            missing.append("spatial_capability")

    # pcb_review / pcb_consult (Gate 2.10, references/pcb-review-gates.md): the
    # board-specific sibling of visual_review, declaration-gated on the card's
    # first `tags:` line (an untagged card is untouched — the gate is N/A, never
    # a silent pass). A triggered card must carry BOTH machine evidence lines on
    # the post-completion surface; every refusal fails CLOSED and records the
    # exact missing/invalid item in `pcb_detail`. A card with no completion
    # timestamp has NO qualifying surface (R2-3) — that is its own named reason.
    if ("pcb_review" in require and pcb_declared) or \
            ("pcb_consult" in require and pcb_declared):
        if not pcb_completion:
            for _kind in ("pcb_review", "pcb_consult"):
                if _kind in require:
                    missing.append(_kind)
                    pcb_detail[_kind] = "pcb_completion_timestamp_missing"
        else:
            for _kind in ("pcb_review", "pcb_consult"):
                if _kind not in require:
                    continue
                _pok, _pwhy = pcb_evidence(_kind, pcb_text or "", author_model,
                                           g, author_profile, board, task_id)
                (passed if _pok else missing).append(_kind)
                if not _pok:
                    pcb_detail[_kind] = _pwhy

    # Record WHICH families the cross-family rule was applied against, so the
    # verdict JSON cannot silently carry the fabricated `tier/<x>` string again
    # (review F2): a tier-pinned author reports its resolved pool, and an alias
    # the registry cannot resolve reports [] with the named reason in
    # `pcb_detail`.
    if (("pcb_review" in require or "pcb_consult" in require) and pcb_declared):
        pcb_author_fams = sorted(_pcb_author_families(author_model, g)[0])

    # no_live_drift (Phase L / L4): authority=repo live files must equal
    # origin/master — no unmanaged live edits. Fail-open when the state file is
    # absent (auditor not yet run); blocks once the timer reports drift.
    if "no_live_drift" in require:
        paths = live_drift if live_drift is not None else live_drift_paths()
        (passed if not paths else missing).append("no_live_drift")

    enforce = spec.get("enforce", "advisory")
    verdict = "pass" if not missing else ("block" if enforce == "block" else "warn")
    return {"tier": tier, "verdict": verdict, "passed": passed,
            "missing": missing, "cross_family": cross_family,
            "author_family": family(author_model, g), "ci": ci,
            "pcb_detail": pcb_detail,
            "pcb_author_families": pcb_author_fams,
            "secrets_clean": ("secrets_clean" not in missing) if "secrets_clean" in require
            and secrets_hits is not None else None,
            "secrets_hits": secrets_hits}


def ci_exempt_repos(gates: dict | None = None) -> set[str]:
    """Operator carve-out: repos with NO ngit-CI coverage (lowercased set).

    Populated only from a `ci_coverage_probe` result — repos where `ngit_ci_evidence`
    returns no kind-9842 results at all, so `ci_evidence` is structurally
    unsatisfiable. Accepts a bare repo id or owner/name; matching is on the full
    string OR its basename (evidence lines use both forms).
    """
    g = gates if isinstance(gates, dict) else load_gates()
    return {str(x).strip().lower() for x in (g.get("ci_exempt_repos") or []) if str(x).strip()}


def _ci_repo_exempt(ev: dict | None, gates: dict | None = None) -> bool:
    """True when this card's repo is CI-exempt. Waives ONLY `ci_evidence`; every
    other code-tier gate (tests, review, consolidated, …) still applies."""
    if not ev:
        return False
    exempt = ci_exempt_repos(gates)
    if not exempt:
        return False
    r = str(ev.get("repo") or "").lower()
    return bool(r) and (r in exempt or r.split("/")[-1] in exempt)


def evaluate_task(board: str, task_id: str, gates: dict | None = None) -> dict:
    db = BOARDS / board / "kanban.db"
    if not db.exists():
        return {"board": board, "id": task_id, "error": "no-board"}
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    body = None
    try:
        row = conn.execute(
            "select title, assignee, result, body, completed_at, created_at from tasks where id=?",
            (task_id,)).fetchone()
        if row:
            title, assignee, result, body, completed_at, created_at = row
        else:
            title = assignee = result = completed_at = created_at = None
    except sqlite3.OperationalError:
        # Older/fleet kanban schemas may lack the `body` column.
        row = conn.execute(
            "select title, assignee, result, completed_at, created_at from tasks where id=?",
            (task_id,)).fetchone()
        if row:
            title, assignee, result, completed_at, created_at = row
        else:
            title = assignee = result = completed_at = created_at = None
    if not row:
        conn.close()
        return {"board": board, "id": task_id, "error": "no-task"}
    try:
        text = evidence_text(conn, task_id, result)
        tags = board_tags(conn, task_id, gates)
        # visual_review declaration: the card's own text (body + result), never
        # comments or the aggregate blob. The verdict surface stays scoped to
        # result + post-completion comments (delivery_evidence_text).
        declaration_text = "\n".join(x for x in (body, result) if x)
        visual_declared = visual_artifact_declared(declaration_text, tags)
        # spatial_tag_decision (2026-10-16): whether this board mandates an
        # explicit tag decision, and whether the card made it (trigger decl or
        # `spatial_tag: none`). Read from the card's own text (body + result).
        _spatial_boards = spatial_decision_boards(gates)
        spatial_required = board.strip().lower() in _spatial_boards
        spatial_decided = spatial_tag_decided(declaration_text, tags, gates)
        # Gate 2.10: a board card DECLARES a board tag on its first `tags:` line
        # (body + result, never comments) — prose about a board does not.
        pcb_declared = pcb_tagged(declaration_text)
        # delivery_evidence is scoped to what the card CANNOT pre-fill: its own
        # RESULT plus comments written after completion (see
        # delivery_evidence_text). Never the aggregate blob above, which leads
        # with the card's own instructions.
        delivery = delivery_evidence_text(conn, task_id, result, completed_at)
        # Gate 2.10 (R2-3): pcb evidence is TIMESTAMP-qualified — comments the
        # DB dates at/after completed_at only. The result (no timestamp of its
        # own) can never prove post-completion, and without a completion
        # timestamp there is no qualifying surface at all.
        pcb_surface = pcb_evidence_text(conn, task_id, completed_at)
        pcb_no_completion = (not _to_epoch(completed_at))
    finally:
        conn.close()
    tier = classify_tier(board, tags, gates, task_id=task_id)
    author = profile_model(assignee or "")
    # Grandfather (D-132 addendum): exempt tasks whose effective time predates
    # the activation cutoff from ALL gates. effective = completed_at or created_at.
    since = enforce_since_ts(gates)
    effective = _to_epoch(completed_at) or _to_epoch(created_at)
    if since and effective and effective < since:
        return {"board": board, "id": task_id, "title": title, "assignee": assignee,
                "tier": tier, "verdict": "grandfathered", "passed": [], "missing": [],
                "cross_family": None, "author_family": family(author, gates),
                "ci_evidence": None, "ci": None, "ci_required": False,
                "grandfathered": True, "enforce_since_ts": since,
                "effective_ts": effective, "completed_at": completed_at,
                "created_at": created_at}
    # Per-task waiver (operator-approved, D-128 §operator discretion): the
    # spec's `task_waivers` map keys on "board:task" (or bare task) and carries
    # `reason`/`operator`. A listed task skips ALL code-tier gates — used only
    # where the completion evidence is genuinely done/merged/CI-green but some
    # mandatory gates are structurally unsatisfiable (e.g. ci_evidence tooling
    # reads ngit while the repo is GitHub-Actions-routed, or D-116 mandated a
    # non-pr/ branch that contradicts pr_branch_naming). This is a precise
    # per-task carve-out; the MANDATORY_CODE_GATES floor still holds for every
    # other card. Additions require an explicit operator decision.
    _g = gates if gates is not None else load_gates()
    _w = _g.get("task_waivers") or {}
    _waiver = _w.get(f"{board}:{task_id}") or _w.get(task_id)
    if _waiver:
        return {"board": board, "id": task_id, "title": title, "assignee": assignee,
                "tier": tier, "verdict": "waived", "passed": [], "missing": [],
                "cross_family": None, "author_family": family(author, gates),
                "ci_evidence": None, "ci": None, "ci_required": False,
                "waived": True, "waiver_reason": _waiver.get("reason"),
                "waiver_operator": _waiver.get("operator"),
                "completed_at": completed_at, "created_at": created_at}
    ev = parse_ci_evidence(text)
    # CI carve-out (operator policy, from ci_coverage_probe): a repo with no ngit
    # coverage cannot satisfy ci_evidence. Skip the check for those repos only.
    ci_exempt = _ci_repo_exempt(ev, _g)
    ci = run_ci_evidence(ev, gates) if (ev and not ci_exempt) else None
    ra = review_artifact_present(board, task_id, text)
    # Completion integrity: only enforce a PUBLISHED review when the task
    # references a PR (no PR -> nothing to publish; the artifact gate still
    # applies). None means "not applicable" and is skipped in evaluate().
    rp = (review_published_present(board, task_id, text)
          if RE_PR_REF.search(text) else None)
    # consolidated: done == landed. Enforced for every code task.
    consolidated = consolidated_present(text)
    # review_benchmark_floor: only for review tasks (reviewer assignee, a
    # *review* board, or a reviewer_model line). Infer the family tier from the
    # model when the card omits `review_tier:`.
    is_review = (str(assignee or "").startswith(("worker-reviewer", "reviewer"))
                 or "review" in str(board).lower()
                 or bool(RE_REVIEWER_MODEL.search(text)))
    rbf: bool | None = None
    if is_review:
        _mm = RE_REVIEWER_MODEL.search(text)
        _tm = RE_REVIEW_TIER.search(text)
        _model = _mm.group(1) if _mm else ""
        _tier = _tm.group(1) if _tm else None
        if _tier is None and _model:
            _ml = _model.lower()
            for _fam in ("qwen", "glm", "kimi"):
                if _fam in _ml:
                    _tier = f"tier/review-{_fam}"
                    break
            # 2026-10-10: OpenAI reviewers pin tier/review-spatial; infer it so a
            # gpt-* review is benchmark-floor-validated instead of silently skipped.
            if _tier is None and any(k in _ml for k in ("gpt", "astra", "codex")):
                _tier = "tier/review-spatial"
        rbf = review_benchmark_floor_ok(_model, _tier)
    secrets_hits = scan_secrets(text + "\n" + _attachment_text(board, task_id))
    # Only enforce the PR-branch rule when the task actually references a PR.
    # pr_branch_asserted() (not RE_PR_BRANCH.search) so that a QUOTED REFUSAL
    # cannot credit this floor gate (plebeian:t_7589d2c1).
    pr_branch = (pr_branch_asserted(text) if RE_PR_REF.search(text) else None)
    # playbook_check (D-143): only when the card references a playbook or a fleet
    # role (a change to roles/ or playbook*.yml). None means "not applicable" and
    # is skipped in evaluate().
    playbook_check = (playbook_check_present(text)
                      if RE_PLAYBOOK_REF.search(text) else None)
    # visual_review (D-128 visual/spatial gate): the declaration is a card-level
    # signal (`visual` tag or `visual_artifact:` line). The verdict must be read
    # from the scoped surface only (result + post-completion comments).
    visual_declared = visual_artifact_declared(declaration_text, tags)
    # spatial_capability is computed LAST (after grandfather/waiver returns) so
    # an exempt task never runs it, and wrapped so it can never raise out of
    # evaluate_task (cold review Q3/Q4). Fails CLOSED on error.
    try:
        _spatial_cap = spatial_capability_verdict(board, declaration_text, tags,
                                                  author, gates)
    except Exception as _e:  # pragma: no cover - defensive
        _spatial_cap = {"applicable": True, "ok": False, "shadow": True,
                        "reason": f"spatial_capability error: {_e}",
                        "class_name": ""}
    res = evaluate(tier, text, author, gates, ci_result=ci,
                   ci_required=not ci_exempt,
                   review_artifact=ra, review_published=rp,
                   consolidated=consolidated, review_benchmark_floor=rbf,
                   secrets_hits=secrets_hits,
                   pr_branch=pr_branch, playbook_check=playbook_check,
                   delivery_text=delivery,
                   visual_declared=visual_declared,
                   visual_text=delivery,
                   pcb_declared=pcb_declared,
                   pcb_text=pcb_surface,
                   pcb_completion=not pcb_no_completion,
                   spatial_decision_required=spatial_required,
                   spatial_tag_decided=spatial_decided,
                   spatial_capability_applicable=_spatial_cap["applicable"],
                   spatial_capability_ok=_spatial_cap["ok"],
                   spatial_capability_shadow=_spatial_cap["shadow"],
                   spatial_capability_reason=_spatial_cap["reason"],
                   author_profile=assignee,
                   board=board, task_id=task_id)
    res.update({"board": board, "id": task_id, "title": title, "assignee": assignee,
                "ci_evidence": ev, "ci": ci, "ci_required": not ci_exempt,
                "ci_exempt": ci_exempt,
                "review_artifact": ra, "review_published": rp,
                "consolidated": consolidated, "review_benchmark_floor": rbf,
                "secrets_hits": secrets_hits,
                "pr_branch_naming": pr_branch,
                "playbook_check": playbook_check,
                "visual_declared": visual_declared,
                "pcb_declared": pcb_declared,
                "spatial_decision_required": spatial_required,
                "spatial_tag_decided": spatial_decided,
                "spatial_capability_applicable": _spatial_cap["applicable"],
                "spatial_capability_ok": _spatial_cap["ok"],
                "spatial_capability_shadow": _spatial_cap["shadow"],
                "spatial_capability_refused": bool(_spatial_cap["applicable"]
                                                   and not _spatial_cap["ok"]),
                "spatial_capability_reason": _spatial_cap["reason"],
                "completed_at": completed_at, "created_at": created_at,
                "enforce_since_ts": since})
    return res


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("evaluate")
    p.add_argument("--board", required=True); p.add_argument("--task", required=True)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("classify")
    p.add_argument("--board", required=True); p.add_argument("--tags", default="")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("family")
    p.add_argument("--model", required=True)
    args = ap.parse_args(argv)

    if args.cmd == "evaluate":
        r = evaluate_task(args.board, args.task)
        print(json.dumps(r, indent=1) if args.json
              else f"{r.get('board')}/{r.get('id')}: tier={r.get('tier')} "
                   f"verdict={r.get('verdict')} missing={r.get('missing')}")
        return 0
    if args.cmd == "classify":
        t = classify_tier(args.board, [x for x in args.tags.split(",") if x])
        print(json.dumps({"board": args.board, "tier": t}) if args.json else t)
        return 0
    if args.cmd == "family":
        print(family(args.model))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

