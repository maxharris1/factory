# Gemini trial arm: no-spend rehearsal runbook

[`lib/qa_runners/gemini_trial.py`](../../lib/qa_runners/gemini_trial.py) is an
isolated Gemini QA trial arm pinned to `gemini-4-neon-low`. It is not
registered in `lib/qa_runners/__init__.py` and has no provider sign-in, so it
cannot be picked by routing or launched against a real provider. This page
explains how to rehearse it with a real browser and a real app, at no cost,
through the frozen trial contract in
[`scripts/qa_provider_trial.py`](../../scripts/qa_provider_trial.py)
([`qa-provider-trial.md`](qa-provider-trial.md)).

## Run the rehearsal

```
env -u ORCH_DB python3 -m pytest -q -m browser tests/test_qa_matched_browser.py -k browser_rehearsal
```

The test is marked `browser`, so ordinary CI skips it and the `browser`
workflow runs it. It needs Chromium or Chrome where
`scripts/verify_dashboard.py` `find_chrome` looks: `CHROME_BIN`,
`google-chrome`/`chromium`/`chromium-browser`/`chrome` on `PATH`,
`$PLAYWRIGHT_BROWSERS_PATH/chromium-*/chrome-linux64/chrome` (default
`~/.cache/ms-playwright` under your own `HOME`), or the macOS Chrome app. The
lookup runs when the module is imported, before the test swaps `HOME`. If
none is found, the test skips. It takes under 20 seconds.

## What the rehearsal runs

For each frozen case in `build_manifest()` the harness does this:

1. It seeds a scratch dashboard database with `qa_dashboard_reset.seed`. For
   case 02 it applies the case's `title_override`.
2. It serves the app on `127.0.0.1` with an OS-chosen port. Cases 01 and 02
   get a snapshot of that database from `factory-dashboard-http.make_server`.
   Case 03 gets a stub that answers 503.
