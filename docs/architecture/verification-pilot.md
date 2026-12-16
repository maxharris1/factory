# Verification pilot protocol

The [pilot reader](../../scripts/verification_pilot.py) freezes the protocol
for judging the combined verification path against matched pre-pilot work.
It builds on the [dashboard pilot rehearsal](dashboard-pilot.md). It opens no
database, writes no file, makes no network call and needs neither `ORCH_DB`
nor credentials. It changes no gate, route or rollout, and the existing
program baseline (`lib/verified_delivery.py`, the outcome scorecard and the
`eval_report` comparison) stays as it is.

```sh
env -u ORCH_DB python3 scripts/verification_pilot.py freeze --bundle builtin
env -u ORCH_DB python3 scripts/verification_pilot.py freeze --bundle cohort.json \
    --digest <protocol_digest from an earlier freeze>
```

`--bundle` takes a cohort bundle JSON file, or `builtin` for the canonical
fixture. With `--digest`, the command exits 2 with `protocol-digest-mismatch`
unless the bundle's protocol hashes to that value, so a later run cannot
quietly change the cohort it is judged on. An invalid bundle exits 2 with
`invalid bundle: <reason>`. Output is sorted compact JSON and is refused if
`lib.redact.redact` would change it.

## Protocol

`protocol_digest` is the sha256 of the canonical protocol JSON. It covers
every field below. Input order does not matter: assignments and exclusions
are sorted by unit and timestamps are normalised to UTC.

- Timestamps keep up to microsecond precision; a finer one is refused,
  whether its fraction follows a point or a comma.
- `pilot_bounds` and `comparison_bounds` are half-open UTC windows. The
  comparison window must end by the time the pilot starts, and every
  assignment must fall inside its own arm's window.
- `cutoff` is the observation cutoff and cannot precede the pilot's end.
  `maturity_window_seconds` defaults to `lib.post_ship.OBSERVED_SECONDS`, the
  horizon `verified_delivery.evaluate` uses.
- `match_on` is project, journey, risk, size bucket and harness.
  `size_buckets` are the frozen changed-line edges, so `[100, 500]` gives
  `0-99`, `100-499` and `500+`.
- `assignments` keeps one row per original assignment: an opaque unit id,
  the arm, the match fields, the head, `assigned_at`, `finished_at` (`null`
  while unfinished) and the recorded exposure proof. Both heads must be full
  commits and freeze as colon-grouped hex, so redaction keeps them intact.
- `exclusions` are declared up front with a reason each.
- `harm_thresholds` are the maximum escape, false-block and intervention
  deltas and the minimum executed pilot units, matched pairs and matured
  units. They are protocol inputs only. Nothing enforces them.

## Exposure classes

Each assignment's exposure is the stage and reason that
`exploration_status` in [`lib/qa_cloud.py`](../../lib/qa_cloud.py) records,
plus the head its receipt is bound to.

| Class | Recorded exposure |
| --- | --- |
| `disabled` | Stage `null`: no exploration was configured. |
| `offered` | `requested`, `eligible` or `offered` without execution, including `declined: fixture reset is not measured`. |
| `executed` | `executed` or `reset-confirmed` with the receipt bound to the assignment's head. |
| `contaminated` | `stale measurement (...)`, `required proof changed during exploration`, `exploration record disagrees with measurement`, `artifact outside exploration`, an executed receipt bound to another head, or any exposure on a comparison unit. |
| `unknown` | No exposure record, an unrecognised stage, or `malformed exploration record`. |

## Cohort

The `cohort` block counts assigned, unfinished and excluded units and the
exposure classes per arm. Assigned-but-unfinished work stays in every count
and in `units`. It is never dropped. Work that finished after the cutoff
counts as unfinished, as `verified_delivery` treats it as pending.

Matching is exact on `match_on`. Within each cell, non-excluded pilot units
are paired one-to-one, in unit order, with non-excluded comparison units
whose exposure is `disabled`. A comparison unit with any other exposure is
`ineligible` and never serves as a match. `match_coverage` gives the
eligible and matched pilot counts and lists every unmatched pilot unit.
Each `units` row names its partner, or `unmatched`, `ineligible` or
`excluded`.
