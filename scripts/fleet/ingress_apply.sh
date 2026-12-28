#!/usr/bin/env bash
# ingress_apply.sh — render the site and deploy the tollgate-ingress control plane.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=obs_lib.sh
. "$HERE/obs_lib.sh"

TI="$(obs_ti_root)"
OUT="$(obs_render_dir)"
ROOT="$(obs_root)"

"$HERE/obs_render.sh" >/dev/null

cat > "${OUT}/playbook-ingress.yml" <<'YAML'
---
- name: TollGate ingress control plane
  hosts: ingress_control
  become: true
  roles:
    - ingress_control
YAML

cd "$OUT"
ANSIBLE_CONFIG="${ROOT}/ansible-observability.cfg" \
ANSIBLE_PRIVATE_KEY_FILE="${OBS_SSH_KEY:-$HOME/.ssh/id_ed25519}" \
ANSIBLE_ROLES_PATH="${TI}/ansible/roles" \
  ansible-playbook \
    -i "${OUT}/inventory.ini" \
    "${OUT}/playbook-ingress.yml" \
    -e "@${OUT}/group_vars/all.yml"
