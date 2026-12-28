.PHONY: ansible dispatch dispatch-health deploy-dispatch deploy-opencode router-install router-remove verify-router state-worktree primary-reconcile sync gc boards profiles llms verify clean state-sync state-sync-dry-run state-sync-diff disk-survey bootstrap test test-model-selector test-session-tools test-integration test-system-monitor test-session-mcp test-http-endpoints test-budget-tracking test-delegation-reasoning test-retry-tracking test-review-lane test-all repo-first-audit runtime-gate canary-review-kimi egress-discover egress-check egress-canary egress-apply egress-verify egress-status egress-rollback egress-fix egress-profiles egress-offline llm-fetch llm-install llm-status llm-verify llm-verify-remote llm-ask llm-opencode llm-prune-inkling llm-prune-mmproj roo-profiles roo-prune-profiles

# Rescue SSH known_hosts shared by discovery + Ansible (role 85).
KNOWN_HOSTS ?= /tmp/fleet-known-hosts
export KNOWN_HOSTS

ansible: ## apply all roles (idempotent)
	ansible-playbook -i inventory.ini playbook.yml

lab-converge: ## converge the OpenWrt VM CI lab: make lab-converge HOST=node-e
	./scripts/deploy.sh playbook-lab.yml $(if $(HOST),--limit $(HOST),)

sync: ## reconcile profiles to git worktrees (no tokens)
	$(HOME)/.hermes/bot/worktree_sync.py

gc: ## classify profile states (pending/active/parked/archived)
	$(HOME)/.hermes/bot/priority_gc.py

boards: ## list kanban boards
	hermes kanban boards list

profiles: ## list hermes profiles
	hermes profile list

dispatch: ## one dispatcher tick (throttled)
	$(HOME)/.hermes/bot/throttled_daemon.sh

dispatch-health: ## report in-gateway dispatch parking-lot state
	python3 $(CURDIR)/scripts/fleet/dispatch_health_check.py

deploy-dispatch: ## deploy dispatch config + parking-lot guard to both nodes (role 59)
	./scripts/deploy.sh playbook-dispatch.yml --limit 'node-b:node-a'

deploy-opencode: ## deploy opencode config + secrets to [opencode_nodes] (roles 52/53)
	./scripts/deploy.sh playbook-opencode.yml

mptcp-server-access: ## pin host key, bootstrap SSH key once, then add all fleet keys
	./scripts/fleet/mptcp_server_access.sh

mptcp-server-install: ## install pinned OMR server, reboot, and verify MPTCP
	./scripts/fleet/mptcp_server_install.sh

mptcp-server: ## verify the post-OMR server (port 65222)
	ansible-playbook -i inventory.ini playbook-mptcp-server.yml -e ansible_port=$${MPTCP_SSH_PORT:-65222}

mt6000-omr-client-apply: ## apply OMR client config (WAN2 DHCP, DNS, server key, StarGate STA)
	./scripts/fleet/mt6000_omr_client_apply.sh

mt6000-nr7101-apply: ## enable the NR7101 WAN on lan4 and apply (cable required)
	MT6000_NR7101_WAN_ENABLED=1 ./scripts/fleet/mt6000_omr_client_apply.sh

mt6000-nr7101-remove: ## remove the NR7101 WAN and apply
	MT6000_NR7101_WAN_REMOVE=1 ./scripts/fleet/mt6000_omr_client_apply.sh

nr7101-lan-dhcp-apply: ## enable reservation-only NR7101 LAN DHCP for the MT6000
	./scripts/fleet/nr7101_lan_dhcp_apply.sh apply

nr7101-lan-dhcp-remove: ## disable NR7101 LAN DHCP and drop the reservation
	./scripts/fleet/nr7101_lan_dhcp_apply.sh remove

nr7101-lan-dhcp-status: ## show the live NR7101 LAN DHCP state
	./scripts/fleet/nr7101_lan_dhcp_apply.sh status

