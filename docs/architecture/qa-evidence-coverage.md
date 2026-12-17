# QA evidence review coverage

A primary QA pass can reach handoff without an independent evidence review.
The [evidence coverage reader](../../scripts/qa_evidence_coverage.py) measures
how often a primary QA `PASS` or `PARTIAL` report received a bound independent
evidence review within one repository and one UTC interval. It runs offline
against a disposable frozen Factory SQLite snapshot, makes no writes, provider
calls, network requests or operational actions, and changes no QA, review or
shipping policy. The separate origin decision stays with `#3182`.

```sh
env -u ORCH_DB python3 scripts/qa_evidence_coverage.py \
    --project maxharris1/factory --db snapshot.db \
    --since 2026-12-08T00:00:00Z --until 2026-12-15T00:00:00Z --format json
```

## Four distinct concepts

The reader keeps four stages separate and never equates one with another:

1. **QA execution:** a primary-arm QA run (`qa_runs.arm = 'primary'`,
   `scope != 'none'`) that recorded a `PASS` or `PARTIAL` report.
2. **Automated audit:** lane receipt and manifest auditing (`lib/qa_audit.py`)
   performed during QA collection. Passing an automated audit is not an
   independent evidence review.
3. **Queued or pending independent review:** a review job with
   `action = 'review'` and `detail.source = 'qa-evidence'` bound to the exact
   report and still open (or awaiting verdict handling) at the cutoff.
4. **Recorded independent approval:** a `qa_evidence_approvals` row joined to a
   `handled_comments` outcome of `evidence-check-approved`, a pre-cutoff
   `handled_times.handled_at`, and a finished pre-cutoff `qa-evidence` review
   job bound to the exact project, ticket, head and report.

A semantic code review approval alone (`APPROVE` without a bound
`qa-evidence` approval) counts as **zero** evidence approvals.

## Time basis and cutoff

- **Window:** half-open UTC interval `[since, until)`. Both bounds must be
  explicit UTC ISO-8601 timestamps with `--since < --until`.
- **Report time (`qa_runs.finished_at`):** places each primary `PASS` or
  `PARTIAL` report before the window (`< since`), in the window
  (`since <= finished_at < until`), or after the window (`>= until`).
- **Check creation time (`jobs.created_at`):** only `qa-evidence` review jobs
  with `created_at < until` exist at the cutoff. A check can count only if
  `qa_runs.finished_at <= jobs.created_at`. The [dispatcher](../../lib/dispatch/qa.py)
  records the report ID and finish time together in `QaCoordinator.record`.
  Both `_check_on_pass` and the [blocking gate](../../lib/dispatch/verdict/t4.py)
  need that ID to queue a check. Reporting and queuing can share a clock tick.
- **Completion time (`jobs.finished_at` and `handled_times.handled_at`):** a
  check counts as completed (`approved` or `other_outcome`) only when both its
  job finish and its handled verdict timestamp are strictly earlier than
  `--until`. A valid check remains `pending_check` if its finish or approval
  falls at or after the cutoff. A later approval cannot rewrite an earlier window.
- **Superseding time:** a report recorded as `state = 'stale'` was superseded
  on arrival. A report marked `state = 'cancelled'` with `reason = 'rerun-qa'`
  is superseded at the cutoff only when a replacement primary run on the same
  `(repo, ticket_id, head)` has `started_at` in `[finished_at, until)`. If the
  replacement started at or after `--until`, the earlier report remains active
  in the earlier window.

## Denominators, binding and dispositions

Primary `PASS` and primary `PARTIAL` reports are counted separately, keyed by
distinct `(lower(repo), ticket_id, lower(head), comment_id)`:

- Carried no-run rows (`scope = 'none'`) and shootout-arm runs
  (`arm = 'shootout'`) are excluded from the primary report denominator and
  tallied separately under `observations`.
- Superseded reports are excluded from the active `in_window` denominator and
  tallied separately under `superseded`. An approval bound to a superseded
  report never transfers to its replacement report.
- Evidence review jobs and approvals bind strictly to exact
  `(lower(repo), ticket_id, lower(head), report_id)`. Rows from another
  repository, ticket, commit SHA or report ID never satisfy a report.
- Multiple or duplicate `qa-evidence` jobs for the same report never inflate
  the report denominator; extra jobs are counted under
  `observations.duplicate_evidence_jobs`.

Each active in-window report receives exactly one disposition at the cutoff:

- `approved`: at least one bound `qa-evidence` job completed with a verified
  `evidence-check-approved` record strictly before `--until`.
- `pending_check`: no completed approval and no unknown bound job, and at least
  one bound `qa-evidence` job was still queued, running, finished at or after
  `--until`, or awaiting verdict handling at `--until`.
- `other_outcome`: all bound `qa-evidence` jobs settled before `--until` to
  non-approval outcomes, grouped into `revised`, `blocked`, `rejected`,
  `job_failed`, `job_cancelled` and `other`.
