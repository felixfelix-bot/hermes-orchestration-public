#!/bin/sh
# One-shot ops follow-up delivered by Hermes cron (no-agent).
cat <<'EOF'
Ops follow-up — cold cross-family review of the 2026-10-30 remediation — 2026-11-02 09:00 CET

Bootstrap a dedicated session:
  cd ~/hermes-orchestration
  git pull --ff-only origin master
  opencode
  Prompt: "Perform a cold cross-family review of the 2026-10-30 remediation
  merges (#1170-#1177). Publish the verdict to the relevant PRs, cite
  reviewer_model, and record any follow-up. Do not re-run destructive
  actions. Read docs/plans/checkin-2026-10-30-remediation.md first."

Context:
- Merged PRs:
    #1170 43297394  check-in items, reminders, board desired-state, drift adoption
    #1171 63407755  graphify optional/check-mode fix
    #1172 7928e785  focused remediation playbook
    #1173 f06852c2  focused playbook cron_hermes_home
    #1174 01f3bf36  role 20 heartbeat units are template-owned
    #1175 ec027093  peak_schedule rendered/live-refreshed
    #1176 5c046dd0  session_hygiene_report.py missing import sys
    #1177 d64de9a4  final evidence
- The original review was same-family and explicitly caveated:
  "cross-family review (D-128 section 4) was not performed".
- Reviewer family MUST differ from the author family; use tier/review-* and
  cite reviewer_model in the published verdict.
- Focus: drift adoption (state-db branches), roles 20/26, board desired-state,
  session-hygiene import, and the reminder registration.
- Tools: gh pr view, scripts/fleet/review_fetch.py,
  scripts/governance/reviewer_family_check.py.
EOF
