#!/usr/bin/env python3
"""lint_gate_capture.py — ban the vacuous-green exit-code capture (F6).

PLAN: docs/PLAN-router-monitor-integrity-2026-09-27.md §3/§4 Layer 1, and
AGENTS.md §"Honest gate evidence — no vacuous green (2026-09-26, Phase P)".

    cmd | tail -4; echo "rc=$?"     # WRONG: $? is *tail*'s status, not cmd's.
                                    # A failing gate reads green forever.
    set -o pipefail
    cmd | tail -4; echo "rc=$?"     # RIGHT: pipefail makes $? the pipeline status.
    cmd | tail -4
    rc=${PIPESTATUS[0]}             # RIGHT.

Rules
  R1 (shell): a statement that pipes (``|``) into another command AND reads an
     exit status from ``$?`` while ``pipefail`` is not in force for that line.
  R2 (python): a shell command string handed to the shell (``shell=True`` or
     ``os.system``) that both pipes and reads ``$?``.

Scope: ``*.sh``, ``*.bash``, ``*.py`` under the scanned path.
Exempt by construction: VCS/build artifacts (``.git``, ``node_modules``,
``__pycache__``, ``.venv``), this linter itself, and the negative-test fixture
``tests/test_lint_gate_capture.py`` (it must contain the literal bad string to
prove the rule fires) — both are declared in ``DEFAULT_EXCLUDES`` so the
exemption is auditable rather than accidental.

Ratchet: the repo has pre-existing offenders. ``--baseline FILE`` records the
accepted count per file so the ban lands without rewriting the whole tree; a NEW
offender in a new file (or beyond the recorded count) still fails. Generate with
``--write-baseline``.

Exit: 0 = no (unbaselined) offender; 1 = offenders found; 2 = usage/IO error.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_BASELINE = REPO_ROOT / "state" / "ci" / "lint_gate_capture_baseline.txt"

SHELL_SUFFIXES = (".sh", ".bash")
PY_SUFFIXES = (".py",)

DEFAULT_EXCLUDES = (
    ".git", "node_modules", "__pycache__", ".venv", "venv", "site-packages",
    ".mypy_cache", ".pytest_cache", "worktrees",
)

SELF_EXCLUDES = (
    # A linter must not flag itself, and its negative tests must contain the bug
    # being banned (the literal `cmd | tail -4; echo $?`). Both are explicit.
    "scripts/ci/lint_gate_capture.py",
    "tests/test_lint_gate_capture.py",
)

PIPEFAIL_RE = re.compile(r"set\s+[^\n;]*pipefail")
# A pipeline (a `|` that is not `||` and not an escaped `\|` regex alternation)...
PIPE_RE = re.compile(r"(?<!\|)(?<!\\)\|(?!\|)")
# ... whose LAST stage is a text filter that always exits 0, so a `$?` read after
# it reports the filter, never the gate that matters.
MASKING_RE = re.compile(
    r"(?<!\|)(?<!\\)\|(?!\|)\s*(?:[A-Za-z0-9_./-]*/)?"
    r"(tail|head|grep|egrep|fgrep|cut|sort|uniq|awk|sed|wc|tee|column|nl|less|more)\b")
# ... whose status is then read through `$?` rather than PIPESTATUS.
DOLLAR_Q_RE = re.compile(r"\$\?")
PIPESTATUS_RE = re.compile(r"PIPESTATUS")
PY_SHELL_CALL_RE = re.compile(r"shell\s*=\s*True|os\.system|subprocess\.(run|call|check_output|Popen)")
SINGLE_QUOTED_RE = re.compile(r"'[^']*'")
COMMENT_RE = re.compile(r"^\s*#")

RULE = "vacuous-exit-capture"


def _logical_lines(text: str):
    """Yield (first_line_number, joined_text) with backslash continuations joined.

    A gate is captured per *logical line*, not per `;`-statement: the banned form
    is `cmd | tail -4; echo $?`, where the pipe and the `$?` read are two
    statements of one line, and its two-line twin (`cmd | tail -4` newline
    `echo $?`) is the same bug.
    """
    buf: str | None = None
    start = 0
    for i, raw in enumerate(text.splitlines(), start=1):
        line = raw if buf is None else f"{buf} {raw.lstrip()}"
        if line.rstrip().endswith("\\"):
            if buf is None:
                start = i
            buf = line.rstrip()[:-1]
            continue
        yield (start if buf is not None else i, line)
        buf = None


def scan_shell(path: Path) -> list[dict]:
    text = path.read_text(errors="replace")
    pipefail_line = 0
    for i, line in enumerate(text.splitlines(), start=1):
        if PIPEFAIL_RE.search(line):
            pipefail_line = i
            break

    def offender(lineno: int, snippet: str) -> dict:
        return {
            "path": str(path), "line": lineno, "rule": RULE,
            "snippet": snippet.strip()[:160],
            "why": ("$? reads the LAST command in the pipeline, not the gate; "
                    "use `set -o pipefail` or ${PIPESTATUS[0]}"),
        }

    findings: list[dict] = []
    lines = list(_logical_lines(text))
    for idx, (lineno, line) in enumerate(lines):
        if COMMENT_RE.match(line):
            continue  # a comment that documents the bug is not the bug (run_gate.sh)
        code = SINGLE_QUOTED_RE.sub("''", line)  # ignore single-quoted data/regexes
        if not MASKING_RE.search(code):
            # No masking final stage: `printf x | the_gate "$@"; exit $?` correctly
            # reports the gate's own status, so there is nothing vacuous to flag.
            continue
        if PIPESTATUS_RE.search(code):
            continue  # correct form
        if pipefail_line and lineno >= pipefail_line:
            continue  # pipefail in force: $? IS the pipeline's status
        if DOLLAR_Q_RE.search(code):
            findings.append(offender(lineno, line))
            continue
        # two-line twin: the pipe, then the status read on the next line
        if idx + 1 < len(lines):
            nxt_lineno, nxt = lines[idx + 1]
            if DOLLAR_Q_RE.search(nxt) and not PIPESTATUS_RE.search(nxt):
                findings.append(offender(nxt_lineno, f"{line}; {nxt}"))
    return findings


def scan_python(path: Path) -> list[dict]:
    findings = []
    for lineno, line in enumerate(path.read_text(errors="replace").splitlines(), start=1):
        if COMMENT_RE.match(line):
            continue
        if not PY_SHELL_CALL_RE.search(line):
            continue
        for m in re.finditer(r"""(['"])(.*?)\1""", line):
            cmd = m.group(2)
            if MASKING_RE.search(cmd) and DOLLAR_Q_RE.search(cmd):
                findings.append({
                    "path": str(path), "line": lineno, "rule": RULE,
                    "snippet": line.strip()[:160],
                    "why": ("a shell string that pipes into a text filter and then "
                            "reads $? reports the filter's status, not the gate's"),
                })
                break
    return findings


def iter_files(root: Path, excludes: tuple[str, ...]):
    if root.is_file():
        yield root
        return
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        parts = set(p.parts)
        if parts & set(excludes):
            continue
        if any(x in str(p) for x in ("/.git/", "/node_modules/")):
            continue
        if p.suffix in SHELL_SUFFIXES or p.suffix in PY_SUFFIXES:
            yield p


def rel(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path)


def scan(path: Path, root: Path | None = None) -> list[dict]:
    root = root or path
    out: list[dict] = []
    for f in iter_files(path, DEFAULT_EXCLUDES):
        r = rel(f, root)
        if r in SELF_EXCLUDES or any(r.endswith(s) for s in SELF_EXCLUDES):
            continue
        if f.suffix in SHELL_SUFFIXES:
            out.extend(scan_shell(f))
        else:
            out.extend(scan_python(f))
    for f in out:
        f["path"] = rel(Path(f["path"]), root)
    return out


def load_baseline(path: Path) -> dict[str, int]:
    allowed: dict[str, int] = {}
    if not path.exists():
        return allowed
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2:
            continue
        allowed[parts[0]] = int(parts[1])
    return allowed


def write_baseline(findings: list[dict], path: Path) -> None:
    counts: dict[str, int] = {}
    for f in findings:
        counts[f["path"]] = counts.get(f["path"], 0) + 1
    path.parent.mkdir(parents=True, exist_ok=True)
    body = [
        "# lint_gate_capture baseline (F6 ratchet, PLAN-router-monitor-integrity-2026-09-27)",
        "# path<TAB>accepted_offenders — a NEW offender (new file, or beyond the",
        "# recorded count) fails the lint. Rewrite the offender and lower the count.",
    ]
    for p, n in sorted(counts.items()):
        body.append(f"{p}\t{n}")
    path.write_text("\n".join(body) + "\n")


def apply_baseline(findings: list[dict], allowed: dict[str, int]) -> list[dict]:
    seen: dict[str, int] = {}
    kept = []
    for f in findings:
        n = seen.get(f["path"], 0) + 1
        seen[f["path"]] = n
        if n <= allowed.get(f["path"], 0):
            continue
        kept.append(f)
    return kept


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--path", default=str(REPO_ROOT),
                    help="file or directory to scan")
    ap.add_argument("--baseline", default=None,
                    help="accept-count file (ratchet); default: repo baseline")
    ap.add_argument("--write-baseline", default=None,
                    help="record the current offenders as accepted debt")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    root = Path(args.path)
    if not root.exists():
        print(f"lint_gate_capture: no such path: {root}", file=sys.stderr)
        return 2
    findings = scan(root, REPO_ROOT)

    if args.write_baseline:
        write_baseline(findings, Path(args.write_baseline))
        if not args.quiet:
            print(f"lint_gate_capture: baseline written "
                  f"({len(findings)} offenders) -> {args.write_baseline}")
        return 0

    baseline = Path(args.baseline) if args.baseline else (
        DEFAULT_BASELINE if root == REPO_ROOT or REPO_ROOT in root.parents else None)
    failing = findings
    suppressed = 0
    if baseline and baseline.exists():
        allowed = load_baseline(baseline)
        failing = apply_baseline(findings, allowed)
        suppressed = len(findings) - len(failing)

    if args.json:
        print(json.dumps(failing, indent=1))
        return 1 if failing else 0

    for f in failing:
        print(f"{f['path']}:{f['line']}: {f['rule']}: {f['snippet']}")
        if not args.quiet:
            print(f"    -> {f['why']}")
    if failing:
        print(f"lint_gate_capture: {len(failing)} new offender(s) "
              f"({suppressed} baselined); use scripts/ci/run_gate.sh or "
              f"${{PIPESTATUS[0]}} instead of `cmd | tail -N; echo $?`")
        return 1
    if not args.quiet:
        print(f"lint_gate_capture: clean ({suppressed} baselined offender(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