- `no_observed_check`: zero bound `qa-evidence` jobs existed before `--until`,
  split into:
  - `terminal_absence`: positive pre-cutoff history shows the evidence-check
    opportunity closed (a `ticket_transitions` transition into a terminal state
    `merged`, `done`, `refused`, `abandoned` before `--until`; a post-report
    transition in `[finished_at, until)` into `handed-off`, `merge-queue`,
    `waiting-external`, `capped`, `blocked`, `fixing` or `building`; or a
    post-report non-evidence job or QA run on a different head before
    `--until`).
  - `unresolved`: no bound evidence job and no terminal/post-gate closing
    history before `--until` (for example, code review still open, or a
    `gate: report` ticket handed off before QA reported and not yet merged or
    closed at `--until`).
- `unknown`: incomplete identity, history, timing or schema prevents a sound
  classification.

`approved_over_in_window` divides `approved` by `in_window`.
`approved_over_resolved` divides `approved` by
`approved + other_outcome + no_observed_check.terminal_absence`, keeping
pending checks, unresolved observations and unknowns out of the resolved
denominator.

A job created before its report cannot count as approved or pending, even if
the verdict came later. The active report stays in `in_window`. If another
bound job proves approval, the reader counts the report once as `approved`.
Otherwise it counts once as `unknown` with reason `incomplete_timing` and
stays out of the resolved denominator.

## Unknowns

Incomplete identity, history, timing or schema always surfaces under `unknown`
and `unknowns` rather than being coerced to zero or silently dropped:

- `incomplete_identity`: missing or blank `ticket_id` or `comment_id`,
  non-40/64-hex `head`, corrupt `jobs.detail` JSON, missing or conflicting
  `report_id` on a `qa-evidence` job (when a snapshot has spilled `evidence`
  and no `job-detail/<job_id>.json` sidecar, standard `_queue_evidence_check`
  keys fall back strictly to matching `review:<repo>\x1f<ticket>:<head>:r<n>:qa-<report_id>`
  while retry or resumed keys without a sidecar surface as `incomplete_identity`),
  or contradictory `scope = 'none'` with a `comment_id`.
- `incomplete_timing`: missing, non-finite or inverted `started_at` /
  `finished_at` / `created_at` / `handled_at`, a `rerun-qa` cancellation with
  no replacement run to date superseding, or invalid `ticket_transitions.at`.
- `incomplete_history`: missing `ticket_transitions` rows for a report with no
  observed check, orphan or mismatched `qa_evidence_approvals` rows,
  `evidence-check-approved` without a matching `qa_evidence_approvals` row, or
  unexpected run/job states.
- `missing_schema`: absent required tables or columns. When `qa_runs` itself is
  unavailable, `status` reads `unavailable` and `missing_schema` records the
  gap.

## Read-only, redaction and non-claims

The reader opens snapshots with `mode=ro&immutable=1` and
`PRAGMA query_only = ON`. When `-wal`, `-shm` or `-journal` sidecars exist, it
copies the database into a temporary directory and reads the copy while reading
any `job-detail/` sidecars read-only from the snapshot directory. Snapshot
bytes never change.

Both JSON and text output are strictly aggregate counts, rates and controlled
vocabulary labels. Output excludes file paths, repository slugs, PR or ticket
identifiers, commit SHAs (full or short), run/job/comment/report/lane IDs,
URLs, runner or bot logins, comment bodies and raw evidence.

The report makes no operational or semantic claims beyond recorded state:

- It never infers why an evidence check is absent from silence
  (`caveats.absence_cause = "not_inferred_from_silence"`).
- It never claims an evidence link was accessible
  (`caveats.link_accessibility = "not_verified"`).
- It never claims a recorded approval was substantively correct
  (`caveats.approval_correctness = "not_verified"`).

## Reproducing the controls

Run the offline replay test suite (which drives both blocking-Harness controls
from [`tests/test_qa_gate_table.py`](../../tests/test_qa_gate_table.py) — an
approval followed by `BLOCKED` and a `PASS` retry without an evidence link
handing off directly, and the same sequence with a recognized `Evidence:` link
queuing an evidence review — plus approval, rejection, retry, superseded
report, duplicate job, cross-project isolation, cutoff immutability,
unresolved vs terminal absence, unknowns, read-only and redaction checks):

```sh
env -u ORCH_DB python3 -m pytest -q -p no:cacheprovider tests/test_qa_evidence_coverage.py
```

To inspect a disposable snapshot directly without modifying it:

```sh
env -u ORCH_DB python3 scripts/qa_evidence_coverage.py \
    --project <owner/repo> --db /path/to/disposable-snapshot.db \
    --since 2026-12-08T00:00:00Z --until 2026-12-15T00:00:00Z --format text
```
