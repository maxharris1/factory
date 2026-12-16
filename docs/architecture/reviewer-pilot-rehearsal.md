# Reviewer pilot rehearsal

`scripts/reviewer_pilot_rehearsal.py` gives an operator one repeatable offline
check of the reviewer comparison lifecycle before assigning live work. It builds
a disposable synthetic fixture (local Git repository, standalone SQLite snapshot
and history JSONL), exercises the real `lib/reviewer_pilot.py`,
`lib/review_worker.py`, `scripts/route_trial_report.py` and
`scripts/reviewer_pilot_preflight.py` interfaces with deterministic Claude and
Codex local doubles, and emits a simulated JSON report. Nothing in this script
contacts a model provider, issue tracker or live queue, and passing it never
counts as live readiness.

## Offline command

Run from the repository root:

```sh
env -u ORCH_DB python3 scripts/reviewer_pilot_rehearsal.py run --format json
```

The CLI accepts only `run` and `--format json`. There is no live launch option,
and passing an unknown flag such as `--live` fails with exit 2 without printing
a report. No login, API key, network access or live database is needed.

## Control matrix

Each check reports a boolean in `controls`; any `false` entry is listed in
`failure_reasons` and fails the run.

| Control | What it verifies |
| --- | --- |
| `one_comparison_per_unit` | Two independent units are selected while sibling (`sibling-allocation`) and calibration (`calibration`) tickets stay excluded. |
| `primaries_cover_both_paths` | Selected primaries cover both `claude` and `codex`, so both secondary adapter paths are exercised. |
| `pre_fix_patch` | Both units freeze the same pre-fix `base..head` diff and ignore the later `repair` commit. |
| `versions_pinned` | Incumbent and challenger `model_version` and `prompt_version` values are pinned and non-placeholder. |
| `default_enables_no_adapter` | Running the pilot without injected adapters skips every case with `isolation_required` and writes no ledger reservation. |
| `both_adapter_paths` | Claude and Codex local doubles each complete once using `review_worker` prompt, environment, argv, schema and stream-parser contracts. |
| `unavailable_adapter` | Unreviewed (`isolation_required`) and unavailable (`model_unavailable`, `reserve` -> `release`) adapters refuse with zero spend and zero verdicts. |
| `changed_inputs` | Post-pin mutations to `history.jsonl` or `plan.json` are refused before any adapter launch or reservation. |
| `missing_judgment` | Omitting a blinded judgment leaves a disagreement coverage gap and causes `route_trial_report.build` and `reviewer_pilot_preflight.preflight` to `withhold` without synthesizing a judgment. |
| `nonreturn` | A timeout (`incomplete`) and a malformed stream (`failed`) record no verdict, no shadow pair and no synthesized approval. |
| `repeat_run` | Re-running `reviewer_pilot.run` on the completed pilot directory skips with `duplicate_case`, makes zero adapter calls and leaves `ledger.jsonl` byte-identical. |
| `blinded_adjudication` | Complete blinded `family="xai"` judgments use case-pinned rulings independent of both reviewer arms, derive each disposition by comparing the primary verdict against the ruling, and cover both the agreeing pair and the disagreeing pair. |
| `adjudication_replay` | `reviewer_pilot.export`, `route_trial_report.build` and `reviewer_pilot_preflight.preflight` produce matching recomputable aggregate counts in both forward and reversed input order. |

## Report schema and exit codes

The JSON output (`schema_version: 1`) carries top-level keys `simulated`,
`source`, `live_readiness`, `applied`, `gate_effect`, `status`,
`failure_reasons`, `plan_sha256`, `worker_prompt_sha256`, `pins`, `controls`,
`negative_outcomes`, `adjudication`, `counts` and `exclusions`.

Every summary envelope (`report`, `adjudication`, `adjudication.export`,
`adjudication.route_trial` and `adjudication.preflight`) explicitly sets:

- `"simulated": true`
- `"source": "offline-synthetic-rehearsal"`
- `"live_readiness": false`
- `"applied": false`
- `"gate_effect": "none"`

Exit codes:

- `exit 0`: every control passed and the JSON passed simulated-marker and
  redaction validation.
- `exit 1`: one or more controls failed; inspect `failure_reasons`, `controls`,
  `negative_outcomes` and `adjudication`.
- `exit 2`: invalid arguments (including any unsupported live flag) or output
  rejected by the simulated-marker / redaction gate; nothing is written to
  stdout.

## Privacy and default-off invariants

- The fixture runs in a fresh `0700` temporary directory with an isolated Git
  environment and stripped worker environment; `ORCH_DB` is never opened or
  written.
- `scripts/reviewer_pilot_rehearsal.py` never calls `build_review_adapter(` in
  production code, preserving the unwired gate enforced by
  `tests/test_review_worker.py` and documented in
  [review-worker.md](review-worker.md).
- Before printing, `validate_report` checks `lib.redact.redact` across all keys,
  values and serialized JSON and rejects missing simulated markers, credentials,
  URLs, absolute filesystem paths and raw diff or fixture payload text.

## Offline pass vs. live readiness

An offline rehearsal pass (`status == "passed"`, even with
`adjudication.preflight.contract_readiness == "ready"`) proves only that the
pilot, local worker contracts, negative controls and adjudication replay agree
on a 2-case synthetic fixture. It is **not** live readiness and authorizes no
live review or route change.

| Dimension | Offline rehearsal pass (`scripts/reviewer_pilot_rehearsal.py`) | Live readiness ([review-worker.md](review-worker.md) and [scripts/reviewer_pilot_preflight.py](../../scripts/reviewer_pilot_preflight.py)) |
| --- | --- | --- |
| Output authority | Always `"simulated": true`, `"live_readiness": false`, `"applied": false`, `"gate_effect": "none"`. | Real snapshot preflight with zero synthetic rows; `reviewer_pilot_preflight.py` rejects any `"synthetic": true` record into `shortfalls["synthetic"]` and withholds readiness. |
| Worker execution | Deterministic Python local doubles; no real `claude` or `codex` binary, no login, no spend. | Real CLI binaries validated with `probe_worker_bounds` (`unmet == ()`) and the Linux `/proc` subreaper validation in [review-worker.md](review-worker.md). Stock Codex remains refused on `unmet_bound:cost_ceiling` until its CLI enforces `--max-budget-usd`. |
| Cohort and maturity | 2 synthetic low-risk feature cases (`withhold` due to insufficient independent units). | Real eligible production history reconciled by [scripts/reviewer_pilot_preflight.py](../../scripts/reviewer_pilot_preflight.py) with pinned versions, mature outcomes, blinded `xai` judgments and feasibility checks over the target independent unit count. |
| Enablement gate | Default-off; never wires `build_review_adapter` or edits config. | Requires a dedicated enabling PR meeting the full enablement checklist in [review-worker.md](review-worker.md), human reviewer approval, Max's sign-off and a named rollback step. |