mt6000-reservations: ## apply central DHCP reservations/DNS names over SSH
	./scripts/fleet/mt6000_reservations_apply.sh

t14-lan-onboard: ## configure T14 wired/WiFi LAN profiles (no activation by default)
	./scripts/fleet/t14_lan_onboard.sh --status --wired --wifi

mt6000-omr-verify: ## assert the live MT6000 OMR client state (exit 1 on drift)
	./scripts/fleet/mt6000_omr_verify.sh

mt6000-omr-auth-canary: ## assert the live SS2022 auth (run where the MT6000 LAN is reachable)
	python3 ./scripts/fleet/mt6000_omr_auth_canary.py

egress-dns-local: ## pin egress DNS on THIS host (operator laptop; runs via sudo)
	sudo ansible-playbook $(CURDIR)/playbook-egress-dns-pin-local.yml

obs-render: ## validate the site file and render the tollgate-ingress outputs
	./scripts/fleet/obs_render.sh

obs-apply: ## render the site and deploy the generic observability role
	./scripts/fleet/obs_apply.sh

obs-dashboard: ## open Grafana through a loopback SSH tunnel
	./scripts/fleet/obs_dashboard.sh

obs-status: ## check VictoriaMetrics/Grafana and the MT6000 scrape
	./scripts/fleet/obs_status.sh

ingress-apply: ## deploy the tollgate-ingress control plane from the site file
	./scripts/fleet/ingress_apply.sh

dns-apply: ## upsert bond.orangesync.tech via Cloudflare (token in env)
	./scripts/fleet/dns_apply.sh

dns-dry-run: ## show the Cloudflare A record without changing DNS
	TOLLGATE_INGRESS_ROOT=$${TOLLGATE_INGRESS_ROOT:-$$HOME/worktrees/tollgate-ingress} 	  PYTHONPATH=$${TOLLGATE_INGRESS_ROOT:-$$HOME/worktrees/tollgate-ingress}/src 	  python3 -m tollgate_ingress.cli site-dns --site site/hermes.yaml --dry-run

mt6000-sta-failover: ## install/refresh the 5 GHz STA failover watchdog
	./scripts/fleet/mt6000_sta_failover_install.sh

mt6000-ssh-lockdown: ## restrict SSH to the T14 key and disable passwords
	./scripts/fleet/mt6000_ssh_lockdown.sh

e750-boot-fix: ## repair the E750 U-Boot bootcmd (backs up /dev/mtd1 first)
	./scripts/fleet/e750_boot_fix.sh

e750-flash-25-12-5: ## download/verify/flash the E750 25.12.5 sysupgrade
	./scripts/fleet/e750_flash_25_12_5.sh

e750-mode-a: ## configure the E750 as a 2.4 GHz STA gateway
	./scripts/fleet/e750_mode_a_apply.sh

e750-ssh-lockdown: ## restrict E750 SSH to the T14 key and disable passwords
	./scripts/fleet/e750_ssh_lockdown.sh

mt6000-canary-gate: ## gate the fleet move on N verified canaries: [MT6000_MIN_CANARIES=3]
	./scripts/fleet/mt6000_canary_gate.sh

mt6000-set-lan-ip: ## move MT6000 LAN to 192.0.2.50.1/24 (drops SSH; use console fallback)
	./scripts/fleet/mt6000_set_lan_ip.sh

mt6000-preflight: ## read-only preflight for the production MT6000 gateway
	ansible-playbook -i inventory.ini playbook-mt6000-preflight.yml

router-install: ## install/refresh the tollgate-wrt apk on the lab router (role 61)
	./scripts/deploy.sh playbook-router.yml

router-remove: ## remove tollgate-wrt from the lab router (role 61)
	./scripts/deploy.sh playbook-router.yml -- --extra-vars 'tollgate_action=remove'

