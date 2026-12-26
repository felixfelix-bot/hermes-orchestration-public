#!/bin/sh
# One-shot ops follow-up delivered by Hermes cron (no-agent).
cat <<'EOF'
Ops follow-up — tollgate-client dedicated session — 2026-11-01 10:00 CET

Bootstrap a dedicated session (author in a worktree, not the dirty primary):
  cd ~/worktrees/tollgate-client-safe-foreground   # branch pr/android-safe-foreground
  git fetch origin && git status -sb
  opencode
  Prompt: "Read REPORT.md, docs/budget-store.md, docs/durable-send-state.md and
  the draft PR #1 body. Verify the PR head, decide the remaining gate/review
  evidence, and land the next scoped change. Do not enable auto-buy or real
  payments. Use this worktree, not ~/repos/tollgate-client."

Context:
- Repo: https://github.com/example-user/tollgate-client (public, default main)
- Draft PR #1: feat: client payment-safety foundation (discovery-only Android)
  head 920a462, mergeable, state OPEN, isDraft true.
- PR body states outstanding: independent-context reviews exist but reviewer
  family is undisclosed; CI/release gates remain outstanding; exact APK device
  evidence covers earlier d801a3f on node-f, NOT the current head or node-b; no
  production token validation/vault integration, no auto-buy enablement, no
  real-payment readiness.
- Local: ~/repos/tollgate-client main is DIRTY (android/AndroidManifest.xml,
  android/java/dev/tollgate/client/TollgateService.java). Do not author there.
- Worktrees: tollgate-client-safe-foreground (PR head), budget-store,
  budget-crash, send-state, send-terminal-race, token-vault, pr1-device.
- Docs: REPORT.md, docs/budget-store.md, docs/durable-send-state.md.
- Verify:
    gh pr view 1 --repo example-user/tollgate-client
    gh pr checks 1 --repo example-user/tollgate-client
    git -C ~/worktrees/tollgate-client-safe-foreground log --oneline -5
- Guardrails: no auto-buy, no real payments, no force-push; keep ONE open PR
  (D-116). If the head moved, re-read the diff before claiming completion.
EOF
