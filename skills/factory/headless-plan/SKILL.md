---
name: headless-plan
description: Task-specialized codebase grounding and design planning for factory full-plan jobs.
---

# Headless plan

Produce a grounded, minimal plan a builder can execute in one pass. Plan caps, split syntax, and handoff mechanics live in the brief.

## Grounding

1. Start from the criteria, `Touches:`, and anchors. Verify every path, symbol, schema, and caller in source (`file:line`); never guess.
2. **Scoped fixes (`<=5` files or one subsystem):** read only named `Touches:`, failure sites, and direct callers/tests—skip unrelated codebase discovery and sub-agents. This takes precedence over step 3.
3. **Other scopes (`>5` files across multiple subsystems):** when step 2 does not apply, you may fan out read-only explorers (`how explorer` model line) across 2-4 disjoint angles for `file:line` facts and invariants, then synthesize.

## Design

- Name the **data shape, module ownership, invariants, and riskiest unknown** up front. Compare 1-2 options in plain text when a real tradeoff exists; never run interactive `arena` bakeoffs.
- Map each `ac-<n>` to the verification method for its `Type:`:
  - **bug-fix:** failing-then-passing regression test or real-surface before/after repro.
  - **perf-issue:** reproducible before/after workload measurement (latency, allocations, query/IO count).
  - **feature:** boundary/behavior tests plus real-artifact or live QA journey check.
  - **refactoring:** pinned behavior or snapshot tests confirming unchanged behavior.
- For pure deletions (retired tests, dead code), put `Deletions: <n>` directly under `Estimate:` (0.1x weight before padding).
- A split part may set `Risk: low` or `Risk: high`; a high-risk parent's part is `low` only when every path is under `tests/` or `docs/` and off `hold.paths`.
- Preserve proof and stop contracts: name real command/observation proof per `ac-<n>`, post `questions` on product ambiguity or unmet dependencies, and stop at handoff.
