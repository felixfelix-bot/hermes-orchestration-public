#!/bin/sh
# One-shot ops follow-up delivered by Hermes cron (no-agent).
cat <<'EOF'
Ops follow-up — full playbook blocker: 07-agentmemory — 2026-10-31 10:00 CET

Bootstrap a dedicated session:
  cd ~/hermes-orchestration
  git pull --ff-only origin master
  opencode
  Prompt: "Investigate why the full playbook.yml converge fails at role
  07-agentmemory. Verify the current task, reproduce the async timeout, and
  propose a minimal fix or a safe skip. Read
  docs/plans/checkin-2026-10-30-remediation.md first. Do not disable the role
  silently; record the fix and a live read-back."

Context:
- Failure observed 2026-10-30: TASK [07-agentmemory : Install agentmemory
  (npm global, user-local prefix)] -> async task did not complete within
  180s. The full playbook aborts after role 06-graphify.
- File: roles/07-agentmemory/tasks/main.yml
- The task installs agentmemory via npm with a user-local prefix and uses
  async + poll. The install is optional for the check-in remediation.
- Workaround in use: playbook-checkin-remediation.yml converges roles
  18/20/23/26/29/57 + 55 without roles 05/06/07.
- Candidate fixes: raise the async/poll bound for slow npm, make the install
  non-fatal and report clearly, pin a prebuilt install, or add a check-mode
  guard. Pick the smallest change that keeps the role honest.
- Verify: scripts/deploy.sh playbook.yml --check (or the converge queue) and
  read back the role result. Do not bypass the preflight permanently.
EOF
