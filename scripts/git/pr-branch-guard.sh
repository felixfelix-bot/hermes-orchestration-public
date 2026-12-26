#!/usr/bin/env bash
# pr-branch-guard.sh — enforce the `pr/<slug>` PR-branch contract (D-135).
#
# ngit resolves PRs from the branch name (kind-1618 `branch-name` strips the
# `pr/` prefix), so a branch pushed as a PR MUST be `pr/<slug>`. Enforcement is
# scoped to PR pushes only: the `ngit` remote or a GitHub *fork* remote (an
# owner different from `origin`). Pushes to an owner repo / master / integration
# branches are exempt.
#
# Modes:
#   pr-branch-guard.sh check <repo> <remote-name> <remote-url> <branch>
#   pr-branch-guard.sh pre-push <repo> <remote-name> <remote-url>   # refs on stdin
#
# Env: NONPR_OK=1 disables enforcement (escape hatch).
# Exit: 0 allow, 1 block, 2 usage.
set -uo pipefail

EXEMPT_EXACT="master main maintenance"
# exempt glob-ish prefixes (leading segment)
EXEMPT_PREFIX="archive dependabot copilot ci release hotfix"

_repo() { printf '%s' "${1:-.}"; }

_owner() {  # github owner from a URL (empty otherwise)
  sed -nE 's#.*github\.com[:/]+([^/]+)/.*#\1#p' <<<"${1:-}"
}

_is_exempt() {  # $1 = branch
  local b="$1" p
  case " $EXEMPT_EXACT " in *" $b "*) return 0;; esac
  p="${b%%/*}"
  case " $EXEMPT_PREFIX " in *" $p "*) return 0;; esac
  return 1
}

# allow: 0, block: 1
_decide() {  # $1=repo $2=remote-name $3=remote-url $4=branch
  local repo="$1" rname="$2" rurl="$3" branch="$4"
  [ -n "${NONPR_OK:-}" ] && return 0
  case "$branch" in pr/*) return 0;; esac
  _is_exempt "$branch" && return 0
  # a PR push = ngit remote, or a fork remote (owner != origin owner)
  local is_pr=0
  [ "$rname" = "ngit" ] && is_pr=1
  if [ "$is_pr" = 0 ]; then
    local o_owner r_owner
    o_owner=$(_owner "$(git -C "$repo" remote get-url origin 2>/dev/null || true)")
    r_owner=$(_owner "$rurl")
    if [ -n "$r_owner" ] && [ -n "$o_owner" ] && [ "$r_owner" != "$o_owner" ]; then
      is_pr=1
    elif [ "$rurl" != "$(git -C "$repo" remote get-url origin 2>/dev/null || true)" ] \
         && [ "$rname" != "origin" ] && [ -n "$r_owner" ]; then
      is_pr=1
    fi
  fi
  [ "$is_pr" = 1 ] || return 0
  return 1
}

mode="${1:-check}"
case "$mode" in
  check)
    repo="${2:?repo}"; rname="${3:?remote-name}"; rurl="${4:?remote-url}"; branch="${5:?branch}"
    if _decide "$repo" "$rname" "$rurl" "$branch"; then
      exit 0
    fi
    echo "BLOCKED: PR branch '$branch' must use the 'pr/<slug>' prefix" >&2
    echo "  (push as pr/$branch, or set NONPR_OK=1 to override)" >&2
    exit 1
    ;;
  pre-push)
    repo="${2:?repo}"; rname="${3:?remote-name}"; rurl="${4:?remote-url}"
    rc=0
    while read -r lref lsha rref rsha; do
      [ -n "${rref:-}" ] || continue
      case "$rref" in refs/heads/*) b="${rref#refs/heads/}";; *) continue;; esac
      if ! _decide "$repo" "$rname" "$rurl" "$b"; then
        echo "BLOCKED: PR branch '$b' must use the 'pr/<slug>' prefix (remote '$rname')" >&2
        echo "  push as 'pr/$b', or set NONPR_OK=1 to override" >&2
        rc=1
      fi
    done
    exit "$rc"
    ;;
  *) echo "usage: pr-branch-guard.sh {check|pre-push} ..." >&2; exit 2;;
esac
