# Cloud-First Dev Workflow

## Product intent

Shift day-to-day development (`plan`, `build`, `fix`, and eventually unified verification) onto cloud agent environments while keeping local machines (`pc`, `box`) calm, resilient, and available for fallback and local-only work.

### Aligned decisions

1. **Dual objective, tuned by ticket type.** Pull compute, RAM, disk, and slot pressure off local hosts *and* unlock app-aware dev workflows (visual planning, builder self-verification packets, and eventual verifier convergence). Boot the live app selectively on UI/visual tickets so backend/non-UI work stays fast and lean.
2. **Included subscriptions only.** Stay strictly inside existing flat-rate plans (Claude Max, personal Cursor/Grok CLI subscription, ChatGPT/Codex). Authorize zero new metered pay-per-token API spend.
3. **Cloud-first target posture with automatic local fallback.** Once a repository's cloud dev environment is proven, default to cloud execution (adjustable via a `0–100%` dial) and automatically spill over to local `device_pool` slots when cloud is down, capped, or a ticket requires local-only tooling.
4. **Mission Control is the primary operator control surface.** Expose live, restart-free dials in Mission Control (fleet-wide per-role defaults, per-repo overrides, and a one-click per-ticket `Local` / `Cloud` override backed by an auditable SQLite settings log). Keep `factory.md` minimal: declare only the repo's tracker, cloud environment capability, and path rules — never day-to-day routing knobs.
5. **Smart cloud planner app inspection.** On UI/visual tickets, the cloud planner boots the live app to inspect current state and capture clarifying visuals for the builder — **unless** the ticket already supplies complete pre-approved visual assets/design references, in which case the planner skips unnecessary app boot unless it hits a live-state ambiguity.
6. **Required UI self-verification packets on cloud builds.** Cloud builders on UI tickets boot the repo's app environment, verify their work, and attach screenshots/proof to a structured review packet visible to the reviewer and in Mission Control. If the app environment is broken, the builder reports that explicitly instead of faking a pass.
7. **Tracker-pluggable context & evidence artifacts.** Artifacts are the rich context and evidence home; PR handoff comments stay compact with machine headers, receipt digests, and links (surfaced in Mission Control too). The publishing target follows the repo's configured ticket tracker:
   - **GitHub Issues + PRs (`maxharris1/factory`, `maxharris1/Cleffy`):** Sanitized, fixture-only plans and visual clarifications go to **GitHub Issue Artifacts** (`plan`, `generic`, `embedded_html` + attached images); commit-linked builder self-verification and verifier packets go to **GitHub PR Artifacts** (`commit_oid`). Because both repos are public (for free CI), every GitHub artifact passes strict secret/host/signed-URL sanitization; raw debug traces, heartbeats, and host diagnostics stay private in Mission Control.
   - **Linear + GitHub PRs (`aut0-code/aut0`):** Issue-level plans and visual assets publish to **Linear** (via `lib/linear_upload.py` and Linear issue attachments/comments, never mirroring GitHub issues); commit-linked PR evidence publishes to **GitHub PR Artifacts** on the private `aut0` PR.
   - Additional trackers implement the same `ArtifactPublisher` protocol without changing role logic.
8. **Scoped rollout order & ramp.** Start simultaneously on **`maxharris1/factory`** and **`maxharris1/Cleffy`** (both already have Docker-free cloud QA environments configured), then expand to **`aut0-code/aut0`** once the loop is proven. Wire everything at **0% cloud** first, verify a handful of real tickets cleanly on `factory` and `Cleffy`, and dial up to `100%` cloud-first once proven.
9. **Measured Reviewer + QA convergence.** After proving parity on matched work (per [Decisions](../../../knowledge-base/DECISIONS.md#keep-independent-evidence)) and bringing a second subscription-backed non-Anthropic cloud runner to unattended parity, converge `review` + `qa` + `evidence-check` into one cross-family **Verifier** that audits code + builder artifacts and runs live UI journeys in one pass (skipping app boot on non-UI PRs), while preserving `visual_hold: true` on product repos (`Cleffy`, `aut0`) for human `/ok`.

## Technical architecture

### Orthogonal execution venue routing (`lib/venue_routing.py`)

Model/harness selection stays in [lib/role_router.py](../../../lib/role_router.py). Execution venue (`local` vs. `cloud`) resolves orthogonally from an audited live settings table (`venue_settings_audit`) plus per-ticket overrides (`venue_ticket_overrides`):

- **Precedence:** (1) Fast git maintenance guard (`update-from-main`, `rebase`, `merge-only` always stay local fail-closed), (2) repo cloud readiness and cross-family cloud review fail-closed guards (no verified cloud env, or `review` without a ready cross-family cloud runner -> local), (3) `local_only_paths` guard using directory-aware matching (`matches_at_or_under` -> local), (4) explicit per-ticket Mission Control override (`local` / `cloud`), (5) `prefer_cloud_paths` / per-repo override / fleet per-role share (`0–100%`) with deterministic monotonic SHA-256 stickiness per `(repo, ticket_id, role)` (and `fix` inheriting `build` venue while respecting `build == 0` kill-switches and `cloud-only` policy), (6) cloud health & spillover policy (`cloud-first-local-fallback` spills to local on outage/cap; `cloud-only` holds).
- **Queue separation:** Dispatcher stamps `jobs.detail["venue"]` and `venue_reason` at enqueue. Local `orch wait <bot> --autostart` claims only `venue == "local"`; `CloudJobWorker` claims only `venue == "cloud"`.

### Zero-credential cloud handover & S3 `git bundle` bridge

Cloud dev sandboxes never receive GitHub write tokens, bot App private keys, or S3 credentials:

- **Plan (cloud):** Cloud agent reads repo, conditionally boots `qa.lane` (per `decide_app_boot`), uploads `plan.md`, optional `artifacts.tar.gz`, and `manifest.json` via presigned S3 POST links (`dev/<repo>/<job_id>/...` reusing [lib/qa_storage.py](../../../lib/qa_storage.py)). Trusted box `CloudJobWorker` validates via `handoff_check`, publishes the sanitized **Issue Artifact** (GitHub or Linear), and posts the compact `kind=plan` handoff.
- **Build / Fix (cloud):** Cloud agent implements in the repo's cloud environment, runs targeted tests, and on UI tickets boots `qa.lane` to self-verify and capture receipts. It packages commits into `changes.bundle` (`git bundle create ... <base>..HEAD`), `ready.md`, `artifacts.tar.gz`, and `receipts.json` ([lib/evidence/receipt.py](../../../lib/evidence/receipt.py)), uploading via presigned S3 links. Trusted box `CloudJobWorker` verifies base ancestry, runs [lib/secret_scan.py](../../../lib/secret_scan.py) and configured `pre_ready` / `local_gate`, pushes to the exact `gitBranchName` as `<bot>`, publishes a commit-linked **PR Artifact**, and posts the compact `kind=ready` comment.

### Cross-family review invariant

Until a second non-Anthropic cloud runner reaches unattended subscription parity (personal Cursor/Grok CLI, subscription Codex Cloud, or Gemini Cloud), `review` stays local on `codex` whenever `claude-cloud` builds, preserving Factory's mechanical cross-family review guarantee.
