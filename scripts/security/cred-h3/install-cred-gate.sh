#!/usr/bin/env bash
# install-cred-gate.sh — install the CRED-H3 retired-credential literal gate.
#
# Artifacts (all versioned next to this script):
#   hooks/pre-commit        fleet pre-commit  (literal gate + legacy scan + repo-hook chain)
#   hooks/pre-push          fleet pre-push    (tree + range literal scan + legacy + chain)
#   hooks/cred-gate.conf    knobs (LITERAL_GATE / TREE_SCAN / LEGACY_PATTERN_SCAN /
#                           LEGACY_RANGE_BLOCK / CHAIN_REPO_HOOKS)
#   hooks/secret-patterns.txt  the CLASS-PATTERN CATALOGUE (regexes only, no
#                           values) + the `# range:advisory` / `# range:block`
#                           tier markers. Versioned here (t_0d27779f) so it is
#                           reviewable and provably the file the hooks read.
#   hooks/cred_gate.sh      the gate engine
#   hooks/cred-exempt.txt   the exemption POLICY TABLE (see below) — installed
#                           only when absent, because it is operator data
#   hooks/cred-needles-exclude.txt  the needle EXCLUSION POLICY (rule ids only, so
#                           it is versioned and reviewed; same install rule)
#   hooks/build-cred-needles.py  regenerates the needle table from the rules JSON
#   hooks/redact-needles.py presentation filter: the nightly scanner pipes its
#                           class-pattern excerpts through it so no report, cron
#                           log or Signal message ever carries a literal value
#   tests/*                 the hermetic proof harnesses (see README.md)
#
# POLICY TABLE (t_9388d148; repo dimension + added-line symmetry t_3f2c9f1d):
# cred-exempt.txt exempts ONE rule id in ONE repo-relative path IN ONE REPO —
# "<repo-glob> TAB <rule-id> TAB <path-glob> TAB <owner-card> TAB <why>". It exists
# for files whose PURPOSE is to carry a retired literal (a purge list that signs the
# NIP-09 deletions for the fixture keys it deletes, a fixture keypair table, a
# spec's key), which can never be clean and would otherwise block every later push
# on the branch. The repo selector is matched against the checkout's identity keys
# (owner/name for each configured remote, the unqualified name, the top-level
# directory basename); `*` is the explicit, written-out opt-in to fleet-global, and
# a legacy 4-field row still loads as fleet-global with a warning on every run.
# The policy NEVER protects an ADDED line, in ANY mode: pre-commit (--staged) refuses
# an introduced literal inside an exempt path exactly as pre-push does. An existing
# table is never overwritten by this installer.
#
# NOT versioned on purpose: cred-needles.txt (it holds the retired literals). It is
# regenerated from ~/secrets/cred-scan-rules.json, which stays outside every repo,
# and regeneration is non-destructive by default: build-cred-needles.py writes a
# .candidate + a masked delta unless it is given --install, because a wider table
# changes what the whole fleet blocks (t_3f2c9f1d finding 4). What IS versioned is
# the exclusion policy that keeps documentation/placeholder rules out of the enforced
# table (hooks/cred-needles-exclude.txt, rule IDs only — never a literal).
#
# Usage:
#   install-cred-gate.sh              # install files into ~/.git-hooks, keep current config
#   install-cred-gate.sh --activate   # also set the global core.hooksPath (fleet-wide ON)
#   install-cred-gate.sh --deactivate # unset the global core.hooksPath (files stay)
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DST="${GIT_HOOKS_DIR:-$HOME/.git-hooks}"
RULES="${CRED_SCAN_RULES:-$HOME/secrets/cred-scan-rules.json}"
STAMP="$(date +%Y%m%d%H%M%S)"

mkdir -p "$DST"
for f in pre-commit pre-push cred-gate.conf secret-patterns.txt cred_gate.sh build-cred-needles.py redact-needles.py; do
    [ -f "$SRC/hooks/$f" ] || { echo "missing artifact: $SRC/hooks/$f" >&2; exit 2; }
    if [ -f "$DST/$f" ] && ! cmp -s "$SRC/hooks/$f" "$DST/$f"; then
        cp -p "$DST/$f" "$DST/$f.bak-$STAMP"
        echo "backed up existing $DST/$f -> $DST/$f.bak-$STAMP"
    fi
    # hooks and the gate engine must be executable; knob/catalogue files must not be
    case "$f" in
        *.conf|*.txt) MODE=644 ;;
        *)            MODE=755 ;;
    esac
    install -m "$MODE" "$SRC/hooks/$f" "$DST/$f"
    echo "installed $DST/$f"
done
chmod 600 "$DST/cred-needles.txt" 2>/dev/null || true

# The exemption policy table is OPERATOR DATA: ship it only when the target has
# none, so an install never silently drops a local exemption (t_9388d148).
if [ -f "$SRC/hooks/cred-exempt.txt" ]; then
    if [ -s "$DST/cred-exempt.txt" ]; then
        echo "kept existing policy table: $DST/cred-exempt.txt (not overwritten)"
        echo "  review it against $SRC/hooks/cred-exempt.txt for new fleet entries"
    else
        install -m 644 "$SRC/hooks/cred-exempt.txt" "$DST/cred-exempt.txt"
        echo "installed $DST/cred-exempt.txt (exemption policy table)"
    fi
fi

# The needle exclusion policy is versioned fleet policy (rule IDs only), but a host
# may carry local rows: ship the fleet copy only when the target has none.
if [ -f "$SRC/hooks/cred-needles-exclude.txt" ]; then
    if [ -s "$DST/cred-needles-exclude.txt" ]; then
        echo "kept existing exclusion policy: $DST/cred-needles-exclude.txt (not overwritten)"
        echo "  review it against $SRC/hooks/cred-needles-exclude.txt for new fleet rows"
    else
        install -m 644 "$SRC/hooks/cred-needles-exclude.txt" "$DST/cred-needles-exclude.txt"
        echo "installed $DST/cred-needles-exclude.txt (needle exclusion policy)"
    fi
fi

if [ ! -r "$RULES" ]; then
    echo "WARNING: rules JSON not found ($RULES) — needle table not regenerated." >&2
    echo "         The gate FAILS CLOSED until a table exists: python3 $DST/build-cred-needles.py --install" >&2
else
    python3 "$DST/build-cred-needles.py" --install
fi

case "${1:-}" in
    --activate)
        git config --global core.hooksPath "$DST"
        echo "activated: core.hooksPath=$(git config --global core.hooksPath)"
        ;;
    --deactivate)
        git config --global --unset core.hooksPath || true
        echo "deactivated: the fleet hooks are dormant again (files left in place)"
        ;;
    "")
        echo "note: run with --activate to turn the gate on fleet-wide."
        ;;
    *)
        echo "unknown option: $1" >&2; exit 2 ;;
esac

echo "verify: $DST/cred_gate.sh --text <file>   (0 clean / 1 literal found / 2 unusable)"
