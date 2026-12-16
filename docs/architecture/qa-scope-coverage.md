# QA scope coverage

A busy shift can end with no cloud QA observations. The
[coverage reader](../../scripts/qa_scope_coverage.py) shows why. For one
repository and one UTC interval, it counts the QA scope decisions and the
ready evidence that a frozen Factory snapshot holds. It changes no
eligibility, gate, routing or scenario.

```sh
env -u ORCH_DB python3 scripts/qa_scope_coverage.py \
    --project maxharris1/factory --db snapshot.db \
    --since 2026-12-08T00:00:00Z --until 2026-12-15T00:00:00Z --format json
```

## Counting

- **One decision per head.** `QaCoordinator._decide` in
  [`lib/dispatch/qa.py`](../../lib/dispatch/qa.py) writes no new decision when
  a `qa_runs` row already exists for the repo, ticket and head. A run with a
  shootout arm still writes one row per arm. The reader therefore collapses
  `qa_runs` to one decision per lowercased repo, ticket and full 40-character
  head, and dates it by its earliest `started_at`.
- **Half-open interval.** A decision dated before `--since` is `carried_in`.
  One dated at or after `--until` is `after_window`. Only `in_window`
  decisions get a category and a line in `in_window_heads`. A carried-in head
  stays carried in when it gains later rows inside the interval.
- **Expected attempts.** Each accepted ready queues a review job on the ready's
  head. The reader collapses `jobs` rows with `action = 'review'` the same way,
  so a repeated ready on an unchanged head adds no expected attempt.
- **Categories.** Each in-window decision gets one category from its earliest
  row, following `decide_scope`:
  - `qa-not-required`: no live scenario and no change under the QA paths.
  - `no-scenarios-scope-changed`: no live scenario for a change under the QA
    paths. The row has a `patch_id`, so the diff was read.
  - `no-scenarios-diff-unavailable`: also `qa-no-scenarios`, but with no
    `patch_id`. `_under_paths` counts a failed or missing diff as touched, so
    this category is unread diff evidence, not a proven scope change.
  - `carried`: a `carried:<run>` reason.
  - `other`: any other no-run reason.

  A decision that queued a run is classified across all of its rows:
  `cancelled` when every row is cancelled or stale, `launched` when a
  `qa_lanes` row has `launch_called_at` and no `launch-failed:` reason,
  `pending` while a row is still queued or running, and `launch-failed`
  otherwise. The worker stamps `launch_called_at` before it calls the runner
  and keeps it on a lane closed as a `launch-failed:` gap, so that lane is a
  failed launch. A retry lane that launched still makes the decision
  `launched`.
- **Join.** `join` reconciles ready heads with decisions key by key, never by
  totals, so a ready with no decision and a decision with no ready both show
  even when the two totals are equal. It counts the in-window keys of either
  side in one of four buckets. `ready_and_decision` means both exist, and
  either side may fall outside the interval. `ready_without_decision` is an
  in-window ready with no decision. `decision_without_ready` is an in-window
  decision with no ready. `waived` is a ready with no decision because its
  head has a `qa_waivers` row, since a waiver skips the decision. When
  waivers are unavailable, `waived` reads `unavailable` and those readies
  count as `ready_without_decision`. `unjoined_heads` lists the two unmatched buckets
  by PR and short head.
