# QA: Phase 3 multi-repo rollout plan

Rollout plan for bringing dual-runner cloud Live App QA (`[claude-cloud, cursor-cloud]`) from `maxharris1/factory` across all four product repositories (`tracy-harris-coaching`, `Cleffy`, `aut0-code/aut0`, and `coo`). Approved by Max on 2026-12-02 and aligned with Grok Bot on 2026-12-03. No secret values are recorded here.

## Governing rules

1. **Dual cloud runners everywhere:** Every repo uses `runners: [claude-cloud, cursor-cloud]` (primary + automatic failover, no local Docker load).
2. **Explicit `qa.paths`:** Every repo scopes `qa.paths` to its live app/UI surface so non-UI PRs resolve cleanly to `qa-not-required`, while UI PRs resolve to journeys via `qa.verify` + `features/` (#2872) and fail closed when scenarios are missing under `gate: block`.
3. **Single promotion bar (#1038):** Every repo starts in `gate: report` and promotes to `gate: block` only after **1 real-lane proof + 3 consecutive clean runs**, followed by an approver hold-path OK on `factory.md`. (`#2705` aligns to `#1038`.)
4. **Visual hold policy:** `visual_hold: false` on `maxharris1/factory`; `visual_hold: true` on all four product repositories (passing UI PRs with screenshots or video pause in `awaiting-ok` for approver `/ok <sha>`).
5. **Strict per-owner bucket isolation (`orch.yml`):**
   - `maxharris-factory-qa` (30-day lifecycle) is shared across `maxharris1/*` repos (`factory`, `tracy-harris-coaching`, `Cleffy`, `coo`) under separate repo prefixes.
   - `aut0-code/aut0` uses its own dedicated bucket (`aut0-factory-qa`, 30-day lifecycle) with its own service account and HMAC credentials (`AUT0_QA_S3_*` in mode-`0600` `qa-cloud.env`).
6. **External service keys:** Use real dev/test-only keys for `Cleffy` (#797: Stripe test, Resend test, spend-capped Anthropic API, Turnstile test, scale-to-zero dev Cloud Run score-scanner) and `aut0-code/aut0` (#798); stub only SMS/Twilio in `coo`.
7. **Capacity & yielding (#782):** Run `#782` before `Cleffy#120`, record "Capacity and usage" in `docs/plans/qa-cloud-lane-measurements.md`, and set `qa.max_cloud_lanes` and `qa.shares_usage_with` in `orch.yml` (hold-path PR for Max OK) so `claude-cloud` yields to `claude` builders and fails over to `cursor-cloud`.

## Finishing `maxharris1/factory` (Phase 1 -> Phase 2)

Done as of 2026-12-03: `#781` (#2227), `#2627` (#2635), `#2636` (#2637), `#2670` (#2671), `#2691`, `#796`, `#1034` (#2807, `skills/factory/verify-factory/`), `#2871` (#2876), and 8 real `PASS` `claude-cloud` runs with visual evidence.

Remaining on `maxharris1/factory`:

- Land `#2872` (PR `#2877`, map touched `qa.paths` to `features/` journeys automatically).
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

1. `qa_storage` entry exists in `orch.local.yml` and `orch qa smoke --repo <repo> --runner claude-cloud` and `--runner cursor-cloud` both pass 4/4.
2. Allowlist-only cloud environments exist on both Anthropic and Cursor (`qa-<repo>`), and `qa:boot` + `qa:doctor` pass inside both.
3. `.claude/skills/verify-<repo>/SKILL.md` and `.claude/skills/verify-<repo>/features/README.md` + journey files are merged on `factory_ref`.
4. Merge `factory.md` with `enabled: true`, `gate: report`, `visual_hold: true`, `runners: [claude-cloud, cursor-cloud]`, explicit `qa.paths`, and `qa.verify: verify-<repo>`.
5. Observe 1 real-lane proof + 3 consecutive clean `report`-mode runs (#1038), then open the `gate: block` hold-path PR for approver OK.
