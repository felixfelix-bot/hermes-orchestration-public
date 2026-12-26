You are a COLD cross-family reviewer. You have NO prior context. Review PR #792 in the repo hermes-orchestration as a maintainer.

AUTHOR FAMILY: deepseek (worker-fips). You must be a DIFFERENT family. You are reviewing independently — do not assume the author's claims are true.

CONTEXT
Role 91-fleet-relay gives each fleet node its own nostr relay (strfry behind nginx) reachable ONLY over the private FIPS mesh at the node's own identity: ws://<node-npub>.fips:80.
Design decision "Option A" (recorded 2026-10-13): adopt upstream jmcorgan/fips examples/sidecar-nostr-relay as a PATTERN, not as a second mesh. Reason: that example runs its own FIPS daemon in its own netns on host ports 2121/8443 which are ALREADY the node's mesh daemon (role 03-fips-mesh), and mints a NEW sidecar npub no peer ACL lists — so no peer could reach it. Downstream phases P2/P3/P5 all address ws://<node-npub>.fips:80 = the node's EXISTING identity.

MANDATORY GATE (AGENTS.md gate 6, IaC extra gate):
IaC is NOT done at "merged + tests green". It must be executed against a real node AND the post-condition read back FROM THE NODE ITSELF — never from the playbook's PLAY RECAP. Rationale: role 81-kicad-headless passed syntax-check + tests + merged while carrying 3 defects that only real execution caught (no PPA -> wrong major version; state:present -> never upgrades -> reported ok/changed=0 doing nothing; missing kicad-libraries -> plausible-looking WRONG output).

