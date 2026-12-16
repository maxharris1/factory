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

## What is simulated

These runs use a loopback lane server and a scripted page. They do not start a
browser. The delayed row change and the stale detail panel are page
simulations, and the cloud runner is a fake that records the launch. None of
this counts as measured browser behavior. No cloud agent, container or paid
service runs.
