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

## Audit observed mixed shares

Add `--audit` to compare requested, assigned and actual shares for the whole
repository, even after rollback. The required `--ticket` selects the individual
prediction only. The audit needs neither an active mix nor `--mix-evidence`.

```sh
python3 scripts/qa_routing_explain.py --factory-md factory.md --db snapshot.db --repo maxharris1/factory --ticket 763 --audit
```

Each policy counts a ticket once across retries, resumes and new heads.
The first primary job supplies the assignment. The latest primary job supplies
the state and the last lane with an agent. A different runner counts as moved.
Both percentages use all tickets in that policy and round to whole numbers.
Gemini trial lanes count toward `gemini-cloud`.

```text
Audit s1 r1: 6 tickets | moved 1 | unserved 1 | unreconciled 1 | unreadable 0
  claude-cloud: requested 40% | assigned 3 (50%) | actual 1 (17%)
  cursor-cloud: requested 30% | assigned 2 (33%) | actual 2 (33%)
  gemini-cloud: requested 30% | assigned 1 (17%) | actual 1 (17%)
  not observed: actual 2 (33%)
Audit unreadable QA jobs: 1
```

The audit shows the first five policies in creation order and counts the rest.
Labels show the saved version and project revision. A suffix distinguishes
policies with the same label. Within a policy, unreadable tickets have conflicting
assignments or unreadable lane data. The final count covers jobs the audit
cannot attribute from inline data. It never opens spilled details.

## Check a queued retry

Add `--as-of 2026-12-16T10:59:59Z` using the UTC cutoff of the authorized
snapshot. This compares the latest primary job and the saved backoff with that
time. It cannot reconstruct an earlier queue from a later snapshot.

For example, an ordered retry one second before expiry can show both lines
below even with two configured cloud runners when the pause has no cooldown
from this project.

```text
Ticket 1 predicted primary: claude-cloud | fallbacks: cursor-cloud
Ticket 1 queue: queued retry (project order) | age 3569s | claude-cloud paused for 1s until 2026-12-16T11:00:00Z | fallback at claim: no
```

With project order, a runner-wide pause alone makes the [worker](../../lib/qa_cloud.py)
wait. During this project's own circuit cooldown, the worker can consider
the second cloud runner for an unstarted primary. The explainer then shows
`fallback at claim: possible`. Check a fresh snapshot at or after `until`.
At equality this pause has expired. Other constraints can still delay the claim.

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

## Recover after a workspace refusal

When a PR is held at `awaiting-ok`, the hold approver can request one run on
the project's current primary. Copy the full 40-character lowercase head SHA
and the latest primary's run ID from the QA report source. Replace both
placeholders and post this as a new PR comment, without the code fence.

```text
<!-- orch:v1 kind=retry from=approver role=approver head=<head> -->

**Re-run QA on current primary**
<!-- qa-run <run-id> -->
Claude refused the workspace before submission.
```

Keep the command and run ID on separate, unindented lines. The
[dispatcher](../../lib/dispatch/qa.py) requires a reported `BLOCKED` run.
Every lane must show a launch failure and matching progress for that lane,
run, attempt and runner. Progress must end at `LAUNCH_CALLED` with
`workspace-refused`. A report or a generic `LaunchFailed` alone cannot establish this.

The trusted `qa.runners` must contain just Claude Cloud and Cursor Cloud in
the same environment, with the other runner now first. The outcome
`queued-primary-recovery` queues at most one replacement for the failed run.
It keeps the hold, head, base and scenarios. Normal claim, capacity and
[cooldown checks](#check-a-queued-retry) still apply.

A refusal queues no QA work. Check the recorded outcome before acting.

| Outcome | What prevented recovery |
| --- | --- |
| `rejected-retry-author` or `rejected-recovery-author` | The author lacks permission, the hold approver could not be confirmed, or the header uses the wrong identity. |
| `rejected-recovery-malformed` | QA is disabled, the SHA is incomplete or invalid, or the command or run ID is missing, repeated, in code or mixed with **Re-run QA**. |
| `rejected-recovery-not-held` | The ticket is stuck, outside `awaiting-ok` or no longer subject to the hold. |
| `rejected-recovery-hold-changed` | The hold changed, no longer blocks or cannot be verified. |
| `rejected-recovery-stale-head` | The SHA differs from the current or held revision. |
| `rejected-recovery-stale-attempt` | The run ID does not identify the latest primary at this head. |
| `rejected-recovery-no-proof` | Lane records or matching progress are missing. |
| `rejected-recovery-not-refused` | Evidence conflicts, submission is possible, the job moved or requeued, or the result shows another failure such as a timeout or product finding. |
| `rejected-recovery-ineligible` | Allocation, a saved assignment, a shootout, incompatible runners or environments, an unchanged primary or inconsistent lane bases prevent a switch. |
| `rejected-recovery-spent` | This head already had its one recovery, or the failed run is at attempt 3. |
| `rejected-retry-job-active` | Work is queued, running or still releasing its slot. |
| `rejected-retry-stopped` | The request predates an approver stop. |

Ordinary **Re-run QA** on this head keeps Claude even after the order changes.
It stops at attempt 2 with `rejected-retry-attempt-limit`; push a new head to
run QA again. After two Claude refusals, a recovery the head has not used names
the attempt-2 run and Cursor runs as attempt 3. Once the head spent its
recovery, both requests refuse.
An `answers` comment can resume a paused environment failure at `waiting-max`.
It cannot resume this hold. A fresh head uses normal runner selection.

In this example Claude retains attempt 1 and its `BLOCKED` result. Cursor's
run is attempt 2 even though its first lane starts at lane attempt 1.
The [provider report](../../lib/qa_provider_eval.py) counts Cursor's run as a
retry and excludes it from first-attempt comparisons.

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
