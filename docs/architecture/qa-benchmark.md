# Offline QA benchmark

Run this command from the root of a clean, disposable checkout of the trusted
revision with the [Python dependencies](../../requirements.lock) installed.
Use a private temporary directory outside production state.

```sh
env -u ORCH_DB python3 scripts/qa_benchmark.py run --format json
```

The [benchmark](../../scripts/qa_benchmark.py) checks the
[frozen manifest digest](../../tests/fixtures/qa_provider_trial/manifest.sha256)
before running either synthetic adapter. A successful trial starts nine
additional checks in one local pytest process. A pass means all ten controls
behaved as expected, including those designed to catch product defects.

## What the controls check

| Control IDs | Required observation |
| --- | --- |
| `synthetic-trial` | Both [synthetic adapters](qa-provider-trial.md) pass the clean case, catch the wrong title and block on a failed doctor. All six arms stop. |
| `blind-report-window`, `blind-repository-inbox`, `blind-ticket-tree` | With matching briefs and screenshots, the grader distinguishes healthy results from stale totals, two swapped titles and navigation to the wrong ticket. |
| `blind-set-390`, `blind-set-1365` | With original and swapped provider labels, always-pass misses all three defects and always-fail rejects all three healthy cases. Three unavailable cases per arm stay blocked. |
| `replay-pass`, `replay-truncated`, `replay-overflow` | The notes replay verifies a clean save, detects a truncated database write despite an HTTP 201 echo and catches a two-pixel right overflow. Both defects have a passing base. |
| `replay-setup-outage` | The known boot outage stays an inconclusive setup failure. |

The [blind controls](../../tests/test_qa_provider_trial.py) grade retained
evidence against hidden values. The [independent replay](../../tests/test_qa_outcome_replay.py)
checks persisted data and visual evidence against separate fixture rulings.

## Read the JSON

The command prints one object with `schema_version` 1 and `source`
`offline-control-suite`. Compare runs at the same `revision` and
`manifest_digest` (colon-grouped Git SHA and SHA-256). Check `digest_valid`
before interpreting results. Unavailable identifiers are null.
`started_at_utc` and `finished_at_utc` are UTC timestamps. `elapsed_seconds`
measures monotonic time.

For `status` equal to `passed`, expect an empty `failure_reasons` list,
`routing_verdict` of `inconclusive`, null `routing_favors` and `gate_effect`
of `none`. An early stop can leave the verdict and gate effect null.
The `counts` object contains these totals.

| Fields | Passing values |
| --- | --- |
| `controls_required`, `controls_passed` | 10 each |
| `controls_failed`, `controls_skipped`, `controls_missing` | 0 each |
| `blind_control_checks`, `outcome_replay_checks` | 5 and 4 passed cases |
| `synthetic_arms`, `stopped_synthetic_arms` | 6 each |
| `comparable_pairs`, `agreed_pairs`, `disagreed_pairs`, `setup_exclusions` | 2, 2, 0 and 2 |
| `provider_launches`, `github_comments` | 0 each |

## When to stop

- Exit 0 requires a passing aggregate. Exit 1 means `status` is `failed`.
  Read `failure_reasons` and the `controls` map. Each ID is `passed`, `failed`,
  `skipped`, `missing` or `not-run`. An early stop leaves later controls
  `not-run`, outside the four outcome totals.
- On a digest error, verify the checkout and frozen input before retrying.
  On a control failure, check the named test and its parameters. The runner
  matches each module and case name in JUnit XML. Removing, renaming, skipping,
  duplicating or breaking a required case fails the benchmark. A nonzero pytest
  exit or unreadable report also fails it. See the [failure tests](../../tests/test_qa_benchmark.py).
- Exit 2 means invalid arguments or unsafe output. Discard the run.

## Privacy and scope

The CLI uses a temporary home, disposable databases and loopback services.
It deletes the scratch tree, including JUnit XML and fixture evidence, on exit.
Share only the redacted aggregate. Keep paths, hostnames, identifiers from
individual runs, raw logs, screenshots and fixture records private and out of Git.
The command launches no hosted providers, posts no comments and changes no
gates, schedules or routing. These synthetic checks cannot rank live providers.