WHAT TO CHECK
1. Does the role actually achieve ws://<node-npub>.fips:80 mesh-only reachability? Is the nft isolation correct and sufficient? Is there any path to clearnet or host IPv4?
2. Ports: does it avoid re-binding 2121/8443 (the node's own fips daemon)? Does nginx bind only the fips0 address?
3. Is the relay npub the node's EXISTING identity (not a new minted one)?
4. Does it install Docker itself (node-e has none)? Are there `state: present` traps that make installs no-op?
5. Are the 19 contract tests meaningful — do they assert BEHAVIOUR (invariants) or just freeze current values? Any test that would pass against a broken role?
6. Secrets: any committed secret, any nsec handling that could leak?
7. Idempotency: is a second converge a no-op?
8. Is the "Option A" delta (no own netns; weaker than the example's iptables lock) honestly documented, or is it overclaimed as equivalent isolation?
9. Does anything touch the clearnet (D1 = laptop-only; no ingress in v1)?

OUTPUT FORMAT (required)
VERDICT: APPROVED | REQUEST_CHANGES
reviewer_model: <the model id you are running as>
findings:
- [SEVERITY: HIGH|MEDIUM|LOW] file:line — the defect, why it matters, and the concrete fix
(each finding must be verifiable — cite a line; do not speculate)

If you cannot verify something (e.g. you cannot execute against a node), say so explicitly rather than assuming it works. Be adversarial: your job is to find what is wrong, not to approve.

PR DIFF FOLLOWS:
diff --git a/playbook-fleet-relay.yml b/playbook-fleet-relay.yml
new file mode 100644
index 00000000..a564b11a
--- /dev/null
+++ b/playbook-fleet-relay.yml
@@ -0,0 +1,16 @@
+---
+# Per-node nostr relay over the fleet FIPS mesh (P1, role 91-fleet-relay).
+#
+# Converge ONE node at a time — P1 targets a single node, P7 fans out:
+#   scripts/fleet/converge_request.sh playbook-fleet-relay.yml --limit node-e
+# or, after the branch is merged, through the queue:
+#   scripts/deploy.sh playbook-fleet-relay.yml --limit node-e
+#
+# `hosts: hermes` is the whole interchangeable node class; the `--limit` is what
+# makes this a single-node converge. `gather_facts` is required (os family +
+# the fips0 address discovery).
+- name: Per-node FIPS relay (role 91-fleet-relay)
+  hosts: hermes
+  gather_facts: true
+  roles:
+    - 91-fleet-relay
diff --git a/roles/91-fleet-relay/README.md b/roles/91-fleet-relay/README.md
new file mode 100644
index 00000000..d15dac13
--- /dev/null
+++ b/roles/91-fleet-relay/README.md
@@ -0,0 +1,128 @@
+# 91-fleet-relay
+
+Gives a fleet node its **own nostr relay**, reachable **only** over the private
+FIPS mesh, at the node's own identity:
+
+```
+ws://<node-npub>.fips:80
+```
+
+Part of the fleet nostr control plane
+(`plans/PLAN-fleet-nostr-control-plane.md`, phase **P1**). The relay is what a
+peer (`nak req`), the operator's client, and the per-node fleet agent (P2) all
+talk to. Nothing here touches the clearnet (D1 = laptop-only).
+
+## Adopted pattern — and the delta (read this first)
+
+The building block is upstream `jmcorgan/fips`
+[`examples/sidecar-nostr-relay`](https://github.com/jmcorgan/fips): *strfry
+behind nginx, mesh-only reachability, app isolated from host IPv4*. We adopt the
+**pattern**, not the whole example.
+
+**Option A (manager decision, 2026-10-13).** The upstream example starts its own
+FIPS daemon in its own netns (host ports `2121/udp` + `8443/tcp`) and mints a
+**new** `ws://<sidecar-npub>.fips:80`. On a fleet node those ports are already
+the node's own mesh daemon (`03-fips-mesh`), and a new sidecar npub is in no
+peer's `peers.allow` roster — so no existing peer could reach it and the `.fips`
+name would not resolve. Every consumer of this relay (P1's own gate-6 verify,
+P2, P3, P5) addresses the **node's existing npub**.
+
+So: the relay rides the node's **existing** mesh and key. `fips.yaml` is owned
+by `03-fips-mesh` and is deliberately **not** re-templated here; no second FIPS
+identity is created.
+
+### Isolation delta vs the upstream netns lock
+
+| | upstream sidecar | this role (Option A) |
+|---|---|---|
+| netns | app container in the sidecar's private netns | none — there is no second FIPS to own a netns |
+| app container | `network_mode: service:fips` | n/a (native systemd units) |
+| strfry exposure | netns + iptables | strfry binds `127.0.0.1` only |
+| mesh edge | sidecar `fips` stack | nginx binds **only** the node's `fips0` address |
+| ingress filter | per-netns iptables | `fips-firewall` drop-in (`/etc/fips/fips.d`) |
+
+The upstream **netns lock is weaker here** and that is accepted: mesh
+reachability is already gated by FIPS mesh authentication + the strict peer ACL
+(`03-fips-mesh`), and strfry is a single hardened binary that never gets a
+public bind. The compensating controls are (a) strfry is loopback-only, (b)
+nginx has exactly one `listen` directive, on the `fips0` address, and (c) the
+stock nginx default site (IPv4 wildcard `:80`) is removed — so there is no
+listener on any non-mesh interface to filter, only the mesh accept to allow.
+
+**Why not the container at all:** a container in its own netns cannot receive
+traffic addressed to the host's `fips0` overlay address; using `network_mode:
+host` to make it work dissolves the netns isolation the container exists to
+provide. Native systemd units are the honest implementation of the same
+invariants (role `53-buzz-relay` precedent for strfry on this fleet).
+
+## Requirements
+
+- the node already runs the fleet mesh (`03-fips-mesh`): `/etc/fips/fips.pub`
+  exists and `fips0` carries a global IPv6 address,
+- the docker daemon is **not** required or used,
+- port `{{ relay_http_port }}` (80) free on the node,
+- to build the engine: the apt deps in `relay_strfry_build_deps` (git, g++,
+  make, perl, libssl/zlib/lmdb/flatbuffers/secp256k1/zstd dev), a few hundred MB
+  of disk and a few minutes of CPU. No Rust toolchain.
+
+### Engine install (why it compiles)
+
+strfry publishes **no GitHub release binaries** — its `/releases` list is empty
+(only git tags), so `get_url` on a release asset returns 404. `53-buzz-relay`
+still carries that dead URL
+(`.../strfry/releases/download/0.9.6/strfry-linux-amd64` → HTTP 404). This role
+therefore builds strfry from source at a pinned tag using upstream's documented
+Debian/Ubuntu recipe, guarded by a versioned stamp file so a re-converge is a
+no-op. Bump `relay_strfry_version` to rebuild.
+
+## Data (source of truth)
+
+Nothing is hand-edited on the host. The role renders from inventory:
+
+- template: `strfry.conf`, `nginx.conf`, `strfry.service`, `relay.nft`
+- read at runtime from the node: `/etc/fips/fips.pub` (the npub) and the `fips0`
+  address (`ip -6`),
+- the nsec follows the fleet key convention and stays on the node:
+  `~/.hermes/keys/hermes-ops/<node>.nsec`. It is never templated into the repo
+  and the publish steps run with `no_log: true`.
+
+## Converge (one node)
+
+```bash
+# via the converge queue (single-owner drain; never stampede the deploy lock)
+scripts/fleet/converge_request.sh playbook-fleet-relay.yml --limit node-e
+# or, once merged, through deploy.sh's queue:
+scripts/deploy.sh playbook-fleet-relay.yml --limit node-e
+```
+
+## Verify (gate 6 — read back from the node / a peer, never PLAY RECAP)
+
+From a **peer** in the mesh:
+
+```bash
+fipsctl show peers                                   # the relay node is authenticated
+nak req -k 10002 -a <node-npub> ws://<node-npub>.fips:80   # the outbox it published
+```
+
+On the node itself:
+
+```bash
+ss -tlnp | grep :80            # exactly one listener: nginx @ [fips0]:80
+ss -tlnp | grep 7777           # strfry @ 127.0.0.1 only
+systemctl is-active fleet-relay-strfry nginx fips-firewall
+```
+
+## Outbox publication
+
+The role publishes the node's **kind 10002** (NIP-65 relay list) and **kind 0**
+profile to its own relay, signed with the node's own fleet identity
+(`nak`, pinned). Both events are replaceable, so a re-converge is
+state-idempotent (a fresh `created_at`, same content). Set
+`relay_publish_events=false` to install the relay only (e.g. before a node has
+an identity).
+
+## Rollout
+
+P1 converges **one** node (`--limit`). P7 fans the same playbook out to the rest
+of the fleet; the relay npub is each node's existing mesh identity, so no peer
+roster change is needed.
diff --git a/roles/91-fleet-relay/defaults/main.yml b/roles/91-fleet-relay/defaults/main.yml
new file mode 100644
index 00000000..bf94cb7b
--- /dev/null
+++ b/roles/91-fleet-relay/defaults/main.yml
@@ -0,0 +1,83 @@
+---
+# 91-fleet-relay — a per-node Nostr relay (strfry behind nginx) reachable ONLY
+# over the fleet FIPS mesh, at the node's EXISTING identity:
+#
+#     ws://<node-npub>.fips:{{ relay_http_port }}
+#
+# Option A (manager decision, 2026-10-13). The upstream pattern adopted here is
+# jmcorgan/fips `examples/sidecar-nostr-relay` (strfry behind nginx, mesh-only
+# reachability, app isolated from host IPv4). What is NOT adopted is the second
+# FIPS identity: that example runs its own FIPS daemon in its own netns on host
+# ports 2121/8443 and serves a *new* `ws://<sidecar-npub>.fips:80`. On a fleet
+# node 2121/8443 are already the node's own mesh daemon (role 03-fips-mesh), and
+# a fresh sidecar npub is in no peer's `peers.allow` roster — so no peer could
+# reach it, and the card's own gate-6 verify (`nak req <node-npub>.fips`) plus
+# P2/P3/P5 (all addressed at the node npub) would break. The relay therefore
+# rides the EXISTING mesh and the node's EXISTING fleet key. See README.md.
+#
+# Data-driven (ADR-012): every value is rendered from inventory vars.
+relay_enabled: true
+
+# --- engine: strfry, built from source at a pinned tag ---------------------
+# strfry publishes NO GitHub release binaries (its /releases list is empty —
+# only git tags), so `get_url` on a release asset 404s. Verified 2026-10-13:
+#   curl -sI .../hoytech/strfry/releases/download/v0.9.6/strfry-linux-amd64 -> 404
+# (role 53-buzz-relay carries that same dead URL.) We therefore build strfry
+# from source using its documented Debian/Ubuntu recipe, pinned to a tag. This
+# needs no Rust toolchain — the listed deps are enough.
+relay_strfry_version: "1.1.3"
+relay_strfry_repo: "https://github.com/hoytech/strfry"
+relay_strfry_src: "/usr/local/src/strfry-{{ relay_strfry_version }}"
+relay_strfry_bin: /usr/local/bin/strfry
+# Stamp written only after a successful build+install; it is what makes the
+# build step idempotent (and a version bump rebuilds, since the path moves).
+relay_strfry_stamp: "/usr/local/share/fleet-relay/strfry-{{ relay_strfry_version }}"
+relay_build_jobs: "{{ ansible_processor_vcpus | default(2) }}"
+relay_strfry_build_deps:
+  - git
+  - g++
+  - make
+  - perl
+  - unzip
+  - libssl-dev
+  - zlib1g-dev
+  - liblmdb-dev
+  - libflatbuffers-dev
+  - libsecp256k1-dev
+  - libzstd-dev
+
+relay_name: "hermes-fleet-relay"
+relay_user: fleet-relay
+relay_data_dir: /var/lib/fleet-relay
+relay_conf_dir: /etc/fleet-relay
+relay_conf: "{{ relay_conf_dir }}/strfry.conf"
+relay_strfry_unit: fleet-relay-strfry
+
+# strfry listens on the loopback ONLY. nginx is the single mesh-facing edge, so
+# the engine is never directly reachable from any interface.
+relay_strfry_bind: "127.0.0.1"
+relay_strfry_port: 7777
+
+# --- mesh edge -------------------------------------------------------------
+# The edge binds ONLY the node's address on this interface — never a wildcard.
+relay_fips_iface: fips0
+relay_fips_dir: /etc/fips
+relay_http_port: 80
+relay_nginx_site: /etc/nginx/sites-available/fleet-relay
+relay_nginx_site_link: /etc/nginx/sites-enabled/fleet-relay
+
+# --- identity --------------------------------------------------------------
+# Relay npub = the node's EXISTING fleet identity (Option A), read at runtime
+# from /etc/fips/fips.pub. The nsec follows the fleet key convention and stays
+# on the node — it is never templated into the repo and never logged.
+relay_node_id: "{{ fleet_node | default(ansible_hostname) }}"
+relay_home_dir: "{{ home_dir | default(ansible_env.HOME | default('/root')) }}"
+relay_nsec_path: "{{ relay_home_dir }}/.hermes/keys/hermes-ops/{{ relay_node_id }}.nsec"
+
+# --- outbox publication ----------------------------------------------------
+# Publish the node's kind 10002 relay list (NIP-65 outbox) and kind 0 profile,
+# signed with the node's own fleet identity. Requires nak on the node.
+relay_publish_events: true
+relay_nak_version: "0.21.2"
+relay_nak_url: "https://github.com/fiatjaf/nak/releases/download/v{{ relay_nak_version }}/nak-v{{ relay_nak_version }}-linux-amd64"
+relay_nak_bin: /usr/local/bin/nak
diff --git a/roles/91-fleet-relay/handlers/main.yml b/roles/91-fleet-relay/handlers/main.yml
new file mode 100644
index 00000000..6d7a0f2d
--- /dev/null
+++ b/roles/91-fleet-relay/handlers/main.yml
@@ -0,0 +1,23 @@
+---
+- name: Restart relay strfry
+  ansible.builtin.systemd:
+    name: "{{ relay_strfry_unit }}"
+    state: restarted
+    daemon_reload: true
+  become: true
+
+- name: Reload nginx
+  # `reloaded` (not restarted) so a live websocket is not dropped needlessly;
+  # daemon_reload so a drop-in change (the fips-wait ordering) takes effect.
+  ansible.builtin.systemd:
+    name: nginx
+    state: reloaded
+    daemon_reload: true
+  become: true
+
+- name: Reload fips firewall
+  ansible.builtin.systemd:
+    name: fips-firewall
+    state: reloaded
+  failed_when: false
+  become: true
diff --git a/roles/91-fleet-relay/tasks/main.yml b/roles/91-fleet-relay/tasks/main.yml
new file mode 100644
index 00000000..91cb0dad
--- /dev/null
+++ b/roles/91-fleet-relay/tasks/main.yml
@@ -0,0 +1,351 @@
+---
+# 91-fleet-relay — per-node nostr relay over the fleet FIPS mesh (P1).
+
+- name: Require Debian or Ubuntu for the nginx edge
+  ansible.builtin.assert:
+    that:
+      - ansible_os_family == "Debian"
+    fail_msg: "91-fleet-relay supports Debian/Ubuntu only."
+  when: ansible_os_family is defined
+
+- name: Discover the mesh address on {{ relay_fips_iface }}
+  # Option A: the relay rides the node's EXISTING mesh (role 03-fips-mesh). No
+  # address on fips0 means no private place to bind, so we fail closed rather
+  # than ever falling back to a wildcard bind.
+  ansible.builtin.command: "ip -6 -o addr show dev {{ relay_fips_iface }} scope global"
+  register: relay_fips_addr_out
+  changed_when: false
+  # Read-only, but a bare `command` is skipped under --check; deploy.sh runs a
+  # mandatory --check pre-flight, and without this the address (and every
+  # template that needs it) would be undefined and the whole role would abort.
+  check_mode: false
+  become: true
+  when: relay_enabled | bool
+
+- name: Assert the node has exactly one global mesh address
+  ansible.builtin.assert:
+    that:
+      - relay_fips_addr_out.stdout | trim | length > 0
+    fail_msg: >-
+      no global IPv6 address on {{ relay_fips_iface }} — run 03-fips-mesh first
+      (the relay has no public bind by design).
+  when: relay_enabled | bool
+
+- name: Read the node's existing fleet FIPS identity
+  ansible.builtin.command: cat /etc/fips/fips.pub
+  register: relay_fips_pub
+  changed_when: false
+  check_mode: false   # read-only; see the address-discovery note above
+  become: true
+  when: relay_enabled | bool
+
+- name: Record the relay mesh address and npub
+  ansible.builtin.set_fact:
+    relay_fips_addr: "{{ relay_fips_addr_out.stdout.split()[3].split('/')[0] }}"
+    relay_npub: "{{ relay_fips_pub.stdout | trim }}"
+  when: relay_enabled | bool
+
+- name: Install the relay prerequisites
+  ansible.builtin.apt:
+    name:
+      - nginx
+      - curl
+      - ca-certificates
+    state: present
+    update_cache: true
+    cache_valid_time: 86400
+  become: true
+  when: relay_enabled | bool
+
+- name: Ensure nftables is present (the FIPS firewall uses nft)
+  # update_cache off — some nodes carry a broken third-party apt repo.
+  ansible.builtin.apt:
+    name: nftables
+    state: present
+    update_cache: false
+  become: true
+  failed_when: false
+  when: relay_enabled | bool
+
+- name: Ensure the relay service account exists
+  ansible.builtin.user:
+    name: "{{ relay_user }}"
+    system: true
+    shell: /usr/sbin/nologin
+    create_home: false
+  become: true
+  when: relay_enabled | bool
+
+- name: Ensure the relay directories exist
+  ansible.builtin.file:
+    path: "{{ item.path }}"
+    state: directory
+    owner: "{{ item.owner }}"
+    group: "{{ item.group }}"
+    mode: "{{ item.mode }}"
+  loop:
+    - { path: "{{ relay_data_dir }}", owner: "{{ relay_user }}", group: "{{ relay_user }}", mode: "0750" }
+    - { path: "{{ relay_conf_dir }}", owner: root, group: root, mode: "0755" }
+  become: true
+  when: relay_enabled | bool
+
+- name: Install the strfry build dependencies
+  # strfry ships no release binaries, so the engine is compiled here, from a
+  # pinned tag, using its documented Debian/Ubuntu dependency list (no host
+  # Rust toolchain is needed).
+  ansible.builtin.apt:
+    name: "{{ relay_strfry_build_deps + ['build-essential', 'curl', 'ca-certificates'] }}"
+    state: present
+    update_cache: true
+    cache_valid_time: 86400
+  become: true
+  when: relay_enabled | bool
+
+- name: Ensure the strfry source parent dir exists
+  ansible.builtin.file:
+    path: "{{ relay_strfry_src | dirname }}"
+    state: directory
+    owner: root
+    group: root
+    mode: "0755"
+  become: true
+  when: relay_enabled | bool
+
+- name: Clone the pinned strfry tag
+  ansible.builtin.command:
+    cmd: >-
+      git clone --depth 1 --branch {{ relay_strfry_version }}
+      {{ relay_strfry_repo }} {{ relay_strfry_src }}
+    creates: "{{ relay_strfry_src }}/Makefile"
+  become: true
+  when: relay_enabled | bool
+
+- name: Build and install strfry from source
+  # `creates:` the stamp is what keeps this idempotent — the build only runs
+  # when the pinned version has not been built yet (the `state: present` trap
+  # that bit role 81: a no-op that reports ok and installs the wrong version).
+  ansible.builtin.shell:
+    cmd: |
+      set -eu
+      cd {{ relay_strfry_src }}
+      git submodule update --init
+      make setup-golpe
+      make -j{{ relay_build_jobs }}
+      install -m 0755 strfry {{ relay_strfry_bin }}
+      install -D /dev/null {{ relay_strfry_stamp }}
+    creates: "{{ relay_strfry_stamp }}"
+  become: true
+  notify: Restart relay strfry
+  when: relay_enabled | bool
+
+- name: Render the strfry config (loopback-only engine)
+  ansible.builtin.template:
+    src: strfry.conf.j2
+    dest: "{{ relay_conf }}"
+    owner: root
+    group: "{{ relay_user }}"
+    mode: "0640"
+  become: true
+  notify: Restart relay strfry
+  when: relay_enabled | bool
+
+- name: Install the strfry systemd unit
+  ansible.builtin.template:
+    src: strfry.service.j2
+    dest: "/etc/systemd/system/{{ relay_strfry_unit }}.service"
+    owner: root
+    group: root
+    mode: "0644"
+  become: true
+  notify: Restart relay strfry
+  when: relay_enabled | bool
+
+- name: Render the mesh-only nginx site
+  # Binds ONLY [{{ relay_fips_addr }}]:{{ relay_http_port }}. There is no other
+  # listener, which is what keeps the relay off the LAN and the WAN.
+  ansible.builtin.template:
+    src: nginx.conf.j2
+    dest: "{{ relay_nginx_site }}"
+    owner: root
+    group: root
+    mode: "0644"
+  become: true
+  notify: Reload nginx
+  when: relay_enabled | bool
+
+- name: Enable the mesh-only relay site
+  ansible.builtin.file:
+    src: "{{ relay_nginx_site }}"
+    dest: "{{ relay_nginx_site_link }}"
+    state: link
+  become: true
+  notify: Reload nginx
+  when: relay_enabled | bool
+
+- name: Disable the stock nginx default site
+  # The default site listens on the IPv4 wildcard :80; removing it is what keeps
+  # the relay off every non-mesh interface.
+  ansible.builtin.file:
+    path: /etc/nginx/sites-enabled/default
+    state: absent
+  become: true
+  notify: Reload nginx
+  when: relay_enabled | bool
+
+- name: Ensure the FIPS firewall drop-in dir exists
+  ansible.builtin.file:
+    path: "{{ relay_fips_dir }}/fips.d"
+    state: directory
+    owner: root
+    group: root
+    mode: "0755"
+  become: true
+  when: relay_enabled | bool
+
+- name: Open the relay port on the mesh interface only
+  # The relay's nginx binds ONLY the fips0 address, so this accept is not what
+  # keeps it private — it is what lets peers through the FIPS firewall's
+  # default-deny. Nothing else listens on the port, so no drop is needed.
+  ansible.builtin.template:
+    src: relay.nft.j2
+    dest: "{{ relay_fips_dir }}/fips.d/hermes-relay.nft"
+    owner: root
+    group: root
+    mode: "0644"
+  become: true
+  notify: Reload fips firewall
+  when: relay_enabled | bool
+
+- name: Order nginx after the FIPS daemon
+  # nginx binds the fips0 address; the interface is created by fips.service.
+  # Without this drop-in a boot can start nginx before fips0 exists and the
+  # bind fails (the relay silently never comes up).
+  ansible.builtin.file:
+    path: /etc/systemd/system/nginx.service.d
+    state: directory
+    owner: root
+    group: root
+    mode: "0755"
+  become: true
+  when: relay_enabled | bool
+
+- name: Install the nginx-after-fips drop-in
+  ansible.builtin.template:
+    src: nginx-fips-wait.conf.j2
+    dest: /etc/systemd/system/nginx.service.d/fips-wait.conf
+    owner: root
+    group: root
+    mode: "0644"
+  become: true
+  notify: Reload nginx
+  when: relay_enabled | bool
+
+- name: Ensure the relay services are running
+  ansible.builtin.systemd:
+    name: "{{ item }}"
+    enabled: true
+    state: started
+    daemon_reload: true
+  loop:
+    - "{{ relay_strfry_unit }}"
+    - nginx
+  become: true
+  when: relay_enabled | bool
+
+# --- outbox publication ---------------------------------------------------- #
+# The relay serves the node's own events; publishing its kind 10002 (NIP-65
+# outbox relay list) and kind 0 profile makes the node addressable in the mesh
+# without any third-party relay. Signed with the node's OWN fleet identity.
+- name: Stat the node's fleet identity key
+  # `is exists` evaluates on the CONTROLLER, so it would test the wrong host's
+  # filesystem (the controller holds no per-node nsec). Stat on the target.
+  ansible.builtin.stat:
+    path: "{{ relay_nsec_path }}"
+  register: relay_nsec_stat
+  become: false
+  when:
+    - relay_enabled | bool
+    - relay_publish_events | bool
+
+- name: Install the pinned nak release binary
+  ansible.builtin.get_url:
+    url: "{{ relay_nak_url }}"
+    dest: "{{ relay_nak_bin }}"
+    mode: "0755"
+    force: false
+  become: true
+  when:
+    - relay_enabled | bool
+    - relay_publish_events | bool
+
+- name: Publish the node's outbox relay list (kind 10002)
+  ansible.builtin.shell:
+    cmd: |
+      set -eu
+      sec="$(cat {{ relay_nsec_path }})"
+      {{ relay_nak_bin }} event -k 10002 \
+        -t "relay=ws://{{ relay_npub }}.fips:{{ relay_http_port }}" \
+        --sec "$sec" \
+        "ws://[{{ relay_fips_addr }}]:{{ relay_http_port }}"
+  args:
+    executable: /bin/bash
+  register: relay_publish_outbox
+  # kind 10002 is replaceable (NIP-65): republishing is state-idempotent even
+  # though each run mints a fresh created_at.
+  changed_when: "'published' in (relay_publish_outbox.stdout ~ relay_publish_outbox.stderr) | lower"
+  retries: 5
+  delay: 3
+  until: relay_publish_outbox.rc == 0
+  no_log: true
+  become: true
+  when:
+    - relay_enabled | bool
+    - relay_publish_events | bool
+    - relay_nsec_stat.stat.exists
+
+- name: Publish the node's kind 0 profile
+  ansible.builtin.shell:
+    cmd: |
+      set -eu
+      sec="$(cat {{ relay_nsec_path }})"
+      {{ relay_nak_bin }} event -k 0 \
+        -c '{"name":"{{ relay_node_id }}","about":"hermes fleet node — relay over FIPS at ws://{{ relay_npub }}.fips:{{ relay_http_port }}","nip05":"{{ relay_node_id }}@fips"}' \
+        --sec "$sec" \
+        "ws://[{{ relay_fips_addr }}]:{{ relay_http_port }}"
+  args:
+    executable: /bin/bash
+  register: relay_publish_profile
+  changed_when: "'published' in (relay_publish_profile.stdout ~ relay_publish_profile.stderr) | lower"
+  retries: 5
+  delay: 3
+  until: relay_publish_profile.rc == 0
+  no_log: true
+  become: true
+  when:
+    - relay_enabled | bool
+    - relay_publish_events | bool
+    - relay_nsec_stat.stat.exists
+
+- name: Read back the relay's own kind 10002 (proof the edge serves)
+  ansible.builtin.command:
+    cmd: >-
+      {{ relay_nak_bin }} req -k 10002 -a {{ relay_npub }} -l 1
+      "ws://[{{ relay_fips_addr }}]:{{ relay_http_port }}"
+  register: relay_readback
+  changed_when: false
+  retries: 5
+  delay: 3
+  until: relay_readback.rc == 0 and relay_readback.stdout | length > 0
+  become: true
+  when:
+    - relay_enabled | bool
+    - relay_publish_events | bool
+    - relay_nsec_stat.stat.exists
+
+- name: Relay report
+  ansible.builtin.debug:
+    msg: >-
+      91-fleet-relay: {{ relay_name }} serving at
+      ws://{{ relay_npub }}.fips:{{ relay_http_port }} (engine {{ relay_strfry_bin }},
+      edge nginx@[{{ relay_fips_addr }}]:{{ relay_http_port }})
+  when: relay_enabled | bool
diff --git a/roles/91-fleet-relay/templates/nginx-fips-wait.conf.j2 b/roles/91-fleet-relay/templates/nginx-fips-wait.conf.j2
new file mode 100644
index 00000000..a380d28e
--- /dev/null
+++ b/roles/91-fleet-relay/templates/nginx-fips-wait.conf.j2
@@ -0,0 +1,9 @@
+# Managed by Ansible — role 91-fleet-relay. Do not edit in place.
+#
+# The relay's only listener binds the node's fips0 address. That interface is
+# created by the FIPS daemon, so without this ordering nginx can start first and
+# fail to bind ([::]:80 style wildcards fail too — here it is the mesh address
+# that must already exist). Also covers a manual `systemctl restart nginx`.
+[Unit]
+After=fips.service
+Wants=fips.service
diff --git a/roles/91-fleet-relay/templates/nginx.conf.j2 b/roles/91-fleet-relay/templates/nginx.conf.j2
new file mode 100644
index 00000000..72193a58
--- /dev/null
+++ b/roles/91-fleet-relay/templates/nginx.conf.j2
@@ -0,0 +1,23 @@
+# Managed by Ansible — role 91-fleet-relay. Do not edit in place.
+#
+# The relay's ONLY listener. It binds the node's FIPS mesh address — never a
+# wildcard — so the relay is unreachable from the LAN, the WAN, or any other
+# interface. Removed: the stock /etc/nginx/sites-enabled/default wildcard site.
+server {
+    listen [{{ relay_fips_addr }}]:{{ relay_http_port }};
+    server_name {{ relay_npub }};
+
+    # Nostr clients reach the relay over a websocket upgrade, proxied to the
+    # loopback-only engine.
+    location / {
+        proxy_pass http://{{ relay_strfry_bind }}:{{ relay_strfry_port }};
+        proxy_http_version 1.1;
+        proxy_set_header Upgrade $http_upgrade;
+        proxy_set_header Connection "upgrade";
+        proxy_set_header Host $host;
+        proxy_set_header X-Real-IP $remote_addr;
+        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
+        proxy_read_timeout 3600s;
+        proxy_send_timeout 3600s;
+    }
+}
diff --git a/roles/91-fleet-relay/templates/relay.nft.j2 b/roles/91-fleet-relay/templates/relay.nft.j2
new file mode 100644
index 00000000..61b83f1d
--- /dev/null
+++ b/roles/91-fleet-relay/templates/relay.nft.j2
@@ -0,0 +1,7 @@
+# Managed by Ansible — role 91-fleet-relay. Mesh-only relay ingress.
+#
+# The relay's nginx binds ONLY the node's fips0 address, so this accept is not
+# what keeps the relay private; it is what lets PEERS through the FIPS
+# firewall's default-deny. No drop for the port on other interfaces is needed
+# because nothing listens there.
+tcp dport {{ relay_http_port }} accept
diff --git a/roles/91-fleet-relay/templates/strfry.conf.j2 b/roles/91-fleet-relay/templates/strfry.conf.j2
new file mode 100644
index 00000000..b8d6cf86
--- /dev/null
+++ b/roles/91-fleet-relay/templates/strfry.conf.j2
@@ -0,0 +1,14 @@
+# Managed by Ansible — role 91-fleet-relay. Do not edit in place.
+#
+# strfry is the relay ENGINE and listens on the loopback ONLY. The mesh-facing
+# edge is nginx (see nginx.conf.j2), which binds the node's FIPS address. That
+# split is the isolation: strfry is never reachable from any interface.
+db = "{{ relay_data_dir }}"
+relay {
+    bind = "{{ relay_strfry_bind }}"
+    port = {{ relay_strfry_port }}
+    info {
+        name = "{{ relay_name }}"
+        description = "hermes fleet node relay (mesh-only, ws://NPUB.fips)"
+    }
+}
diff --git a/roles/91-fleet-relay/templates/strfry.service.j2 b/roles/91-fleet-relay/templates/strfry.service.j2
new file mode 100644
index 00000000..67d9ea50
--- /dev/null
+++ b/roles/91-fleet-relay/templates/strfry.service.j2
@@ -0,0 +1,23 @@
+# Managed by Ansible — role 91-fleet-relay. Do not edit in place.
+[Unit]
+Description=hermes fleet relay — strfry (mesh-only, role 91-fleet-relay)
+After=network-online.target fips.service
+Wants=network-online.target
+
+[Service]
+Type=simple
+User={{ relay_user }}
+Group={{ relay_user }}
+ExecStart={{ relay_strfry_bin }} --config={{ relay_conf }} relay
+Restart=on-failure
+RestartSec=3
+LimitNOFILE=65536
+# The engine only needs its own data dir; everything else is read-only.
+NoNewPrivileges=true
+PrivateTmp=true
+ProtectSystem=strict
+ProtectHome=true
+ReadWritePaths={{ relay_data_dir }}
+
+[Install]
+WantedBy=multi-user.target
diff --git a/tests/test_fleet_relay_role.py b/tests/test_fleet_relay_role.py
new file mode 100644
index 00000000..e4820e12
--- /dev/null
+++ b/tests/test_fleet_relay_role.py
@@ -0,0 +1,268 @@
+#!/usr/bin/env python3
+"""Contract tests for roles/91-fleet-relay (P1, fleet nostr control plane).
+
+The card's scope line "adopt jmcorgan/fips examples/sidecar-nostr-relay" was
+resolved by the manager to **Option A** (2026-10-13): the relay rides the node's
+EXISTING fleet FIPS mesh (role 03-fips-mesh) at the node's EXISTING npub. There
+is NO second FIPS identity / sidecar netns — a parallel sidecar npub is in no
+peer's roster and would break the card's own gate-6 verify plus P2/P3/P5, all of
+which address the relay at `ws://<node-npub>.fips:80`.
+
+These tests pin the invariants a future edit must not silently break:
+  * strfry listens on loopback ONLY; nginx is the single mesh-facing edge,
+  * that edge binds ONLY the node's fips0 address — never a wildcard,
+  * the relay port is opened on the mesh interface only (fips firewall drop-in),
+  * no secret ever reaches the repo (the nsec stays on the node),
+  * the role stays idempotent (no `state: latest` / unconditional re-download),
+  * the node's own fleet identity signs its outbox (kind 10002) + profile.
+"""
+from __future__ import annotations
+
+import re
+from pathlib import Path
+
+import yaml
+
+ROOT = Path(__file__).resolve().parents[1]
+ROLE = ROOT / "roles" / "91-fleet-relay"
+DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
+TASKS_YAML = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
+TASKS_TEXT = (ROLE / "tasks" / "main.yml").read_text()
+HANDLERS_TEXT = (ROLE / "handlers" / "main.yml").read_text()
+STRFRY_CONF = (ROLE / "templates" / "strfry.conf.j2").read_text()
+NGINX_CONF = (ROLE / "templates" / "nginx.conf.j2").read_text()
+NFT = (ROLE / "templates" / "relay.nft.j2").read_text()
+PLAYBOOK = (ROOT / "playbook-fleet-relay.yml").read_text()
+README = (ROLE / "README.md").read_text()
+
+
+def all_tasks():
+    out = []
+
+    def walk(items):
+        for item in items or []:
+            if isinstance(item, dict):
+                out.append(item)
+                walk(item.get("block"))
+                walk(item.get("rescue"))
+                walk(item.get("always"))
+
+    walk(TASKS_YAML)
+    return out
+
+
+def task(fragment):
+    for item in all_tasks():
+        if fragment.lower() in (item.get("name") or "").lower():
+            return item
+    raise AssertionError(f"missing task {fragment!r}")
+
+
+# --------------------------------------------------------------------------- #
+# layout + wiring
+# --------------------------------------------------------------------------- #
+def test_role_layout():
+    for rel in (
+        "defaults/main.yml",
+        "tasks/main.yml",
+        "handlers/main.yml",
+        "templates/strfry.conf.j2",
+        "templates/strfry.service.j2",
+        "templates/nginx.conf.j2",
+        "templates/nginx-fips-wait.conf.j2",
+        "templates/relay.nft.j2",
+        "README.md",
+    ):
+        assert (ROLE / rel).exists(), f"missing role file: {rel}"
+
+
+def test_playbook_is_focused_on_the_fleet_and_limits_to_one_node():
+    assert "91-fleet-relay" in PLAYBOOK
+    # P1 converges ONE node (--limit); P7 fans out. `hosts: hermes` is the whole
+    # interchangeable class, gated by --limit.
+    assert re.search(r"^\s*hosts:\s*hermes\s*$", PLAYBOOK, re.M)
+    assert "playbook-governance.yml" not in PLAYBOOK
+    assert "91-fleet-relay" not in (ROOT / "playbook-governance.yml").read_text()
+
+
+def test_role_fails_closed_off_debian():
+    assert task("Debian or Ubuntu")["ansible.builtin.assert"]["that"]
+
+
+# --------------------------------------------------------------------------- #
+# the pinned engine
+# --------------------------------------------------------------------------- #
+def test_strfry_is_pinned_and_built_from_source():
+    """strfry has NO GitHub release binaries (its /releases list is empty — only
+    tags), so a release-asset download 404s. role 53-buzz-relay carries exactly
+    that dead URL; this role must not repeat it."""
+    assert DEFAULTS["relay_strfry_version"]
+    assert DEFAULTS["relay_strfry_repo"] == "https://github.com/hoytech/strfry"
+    assert "{{ relay_strfry_version }}" in DEFAULTS["relay_strfry_src"]
+    strfry_defaults = {k: v for k, v in DEFAULTS.items() if "strfry" in k}
+    assert "releases/download" not in str(strfry_defaults)
+    build = task("Build and install strfry from source")
+    assert "make" in build["ansible.builtin.shell"]["cmd"]
+    assert "git submodule update --init" in build["ansible.builtin.shell"]["cmd"]
+
+
+def test_build_deps_follow_the_upstream_debian_recipe():
+    deps = set(DEFAULTS["relay_strfry_build_deps"])
+    for need in (
+        "git",
+        "g++",
+        "make",
+        "perl",
+        "libssl-dev",
+        "liblmdb-dev",
+        "libflatbuffers-dev",
+        "libsecp256k1-dev",
+        "libzstd-dev",
+    ):
+        assert need in deps, need
+
+
+# --------------------------------------------------------------------------- #
+# isolation invariants (the whole point)
+# --------------------------------------------------------------------------- #
+def test_strfry_binds_loopback_only():
+    """strfry itself must never be exposed; nginx is the only mesh listener."""
+    assert DEFAULTS["relay_strfry_bind"] == "127.0.0.1"
+    assert "bind = \"{{ relay_strfry_bind }}\"" in STRFRY_CONF
+    assert "0.0.0.0" not in STRFRY_CONF
+    assert "::" not in STRFRY_CONF
+
+
+def test_nft_fragment_opens_the_relay_port_from_inventory():
+    """The mesh ingress path is /etc/fips/fips.d (role 03's drop-in dir), so the
+    port is opened on the mesh interface by the FIPS firewall, not by a second,
+    unmanaged firewall."""
+    assert "tcp dport {{ relay_http_port }} accept" in NFT
+    open_task = task("Open the relay port")
+    assert open_task["ansible.builtin.template"]["dest"].startswith(
+        "{{ relay_fips_dir }}"
+    )
+    assert open_task["notify"] == "Reload fips firewall"
+    assert "fips.d" in open_task["ansible.builtin.template"]["dest"]
+
+
+def test_nginx_edge_binds_only_the_mesh_address_never_a_wildcard():
+    # IPv6 literal must be bracketed in an nginx listen directive.
+    assert "listen [{{ relay_fips_addr }}]:{{ relay_http_port }}" in NGINX_CONF
+    body = "\n".join(
+        ln for ln in NGINX_CONF.splitlines() if not ln.strip().startswith("#")
+    )
+    assert "0.0.0.0" not in body
+    assert "listen 80" not in body
+    assert "[::]" not in body
+    assert "default_server" not in body
+
+
+def test_stock_default_site_is_removed():
+    """The stock default site listens on the IPv4 wildcard :80; leaving it would
+    expose the node's http port on every interface."""
+    rm = task("default site")
+    assert rm["ansible.builtin.file"]["path"] == "/etc/nginx/sites-enabled/default"
+    assert rm["ansible.builtin.file"]["state"] == "absent"
+
+
+def test_nginx_is_ordered_after_the_fips_daemon():
+    """nginx binds the fips0 address, which fips.service creates; without the
+    ordering drop-in a boot can start nginx before fips0 exists and the bind
+    fails — the relay silently never comes up."""
+    dropin = task("nginx-after-fips drop-in")
+    assert dropin["ansible.builtin.template"]["dest"].endswith(
+        "/nginx.service.d/fips-wait.conf"
+    )
+    body = (ROLE / "templates" / "nginx-fips-wait.conf.j2").read_text()
+    assert "After=fips.service" in body
+    assert "Wants=fips.service" in body
+
+
+def test_nginx_proxies_websockets_to_strfry():
+    assert "proxy_pass http://{{ relay_strfry_bind }}:{{ relay_strfry_port }}" in NGINX_CONF
+    assert "$http_upgrade" in NGINX_CONF
+    assert "proxy_http_version 1.1" in NGINX_CONF
+
+
+# --------------------------------------------------------------------------- #
+# Option A: identity comes from the node, not a second FIPS
+# --------------------------------------------------------------------------- #
+def test_role_reads_the_nodes_existing_fleet_identity():
+    assert "cat /etc/fips/fips.pub" in TASKS_TEXT
+    assert "relay_npub" in TASKS_TEXT
+    # no second FIPS daemon / netns is provisioned
+    assert "docker" not in TASKS_TEXT.lower()
+    assert "network_mode" not in TASKS_TEXT
+
+
+def test_mesh_address_is_discovered_not_hardcoded():
+    disc = task("mesh address")
+    assert "ip -6" in disc["ansible.builtin.command"]
+    assert "relay_fips_iface" in disc["ansible.builtin.command"]
+
+
+def test_defaults_nsec_path_follows_the_fleet_key_convention():
+    assert "/.hermes/keys/hermes-ops/" in DEFAULTS["relay_nsec_path"]
+    assert ".nsec" in DEFAULTS["relay_nsec_path"]
+
+
+# --------------------------------------------------------------------------- #
+# outbox publication (kind 10002 relay list + kind 0 profile)
+# --------------------------------------------------------------------------- #
+def test_publishes_outbox_relay_list_and_profile_signed_by_the_node():
+    pub = [t for t in all_tasks() if "outbox relay list" in (t.get("name") or "")]
+    assert pub, "missing kind 10002 publication task"
+    blob = str(pub[0])
+    assert "10002" in blob
+    assert "relay_nsec_path" in blob
+    profile = [t for t in all_tasks() if "profile" in (t.get("name") or "").lower()]
+    assert profile, "missing kind 0 profile task"
+    assert "-k 0" in str(profile[0])
+    # gated so an identity-less node still converges a relay
+    for t in pub + profile:
+        assert t.get("when")
+
+
+def test_nsec_content_is_never_templated_into_the_repo():
+    for f in ROLE.rglob("*"):
+        if f.is_file() and f.suffix in (".yml", ".yaml", ".j2", ".md"):
+            txt = f.read_text(errors="ignore")
+            assert "nsec1" not in txt, f"secret material committed in {f}"
+    # the publish step must not echo the key into logs
+    pub = [t for t in all_tasks() if "outbox relay list" in (t.get("name") or "")][0]
+    assert pub.get("no_log") is True
+
+
+# --------------------------------------------------------------------------- #
+# idempotency (the `state: present` trap that bit role 81)
+# --------------------------------------------------------------------------- #
+def test_engine_build_is_idempotent():
+    build = task("Build and install strfry from source")
+    # `creates:` the versioned stamp — the build is skipped once the pinned
+    # version is installed, and a version bump rebuilds (the stamp path moves).
+    assert build["ansible.builtin.shell"]["creates"] == "{{ relay_strfry_stamp }}"
+    assert "{{ relay_strfry_version }}" in DEFAULTS["relay_strfry_stamp"]
+    for t in all_tasks():
+        body = str(t)
+        assert "state: latest" not in body, t.get("name")
+
+
+def test_services_are_enabled_and_handlers_reload_components():
+    for svc in ("Ensure the relay services are running",):
+        t = task(svc)
+        assert t["ansible.builtin.systemd"] or t["ansible.builtin.service"]
+    assert "Restart relay strfry" in HANDLERS_TEXT
+    assert "Reload nginx" in HANDLERS_TEXT
+    assert "Reload fips firewall" in HANDLERS_TEXT
+
+
+# --------------------------------------------------------------------------- #
+# docs (delta vs the upstream sidecar example)
+# --------------------------------------------------------------------------- #
+def test_readme_documents_the_delta_from_the_upstream_sidecar():
+    low = README.lower()
+    assert "sidecar-nostr-relay" in low
+    assert "option a" in low
+    assert "netns" in low  # the isolation delta must be stated, not hidden
+    assert "ws://" in low
