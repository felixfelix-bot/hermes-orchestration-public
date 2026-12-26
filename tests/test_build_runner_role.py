#!/usr/bin/env python3
"""Contract tests for roles/79-build-runner + the controller-side build-offload dispatcher.

Why this role exists (measured 2026-09-30): `scripts/fleet/build-offload.sh` sends a
build tree to a dedicated runner so a `go build -race` / `bun test` never competes
with the gateway and the workers on the Hermes host (PLAN-load-and-dispatch-2026-09-30,
"move builds off-box"). The runners had Go but **no bun/node**, so every TS/Node repo
(coco, plebeian, net4sats, hermes-orchestration) still built on the loaded box.

By 2026-09-30 22:26 bun 1.4.2 + node were live on both runners — hand-installed. That is
drift: nothing in this repo provisioned them, the two nodes disagreed (node 20.x on
node-c vs 18.x on node-g), and neither `hermes-build-run` nor `build-offload.sh` was in
the repo at all. These tests pin the reproducible replacement.

Layers checked (config-as-code, not prose):
  * layout + pinned versions (no "latest", no floating tag)
  * per-arch checksums with a fail-closed assert for an unsupported arch
  * inventory group `[build_runners]` and a focused playbook that does NOT bounce services
  * the runner list inside build-offload.sh agrees with the inventory group
  * a post-install verification step that reads the installed versions back
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "79-build-runner"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
RUNNER_HELPER = (ROLE / "files" / "hermes-build-run").read_text()
PLAYBOOK = (ROOT / "playbook-build-runner.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()
BUILD_OFFLOAD = (ROOT / "scripts" / "fleet" / "build-offload.sh").read_text()


def _all_tasks() -> list[dict]:
    out: list[dict] = []

    def walk(tasks):
        for task in tasks:
            if isinstance(task, dict):
                out.append(task)
                if "block" in task:
                    walk(task["block"])

    walk(TASKS)
    return out


def _task(fragment: str) -> dict:
    for task in _all_tasks():
        if fragment.lower() in (task.get("name") or "").lower():
            return task
    raise AssertionError(f"no task matching {fragment!r}")


def _module_body(task: dict) -> str:
    return str(task)


# --------------------------------------------------------------------------- #
# template evaluation — exercise the role's arch/URL logic, not its prose
# --------------------------------------------------------------------------- #
def _eval_expr(expr: str, ns: dict):
    """Evaluate ONE Jinja expression against the role's own namespace.

    Dependency-free by design: the role's templates are variable lookups and
    dict indexing, so `eval` over the defaults dict IS the role's logic. Jinja
    filters (`| default(...)`) are dropped; if the remainder still cannot be
    evaluated the raw `{{ ... }}` is returned, so an unresolved placeholder
    fails an assertion loudly instead of passing silently.
    """
    body = expr.split("|")[0].strip()
    try:
        return eval(body, {"__builtins__": {}}, ns)  # noqa: S307 - test-local
    except Exception:
        return "{{ " + expr.strip() + " }}"


def _render(text: str, ns: dict) -> str:
    return re.sub(r"\{\{(.*?)\}\}", lambda m: str(_eval_expr(m.group(1), ns)), text, flags=re.S)


def _role_namespace(arch: str) -> dict:
    """The defaults + the set_fact variables the role resolves for one arch.

    The facts come from the role's own `set_fact` task, so this evaluates the
    real arch map rather than re-implementing it in the test.
    """
    ns = dict(DEFAULTS)
    ns["ansible_facts"] = {"architecture": arch}
    facts = _task("Gather the pinned download facts")["ansible.builtin.set_fact"]
    for name, value in facts.items():
        match = re.search(r"\{\{(.*)\}\}", value, re.S)
        ns[name] = _eval_expr(match.group(1), ns) if match else value
    # Resolve nested references (build_runner_node_root -> build_runner_lib ...).
    for _ in range(len(ns)):
        changed = False
        for key, value in list(ns.items()):
            if isinstance(value, str) and "{{" in value:
                rendered = _render(value, ns)
                if rendered != value:
                    ns[key] = rendered
                    changed = True
        if not changed:
            break
    return ns


def _rendered_url(arch: str, fragment: str) -> str:
    task = _task(fragment)
    return _render(task["ansible.builtin.get_url"]["url"], _role_namespace(arch))


# --------------------------------------------------------------------------- #
# layout
# --------------------------------------------------------------------------- #
def test_role_layout():
    for rel in ("defaults/main.yml", "tasks/main.yml", "files/hermes-build-run", "README.md"):
        assert (ROLE / rel).exists(), f"missing role file: {rel}"


def test_controller_script_is_in_the_repo():
    assert (ROOT / "scripts" / "fleet" / "build-offload.sh").exists()
    assert (ROOT / "scripts" / "fleet" / "hermes-build-run").exists(), (
        "hermes-build-run must live in the repo, not only in /usr/local/bin"
    )


# --------------------------------------------------------------------------- #
# pinned versions / fail-closed arches
# --------------------------------------------------------------------------- #
def test_versions_are_pinned_exactly():
    node = str(DEFAULTS["build_runner_node_version"])
    bun = str(DEFAULTS["build_runner_bun_version"])
    assert re.fullmatch(r"\d+\.\d+\.\d+", node), f"node version not pinned: {node}"
    assert re.fullmatch(r"\d+\.\d+\.\d+", bun), f"bun version not pinned: {bun}"
    blob = (ROLE / "tasks" / "main.yml").read_text()
    assert "latest" not in blob.lower(), "a floating 'latest' install is not reproducible"


def test_every_arch_has_both_checksums():
    node_shas = DEFAULTS["build_runner_node_sha256"]
    bun_shas = DEFAULTS["build_runner_bun_sha256"]
    assert set(node_shas) == set(bun_shas), "node/bun arch maps disagree"
    for arch, sha in {**node_shas, **bun_shas}.items():
        assert re.fullmatch(r"[0-9a-f]{64}", str(sha)), f"{arch}: checksum not a sha256"


def test_arch_maps_are_keyed_by_the_linux_fact():
    # Round-1 review finding F1 (t_76804557): the assert compares
    # ansible_facts['architecture'], which on Debian/Ubuntu is uname -m
    # (x86_64 / aarch64 — measured 2026-10-01), against the dict keys. Keys
    # amd64/arm64 meant the fail-closed assert aborted EVERY converge, so the
    # role was never applied and both runners kept hand-installed node 18/20.
    uname_keys = {"x86_64", "aarch64"}
    for map_name in (
        "build_runner_node_arch",
        "build_runner_bun_arch",
        "build_runner_node_sha256",
        "build_runner_bun_sha256",
    ):
        keys = set(DEFAULTS[map_name])
        assert keys <= uname_keys, (
            f"{map_name} must be keyed by uname -m values {sorted(uname_keys)}, got {sorted(keys)}"
        )
    assert set(DEFAULTS["build_runner_node_arch"]) == set(DEFAULTS["build_runner_node_sha256"])
    assert set(DEFAULTS["build_runner_bun_arch"]) == set(DEFAULTS["build_runner_bun_sha256"])
    # …and the assert must actually pass for a real fact. Evaluate its `that`
    # expressions against the role's own namespace: a map keyed by a value the
    # fact can never take makes the converge abort on the first task.
    assert_task = _task("unsupported architecture")["ansible.builtin.assert"]
    for arch in sorted(uname_keys):
        ns = _role_namespace(arch)
        for condition in assert_task["that"]:
            assert _eval_expr(condition, ns) is True, f"{arch}: assert fails on {condition!r}"


def test_download_urls_render_real_vendor_asset_names():
    # Vendor naming differs and NEITHER matches uname -m: nodejs.org ships
    # linux-x64 / linux-arm64 tarballs, oven-sh ships bun-linux-x64.zip /
    # bun-linux-aarch64.zip (verified against the release asset lists
    # 2026-10-01). A URL that embeds the raw fact requests bun-linux-x86_64.zip
    # → 404. Both URLs must render through the mapped arch — assert the exact
    # asset a real runner fetches, per architecture.
    node_v = DEFAULTS["build_runner_node_version"]
    bun_v = DEFAULTS["build_runner_bun_version"]
    expected = {
        "x86_64": {
            "node": f"https://nodejs.org/dist/v{node_v}/node-v{node_v}-linux-x64.tar.xz",
            "bun": f"https://github.com/oven-sh/bun/releases/download/bun-v{bun_v}/bun-linux-x64.zip",
        },
        "aarch64": {
            "node": f"https://nodejs.org/dist/v{node_v}/node-v{node_v}-linux-arm64.tar.xz",
            "bun": f"https://github.com/oven-sh/bun/releases/download/bun-v{bun_v}/bun-linux-aarch64.zip",
        },
    }
    for arch, want in expected.items():
        got_node = _rendered_url(arch, "Download the pinned Node.js archive")
        got_bun = _rendered_url(arch, "Download the pinned Bun archive")
        assert got_node == want["node"], f"{arch}: {got_node}"
        assert got_bun == want["bun"], f"{arch}: {got_bun}"
    # …the mapped values are the vendors' real asset vocabulary:
    assert DEFAULTS["build_runner_node_arch"]["x86_64"] == "x64"
    assert DEFAULTS["build_runner_node_arch"]["aarch64"] == "arm64"
    assert DEFAULTS["build_runner_bun_arch"]["x86_64"] == "x64"
    assert DEFAULTS["build_runner_bun_arch"]["aarch64"] == "aarch64"
    # The unpack/link paths must use the same mapping (they embed the zip's
    # internal directory name bun-<os>-<bun arch>/).
    tasks_text = (ROLE / "tasks" / "main.yml").read_text()
    assert "bun-{{ build_runner_os }}-{{ ansible_facts['architecture'] }}" not in tasks_text


def test_installed_prefixes_are_versioned_and_self_healing():
    # Round-1 finding B3: /usr/local/lib/{nodejs,bun} were unversioned while the
    # comment claimed otherwise, and `creates:` pinned to any existing tree — so a
    # pin bump was skipped, the symlink kept resolving the OLD tree, and only the
    # read-back probe failed (no self-heal). The prefix must carry the pinned
    # version and the symlink must be forced.
    for arch in ("x86_64", "aarch64"):
        ns = _role_namespace(arch)
        node_v, bun_v = ns["build_runner_node_version"], ns["build_runner_bun_version"]
        node_unpack = _task("Unpack Node.js")["ansible.builtin.unarchive"]
        assert _render(node_unpack["dest"], ns) == f"/usr/local/lib/nodejs-{node_v}"
        assert _render(node_unpack["creates"], ns) == f"/usr/local/lib/nodejs-{node_v}/bin/node"
        bun_unpack = _task("Unpack Bun")["ansible.builtin.unarchive"]
        assert _render(bun_unpack["dest"], ns) == f"/usr/local/lib/bun-{bun_v}"
        assert _render(bun_unpack["creates"], ns) == f"/usr/local/lib/bun-{bun_v}/bun"
    for fragment in ("Link the Node.js toolchain", "link it into the dispatcher prefix"):
        link = _task(fragment)["ansible.builtin.file"]
        assert link["state"] == "link" and link["force"] is True, fragment


def test_unpack_prerequisites_are_verified_fail_closed():
    # Measured 2026-10-01: node-g had no `unzip` (bun ships as .zip). The role must
    # not depend on host state: probe, install what is missing, and re-verify on
    # PATH so the converge fails instead of an unarchive blowing up mid-way.
    probe = _task("Probe for the unpack prerequisites")
    assert probe["changed_when"] is False and probe["failed_when"] is False
    install = _task("Install the unpack prerequisites")["ansible.builtin.package"]
    assert install["state"] == "present"
    for pkg in ("unzip", "xz-utils"):
        assert pkg in install["name"], pkg
    verify = _task("Verify the unpack prerequisites are on PATH")
    assert "unzip" in str(verify) and "changed_when" in verify


def test_abandoned_stage_reaper_is_installed_and_lock_safe():
    # A controller killed mid-dispatch leaves /srv/hermes-build/<label> behind
    # (node_modules included) until the disk probe drops the runner and dispatch
    # silently falls back onto the loaded host.
    assert (ROLE / "files" / "hermes-build-reap").exists()
    copy = _task("Install the abandoned-stage reaper")["ansible.builtin.copy"]
    assert copy["src"] == "hermes-build-reap"
    cron = _task("Reap abandoned build stages")["ansible.builtin.cron"]
    assert "hermes-build-reap" in cron["job"]
    body = (ROLE / "files" / "hermes-build-reap").read_text()
    assert "flock -n" in body, "the reaper must not delete while a build holds the lock"
    assert "rm -rf" in body


def test_build_root_writability_is_verified_as_the_runner_user():
    # The converge is root (become: true), so `test -w` as root only proves ROOT
    # writability; a root-owned build root breaks every serialized flock.
    task = _task("Verify the build root is writable")
    assert task["become_user"] == "{{ build_runner_user }}"
    assert task["changed_when"] is False


def test_docs_do_not_call_the_probe_a_freest_runner_selection():
    # The dispatcher is FIRST-FIT in RUNNERS order (the first runner that passes
    # the load/disk headroom probe), not a global freest-by-load choice. The docs
    # must not claim otherwise.
    doc = (ROOT / "docs" / "BUILD-RUNNERS.md").read_text().lower()
    assert "freest" not in doc


def test_unsupported_arch_fails_closed():
    task = _task("unsupported architecture")
    body = _module_body(task)
    assert "build_runner_node_sha256" in body and "build_runner_bun_sha256" in body
    assert "fail_msg" in body, "a fail-closed assert must explain itself"


def test_downloads_are_checksum_pinned_never_piped():
    for task in _all_tasks():
        blob = _module_body(task)
        if "get_url" not in blob and "unarchive" not in blob:
            continue
        assert "bun.sh/install" not in blob and "curl | " not in blob
    for task in _all_tasks():
        if "get_url" not in _module_body(task):
            continue
        assert "checksum" in _module_body(task), f"unpinned download: {task.get('name')}"


# --------------------------------------------------------------------------- #
# what the runner must actually provide (the build-offload contract)
# --------------------------------------------------------------------------- #
def test_runtime_is_installed_under_the_prefix_the_dispatcher_uses():
    # build-offload.sh puts /usr/local/bin on the runner PATH; the toolchain must
    # land there so the dispatcher needs no shell-init assumptions.
    assert DEFAULTS["build_runner_prefix"] == "/usr/local"
    blob = (ROLE / "tasks" / "main.yml").read_text()
    # node/npm/npx are linked by one looped task; bun + the helper by their own.
    linked = set(_task("Link the Node.js toolchain")["loop"])
    assert linked == {"node", "npm", "npx"}, linked
    assert "{{ build_runner_prefix }}/bin/bun" in blob, "bun not linked into the prefix"
    assert "{{ build_runner_prefix }}/bin/hermes-build-run" in blob, "helper not installed in the prefix"


def test_build_root_and_lock_match_the_helper():
    root = DEFAULTS["build_runner_root"]
    assert root == "/srv/hermes-build"
    assert f"{root}/.lock" in RUNNER_HELPER, "the helper must lock the declared root"
    assert "flock" in RUNNER_HELPER and "ionice" in RUNNER_HELPER and "nice" in RUNNER_HELPER
    tasks_text = (ROLE / "tasks" / "main.yml").read_text()
    assert "{{ build_runner_root }}/.lock" in tasks_text, "the role must create the lock at the declared root"
    assert "{{ build_runner_root }}" in tasks_text


def test_versions_are_read_back_after_install():
    # Honest gate: installing is not proof; the pinned version must be observable.
    task = _task("read the installed versions back")
    assert "changed_when" in task and task["changed_when"] is False
    body = _module_body(task)
    assert "node" in body and "bun" in body


# --------------------------------------------------------------------------- #
# inventory + playbook wiring
# --------------------------------------------------------------------------- #
def _inventory_group(name: str) -> list[str]:
    lines = INVENTORY.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == f"[{name}]")
    except StopIteration:
        raise AssertionError(f"inventory has no [{name}] group")
    hosts: list[str] = []
    for ln in lines[start + 1:]:
        if ln.startswith("[") or ln.strip().startswith("#"):
            break
        if ln.strip():
            hosts.append(ln.split()[0])
    return hosts


def test_build_runners_group_exists_and_matches_the_dispatcher():
    hosts = sorted(_inventory_group("build_runners"))
    assert hosts == ["node-c", "node-g"], hosts
    # The dispatcher ALSO carries the ephemeral build box (role 92). Both groups
    # must be reflected in build-offload.sh: a runner added to inventory but not
    # to the script (or vice versa) silently falls back to building on the loaded
    # box.
    assert sorted(_inventory_group("ephemeral_runners")) == ["inr2"]
    script_hosts = sorted(set(re.findall(r"^\s+\"(?:[\w-]+)\|[\w.]+@([\w.-]+)\|", BUILD_OFFLOAD, re.M)))
    assert script_hosts == ["192.0.2.2.25", "203.0.113.128.219", "inr2.cashu.exchange"], script_hosts


def test_group_members_are_real_hosts():
    for host in _inventory_group("build_runners"):
        assert re.search(rf"^{re.escape(host)} ", INVENTORY, re.M), f"{host} has no host vars"


def test_playbook_targets_the_group_and_bounces_nothing():
    assert "hosts: build_runners" in PLAYBOOK
    assert "79-build-runner" in PLAYBOOK
    for forbidden in ("restart", "systemctl", "reboot"):
        assert forbidden not in PLAYBOOK, f"a toolchain converge must not {forbidden}"


def test_playbook_installs_the_controller_dispatcher():
    assert "hosts: managers" in PLAYBOOK
    assert "scripts/fleet/build-offload.sh" in PLAYBOOK


def test_not_wired_into_governance_playbook():
    # playbook-governance.yml also runs 29-live-router, whose converge restarts
    # zai-proxy; a toolchain change must not carry that blast radius.
    assert "79-build-runner" not in (ROOT / "playbook-governance.yml").read_text()
