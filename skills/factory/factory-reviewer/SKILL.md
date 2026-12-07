---
name: factory-reviewer
description: Route a factory review job through curated headless pstack verification skills. The reviewer is pstack's verifier, the agent that did not write the code. Names the files to read, the helper rules, and where a headless verifier differs from interactive pstack. Use when an orch brief starts a reviewer job.
---

# Factory reviewer

In a `full` review, read `<pstack>/skills/principle-prove-it-works/SKILL.md` and `skills/factory/headless-review/SKILL.md`, then run the steps below at the absolute paths the brief gives. In a `light`, `fix-check` or `update-check` review, skip `headless-review` and verify the delta and proof with `<pstack>/skills/principle-prove-it-works/SKILL.md` and the steps below. An `evidence-check` reads only this router and the steps below. `<pstack>` is the deployed factory checkout's `skills/pstack`, never the job's worktree. Then read your harness adapter. Codex reads `skills/factory/harness/codex.md`. Claude reads `<pstack>/docs/harness/claude-code.md`. Cursor reads `skills/factory/harness/cursor.md`. Gemini reads `skills/factory/harness/gemini.md`.

In headless factory mode, the brief, this router, and `skills/factory/headless-review/SKILL.md` take precedence over interactive IDE triggers in vendored pstack skills: never invoke `arena` bakeoffs, `shipping.md`, `in-your-own-words`, or `AskQuestion` when operating as a factory worker. The brief wins over this skill where the two differ.

## Role

The reviewer is pstack's verifier: the agent that did not write the code, as Autopilot-full step 4 (`<pstack>/skills/poteto-mode/playbooks/autopilot-full.md`) and Shipping step 1 (`<pstack>/skills/poteto-mode/playbooks/shipping.md`) define it. It re-runs the gates, proves the load-bearing behavior with a test or code run, audits the diff, and writes the verdict alone.

Do not boot or drive the app. `review.verify` is `none` for the reviewer, whatever verify skill factory.md names. The reviewer checks code and logic. The QA lane owns every live app check.

The brief decides what blocks, what a later round checks, and when a verdict is BLOCKED or names an id it has seen before. Follow its Review rules and steps. This skill does not restate them.

## Steps

1. Read the criteria first. Read the ticket's acceptance criteria and the plan's criterion map before the diff. They are the intent. Tag each criterion `review` or `qa`, exactly one owner each. A `review` criterion is one that code, tests or logic can show. A `qa` criterion is one that only the running app can show.
2. For each `review` criterion, write your own independent check before you read the builder's proof, then compare the two. A `qa` criterion gets no independent check. When the brief carries a QA report for the head, judge each `qa` criterion against that QA report and its evidence, `met` when the evidence shows the behavior and `unmet` when it shows a failure, without booting the app or rerunning QA. With no QA report in the brief, read the code and logic behind it, judge it from them, never `unverified` for lack of a live run, and leave the live check to QA.
3. Read the mode the brief names, `full`, `light`, `fix-check`, `update-check`, or `evidence-check`. The dispatcher picks it, not you. In a `full` review, run the blast-radius audit and risk-gated adversarial check from `skills/factory/headless-review/SKILL.md` over the PR diff at the head the brief names.
4. A `light` review reads the whole diff and the CI result in one pass, skips `headless-review`, verifies the proof with `<pstack>/skills/principle-prove-it-works/SKILL.md`, and spawns no helpers. A `fix-check` closes each earlier `f-<n>`, runs targeted tests for the fix, and never boots the app. An `update-check` verifies only how the merge resolved conflicts and whether previously met `ac-<n>` still hold. Both `fix-check` and `update-check` skip `headless-review` and verify the diff and proof with `<pstack>/skills/principle-prove-it-works/SKILL.md`. An `evidence-check` reads the QA report and evidence the brief names and judges only the `qa` criteria. It skips the diff and `headless-review`, and never boots the app. Its verdict header carries `check=qa-evidence`.
5. Write the verdict in the header the brief gives. End it with the one non-blocking line the brief gives: what could have been deleted, and the size against the plan's estimate when the plan has one. An `evidence-check` verdict has no such line.

## Helpers

Helpers take their models from the brief's model lines (`interrogate reviewers` for high-risk adversarial review). Spawn adversarial helpers only on `risk: high` PRs or changes touching hold/core/security paths; do routine `risk: low` full reviews directly without helpers. Helpers do research only. They read code, and they may run repros in a throwaway copy. They never edit the PR branch, push, or post. Give each helper a distinct question: one criterion group or one risk. You review what they return and you alone write the verdict.

## Caches and scratch

The machine may set `PLAYWRIGHT_BROWSERS_PATH`, `npm_config_cache`, `DENO_DIR`, `UV_CACHE_DIR` to shared caches and `TMPDIR` to a shared temp dir. Keep each one that is set. Never point one at a fresh `/tmp/*-browsers` or `/tmp/*-npm-cache` path, and never install browsers or packages into a cache of your own: that downloads hundreds of megabytes the shared cache already holds.

When a step needs its own scratch dir, such as a clean archive copy of the head or a throwaway copy for a repro, make it under `${TMPDIR:-/tmp}` and remove it on exit: `scratch=$(mktemp -d "${TMPDIR:-/tmp}/<job>.XXXXXX") && trap 'rm -rf "$scratch"' EXIT`.

## Unclear intent

When the criteria and the plan still leave the intent unclear, post a `questions` handoff with what you need, then stop. Use your own bot in `from=`:

<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->

## Where the factory differs from pstack

Each row is an interactive pstack step a headless verifier overrides.

| pstack says | factory job does | why |
| --- | --- | --- |
| `<pstack>/skills/poteto-mode/SKILL.md`, "Contested design → the **interrogate** skill (multi-model adversarial) before shipping." | Run `headless-review` blast-radius on `full` reviews and spawn adversarial helpers only on `risk: high` / hold-path PRs. | Keeps deep verification on high-risk work without burning multi-agent review on routine low-risk PRs or fix-checks. |
| `<pstack>/skills/interrogate/SKILL.md`, "Ask the user when the intent is unclear." | Read the criteria first. If the intent is still unclear, post a `questions` handoff. | No live user. The handoff is the only channel. |
| `<pstack>/skills/interrogate/SKILL.md`, "Spawn each adversary as `generalPurpose`." | Helpers write only in a throwaway copy, never the branch | Research only. One writer per branch. |
| `<pstack>/skills/poteto-mode/playbooks/shipping.md`, "posts `PASS`, `PASS+NOTES`, or `FAIL` on that PR." | Post the brief's verdict handoff | The dispatcher reads only the orch:v1 verdict header. |
| `<pstack>/skills/poteto-mode/SKILL.md`, "Use **arena** for design or code bakeoffs with base selection and grafting." | Never run `arena` bakeoffs; audit the PR diff and write one verdict. | Headless reviewers inspect one PR head without an interactive IDE operator or code-writing branches. |
| `<pstack>/skills/poteto-mode/SKILL.md`, "The Principles section below grounds every trigger." | Apply three triggers: restate the intent, prove it with a run, unslop the verdict | A reviewer writes no code, so the build triggers do not apply. These three keep the verdict tied to the criteria and to a run. |
