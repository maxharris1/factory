# Matched review evaluation

[eval_matched_reviews.py](../../lib/eval_matched_reviews.py) compares review
arms on identical work: the same project, parent, intent, base and head. It
measures defects a blind judge confirms, not approval rates or queue delays.
The module is a pure offline library. It has no CLI, makes no provider,
network, database or file calls, and changes no routing, approval, QA or merge
gate. Tests use synthetic fixtures only.

## Pin, packets, lock, score

1. `pin(cases, reviews, calibration_ids=...)` returns a `Manifest` of cases
   that each have at least two independent arms on identical work.
2. `packets(manifest, salt=...)` returns `(ledger, packets)`. Draw the salt
   from `secrets.token_hex` and keep it private. Send only the packets to the
   judge.
3. `lock(ledger, ledger_digest, judgments)` freezes the judgments and returns a
   `Locked(payload, digest)`. Record `digest(ledger)` before judging and
   `Locked.digest` after locking, both outside the judge's reach.
4. `score(manifest, locked.payload, locked.digest)` is the only step that joins
   judgments back to arms. It returns `manifest_digest`, `locked_digest`,
   `rows` and `unjudged`. Each row holds `case_id`, `parent`, `arm`,
   `finding_index`, `rule`, `reproduction` and `duplicate_of`, which names the
   arm and finding index of the original finding.

## Quality

`quality(manifest, locked.payload, locked.digest)` calls `score` first, so
every refusal there still applies. It then returns one dict per arm with the
counts `catches`, `clean_approvals`, `false_blocks`, `unnecessary_rounds`,
`material_misses`, `justified_deferrals`, `unjudged` and `parents`. Verdicts
and round counts join the rulings only here, after the lock.

`pin` maps each verdict, casefolded, to approve (`approve`) or block
(`revise`, `request_changes`, `block`).

A reproducible blocker is an original finding ruled `must-block` with a
non-blank `reproduction`. A duplicate takes its original's rule and
reproduction, and the arm that raised the duplicate counts as raising the
original. Because the packet pools every arm's findings, one arm's blocker is
another arm's miss. Each arm gets one outcome per parent:

| The parent has a reproducible blocker the arm | Arm verdict | Measure |
| --- | --- | --- |
| raised | block | `catches` |
| raised | approve | `material_misses` |
| did not raise | any | `material_misses` |
| none, and the arm raised a `may-defer` finding | approve | `justified_deferrals` |
| none, and the arm raised no `may-defer` finding | approve | `clean_approvals` |
| none | block | `false_blocks` |

Each outcome other than a catch adds `rounds - 1` to `unnecessary_rounds`.

A parent is a `project` and `parent` pair, so one parent id in two projects
is two parents. A parent counts once per arm. Only its first judged case in `case_id` order
counts. A parent with no judged case counts once in `unjudged` and in no other
measure, so it is never clean. For every arm, `parents` equals the sum of the
six outcome counts, and `unnecessary_rounds` is the only measure outside that
sum.

## Paired comparison and winner

`compare(manifest, locked.payload, locked.digest, baseline=..., treatment=...,
min_units=...)` calls `score` first, then pairs two arms on identical work.
Each `ArmReview` may carry `queue_seconds`, `active_seconds` and `cost_usd`.

- A parent's unit is its first judged case, in `case_id` order, that holds
  both arms. `independent_units` counts those parents. Both arms' outcomes come
  from the same case and the same rules as `quality`.
- `paired` holds `catches`, `material_misses`, `false_blocks` and
  `unnecessary_rounds`, each `{pairs, estimator, effect, ci, standard_error}`
  as treatment minus baseline. The three outcomes use the exact paired-binary
  interval and `unnecessary_rounds` the paired-normal one, both from
  [experiment_score.py](../../lib/experiment_score.py). Swapping the arms
  negates each effect and mirrors its interval.
- `coverage` is `{parents, matched, unmatched, unjudged}`, naming each parent
  as `project/parent`. A parent where only
  one arm appears in every case is `unmatched`. A parent whose cases hold both
  arms but none is judged is `unjudged`.
- `queue_seconds`, `active_seconds` and `cost_usd` each map both arms to
  `{total, missing}` over the matched units. `total` is `null` when any value
  is missing, including in a manifest pinned before these fields existed. They stay outside `paired`, `quality` and the winner rule.

