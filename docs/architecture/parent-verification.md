# Parent verification export reader

The [parent verification reader](../../scripts/parent_verification_report.py)
replays a parent issue's promise from a frozen, redacted v1 project export JSON
without hand-assembling a Python fixture. It traces the earliest promise through
split, planning, implementation, review, follow-up, QA, and combined acceptance
and identifies the first missing handoff. For the per-stage replay rules and gap
catalogue, see [Evaluations](../../knowledge-base/EVALUATIONS.md#how-do-we-check-a-frozen-parent-export).

## Offline invocation

```sh
env -u ORCH_DB python3 scripts/parent_verification_report.py \
    --export export.json \
    --project notes \
    [--as-of 2026-11-30T12:00:00Z] \
    [--digest <colon-grouped-sha256>]
```

- `--export` (required): path to a redacted v1 project export JSON file.
- `--project` (required): expected project ID; must match the export.
- `--as-of` (optional): inclusive UTC cutoff timestamp; defaults to `provenance.exported_at`.
- `--digest` (optional): expected colon-grouped SHA-256 `input_digest` of the full export.

The reader is strictly offline and read-only (`provenance.mode` is `"offline-read-only"`):
it opens no database (`ORCH_DB` is unused and `sqlite3` is never called), makes no
network calls (`socket` is never opened), performs no writes (the export file is left
unchanged), and requires no credentials or tokens.

On success (exit `0`), it prints sorted, indented JSON (`sort_keys=True, indent=2`) to
stdout with empty stderr. On refusal (exit `2`), it prints `refused: <reason>` on stderr
and writes nothing to stdout. A missing required flag (`--export` or `--project`) exits
`2` via `argparse`.

## Export schema

Top-level keys are restricted to `provenance`, `parent_number`, `issues`, and optional
`initiative`, `artifacts`, `followups`, and `combined_acceptance`. `parent_number` must
be a positive integer present in `issues`; `issues` must be a list of issue objects.
Unknown top-level fields are refused (`invalid-export`).

`provenance` must contain the exact five keys:

- `schema_version`: integer `1` (booleans, floats, and other versions are refused with `schema-version`).
- `source_kind`: either `synthetic-fixture` or `redacted-tracker-export`.
- `project_id`: validated project ID via [`lib/project_identity.py`](../../lib/project_identity.py).
- `repo`: normalized repository slug via [`lib/project_identity.py`](../../lib/project_identity.py).
- `exported_at`: UTC timestamp when the snapshot was exported.

Strict JSON parsing applies at every depth: duplicate object keys are refused with
`duplicate-field`, and non-finite numbers (`NaN`, `Infinity`, `-Infinity`, or float
overflow) are refused with `invalid-export`. Every `*_at` field (except integer epoch
`expires_at` on receipts) and `--as-of` must match strict UTC ISO-8601
(`YYYY-MM-DDTHH:MM:SS[.ffffff](Z|+00:00)`, up to microsecond precision); non-UTC offsets
and invalid calendar dates are refused with `invalid-timestamp`.

## Provenance and digest

`provenance.input_digest` is the colon-grouped SHA-256 (`hex(":", 8)`) of the canonical
JSON (`sort_keys=True, separators=(",", ":"), allow_nan=False`) of the **full export
taken before `as-of` filtering**. Reordering JSON object keys preserves `input_digest`,
while editing any value or array order changes it.

Pass a saved digest back with `--digest` to replay the exact same frozen export at any
cutoff; a mismatch exits `2` with `refused: digest-mismatch`. The emitted `provenance`
block copies the five input provenance keys and adds `as_of`, `as_of_excluded`,
`input_digest`, and `mode`.

## `as-of` cutoff semantics

`--as-of` is an inclusive UTC cutoff (events at the exact cutoff timestamp are kept).
When omitted, it defaults to `provenance.exported_at`. A cutoff strictly after
`provenance.exported_at` is refused (`as-of-after-export`).

Full export validation, project checks, input hygiene, and `input_digest` all run
**before** `apply_as_of` filters the export, so post-cutoff records cannot hide
forbidden fields or foreign-project entries. `provenance.as_of_excluded` counts:

- each list entry whose `created_at` or `observed_at` is strictly after `as_of` (dropped);
- each `closed_at` strictly after `as_of` on a retained record (resets `state` to `"open"` and `reason`/`closed_at` to `null`);
- each `merged_at` strictly after `as_of` on a retained record (resets `merged_at` to `null`);
- a `combined_acceptance` block whose `observed_at` is strictly after `as_of` (replaced with `null`).

`as_of` also sets the replay clock (`now`) used when checking receipt expiry (`expires_at`).

## Project-mismatch refusal

`--project` must equal `provenance.project_id`. In addition, every nested `project_id`
anywhere in the export must equal `provenance.project_id`, and every nested `repo` must
normalize to the same repository as `provenance.repo`. Any mismatch exits `2` with
`refused: project-mismatch`.

The project check runs **before** the input hygiene gate so cross-project exports are
refused immediately as `project-mismatch` rather than disclosing hygiene findings on
foreign data.

## Safe input and output rules

The reader refuses exports containing raw prompts, transcripts, user identities, secret
keys, private host paths, ungrouped hex strings, or redactable values:

- **Forbidden fields (`forbidden-field`)**: case-insensitive match anywhere in the export
  against `prompt`, `raw_prompt`, `system_prompt`, `user_prompt`, `messages`,
  `transcript`, `author`, `login`, `email`, `user`, `assignee`, `assignees`, `committer`,
  `actor`, and `display_name`.
- **Secret-named keys (`unsafe-input`)**: any key ending in `token`, `secret`, `passwd`,
  `password`, `pwd`, `api_key`, `api-key`, `apikey`, `auth`, `authorization`, `cookie`,
  `credential`, or `credentials` (standalone or after `-`/`_`, case-insensitive).
- **Unsafe text (`unsafe-input`)**: any key or string matching `_PRIVATE_PATH` (such as
  `/home/...`, `/Users/...`, `/tmp/...`, Windows/UNC, or `../` paths), `_UNGROUPED_HEX`
  (32+ consecutive hex characters), or changed by [`lib.redact.redact`](../../lib/redact.py)
  (emails, URLs, tokens, and credential strings).
- **Input-only hash exception**: on input, standalone 40- or 64-character lowercase hex
  hashes (commit SHAs in `orch:v1` headers and artifact digests) and JSON `"object_key"` /
  `"issue_key"` property names inside serialized receipt strings are masked before the
  unsafe-text check. This exception applies **only to input**; emitted commits and
  digests are formatted as colon-grouped hex.
- **Output gate (`unsafe-output`)**: `check_output` runs the full unsafe-text check on
  the serialized JSON before printing. If any rendered value triggers it (including a raw
  40- or 64-character hex string or a private path), stdout is withheld and exit `2`
  prints `refused: unsafe-output`.
- **No path disclosure**: missing files, permission errors, and invalid UTF-8 exit `2`
  with `refused: unreadable` and never echo the file path or OS error.

### Refusal reasons

| Reason | Trigger |
| --- | --- |
| `unreadable` | Export file cannot be read or decoded as UTF-8 (no path disclosed). |
| `duplicate-field` | Duplicate JSON object key at any depth. |
| `invalid-export` | Malformed JSON, non-finite number, invalid/unknown export or replay fields, missing parent, or split cycle. |
| `schema-version` | `provenance.schema_version` is not integer `1`. |
| `invalid-timestamp` | Any `*_at` field (excluding `expires_at`) or `--as-of` is not valid UTC ISO-8601. |
| `project-mismatch` | `--project` differs from `provenance.project_id`, or any nested `project_id`/`repo` disagrees with provenance (checked before hygiene). |
| `forbidden-field` | Any forbidden prompt, transcript, or identity key appears anywhere in the export. |
| `unsafe-input` | Secret-named key, private path, ungrouped hex (outside the input-hash exception), or redactable text in input. |
| `as-of-after-export` | `--as-of` is strictly later than `provenance.exported_at`. |
| `digest-mismatch` | `--digest` does not equal `provenance.input_digest`. |
| `unsafe-output` | Serialized output trips `check_output` (private path, ungrouped hex, or `redact` change). |

## Trace fields

Output has two top-level keys: `provenance` and `trace`. Under `trace`:

- `parent`: the requested `parent_number`.
- `promise`: `"issue#<root>"`, identifying the root issue of the split tree carrying
  the earliest promise.
- `steps`: ordered replay steps across the split tree (ordered by depth, split part
  number, then issue number), ending with one `combined-acceptance` step on the root.
  Each step carries `stage`, `issue`, `source`, `revisions`, `role`, `evidence`, and `gaps`.
- `first_gap`: zero-based index of the first step in `steps` with non-empty
  `gaps`, or `null` when every step passes.
- `first_missing_handoff`: `null` when `first_gap` is `null`; otherwise
  `{index, issue, stage, source, evidence, gaps}` copied from `steps[first_gap]`.

Stage-by-stage replay details (intake, split, plan, ready, verdict, followup, qa, and
combined acceptance) live in
[Evaluations](../../knowledge-base/EVALUATIONS.md#how-do-we-check-a-frozen-parent-export).

## Contrast guarantees

The [contrast tests](../../tests/test_parent_verification_report.py) verify that
identically closed/merged child histories (`state="closed"`, `reason="completed"`,
merged PRs, `APPROVE`, and `PASS` on every leaf) remain separable at combined acceptance:

- **Passing control**: `evidence: "verified"`, `gaps: []`, `first_missing_handoff: null`.
- **Unverified**: `evidence: "missing"` when an acceptance check is absent or a declared
  external dependency has only a mocked or unobserved run.
- **Failed**: `evidence: "failed"` when a combined-acceptance regression fails a check or
  when an independent recheck reproduces an exposed material deferred finding.
- **`reproduced` versus `conflict`**: one failing independent recheck on an exposed
  material finding records `contradiction:deferred-finding:<outcome>/<proof>:<finding_id>:reproduced`;
  adding a second passing recheck for the same exposed finding fails combined acceptance
  with `...:conflict` rather than clearing the reproduction.
- **Byte-identical replay**: repeating a run or reordering JSON object keys yields
  byte-identical output and the same `input_digest`. Permuting JSON arrays changes
  `input_digest` while keeping the rest of the rendered output byte-identical.

## Out of scope

- No live provider calls, private data, rollout, automatic retries, or changes to
  routing, approval, QA, or merge gates. Use synthetic fixtures or redacted exports.
- No authenticated exports, live tracker reads, schedules, automatic parent closure, or
  mutation of existing scorecards.
- Redacted exports cannot authenticate comment authors against a live tracker; review
  verdicts are counted from redacted `orch:v1` headers rather than live actor auth.

## Related files

- Reader script: [`scripts/parent_verification_report.py`](../../scripts/parent_verification_report.py)
- Subprocess, lifecycle, contrast, and doc tests: [`tests/test_parent_verification_report.py`](../../tests/test_parent_verification_report.py)
- Evaluation guide: [`knowledge-base/EVALUATIONS.md`](../../knowledge-base/EVALUATIONS.md#how-do-we-check-a-frozen-parent-export)
- End-to-end outcome reference: [`tests/test_factory_outcomes.py`](../../tests/test_factory_outcomes.py)
- Outcome and deferred-finding engines: [`lib/initiative_outcome_report.py`](../../lib/initiative_outcome_report.py), [`lib/initiative_findings.py`](../../lib/initiative_findings.py)
