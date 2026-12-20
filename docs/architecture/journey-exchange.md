# Offline journey verification exchange

The [offline operator exchange CLI](../../scripts/journey_exchange.py) makes
[independent journey verification](independent-journey-verification.md) usable
on an existing project before any paid automation. It exports blind task packets
from a trusted local project checkout, accepts observations returned by a
separately run isolated project session, replays the submitted evidence with a
fixed built-in replay adapter (never code selected from a candidate issue) and
writes redacted status output.

The [offline verifier boundary](../../knowledge-base/ARCHITECTURE.md#what-does-the-offline-journey-verifier-see)
keeps target roles, arm roles and provenance private. Exchange results carry
`category=independent-project`, `scope=project`, `mode=offline-rehearsal` and
`rehearsal=true`. This is an offline shadow rehearsal only: it earns no
production credit and leaves required QA, product code, approvals, merge,
retry, routing and live scheduling unchanged.

## Operator handoff

Run from the factory repository root with Python 3 and a trusted local checkout
of the target project. Allow loopback only for staged fixtures, block outbound
network services, use synthetic or explicitly supplied private local fixtures
and keep every batch, staged target, return envelope and output directory out
of Git.

```sh
(
  set -eu
  unset ORCH_DB
  scratch=$(mktemp -d "${TMPDIR:-/tmp}/journey-exchange.XXXXXX")
  trap 'rm -rf "$scratch"' EXIT

  # 1. Export blind tasks and operator-only sealed mappings from the trusted checkout.
  python3 scripts/journey_exchange.py export \
    --batch "$batch_json" \
    --checkout "$project_checkout" \
    --out "$scratch/exchange-out" \
    --verifier verifier-1 \
    --permitted db \
    --simulated mail \
    --verify-skill skills/verify-project/SKILL.md \
    --rehearsal

  # 2. On the trusted side, materialize each opaque target from sealed/assignments.json
  #    with `git -C "$project_checkout" archive --format=tar <rev>` into a separate
  #    private directory under "$scratch/targets/", confirm its grouped SHA-256 matches
  #    `source_digest`, and start isolated loopback-only instances (outbound blocked)
  #    that expose their own staged archive SHA-256 to the session (for example, via a
  #    loopback fixture endpoint such as `GET /__source` in tests/test_journey_exchange.py).

  # 3. Hand the separately run blind session its copied `tasks/<assignment_id>.md`,
  #    its assigned verifier ID (the same `--verifier` ID passed to `export`, supplied
  #    out-of-band because the task packet omits it), and the opaque loopback URLs for
  #    `target-a` and `target-b`. Never pass the trusted checkout, git history,
  #    `sealed/`, `exchange.jsonl`, target/arm roles or revision SHAs.
  #    The blind session reads each target's archive SHA-256 from the fixture and
  #    writes its return JSON envelope to "$scratch/returns/<id>.json".

  # 4. Bind, replay and record each returned submission on the trusted side.
  python3 scripts/journey_exchange.py import \
    --batch "$batch_json" \
    --checkout "$project_checkout" \
    --out "$scratch/exchange-out" \
    --return "$scratch/returns/$assignment_id.json" \
    --assignment "$assignment_id" \
    --verify-skill skills/verify-project/SKILL.md \
    --rehearsal

  # 5. Snapshot returned and still-pending assignments into private results.json.
  python3 scripts/journey_exchange.py status \
    --batch "$batch_json" \
    --checkout "$project_checkout" \
    --out "$scratch/exchange-out" \
    --verify-skill skills/verify-project/SKILL.md \
    --rehearsal
)
```

For real private runs, replace the ephemeral `scratch` directory with a
dedicated private directory outside Git and retain it across `export`, `import`
and `status`.

- `export`, `import` and `status` share `--batch`, `--checkout`, `--out`,
  `--rehearsal`, `--project`, `--as-of`, `--digest`, `--verify-skill` and
  `--protocol-version`.
- `export` adds `--verifier ID`, repeatable `--permitted DEP` and repeatable
  `--simulated DEP`. When `--verify-skill` is supplied, its file must resolve
  inside `--checkout` without escaping via symlinks; its grouped SHA-256 digest
  is pinned into `sealed/assignments.json` and re-verified on `import` and
  `status`.
- The blind session returns a v1 JSON envelope containing:
  - `version` (`1`), `assignment_id` (from the task packet) and `verifier`
    (the assigned verifier ID passed out-of-band to the blind session because
    `tasks/<assignment_id>.md` omits it; omitting `verifier` refuses with
    `invalid-envelope`).
  - `report`, following the [journey verifier](../../lib/brief/journey_verifier.py)
    contract.
  - `runs`, a JSON **array** of run records (not a target- or arm-keyed JSON
    object). Each element carries `target` (`target-a` or `target-b`, with both
    targets present), `arm` (opaque `arm-1`..`arm-n` from the packet), `attempt`
    (unique positive integer per `(target, arm)` within the protocol attempt and
    repeat bound), `source_digest` (the target's staged `git archive` SHA-256
    digest, raw or colon-grouped, as exposed by the target fixture such as
    `GET /__source` in
    [`tests/test_journey_exchange.py`](../../tests/test_journey_exchange.py)),
    `before` and `after` state-snapshot objects, and `steps` (ordered step
    records with `step`, `kind`, `observed`, `failed` and `proof` reference).
  - `proofs`, a JSON object mapping each referenced proof ID to
    `{"sha256": ..., "content_base64": ...}`, plus optional `packet_sha256`.
- `import` locks `--out`, runs preflight binding and ledger validation before
  writing anything, then appends and fsyncs a `started` row to `exchange.jsonl`
  before replaying observations through the fixed built-in replay adapter,
  storing verified proof receipts under `artifacts/journey-run/` and appending
  the `finished` row. Repeat imports of an already-finished
  `(event_id, assignment_id)` pair return `status=already-imported` and the
  saved row without writing or replaying again. See
  [exchange retry semantics](../../knowledge-base/EVALUATIONS.md#how-do-retries-count-in-an-offline-project-exchange).

## Private scratch and redaction

Keep `--out` in a private local scratch path. `export`, `import` and `status`
refuse `--out` as `unsafe-output-dir` whenever it is inside, equal to or
wrapping `--checkout`, inside the factory checkout, inside `ORCH_STATE_DIR`,
`ORCH_DASHBOARD_DIR`, `~/.local/state/factory` or `/srv/orch`, or traverses a
symlink on `--out` or any ancestor.

Inside `--out`, directories use mode `0700` and files use mode `0600`:

- `tasks/<assignment_id>.md`: leak-checked blind packets. Export refuses with
  `packet-leak` if a packet contains raw or grouped `base`/`head` SHAs, any
  7+ character hex substring from them, original arm IDs or arm roles, target
  roles (`base`/`head` alongside `target-*`), forbidden provenance keys or
  strings rejected by [`check_output`](../../scripts/parent_verification_report.py).
- `sealed/assignments.json`: operator-only mapping of opaque targets and arms
  back to pinned revisions, archive digests and verifier view digests.
- `exchange.jsonl`: append-only, fsynced ledger of `started` and `finished`
  rows. Every line passes `check_output` before write and on load.
- `artifacts/journey-run/`: verified proof receipts under extensionless object
  keys from [the journey runner](../../lib/journey_run.py).
- `results.json`: atomically written status snapshot mirroring `status` stdout
  and validated by `check_output` before rename.

Before replayed steps reach `journey_run`, observations pass through
`_redact_observed`, which masks tokens, private filesystem paths, emails and
ungrouped hex (falling back to `[masked]` if any unsafe pattern remains).
`import` stdout, `exchange.jsonl` and `results.json` omit raw observation prose
and keep only output-safe structured fields.

## Pending assignments and distinct categories

`status` writes `results.json` with `version=1`, `provenance`, `counts` and
`entries`. Every entry carries `category=independent-project` and
`scope=project`:

- **Returned eligible assignment** (`status=returned`): carries the ledger's
  `verdict`, `completed`, `complete`, `attribution`, `attempt`,
  `receipts_verified`, `obligations`, `unavailable`, `incomplete_reasons`,
  `simulated` and `prior_incomplete_attempts`. Any simulated dependency stays
  visible (`incomplete_reasons=["simulated"]`) and records
  `credited=false, unverified="simulated"` on affected obligations while real
  permitted dependencies can still be credited.
- **Unreturned eligible assignment** (`status=pending`): serializes with
  `verdict=null`, `completed=false`, `complete=false`, `attribution=null`,
  `attempt=null`, `receipts_verified=0`, `obligations=[]` and any
  `prior_incomplete_attempts` from interrupted starts. `counts.pending` equals
  `counts.exported - counts.returned`.
- **Held or duplicate batch entry** (`status=held` or `duplicate`): keeps its
  selection status with null assignment and outcome fields.

The synthetic control fixture and an independently observed project are kept in
distinct categories and never substitute for each other:

| Dimension | Synthetic control (`scripts/journey_verify.py`) | Independent project (`scripts/journey_exchange.py`) |
| --- | --- | --- |
| `provenance.project_id` | `journey-control` | Registered project ID (never `journey-control`) |
| `scope` | `control` (`provenance` and `ledger.jsonl`) | `project` (`provenance`, `entries` and `exchange.jsonl`) |
| `category` | Absent (control fixture only) | `independent-project` (`provenance`, `entries` and `exchange.jsonl`) |
| `mode` / `rehearsal` | `offline-rehearsal` / `true` | `offline-rehearsal` / `true` |
| Ledger file | `ledger.jsonl` | `exchange.jsonl` |
| Cross-use guard | `browser-control` refuses foreign projects (`foreign-adapter`) | Refuses `journey-control` batches/envelopes (`synthetic-control`) and `control` ledger rows (`invalid-ledger` / `project-mismatch`) |

## Refusals and recovery

A refusal exits `2` and prints `refused: <reason>` on stderr. **Preflight**
refusals (validation in `export` and `status` before writing files, and all
binding and ledger checks in `import` before the `started` row is appended)
leave the output directory and `exchange.jsonl` untouched.

Once `import` passes preflight checks, it appends and fsyncs a `started` row for
the current `attempt` to `exchange.jsonl` before replay opens `artifacts/` and
writes verified receipts. If replay then refuses (for example, `unsafe-output-dir`
when `$out/artifacts` is obstructed by a regular file, or `unsafe-artifact-key`
when a path inside `artifacts/` such as `artifacts/journey-run` is a symlink) or
is interrupted before `finished` is written, that `started` row remains in the
append-only ledger. To recover, fix the obstruction or failure cause and re-run
the same `import` command: because no `finished` row exists for
`(event_id, assignment_id)`, `import` records the next attempt (for example,
`attempt=2`), completes replay and appends `finished`. `status` keeps the
interrupted attempt visible in `prior_incomplete_attempts` (for example, `[1]`),
both while the assignment is `pending` and after the retry reaches `returned`.

Do not place a directory symlink at `$out/artifacts`: `FileStore` resolves its
root directory rather than rejecting a directory symlink there, so a symlink to
an unblocked directory redirects `journey-run/` proof-receipt writes outside
private scratch while still appending `finished` for that attempt. Removing the
symlink and retrying `import` afterward returns `already-imported` without
recreating local receipts under `$out/artifacts`.

| Condition | Refusal |
| --- | --- |
| Missing `--rehearsal` flag | `rehearsal-required` |
| `journey-control` batch or envelope | `synthetic-control` |
| Unsafe or symlinked `--out` (including `--checkout`, state dirs or a non-directory `$out/artifacts`) or unsafe/symlinked path inside `artifacts/` | `unsafe-output-dir`, `unsafe-artifact-key` |
| Verifier equals builder, or envelope includes self-reported verdict/score/credit | `self-report` |
| Invalid checkout, unknown git commit or invalid `--verify-skill` path | `invalid-checkout`, `unknown-revision`, `invalid-verify-skill` |
| Re-exporting over existing sealed assignments, unknown `--assignment` ID, or missing/tampered sealed files | `assignments-exist`, `unknown-assignment`, `missing-assignments`, `invalid-assignments`, `changed-inputs` |
| Blind packet leak or size limit exceeded | `packet-leak`, `packet-too-large` |
| Malformed envelope or missing required envelope key (such as `verifier`), invalid `report`, malformed `runs` (such as a keyed JSON object instead of an array, unknown `target`/`arm` label, bad `attempt` or unexpected steps), or malformed `proofs` | `invalid-envelope`, `invalid-report`, `invalid-runs`, `invalid-proofs` |
| Swapped submission (mismatched `assignment_id` vs `--assignment`, sibling `packet_sha256`, mismatched `report.case`, `source_digest` belonging to the other target or a sibling assignment, or steps belonging to another blinded arm) | `swapped-submission` |
| Malformed or wrong verifier ID | `invalid-verifier`, `unassigned-verifier` |
| Missing/empty `runs` or `proofs`, missing `target-a`/`target-b`, unrecognized `source_digest`, or missing/mismatched proof bytes or SHA-256 | `missing-source-bytes` |
| Concurrent output lock, base revision conflict, completed event or bad ledger | `output-busy`, `base-mismatch`, `event-completed`, `invalid-ledger`, `project-mismatch` |

## Check the contract

```sh
env -u ORCH_DB python3 -m pytest tests/test_journey_exchange.py
python3 scripts/check_invariants.py --check-prose
```
