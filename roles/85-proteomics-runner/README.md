# 85-proteomics-runner

Pinned R/Bioconductor, pytest/Pillow, and optional LaTeX toolchain for the
measured offload runners. The TRIP4/ASCC pipeline on CobradorWave is 115 R
scripts, ~120 make targets, 44 pytest files, and LaTeX posters; on 2026-10-09
the 4-core/7-GiB host was at load average 10.19/11.44/11.63.

The role detects the installed R major/minor and installs to a versioned library
prefix, so changing the R pin cannot silently reuse an old library. Its final
Rscript probe checks every declared package with `requireNamespace`; installation
alone is not treated as proof. LaTeX is optional because TeX Live costs about
1.5-2 GiB. The lock root is runner-owned because dispatched jobs use `flock`.

Three things are pinned rather than inherited:

- **R itself** comes from the CRAN apt repository and the detected series is
  asserted against `proteomics_r_series`. Measured 2026-10-09 the hosts disagreed
  (`node-f` R 4.3.3, `node-b` R 4.5.1) and Bioconductor 3.20 needs R >= 4.4, so on
  `node-f`'s stock R the declared package set is uninstallable — the converge now
  fails loudly instead of producing a broken runner.
- **GitHub-only dependencies** live in `proteomics_r_github_packages`, each pinned
  to a tag. `IceR` supplies `LIMMA_analysis()` for the MS-expert step and is not
  on CRAN (`available.packages()` does not list it), so handing it to
  `BiocManager::install()` would abort every converge.
- **The dispatcher environment**: an ssh-dispatched command runs a non-interactive
  shell that sources no `profile.d`, so `hermes-proteomics-run` exports
  `R_LIBS_USER` (the versioned library) and puts the role venv on `PATH` itself.
  Without that the job cannot see the toolchain the converge just installed.

Deploy only with:

```bash
scripts/deploy.sh playbook-proteomics-runner.yml
scripts/deploy.sh playbook-proteomics-runner.yml --limit node-g
```

This playbook is deliberately separate from `playbook-governance.yml`, whose
29-live-router converge bounces zai-proxy. The controller-side dispatcher is
`scripts/fleet/proteomics-offload.sh`; its runner order must match
`[proteomics_runners]` in `inventory.ini`. It excludes only regenerable
`output/`, never `.git` or per-machine `data/`.