- **Unavailable data.** The reader checks each table's columns before it
  queries, and a missing column makes only the evidence it carries
  unavailable, never `0`:
  - With no `qa_runs` table, or no `repo`, `ticket_id`, `head` or
    `started_at` column, the decision fields read `unavailable`. With no
    `jobs` table, or no `repo`, `ticket_id`, `head`, `created_at` or `action`
    column, `expected_attempts` reads `unavailable`. `join` and
    `unjoined_heads` need both sides.
  - Without `scope`, every decision is `scope-unavailable`. Without
    `reason`, a decision that queued no run is `scope-unavailable`, and a
    decision that queued a run keeps its category.
  - Without `patch_id`, a `qa-no-scenarios` decision is
    `no-scenarios-unavailable`.
  - Without the `qa_runs` `state` column, a decision that queued a run is
    `launch-unavailable`. Without the `qa_runs` `run_id` column, or a
    `qa_lanes` table with `run_id`, `launch_called_at` and `reason`, a
    decision whose queued runs were all cancelled or stale stays `cancelled`
    and any other decision that queued a run is `launch-unavailable`.
  - Without a `qa_waivers` table with `repo`, `ticket_id` and `head`, `waived`
    reads `unavailable`.
  - Without the `qa_runs` `run_id` column, or a `qa_lanes` table with
    `run_id`, `launch_called_at`, `reason`, `runner` and `state`, `exposure`
    reads `unavailable`. It also reads `unavailable` when any in-window
    decision is `launch-unavailable` or `scope-unavailable`, since a launch
    could hide there.

  Decision counts, the other categories and the join stay measured.

## Exposure

`exposure` is descriptive report-return telemetry for real cloud attempts. It
does not rank providers or recommend routing; paired, independently graded
provider comparisons live in [`lib/qa_provider_eval.py`](../../lib/qa_provider_eval.py)
and [Evaluations](../../knowledge-base/EVALUATIONS.md) (#6281).

It takes only the in-window decisions whose category is `launched`, and within
them only the lanes that launched: `launch_called_at` set and no
`launch-failed:` reason. Each such lane is one attempt for the provider in its
`qa_lanes.runner` (so each launched retry lane counts as an attempt, while
`launch-failed:` lanes do not). A lane in state `reported` returned a QA report
— including a reported product finding (`FAIL` or `BLOCKED`) as well as a
`PASS`, never a product pass count. A `gap`, `dropped` or `timed-out` lane
settled without returning a report, and any other lane is `unsettled`.

- `launches` is the number of launched attempts. With 0 launches, `providers`
  is empty and `winner` is `null`, and the text output reads
  `exposure: no exposure (0 launches)` with no percentage. A carried-in,
  after-window, cancelled or failed-launch decision never adds exposure.
- Text output prints `exposure: launches=<n>` followed by one line per provider
  with `attempts`, `reported`, `not_reported`, `unsettled`, `reported_rate` and
  `not_reported_rate` (`n/a` while none have settled). It never names a winner
  or calls a received report a product pass.
- JSON output preserves the existing machine-readable keys for compatibility:
  - `winner` is always `null`; this report never ranks providers.
  - Under each provider in `providers`: `attempts` is the count of launched
    lanes; `succeeded` is the count of returned reports (`state = 'reported'`,
    not product passes); `failed` is the count of settled attempts that did not
    return a report (`gap`, `dropped` or `timed-out`, not product failures);
    `unsettled` is the count of attempts in any other state; `success_rate` and
    `failure_rate` are the reported and not-reported fractions over settled
    attempts (`succeeded + failed`), rounded to 4 decimals, or `null` while
    none have settled.

## Read-only and redaction contract

The reader opens the snapshot with `mode=ro&immutable=1` and `PRAGMA
query_only`. When a `-wal`, `-shm` or `-journal` file sits beside it, the
reader copies the database into a temporary directory and reads the copy.
The snapshot's bytes never change. Every query filters on `lower(repo)`, so
another repository's rows never appear.

The output holds only aggregate counts, the categories above, PR numbers,
10-character short heads and provider names. It never prints the repository,
the interval, a run, job, comment, lane, agent, session or provider
identifier, a full head or a raw reason string. A provider name is printed
only when it is lowercase words joined by hyphens, such as `claude-cloud`, of
at most 32 characters. Any other runner counts under `unlisted`. An in-window
decision gets a line in `in_window_heads` only when its ticket is a plain PR
number and its head is a full 40- or 64-character hex revision. Any other
in-window decision still counts, and `withheld_heads` gives how many were left
out of the list. The same rule applies to `unjoined_heads`, and `join` still
counts every key.
