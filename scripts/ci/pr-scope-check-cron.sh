#!/usr/bin/env bash
# pr-scope-check-cron.sh — nightly open-PR foreign-commit/scope watchdog.
#
# Healthy run: NOTHING on stdout, exit 0 (pure silence; scheduler sends nothing).
# Findings: compact digest, exit 0 (no-agent cron failures must not become a
# misleading provider-quota alert). State is deliberately not deduplicated here:
# the checker itself is silent when clean and this wrapper reports the current
# anomaly set whenever one exists.
#
# This sweep watches FOREIGN COMMITS only. It deliberately sets the file-count
# tripwire out of reach (PR_SCOPE_MAX_FILES, default 9999): this checks EVERY
# open PR, and large PRs are legitimate here (consolidated migrations are the
# house style), so a 25-file tripwire would cry wolf nightly — the exact noise
# class this watchdog exists to end. A foreign commit, by contrast, is a true
# positive every time: it is the 2026-10-09 incident and nothing else. The
# file-count tripwire remains meaningful on the pre-merge gate, where the author
# knows and declares the expected scope.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CHECK="${PR_SCOPE_CHECK:-$HERE/check_pr_scope.py}"
REPO="${HERMES_ORCH_REPO:-$(cd "$HERE/../.." && pwd)}"
MAX_FILES="${PR_SCOPE_MAX_FILES:-9999}"

# Locate a usable checkout; failure is an anomaly but never a cron exit failure.
if [ ! -x "$CHECK" ]; then
  echo "pr_scope_check: FAIL — cannot locate executable $CHECK"
  exit 0
fi

# Keep refs current, but tolerate an offline remote.
git -C "$REPO" fetch origin --prune --quiet 2>/dev/null || true

prs="$(cd "$REPO" && gh pr list --state open --limit 50 \
  --json number,headRefName --jq '.[]|"\(.number) \(.headRefName)"' 2>/dev/null)"
if [ $? -ne 0 ]; then
  echo "pr_scope_check: FAIL — gh pr list failed"
  exit 0
fi

failures=0
while IFS=' ' read -r number branch; do
  [ -n "${number:-}" ] || continue

  # A PR head may not be present locally (especially after branch deletion or
  # a shallow/offline fetch). Fetch it explicitly by refspec before checking.
  if ! git -C "$REPO" rev-parse --verify --quiet "refs/heads/$branch^{commit}" >/dev/null \
     && ! git -C "$REPO" rev-parse --verify --quiet "refs/remotes/origin/$branch^{commit}" >/dev/null; then
    git -C "$REPO" fetch origin --quiet \
      "refs/heads/$branch:refs/remotes/origin/$branch" 2>/dev/null || true
  fi

  # Use origin/<branch> when it exists so the checker sees the remote PR head;
  # otherwise try the local branch. Do not crash on a vanished head.
  ref="$branch"
  if git -C "$REPO" rev-parse --verify --quiet "refs/remotes/origin/$branch^{commit}" >/dev/null; then
    ref="origin/$branch"
  elif ! git -C "$REPO" rev-parse --verify --quiet "refs/heads/$branch^{commit}" >/dev/null; then
    echo "PR #$number ($branch): SKIP — branch not present locally"
    continue
  fi

  out="$(python3 "$CHECK" --repo "$REPO" --base origin/master \
    --branch "$ref" --max-files "$MAX_FILES" --cron 2>&1)"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "PR #$number ($branch):"
    printf '%s\n' "$out"
    failures=$((failures + 1))
  fi
done <<< "$prs"

if [ "$failures" -eq 0 ]; then
  # Pure silence is the healthy contract; do not print a summary.
  exit 0
fi

# Compact digest, then the individual checker findings above.
exit 0
