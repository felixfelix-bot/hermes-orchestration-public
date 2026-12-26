#!/usr/bin/env bash
# kanban_html_viewer.sh — wrapper for kanban_html_viewer.py cron job
set -u
export PATH="$HOME/.hermes/hermes-agent/venv/bin:$PATH"
exec python3 "$HOME/.hermes/profiles/manager/scripts/kanban_html_viewer.py" 2>&1
