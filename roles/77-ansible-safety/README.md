# 77-ansible-safety

Memory-safe Ansible defaults + OOM policy, as config-as-code.

Codifies the host-level mitigations applied by hand on 2026-09-30 after repeated
long-play failures on the memory-tight manager (CobradorWave, 7 GiB / 4 cores):

- **User-level `~/.ansible.cfg`** (`forks = 1`). Runs launched from outside the
  repo fall back to the default `forks = 5`, spawning up to five remote AnsiballZ
  interpreters at once — the peak that tipped the box over and surfaced as
  "Shared connection closed". The repo `ansible.cfg` already lowers forks for
  runs from the repo; this covers ad-hoc and worktree runs.
- **systemd-oomd drop-in** (`SwapUsedLimit=80%`, pressure limit 60% for 20 s).
  Acts on swap/memory pressure before the box thrashes, rather than waiting for
  the kernel OOM killer at the upstream 90% swap default.

## Vars

| Var | Default | Purpose |
| --- | --- | --- |
| `ansible_safety_forks` | `1` | Concurrent forks in the user config |
| `ansible_safety_user_cfg` | `{{ ansible_user_dir }}/.ansible.cfg` | Config path |
| `oomd_swap_used_limit` | `80%` | Swap threshold for oomd action |
| `oomd_memory_pressure_limit` | `60%` | PSI memory-pressure percentage |
| `oomd_memory_pressure_duration` | `20s` | How long pressure must hold |

## Notes

- Repo-local `ansible.cfg` files take precedence over `~/.ansible.cfg`, so the
  fleet repo's own `ansible.cfg` still governs runs from the repo.
- The oomd restart is conditional on the drop-in changing (no churn on re-run).
