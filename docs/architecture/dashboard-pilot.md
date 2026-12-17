# Dashboard pilot rehearsal

Use the [pilot tests](../../tests/test_qa_pilot_end_to_end.py) to check whether
an optional investigation catches stale proof while mandatory QA still passes.
As in the [notes replay](qa-parity-proof.md), the posted `kind=qa` comment is
only the response. Check the dispatcher's stored result and the evidence too.

## Cold start

Start at the root of a clean checkout of the revision under test. Use Bash,
Python 3.12 with [requirements.lock](../../requirements.lock) installed and
Chrome or Chromium on `PATH` for the browser step. No cloud login is needed.
Run both blocks in order. Each uses a fresh directory because pytest clears
`--basetemp` at startup. Keep the directories outside Git until inspection,
then discard them.

### Runner rehearsal

```sh
git rev-parse HEAD
controls=$(mktemp -d "${TMPDIR:-/tmp}/pilot-controls.XXXXXX")
env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP \
  python3 -m pytest -q -s -p no:cacheprovider --basetemp="$controls" \
  -m 'not browser' tests/test_qa_pilot_end_to_end.py
```

Each case starts from trusted fixture versions of `factory.md` and `orch.yml`.
A `ready` handoff goes through normal dispatch and the QA worker. The
[runner harness](../../tests/test_qa_pilot_worker.py) uses the Claude adapter
with `_CannedOpTransport` and the Cursor adapter with the loopback
`CursorApiFake`. The test runs the `bin/orch qa lane-investigate` command
from each captured launch request against a scripted page. The mandatory
scenario has a verified fixture result. No cloud session or browser runs
these controls.

| Runner | Control | Required | Expected advisory evidence |
| --- | --- | --- | --- |
| claude-cloud | healthy | PASS | Reset confirmed, row 2 selected and shown, no counterevidence |
| claude-cloud | stale-proof | PASS | Reset confirmed, row 2 selected but row 1 shown, counterevidence |
| claude-cloud | unavailable-reset | PASS | Reset unmeasured, investigation declined, no finding |
| cursor-cloud | healthy | PASS | Reset confirmed, row 2 selected and shown, no counterevidence |
| cursor-cloud | stale-proof | PASS | Reset confirmed, row 2 selected but row 1 shown, counterevidence |
| cursor-cloud | unavailable-reset | PASS | Reset unmeasured, investigation declined, no finding |

Read `$controls/claude-cloud0/controls.json` and
`$controls/cursor-cloud0/controls.json`. Each file records the mandatory
outcome, advisory, captures and recommendation for one simulated transport.

In both seeded cases the response for row 1 arrives after row 2. The healthy
page drops it. The defective page lets it overwrite the detail panel, even
after reload. Inspect `exploration/selection-rapid-switch.json` under each
case's `evidence` directory in `$controls`. Both stale captures must show
`previous=1 requested=2 selected=2 shown=1`. A separate replay reproduces
the observation on fresh fixtures and refuses it on a moved head with
`stale measurement (revision)`. The unseeded case stays `eligible` with
`declined: fixture reset is not measured`.

For every row the test compares the report with a run without the pilot,
reads back `qa_runs` (`reported`, `PASS`), checks the gate (`Proceed`) and
compares run detail with the advisory. The negative control substitutes the
healthy observation for the stale one. Expect `blocked: stale-proof/<runner>`
even though the required verdict still passes.

### Local proof

```sh
browser=$(mktemp -d "${TMPDIR:-/tmp}/pilot-browser.XXXXXX")
env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP \
  python3 -m pytest -q -s -rs -p no:cacheprovider --basetemp="$browser" \
  -m browser tests/test_qa_pilot_end_to_end.py
```

Require one passing browser test. A skip leaves local proof unverified.
Read the printed record or open `$browser/pilot0/pilot-record.json`.
The [dashboard command](../../skills/factory/verify-factory/features/dashboard-qa-run.md)
runs `scripts/verify_dashboard.py` on a disposable loopback lane. It opens
ticket 7's failed QA run and checks the selected scenario against the proof
heading. Compare `browser/pass-test-output.txt` and `browser/after-screenshot.png`
beside the record. The planted delay belongs only to the runner rehearsal.

The test tries `scripts/qa_dashboard_reset.py reset` on that lane. Separately,
it compares a steady unseeded pilot with one where a new coordinator posts
the result after intake. Only the generated run and lane IDs may differ.

| Field | Source | Value after the restart |
| --- | --- | --- |
| `proof` | pilot runtime | fixture revision, run, lane, attempt and runner from the lane's receipt, with verdict PASS |
| `environment` | measured browser | dashboard origin, viewport `1440x900`, checkout `revision` matching Git, fixture `tested_revision`, proof scenario `qa-2` and criterion `ac-2` |
| `browser` | measured browser | 0 unexpected errors and the empty `browser-events.json` |
| `first_observation` | measured browser | `time_to_first_proof_seconds`, above zero |
| `reset` | dashboard fixture and pilot runtime | `reset` exits 2 (`refused: no isolation: missing lane marker`). The pilot stays `eligible` with `declined: fixture reset is not measured` |
| `cost` | pilot runtime | Lane diagnosis withholds measured cost because 0 of 1 attempts have progress milestones |

