# Cloud-First Dev Workflow Roadmap

Slice plan targeting **`maxharris1/factory`** and **`maxharris1/Cleffy`** simultaneously in Waves 1–3, followed by **`aut0-code/aut0`** and the cross-family Verifier convergence trial in Wave 4.

## Wave overview

| Wave | Goal | Exit evidence |
| --- | --- | --- |
| Wave 0 | Pin shared product intent, technical architecture, and slice boundaries | Charter and roadmap merged on `main` |
| Wave 1 | Ship standalone venue router and tracker-pluggable artifact/boot-policy modules (0% cloud default, zero hold-path edits) | Unit tests + `check_invariants.py --check-prose` green on Linux CI |
| Wave 2 | Wire dispatcher venue stamps, Mission Control live dials, and `CloudJobWorker` for Cloud Planner + visual packets | Real UI & non-UI `plan` tickets complete cleanly on `factory` and `Cleffy` via Mission Control dial |
| Wave 3 | Ship S3 `git bundle` code handover + Cloud Builder/Fixer UI self-verification packets; verify `factory` & `Cleffy` dev envs | Handful of real tickets pass end-to-end on both repos; dial ready for `100%` cloud-first default |
| Wave 4 | Expand to `aut0-code/aut0` (Linear + private PR Artifacts) and run matched-work Cross-Family Verifier convergence trial | Second subscription cloud runner at unattended parity; matched trial satisfies `DECISIONS.md` bar before any gate change |

## Slice graph

| Key | Outcome | Direct prerequisites | Main files / surfaces |
| --- | --- | --- | --- |
| `CDW-00` | Initiative charter, aligned product intent, and technical roadmap | — | `docs/initiatives/cloud-dev-workflow/README.md`, `roadmap.md` |
| `CDW-01` | Orthogonal execution venue router (`local` vs. `cloud`) with audited SQLite live settings (fleet + per-repo + per-ticket overrides, 0% default) | — | `lib/venue_routing.py`, `tests/test_venue_routing.py` |
| `CDW-02` | Tracker-pluggable `ArtifactPublisher` (GitHub Issue/PR Artifacts + Linear), public-repo sanitization gate, and smart planner/builder app-boot policy | — | `lib/artifact_store.py`, `tests/test_artifact_store.py` |
| `CDW-03` | Dispatcher venue stamping at enqueue, local waiter `venue == "local"` filter, and `orch trace` venue reporting | `CDW-01` | `lib/dispatch/jobs.py`, `lib/waiter.py`, `lib/trace.py` |
| `CDW-04` | Mission Control live cloud/local dials (fleet + per-repo on Accounts/Routing, one-click per-ticket override & artifact links on Ticket) | `CDW-01`, `CDW-02` | `lib/dashboard_pages/accounts.py`, `lib/dashboard_pages/story.py`, `deploy/factory-dashboard-http.py` |
| `CDW-05` | Generalized `CloudJobWorker` reusing `lib/qa_runners/` + S3 presigned upload links (`dev/<repo>/<job_id>/`) + `shares_usage_with` coordination, supporting Cloud Planner handover | `CDW-01`, `CDW-02`, `CDW-03` | `lib/cloud_dev.py`, `lib/qa_storage.py`, `lib/commands/` |
| `CDW-06` | Cloud Planner brief rendering with smart app-boot instructions (skip when pre-approved design assets exist; inspect & capture visuals otherwise) | `CDW-02`, `CDW-05` | `lib/brief/plan.py`, `lib/brief/cloud_dev.py` |
| `CDW-07` | S3 `git bundle` + box verification/push bridge (`secret_scan`, base ancestry check, `pre_ready`/`local_gate`, bot push, commit-linked PR Artifact, compact `kind=ready`) | `CDW-02`, `CDW-05` | `lib/cloud_bundle.py`, `lib/cloud_dev.py` |
| `CDW-08` | Cloud Builder & Fixer briefs with required UI self-verification review-packet contract and explicit degraded-env fallback | `CDW-02`, `CDW-07` | `lib/brief/build.py`, `lib/brief/fix.py`, `lib/handoff_check.py` |
| `CDW-09` | Verify `factory-qa` and `qa-cleffy` dev toolchains (lint/typecheck/test + `git bundle` + Playwright capture), run real canary tickets, and graduate default dials | `CDW-04`, `CDW-06`, `CDW-08` | `maxharris1/factory`, `maxharris1/Cleffy` (host env + live canary receipts) |
| `CDW-10` | `aut0-code/aut0` rollout: Linear issue artifacts + private GitHub PR Artifacts + Docker-free cloud dev env readiness | `CDW-09` | `aut0-code/aut0`, `lib/artifact_store.py`, `lib/linear_upload.py` |
| `CDW-11` | Second subscription-backed non-Anthropic cloud runner at unattended parity (personal Cursor/Grok CLI, Codex Cloud, or Gemini Cloud; zero metered spend) | `CDW-05` | `lib/qa_runners/` |
| `CDW-12` | Matched-work evaluation comparing separate `review + qa + evidence-check` vs. unified Cross-Family Cloud Verifier (non-UI code-only; `visual_hold` preserved) | `CDW-09`, `CDW-11` | `lib/brief/review.py`, `lib/dispatch/qa.py`, `docs/architecture/` |

## Conflict & safety rules

- **Zero collision with in-flight P0 QA work:** Wave 1 (`CDW-01`, `CDW-02`) introduces standalone modules and never edits `lib/qa_cloud.py` or `lib/qa_runners/grok_cli*.py`.
- **Default-off safety:** `CDW-01` through `CDW-08` keep fleet and per-repo cloud shares at `0%` by default until explicitly dialed up in Mission Control.
- **Hold-path respect:** Any slice touching `factory.md`, `orch.yml`, `lib/hold.py`, `lib/orch_yml.py`, `lib/harness_env.py`, or `.github/**` pauses for approver OK.
