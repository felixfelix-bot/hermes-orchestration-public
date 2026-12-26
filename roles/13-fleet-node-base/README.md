# 13-fleet-node-base

Normalizes the Hermes agent layout and provisions the **per-node fleet SSH
identity** (Phase T), so laptops can pull the shared board and be repaired
cross-node.

## What it does
- **venv layout:** newer installers create a uv venv at
  `~/.hermes/hermes-agent/.hermes/`; this role aliases `venv -> .hermes` (and
  `~/.local/bin/hermes`), so all tooling that assumes `venv/bin/{python,hermes}`
  works (gateway unit, `HERMES_BIN`, etc.).
- **fleet SSH key:** generates `~/.ssh/id_fleet` per node and installs a
  `Host node-b` alias using it. Pair with `playbook-fleet-ssh.yml` to authorize the
  pubkeys on the board hub (node-b).

## Verify
```bash
~/.hermes/hermes-agent/venv/bin/hermes --version
ssh -o BatchMode=yes node-b hostname
```
