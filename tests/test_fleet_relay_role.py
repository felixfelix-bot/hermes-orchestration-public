#!/usr/bin/env python3
"""Contract tests for roles/91-fleet-relay (P1, fleet nostr control plane).

The card's scope line "adopt jmcorgan/fips examples/sidecar-nostr-relay" was
resolved by the manager to **Option A** (2026-10-13): the relay rides the node's
EXISTING fleet FIPS mesh (role 03-fips-mesh) at the node's EXISTING npub. There
is NO second FIPS identity / sidecar netns — a parallel sidecar npub is in no
peer's roster and would break the card's own gate-6 verify plus P2/P3/P5, all of
which address the relay at `ws://<node-npub>.fips:80`.

These tests pin the invariants a future edit must not silently break:
  * strfry listens on loopback ONLY; nginx is the single mesh-facing edge,
  * that edge binds ONLY the node's fips0 address — never a wildcard,
  * the relay port is opened on the mesh interface only (fips firewall drop-in),
  * no secret ever reaches the repo (the nsec stays on the node),
  * the role stays idempotent (no `state: latest` / unconditional re-download),
  * the node's own fleet identity signs its outbox (kind 10002) + profile.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "91-fleet-relay"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS_YAML = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
TASKS_TEXT = (ROLE / "tasks" / "main.yml").read_text()
HANDLERS_TEXT = (ROLE / "handlers" / "main.yml").read_text()
STRFRY_CONF = (ROLE / "templates" / "strfry.conf.j2").read_text()
NGINX_CONF = (ROLE / "templates" / "nginx.conf.j2").read_text()
NFT = (ROLE / "templates" / "relay.nft.j2").read_text()
PLAYBOOK = (ROOT / "playbook-fleet-relay.yml").read_text()
README = (ROLE / "README.md").read_text()


def all_tasks():
    out = []

    def walk(items):
        for item in items or []:
            if isinstance(item, dict):
                out.append(item)
                walk(item.get("block"))
                walk(item.get("rescue"))
                walk(item.get("always"))

    walk(TASKS_YAML)
    return out


def task(fragment):
    for item in all_tasks():
        if fragment.lower() in (item.get("name") or "").lower():
            return item
    raise AssertionError(f"missing task {fragment!r}")


# --------------------------------------------------------------------------- #
# layout + wiring
# --------------------------------------------------------------------------- #
def test_role_layout():
    for rel in (
        "defaults/main.yml",
        "tasks/main.yml",
        "handlers/main.yml",
        "templates/strfry.conf.j2",
        "templates/strfry.service.j2",
        "templates/nginx.conf.j2",
        "templates/nginx-fips-wait.conf.j2",
        "templates/relay.nft.j2",
        "README.md",
    ):
        assert (ROLE / rel).exists(), f"missing role file: {rel}"


def test_playbook_is_focused_on_the_fleet_and_limits_to_one_node():
    assert "91-fleet-relay" in PLAYBOOK
    # P1 converges ONE node (--limit); P7 fans out. `hosts: hermes` is the whole
    # interchangeable class, gated by --limit.
    assert re.search(r"^\s*hosts:\s*hermes\s*$", PLAYBOOK, re.M)
    assert "playbook-governance.yml" not in PLAYBOOK
    assert "91-fleet-relay" not in (ROOT / "playbook-governance.yml").read_text()


def test_role_fails_closed_off_debian():
    # R1 review: the old form only checked the `that` list was non-empty — it
    # passed even though a `when:` guard made the assert SKIP (not fail) when
    # ansible_os_family was undefined. Fail-closed means: no when-guard, and
    # the assert itself proves `is defined` before comparing.
    a = task("Debian or Ubuntu")["ansible.builtin.assert"]
    thats = a["that"]
    assert "ansible_os_family is defined" in thats, thats
    assert 'ansible_os_family == "Debian"' in thats, thats
    t = task("Debian or Ubuntu")
    assert not t.get("when"), "fail-closed assert must not carry a when-guard"


# --------------------------------------------------------------------------- #
# the pinned engine
# --------------------------------------------------------------------------- #
def test_strfry_is_pinned_and_built_from_source():
    """strfry has NO GitHub release binaries (its /releases list is empty — only
    tags), so a release-asset download 404s. role 53-buzz-relay carries exactly
    that dead URL; this role must not repeat it."""
    assert DEFAULTS["relay_strfry_version"]
    assert DEFAULTS["relay_strfry_repo"] == "https://github.com/hoytech/strfry"
    assert "{{ relay_strfry_version }}" in DEFAULTS["relay_strfry_src"]
    strfry_defaults = {k: v for k, v in DEFAULTS.items() if "strfry" in k}
    assert "releases/download" not in str(strfry_defaults)
    build = task("Build and install strfry from source")
    assert "make" in build["ansible.builtin.shell"]["cmd"]
    assert "git submodule update --init" in build["ansible.builtin.shell"]["cmd"]


def test_build_deps_follow_the_upstream_debian_recipe():
    deps = set(DEFAULTS["relay_strfry_build_deps"])
    for need in (
        "git",
        "g++",
        "make",
        "perl",
        "libssl-dev",
        "liblmdb-dev",
        "libflatbuffers-dev",
        "libsecp256k1-dev",
        "libzstd-dev",
    ):
        assert need in deps, need


# --------------------------------------------------------------------------- #
# isolation invariants (the whole point)
# --------------------------------------------------------------------------- #
def test_strfry_binds_loopback_only():
    """strfry itself must never be exposed; nginx is the only mesh listener."""
    assert DEFAULTS["relay_strfry_bind"] == "127.0.0.1"
    assert "bind = \"{{ relay_strfry_bind }}\"" in STRFRY_CONF
    assert "0.0.0.0" not in STRFRY_CONF
    assert "::" not in STRFRY_CONF


def test_nft_fragment_opens_the_relay_port_from_inventory():
    """The mesh ingress path is /etc/fips/fips.d (role 03's drop-in dir), so the
    port is opened on the mesh interface by the FIPS firewall, not by a second,
    unmanaged firewall."""
    assert "tcp dport {{ relay_http_port }} accept" in NFT
    # R1 review: the accept must be SCOPED to the mesh interface — a blanket
    # accept opens :80 at the firewall on every interface, leaving "mesh-only"
    # to the nginx bind alone (not defense-in-depth).
    assert 'iifname "{{ relay_fips_iface }}" tcp dport {{ relay_http_port }} accept' in NFT
    open_task = task("Open the relay port")
    assert open_task["ansible.builtin.template"]["dest"].startswith(
        "{{ relay_fips_dir }}"
    )
    assert open_task["notify"] == "Reload fips firewall"
    assert "fips.d" in open_task["ansible.builtin.template"]["dest"]


def test_nginx_edge_binds_only_the_mesh_address_never_a_wildcard():
    # IPv6 literal must be bracketed in an nginx listen directive.
    assert "listen [{{ relay_fips_addr }}]:{{ relay_http_port }}" in NGINX_CONF
    body = "\n".join(
        ln for ln in NGINX_CONF.splitlines() if not ln.strip().startswith("#")
    )
    assert "0.0.0.0" not in body
    assert "listen 80" not in body
    assert "[::]" not in body
    assert "default_server" not in body


def test_stock_default_site_is_removed():
    """The stock default site listens on the IPv4 wildcard :80; leaving it would
    expose the node's http port on every interface."""
    rm = task("default site")
    assert rm["ansible.builtin.file"]["path"] == "/etc/nginx/sites-enabled/default"
    assert rm["ansible.builtin.file"]["state"] == "absent"


def test_nginx_is_ordered_after_the_fips_daemon():
    """nginx binds the fips0 address, which fips.service creates; without the
    ordering drop-in a boot can start nginx before fips0 exists and the bind
    fails — the relay silently never comes up."""
    dropin = task("nginx-after-fips drop-in")
    assert dropin["ansible.builtin.template"]["dest"].endswith(
        "/nginx.service.d/fips-wait.conf"
    )
    body = (ROLE / "templates" / "nginx-fips-wait.conf.j2").read_text()
    assert "After=fips.service" in body
    assert "Wants=fips.service" in body


def test_nginx_proxies_websockets_to_strfry():
    assert "proxy_pass http://{{ relay_strfry_bind }}:{{ relay_strfry_port }}" in NGINX_CONF
    assert "$http_upgrade" in NGINX_CONF
    assert "proxy_http_version 1.1" in NGINX_CONF


# --------------------------------------------------------------------------- #
# Option A: identity comes from the node, not a second FIPS
# --------------------------------------------------------------------------- #
def test_role_reads_the_nodes_existing_fleet_identity():
    assert "cat /etc/fips/fips.pub" in TASKS_TEXT
    assert "relay_npub" in TASKS_TEXT
    # no second FIPS daemon / netns is provisioned
    assert "docker" not in TASKS_TEXT.lower()
    assert "network_mode" not in TASKS_TEXT


def test_mesh_address_is_discovered_not_hardcoded():
    disc = task("mesh address")
    assert "ip -6" in disc["ansible.builtin.command"]
    assert "relay_fips_iface" in disc["ansible.builtin.command"]


def test_defaults_nsec_path_follows_the_fleet_key_convention():
    assert "/.hermes/keys/hermes-ops/" in DEFAULTS["relay_nsec_path"]
    assert ".nsec" in DEFAULTS["relay_nsec_path"]


# --------------------------------------------------------------------------- #
# outbox publication (kind 10002 relay list + kind 0 profile)
# --------------------------------------------------------------------------- #
def test_publishes_outbox_relay_list_and_profile_signed_by_the_node():
    pub = [t for t in all_tasks() if "outbox relay list" in (t.get("name") or "")]
    assert pub, "missing kind 10002 publication task"
    blob = str(pub[0])
    assert "10002" in blob
    assert "relay_nsec_path" in blob
    profile = [t for t in all_tasks() if "profile" in (t.get("name") or "").lower()]
    assert profile, "missing kind 0 profile task"
    assert "-k 0" in str(profile[0])
    # gated so an identity-less node still converges a relay
    for t in pub + profile:
        assert t.get("when")


def test_nsec_content_is_never_templated_into_the_repo():
    for f in ROLE.rglob("*"):
        if f.is_file() and f.suffix in (".yml", ".yaml", ".j2", ".md"):
            txt = f.read_text(errors="ignore")
            assert "nsec1" not in txt, f"secret material committed in {f}"
    # the publish step must not echo the key into logs
    pub = [t for t in all_tasks() if "outbox relay list" in (t.get("name") or "")][0]
    assert pub.get("no_log") is True


# --------------------------------------------------------------------------- #
# idempotency (the `state: present` trap that bit role 81)
# --------------------------------------------------------------------------- #
def test_engine_build_is_idempotent():
    build = task("Build and install strfry from source")
    # `creates:` the versioned stamp — the build is skipped once the pinned
    # version is installed, and a version bump rebuilds (the stamp path moves).
    assert build["ansible.builtin.shell"]["creates"] == "{{ relay_strfry_stamp }}"
    assert "{{ relay_strfry_version }}" in DEFAULTS["relay_strfry_stamp"]
    # R1 review: the old check `"state: latest" not in str(t)` was VACUOUS —
    # str(dict) renders 'state': 'latest' with quotes, so the literal never
    # matched. Assert on the parsed module args instead.
    for t in all_tasks():
        for mod, args in t.items():
            if not isinstance(args, dict):
                continue
            state = args.get("state")
            assert state != "latest", (t.get("name"), mod)


def test_nofile_limit_allows_strfry_to_start():
    """strfry hardcodes setrlimit(NOFILE, 1000000) and refuses to run if the
    hard limit is lower. systemd's default cap (and role 53's 65536) makes it
    crash-loop — observed on node-e (gate 6, 2026-10-13):
      'strfry error: Unable to set NOFILES limit to 1000000, exceeds max of 65536'
    """
    unit = (ROLE / "templates" / "strfry.service.j2").read_text()
    m = re.search(r"^LimitNOFILE=(\d+)$", unit, re.M)
    assert m, "unit must set LimitNOFILE explicitly"
    assert int(m.group(1)) >= 1000000


def test_handlers_are_flushed_before_the_outbox_publish():
    """Handlers run at the END of a play by default, i.e. after the publish
    tasks — so publishing would talk to the pre-role nginx (stock wildcard
    default site, engine down) and store nothing (node-e, gate 6, 2026-10-13)."""
    names = [t.get("name") or "" for t in all_tasks()]
    flush = [t for t in all_tasks() if "Flush handlers" in (t.get("name") or "")]
    assert flush, "missing a flush_handlers task"
    assert flush[0]["ansible.builtin.meta"] == "flush_handlers"
    assert names.index(flush[0]["name"]) < names.index(
        "Publish the node's outbox relay list (kind 10002)"
    )


def test_shell_tasks_keep_args_at_task_level():
    """A patched role once nested `args:` INSIDE a `cmd: |` block (wrong
    indentation), so ansible treated it as shell text and the publish failed
    with no_log hiding the reason (live on node-e). Guard the YAML SHAPE: every
    shell task's args must be a top-level key of the task, not part of cmd."""
    for t in all_tasks():
        sh = t.get("ansible.builtin.shell")
        if not isinstance(sh, dict):
            continue
        if "cmd" in sh and "args" in sh:
            # ansible.builtin.shell supports args inline (args: is top-level too),
            # but `args` must never appear inside the cmd STRING
            assert "\n      args:" not in sh["cmd"], t.get("name")
            assert "\nargs:" not in sh["cmd"], t.get("name")


def test_nak_calls_never_read_stdin():
    """nak parses stdin as JSON when it is an open pipe. Under ansible's shell
    module stdin IS open, so every publish silently stalled while the relay
    worked fine (verified live on node-e: identical nak command produced
    'publishing... success' with < /dev/null and NOTHING without). All nak
    publish/req invocations must redirect stdin from /dev/null."""
    tasks_yaml = (ROLE / "tasks" / "main.yml").read_text()
    assert "req -k 10002" in tasks_yaml
    # both publish blocks and the readback carry the redirect
    import re
    n_redirects = tasks_yaml.count("< /dev/null")
    n_nak_lines = len(re.findall(r"relay_nak_bin", tasks_yaml))
    # 3 nak shell/command invocations need it (publish 10002, publish kind 0, req)
    assert n_redirects >= 3, (n_redirects, n_nak_lines)
    # A redirect written into an ansible COMMAND module would become a literal
    # argv element ('<' '/dev/null') and nak aborts with 'invalid relay URL'
    # (observed live on node-e). Only shell tasks may carry the redirect text.
    for t in all_tasks():
        c = t.get("ansible.builtin.command")
        if isinstance(c, dict) and isinstance(c.get("cmd"), str):
            assert "< /dev/null" not in c["cmd"], t.get("name")
        if isinstance(c, str):
            assert "< /dev/null" not in c, t.get("name")
    # the readback runs via SHELL with an explicit /dev/null redirect (the
    # command module dropped nak's stdout for the same argv — observed live)
    rb = task("Read back the relay's own kind 10002 (proof the edge serves)")
    assert "ansible.builtin.shell" in rb, rb.keys()
    assert "< /dev/null" in rb["ansible.builtin.shell"]["cmd"]

def test_readback_filters_by_signing_npub_not_mesh_npub():
    """The node's MESH identity (/etc/fips/fips.pub) and its NOSTR SIGNING
    identity (hermes-ops nsec) are DIFFERENT keys (node-e live: mesh 336b4d1e..
    vs ops 9c111c92..). Events are published under the signing key, so the
    readback must filter by the npub derived from the nsec. Filtering by the
    mesh npub returns nothing — observed live as 'connecting... ok' with empty
    stdout across 12 retries."""
    t = task("Read back the relay's own kind 10002 (proof the edge serves)")
    cmd = t["ansible.builtin.shell"]["cmd"]
    assert "relay_signing_npub" in cmd, cmd
    assert "req -k 10002 -a {{ relay_signing_npub }}" in cmd
    # the derive task must exist, be no_log (it touches the nsec), and use
    # SHELL — the command module does no $(cat ...) substitution, which left
    # the author filter EMPTY (nak: 'invalid value "-l" for --author',
    # observed live on node-e).
    d = task("Derive the SIGNING npub from the ops key")
    assert d.get("no_log") is True
    assert "ansible.builtin.shell" in d, d.keys()


def test_readback_skips_in_check_mode():
    """deploy.sh runs a --check pass before applying. In check mode the publish
    (a shell task) SKIPS, so no event exists yet and the readback would fail 12
    retries against an empty relay (observed live on the node-e converge twice:
    first as 'Command would have run if not in check mode', then as an empty
    stdout loop). The readback verifies the APPLY — it must skip in check mode.
    """
    t = task("Read back the relay's own kind 10002 (proof the edge serves)")
    assert "not ansible_check_mode" in (t.get("when") or []), t.get("when")


def test_relay_readiness_is_waited_for_before_publishing():
    """The edge must be up before the publish/read-back; a bare publish against
    a not-yet-started engine silently stores nothing."""
    wait = task("Wait for the relay engine")
    assert str(wait["ansible.builtin.wait_for"]["port"]) == "{{ relay_strfry_port }}"
    assert wait["ansible.builtin.wait_for"]["timeout"] >= 10


def test_services_are_enabled_and_handlers_reload_components():
    for svc in ("Ensure the relay services are running",):
        t = task(svc)
        assert t["ansible.builtin.systemd"] or t["ansible.builtin.service"]
    assert "Restart relay strfry" in HANDLERS_TEXT
    assert "Restart nginx" in HANDLERS_TEXT
    assert "Reload fips firewall" in HANDLERS_TEXT


def test_nginx_restarts_rather_than_reloads_to_drop_the_wildcard():
    """A reload cannot switch from the stock wildcard listen to the
    address-specific mesh listen while the inherited wildcard socket is held
    (bind() EADDRINUSE -> nginx keeps the wildcard, silently)."""
    assert "state: restarted" in HANDLERS_TEXT.split("Restart nginx", 1)[1]
    for t in all_tasks():
        assert t.get("notify") != "Reload nginx", t.get("name")


def test_the_edge_is_reconciled_not_just_notified():
    """A failed play can leave the wildcard edge with no file changed, so no
    handler fires on a re-run; the role must check the real listeners."""
    inspect = task("Inspect the edge")
    assert "ss" in inspect["ansible.builtin.command"]
    assert inspect["changed_when"] is False
    heal = task("Restart nginx when the mesh listener")
    blob = str(heal)
    assert "relay_fips_addr" in blob and "relay_http_port" in blob


# --------------------------------------------------------------------------- #
# docs (delta vs the upstream sidecar example)
# --------------------------------------------------------------------------- #
def test_readme_documents_the_delta_from_the_upstream_sidecar():
    low = README.lower()
    assert "sidecar-nostr-relay" in low
    assert "option a" in low
    assert "netns" in low  # the isolation delta must be stated, not hidden
    assert "ws://" in low
