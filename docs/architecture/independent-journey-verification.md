# Independent journey verification

The [offline verifier](../../scripts/journey_verify.py) takes the original promise
from a frozen batch, observes a pinned head in a fresh session and compares a
reproduced failure with the base. The [runner boundary](../../knowledge-base/ARCHITECTURE.md#what-does-the-offline-journey-verifier-see)
keeps the comparison roles private. Results carry `verifier=journey-verify`,
`mode=offline-rehearsal` and `scope=control`. A rehearsal earns no production
credit. It leaves required QA, approvals, merge and scheduling unchanged.

## Run the browser control

Run from the repository root with Python 3, the project dependencies and local
Chrome or Chromium. Allow loopback for the fixture and block outbound services.
Use only synthetic data or an explicitly supplied private, redacted local export.
Keep the batch, output and screenshots outside Git.

```sh
(
  set -eu
  unset ORCH_DB
  scratch=$(mktemp -d "${TMPDIR:-/tmp}/journey.XXXXXX")
  trap 'rm -rf "$scratch"' EXIT
  python3 scripts/journey_verify.py control-batch --out "$scratch/batch.json"
  python3 scripts/journey_verify.py select --batch "$scratch/batch.json" \
    --project journey-control --as-of 2026-12-19T00:00:00Z
  python3 scripts/journey_verify.py run --batch "$scratch/batch.json" \
    --out "$scratch/run" --rehearsal --adapter journey-control=browser-control
)
```

This example prints JSON and removes the scratch directory on exit. For a
resume test, repeat `run` inside the subshell before it exits. To keep evidence,
use a dedicated private directory and retain it between invocations.

`control-batch` writes a synthetic v1 batch file. For an existing frozen v1
export, skip that step and point `--batch` at the file. Use its own project and
cutoff. Both `select` and `run` accept `--project ID`, `--digest DIGEST` (the
expected colon-grouped `provenance.input_digest`) and `--as-of UTC` (inclusive,
defaults to `exported_at`, cannot be later).

`select` previews the checks without execution. Approved or integrated revisions
with scenarios qualify. Pending work and candidates without scenarios remain
visible as `held`. Repeated events appear as `duplicate`. The report preserves
`required_qa` separately from the independent verdict.

## Choose an adapter

`run` requires `--rehearsal`. Only the trusted operator supplies
`--adapter PROJECT=NAME`. The default catalog registers `browser-control` for
`journey-control` alone. Add `--chrome /path/to/chromium` to choose the local
executable. A refusal exits 2 and prints `refused: <reason>` on stderr.

| Input | Refusal |
| --- | --- |
| Missing rehearsal flag | `rehearsal-required` |
| Any batch key containing “adapter” | `candidate-selected-adapter` |
| Unregistered name or binding to another project | `unknown-adapter` or `foreign-adapter` |
| Wrong expected project | `project-mismatch` |
| Unsafe destination | `unsafe-output-dir` |

For another project, the first missing capability is an isolated adapter that
can open its pinned revisions, reset the fixture and observe the promised steps
with read-only effects. Register it for that project in `AdapterCatalog` before
binding it. Without a binding, a fresh run reports `execution=missing-adapter`
and `verdict=unavailable(adapter)` for each eligible entry. It records a null
`provenance.adapter` and creates no ledger.

## Calibrate the measurement

The [recovery-intersection-v1 fixture](../../scripts/journey_browser_control.py)
serves an upload failure on loopback. The adapter maps revisions to layouts.
It checks the same subject at 1365×900 with a mouse and at 390×844 with touch.
Before scrolling, the browser measures how much of the explanation and retry
button survives clipping by ancestor elements. Both need at least 99.9% of
their area, the explanation must be present and the button must pass a hit
test at its center. A DOM presence check alone would miss the clipped text.

| Journey | Default layout | Control verdict |
| --- | --- | --- |
| `recovery.clean` | clean | `supported` |
| `recovery.clipped` | clipped on the phone | `contradicted` (`introduced` against the clean base) |
| `recovery.restored` | repaired | `supported` |

In the [command tests](../../tests/test_journey_verify.py),
`test_verdict_follows_measurement_not_fixture_label` swaps the clean and clipped
layouts behind unchanged heads. The first two verdicts reverse. Missing Chromium
yields three incomplete `unavailable(chromium)` results and no contradiction.

## Inspect private output and resume

Keep both `--out` destinations outside the checkout, `ORCH_STATE_DIR`,
`ORCH_DASHBOARD_DIR`, `~/.local/state/factory` and `/srv/orch`. Use a private
parent for the batch file (0600). The writer preserves existing parent permissions.
For `run`, `--out` names a directory (0700). Files have mode 0600.

- `results.json` mirrors stdout. Match `project`, `parent` and `journey` to
  [parent cohort](../../lib/eval_parent_cohort.py) units. Keep `intent_revision`
  and the colon-grouped `base` and `head` with each comparison.
- `ledger.jsonl` records started and finished attempts. An interrupted or
  incomplete attempt can run again. See `prior_incomplete_attempts` on each row
  and `unresolved_incomplete` for event IDs still awaiting completion.
- `artifacts/journey-run/` holds masked PNGs under extensionless
  [object keys](../../lib/journey_run.py). The report counts verified artifacts.

The ledger identifies an event by project, parent, intent revision, journey,
head and protocol (the `--protocol-version` value, default `journey-verify/1`,
plus the challenge digest). In the same output directory, completed events
return as `already-finished` without another observation. A different base for
the same event triggers `base-mismatch`. A new head creates a new event. Use
a fresh directory to measure the same head again. This control measures only
the local fixture and cannot replay a project's live environment.

## Check the contract

```sh
env -u ORCH_DB python3 -m pytest tests/test_journey_verify.py
python3 scripts/check_invariants.py --check-prose
```

Check that the browser tests ran. They skip when the test harness cannot find
Chrome or Chromium.
