#!/usr/bin/env bash
# obs_apply.sh — render our site input and apply the generic observability role.
#
# Run from the rendered directory: the fleet repo also has host_vars/ (FIPS
# addresses, VPS keys) that would otherwise outrank the rendered inventory.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=obs_lib.sh
. "$HERE/obs_lib.sh"

TI="$(obs_ti_root)"
OUT="$(obs_render_dir)"
ROOT="$(obs_root)"

"$HERE/obs_render.sh"

cat > "${OUT}/playbook-observability.yml" <<'YAML'
---
- name: Observability stack (tollgate-ingress)
  hosts: observability
  become: true
  roles:
    - observability
YAML

cd "$OUT"
ANSIBLE_CONFIG="${ROOT}/ansible-observability.cfg" \
ANSIBLE_PRIVATE_KEY_FILE="${OBS_SSH_KEY:-$HOME/.ssh/id_ed25519}" \
ANSIBLE_ROLES_PATH="${TI}/ansible/roles" \
  ansible-playbook \
    -i "${OUT}/inventory.ini" \
    "${OUT}/playbook-observability.yml" \
    -e "@${OUT}/group_vars/all.yml"
