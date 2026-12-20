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
  #    `source_digest`, and start isolated loopback-only instances (outbound blocked).

  # 3. Hand the separately run blind session ONLY its copied `tasks/<assignment_id>.md`
  #    and the opaque loopback URLs for `target-a` and `target-b`. Never pass the
  #    trusted checkout, git history, `sealed/`, `exchange.jsonl` or revision SHAs.
  #    The blind session writes its return JSON envelope to "$scratch/returns/<id>.json".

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
- The blind session returns a v1 envelope containing `version`, `assignment_id`,
  `verifier`, `report` (following the [journey verifier](../../lib/brief/journey_verifier.py)
  contract), `runs` (keyed by opaque `target-a`/`target-b` and `arm-1`..`arm-n`
  with `source_digest`, `before`/`after` snapshots and step proofs), `proofs`
  (base64 payload plus SHA-256 digest) and optional `packet_sha256`.
- `import` locks `--out`, binds and validates the submission before writing to
  `exchange.jsonl`, replays observations through the fixed built-in replay
  adapter and stores verified proof receipts under `artifacts/journey-run/`.
  Repeat imports of an already-finished `(event_id, assignment_id)` pair return
  `status=already-imported` and the saved row without replaying again. See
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

## Refusals

A refusal exits `2` and prints `refused: <reason>` on stderr without mutating
the output directory or ledger.

| Condition | Refusal |
| --- | --- |
| Missing `--rehearsal` flag | `rehearsal-required` |
| `journey-control` batch or envelope | `synthetic-control` |
| Unsafe or symlinked `--out` (including `--checkout` or state dirs) | `unsafe-output-dir` |
| Verifier equals builder, or envelope includes self-reported verdict/score/credit | `self-report` |
| Invalid checkout, unknown git commit or invalid `--verify-skill` path | `invalid-checkout`, `unknown-revision`, `invalid-verify-skill` |
| Re-exporting over existing sealed assignments, or missing/tampered sealed files | `assignments-exist`, `missing-assignments`, `invalid-assignments`, `changed-inputs` |
| Blind packet leak or size limit exceeded | `packet-leak`, `packet-too-large` |
| Wrong assignment/target/arm, wrong verifier or missing/mismatched proof bytes | `swapped-submission`, `unassigned-verifier`, `missing-source-bytes` |
| Concurrent output lock, base revision conflict, completed event or bad ledger | `output-busy`, `base-mismatch`, `event-completed`, `invalid-ledger`, `project-mismatch` |

## Check the contract

```sh
env -u ORCH_DB python3 -m pytest tests/test_journey_exchange.py
python3 scripts/check_invariants.py --check-prose
```
