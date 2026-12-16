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
  `qa_lanes` row has `launch_called_at`, `pending` while a row is still queued
  or running, and `launch-failed` otherwise. Without a `qa_lanes` table, a
  run that was not cancelled is `launch-unavailable`.
- **Join.** `join` reconciles ready heads with decisions key by key, never by
  totals, so a ready with no decision and a decision with no ready both show
  even when the two totals are equal. It counts the in-window keys of either
  side in one of four buckets. `ready_and_decision` means both exist, and
  either side may fall outside the interval. `ready_without_decision` is an
  in-window ready with no decision. `decision_without_ready` is an in-window
  decision with no ready. `waived` is a ready with no decision because its
  head has a `qa_waivers` row, since a waiver skips the decision. Without a
  `qa_waivers` table, `waived` reads `unavailable` and those readies count as
  `ready_without_decision`. `unjoined_heads` lists the two unmatched buckets
  by PR and short head.
- **Unavailable data.** When the snapshot has no `qa_runs` or no `jobs` table,
  the matching fields read `unavailable`, never `0`. `join` and
  `unjoined_heads` need both tables.

## Read-only and redaction contract

The reader opens the snapshot with `mode=ro&immutable=1` and `PRAGMA
query_only`. When a `-wal`, `-shm` or `-journal` file sits beside it, the
reader copies the database into a temporary directory and reads the copy.
The snapshot's bytes never change. Every query filters on `lower(repo)`, so
another repository's rows never appear.

The output holds only aggregate counts, the categories above, PR numbers and
10-character short heads. It never prints the repository, the interval, a run,
job, comment, lane, agent, session or provider identifier, a full head or a
raw reason string. An in-window decision gets a line in `in_window_heads` only
when its ticket is a plain PR number and its head is a full 40- or
64-character hex revision. Any other in-window decision still counts, and
`withheld_heads` gives how many were left out of the list. The same rule
applies to `unjoined_heads`, and `join` still counts every key.