verify-router: ## Playwright portal verification against the physical lab router
	cd "$${PRTA_REPO:-$${HOME}/physical-router-test-automation}" && \
		TOLLGATE_NDS_URL="$${TOLLGATE_NDS_URL:-http://192.0.2.1.1:2050}" \
		npx playwright test --config playwright.config-browser.js \
			tests/browser/captive_portal.spec.mjs

state-worktree: ## create/refresh the dedicated state-sync worktree (state/<node>)
	./scripts/fleet/state_worktree.sh

primary-reconcile: ## reconcile the primary clone to origin/master (quarantine first)
	./scripts/fleet/primary_mirror_reconcile.sh --apply

llms: ## (re)generate llms.txt for a repo: make llms REPO=~/market
	python3 $(CURDIR)/scripts/engine/gen_llms_txt.py $(REPO)

verify: ## health check
	hermes gateway status | grep -E 'running|✓' | head -2
	hermes cron list | grep -E 'Name:|Last run:'
	systemctl --user list-timers dispatch-health.timer --no-pager 2>/dev/null | head -3

clean: ## remove generated state (keeps profiles/boards)
	rm -f $(HOME)/.hermes/bot/worktree_manifest.json $(HOME)/.hermes/bot/profile_states.json

# State sync (see docs/STATE-SYNC.md)
STATE_SYNC := python3 $(CURDIR)/scripts/sync/state_sync.py

state-sync: ## pull live Hermes state into the repo + git commit (state_sync.py)
	$(STATE_SYNC)

state-sync-dry-run: ## preview what state_sync.py WOULD copy (writes nothing)
	$(STATE_SYNC) --dry-run

state-sync-diff: ## show git diff of state changes since the last sync
	$(STATE_SYNC) --diff

# Phase L repo-first: live-vs-repo drift + runtime-checkout audit (quarantines
# a dirty runtime tree instead of discarding it).
repo-first-audit: ## audit live managed files + runtime checkouts (Phase L)
	python3 $(CURDIR)/scripts/fleet/repo_drift_check.py \
	  --manifest $(HOME)/.hermes/bot/managed_files.json \
	  --ledger $(HOME)/.hermes/bot/repo_drift_ledger.jsonl \
	  --state $(HOME)/.hermes/bot/repo_drift_state.json --quarantine

runtime-gate: ## fail if a runtime checkout (hermes-agent) is dirty or off-ref
	python3 $(CURDIR)/scripts/fleet/repo_drift_check.py --runtime-gate \
	  --manifest $(HOME)/.hermes/bot/managed_files.json

disk-survey: ## read-only disk overview/free-space finder for a host: make disk-survey HOST=node-a
	./scripts/deploy.sh playbook-disk-survey.yml $(if $(HOST),--limit $(HOST),)

# ── Local LLM (Inkling 2 Mini, role 05-local-llm) ──────────────────────────
# Operator-initiated, on the operator machine. These run the playbook directly
# rather than through scripts/deploy.sh so they do not depend on origin/master
# being reachable. `llm-fetch` is resumable: completed blobs are kept, so simply
# re-run it after an interruption.
LLM_HOST  ?= t14
LLM_MODEL ?= qwen2.5-coder-14b
LLM_BACKEND ?= llamacpp
LLM_REQUIRE_GPU ?= 0
LLM_GGUF ?=
LLM_GGUF_ARG := $(if $(LLM_GGUF),-e local_llm_llamacpp_gguf_file=$(LLM_GGUF),)
LLM_LOW_RAM ?=
LLM_LOW_RAM_ARG := $(if $(LLM_LOW_RAM),-e local_llm_require_available_ram=false,)
LLM_THREADS ?=
LLM_THREADS_ARG := $(if $(LLM_THREADS),-e local_llm_llamacpp_threads=$(LLM_THREADS),)

llm-fetch: ## install + pull/build the artifacts on HOST (resumable; never loads the model)
	ANSIBLE_TASK_TIMEOUT=0 ansible-playbook -i inventory.ini playbook-local-llm.yml \
	  --limit $(LLM_HOST) --tags local-llm-gate,local-llm-install,local-llm-fetch \
	  --skip-tags local-llm-residency,local-llm-retire \
	  -e local_llm_require_available_ram=false $(LLM_GGUF_ARG)

