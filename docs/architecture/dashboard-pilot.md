# Dashboard pilot rehearsal

The [rehearsal](../../tests/test_qa_pilot_end_to_end.py) checks that the
optional post-boot investigation can catch a planted defect next to the
journey under test while the mandatory QA check stays unchanged. As in the
[notes replay](qa-parity-proof.md), the posted `kind=qa` comment is only the
response. The durable outcome is the `qa_runs` row that the dispatcher records
from that comment, the `decide_gate` action it leads to, the run detail and the
stored exploration record.

## Healthy and stale-proof runs

Each run starts from a trusted `factory.md` and `orch.yml` fixture. A `ready`
handoff is dispatched normally, the real QA worker launches the lane, and the
lane runs the delivered `bin/orch qa lane-investigate` command on a seeded
scratch fixture. After the worker posts its report, the dispatcher reads it
back and records the result.

```sh
env -u ORCH_DB python3 -m pytest -q -p no:cacheprovider tests/test_qa_pilot_end_to_end.py
```

| Case | Page behavior | Mandatory check | Advisory `selection-rapid-switch` |
| --- | --- | --- | --- |
| healthy | The row 1 response arrives late, after row 2 is selected. The page drops it and shows row 2. | PASS, recorded `reported`, gate `Proceed`, same fields as a run without the pilot | No counterevidence |
| stale-proof | The same late response overwrites the detail panel, so it keeps proof of row 1 after reload. | Same as healthy | `previous=1 requested=2 selected=2 shown=1`, bound to the dispatched head |

The defective case is run twice on fresh fixtures, and both runs capture the
same values. When the stored record is replayed against another head, it is
refused as `stale measurement (revision)` and yields no finding.

## Restart and unavailable reset

The pilot record keeps six fields together. Each field names its source, so a
pilot-runtime value is never shown as measured browser behavior.

```sh
env -u ORCH_DB python3 -m pytest -q -s -p no:cacheprovider -m browser tests/test_qa_pilot_end_to_end.py -k survives
```

The test runs the local
[dashboard-qa-run](../../skills/factory/verify-factory/features/dashboard-qa-run.md)
command with `--scratch-dir` in a local Chrome or Chromium, then runs
`scripts/qa_dashboard_reset.py reset` on that lane. It runs the pilot twice on
an unseeded lane: once with the normal worker and once where the first worker
takes in the result and a new coordinator posts it. The test prints the record
from the restarted run. Apart from the random run and lane ids, it equals the
record from the run without a restart.

| Field | Source | Value after the restart |
| --- | --- | --- |
| `proof` | pilot runtime | revision, run, lane, attempt and runner from the lane's receipt, with verdict PASS |
| `environment` | measured browser | dashboard origin, viewport `1440x900`, checkout revision, fixture `tested_revision`, proof scenario `qa-2` and criterion `ac-2` |
| `browser` | measured browser | 0 unexpected errors and the empty `browser-events.json` |
| `first_observation` | measured browser | `time_to_first_proof_seconds`, above zero |
| `reset` | dashboard fixture and pilot runtime | `reset` exits 2 (`refused: no isolation: missing lane marker`). The pilot stays `eligible` with `declined: fixture reset is not measured` |
| `cost` | pilot runtime | lane diagnosis withholds the measured cost: 0 of 1 attempts have progress milestones |

When no browser is available, `test_missing_browser_leaves_environment_unverified`
runs in normal CI. It records the environment, browser and first-observation
fields as `unverified` with the command's error, never with a fixture or
simulated value. PR CI skips the `browser` test, so its proof is a local run.

## What is simulated

The healthy and stale-proof runs and the pilot half of the record use a
loopback lane server and a scripted page. They do not start a browser. The delayed row change and the stale detail panel are page
simulations, and the cloud runner is a fake that records the launch. None of
this counts as measured browser behavior. No cloud agent, container or paid
service runs.
