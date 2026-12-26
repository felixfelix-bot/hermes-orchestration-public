# 81-kicad-headless

Reproducible KiCad 9 headless PCB toolchain (`kicad-cli` + `pcbnew` Python
bindings) for the balloon PCB program's two toolchain hosts.

## Why this role exists

The balloon PCB program is gated on `kicad-cli` (DRC scoring, gerber export,
`pcb_zero_burn.py`) and on `pcbnew` under the **system** `/usr/bin/python3`
(board mutation, DSN export). Both `node-a` and `node-b` had KiCad 9 installed
**by hand** (`apt install kicad` run outside any playbook): nothing in this
repo provisioned it, so a rebuilt node would silently lack the toolchain and
every PCB card would stall on "kicad-cli: command not found". This role is the
config-as-code replacement — same pattern as `79-build-runner` codifying the
hand-installed node/bun toolchains.

## What it installs

| item | where | why |
|---|---|---|
| `kicad` (Debian/Ubuntu package, KiCad 9.x) | `/usr/bin/kicad-cli`, `/usr/lib/python3/dist-packages/pcbnew` | one distro package provides BOTH the CLI and the bindings, built against the same KiCad version and the same default `python3` |
| version guard | first post-install probe | the role **fails closed** if the installed major version is not `kicad_major_version` (9) |
| headless probe | second probe | `kicad-cli --version` + `import pcbnew` under `/usr/bin/python3` — installing is not proof |

Notes:

- The distro `kicad` package needs no display server for any of this; `kicad-cli`
  and `pcbnew` work headless. Nothing here installs or touches X/Wayland.
- No floating upstream archives, no `curl | tar` installs: the package comes
  from the distribution with its own signing chain.
- On Ubuntu 26.04 (node-a, measured 2026-10-09) the package set is
  `kicad 9.0.8+dfsg-1` + `kicad-demos`, `kicad-{symbols,footprints,packages3d}`
  via recommends; `pcbnew` imports under `/usr/bin/python3` = 3.14.
- The version assert uses `ansible_os_family is defined` as its guard so the
  role also runs under the D-143 mini-playbook check (`gather_facts: false`).

## Deploy

```bash
scripts/deploy.sh playbook-kicad-headless.yml            # both hosts
scripts/deploy.sh playbook-kicad-headless.yml --limit node-a
```

Deliberately NOT wired into `playbook-governance.yml` (that play also runs
`29-live-router`, whose converge restarts `zai-proxy`): a toolchain converge
must carry no service-restart blast radius.

## Prove it

```bash
kicad-cli --version          # 9.0.8
/usr/bin/python3 -c 'import pcbnew; print(pcbnew.GetBuildVersion())'
kicad-cli pcb drc --output /tmp/drc.txt board.kicad_pcb   # end-to-end
```