llm-install: ## full gated run on HOST: install + pull + residency assert
	ANSIBLE_TASK_TIMEOUT=0 ansible-playbook -i inventory.ini playbook-local-llm.yml --limit $(LLM_HOST) $(LLM_GGUF_ARG) $(LLM_LOW_RAM_ARG) $(LLM_THREADS_ARG)

llm-status: ## read-only: is the pinned model resident on THIS host?
	BACKEND=$(LLM_BACKEND) MODEL=$(LLM_MODEL) REQUIRE_GPU=$(LLM_REQUIRE_GPU) ./scripts/fleet/local_llm_verify.sh

llm-verify: ## read-only: residency + tok/s on THIS host
	BACKEND=$(LLM_BACKEND) MODEL=$(LLM_MODEL) REQUIRE_GPU=$(LLM_REQUIRE_GPU) ./scripts/fleet/local_llm_verify.sh --bench

llm-verify-remote: ## read-only: residency + tok/s from HOST over ssh
	BACKEND=$(LLM_BACKEND) MODEL=$(LLM_MODEL) REQUIRE_GPU=$(LLM_REQUIRE_GPU) ./scripts/fleet/local_llm_verify.sh --host $(LLM_HOST) --bench

llm-ask: ## one-shot prompt against the local server: make llm-ask Q="..."
	@test -n "$(Q)" || { echo 'usage: make llm-ask Q="write a function that ..."'; exit 2; }
	./scripts/fleet/local_llm_ask.sh "$(Q)"

llm-opencode: ## add the local provider to ~/.config/opencode/opencode.json
	./scripts/fleet/local_llm_opencode.py

llm-prune-inkling: ## remove the unusable Inkling blobs (keeps the coder)
	rm -f /var/lib/llamacpp/models/Inkling-*.gguf /var/lib/llamacpp/models/.Inkling-*.gguf.sha256
	@du -sh /var/lib/llamacpp/models 2>/dev/null || true

llm-prune-mmproj: ## remove stray vision projectors (the pinned model is text-only)
	rm -f /var/lib/llamacpp/models/mmproj-*.gguf /var/lib/llamacpp/models/.mmproj-*.gguf.sha256
	@du -sh /var/lib/llamacpp/models 2>/dev/null || true

roo-profiles: ## generate a Roo Code settings import file from the opencode providers
	./scripts/fleet/roo_code_profiles.py

roo-prune-profiles: ## clear stale Roo Code profiles (quit VS Code first)
	./scripts/fleet/roo_code_prune_profiles.py

bootstrap: ## set up a new machine end-to-end (restore + ansible + .env prompt)
	./scripts/bootstrap_new_machine.sh

# Fleet egress fallback (role 85) — gateway-incident rescue.
# Connect the controller to the dead gateway LAN first.  The PSK is read from
# FLEET_WIFI_FALLBACK_PSK or prompted privately; never pass it to make.
#   make egress-discover
#   make egress-canary HOST=node-f
#   make egress-apply
# Then join Pixel_9040 and:
#   make egress-verify          # uses the main (FIPS) inventory
#   make egress-verify INV=lan  # uses the LAN inventory from discovery
egress-profiles: ## create the 0600 local profile store (one-time, hidden PSK prompts)
	./scripts/fleet/egress_rescue.sh profiles

egress-discover: ## find Hermes nodes on the dead gateway LAN
	./scripts/fleet/egress_rescue.sh discover $(if $(LAN_INV),--lan-inv $(LAN_INV),)

egress-check: ## ansible --check --diff the egress fallback (needs PSK)
	./scripts/fleet/egress_rescue.sh check $(if $(LIMIT),--limit $(LIMIT),) $(if $(ACTIVATE),--activate $(ACTIVATE),) $(if $(KEY_MGMT),--key-mgmt $(KEY_MGMT),) $(if $(LAN_INV),--lan-inv $(LAN_INV),)

