# Explaining a QA runner choice

The saved QA share in routing settings does not choose the cloud QA runner. The
dispatcher uses `qa.allocation` when `factory.md` has one. Otherwise it uses the
first entry in `qa.runners`.
[`scripts/qa_routing_explain.py`](../../scripts/qa_routing_explain.py) shows the
saved shares beside the dispatcher's prediction for each ticket and any recorded
assignment. Run it before changing routing.

## Usage

Copy the worker database to a standalone file first. The explainer refuses
`$ORCH_DB` itself and any file with `-wal`, `-shm` or `-journal` files next to it.

```sh
sqlite3 "$ORCH_DB" ".backup snapshot.db"
```

From the repository root, pass trusted project config, the snapshot, the
repository and up to 20 tickets:

```sh
python3 scripts/qa_routing_explain.py --factory-md factory.md --db snapshot.db --repo maxharris1/factory --ticket 763
```

With a 40/30/30 saved mix and a `qa.allocation` revision 2 that sends every new
ticket to Cursor, a ticket that already moved from Claude to Cursor prints:

```text
Requested QA shares (routing v1): claude 30%, cursor 40%, gemini 30%
The saved QA shares do not select the cloud QA runner.
Policy: qa.allocation r2 | qa.gate: block
1. claude-cloud: fallback (model unknown)
2. cursor-cloud: eligible (model unknown)
codex: unsupported
gemini: unsupported
Ticket 1 predicted primary: cursor-cloud | fallbacks: claude-cloud
Ticket 1 recorded: assigned claude-cloud | actual cursor-cloud | reason launch-usage-limit | state terminal | same policy: no
```

Add `--format json` for the same fields as JSON. The exit code is `0` when the
policy is valid, `1` when `qa.allocation` is invalid (the report still prints the
dispatcher's `qa.runners` fallback) and `2` for bad arguments or unreadable input.

## Check a queued retry

Add `--as-of 2026-12-16T10:59:59Z` using the UTC cutoff of the authorized
snapshot. This compares the latest primary job and the saved backoff with that
time. It cannot reconstruct an earlier queue from a later snapshot.

A runner-wide pause without a matching project circuit can look like this one
second before expiry, even with two configured cloud runners.

```text
Ticket 1 predicted primary: claude-cloud | fallbacks: cursor-cloud
Ticket 1 queue: queued retry (project order) | age 3569s | claude-cloud paused for 1s until 2026-12-16T11:00:00Z | fallback at claim: no
```

For an ordered primary the [worker](../../lib/qa_cloud.py) can consider
the second runner during an active pause when this project has also reached
its failure threshold. The saved runner must still be first in the current
two-cloud order, with no allocation or shootout and no lane for this run.
The same snapshot then shows `fallback at claim: possible`. Check the actual
launch separately. The backup still needs capacity, quota and placement.
At equality with `until` the pause has expired.

With a persisted assignment, the worker can consider a saved fallback at
claim, even if its allocation weight was zero. The remaining seconds apply
to the selected runner. They do not predict how long the job will wait.
Neither the prediction nor the pause establishes availability, an attempted
move or a launch. The pause applies across projects and carries no cause.

In JSON, `queue.age_seconds` measures time since this job was created. Activity
refreshes leave that time intact. Measure provider time from accepted lanes
separately. A later attempt or another primary job on the same ticket and head
counts as a retry. Other tickets on the runner remain independent.

An absent backoff row shows `missing`, an unreadable pause shows `unknown`
and an elapsed one shows `expired`. Missing jobs show `not observed`.
The explainer leaves unreadable job details unresolved and never retrieves
them from files next to the database.

## Guarantees

- It is read-only. It opens the snapshot with `mode=ro&immutable=1`, writes no
  rows or files, starts no process and opens no network connection.
- The output is bounded. There are at most 20 tickets and a fixed runner list.
  It shows at most 5 policy findings and a count of the rest.
- The output is redacted. Tickets are labelled by argument position. It never
  prints the repository, ticket, job, run, assignment or agent ids, the policy
  digest, paths or QA prompt steps. An unknown `qa.allocation` key is reported
  without its text. Unreadable or malformed input exits `2`
  with a fixed message on stderr and nothing on stdout.

[`test_explain_3_read_only_bounded_redacted`](../../tests/test_qa_routing_explain.py)
checks these guarantees and runs the usage command above as written.
