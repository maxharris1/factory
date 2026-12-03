# QA: Phase 3 multi-repo rollout plan

Rollout plan for bringing dual-runner cloud Live App QA (`[claude-cloud, cursor-cloud]`) from `maxharris1/factory` across all four product repositories (`tracy-harris-coaching`, `Cleffy`, `aut0-code/aut0`, and `coo`). Approved by Max on 2026-12-02 and aligned with Grok Bot on 2026-12-03. No secret values are recorded here.

## Governing rules

1. **Dual cloud runners everywhere:** Every repo uses `runners: [claude-cloud, cursor-cloud]` (primary + automatic failover, no local Docker load).
2. **Explicit `qa.paths`, and live scenarios on every UI ticket:** Every repo scopes `qa.paths` to its live app/UI surface. `qa.paths` only decides whether a diff touches the UI. Whether QA runs depends on live scenarios, which the dispatcher reads from one of two places (`lib/evidence/scenarios.py`). The first is the canonical brief's `### QA journeys` and `### QA criteria` sections, which the feeder writes from the ticket's `Features:` line and its `qa:`-tagged acceptance criteria. The second, only when the brief has no QA plan, is a trusted builder `plan` or `ready` comment's `## Verify, live` section. From 2026-12-15 the dispatcher ignores `## Verify, live` sections, so after that date the ticket's `Features:` line and `qa:` criteria are the only source. A diff that touches `qa.paths` with no live scenario records `qa-no-scenarios`. The dispatcher counts that as covered, so the PR ships with no QA run, even under `gate: block` (#2691, `tests/test_qa_gate_table.py::test_approve_with_covering_qa_ships[qa-no-scenarios]`). A diff that touches nothing under `qa.paths` but has live scenarios still gets a full-scope run when QA is first scheduled. When that is depends on the gate. Under `gate: report` QA waits for an accepted APPROVE: the dispatcher queues the run when the reviewer's APPROVE of the head is accepted with green CI, and a `ready` or a REVISE schedules nothing. Under `gate: block` the first trusted `ready` with live scenarios queues the run, before review (`tests/test_qa_gate_table.py::test_report_mode_waits_for_accepted_approve_while_block_starts_on_ready`). #2872 (PR `#2877`) adds `match_pr_surface`, which maps touched `qa.paths` to `features/` journeys, but the dispatcher does not call it: a path-to-journey match supplies no live scenario, so it starts no run. Turning those matches into dispatcher scenarios automatically is a separate prerequisite that this plan does not include, and so is blocking a UI PR that has no scenarios. Until both land, coverage depends on every UI ticket naming its journeys on `Features:` and tagging criteria `qa:` (checklist steps 4 and 6).
3. **Single promotion bar (#1038):** Every repo starts in `gate: report` and promotes to `gate: block` only after **1 real-lane proof + 3 consecutive clean runs**, followed by an approver hold-path OK on `factory.md`. (`#2705` aligns to `#1038`.)
4. **Visual hold policy:** `visual_hold: false` on `maxharris1/factory`; `visual_hold: true` on all four product repositories (passing UI PRs with screenshots or video pause in `awaiting-ok` for approver `/ok <sha>`). The hold applies only under `ship: merge` or `ship: handoff`. A repo on `ship: after:<check>` gets no visual hold, and its own preview OK stays the visual gate. The hold also needs a primary visual PASS recorded at ship time (`lib/dispatch/qa.py`, `visual_hold`). Under `gate: report` the ship does not wait for QA, so an approved UI PR can merge before its evidence arrives, and a later visual PASS creates no hold. The hold reliably stops a ship only after the repo promotes to `gate: block`.
5. **Strict per-owner bucket isolation (`orch.yml`):**
   - `maxharris-factory-qa` (30-day lifecycle) is shared across `maxharris1/*` repos (`factory`, `tracy-harris-coaching`, `Cleffy`, `coo`) under separate repo prefixes.
   - `aut0-code/aut0` uses its own dedicated bucket (`aut0-factory-qa`, 30-day lifecycle) with its own service account and HMAC credentials (`AUT0_QA_S3_*` in mode-`0600` `qa-cloud.env`).
6. **External service keys:** Use real dev/test-only keys for `Cleffy` (#797: Stripe test, Resend test, spend-capped Anthropic API, Turnstile test, scale-to-zero dev Cloud Run score-scanner) and `aut0-code/aut0` (#798); stub only SMS/Twilio in `coo`.
7. **Capacity & yielding (#782):** Completed in `#2901` (`docs/plans/qa-cloud-lane-measurements.md`, "Capacity and usage (#782)", and `orch.yml`). Per Max's approved decision, `qa.max_cloud_lanes` stays unset in `orch.yml` so the loader default of 10 open cloud QA lanes per runner applies (the loader has no uncapped mode). `qa.shares_usage_with` is already set in `orch.yml` (`claude-cloud: claude`, `cursor-cloud: cursor`) so each QA runner pauses while that harness is usage-limited and, after a usage-limit requeue, yields to that harness's queued jobs (`claude-cloud` fails over to `cursor-cloud`). The running worker reads `orch.yml` only at start, so restart it if it has not yet adopted that config (checklist step 3). Full-verify usage is not yet measured on either account, so record before-and-after usage on both `claude-max-2` (`orch usage` / `get_usage`) and `cursor-ultra` (Cursor dashboard) during the first live `verify-factory` proof run and add those readings to `docs/plans/qa-cloud-lane-measurements.md`.

## Finishing `maxharris1/factory` (Phase 1 -> Phase 2)

Done as of 2026-12-03: `#781` (#2227), `#2627` (#2635), `#2636` (#2637), `#2670` (#2671), `#2691`, `#796`, `#1034` (#2807, `skills/factory/verify-factory/`), `#2871` (#2876), `#2872` (#2877, `match_pr_surface`), `#782` (#2901, `docs/plans/qa-cloud-lane-measurements.md` and `orch.yml` capacity/yielding config), and 8 real `PASS` `claude-cloud` runs with visual evidence.

Remaining on `maxharris1/factory`:

- `#2872` (PR `#2877`, `match_pr_surface`) is merged, but the dispatcher does not use those matches, so a UI PR without live scenarios still records `qa-no-scenarios` and ships (rule 2); feeding the matches to the dispatcher as live scenarios remains a separate prerequisite, outside `#2872`.
- Run 1 live `verify-factory` proof + 3 consecutive clean runs, each on a ticket with `Features: dashboard-mission-control` and a `qa:`-tagged criterion, so its brief carries live scenarios. During the first live `verify-factory` proof run, record before-and-after usage on both `claude-max-2` (`orch usage` / `get_usage`) and `cursor-ultra` (Cursor dashboard) in `docs/plans/qa-cloud-lane-measurements.md` (rule 7).
- If the running QA worker has not yet adopted the `#782` (`#2901`) `orch.yml` config (`qa.max_cloud_lanes` unset for the default 10 per runner; `qa.shares_usage_with` set for `claude-cloud` and `cursor-cloud`), restart it (checklist step 3), since the worker reads `orch.yml` only at start.
- Land `#1038` and flip `factory.md` to `qa.gate: block` (`#2705`, aligned to `#1038` 1+3 bar).
- Re-enable and land `#1040` (Codex reads QA evidence before ship) and `#2109` (sync `model/Orchestrator.tla` for concurrent QA + `visual-qa-review` hold).

## Product repo rollout order

Prep runs in parallel across all four repos; repos enable (`enabled: true`, `gate: report`) and promote (`gate: block`) in readiness order:

| Order | Repo (`factory_ref`) | Bucket (`orch.local.yml`) | Cloud envs | Lane boot / seed | Verify skill & `features/` | Enabling PR (`factory.md` hold) |
|---|---|---|---|---|---|---|
| 1 | `maxharris1/tracy-harris-coaching` (`main`) | `maxharris-factory-qa` | `qa-tracy` (Claude + Cursor; no new keys) | Add `qa:boot` / `qa:doctor` (`127.0.0.1:3000`) | Add `.claude/skills/verify-tracy/SKILL.md` + `features/` | Draft PR switching `[local-docker]` -> `[claude-cloud, cursor-cloud]`, `qa.paths`, `verify-tracy` |
| 2 | `maxharris1/Cleffy` (`dev`) | `maxharris-factory-qa` | `qa-cleffy` (#797 dev keys + Cloud Run score-scanner) | Done (`Cleffy#117`, `#122`, `#118`) | Migrate `.claude/skills/verify-cleffy/feature-map.md` -> `features/` (`Cleffy#125` merged `#119`) | `Cleffy#120` / draft PR switching `[local-docker]` -> `[claude-cloud, cursor-cloud]`, `qa.paths`, `verify-cleffy` |
| 3 | `aut0-code/aut0` (`dev`) | Dedicated `aut0-factory-qa` (30d + own HMAC) | `qa-aut0` (#798 dev lane keys) | `AUT-2448` merged; retarget/land `#1499`, `#1513`, `#1514`, `#1515` | Add `.claude/skills/verify-aut0/SKILL.md` + `features/` | Draft PR switching `[local-docker]` -> `[claude-cloud, cursor-cloud]`, `qa.paths`, `verify-aut0` |
| 4 | `maxharris1/coo` (`main`) | `maxharris-factory-qa` | `qa-coo` (allowlist + map tiles if needed) | Add Docker-free Supabase `scripts/qa/` (`boot`/`doctor`/`recover`/seed + Twilio SMS stub) | Add `.claude/skills/verify-coo/SKILL.md` + `features/` | Draft PR switching `[local-docker]` -> `[claude-cloud, cursor-cloud]`, `qa.paths`, `verify-coo` |

## Per-repo `qa.paths` baseline

- `maxharris1/tracy-harris-coaching`: `src/app/**`, `src/components/**`, `src/content/**`, `src/assets/**`, `src/lib/**`
- `maxharris1/Cleffy`: `src/**`, `supabase/functions/**`, `public/**`, `index.html`
- `aut0-code/aut0`: `src/**`, `supabase/functions/**`, `services/**`, `public/**`, `index.html`
- `maxharris1/coo`: `src/**`, `supabase/functions/**`, `public/**`, `assets/**`

## Per-repo go-live checklist

Before merging any repo's `factory.md` `enabled: true` PR:

1. The repo's `qa_storage` entry exists in `orch.local.yml`. As `factory`, the smoke passes on both runners through the env parser the worker uses, as in [Smoke](../qa-onboarding.md#smoke): `python3 -I ~/factory/lib/qa_env.py --optional-env ~/.config/factory/orch-poll.env exec -- ~/.local/bin/orch qa smoke --repo <owner>/<repo> --runner claude-cloud`, then the same with `--runner cursor-cloud`. Every line starts with `ok`. A bare `orch qa smoke` does not read `qa-cloud.env`, so its runner check fails.
2. Allowlist-only cloud environments named `qa-<repo>` exist on both providers, and `qa:boot` + `qa:doctor` pass inside both. For Claude, `ORCH_QA_CLAUDE_ENVIRONMENTS` in `qa-cloud.env` maps `qa-<repo>` to that environment's `ccpool_...` ID. For Cursor, the environment is set on the repo in Cursor, because the runner sends no environment and Cursor resolves the repo's own. `qa.cursor_cloud.environment` is still required by `check-config`, so set it to the same `qa-<repo>` name.
3. Restart the QA worker so it adopts the new host settings, after steps 1 and 2 and before step 5. The worker reads `orch.yml` with its `orch.local.yml` overlay (`projects[].qa_storage`, `qa.max_cloud_lanes`, `qa.shares_usage_with`) and `qa-cloud.env` (`ORCH_QA_CLAUDE_ENVIRONMENTS`, the `AUT0_QA_S3_*` credentials) once, at start. The smoke builds a fresh runtime, so a passing smoke does not show that the running worker has the change: a worker started before the `qa_storage` entry existed still fails every job for the repo. As `factory`, run `deploy/qa-worker-service.sh restart`, then `deploy/qa-worker-service.sh status`, which must exit 0. On a host running the systemd unit, run `systemctl --user restart orch-qa-worker` and check it is `active`. Restart again after any later change to those files.
4. `.claude/skills/verify-<repo>/SKILL.md` and `.claude/skills/verify-<repo>/features/README.md` + journey files are merged on `factory_ref`, and every `qa.paths` glob maps to at least one journey. Journey coverage alone runs nothing: every UI ticket for the repo names its journeys on its `Features:` line and tags at least one acceptance criterion `qa:`, so its brief carries `### QA journeys` and `### QA criteria` and the dispatcher gets live scenarios. A UI PR whose ticket has neither records `qa-no-scenarios` and ships without a run (rule 2).
5. Merge `factory.md` with the QA stanza switched to the cloud runners. Remove the `local_docker` block, because `check-config` rejects it once `runners` no longer names `local-docker`. Add a `claude_cloud` and a `cursor_cloud` block, each naming `qa-<repo>`. Set `enabled: true`, `gate: report`, `visual_hold: true`, explicit `qa.paths` and `qa.verify: verify-<repo>`. Then run `orch check-config --factory <owner>/<repo>=factory.md`, which must report no error. For `maxharris1/tracy-harris-coaching` the stanza is:

   ```yaml
   qa:
     enabled: true
     gate: report
     visual_hold: true
     runners: [claude-cloud, cursor-cloud]
     claude_cloud:
       environment: qa-tracy
     cursor_cloud:
       environment: qa-tracy
     profile: none
     verify: verify-tracy
     paths:
       - src/app/**
       - src/components/**
       - src/content/**
       - src/assets/**
       - src/lib/**
     lane:
       boot: npm run qa:boot
       base_url: http://127.0.0.1:3000
       doctor:
         - npm run qa:doctor
   ```

6. Observe 1 real-lane proof + 3 consecutive clean `report`-mode runs (#1038), each on a ticket with a `Features:` line and a `qa:`-tagged criterion, so the run drives live scenarios rather than recording `qa-no-scenarios`. In `report` mode a run starts only after the PR's accepted APPROVE (rule 2), so look for each proof after the APPROVE, not after the `ready`. Then open the `gate: block` hold-path PR for approver OK. Until that flip, a UI PR can ship before its visual evidence arrives (rule 4).