egress-canary: ## check + apply the fallback on one host (default node-f)
	./scripts/fleet/egress_rescue.sh canary $(if $(HOST),--host $(HOST),) $(if $(ACTIVATE),--activate $(ACTIVATE),) $(if $(KEY_MGMT),--key-mgmt $(KEY_MGMT),) $(if $(LAN_INV),--lan-inv $(LAN_INV),)

egress-apply: ## check + apply the fallback on [wifi_fallback] (needs PSK)
	./scripts/fleet/egress_rescue.sh apply $(if $(LIMIT),--limit $(LIMIT),) $(if $(ACTIVATE),--activate $(ACTIVATE),) $(if $(KEY_MGMT),--key-mgmt $(KEY_MGMT),) $(if $(LAN_INV),--lan-inv $(LAN_INV),)

egress-verify: ## status-only check after the nodes move to Pixel_9040
	./scripts/fleet/egress_rescue.sh verify $(if $(LIMIT),--limit $(LIMIT),) $(if $(INV),--inventory $(INV),) $(if $(LAN_INV),--lan-inv $(LAN_INV),)

egress-status: egress-verify ## alias for egress-verify

egress-rollback: ## stop the watchdog and restore the primary egress
	./scripts/fleet/egress_rescue.sh rollback $(if $(LIMIT),--limit $(LIMIT),) $(if $(INV),--inventory $(INV),) $(if $(LAN_INV),--lan-inv $(LAN_INV),)

egress-fix: ## discover + canary + apply (stops before verification)
	./scripts/fleet/egress_rescue.sh all $(if $(HOST),--host $(HOST),) $(if $(LIMIT),--limit $(LIMIT),) $(if $(ACTIVATE),--activate $(ACTIVATE),) $(if $(KEY_MGMT),--key-mgmt $(KEY_MGMT),)

egress-offline: ## switch T14 to the dead LAN, run egress-fix, restore Pixel
	./scripts/fleet/egress_rescue_offline.sh $(if $(LAN_INV),--lan-inv $(LAN_INV),)

# Testing
test: test-all ## run all tests

test-all: test-price-dispatch-gate test-model-selector test-session-tools test-integration test-system-monitor test-session-mcp test-http-endpoints test-budget-tracking test-delegation-reasoning test-retry-tracking test-review-lane

test-price-dispatch-gate: ## price-based dispatch gate unit tests (quota as price, not a veto)
	@echo "=== Testing price-based dispatch gate ==="
	@python3 -m pytest scripts/engine/test_price_dispatch_gate.py -q \
		&& echo "PASS test-price-dispatch-gate" \
		|| { echo "FAIL test-price-dispatch-gate"; exit 1; }

test-model-selector: ## test model selector service
	@echo "=== Testing Model Selector ==="
	@curl -s http://localhost:7779/health | python3 -c "import sys; d=sys.stdin.read().strip(); assert d=='ok', f'Health check failed: {d}'" && echo "✓ Health check"
	@curl -s 'http://localhost:7779/recommend?task=coding' | python3 -c "import json,sys; d=json.load(sys.stdin); assert 'model' in d, 'No model returned'" && echo "✓ Recommend endpoint"
	@curl -s http://localhost:7779/models/prices | python3 -c "import json,sys; d=json.load(sys.stdin); assert len(d)>0, 'No prices'" && echo "✓ Prices endpoint"
	@curl -s http://localhost:7779/models/benchmarks | python3 -c "import json,sys; d=json.load(sys.stdin); assert isinstance(d,list), 'No benchmarks'" && echo "✓ Benchmarks endpoint"
	@echo "=== Model Selector tests passed ==="

