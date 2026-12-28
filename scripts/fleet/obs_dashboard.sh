#!/usr/bin/env bash
# obs_dashboard.sh — open Grafana through a loopback SSH tunnel.
#
# The public URL is https://bond.orangesync.tech. The tunnel remains the admin
# path and the fallback when the edge is unavailable. It uses the public SSH
# address by default because the FIPS peer path can be lost; override with
# OBS_SSH_HOST / OBS_SSH_KEY.
set -euo pipefail

HOST="${OBS_SSH_HOST:-debian@203.0.113.128.219}"
KEY="${OBS_SSH_KEY:-$HOME/.ssh/id_ed25519}"
LOCAL_PORT="${OBS_LOCAL_PORT:-3000}"

cat <<EOF
Public:  https://bond.orangesync.tech
Tunnel:  http://127.0.0.1:${LOCAL_PORT}
User:    admin
Password: ssh ${HOST} 'sudo cat /opt/observability/grafana_admin_password'
Ctrl-C closes the tunnel.
EOF

exec ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new \
  -i "$KEY" -N -L "${LOCAL_PORT}:127.0.0.1:3000" "$HOST"
