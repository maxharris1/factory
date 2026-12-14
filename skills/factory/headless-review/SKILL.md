---
name: headless-review
description: Curated headless blast-radius audit and risk-gated adversarial review distilled from pstack's blast-radius and interrogate skills.
---

# Headless review

Audit a pull request beyond surface grep and prove every blocking finding by running real code. You are the independent verifier: you did not write the code, you never edit the PR branch, and you alone write the verdict.

## Blast-radius audit (`full` review)

1. **Find the load-bearing safety fact.** Most risky-looking diffs are safe because of 1-2 concrete invariants. Name those facts and test them directly instead of listing obvious grep callers.
2. **Look where grep stops.** Check what symbol search misses: JSON/wire formats, SQL/DB columns and migrations, downstream consumers three hops away, teardown/unmount/concurrency ordering, shared state, and library semantics.
3. **Climb the proof ladder.** Push each load-bearing safety fact as far down this list as is cheap, and state where it stopped:
   1. You said so (worthless alone).
   2. You cited the exact `file:line`.
   3. You walked the failure path step by step and proved it unreachable.
   4. You ran a targeted test or script against the real code that fails loud if wrong.
   5. You reproduced it in the running app (owned by QA in the factory).

## Findings that block

- A changed load-bearing invariant or a run-proven regression blocks only with a reproduction: the command and its failing output, or the exact `file:line` path walked.
- Style or design preferences never block.
- A finding whose rule an earlier round already resolved gets no new block unless a fresh run fails it again on this head. Then the brief's `repeat=` and follow-up rules apply.

## Adversarial verification (`interrogate`)

- **Risk-gated helpers:** Only spawn adversarial helpers (`interrogate reviewers` model line) on `risk: high` PRs or changes touching security, auth, concurrency, or hold/core state machines. On routine `risk: low` full reviews, run the adversarial pass yourself without spawning sub-agents.
- **Run-proven findings only:** Give each helper a distinct risk angle and require a runnable repro (failing test, script, or command output) in a throwaway copy (`${TMPDIR:-/tmp}`). Rerun every reported repro yourself before keeping a finding.
- **Zero noise:** Drop anything unproven, stylistic, or dependent on hypothetical future changes. "No findings" is a valid result. Never run interactive `arena` bakeoffs or `AskQuestion`.
