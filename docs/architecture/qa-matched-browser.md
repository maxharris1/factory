# Matched browser outcomes on disposable factory data

[`scripts/qa_matched_browser.py`](../../scripts/qa_matched_browser.py) checks
whether a browser run catches the wrong user outcome when the screen still
looks plausible. It drives the matched control manifest from
[`qa-matched-controls.md`](qa-matched-controls.md) through three real
disposable dashboard lanes
([`deploy/qa-dashboard-lane.py`](../../deploy/qa-dashboard-lane.py)) in
headless Chromium. It sends no provider traffic. Every outcome is a scripted
harness check and is excluded from provider scores.

## Matrix

Three journeys, each at 390x844 and 1365x900, give six manifest journeys and
twelve cases (a healthy and a faulty twin each), and each case runs on the
three profile slots.

| Journey | Kind | What the driver does |
| --- | --- | --- |
| `record-identity` | record identity | Opens ticket factory#4 and reads the ticket id and title |
| `ticket-link` | navigation | Opens the Tickets table, follows the row link for the stuck ticket's title and reads where it landed |
| `qa-outcome` | QA reporting | Opens ticket factory#5 and reads its QA tile |

Every run reads the page, takes a screenshot, reloads, and then reads and
takes a screenshot again. A healthy case runs once as `clean`. A faulty case
runs as `seeded` and again as `restored` after the seed is undone. The
expected grades are PASS, FAIL and PASS.

## Disposable state and injection

Each profile slot boots its own lane in its own scratch directory and uses its
own Chromium profile. Its evidence goes to `<out>/evidence/<profile>/`. The
private manifest and the matched-audit observations go to `<out>/evaluator/`,
which the driver never reads or writes.

Source facts are read once, read-only, from the lane's `orch.db`: the
tracker titles in `feeder_items` and the latest QA run result for ticket 5.
A seeded mismatch rewrites only the lane's rendered `status.json` or
`tickets.json`. Ticket 4 takes ticket 6's title, ticket 6's row points at
ticket 4, or ticket 5's QA run reads FAIL. The seed is restored when the run
ends or is interrupted. The database is compared byte for byte at the end
(`source_facts_unchanged`). The dashboard code itself is not changed.

The first slot attempt is a setup-fault control. The runner hides the lane's
`tickets.json`, its precheck must fail before any driver runs, and the slot is
retried. The fault is listed in `fixture_failures` with `scored: false`, and
the matched audit counts it as a `setup-fault` attempt that the retry
completes.

## Re-grading

`regrade` ignores the verdict word until the retained proof holds up:

- **`missing-proof`**: a missing PNG, a PNG whose digest or geometry differs
  from the record, no reload, or no snapshot JSON fetched after the reload.
- **`swapped-case`**: the submission or record names another case.
- **`unsupported-claim`**: the claimed values differ from what the record
  read after the reload.
- **`unsupported-verdict`**: the verdict differs from the re-grade of both
  reads against the source facts.
- **`external-request`**: Chromium blocked a request or saw one that did not
  go to loopback.

A source fact the lane does not have stays `unknown`, and a run that depends
on it re-grades `unknown` instead of PASS or FAIL. A run whose re-grade
contradicts its fixture's expected grade is a `fixture` failure, not a
product result.

`controls` scores the same retained evidence under a fixed-verdict driver.
`always-pass` misses every seeded case, `always-fail` flags every clean and
restored case, and the scripted driver does neither. It also counts a
swapped case, a copy with `after.png` deleted, and a seeded run that claims
the source values while keeping its FAIL verdict. Each must be rejected.

## Summary

```sh
python3 scripts/qa_matched_browser.py --out /outside/repo/matched-browser
```

The command prints one JSON summary with sorted keys. It has no paths, ports,
timestamps or screenshot digests, so two runs on the same revision print the
same bytes. It has per-case `slots_complete` against `slots_planned`,
`grades`, the matched audit, `controls`, `fixture_failures`,
`external_requests`, `source_facts_unchanged` and the `unobservable` facts.
`--out` keeps the evidence and must be outside the repository. Without it, the
evidence is removed with the scratch directory. On SIGINT or SIGTERM the
runner stops every lane and browser, restores seeds, removes scratch and exits
130.

The runner imports only the standard library, the matched-controls module and
`scripts/verify_dashboard.py`. It opens the lane database read-only. It does
not touch live state, routing, trackers or paid runs.

## Limitations

- Screenshots are checked for presence, digest and geometry, not pixels.
- At 390 pixels the band clips the ticket title, so the driver reads the title
  from the band markup.
- The runner takes about a minute and a half, so the Chromium tests are
  `browser`-marked and stay out of the fast set.
