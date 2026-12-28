---
name: tooling
description: "Central tooling knowledge base index. Before choosing a tool or model, read ~/tooling-docs/INDEX.md and the relevant tool doc. Always honor ~/tooling-docs/OPERATOR.md. Propose edits to tooling-docs via the retrospective, never act silently."
version: 1.0.0
author: hermes-orchestration
license: MIT
tags: [tooling, preferences, propagation, standards]
---

# tooling — know the operator's preferred tools

The operator maintains a **central tooling KB** at `~/tooling-docs` (symlinked into
your profile). It is the single source of truth for *which tools, used how*, so you
never have to re-ask.

## Before any non-trivial task
1. Read `~/tooling-docs/OPERATOR.md` (standing preferences: models, harnesses, no-KYC, comms).
2. Match your job to a tool via `~/tooling-docs/INDEX.md`, then read that tool's doc for correct usage + gotchas.

## Key standing rules (summary — see OPERATOR.md for full)
- **Default model: glm-5.2 (z.ai).** Cascade tiers (S→A→B) to save tokens; opus-class sparingly.
- **Harness:** OpenCode (typed/compiled) or Pi (dynamic), per-task. **Reject OMO.**
- **grill-me** every complex plan before building.
- **Know all z.ai capabilities** (`zai-capabilities.md`) and use them as required.
- **Never burn tokens on low-value work**; respect throttled dispatch, dormancy, `pending` states.
- **No KYC** (JMP/Cashu/Boltz/Nostr). **No /tmp worktrees or profiles.**
- **Reach me on Signal**; **CET schedules**; **propose→approve** for config/infra changes.

## Updating tooling-docs
If you find a better tool/usage, **propose** an edit (via the weekly retrospective) — do not change behavior silently.