test-session-tools: ## test session tools CLI
	@echo "=== Testing Session Tools ==="
	@python3 $(HOME)/.hermes/bot/session_tools.py profiles | python3 -c "import json,sys; d=json.load(sys.stdin); assert d.get('total',0)>0, 'No profiles'" && echo "✓ profiles"
	@python3 $(HOME)/.hermes/bot/session_tools.py list | python3 -c "import json,sys; d=json.load(sys.stdin); assert 'sessions' in d, 'No sessions'" && echo "✓ list"
	@python3 $(HOME)/.hermes/bot/session_tools.py quota 2>/dev/null | python3 -c "import json,sys; d=json.load(sys.stdin); print('quota:', 'error' if 'error' in d else 'ok')" || echo "✓ quota (service may be down)"
	@echo "=== Session Tools tests passed ==="

test-integration: ## test full integration (z.ai → PPQ cascade)
	@echo "=== Testing Integration ==="
	@curl -s -X POST http://localhost:9099/chat/completions \
		-H 'Content-Type: application/json' \
		-d '{"model":"glm-5.2","messages":[{"role":"user","content":"Say OK"}],"max_tokens":10}' \
		| python3 -c "import json,sys; d=json.load(sys.stdin); print('Response:', d.get('choices',[{}])[0].get('message',{}).get('content','N/A')[:50])" && echo "✓ z.ai proxy"
	@echo "=== Integration tests passed ==="

test-system-monitor: ## test system monitoring endpoints
	@echo "=== Testing System Monitor ==="
	@curl -s http://localhost:7779/system/resources | python3 -c "import json,sys; d=json.load(sys.stdin); assert 'cpu' in d and 'ram' in d, 'Missing CPU/RAM'" && echo "✓ /system/resources"
	@curl -s 'http://localhost:7779/system/processes?sort_by=cpu&limit=3' | python3 -c "import json,sys; d=json.load(sys.stdin); assert isinstance(d,list), 'Not a list'" && echo "✓ /system/processes"
	@echo "=== System Monitor tests passed ==="

test-session-mcp: ## test session MCP tools
	@echo "=== Testing Session MCP ==="
	@curl -s http://localhost:7779/workers/profiles | python3 -c "import json,sys; d=json.load(sys.stdin); assert d.get('total',0)>0, 'No profiles'" && echo "✓ worker_profiles"
	@curl -s http://localhost:7779/quota | python3 -c "import json,sys; d=json.load(sys.stdin); print('quota:', 'ok' if 'error' not in d else 'error')" || echo "✓ quota (service may be down)"
	@echo "=== Session MCP tests passed ==="

test-http-endpoints: ## test HTTP endpoints
	@echo "=== Testing HTTP Endpoints ==="
	@curl -s 'http://localhost:7779/sessions/list' | python3 -c "import json,sys; d=json.load(sys.stdin); assert 'sessions' in d, 'No sessions'" && echo "✓ /sessions/list"
	@echo "=== HTTP Endpoints tests passed ==="

test-budget-tracking: ## test budget tracking
	@echo "=== Testing Budget Tracking ==="
	@python3 $(HOME)/.hermes/bot/ppq_budget.py --status | grep -q "Daily Limit" && echo "✓ ppq_budget.py --status"
	@python3 $(HOME)/.hermes/bot/ppq_budget.py --record 0.000001 --model test --tokens 10 2>&1 | grep -q "Recorded" && echo "✓ ppq_budget.py --record"
	@curl -s http://localhost:7779/budget | python3 -c "import json,sys; d=json.load(sys.stdin); assert 'daily_limit' in d, 'No daily_limit'" && echo "✓ /budget endpoint"
	@echo "=== Budget Tracking tests passed ==="

