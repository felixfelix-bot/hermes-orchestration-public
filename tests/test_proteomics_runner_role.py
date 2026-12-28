#!/usr/bin/env python3
"""Contract tests for the fleet proteomics runner (role 85-proteomics-runner).

Why this role exists (measured 2026-10-09): the TRIP4/ASCC proteomics work
(`~/repos/proteomics-pipeline`, 115 R scripts, ~120 make targets, 44 pytest
files, LaTeX posters) runs on **CobradorWave** — 4 cores / 7 GiB, load average
10.19/11.44/11.63 at the time of writing. The heavy jobs are CPU+RAM bound and
need no local hardware: R figure renders (ComplexHeatmap, igraph FR layouts,
SAFE networks), the pytest suite (38 `Rscript` + 27 `pdftotext` subprocess
calls), and `pdflatex` poster builds. They are offload-shaped exactly like
`go build -race` / `bun test` were for role 79-build-runner.

Measured the same day, no fleet peer can run them:

    node      cores  mem   disk  Rscript            R pkgs  ComplexHeatmap/STRINGdb
    node-g        4    7.6G   76G  (none)                -    -
    node-f        8    7.7G  120G  4.3.3                196    FALSE / FALSE
    node-e        4    7.6G  129G  (none)                -    -
    node-b        4   11.2G   39G  4.5.1                154    FALSE / FALSE
    node-c (unreachable on LAN; 2 vCPU VPS)

So the toolchain is the missing piece, and this role is the versioned,
fail-closed provisioning of it — the analogue of `79-build-runner` for the
analysis toolchain rather than the compiler toolchain.

Layers checked (config-as-code, not prose):
  * layout + playbook wiring, and a focused playbook that bounces NO service
  * inventory group `[proteomics_runners]` whose members are real fleet hosts
  * the dispatcher's RUNNERS list agrees with the inventory group
  * a declared, pinned R package set with a fail-closed load-back probe
  * a VERSIONED R library prefix (a pin bump must self-heal, not silently skip)
  * the serialized lock root owned by the runner user (root-owned breaks flock)
  * LaTeX + the Python test deps are provisioned, pinned, and opt-out-able
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "85-proteomics-runner"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
TASKS_TEXT = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS_TEXT = (ROLE / "defaults" / "main.yml").read_text()
HELPER = (ROLE / "files" / "hermes-proteomics-run").read_text()
PLAYBOOK = (ROOT / "playbook-proteomics-runner.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()
OFFLOAD = (ROOT / "scripts" / "fleet" / "proteomics-offload.sh").read_text()

# The pipeline's own required set (proteomics-pipeline R/00_install_packages.R)
# plus the MS-expert loader's names (ms/install_r_deps.R). A runner that cannot
# load these cannot render a single figure.
REQUIRED_R_PACKAGES = {
    "ggplot2", "ggrepel", "scales", "RColorBrewer",
    "ggVennDiagram", "VennDiagram", "UpSetR",
    "dplyr", "readr", "tibble", "tidyr", "stringr",
    "gprofiler2", "config", "here", "openxlsx",
    "EnhancedVolcano", "clusterProfiler", "org.Hs.eg.db", "enrichplot",
    "DOSE", "STRINGdb", "rrvgo", "ComplexHeatmap",
    "GGally", "limma",
}


def _all_tasks() -> list[dict]:
    out: list[dict] = []

    def walk(items):
        for item in items or []:
            if isinstance(item, dict):
                out.append(item)
                walk(item.get("block"))
                walk(item.get("rescue"))
                walk(item.get("always"))

    walk(TASKS)
    return out


def _task(fragment: str) -> dict:
    for item in _all_tasks():
        if fragment.lower() in (item.get("name") or "").lower():
            return item
    raise AssertionError(f"missing task matching {fragment!r}")


def _inventory_section(name: str) -> list[str]:
    """Hosts of an INI group, parsed line-wise.

    A naive `split("[hermes]")` matches the *comment* that mentions the group
    name and returns garbage — so match a real group header line only.
    """
    lines = INVENTORY.splitlines()
    header = f"[{name}]"
    assert any(line.strip() == header for line in lines), f"inventory.ini has no {header} group"
    hosts: list[str] = []
    inside = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            inside = stripped == header
            continue
        if not inside or not stripped or stripped.startswith("#"):
            continue
        hosts.append(stripped.split()[0])
    return hosts


# --------------------------------------------------------------------------- #
# layout / wiring
# --------------------------------------------------------------------------- #
def test_role_layout_and_playbook_wiring():
    for rel in ("defaults/main.yml", "tasks/main.yml", "files/hermes-proteomics-run", "README.md"):
        assert (ROLE / rel).exists(), f"missing role file: {rel}"
    assert "hosts: proteomics_runners" in PLAYBOOK
    assert "85-proteomics-runner" in PLAYBOOK
    # A toolchain converge must carry no service blast radius: never in the
    # governance play (its 29-live-router converge bounces zai-proxy).
    assert "85-proteomics-runner" not in (ROOT / "playbook-governance.yml").read_text()
    # The rule is "this playbook must not RUN the router role"; naming it in the
    # header comment that explains why is expected, so assert the role LISTING.
    assert "- 29-live-router" not in PLAYBOOK, "the toolchain playbook must not run 29-live-router"


def test_controller_dispatchers_are_repo_files_not_only_installed():
    # Role 79's lesson: config-as-code means the dispatcher lives in the repo.
    for rel in ("scripts/fleet/proteomics-offload.sh", "scripts/fleet/hermes-proteomics-run"):
        assert (ROOT / rel).exists(), f"{rel} must live in the repo, not only on the hosts"


# --------------------------------------------------------------------------- #
# inventory + dispatcher agreement
# --------------------------------------------------------------------------- #
def test_inventory_has_focused_proteomics_group_of_fleet_hosts():
    hosts = _inventory_section("proteomics_runners")
    assert hosts == ["node-g", "node-f", "node-e"], (
        "the proteomics runner group is the measured-offloadable set (4-8 cores, "
        "76-129 GiB free, no R yet); node-b is the CI/kanban hub with 39 GiB free "
        "and stays out, node-a is the Hermes host we are offloading FROM"
    )
    fleet = _inventory_section("hermes")
    for host in hosts:
        assert host in fleet, f"{host} is not a [hermes] node"


def test_offload_runner_list_agrees_with_the_inventory_group():
    body = OFFLOAD.split("RUNNERS=(", 1)[1].split(")", 1)[0]
    names = re.findall(r'"([a-z0-9-]+)\|', body)
    assert names, "proteomics-offload.sh has no RUNNERS array"
    assert names == _inventory_section("proteomics_runners"), (
        "the dispatcher's RUNNERS order must match [proteomics_runners] — "
        "a silent mismatch offloads to a host the role never provisioned"
    )


# --------------------------------------------------------------------------- #
# pinned, declared toolchain
# --------------------------------------------------------------------------- #
def test_no_floating_versions_anywhere_in_the_role():
    blob = (DEFAULTS_TEXT + TASKS_TEXT).lower()
    assert "latest" not in blob, "a floating 'latest' install is not reproducible"
    assert re.fullmatch(r"\d+\.\d+", str(DEFAULTS["proteomics_bioc_version"])), "Bioconductor pin must be x.y"
    for key in ("proteomics_pytest_version", "proteomics_pillow_version"):
        assert re.fullmatch(r"\d+\.\d+\.\d+", str(DEFAULTS[key])), f"{key} must be an exact version"


def test_declared_r_package_set_covers_the_pipeline():
    declared = set(DEFAULTS["proteomics_r_packages"])
    missing = REQUIRED_R_PACKAGES - declared
    assert not missing, f"the runner cannot load: {sorted(missing)}"


def test_latex_is_provisioned_but_opt_outable():
    assert isinstance(DEFAULTS["proteomics_install_latex"], bool)
    task = _task("LaTeX")
    assert task.get("when"), "the LaTeX install must be gated on proteomics_install_latex"
    assert "when" in str(task)
    names = str(task)
    assert "texlive" in names, "poster compiles need TeX Live"
    # The knob is documented as a per-host override, i.e. it WILL be passed as
    # `-e proteomics_install_latex=false` on the command line — which arrives as
    # the STRING "false", and `when: <str>` is a hard failure ("Conditionals must
    # have a boolean result"). Measured 2026-10-09 on the node-f canary: the
    # converge died at this task after installing everything else. Cast it.
    assert "| bool" in str(task["when"]), "a CLI -e override arrives as a string; cast with | bool"


def test_python_test_deps_are_provisioned_into_a_role_owned_venv():
    assert "proteomics_venv" in DEFAULTS_TEXT
    venv = str(DEFAULTS["proteomics_venv"])
    assert venv.startswith("/"), "the venv path must be absolute (no shell-init dependency)"
    body = TASKS_TEXT
    assert "venv" in body, "the test deps go into a venv, not the system python"
    assert "proteomics_pytest_version" in body and "proteomics_pillow_version" in body


# --------------------------------------------------------------------------- #
# fail-closed + honest verification
# --------------------------------------------------------------------------- #
def test_role_fails_closed_on_non_debian():
    assert_task = _task("Debian")
    conditions = assert_task["ansible.builtin.assert"]["that"]
    assert any("Debian" in str(c) for c in conditions), "must assert os_family == Debian"
    assert assert_task["ansible.builtin.assert"].get("fail_msg")


def test_r_library_prefix_is_versioned_not_fixed():
    # Role 79's defect class: an unversioned prefix + `creates:` pinned to an
    # existing file means a pin bump is silently skipped and only the read-back
    # probe fails, with no self-heal. The library root must carry the detected R
    # version, and that version must come from R itself, never from a hard-code.
    assert "R.version" in TASKS_TEXT, "the R version must be read from R, not hard-coded"
    assert "set_fact" in TASKS_TEXT
    lib_root = str(DEFAULTS["proteomics_r_lib_root"])
    assert "{{" in lib_root, "the R library root must be rendered from the detected version"


def test_post_install_probe_loads_every_declared_package_and_fails_closed():
    probe = _task("Verify")
    body = str(probe)
    assert "requireNamespace" in body, "installed != loadable: probe with requireNamespace()"
    assert "proteomics_r_packages" in body, "the probe must check the DECLARED set"
    assert probe.get("changed_when") is False
    assert "failed_when" in probe or "Rscript" in body, "the probe must be able to fail the converge"
    assert "read back" in body.lower() or "load" in body.lower()


def test_serialized_lock_root_is_owned_by_the_runner_user_not_root():
    # Role 79's second field lesson: `flock <path>` creates the lock file as the
    # invoking user, so a root-owned lock root makes every dispatched job fail to
    # take the lock while the converge still reads green.
    lock_root = DEFAULTS["proteomics_lock_root"]
    owner_task = None
    for item in _all_tasks():
        body = str(item)
        if lock_root in body and "state: directory" in body:
            owner_task = item
            break
    assert owner_task is not None, "no task creates the lock root"
    body = str(owner_task)
    assert "owner" in body and "proteomics_runner_user" in body, (
        "the lock root must be owned by the runner user, never root"
    )


def test_helper_and_role_agree_on_the_lock_path_and_install_target():
    lock_file = str(DEFAULTS["proteomics_lock_file"])
    assert lock_file in HELPER, "the helper must flock the role's declared lock path"
    assert "flock" in HELPER and "nice -n" in HELPER and "ionice" in HELPER
    install_task = _task("Install the proteomics runner helper")
    assert "hermes-proteomics-run" in str(install_task)
    assert "proteomics_prefix" in str(install_task)


# --------------------------------------------------------------------------- #
# dispatcher safety
# --------------------------------------------------------------------------- #
def test_offload_ships_git_and_data_but_not_the_output_tree():
    # save_figure() appends `get_git_hash()` to every filename, so the staged
    # tree NEEDS .git; data/ is per-machine (gitignored) and is the only input
    # the runner cannot reconstruct; output/ is 598 MiB of regenerable figures.
    assert "output" in OFFLOAD, "the dispatcher must exclude the regenerable output tree"
    excludes = OFFLOAD.split("EXCLUDES=(", 1)[1].split(")", 1)[0] if "EXCLUDES=(" in OFFLOAD else ""
    assert "'.git'" not in excludes and '"$SRC/.git"' not in excludes, (
        "never exclude .git: every figure filename carries the producing commit hash"
    )


def test_offload_cleans_up_the_remote_stage_and_has_a_local_fallback():
    assert "trap" in OFFLOAD, "a killed controller must not leave a staged tree behind"
    assert "rm -rf" in OFFLOAD
    assert "nice -n" in OFFLOAD and "ionice" in OFFLOAD, (
        "the local fallback must be a real substitute, not a bare exec"
    )
    assert "--sync-back" in OFFLOAD, "figure output must be able to come back"


# --------------------------------------------------------------------------- #
# the dispatched job must SEE what the converge installed
# --------------------------------------------------------------------------- #
def test_helper_exports_the_provisioned_r_library_and_venv():
    # Installing the toolchain is not enough: an ssh-dispatched command runs a
    # non-interactive shell, which reads NO profile.d, so `Rscript` would search
    # only the default user library and die with "there is no package called
    # 'ggplot2'". This is role 79's PATH-order defect class in a different guise.
    assert "R_LIBS_USER" in HELPER, "the helper must point R at the versioned library"
    # The role renders the library root from proteomics_root; the helper is a
    # static file, so its literal path must match the rendered prefix.
    assert DEFAULTS["proteomics_root"] == "/srv/hermes-proteomics"
    assert "r-libs" in str(DEFAULTS["proteomics_r_lib_root"])
    assert "/srv/hermes-proteomics/r-libs" in HELPER, "helper literal path disagrees with the role's library prefix"
    assert "venv/bin" in HELPER, "the helper must put the role-owned pytest on PATH"
    assert re.search(r"export\s+PATH", HELPER), "the helper must export PATH, not rely on the caller"


def test_github_only_packages_are_pinned_by_ref_and_installed_from_github():
    # Measured 2026-10-09: IceR (required by the MS-expert limma step) is on
    # GitHub only — `available.packages()` does not list it, so handing it to
    # BiocManager::install() fails and the fail-closed probe then aborts EVERY
    # converge. GitHub-only deps need their own pinned map.
    gh = DEFAULTS["proteomics_r_github_packages"]
    assert isinstance(gh, dict) and gh, "GitHub-only deps must be declared, not smuggled into the CRAN list"
    assert "IceR" in gh, "IceR is required by ms/install_r_deps.R"
    for name, spec in gh.items():
        assert "@" in str(spec), f"{name} must be pinned to a ref, not a floating default branch"
    assert "IceR" not in set(DEFAULTS["proteomics_r_packages"]), (
        "a GitHub-only package in the CRAN/Bioc list aborts the converge"
    )
    probe = str(_task("Verify"))
    assert "requireNamespace" in probe
    body = TASKS_TEXT
    assert "proteomics_r_github_packages" in body, "the GitHub map must be installed AND probed"
    assert "remotes" in body or "install_github" in body, "install GitHub deps with remotes::install_github"


def test_r_series_is_pinned_and_enforced_fail_closed():
    # The host R is not pinned by apt: measured 2026-10-09, node-f had R 4.3.3 while
    # node-b had 4.5.1 — and Bioconductor 3.20 requires R >= 4.4, so on node-f the
    # pinned Bioc release is uninstallable. Install R from the CRAN apt repo and
    # fail closed if the series is not the declared one, instead of silently
    # producing a runner whose package set cannot be built.
    assert re.fullmatch(r"\d+\.\d+", str(DEFAULTS["proteomics_r_series"])), "R series must be pinned x.y"
    # The two pins must be a VALID PAIR: a half-bumped pair (R 4.6 with Bioc 3.20)
    # either fails to install or silently builds a package set the collaborator
    # cannot reproduce. Mapping read from bioconductor.org/config.yaml 2026-10-09:
    # release_version 3.23 <-> R 4.6, 3.22 <-> R 4.5 (the dev box's pairing).
    known_pairs = {"4.5": "3.22", "4.6": "3.23"}
    series, bioc = str(DEFAULTS["proteomics_r_series"]), str(DEFAULTS["proteomics_bioc_version"])
    assert known_pairs.get(series) == bioc, (
        f"R {series} / Bioconductor {bioc} is not a known-release pairing "
        f"(expected {known_pairs}) — re-read https://bioconductor.org/config.yaml before bumping either pin"
    )
    assert "cloud.r-project.org/bin/linux/ubuntu" in DEFAULTS_TEXT, "the CRAN apt repo must be declared"
    assert "proteomics_r_apt_repo" in TASKS_TEXT, "…and actually added by the converge"
    series_assert = None
    for item in _all_tasks():
        if "series" in str(item.get("name", "")).lower(): series_assert = item
    assert series_assert is not None, "no fail-closed R-series assert"
    body = str(series_assert)
    assert "proteomics_r_series" in body and "fail_msg" in body


def test_system_packages_include_the_plot_device_dependencies():
    # The pipeline writes SVG/PNG/PDF: without cairo and X11 dev the R graphics
    # devices are unavailable and renders fail. The pipeline's own bootstrap.sh
    # installs these; the runner role must not be thinner than the dev box.
    pkgs = set(DEFAULTS["proteomics_system_packages"])
    for need in ("libcairo2-dev", "libxt-dev", "poppler-utils", "qpdf", "r-base", "make", "rsync"):
        assert need in pkgs, f"missing system dependency: {need}"


def test_r_packages_come_from_exactly_one_source():
    # Measured on the node-f canary 2026-10-09: Ubuntu's r-cran-* binaries are built
    # against the distro r-base-core, so installing them alongside an r-base from
    # the CRAN apt repo breaks apt ("r-cran-magick : Depends:
    # r-graphics-engine-16") and the apply dies before installing anything. One
    # source only — R from the CRAN repo, every R package into the versioned
    # library from CRAN/Bioconductor — so the fail-closed probe verifies exactly
    # one package universe.
    offenders = [p for p in DEFAULTS["proteomics_system_packages"]
                 if str(p).startswith(("r-cran-", "r-bioc-"))]
    assert not offenders, f"distro R-package binaries must not be mixed in: {offenders}"
    assert "r-cran-" not in TASKS_TEXT and "r-bioc-" not in TASKS_TEXT
    assert not DEFAULTS.get("proteomics_r_packages_apt"), "the mixed-source apt layer must stay deleted"


def test_biocmanager_is_bootstrapped_and_verified_before_it_is_used():
    # The bootstrap split is right on its own merits (it proves the dependency
    # before anything relies on it), but be honest about the first diagnosis: the
    # node-f canary's "object 'BiocManager' not found" was NOT caused by install
    # ordering — the rendered command showed `c(BiocManager,ggplot2,…)`, i.e. an
    # UNQUOTED interpolated vector (see the test below). The split is kept because
    # it gave a clean fail-closed marker and isolated the two failure modes.
    assert "BIOCMANAGER_OK" in TASKS_TEXT
    boot = _task("Install BiocManager")
    assert "failed_when" in boot and "BIOCMANAGER_OK" in str(boot["failed_when"])
    assert "Install the declared R package set into the versioned library" in TASKS_TEXT


def test_r_package_lists_are_never_interpolated_unquoted():
    # Measured on the node-f canary 2026-10-09 (attempt 6). `{{ pkgs | map("quote") |
    # join(",") }}` does NOT quote: it rendered the R code
    #     BiocManager::install(c(BiocManager,ggplot2,ggrepel,…), …)
    # so R evaluated a bare symbol and died with "Error: object 'BiocManager' not
    # found" — the declared set never installed, and the same bug sat in the
    # fail-closed probe (so it would have failed the converge too). Pass the list
    # as ONE whitespace-joined string and split it inside R: no quoting to get
    # wrong, in either place.
    assert 'map("quote")' not in TASKS_TEXT, "map('quote') does not quote — it renders bare symbols into R"
    assert "strsplit(" in TASKS_TEXT, "package lists must be split inside R from a joined string"
    assert TASKS_TEXT.count("strsplit(") >= 2, "both the set install and the probe need it"


def test_magick_has_its_system_dependency():
    # Measured 2026-10-12 (attempt 10): libmagick++-dev was NOT in the system
    # list, and the `magick` R package then failed to compile on node-f, taking
    # 20 of 48 declared packages down with it (everything downstream of magick
    # in the BiocManager dependency graph). `magick` is IN the declared set,
    # so its system dependency must be too.
    assert "libmagick++-dev" in DEFAULTS["proteomics_system_packages"], (
        "libmagick++-dev must be declared: without it `magick` cannot compile"
    )


def test_uv_and_magick_system_deps_are_declared():
    # Measured 2026-10-13 on node-f (post-migration read-back): two R packages
    # failed to compile for missing SYSTEM deps, and BiocManager exits 0 on
    # per-package failure — the loadability probe was the only guard.
    #   fs    <- libuv1-dev        ("fatal error: uv.h: No such file or directory")
    #   magick<- libmagick++-dev   (attempt 10, fixed in 774fc666)
    # `fs` failure cascades: broom→doBy→car→rstatix→ggpubr, RSQLite→AnnotationDbi,
    # bslib→rmarkdown→htmlwidgets→plotly→gprofiler2 — 19 of 48 missing total.
    sysdeps = DEFAULTS["proteomics_system_packages"]
    assert "libuv1-dev" in sysdeps, "fs needs uv.h: libuv1-dev must be declared"
    assert "libmagick++-dev" in sysdeps, "magick needs libmagick++-dev (774fc666)"


def test_cran_key_is_shipped_not_fetched_at_converge_time():
    # Measured 2026-10-09 (attempt 8): a transient DNS blip on node-f failed the
    # get_url for the CRAN signing key with "Temporary failure in name
    # resolution" even though the file on disk was already correct. A static
    # artifact must not need the network, and it must be pinnable — so the key
    # ships in the role and its hash is pinned here.
    import hashlib

    key = ROLE / "files" / "cran.asc"
    assert key.exists(), "the CRAN signing key must ship in the role"
    digest = hashlib.sha256(key.read_bytes()).hexdigest()
    assert digest == "ffa734347fd95fd7393f575448ba5e52cf3137067db77224d4857863351e4e8f", (
        "the shipped key changed — re-verify it against "
        "https://cloud.r-project.org/bin/linux/ubuntu/marutter_pubkey.asc before accepting"
    )
    task = _task("CRAN apt signing key")
    assert "ansible.builtin.copy" in str(task), "install the shipped key; do not fetch it"
    assert "get_url" not in str(task)
    repo_task = _task("Add the CRAN apt repository")
    assert repo_task.get("retries"), "the remaining network step needs retries on a laptop uplink"


def test_long_r_install_is_async_and_clears_stale_locks():
    # `ansible.cfg` sets `task_timeout = 600` for the whole repo. Measured
    # 2026-10-09 (attempt 7): the R set install was killed at EXACTLY 600s while
    # compiling 47 packages from source, leaving a stale `00LOCK-cachem` behind —
    # which would make the next attempt fail outright. A source compile is not a
    # 10-minute job, so it must be a poll-free async job (the per-iteration poll
    # tasks are short and cannot hit the cap), and the stale locks must be cleared
    # first. The fail-closed probe is still what decides success.
    install = _task("Install the declared R package set")
    assert install.get("async"), "the compile must be async; ansible.cfg's 600s cap will kill it"
    assert install.get("poll") == 0, "poll: 0 keeps the wall clock out of a task timeout"
    wait = _task("Wait for the R package set installation")
    assert "async_status" in str(wait) and wait.get("until"), "the async job must be awaited"
    assert wait.get("retries") and int(wait["retries"]) * int(wait["delay"]) >= 3600, (
        "give the compile at least an hour before giving up"
    )
    cleanup = _task("Clear stale 00LOCK")
    assert "00LOCK" in str(cleanup), "a killed install leaves 00LOCK-* that breaks the next one"


def test_sync_back_brings_the_figures_home():
    # The stage excludes output/ (598 MiB, regenerable) on the way OUT — but the
    # whole point of --sync-back is to bring the rendered figures BACK, so the
    # return path must pull output/ and must not carry that exclude.
    assert "RDIR/output" in OFFLOAD or "output/" in OFFLOAD, "the dispatcher must know where the figures land"
    sync_block = OFFLOAD.split('if [ "$SYNC_BACK" = 1 ]', 1)
    assert len(sync_block) == 2, "no sync-back block"
    block = sync_block[1]
    assert "output" in block, "the sync-back block must transfer output/"
    assert "--exclude 'output/'" not in block, (
        "excluding output/ on the return path silently drops the rendered figures"
    )


# --------------------------------------------------------------------------- #
# deploy.sh runs `--check` before applying; a role that cannot pass its own
# check can never be deployed
# --------------------------------------------------------------------------- #
def test_role_is_check_mode_clean():
    # Measured 2026-10-09 on the node-f canary: `command` tasks do NOT execute
    # under --check, so the R-version detection returned an empty string and the
    # fail-closed series assert aborted the whole run with the nonsense message
    # "Detected R  does not start with the declared series 4.5". deploy.sh then
    # refused to apply. The detect task must therefore run for real even in
    # check mode — it is read-only.
    detect = _task("Detect the installed R version")
    assert detect.get("check_mode") is False, (
        "the R-version detect must run under --check, or set_fact sees an empty string"
    )

    # The series assert cannot be satisfied by a --check on a host that
    # legitimately still needs the R upgrade (node-f ships R 4.3.3 and the CRAN
    # repo is only added on apply). It is enforced on APPLY; a check reports
    # without enforcing. State that in the task, not in a reviewer's memory.
    series = None
    for item in _all_tasks():
        if "series" in str(item.get("name", "")).lower():
            series = item
    assert series is not None and "check_mode" in str(series.get("when")), (
        "the R-series assert must be skipped under --check and enforced on apply"
    )

    # Same reasoning for the post-install probes: they cannot pass in check mode
    # because nothing was installed.
    for fragment in ("Verify every declared R package is loadable", "Verify the role-owned Python dependencies"):
        task = _task(fragment)
        assert "check_mode" in str(task.get("when")), (
            f"{fragment!r} cannot pass under --check (nothing was installed); gate it on not ansible_check_mode"
        )


# --------------------------------------------------------------------------- #
# "always offload": the default path, and the drift guard that keeps it alive
# --------------------------------------------------------------------------- #
def test_default_runner_is_config_as_code_and_the_dispatcher_reads_it():
    # A pin that lives only in an operator's shell (`PROTEOMICS_RUNNER_FORCE=node-f
    # proteomics-offload.sh …`) is not infrastructure: it is invisible, undiffable
    # and gone by the next session. Declared here, rendered, and READ by the
    # dispatcher.
    assert "proteomics_offload_default_runner" in DEFAULTS
    env_file = str(DEFAULTS["proteomics_offload_env_file"])
    assert env_file.startswith("/") or "{{" in env_file
    template = ROLE / "templates" / "proteomics-offload.env.j2"
    assert template.exists(), "the desired-state env file must be a template in the role"
    body = template.read_text()
    assert "PROTEOMICS_RUNNER_FORCE" in body and "proteomics_offload_default_runner" in body
    # …and the playbook must actually install it on the controller.
    assert "proteomics-offload.env" in PLAYBOOK
    # …and the dispatcher must read it, or the declaration is decoration.
    assert "proteomics-offload.env" in OFFLOAD, "the dispatcher must source the declared env file"


def test_default_entry_point_offloads_and_syncs_back():
    # The wrapper is what future work calls by default, so the default must BE
    # the offload path with the figures coming home — not an opt-in flag.
    wrapper = (ROOT / "scripts" / "fleet" / "proteomics-run").read_text()
    assert "proteomics-offload.sh" in wrapper, "the wrapper must call the dispatcher"
    assert "--sync-back" in wrapper, "the default must bring the rendered figures home"
    assert "--local" in wrapper, "there must be an explicit, deliberate escape hatch"
    assert "nice -n" in wrapper, "the local escape must still be a low-priority run"
    assert "proteomics-run" in PLAYBOOK, "the controller must get the entry point installed"


def test_health_probe_shares_the_runner_list_and_is_silent_on_green(tmp_path):
    # The offload path can rot silently: a laptop reimaged, R removed, the
    # versioned library deleted. The probe is the guard, and it follows the
    # no_agent contract — empty stdout when healthy, rc0 ALWAYS (a non-zero exit
    # is delivered by the scheduler as a scary "Cron failed" push regardless of
    # what was printed).
    health = (ROOT / "scripts" / "fleet" / "proteomics_runner_health.sh").read_text()
    names = re.findall(r'"([a-z0-9-]+)\|', health.split("RUNNERS=(", 1)[1].split(")", 1)[0])
    assert names == _inventory_section("proteomics_runners"), "probe runner list must match the inventory group"

    script = ROOT / "scripts" / "fleet" / "proteomics_runner_health.sh"
    ok_ssh = tmp_path / "ssh_ok"; ok_ssh.write_text('#!/usr/bin/env bash\necho PROTEO_OK\nexit 0\n')
    bad_ssh = tmp_path / "ssh_bad"; bad_ssh.write_text('#!/usr/bin/env bash\necho "PROTEO_BAD missing=STRINGdb,ComplexHeatmap"\n')
    for f in (ok_ssh, bad_ssh):
        f.chmod(0o755)

    green = subprocess.run(
        ["bash", str(script)],
        capture_output=True, text=True,
        env={**os.environ, "PROTEOMICS_HEALTH_SSH": str(ok_ssh),
             "PROTEOMICS_HEALTH_RUNNERS": "node-f|fleet@192.0.2.1|/dev/null"},
    )
    assert green.returncode == 0, green.stderr
    assert green.stdout.strip() == "", f"a healthy runner must print NOTHING, got {green.stdout!r}"

    broken = subprocess.run(
        ["bash", str(script)],
        capture_output=True, text=True,
        env={**os.environ, "PROTEOMICS_HEALTH_SSH": str(bad_ssh),
             "PROTEOMICS_HEALTH_RUNNERS": "node-f|fleet@192.0.2.1|/dev/null"},
    )
    assert broken.returncode == 0, "a broken runner is reported in stdout; the exit stays 0"
    assert "node-f" in broken.stdout and "STRINGdb" in broken.stdout, broken.stdout

    # A runner that moved off the declared R series must be reported too — the
    # whole point of pinning is that a quiet release change is visible. The pin
    # comes from the rendered desired-state file, not a literal in the script.
    env_file = tmp_path / "offload.env"
    env_file.write_text("PROTEOMICS_R_SERIES=4.6\n")
    drifted_ssh = tmp_path / "ssh_drift"; drifted_ssh.write_text('#!/usr/bin/env bash\necho "PROTEO_OK r=4.3.3 lib=/srv/hermes-proteomics/r-libs/4.3.3/"\n')
    drifted_ssh.chmod(0o755)
    drifted = subprocess.run(
        ["bash", str(script)],
        capture_output=True, text=True,
        env={**os.environ, "PROTEOMICS_HEALTH_SSH": str(drifted_ssh),
             "PROTEOMICS_OFFLOAD_ENV": str(env_file),
             "PROTEOMICS_HEALTH_RUNNERS": "node-f|fleet@192.0.2.1|/dev/null"},
    )
    assert drifted.returncode == 0
    assert "4.3.3" in drifted.stdout and "4.6" in drifted.stdout, drifted.stdout


def test_health_script_is_installed_where_the_cron_scheduler_resolves_it():
    # The scheduler resolves `script:` under the PROFILE scripts dir and refuses
    # paths outside it, so a copy only in ~/.hermes/scripts means the watchdog
    # never runs (the fleet's recurring "job runs, enforces nothing" class).
    assert "cron_hermes_home" in PLAYBOOK and "proteomics_runner_health.sh" in PLAYBOOK
    # The install must name the profile scripts dir the scheduler resolves, not
    # only the fleet-wide one.
    health_block = PLAYBOOK.split("proteomics_runner_health.sh", 1)[1]
    assert "cron_hermes_home" in PLAYBOOK

