# What the operator sees after a main repair

A closed issue can still be waiting for verification. In the
[sequence test](../../tests/test_main_repair_sequences.py), ordinary ticket #42
makes that wait visible. Its PR opens only when the feeder accepts fresh green.

| Starting state | What arrives | What the operator sees |
| --- | --- | --- |
| Clear | Required check fails at revision A, run 900 | Issue #900 and repair PR #501 open. Ticket #42 waits. |
| Repair open | #501 merges into main and #900 closes | Verification starts. No repair issue is open, but #42 still waits. |
| Verifying | The original red, an older failure, a pending check, a cancellation on A, or stale green | The feeder keeps tracking #900. It files nothing and keeps #42 blocked. |
| Verifying | Run 960 fails at a different revision B | The feeder retires #900 and opens #901 with B's failure and a new repair PR. Ticket #42 waits. |
| Verifying | Run 970 passes on a fresh revision | The feeder retires #900 and opens the PR for #42. |
| #900 closed without a merge | A required check is red, even the original run 900 | The feeder refiles once as #901 and opens its repair PR. Pending checks and older green leave #42 waiting. |
| #901 open | Another red observation | The same revision needs no update. A change of revision adds evidence in a comment on #901. No third issue or repair PR opens. |

## Bound and coverage

Each trace starts with red and one closure. The test takes every ordered pair
of the observations below, including both orders of different observations and
all identical pairs. Between the two polls it recreates the feeder and queue
against the same SQLite file and fake GitHub.

| Observation | Required check returned by the fake tracker |
| --- | --- |
| `red` | Failure on A, run 900 again |
| `pending` | No conclusion yet on B, run 910 |
| `cancelled` | Cancelled check on A, run 920 |
| `stale-green` | Success on B from an older run, 880 |
| `older-red` | Failure on another revision from an older run, 890 |
| `new-red` | Failure on B, run 960 |
| `rerun-green` | Success on A, run 930. Only the merged case requires a different revision to verify the repair. |

The merged case covers 7 × 7 pairs and the unmerged case covers 6 × 6.
Each ends with two observations of `new-red`. One additional merged trace
goes from pending through restart and stale green to fresh green. That gives
**86 traces, 429 polls**, with at most five polls, one closure and one restart
per trace. Polls advance the clock by one minute, well inside the three-hour
verification window. The deadline has its own
[feeder tests](../../tests/test_feeder.py).

**Progress assumption.** Polls continue, the tracker responds, and a distinct
newer failure becomes visible before the deadline. The first poll that sees
it while verifying must open #901 and its repair PR. A replay must leave just
that one repair actionable. The bound says nothing about when CI will finish.

## Reproduce a disagreement

```sh
env -u ORCH_DB python -m pytest -q tests/test_main_repair_sequences.py
```

The model predicts actions from event names and its own history. Each poll
compares them with the real `main_fix.decide` actions inside `Feeder.feed_once`,
then checks the tracker issues, evidence, comments, PRs, stored repair rows
and #42's intake state. On disagreement the test retries shorter subsequences
in increasing length on fresh databases, preserving the initial red and the
closure for any subsequent polls. Pytest shows the shortest failing replay
and the assertion that failed.

The extra fault-injection test hides the merge from the decision function.
It must reduce `red → merge → pending → restart → red → new-red` to
`red → merge → red`. The faulty decision retires #900 and files again when
the operator should still be waiting.