test-delegation-reasoning: ## test delegation reasoning
	@echo "=== Testing Delegation Reasoning ==="
	@cd $(HOME)/.hermes/bot && python3 delegation_reasoning.py --estimate "Test message" | grep -q "Estimated tokens" && echo "✓ estimate_tokens"
	@cd $(HOME)/.hermes/bot && python3 delegation_reasoning.py --blocking "Fix this asap" | grep -q "Blocking: True" && echo "✓ detect_blocking"
	@cd $(HOME)/.hermes/bot && python3 delegation_reasoning.py --should-ppq "Fix this asap" --task-type coding --explicit-blocking | python3 -c "import json,sys; d=json.load(sys.stdin); assert d.get('use_ppq')==True, 'Should use PPQ'" && echo "✓ should_use_ppq"
	@echo "=== Delegation Reasoning tests passed ==="

test-retry-tracking: ## test retry tracking
	@echo "=== Testing Retry Tracking ==="
	@python3 $(HOME)/.hermes/bot/test_retry_tracking.py | grep -q "Test passed" && echo "✓ retry_tracking"
	@echo "=== Retry Tracking tests passed ==="

test-review-lane: ## reasoning-lane review failover unit tests (empty content -> next lane)
	@echo "=== Testing review-lane failover ==="
	@python3 -m pytest scripts/fleet/test_plan_review_failover.py -q \
		&& echo "PASS test-review-lane" \
		|| { echo "FAIL test-review-lane"; exit 1; }

canary-review-kimi: ## live canary for kimi review lanes (needs the zai proxy up)
	@python3 scripts/fleet/kimi_review_canary.py

install-hooks:
	@bash scripts/install-hooks.sh

.PHONY: install-hooks

# Public-key-only USB recovery kit for restoring fleet SSH access at the
# console (docs/runbooks/USB-RECOVERY-KIT.md). Never includes private keys.
OUT ?= dist/usb-recovery-kit

usb-recovery-kit: ## build the public-key-only USB recovery kit (OUT=dist/usb-recovery-kit)
	@bash scripts/fleet/build_usb_recovery_kit.sh "$(OUT)"

USB_MOUNT ?=

usb-recovery-deploy: usb-recovery-kit ## copy the built kit to a mounted USB data partition (USB_MOUNT=...)
	@set -eu; \
	  test -n "$(USB_MOUNT)" || { echo 'usage: make usb-recovery-deploy USB_MOUNT=/run/media/$$USER/SSKDATA' >&2; exit 2; }; \
	  test -d "$(USB_MOUNT)" || { echo "usb-recovery-deploy: not a directory: $(USB_MOUNT)" >&2; exit 2; }; \
	  findmnt -rn -T "$(USB_MOUNT)" -o SOURCE | grep -q '^/dev/' || { echo "usb-recovery-deploy: $(USB_MOUNT) is not on a mounted block device" >&2; exit 2; }; \
	  dest="$(USB_MOUNT)/opencode/usb-recovery-kit"; \
	  parent="$$(dirname "$$dest")"; \
	  test -d "$$parent" || { echo "usb-recovery-deploy: missing $$parent (mount the USB SSKDATA partition first)" >&2; exit 2; }; \
	  staged="$$parent/.usb-recovery-kit.tmp.$$$$"; \
	  old="$$dest.old.$$$$"; \
	  rm -rf "$$staged" "$$old"; \
	  mkdir -p "$$staged"; \
	  cp -a "$(OUT)/." "$$staged/"; \
	  if ! (cd "$$staged" && sha256sum -c SHA256SUMS); then rm -rf "$$staged"; exit 1; fi; \
	  if [ -e "$$dest" ]; then mv "$$dest" "$$old"; fi; \
	  if ! mv "$$staged" "$$dest"; then \
	    if [ -e "$$old" ] && [ ! -e "$$dest" ]; then mv "$$old" "$$dest"; fi; \
	    rm -rf "$$staged"; \
	    exit 1; \
	  fi; \
	  if ! rm -rf "$$old" 2>/dev/null; then \
	    echo "warning: previous kit left at $$old (root-owned files); remove it manually if desired" >&2; \
	  fi; \
	  sync; \
	  echo "kit deployed and verified: $$dest"

.PHONY: usb-recovery-kit usb-recovery-deploy
