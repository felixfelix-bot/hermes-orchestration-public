# 07-fleet-sudo

Separate the **automation** identity from the **operator** identity so a stolen
*operator* SSH key cannot become root.

## Model
- `fleet-admin` — dedicated account with a scoped `NOPASSWD`, its own key, used
  by Ansible `become`. Keys/credential are separate from the operator's.
- Operator accounts (`fleet` / `debian` / `fleet`) — keep login keys but
  **require a password for sudo**.
- The hermes agent keeps a **narrow `NOPASSWD` allowlist** (exact commands).

## Safety
**Inert by default** (`fleet_sudo_enabled: false`). Merging this role changes
nothing until an operator opts in. Applying it wrong can break non-interactive
automation and lock out sudo, so it runs **only in a maintenance window** with a
canary — see `docs/RUNBOOK-fleet-sudo-separation.md`.

## Why not just disable NOPASSWD?
A password kept on-node for automation (askpass/ansible) is readable by anyone
holding the key, so it does not stop key theft. Only a separate identity does.
