#!/usr/bin/env bash
# dns_apply.sh — upsert the public dashboard A record in Cloudflare.
#
# Requires CLOUDFLARE_API_TOKEN (and optionally CLOUDFLARE_ZONE_ID) in the
# environment; the same variables the tollgate-infrastructure-kit uses. The
# command fails closed if the token is missing.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=obs_lib.sh
. "$HERE/obs_lib.sh"

TI="$(obs_ti_root)"
SITE="$(obs_site)"
PYTHONPATH="${TI}/src" python3 -m tollgate_ingress.cli site-dns --site "$SITE"
