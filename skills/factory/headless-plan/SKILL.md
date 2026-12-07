---
name: headless-plan
description: Curated headless codebase grounding and design planning distilled from pstack's how and architect skills for factory full-plan jobs.
---

# Headless plan

Produce a grounded, minimal implementation plan that a builder can execute cleanly in one pass without surprises.

## Grounding

1. Read the ticket's acceptance criteria, `Touches:`, and anchors first.
2. Verify every file path, symbol, type, schema, and caller directly in the codebase (`file:line`). Never invent or guess an API or path.
3. For narrow scopes (<=5 files or one subsystem), explore directly in one pass without spawning sub-agents.
4. For cross-cutting scopes spanning >5 files or multiple subsystems, you may fan out read-only explorers (`how explorer` model line) across 2-4 disjoint angles to gather `file:line` facts and invariants, then synthesize the design yourself.

## Design

- Name the **data shape, module ownership, invariants, and riskiest unknown** up front.
- Compare 1-2 concrete design options in plain text when a real tradeoff exists, and pick the simplest shape that preserves repo invariants. Never run interactive `arena` bakeoffs.
- Check the repo's `plan:` line-count and criterion-count caps. If the padded estimate exceeds the cap, split the work into independently landable slices rather than shipping an oversized PR.
- Map every `ac-<n>` to its exact verification command or live QA journey before posting the `plan` handoff.
