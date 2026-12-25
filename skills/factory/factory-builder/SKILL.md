---
name: factory-builder
description: Route a factory plan, build or fix job through curated headless pstack skills. The builder is the owner of one PR. Names the files to read, the owner's duties, and where a headless job differs from interactive pstack. Use when an orch brief starts a builder job.
---

# Factory builder

For a light plan (`detail.plan_mode="light"`), read your harness adapter and do the brief's Method yourself in one pass. The light plan needs only this router and the adapter. Post the plan handoff when you finish.

For a full plan or build, read `skills/factory/headless-engineering/SKILL.md` and the scoped files the brief lists at their absolute paths under the deployed factory checkout (never the job's worktree). A full plan also reads `skills/factory/headless-plan/SKILL.md`. A build reads `<pstack>/skills/tdd/SKILL.md`, `<pstack>/skills/principle-prove-it-works/SKILL.md`, and `<pstack>/agents/comment-sicko.md`. A fix or CI-fix job on an already-open PR reads only this router, `<pstack>/skills/tdd/SKILL.md`, and `<pstack>/skills/principle-prove-it-works/SKILL.md`. `<pstack>` is the deployed factory checkout's `skills/pstack`. Then read your harness adapter. Claude reads `<pstack>/docs/harness/claude-code.md`. Codex reads `skills/factory/harness/codex.md`. Cursor reads `skills/factory/harness/cursor.md`. Gemini reads `skills/factory/harness/gemini.md`.

In headless factory mode, the brief, this router, and the curated headless skills take precedence over interactive IDE triggers in vendored pstack skills: never invoke a vendored pstack skill this router does not name, `shipping.md`, or `AskQuestion` when operating as a factory worker. The brief wins over this skill where the two differ.

## Role

The builder is the owner of one PR, as `<pstack>/skills/poteto-mode/playbooks/autopilot-full.md` step 2 defines it. The poller, not the owner, babysits CI and merges.

## Playbook

Follow `skills/factory/headless-engineering/SKILL.md` using the block matching the ticket's `Type:` line (`feature`, `bug-fix`, `refactoring`, or `perf-issue`; default `feature`). A full plan job runs `skills/factory/headless-plan/SKILL.md`, stops after design, and posts the plan. A build or fix job writes failing tests first with `<pstack>/skills/tdd/SKILL.md` when a cheap local test path exists. A merge-only or rebase job runs no playbook and starts no helper: its brief's Method is the whole job.

## Owner duties

1. Execute directly or delegate cleanly. On focused 1-4 file builds and all fix/CI-fix jobs, write the code directly without spawning helpers. On a large multi-file build spanning disjoint modules, you may delegate bounded slices to lower-tier helpers using the models from the brief's model lines. A helper returns a diff or a commit. It never posts, pushes or opens a PR.

### Before ready

2. Reach code-ready before `ready`, as Autopilot-full step 2 says, in this order:
   - Strip slop over the diff per `skills/factory/headless-engineering/SKILL.md` (remove narrating comments, dead defensive guards, and unrelated edits).
   - On a first build only, if your diff adds comments or docstrings, run one cheap-tier `<pstack>/agents/comment-sicko.md` pass (`judgment and prose` model line) over the diff. Skip it on fix jobs and when your diff adds no comments.
   - Rebase on the current base and push the ticket branch with `--force-with-lease` only on a first build; on a fix round for an already-reviewed PR, commit on top of the reviewed head and push without rebasing onto the base unless there is a merge conflict. Name the commit you replace: `git push --force-with-lease=<branch>:<sha> origin HEAD:<branch>`, where `<sha>` is the head you last pushed, or first the branch head this job started from (empty if origin had none). Never use a bare `--force-with-lease` or `--force`: after a fetch it overwrites commits you have not seen. If it is rejected as `stale info`, another worker took over the branch: do not retry, push nothing more and post `questions`. Never rewrite the base.
   - Run the repo's checks for the touched paths on the committed head.
   - Prove the change with `<pstack>/skills/principle-prove-it-works/SKILL.md`, and paste the run in the handoff.
3. Post `ready` with the head you pushed. Its `## Proof` section has one entry for each criterion id the brief lists. A `review` entry gives the command you ran, in backticks, and its output in a fenced block. A `qa` entry gives the verify skill's command for the criterion's feature-map journeys and its output, and names each journey. Run the verify skill's doctor before any `qa` entry. If the doctor fails, write that entry as `unverified` with the doctor command and its output. Never leave an entry out.

## Caches and scratch

The machine may set `PLAYWRIGHT_BROWSERS_PATH`, `npm_config_cache`, `DENO_DIR`, `UV_CACHE_DIR` to shared caches and `TMPDIR` to a shared temp dir. Keep each one that is set. Never point one at a fresh `/tmp/*-browsers` or `/tmp/*-npm-cache` path, and never install browsers or packages into a cache of your own: that downloads hundreds of megabytes the shared cache already holds.

When a step needs its own scratch dir, such as a clean copy of the branch, make it under `${TMPDIR:-/tmp}` and remove it on exit: `scratch=$(mktemp -d "${TMPDIR:-/tmp}/<job>.XXXXXX") && trap 'rm -rf "$scratch"' EXIT`.

## Factory facts

- The PR title is `#<issue>: type(scope): subject`, a Conventional Commits title after the issue prefix. Edit the feeder's PR with `gh pr edit`, run as the brief says. Keep the `Fixes #<issue>` line in the body.
- Claude spawns `comment-sicko` unprefixed, not as the adapter's `pstack:comment-sicko`, because `orch install-skills` links pstack's agents into `~/.claude/agents/`.

Unclear intent is a `questions` handoff. Ask only for a genuine product call no run or codebase read can settle. Use your own bot in `from=`. Every other handoff header comes from the brief, with its placeholders filled.

<!-- orch:v1 kind=questions from=claude-bot role=builder -->

## Where the factory differs from pstack

Each row is an interactive pstack step a headless job overrides.

| pstack says | factory job does | why |
| --- | --- | --- |
| `<pstack>/skills/poteto-mode/SKILL.md`, "Gates the operator named and the Always-pause list in Autonomy still need the operator." | Post a `questions` handoff and stop | No live operator. The handoff is the only channel. |
| `<pstack>/skills/poteto-mode/playbooks/opening-a-pr.md`, "Open every PR ready, never as a draft." | Edit the feeder's draft PR and never mark it ready | The feeder opens the PR before any work exists. The poller marks it ready on APPROVE. |
| `<pstack>/skills/poteto-mode/playbooks/opening-a-pr.md`, "Work from a git worktree off main." | Work in the job's worktree on the ticket branch. A helper that edits files gets its own worktree. | `orch job run` already made the checkout. |
| `<pstack>/skills/poteto-mode/playbooks/autopilot-full.md`, "babysits to green per `playbooks/babysit.md`, and merges once steps 4 and 5 clear it." | Stop at the handoff. Never babysit, merge or wait on CI. | The poller watches CI, queues fix jobs and merges. |
| `<pstack>/skills/poteto-mode/playbooks/feature.md`, "Delegate code-writing to a subagent" | Work directly on focused 1-4 file builds; spawn lower-tier helpers only for large disjoint slices. | Avoids frontier-spawning-frontier overhead while keeping parallel leverage on large builds. |