`winner` is `null` and `reasons` names why when any of these holds, in this
order: a review of either arm whose served model is missing, blank or
`unknown` in any case (`unknown served model`)
or without a cost (`unknown spend`), fewer units than `min_units` (`sparse`),
an `unmatched arm` or `unjudged parents`. Otherwise an arm wins only if at
least one paired interval excludes zero in its favour and none excludes zero
against it. More catches is better, and fewer misses, false blocks and
unnecessary rounds are better. A tie gives `no significant difference`, and
intervals favouring both arms give `mixed effects`. Raw approval rate is not a
measure. Nothing reads `winner`, so it changes no routing or approval.

## What the judge sees

Each case yields one packet that pools every arm's findings. Its keys are
exactly `packet_id`, `project`, `intent`, `base`, `head`, `evidence` and
`findings`. Each finding is `{finding_id, text}`. Packet and finding ids are
HMACs under the salt, and both lists are sorted by id, so neither the order nor
the count per arm reveals which arm said what. A per-arm packet would leak
verdicts: an empty one means that arm approved.

The ledger withholds the case id, arm, reviewer, served model, writer, verdict,
round count, merge state, queue and active time, and cost. It keeps the
manifest digest, the salt, the casefolded identities and, per packet, the case
id, packet digest and each finding's arm and index.

A judgment is exactly `{packet_id, packet_digest, judge, findings}`. Its
`findings` maps every finding id in that packet to exactly
`{rule, reproduction, duplicate_of}`. `rule` is `must-block` or `may-defer`
from [review_disposition.py](../../lib/review_disposition.py), or
`not-a-defect`. `reproduction` is a string. `duplicate_of` is `null` or
another finding id in the same packet. A packet left unjudged is reported in
`unjudged`, never as clean.

## Refusals

Every refusal raises `MatchError`.

- `pin`: a duplicate or unknown case, a duplicate arm, a reviewer who is the
  writer or reviews in two arms, a reused calibration case or parent, changed
  work in an arm, a verdict outside the approve and block vocabulary, a round
  count below 1, a queue time, active time or cost that is a bool, not a
  number, not finite or negative, or fewer than two arms.
- `packets`: a manifest whose payload no longer hashes to its digest, an empty
  salt, or a packet whose text contains a writer, arm label, reviewer, served
  model or verdict value (`packet reveals identity`), or any review history or
  merge marker (`packet reveals review history or merge state`): a verdict
  word such as `approve`, `revise`, `blocked` or `request changes`, `verdict`,
  `re-review`, `merged`, `merge state`, `round 1` or `rounds=2`, or a phrase
  such as `prior round`, `2 rounds`, `two rounds`, `rounds of review` or
  `review round`. This holds whatever verdicts the current arms gave.
  Each field is scanned raw and again with camelCase humps split, before
  serialization, with `_`, `-` and quotes as word breaks, so `rounds=2` on its
  own line, `{"rounds": 2}`, `merged_at`, `mergedAt`, `reReviewed` and
  `review_round_count` are all refused.
- `lock`: a ledger that no longer matches its digest, judgments that are not a
  list, a missing or extra key in a judgment or a finding ruling, an unknown or
  duplicate packet, a packet digest mismatch, findings that are not exactly the
  packet's, an unknown rule, a non-string reproduction, a `duplicate_of` that
  points at itself, outside the packet or at another duplicate, and a judge who is not independent: a
  name outside `[a-zA-Z0-9._-]+` or one containing any recorded identity.
- `score`: a lock payload that no longer matches its digest, a ledger that
  differs from the one rebuilt from the manifest and salt, and judgments that
  no longer pass `lock`'s checks.
- `compare`: every `score` refusal, the same arm as baseline and treatment, an
  arm no case holds, or a `min_units` that is not an integer of at least 1.

## Limits

- The identity scan is a casefold substring match. Use distinctive arm,
  reviewer, model and writer labels: a short or generic label such as `a`
  refuses ordinary packets.
- Verdict values are scanned too, so a finding that quotes `APPROVE` is
  refused rather than sent.
- The history scan is a word list, so it fails closed: ordinary text such as
  "this test is blocked" or "revise the docstring" refuses the packet. Reword
  the finding or evidence before pinning. It cannot catch history phrased in
  words it does not list.
- Packets omit merge state, but the head is visible. The judge's environment
  must not query the forge for that head's merge or review history.
- `compare` never weighs time or cost. Report them beside the winner, never
  as a tie-break, and read a winner only as stronger defect evidence on these
  units.
