#!/usr/bin/env bash
# configctl-alert.sh — alert sink for the configctl drift responder (plan §4.4).
#
# `configctl respond` execs its alert sink as `$CONFIGCTL_ALERT <text>` (see
# _post_alert in configctl.py). This wrapper is that sink: it routes the message
# to the operator channel through operator_alert.py with a shared cooldown, so a
# revert storm pages the operator once instead of per divergence.
#
# The responder deliberately has NO default sink: it only alerts on a channel its
# caller named (CONFIGCTL_ALERT), so a mis-wired gate stays silent rather than
# posting to whatever it finds on the host.
set -uo pipefail

TEXT="${*:-configctl drift response}"
ALERT="${OPERATOR_ALERT:-$HOME/.hermes/scripts/operator_alert.py}"
if [ ! -f "$ALERT" ]; then
  ALERT="$(cd "$(dirname "$0")" && pwd)/../fleet/operator_alert.py"
fi
if [ ! -f "$ALERT" ]; then
  # Honest non-zero: nothing was posted, so `respond` records alert=failed
  # instead of claiming the operator was told.
  echo "configctl-alert: no operator_alert.py found ($ALERT)" >&2
  exit 3
fi

exec python3 "$ALERT" --topic configctl-drift --cooldown 3600 \
     --tag t=configctl --text "$TEXT"
