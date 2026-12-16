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
- **Categories.** `qa-not-required` and `qa-no-scenarios` keep their names. A
  `carried:<run>` reason becomes `carried`. A decision that queued a run is
  `run`, and any other reason is `other`.
- **Unavailable data.** When the snapshot has no `qa_runs` or no `jobs` table,
  the matching fields read `unavailable`, never `0`. An equal total of readies
  and decisions alone does not show that they match.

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
`withheld_heads` gives how many were left out of the list.
