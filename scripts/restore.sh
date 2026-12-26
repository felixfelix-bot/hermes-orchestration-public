#!/usr/bin/env bash
# Hermes bare-metal restore script.
# Rebuilds a machine from git clone + ansible-playbook.
#
# Usage:
#   ./restore.sh [--worker] [--check] [--clone <repo-url>] [--dest <dir>]
#
#   --worker          Set up as a worker node (not manager)
#   --check           Dry-run (ansible --syntax-check only)
#   --clone <url>     git clone <url> into --dest first, then run from there
#   --dest <dir>      Clone target directory (default: ~/hermes-orchestration)
#   -h, --help        Show this help
#
# Without --clone the script runs in place, assuming it is already inside a
# checkout of this repo (REPO_DIR = parent of this script's directory).
#
# Prerequisites:
#   1. ansible installed (git too, when using --clone)
#   2. SSH keys configured (for worker nodes)
#   3. Secrets restored manually (see docs/RESTORE.md)
set -euo pipefail

usage() {
  sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'
}

ROLE="manager"
CHECK=""
CLONE_URL=""
DEST="${HOME}/hermes-orchestration"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --worker) ROLE="worker" ;;
    --check)  CHECK="--syntax-check" ;;
    --clone)
      CLONE_URL="${2:-}"
      if [[ -z "$CLONE_URL" ]]; then echo "❌ --clone requires a repo URL"; exit 1; fi
      shift ;;
    --dest)
      DEST="${2:-}"
      if [[ -z "$DEST" ]]; then echo "❌ --dest requires a directory"; exit 1; fi
      shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown arg: $1"; exit 1 ;;
  esac
  shift
done

# Step 0: locate (or obtain) the repo checkout
if [[ -n "$CLONE_URL" ]]; then
  if ! command -v git &>/dev/null; then
    echo "❌ git not found (required for --clone). Install with: sudo apt install git"
    exit 1
  fi
  if [[ -d "$DEST/.git" ]]; then
    echo "▶ Repo already present at $DEST — updating (git pull --ff-only)..."
    git -C "$DEST" pull --ff-only
  else
    echo "▶ Cloning $CLONE_URL → $DEST ..."
    mkdir -p "$(dirname "$DEST")"
    git clone "$CLONE_URL" "$DEST"
  fi
  REPO_DIR="$(cd "$DEST" && pwd)"
else
  REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
fi
cd "$REPO_DIR"

echo "══════════════════════════════════════════════════"
echo "  Hermes Bare-Metal Restore"
echo "  Role: $ROLE"
echo "  Repo: $REPO_DIR"
echo "══════════════════════════════════════════════════"
echo ""

# Step 1: Verify ansible is available
if ! command -v ansible-playbook &>/dev/null; then
  echo "❌ ansible-playbook not found. Install with:"
  echo "   pip install ansible"
  echo "   or: sudo apt install ansible"
  exit 1
fi

# Step 2: Verify the ansible inputs exist
for f in inventory.ini playbook.yml; do
  if [[ ! -f "$REPO_DIR/$f" ]]; then
    echo "❌ Missing $f in $REPO_DIR — is this the hermes-orchestration repo?"
    exit 1
  fi
done

# Step 3: Run ansible playbook
if [[ "$ROLE" == "worker" ]]; then
  LIMIT="--limit workers"
else
  LIMIT="--limit managers"
fi

echo "▶ Running ansible-playbook $LIMIT $CHECK..."
# shellcheck disable=SC2086  # word splitting of LIMIT/CHECK is intentional
ansible-playbook -i inventory.ini playbook.yml $LIMIT $CHECK

echo ""
echo "══════════════════════════════════════════════════"
echo "  ✅ Restore complete!"
echo ""
echo "  Manual steps still needed:"
echo "    1. Restore secrets:"
echo "       - ~/.hermes/profiles/manager/.env (z.ai keys)"
echo "       - ~/.hermes/profiles/*/config.yaml (if not sanitized)"
echo "       - kanban.db (from backup)"
echo "    2. Start services:"
echo "       systemctl --user enable --now hermes-state-sync.timer"
echo "       systemctl --user enable --now zai-proxy.service (if proxy node)"
echo "    3. Verify:"
echo "       curl localhost:9099/quota  (proxy)"
echo "       curl localhost:9100/health (monitor)"
echo "══════════════════════════════════════════════════"
