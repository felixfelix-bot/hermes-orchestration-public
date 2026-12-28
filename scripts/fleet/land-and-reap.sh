#!/usr/bin/env bash
# land-and-reap.sh — after a PR is merged, delete its branch everywhere and
# remove the local worktree, so merged work cannot strand on a stale branch.
#
# This closes the loop `worktree-reaper.sh` cannot: when a PR is squash-merged
# the branch tip is NOT an ancestor of the base, so the reaper would never touch
# it. Once the PR is confirmed MERGED we delete it — but ONLY if the local
# branch has not advanced past the PR's head (no new, unmerged local work).
#
# Usage:
#   land-and-reap.sh --pr 1234 [--repo PATH] [--base master] [--dry-run]
#   land-and-reap.sh --branch pr/foo [--repo PATH] [--base master] [--dry-run]
#   land-and-reap.sh --merged-sweep [--repo PATH] [--base master] [--apply]
#
# Never force-pushes.
set -uo pipefail
export LC_ALL=C LANG=C

REPO="${REPO:-$HOME/hermes-orchestration}"
BASE="${BASE:-master}"
DRY=0
SWEEP=0
PR=""
BRANCH=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --pr) PR="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    --repo) REPO="$2"; shift 2 ;;
    --base) BASE="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --merged-sweep) SWEEP=1; shift ;;
    --apply) DRY=0; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

remote_slug() {
  local url; url=$(git -C "$REPO" remote get-url origin 2>/dev/null)
  printf '%s' "$url" | sed -E 's#(git@|https://)github.com[:/]##; s#\.git$##'
}

# reap_one BRANCH [HEAD_OID] — reap worktree + delete local/remote branch.
reap_one() {
  local br="$1" oid="${2:-}"
  [ -n "$br" ] || return 0
  # For an explicit PR head: refuse if the local branch advanced past it.
  if [ -n "$oid" ]; then
    local local_oid
    local_oid=$(git -C "$REPO" rev-parse -q --verify "refs/heads/$br" 2>/dev/null)
    if [ -n "$local_oid" ] && [ "$local_oid" != "$oid" ]; then
      # safe only if local is behind the merged head; anything diverged/ahead is kept
      if ! git -C "$REPO" merge-base --is-ancestor "$local_oid" "$oid" 2>/dev/null; then
        echo "  REFUSE $br: local branch diverged/ahead of merged PR head ($local_oid != $oid)" >&2
        return 1
      fi
    fi
  fi

  local wt
  wt=$(git -C "$REPO" worktree list --porcelain | awk -v b="refs/heads/$br" '
    /^worktree /{p=$2} $0=="branch "b{print p}')
  if [ -n "$wt" ]; then
    local dirty
    dirty=$(git -C "$wt" status --porcelain --untracked-files=no 2>/dev/null | grep -v node_modules | wc -l)
    if [ "$dirty" != "0" ]; then
      echo "  REFUSE worktree $wt: $dirty dirty tracked file(s)" >&2
      return 1
    fi
    if [ "$DRY" = "1" ]; then echo "  WOULD remove worktree $wt"; else
      git -C "$REPO" worktree remove --force "$wt" 2>/dev/null && echo "  removed worktree $wt"
    fi
  fi
  if [ "$DRY" = "1" ]; then
    echo "  WOULD delete local+remote $br"
  else
    git -C "$REPO" branch -D "$br" >/dev/null 2>&1 && echo "  deleted local $br" || true
    git -C "$REPO" push origin --delete "$br" >/dev/null 2>&1 && echo "  deleted origin/$br" || echo "  (remote $br already gone)"
  fi
  return 0
}

if [ "$SWEEP" = "1" ]; then
  # For each local branch that currently HAS a worktree, ask GitHub for its most
  # recent MERGED PR and reap only if the local branch has not advanced past that
  # PR's head. Querying per branch (instead of listing all merged PRs) avoids the
  # reused-branch-name trap where two PRs share a head and disagree on the oid.
  slug=$(remote_slug)
  [ -n "$slug" ] || { echo "no origin remote" >&2; exit 1; }
  echo "land-and-reap sweep: $slug (dry=$DRY)"
  git -C "$REPO" worktree list --porcelain \
    | awk '/^branch /{sub("refs/heads/","",$2); print $2}' | sort -u \
    | while IFS= read -r br; do
        [ -n "$br" ] || continue
        git -C "$REPO" show-ref --verify --quiet "refs/heads/$br" || continue
        oid=$(gh pr list --repo "$slug" --head "$br" --state merged --limit 1 \
                --json headRefOid -q '.[0].headRefOid' 2>/dev/null)
        [ -n "$oid" ] && [ "$oid" != "null" ] || continue
        reap_one "$br" "$oid"
      done
  git -C "$REPO" worktree prune 2>/dev/null || true
  exit 0
fi

# single-target mode
if [ -n "$PR" ]; then
  st=$(gh pr view "$PR" --json state -q .state 2>/dev/null)
  [ "$st" = "MERGED" ] || { echo "PR $PR not MERGED (state=$st)" >&2; exit 1; }
  BR=$(gh pr view "$PR" --json headRefName -q .headRefName 2>/dev/null)
  OID=$(gh pr view "$PR" --json headRefOid -q .headRefOid 2>/dev/null)
else
  BR="$BRANCH"
  OID=""
  [ -n "$BR" ] || { echo "need --pr or --branch" >&2; exit 2; }
  if [ -n "$(git -C "$REPO" cherry "$BASE" "$BR" 2>/dev/null | grep '^+')" ]; then
    echo "branch $BR has unique unmerged patches — refusing" >&2; exit 1
  fi
fi
echo "land-and-reap: branch=$BR repo=$REPO base=$BASE dry=$DRY"
reap_one "$BR" "$OID"
