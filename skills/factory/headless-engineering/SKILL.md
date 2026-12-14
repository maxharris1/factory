---
name: headless-engineering
description: Task-specialized engineering principles, playbooks, and delegation technique for factory plan and build jobs.
---

# Headless engineering

Practical engineering technique distilled from pstack for factory plan and build jobs. Operating rules, pre-ready gates, and handoff formats live in the role brief and `factory-builder/SKILL.md`.

## Core principles

- **Model the domain.** Name the data shape and structure (state machine, typed model, registry) before writing logic. Validate at boundaries; trust internal types and keep core logic pure.
- **Subtract before you add.** Bias to deletion and the smallest diff meeting the criteria. Remove dead weight and one-caller wrappers first; never ship speculative abstractions or redundant guards.
- **Fix root causes & attack the premise.** Trace bugs to the first place the system went wrong. If two fixes sharing a premise fail the same gate, test the premise directly before writing another fix.
- **Test behavior, not implementation.** Assert observable outcomes so tests fail when behavior breaks and survive refactors. Prefer no test over a brittle mock-heavy test.
- **Diff hygiene & comments.** Strip narrating comments, section banners, dead defensive guards, workaround sermons, and unrelated edits. Keep a comment only for a non-obvious *why* (external constraints, public API contracts, issue/RFC links).

## Scoped fixes

For narrow fixes (a failing test, single bug, `<=5` touched files, or one subsystem), go straight to the failing target, direct callers, and targeted tests; skip unrelated codebase discovery. This takes precedence over delegation.

## Playbook by ticket type

Follow the block matching `Type:` (default `feature`) and its verification method:

- **bug-fix:** Reproduce on the failing surface and isolate root cause. Verify with a failing-then-passing regression test (`tdd`) or real-surface before/after repro. Challenge the premise if two fixes fail the same gate.
- **perf-issue:** Measure a reproducible baseline (latency, allocations, query/IO count). Apply the cheapest lever (`don't do it -> don't repeat it -> do it less/later/cheaper`) and verify with before/after measurements on the same workload.
- **feature:** Name data shape and module boundary first. Build in verifiable units and verify with boundary/behavior tests plus real-artifact or live QA journey checks.
- **refactoring:** Pin observable behavior with existing tests or snapshots first. Remove dead weight, migrate callers, and delete legacy APIs in one wave, then confirm unchanged behavior.

## Delegation technique

When delegating slices on a large multi-module build (optional; skip for scoped fixes), pick the brief's model line per slice (`feature, refactoring`, `bug-fix`, `perf-issue`; reserve `hardest tasks` for subtle concurrency or algorithms). Give each writing helper its own worktree and disjoint file scope, and inspect its diff before integrating.

## Proof and stop contracts

Preserve the brief's proof and stop contracts: record real command or observation proof per `ac-<n>`, post `questions` on genuine product ambiguity or an unmet dependency, and stop at handoff.