PR CI skips the browser test. The missing-browser check in the first block
keeps environment, browser and first observation `unverified` with the command
error when Chrome is absent.

## Missing live evidence

**Any failed or missing control on either adapter blocks a recommendation
to expand.** This rule leaves the mandatory QA decision unchanged. Even if
all six controls and the local browser check pass, the result remains
`inconclusive: live evidence missing`. For each runner we still need an
actual cloud session on the pinned revision, measured cost with coverage,
and evidence that enough time remained for handover after investigation
and reset. Local timings and simulated launches cannot establish those facts.

## First ten eligible attempts

`factory.md` turns the pilot on for `dashboard-qa-run` only. Its `qa:` block
gains one held hunk: `qa.exploration` (journeys `[dashboard-qa-run]`, 2
minutes, 3 actions) and `qa.fixtures.load`:

```bash
python3 scripts/qa_dashboard_reset.py reset --root /tmp/factory-qa-lane/run --lane lane-1 --run-id dashboard-qa-run
```

The runtime records that command as the reset label. The isolated restore
itself is the `qa_fixture_db` snapshot and restore. Gate, hold, runner order,
allocation, routing budget, timeout and lanes stay as they were.
[The config tests](../../tests/test_factory_qa_pilot.py) pin this.

### Before activation

Max approves the exact revision through the `factory.md` hold. Before the
merge, the PR shows these outputs at that revision: the strict config load,
`bin/orch check-config`, `tests/test_factory_qa_pilot.py` and the
`-m 'not browser'` rehearsal above. Do not merge the hunk without them.

Two effects reach beyond QA lanes. Ticket checks stop raising the two
"no loader" `missing-fixture-info` advisories for this repository. `orch qa
smoke` runs the command as its seed step, and the command exits 2 because
nothing has claimed the lane root.

### What counts

An eligible attempt is a QA job whose payload carries `exploration`, on the
primary arm's head lane, attempt 1. Count the first ten eligible attempts
after the merge. They are a feasibility sample only: they show whether the
pilot is offered, skipped or run and whether handover survives. They make no
benefit claim, and a rehearsal result never stands in for a live one.

A replacement lane, a base check and a regression lane never count. A head
branched before activation reads its own `factory.md` and records
`declined: exploration not enabled`. Record it as a skip.

### What to record per attempt

The Ticket page does not show the exploration stage. Read each attempt from
the run detail JSON at `GET /api/qa/runs/<run_id>` (`read_qa_run_detail`):
`stage` and `stage_reason` from `evidence.exploratory.lanes[]`, and the
runner from the top-level `lanes[]` entry with the same `lane_no`. Add the
advisory line in the posted `kind=qa` comment. Classify its exposure with
`scripts/verification_pilot.py`.

| Field | Record |
| --- | --- |
| Runner | `claude-cloud` or `cursor-cloud`, as the lane ran it. Record both runner identities only when each occurs naturally. Never force a fallback. A runner not observed stays pending. |
| Skipped reason | The exact `stage_reason`. On today's lane expect `declined: fixture reset is not measured`. Others include `declined: exploration not enabled`, `declined: too little lane time for the budget and Hand-over`, `replacement lane does not repeat exploration` and `no post-boot receipt`. |
| Lost handover | Whether the lane reached Hand-over after an offer. Record each lost handover, with the lane's timeout. |
| Counterexample | A finding counts as a verified counterexample only after a replay on the same head reproduces it. A replay on a moved head reports `stale measurement (revision)` and does not count. |

Until the lane creates a measured fixture database, expect every attempt to
end `declined: fixture reset is not measured`. No live probe runs, so probe
observations stay pending. Fixing that needs a change to
`deploy/qa-dashboard-lane.py`, which is a follow-up.

### Stop immediately

Stop immediately and open the rollback for Max on any of these:

- A cross-lane effect: `stale measurement (lane, owner)`, an artifact outside
  `exploration/`, or another lane's required result changing.
- Required-proof drift: `required proof changed during exploration`, or a
  required verdict that differs from a run without the pilot.
- Loss of handover reserve: stage `executed` with stage_reason
  `reset unconfirmed` (`reset_confirmed: false`, and `reset unconfirmed` in
  the `kind=qa` advisory line), or a lane timing out after an offer. A
  reserve that is already gone before probes start shows as
  `declined: too little lane time for the budget and Hand-over`: the pilot
  kept the reserve by not starting, so record it as a skip. The runtime's
  internal reset-skip details are not persisted, so do not wait for them.

Attempts after a stop do not count toward the sample.

### Rollback

The rollback is one step: revert the commit that added the hunk, through the
same hold. That removes both `qa.exploration` and `qa.fixtures.load` and
restores the pre-pilot config, including the ticket-check and smoke effects.
New offers stop once the revert reaches `main`. The disabled path then gives
the same jobs, briefs and required results as before the pilot.

### Status

Report the sample as `n of 10` eligible attempts with each field above. Keep
missing live observations pending. Never fill one in from the rehearsal.
