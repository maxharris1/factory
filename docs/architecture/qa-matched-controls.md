# Matched QA controls across three isolated profiles

[`scripts/qa_matched_controls.py`](../../scripts/qa_matched_controls.py) checks
that the Claude Cloud, Cursor Cloud and standalone Gemini QA profiles received
the same challenge before anyone compares their judgments. The control stream
in [`qa_three_arm_eval.py`](qa-three-arm-eval.md) counts assignments per arm,
and equal counts cannot show which case each profile received. That API is
unchanged. This tool adds an offline, versioned manifest and an audit of what
was actually matched.

Every case gets one slot per profile, so each profile has the same exposure
whatever the live traffic shares are.

## Frozen inputs and the private manifest

The frozen inputs name a `seed`, three `profiles` (a `label` plus the
`surface` and model `family` that must serve it) and at least two `journeys`.
The three serving identities must be exactly Claude on `claude-cloud`, Cursor
on `cursor-cloud` and Gemini on `gemini-cli`, whatever the labels say, so a
plan that puts Gemini inside Cursor is refused when it is frozen.
Each journey has a `revision`, `scenario`, `browser` (only `engine`, `width`,
`height`), `evidence` rules (strings), `limits` (numbers, including a positive
`max_attempts`), and `healthy` and `faulty` `fixtures` with an `expected`
answer for each.

`build` turns every journey into two cases, a healthy twin and a faulty twin.
Each case is bound to its revision, scenario, fixture identity, browser
geometry, evidence rules and limits. The private manifest records the case
id, journey, variant, expected answer, fixture, public brief digest and slot
order, and its SHA-256 digest covers all of them. Case ids and the case
order come from keyed hashes of the seed. Two builds from the same inputs
produce the same digest and order.

- **Slot order.** Case `i` of the first pass takes profile order `i mod 6`.
  Its twin, in the second pass, takes order `(i + 3) mod 6`, so twins never
  start with the same profile. Six journeys use each of the six orders twice.
- **Separated twins.** The second pass repeats the first pass's journey order
  with the opposite variant, so twins are always one full pass apart.

## What a participant sees

The public brief is canonical JSON with exactly `schema_version`, `revision`,
`scenario`, `browser`, `evidence` and `limits`. Every profile gets the same
bytes for a case. Both twins share one brief, so the brief cannot carry the
answer or the variant. Only the fixture behind the lane differs. `build`
refuses a brief that contains a profile label, surface or family, a variant
name, a case id, a fixture identity, the seed or the private digest. It also
refuses any complete expected answer as a whole-word sequence (such as `FAIL`,
`TITLE_MISMATCH` or `17`) and any word starting with `expect`, `answer`,
`result`, `verdict`, `peer` or `variant`, in every nested key, string and
number. As a result, a scenario that names a provider, says
"healthy" or "faulty", or quotes an answer or a peer result is refused.

## Audit

`audit` rebuilds the manifest from the frozen inputs and refuses with exit
code 2 when the rebuilt digest differs from `--digest` or from the
observations' `manifest_digest`. `--synthetic` alone audits clean synthetic
observations. With `--synthetic`, `--observations` and `--digest` must be given
together and are honored, and one without the other is refused. Each observed attempt names its `case`,
`profile`, `attempt` number, `disposition` (`returned`, `setup-fault`,
`timeout` or `absent`), the `fixture` and `brief_digest` the lane delivered,
the `browser` and `limits` it applied, and the `served` surface and family.

| Issue | Trigger |
| --- | --- |
| `missing` | A planned slot has no attempt |
| `duplicate` | The same case, profile and attempt number appear twice |
| `over-budget` | An attempt number exceeds the journey's `max_attempts` |
| `crossed` | The fixture or brief belongs to a different planned case |
| `changed-fixture`, `changed-brief` | The fixture or brief matches no planned case |
| `changed-browser`, `changed-limits` | The applied geometry or limits differ from the journey |
| `wrong-profile` | The serving surface or family differs from the slot's profile, including Gemini served inside Cursor |

A slot with any issue is `noncomparable`. Otherwise it is `matched` when one
attempt returned, `incomplete` when it has attempts but none returned, and
`missing` when it has none. A block is `matched` only when all three slots
are, and `noncomparable` when any slot is. A journey is matched when both
twins are. The report counts `journeys`, `blocks` and `slots` separately,
always against the full planned denominator, and lists every slot that is not
matched.

Retries attach to their slot and never add a case. An `absent` attempt is
not checked against the manifest and never completes a slot. An attempt for
an unknown case or profile counts in `unplanned_attempts` and never creates a
block. Per-profile totals are shown next to the problems, since crossed,
duplicated or missing slots can leave those totals equal.

## Replay

```sh
python3 scripts/qa_matched_controls.py build --synthetic
python3 scripts/qa_matched_controls.py audit --synthetic
python3 scripts/qa_matched_controls.py build --inputs inputs.json --private-out /outside/repo/manifest.json
python3 scripts/qa_matched_controls.py audit --inputs inputs.json --observations observations.json --digest sha256:<digest>
```

`build` prints the digest, case order and counts, never the private
manifest. `--private-out` refuses any path inside the repository, so the
private manifest and inputs stay out of Git. The script imports only the
standard library. It makes no network calls, opens no database, writes to no
tracker and changes no routing. The tests in
[`test_qa_matched_controls.py`](../../tests/test_qa_matched_controls.py)
exercise every profile order, consistent renames, setup faults, a partial
cohort and tampering on synthetic data.

## Limitations

- The audit trusts the harness that records the delivered fixture, brief
  digest, geometry, limits and serving identity. It cannot detect a harness
  that records the planned values in place of the real ones.
- Leak checks match private tokens as substrings and complete answers as
  whole-word sequences, so `17` matches the limit `17` but not `170`. They do not catch a paraphrased hint such as "the broken build", and
  they refuse a scenario that uses an answer word innocently, such as "pass".
- Dispatch order within a block is planned but not audited.
- The tool does not grade results or choose a winner. Matched blocks are the
  input to a later comparison.
