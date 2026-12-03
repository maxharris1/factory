# QA: Phase 3 multi-repo rollout plan

Rollout plan for bringing dual-runner cloud Live App QA (`[claude-cloud, cursor-cloud]`) from `maxharris1/factory` across all four product repositories (`tracy-harris-coaching`, `Cleffy`, `aut0-code/aut0`, and `coo`). Approved by Max on 2026-12-02 and aligned with Grok Bot on 2026-12-03. No secret values are recorded here.

## Governing rules

1. **Dual cloud runners everywhere:** Every repo uses `runners: [claude-cloud, cursor-cloud]` (primary + automatic failover, no local Docker load).
2. **Explicit `qa.paths`:** Every repo scopes `qa.paths` to its live app/UI surface so non-UI PRs resolve to `qa-not-required`, and UI PRs resolve to journeys via `qa.verify` + `features/` (#2872). A PR that touches `qa.paths` but maps to no journey records `qa-no-scenarios`. The dispatcher counts that as covered, so the PR ships with no QA run, even under `gate: block` (#2691, `tests/test_qa_gate_table.py::test_approve_with_covering_qa_ships[qa-no-scenarios]`). #2872 maps paths to journeys but does not change that. Coverage therefore depends on every `qa.paths` glob mapping to at least one journey (checklist step 3). Blocking a UI PR that has no scenarios needs a separate dispatcher change, which this plan does not include.
3. **Single promotion bar (#1038):** Every repo starts in `gate: report` and promotes to `gate: block` only after **1 real-lane proof + 3 consecutive clean runs**, followed by an approver hold-path OK on `factory.md`. (`#2705` aligns to `#1038`.)
4. **Visual hold policy:** `visual_hold: false` on `maxharris1/factory`; `visual_hold: true` on all four product repositories (passing UI PRs with screenshots or video pause in `awaiting-ok` for approver `/ok <sha>`). The hold applies only under `ship: merge` or `ship: handoff`. A repo on `ship: after:<check>` gets no visual hold, and its own preview OK stays the visual gate. The hold also needs a primary visual PASS recorded at ship time (`lib/dispatch/qa.py`, `visual_hold`). Under `gate: report` the ship does not wait for QA, so an approved UI PR can merge before its evidence arrives, and a later visual PASS creates no hold. The hold reliably stops a ship only after the repo promotes to `gate: block`.
5. **Strict per-owner bucket isolation (`orch.yml`):**
   - `maxharris-factory-qa` (30-day lifecycle) is shared across `maxharris1/*` repos (`factory`, `tracy-harris-coaching`, `Cleffy`, `coo`) under separate repo prefixes.
   - `aut0-code/aut0` uses its own dedicated bucket (`aut0-factory-qa`, 30-day lifecycle) with its own service account and HMAC credentials (`AUT0_QA_S3_*` in mode-`0600` `qa-cloud.env`).
6. **External service keys:** Use real dev/test-only keys for `Cleffy` (#797: Stripe test, Resend test, spend-capped Anthropic API, Turnstile test, scale-to-zero dev Cloud Run score-scanner) and `aut0-code/aut0` (#798); stub only SMS/Twilio in `coo`.
7. **Capacity & yielding (#782):** Run `#782` before `Cleffy#120`, record "Capacity and usage" in `docs/plans/qa-cloud-lane-measurements.md`, and set `qa.max_cloud_lanes` and `qa.shares_usage_with` in `orch.yml` (hold-path PR for Max OK) so `claude-cloud` yields to `claude` builders and fails over to `cursor-cloud`.

## Finishing `maxharris1/factory` (Phase 1 -> Phase 2)

Done as of 2026-12-03: `#781` (#2227), `#2627` (#2635), `#2636` (#2637), `#2670` (#2671), `#2691`, `#796`, `#1034` (#2807, `skills/factory/verify-factory/`), `#2871` (#2876), and 8 real `PASS` `claude-cloud` runs with visual evidence.

Remaining on `maxharris1/factory`:

- Land `#2872` (PR `#2877`, map touched `qa.paths` to `features/` journeys automatically). A touched path with no journey still records `qa-no-scenarios` and ships (rule 2).
- Run 1 live `verify-factory` proof (`Features: dashboard-mission-control`) + 3 consecutive clean runs.
- Run `#782` (capacity/usage) and set `qa.max_cloud_lanes` + `qa.shares_usage_with` in `orch.yml`.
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
3. `.claude/skills/verify-<repo>/SKILL.md` and `.claude/skills/verify-<repo>/features/README.md` + journey files are merged on `factory_ref`, and every `qa.paths` glob maps to at least one journey. A touched path with no journey records `qa-no-scenarios` and ships without a run (rule 2).
4. Merge `factory.md` with the QA stanza switched to the cloud runners. Remove the `local_docker` block, because `check-config` rejects it once `runners` no longer names `local-docker`. Add a `claude_cloud` and a `cursor_cloud` block, each naming `qa-<repo>`. Set `enabled: true`, `gate: report`, `visual_hold: true`, explicit `qa.paths` and `qa.verify: verify-<repo>`. Then run `orch check-config --factory <owner>/<repo>=factory.md`, which must report no error. For `maxharris1/tracy-harris-coaching` the stanza is:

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

5. Observe 1 real-lane proof + 3 consecutive clean `report`-mode runs (#1038), then open the `gate: block` hold-path PR for approver OK. Until that flip, a UI PR can ship before its visual evidence arrives (rule 4).
