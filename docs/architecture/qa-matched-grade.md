# Blind grading for matched QA controls

Use [qa_matched_grade.py](../../scripts/qa_matched_grade.py) to rehearse adjudication
on the [matched manifest](qa-matched-controls.md). The three commands use local
JSON files. They never run a provider, open the live database, update scores or
recommend routing. Keep all inputs, packets, judgments and reports outside Git.

## Prepare a private study

A study has three keys.

- `inputs` and `observations` follow the manifest contract. Keep the original
  manifest digest separately. The audit checks every attempt, including retries.
  Unplanned attempts stop the export so their costs cannot silently disappear.
- `rubric` maps each journey ID to a record such as
  `{"family":"board","seeded_finding":0}`. Freeze this mapping before collection.
  Use one family for all viewports and synthetic variants of the same journey.
  The index identifies the seeded mismatch in the faulty twin, starting at zero.

Version 1 uses synthetic title checks. Each manifest evidence rule has one
retained pair of source and displayed titles, in rule order. The only title
tokens are `oak`, `elm` and `ash`. No free text or artifact paths enter packets.
A healthy twin expects PASS and a faulty twin expects FAIL. A first return adds
fields like these to its observation.

```json
{
  "result": "FAIL",
  "finding": 0,
  "proof": [["oak","elm"],["ash","ash"],["oak","oak"]],
  "seconds": 10,
  "cost_usd": 0.5
}
```

PASS has a null finding. Record elapsed seconds and metered USD on each attempt.
Use null for unknown measurements, including estimated charges. The optional
attempt evidence audit `evidence_ok: false` vetoes credit.

## Export, lock and score

Set `dir` to a private directory containing `study.json` and `manifest` to
the frozen manifest digest. Each command creates a fresh directory (0700)
with private files (0600) and prints only a SHA-256 digest. Retain each digest
separately at that stage. Existing directories and locations inside the checkout
are refused.

```sh
script=scripts/qa_matched_grade.py
ledger=$(python3 "$script" export --study "$dir/study.json" --digest "$manifest" --out "$dir/batch")
```

Give the independent judge **one file** from `batch/packets/`. Its random ID,
rubric, pairs and claimed index are the entire packet. Keep the ledger, study
and all other packets private. The judge checks whether the claim follows from
the pairs. A positive ruling requires agreement everywhere for a null finding
or a difference at the cited index. The judge can reject inadequate evidence.
Collect the rulings as a JSON array in `judgments.json`, using the SHA-256 of
the exact packet file with the `sha256:` prefix.

```json
[{"packet_id":"<opaque id>","packet_digest":"sha256:<hex>","judge":"auditor","supported":true}]
```

```sh
seal=$(python3 "$script" lock --ledger "$dir/batch/ledger.json" --digest "$ledger" \
  --judgments "$dir/judgments.json" --out "$dir/sealed")
python3 "$script" report --study "$dir/study.json" --digest "$seal" \
  --locked "$dir/sealed/locked.json" --out "$dir/result"
```

Locking needs no answer key. The ledger binds the entire study and each packet
to its original slot. A repeated ID, wrong packet hash, unsupported positive
ruling or judge identity containing a profile label, family or service alias
(including retries) fails the lock. Missing rulings remain pending. Reporting
checks the seal, rebuilds every packet with its original ID and checks the
ledger before comparing judgments with truth. A new export uses fresh IDs.
Keep the lock digest with the private report to reproduce the exact comparison.

The custodian must establish independence, map accounts to their actual serving
identities, isolate the judge and retain the original digests. Hashes detect
changes relative to those pins. They cannot authenticate a judge, detect a
fabricated observation or establish when someone first saw the answer key.

## Read result/report.json

Every planned slot has one first disposition. An explicit `absent` means
`no-run`. A missing first observation, verdict or complete proof yields
`missing-observation`. Setup faults and timeouts survive successful retries.
A wrong service or other manifest violation excludes quality credit for that
slot. The attempt history and audit issues remain visible.

- `first_return` counts first responses, including fallbacks. `answer_matches`
  checks the raw answer. `supported` counts judgments backed by evidence.
  `verified_yield.confirmed` requires all three, valid delivery and the exact
  seeded finding for a defect. `possible` adds only pending supportable claims
  consistent with truth. Divide both counts by `assigned`.
- A seeded assignment without verified detection counts as missed. A judged
  FAIL on a clean assignment counts as a false alarm. The minimum miss count
  and possible alarm count show the effect of outstanding judgments.
- Seconds and USD per verified outcome divide all attempt totals, including
  failures and retries, by confirmed outcomes. A missing measurement or attempt
  leaves its total unknown. A zero denominator yields null.
- Compare Cursor and standalone Gemini separately with the profile whose
  serving family is Claude. Each pair needs a valid three-way block of complete
  first returns and both judgments. `missing` counts exclusions by side, both
  sides or the third slot alone. The paired difference divides challenger-only
  wins minus Claude-only wins by paired blocks. Assignment bounds use every
  planned block. Subtract Claude possible from challenger confirmed for the
  lower bound and Claude confirmed from challenger possible for the upper.
- Only journey families contribute independent observations. Average paired
  differences within each family, then weight family means equally. The
  exploratory two-sided exact sign test counts one sign per non-tied family.
  It assumes independent family signs and cannot correct selective dropout.

The [synthetic tests](../../tests/test_qa_matched_grade.py) include a four-block
example where the challenger wins the only complete pair but times out three
times. Its paired difference is +1 and its assignment difference is −0.5.
Run `env -u ORCH_DB python3 -m pytest -q tests/test_qa_matched_grade.py` to
replay the file exchange and hand-counted examples.
