#!/usr/bin/env bash
# obs_status.sh — read-only health check for the observability stack.
#
# Defaults to the public SSH address because the FIPS peer path can be lost.
set -euo pipefail

HOST="${OBS_SSH_HOST:-debian@203.0.113.128.219}"
KEY="${OBS_SSH_KEY:-$HOME/.ssh/id_ed25519}"

ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new -i "$KEY" \
  "$HOST" 'bash -s' <<'EOS'
set -e
printf 'VictoriaMetrics: '
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8428/health
printf 'Grafana:         '
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/api/health
printf 'mt6000 scrape:   '
curl -sS --get --data-urlencode 'query=max(up{job="mt6000"})' \
  http://127.0.0.1:8428/api/v1/query | sed -n 's/.*"value":\[[^,]*,"\([^"]*\)"\].*/\1/p'
printf '\nendpoints:       '
curl -sS --get --data-urlencode 'query=mt6000_mptcp_endpoints' \
  http://127.0.0.1:8428/api/v1/query | sed -n 's/.*"value":\[[^,]*,"\([^"]*\)"\].*/\1/p'
printf '\n'
EOS
