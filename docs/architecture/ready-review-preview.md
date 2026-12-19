# Ready review preview

Before a builder spends another review round, the
[preview](../../scripts/ready_review_preview.py) reads one redacted JSON file
and reports what still blocks the current head: an unresolved ready post and
missing or unknown builder evidence. It then names the next supported
action. It is a dry run that reads one file and writes only to stdout. It
never posts, dispatches, retries or approves, and it changes no gate.

```sh
env -u ORCH_DB python3 scripts/ready_review_preview.py preview.json
```

## Input

A version 1 object with exactly these fields:

- `repo`, `ticket`, `head`: the ticket and the full head revision to preview.
- `events`: redacted ready, dispatch, registration and review events in the
  [ready registration](../../lib/eval_ready_registration.py) format. Events
  for other tickets are read for validation and then ignored.
- `intent`: an intent snapshot record (`lib.intent_snapshot.to_record`).
- `declared`, `manifest`, `stored`, `now`: the inputs of the
  [builder evidence check](../../lib/ready_evidence_check.py). `declared`
  lists `id`, `requirement_id`, `kind`, `use` and `surface` per receipt.
  `stored` maps object keys to sha256 digests (64 lowercase hex), or is null
  when the listing is unavailable.

`version` is the integer 1. `repo` and `ticket` are non-empty strings without
surrounding spaces, and `head` is a full hex revision.
Event identifiers, kinds, outcomes, phases and verdicts are non-empty
strings, `at` is a number, and a verdict's `inputs` is an object of strings
or nulls. Every string must already be redacted. Only full hex heads and
digests are exempt. An unsupported version, a missing or extra field, a
mistyped field, an unknown event kind or phase, a malformed receipt
declaration, JSON that does not parse, or unredacted text exits 2 with one
`ready_review_preview: unsupported input: <reason>` line on stderr and
prints nothing on stdout.

## Output

- `registration`: the latest ready at the head, with its status (`pending`,
  `registered`, `rejected`, `late-registration`, or `no-ready`), the
  dispatcher outcomes recorded for it (such as `ready-awaiting-registration`,
  `queued-review` or `rejected-ready-at-base`), the verdicts of this head's
  reviews, the reviews still without a verdict, `pending_readies`: every
  ready at the head still awaiting registration, `review_dispatches`: each
  `queued-review` or `answered-review` outcome recorded for any ready at the
  head, and `unresolved_links`: dispatch or registration records at this head
  whose ready is missing from the input.
- `evidence`: the evidence check result plus `complete`.
- `gaps`: `registration-pending` (one per pending ready), `ready-rejected`,
  `ready-unresolved`, `evidence-missing` and `evidence-unknown` entries.
- `guidance`: `action`, `post_ready` and a `next` sentence. The first
  matching row wins.

  | Head state | `action` | `post_ready` |
  | --- | --- | --- |
  | Latest ready awaits registration | `await-registration` | false |
  | Latest ready registered, no review established | `await-dispatch` | false |
  | Latest ready rejected | `resolve-rejection` | false |
  | A review of this head is in progress or has a verdict | `await-review` | false |
  | The last review dispatch at this head is `answered-review` | `read-verdict` | false |
  | The last review dispatch at this head is `queued-review` | `await-review` | false |
  | An earlier ready at this head awaits registration | `await-registration` | false |
  | A dispatch or registration names a missing ready | `confirm-ready` | false |
  | Builder evidence missing | `attach-evidence` | false |
  | Builder evidence unknown | `confirm-evidence` | false |
  | Rejected, then registered | `post-ready` | true |
  | No ready at this head | `post-ready` | true |

  A pending ready is rechecked by the dispatcher on its own, so another post
  at the same head adds nothing. A review of the head is established only by a
  review event or a `queued-review` or `answered-review` outcome recorded
  for any ready at the head, so a later ready keeps an earlier ready's
  review. `answered-review` means an existing verdict already answers the
  head and no review was queued. A rejected post is handled and will not be
  reconsidered, even if edited. Incomplete records never yield `post_ready`,
  and guidance never proposes skipping a check.
- `metrics`: candidate repeat reviews and unknowns for each eligible head,
  with totals and per-head rates. An eligible head is a head of the ticket
  with a ready post, plus the previewed head. A candidate repeat review is an
  approval classified `candidate-duplicate`. Unknowns are the head's missing
  telemetry from the registration summary, plus unknown evidence on the
  previewed head.

Complete evidence does not establish product correctness. Review and QA
still decide.
