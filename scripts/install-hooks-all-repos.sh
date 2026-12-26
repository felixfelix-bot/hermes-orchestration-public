#!/usr/bin/env bash
# install-hooks-all-repos.sh — install secret-detection hooks on ALL git repos
# Run once after cloning or setting up a new machine.
set -euo pipefail

SOURCE="$HOME/hermes-orchestration/.githooks"
PATTERNS="$HOME/hermes-orchestration/.secret-patterns.txt"

if [ ! -f "$SOURCE/pre-commit" ] || [ ! -f "$PATTERNS" ]; then
    echo "ERROR: Source hooks not found at $SOURCE"
    echo "Clone hermes-orchestration first, then re-run."
    exit 1
fi

INSTALLED=0
SKIPPED=0

# NOTE: ~/.hermes/hermes-agent and the profile skill/lsp trees are excluded on
# purpose. The global core.hooksPath (~/.git-hooks) already covers every repo,
# and hermes-agent is the runtime *deploy* checkout — copying a repo-local
# .githooks/ + .secret-patterns.txt into it would make the deploy tree dirty
# (which the Phase L runtime gate in repo_drift_check.py now flags). Do not
# remove these exclusions.
find "$HOME" -maxdepth 5 -name ".git" -type d 2>/dev/null \
  | grep -vE "node_modules|/.hermes/hermes-agent/|/.hermes/profiles/.*/skills/|/.hermes/profiles/.*/lsp/|.bak-|/.cache/" \
  | sort \
  | while read -r gitdir; do
      repo=$(dirname "$gitdir")

      # Create .githooks dir and copy files
      mkdir -p "$repo/.githooks"
      cp "$SOURCE/pre-commit" "$repo/.githooks/" 2>/dev/null
      cp "$SOURCE/pre-push" "$repo/.githooks/" 2>/dev/null
      cp "$PATTERNS" "$repo/.secret-patterns.txt" 2>/dev/null
      chmod +x "$repo/.githooks/"* 2>/dev/null

      # Symlink into .git/hooks/
      ln -sf "$repo/.githooks/pre-commit" "$gitdir/hooks/pre-commit" 2>/dev/null
      ln -sf "$repo/.githooks/pre-push" "$gitdir/hooks/pre-push" 2>/dev/null

      echo "  ✓ $(basename "$repo")"
    done

echo ""
echo "Done. Secret-detection hooks installed on all repos."
echo "Patterns: $PATTERNS"
