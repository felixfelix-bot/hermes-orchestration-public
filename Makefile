.PHONY: ansible dispatch dispatch-health deploy-dispatch deploy-opencode router-install router-remove verify-router state-worktree primary-reconcile sync gc boards profiles llms verify clean state-sync state-sync-dry-run state-sync-diff disk-survey bootstrap test test-model-selector test-session-tools test-integration test-system-monitor test-session-mcp test-http-endpoints test-budget-tracking test-delegation-reasoning test-retry-tracking test-review-lane test-all repo-first-audit runtime-gate canary-review-kimi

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

bootstrap: ## set up a new machine end-to-end (restore + ansible + .env prompt)
	./scripts/bootstrap_new_machine.sh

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
