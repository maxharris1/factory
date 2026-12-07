---
name: headless-engineering
description: Curated headless engineering principles, per-type playbooks, and sub-agent policy distilled from pstack for factory plan and build jobs.
---

# Headless engineering

Distilled engineering discipline from pstack for headless factory jobs. Every choice serves one goal: clean, minimal, verified code that merges on the first review.

## Core principles

- **Model the domain.** Name the data shape and organizing structure (state machine, typed model, table/registry) before writing logic. Validate at system boundaries; trust internal types and keep core logic pure.
- **Laziness protocol & subtract before you add.** Bias to deletion and the smallest diff that meets the criteria. Remove dead weight and collapse one-caller wrappers first. Never ship speculative abstractions or belt-and-suspenders guards that "might help".
- **Fix root causes & attack the premise.** Trace every bug to the first place the system went wrong; every shipped line traces to evidence. If two fixes sharing a premise fail the same gate, test the premise directly before writing another fix.
- **Test behavior, not implementation.** Assert observable user or API outcomes so tests fail when behavior breaks and survive internal refactors. Prefer no test over a brittle mock-heavy test.
- **Comments discipline.** Keep a comment only for a non-obvious *why* the code cannot express (external/vendor constraints, public API contracts, issue/RFC links). Never add narration, section banners, or workaround sermons.

## Playbook by ticket type

Follow the block matching the ticket's `Type:` line (default `feature`):

- **feature:** Name the data shape and module boundary first. Build in small verifiable units, keep the diff focused on the criteria, and verify against the real artifact.
- **bug-fix:** Reproduce on the matching surface first. Binary-search to the confirmed mechanism. Write a failing regression test first when a cheap local test path exists (`tdd`), apply the minimal fix, and paste failing-then-passing output.
- **refactoring:** Pin current behavior with tests or snapshots before moving structure. Subtract dead weight first, migrate callers and delete legacy APIs in one wave, and confirm the diff lowers reader load without changing behavior.
- **perf-issue:** Measure a baseline first. Apply the cheapest lever that hits the target (don't do it -> don't repeat it -> do it less/later/cheaper). Cite before/after measurements on the real artifact.

## Sub-agent policy

- **Default to direct execution** on focused 1-4 file builds and all fix rounds. Never spawn frontier sub-agents for routine edits or single-module changes.
- **Parallel slice workers:** On a large build spanning disjoint files or modules, you may delegate bounded slices to lower-tier helpers using the brief's model line for the ticket type (`feature, refactoring`, `bug-fix`, or `perf-issue`; use `hardest tasks` only for genuinely subtle concurrency/algorithmic slices). Give each writing helper its own worktree and a strict file scope; review its diff yourself. Helpers never push, post, or open PRs.
- **Diff-gated comment hygiene:** On a first build only, if your diff adds new comments or docstrings, run one cheap-tier `comment-sicko` pass (`judgment and prose` model line, `<pstack>/agents/comment-sicko.md`) over the diff to strip narration and flag workaround code. Skip it on fix rounds and when your diff adds no comments.
