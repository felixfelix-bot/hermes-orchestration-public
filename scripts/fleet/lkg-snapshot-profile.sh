#!/usr/bin/env bash
# lkg-snapshot-profile.sh — profile-cron entry point for lkg-snapshot.
#
# The manager cron runner refuses any script whose *real* path resolves outside
# the profile scripts dir, so a symlink to ~/.hermes/scripts/ is rejected with
# "script path resolves outside the scripts directory". This file is installed
# as a REAL file inside the profile scripts dir; it execs the canonical global
# script (which resolves fleet_lkg.py next to itself, then falls back to
# ~/.hermes/scripts/fleet_lkg.py).
set -uo pipefail
exec "${HOME}/.hermes/scripts/lkg-snapshot.sh" "$@"