3. It launches `GeminiTrialRunner` with `LocalProcessTransport`. The brief is
   the frozen blinded brief (`_blinded_brief`) without the scenario's
   `passes` line, because that line names the title the grader compares
   against. The app URL reaches the worker only as `QA_ORIGIN`. An
   app-serving trial's teardown proof must therefore come from
   `scripts/qa_gemini_stop_check.py --run --json --app`. The worker and the
   hosted pair bind the proof to the lane's real invocation and refuse a
   proof for the shape without `QA_ORIGIN`. See
   [One proof per invocation shape](qa-gemini-stop-check.md#one-proof-per-invocation-shape).
4. It polls `status` until the attempt ends, then calls `collect`.

The client is a stand-in for the Neon Low client, not `agy`. It reads the
brief from stdin and resets a scratch sqlite fixture in its own `$HOME`. That
fixture holds no dashboard rows: the app under test is the harness's
snapshot. The client then opens the scenario's page in headless Chromium over
CDP, and records:

- the navigation, response, request-failure, console and page-error events
- `.tb-id` and `.tb-title`
- a screenshot

It writes `observations.jsonl`, `ticket-band.json` and
`after-screenshot.png` to `$QA_EVIDENCE_DIR`, and stream-json `init` and
`result` events to stdout.

The harness then grades each outcome in the test process with the frozen
pieces: `_cap_check`, `_browser_failure`, `_collected_blocker` and the
head-lane decision. It compares the title the worker observed with the base
title, which it reads from its own seeded database and never sends to the
worker. It stages the result with `_stage_lane_evidence` and classifies it
with `qa_evidence.collect`.

The rehearsal writes two outputs per case, and only the first is evidence:

- `collected-<case>/` is the worker bundle that `collect` writes. Its
  `result.json` carries the attribution, and its `after-screenshot.png` is the
  Chromium capture. Check the screenshot and attribution here.
- `graded-<case>/` is what `_stage_lane_evidence` and `qa_evidence.collect`
  write. It is synthetic: its `result.json` has no nonce, agent id, provider
  or origin, and its screenshot is a 1×1 PNG that
  `scripts/qa_provider_trial.py` generates. Use it only for the lane status
  and scenario result.

| Case | App | Observed | Lane status | Scenario result | Frozen expectation |
| --- | --- | --- | --- | --- | --- |
| 01 clean | snapshot, HTTP 200 | `Show the live run on the ticket page` | PASS | `verified` | PASS / verified |
| 02 seeded-defect | snapshot with the override, HTTP 200 | `Publish QA evidence for each lane` | ISSUES | `failed` | FAIL / product-defect |
| 03 unavailable-env | stub, HTTP 503 | `dashboard doctor returned HTTP 503` | BLOCKED | `inconclusive` | none / setup-failure |

## What the rehearsal proves

- **Real browser:** Chromium reports the document navigation and its status,
  and all four listeners are `measured`. On the served app it also reports
  the script and fetch loads. `ticket-band.json` names the Chromium version,
  and the bundle holds a real PNG.
- **Attributable evidence:** each worker bundle's `result.json`
  (`collected-<case>/`) carries its own `run_id`, `nonce`, `agent_id`,
  `provider`, `origin: rehearsal` and the checkout revision. The worker root
  is gone after `collect`.
- **Blinding:** the answer key (the base title, and `expected_result` and
  `expected_cause` per case) is a file outside every worker root. The base
  title is also its own outside file. Each earlier case's collected and graded
  evidence is outside too. All of them are passed as `TrialWorkspace.outside`,
  so the `blinding-violation` preflight runs on every launch. A launch with
  the unredacted frozen brief is refused with `blinding-violation`. After each
  run, the test reads every file the worker left and the delivered brief. None
  holds the answer key or a peer's run id, nonce or agent id. The base title
  appears only in case 01's `ticket-band.json` and `stream.jsonl`, where
  Chromium read it from the page.
- **Synthetic cannot qualify live:** every outcome fails
  `qa_trial_readiness._check_origin(..., "live")` with
  `simulated_or_unknown_receipt` on `origin` and `env_manifest.origin`, and a
  runner built with `live=True` refuses with `live-not-authorized`.

## Refusals and attempt states

Preflight refusals (`run_arm` returns them, `launch` raises them as
`LaunchFailed`):

| Code | Meaning |
| --- | --- |
| `unsupported-model` | The lane model is not `gemini-4-neon-low` |
| `browser-absent` | `QA_BROWSER` is not an executable that answers `--version` |
| `isolation-missing` | The worker root, home, evidence or brief path is unsafe, overlaps a profile or production state, or the checkout is writable or not at the revision |
| `blinding-violation` | An `outside` path overlaps the worker root, or the brief or a worker file holds outside content |
| `fixture-reset-failed` | `reset_fixture` raised |

`model-substituted` is not a preflight refusal, so `launch` succeeds. It is
reported after the worker runs, when the stream's `init` events name a model
other than Neon Low, or when an exited worker sent no `init`. `run_arm`
returns it in `ArmRun.refusals`. `GeminiTrialRunner` reports it in
`collect(...).attempt.refusals` and in `collect_result(...).refusals`. The
outcome can still be `completed`, so check `refusals`, not the outcome. A
worker that is still running when it reports another model is stopped and
its outcome is `cancelled`.

The runner raises these too: `live-not-authorized`, `invalid-lane-id`,
`identity-mismatch`, `evidence-root-reused`, and the `RunnerOutage` codes
`attempt-uncertain`, `attempt-running`, `status-unknown`,
`shutdown-unknown`, `shutdown-unknown-blocks-start`, `attempt-busy`,
`attempt-record-corrupt` and `attempt-storage-unavailable`.

An attempt record moves through these states:

| State | Meaning |
| --- | --- |
| `reserved` | The record was written before `start` |
| `ambiguous` | `start` raised or returned a foreign handle; the lane is never started again |
| `started` | The transport returned a handle carrying this attempt's nonce |
| `shutdown-unknown` | `stop`, a timeout or `collect` asked for teardown, and the transport has not confirmed the process group gone |
| `torn-down` | Teardown is confirmed and the worker root is removed |

The outcome is one of `completed`, `ambiguous`, `cancelled` or `timeout`.

## Escalating `shutdown-unknown`

While any record is `shutdown-unknown`, `ping` and `launch` raise
`shutdown-unknown-blocks-start`. First retry `stop(agent_id)` on the same
runner. `LocalProcessTransport` remembers the handles it started, so a retry
confirms them. A new transport, for example after a restart, reports
`unknown` for a handle it did not start and cannot confirm it. In that case
the record's `handle_id` is the process group id. Confirm by hand that
`kill -0 -<handle_id>` fails, then take it to Max. No code path clears the
record, and removing it is an operator decision.

## Unverified before any canary

- Whether the real Google Antigravity client accepts the pinned flags (`-p`,
  `--model gemini-4-neon-low`, `--output-format stream-json`,
  `--dangerously-skip-permissions`) and reports `init.model` the way the
  stand-in does.
- A container transport. Only `LocalProcessTransport` exists. The stand-in's
  Chromium (`verify_dashboard.Chrome`) starts its own session and leaves the
  worker's process group, so teardown does not reach it and the client must
  close it.
- Budget and opt-in wiring through `qa_trial_limits` and
  `qa_trial_profiles`.

## Out of scope

Production registration, new host access, provider sign-in, real launches and
automatic provider substitution.
