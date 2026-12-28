#!/usr/bin/env bash
# Shared helpers for the thin tollgate-ingress wrapper.
set -euo pipefail

obs_root() {
  cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd
}

obs_ti_root() {
  if [ -n "${TOLLGATE_INGRESS_ROOT:-}" ] && [ -f "${TOLLGATE_INGRESS_ROOT}/src/tollgate_ingress/site.py" ]; then
    printf '%s\n' "$TOLLGATE_INGRESS_ROOT"
    return
  fi
  local root candidate
  root="$(obs_root)"
  for candidate in \
    "${root}/../tollgate-ingress" \
    "${HOME}/worktrees/tollgate-ingress" \
    "${HOME}/tollgate-ingress" \
    "/opt/tollgate-ingress"; do
    if [ -f "${candidate}/src/tollgate_ingress/site.py" ]; then
      printf '%s\n' "$candidate"
      return
    fi
  done
  echo "tollgate-ingress checkout not found; set TOLLGATE_INGRESS_ROOT" >&2
  return 1
}

obs_site() {
  printf '%s\n' "${OBS_SITE:-$(obs_root)/site/hermes.yaml}"
}

obs_render_dir() {
  printf '%s\n' "${OBS_RENDER_DIR:-$(obs_root)/build/site/hermes}"
}
