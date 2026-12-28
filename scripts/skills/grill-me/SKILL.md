---
name: grill-me
description: "Adversarial planning gate. Interrogate a plan before building: surface assumptions, edge cases, architecture risks, and test strategy, then write ROADMAP.md and wait for approval. Auto-run on complex plans; on-demand for high-stakes changes."
version: 1.0.0
author: hermes-orchestration
license: MIT
tags: [planning, review, architecture, red-team, roadmap]
---

# grill-me — planning / red-team

Use this **before any complex build** (automatic) or **on high-stakes / on-demand changes**.

## You MUST, when grilling:
1. **Refuse to write or edit code** during the grill phase.
2. **Interrogate the plan** and surface, explicitly:
   - hidden assumptions and invariants
   - edge cases, failure modes, concurrency / data-race risks
   - architectural misalignment and reuse opportunities (check other worktrees/`llms.txt`)
   - test strategy and acceptance criteria
   - security / operational impact
3. **Write `ROADMAP.md`** at the repo root: decisions, acceptance criteria, ordered pseudo-steps, open questions.
4. **Stop and wait for operator approval** (propose → approve). Do not proceed to build until approved.

## Cross-harness brainstorming (second flavor)
For high-stakes plans, ALSO run the plan through **Pi's grill-me** (`pi --print` with the grill-me extension) as a second opinion. Collect the questions/holes it raises and append a `## Pi grill-me questions` section to ROADMAP.md, then surface them to the operator. Pi critiques; it does not build.

## Handoff
Once `ROADMAP.md` is approved, hand off to the build with the chosen harness (OpenCode for typed/compiled, Pi for dynamic — see harness-routing). The build reads ROADMAP.md.

## Do NOT
- Skip the grill for "obvious" complex changes.
- Edit code while grilling.
- Proceed without an approved ROADMAP.md for complex work.
