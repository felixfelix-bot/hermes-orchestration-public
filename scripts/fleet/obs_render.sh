#!/usr/bin/env bash
# obs_render.sh — validate our site input and render the generic stack outputs.
#
# The site file (site/hermes.yaml) is ours. The schema, renderer, roles and
# dashboard live in the tollgate-ingress checkout (TOLLGATE_INGRESS_ROOT, or a
# sibling/known path).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=obs_lib.sh
. "$HERE/obs_lib.sh"

TI="$(obs_ti_root)"
SITE="$(obs_site)"
OUT="$(obs_render_dir)"

PYTHONPATH="${TI}/src" python3 -m tollgate_ingress.cli site-validate --site "$SITE"
PYTHONPATH="${TI}/src" python3 -m tollgate_ingress.cli site-render --site "$SITE" --out "$OUT"
printf 'rendered %s -> %s\n' "$SITE" "$OUT"
