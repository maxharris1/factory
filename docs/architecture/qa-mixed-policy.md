# Staging a saved QA mix

[Mixed QA policy](../../lib/qa_mixed_policy.py) builds an in-memory proposal.
Discarding it leaves routing settings, project configuration and dispatch unchanged.
A candidate grants no permission to launch a runner or change a gate.

## Inputs

Call `read_saved_qa_mix(connection, base_config)` with a read-only SQLite connection.
It obtains the effective pool and shares together from
[`live_routing`](../../lib/routing_settings.py). Callers with that pair can use
`saved_mix_from_live_routing` directly. A share must round-trip through a whole
percentage. Staging requires an applied save version and an explicit
share for each of the three providers. The shares must total 100.

Pass the snapshot, repository, existing `QaConfig`, `ProjectMixOptIn` and a tuple of
`ProviderReadiness` records to `stage_mixed_allocation`. The opt-in names a policy
revision, one permitted environment per provider and an optional saved version pin.
It is separate from the project's one or two configured runners. A project
declares it as `qa.mix` in `factory.md`, as [Activation](#activation) describes.
Missing or disabled opt-in produces no candidate.

The [scratch database test](../../tests/test_qa_mixed_policy.py) stages this saved
pool in canonical order. The saved QA pool supplies the exact model and effort.

| Provider | Harness | Share | Model | Effort | Project environment |
| --- | --- | ---: | --- | --- | --- |
| claude-cloud | claude | 30% | claude-opus-5-6 | medium | ci |
| cursor-cloud | cursor | 40% | grok-4.7-xhigh | high | web |
| gemini-cloud | gemini | 30% | gemini-4-neon | low | ci |

## Refusal and verification

Each provider needs a positive readiness declaration for the exact environment,
model and effort. If Gemini lacks one, the entire proposal fails. Cursor and Claude
keep their requested weights and no replacement is selected. Refusals identify the
field and a known provider when possible. Reasons never echo supplied values.
A competing `qa.allocation`, conflicting runner pin or duplicate provider alias
(such as `gemini` and `gemini-cloud`) also blocks staging.

The candidate retains the project gate and visual hold. Its `qa-mixed-alloc/v1`
version binds the saved version, revision, weights, profiles, environments and gates.
The full SHA-256 `input_fingerprint` also binds the repository, project QA configuration,
opt-in pin, disabled harnesses and readiness records. Provider order in the saved
pool and readiness list carries no priority.

Call `verify_candidate` with a fresh snapshot and current inputs. It stages again
and compares the whole candidate. A changed input, even a new save of identical
shares, requires a fresh proposal. Staging trusts the supplied capability decision.
It performs no live probe, freshness assessment or ticket draw.

## Preview one ticket

`decide_mixed_qa_runner(candidate, repo, ticket)` takes a staged candidate for
that repository. It uses [assignment_unit](../../lib/qa_runner_policy.py) to
lowercase the repository, trim surrounding spaces and validate the ticket ID.
For a given policy version, every lane, retry and later head of `org/repo#1`
shares one assignment.

Join `qa-mixed-alloc/v1`, the policy version and the unit with the ASCII unit
separator (`0x1f`). Hash the UTF-8 bytes with SHA-256 and read the first eight
bytes as an unsigned big-endian integer. In the table order above, select the
first runner where `draw * total_weight < cumulative_weight * 2**64`. A runner
with zero weight can appear only in the fallback list.

`MixedQaDecision.record()` includes the draw as 16 hexadecimal digits so JSON
readers preserve every bit. It limits the encoded record to 1,024 characters.
To replay the draw in another process, pass the JSON from `candidate.to_record()`
through `StagedAllocationCandidate.from_record()`. Reconstruction restores
canonical order and checks the policy version. Use `verify_candidate` to check
the input fingerprint against current project settings and readiness.

## Preview a distribution

`preview_distribution(candidate, tickets)` accepts an iterable of `(repo, ticket)`
pairs. It counts each canonical unit once and returns the total, requested
percentages, counts and observed percentages in canonical order. An empty batch
reports zero counts and observed percentages. Each draw stands on its own, so
the batch can differ from the requested shares. For example, the
[fixed preview tests](../../tests/test_qa_mixed_policy.py) assign ticket 1 to
Cursor and observe 39.11% Cursor across tickets 1 through 10,000 for the same
40% request.

## Preview the effective policy

`preview_effective_policy` reports what one ticket would run under the mix. It
takes the staging inputs plus `ticket`, `now` and optionally `max_age_seconds`
and `browser`. The age limit defaults to one hour. The `EffectivePreview` status
is one of five values.

| Status | When | Runner | Assignment record |
| --- | --- | --- | --- |
| `no_qa` | No opt-in and no QA configuration | none | none |
| `ordered` | No opt-in and no `qa.allocation` | `qa.runners[0]` | none |
| `weighted` | No opt-in and `qa.allocation` is set | the project draw | `decide_qa_runner(qa, repo, ticket).record()` |
| `mixed` | Opt-in staged with fresh measured readiness | the mixed draw | `MixedQaDecision.record()` |
| `refused` | Opt-in that cannot stage | the project's current runner | the project's current record |

Without an enabled opt-in, the preview matches the dispatcher exactly and ignores
the saved mix and readiness. A refused opt-in reports refusals and leaves the
project on its current ordered or weighted runner.

The mix excludes a missing QA configuration, `qa.shootout`, any `local-docker`
runner and any provider outside the three cloud providers. Before drawing, the
preview rejects readiness recorded in the future or more than `max_age_seconds`
before `now`. It also rejects readiness without a finite timestamp, from a source
other than `measured`, or missing a measured result for a capability that
[`qa_capabilities.describe`](../../lib/qa_capabilities.py) requires for the project.
A refusal never changes the gate: `effective_gate` equals `qa.gate` and
`gate_weakened` stays false, so blocking QA keeps blocking.

The module is read-only. It reads the saved mix through `live_routing` and never
calls `routing_settings.change`, opens a socket, starts a process, enqueues a job
or writes `factory.md`. The [`test_policy_3` tests](../../tests/test_qa_mixed_policy.py)
replace those paths with failing stubs, compare SHA-256 digests of the database
and `factory.md` before and after, and audit the module's imports.

## Activation

A project opts in with a `qa.mix` block beside its cloud runners. It names a policy
revision, exactly one environment token for each of the three providers and an
optional pin on the saved routing version. The environments for the configured
runners must match their `environment` settings.

The front matter below is a complete, isolated `factory.md` for the
[offline preview](#preview-and-audit). Write it between `---` lines on its own,
not merged into another project's file. The preview's readiness and draw depend
on the whole `qa` block: `qa.profile` and `qa.fixtures.load` decide which
capabilities readiness must measure, and `qa.gate` and
`qa.visual_hold` are part of the policy digest that seeds the draw. A project
with other settings needs readiness for its own required capabilities and draws
its own lanes.

```yaml
base_branch: main
tickets: github
builder: {harness: claude}
reviewer: {harness: codex}
review: {rounds: {low: 1, high: 3}, verify: none}
ship: handoff
skills: []
qa:
  enabled: true
  gate: block
  visual_hold: true
  runners: [claude-cloud, cursor-cloud]
  claude_cloud: {environment: full-stack}
  cursor_cloud: {environment: full-stack}
  profile: none
  lane: {boot: echo, base_url: 'http://localhost'}
  mix:
    enabled: true
    revision: 1
    environments: {claude-cloud: full-stack, cursor-cloud: full-stack, gemini-cloud: ci}
    saved_version: 1
```

[The parser](../../lib/factory_md.py) rejects an enabled `qa.mix` combined with
`qa.allocation`, `qa.shootout` or a `local-docker` runner. `enabled: false` parses
to no mix. A strict reader such as `orch check-config` fails on a mix problem.
The poller and other non-strict readers warn and disable only `qa.mix`, so the
project keeps its current policy and gate.

For a ticket with no earlier primary QA job, [dispatch](../../lib/dispatch/qa.py)
converts the block to a `ProjectMixOptIn` and calls `resolve_activation` with
evidence from an injected `QaMixSource`. The production dispatcher builds its
`QaCoordinator` without a source, so an enabled `qa.mix` changes no live dispatch.
[`test_activate_3_no_live_call`](../../tests/test_qa_routing_explain.py) pins that.

## Staged evidence

`resolve_activation` returns `mixed` only when all of the following hold. Any
refusal leaves the ticket on the project's current policy and gate. Dispatch
records the sorted codes as `qa-mix:refused:<codes>` in `poll_errors` and an
exception in the source as `qa-mix:error:<type>`.

- **Project.** QA is configured with a known `qa.profile`, one or two distinct
  runners from `claude-cloud` and `cursor-cloud`, no shootout and no allocation.
- **Saved mix.** The routing save has an applied version and an explicit whole
  percentage for each provider, totalling 100. Each provider not switched off has
  an exact profile. A `saved_version` pin equals the saved version.
- **Environments and runners.** Each opt-in environment is a token. A configured
  runner's environment equals it, and a pinned runner model equals the saved profile.
- **Readiness.** Each provider has one capable record for the exact environment,
  model and effort, with a finite `recorded_at` no more than an hour before `now`
  and not after it, `source: measured`, a measured result for every capability
  [`qa_capabilities.describe`](../../lib/qa_capabilities.py) requires and a hosted
  `qualification` token.
- **Readers.** At least one reader is declared, and every reader parses `qa-mixed-alloc/v1`.
- **Workers.** One worker per lane runner can launch the saved profile. The Claude
  lane sends the model only. The Cursor lane sends its effort or omits it. The
  Gemini profile must be `gemini-4-neon` at `low`, which runs on `gemini-trial`
  as `gemini-4-neon-low`.

[Mixed QA policy](../../lib/qa_mixed_policy.py) emits these refusal codes.

| Code | Field | Guards |
| --- | --- | --- |
| `unsupported_config` | `qa` | A cloud QA project with one or two cloud runners, a known profile and no shootout |
| `invalid_repo` | `repo` | An owner and repository name |
| `invalid_revision` | `policy_revision` | A revision in range |
| `invalid_allocation` | `qa.allocation` | A project allocation that can assign a runner |
| `ambiguous_precedence` | `qa.allocation`, `qa.runners.model`, `workers`, any provider list | No allocation, no conflicting runner model, no duplicate worker or provider |
| `unsupported_provider` | any provider list | Only the three cloud providers and their harness aliases |
| `missing_mix` | `version` | An applied save with explicit shares |
| `stale_mix` | `saved_version` | No save after the pin |
| `version_mismatch` | `saved_version` | Any other pin difference |
| `invalid_weights` | `shares` | Whole percentages totalling 100 |
| `missing_share` | `shares` | A share for each provider |
| `invalid_profile` | `profiles` | An exact saved model and effort |
| `environment_denied` | `allowed_environments` | An environment token for each provider |
| `environment_conflict` | `qa.runners.environment` | A runner environment equal to the opt-in |
| `unavailable` | `readiness` | A capable readiness record |
| `invalid_time` | `readiness.recorded_at`, `now` | Finite timestamps and a valid age limit |
| `profile_mismatch` | `readiness` | Readiness for the exact environment, model and effort |
| `future_readiness` | `readiness.recorded_at` | No record dated after `now` |
| `stale_readiness` | `readiness.recorded_at` | No record more than an hour old |
| `unmeasured_readiness` | `readiness.source` | Measured readiness |
| `incomplete_capabilities` | `readiness.capabilities` | Every required capability measured |
| `unqualified` | `readiness.qualification` | A hosted qualification token |
| `incompatible_reader` | `readers` | At least one reader, each parsing mixed records |
| `incompatible_worker` | `workers` | A worker that can launch the saved profile |
| `inputs_changed` | `candidate` | `verify_candidate` only: unchanged staging inputs |

The offline preview reads the same evidence from a JSON file. Freshness is
judged against the file's `now`, not the wall clock. Produce `saved_mix` with
`read_saved_qa_mix` on the same snapshot. Run this in the folder that holds
`snapshot.db`, with the factory checkout on `PYTHONPATH`. It opens the backup
`immutable`, so it leaves no `-wal` or `-shm` file for the explainer to refuse:

```python
import dataclasses, json, sqlite3
from contextlib import closing
from lib.qa_mixed_policy import read_saved_qa_mix
from lib.role_router import load_routing_yml

routing, _ = load_routing_yml()
with closing(sqlite3.connect("file:snapshot.db?mode=ro&immutable=1", uri=True)) as snapshot:
    mix = read_saved_qa_mix(snapshot, routing)
print(json.dumps({**dataclasses.asdict(mix), "off": sorted(mix.off)}))
```

The sample below needs a snapshot whose applied routing save is version 1 with
QA shares of 30% Claude, 40% Cursor and 30% Gemini and the QA pool
`claude-opus-5-6` at `medium`, `grok-4.7-xhigh` at `high` and `gemini-4-neon` at
`low`. A save with other profiles reads back different `profiles`, and readiness
and workers must then match those instead. The `artifacts` capability is the only
one the isolated project above requires. A project that loads fixtures or runs a
`full-stack` or `supabase` profile needs a measured result for each of those too.

```json
{
  "saved_mix": {
    "version": 1,
    "shares_defaults": false,
    "shares": [["claude-cloud", 30], ["cursor-cloud", 40], ["gemini-cloud", 30]],
    "profiles": [
      {"provider": "claude-cloud", "harness": "claude", "model": "claude-opus-5-6", "effort": "medium"},
      {"provider": "cursor-cloud", "harness": "cursor", "model": "grok-4.7-xhigh", "effort": "high"},
      {"provider": "gemini-cloud", "harness": "gemini", "model": "gemini-4-neon", "effort": "low"}
    ],
    "off": []
  },
  "readiness": [
    {"provider": "claude-cloud", "capable": true, "environment": "full-stack", "model": "claude-opus-5-6",
     "effort": "medium", "recorded_at": 1800000000, "capabilities": {"artifacts": "measured"},
     "source": "measured", "qualification": "hq-claude-cloud-1"},
    {"provider": "cursor-cloud", "capable": true, "environment": "full-stack", "model": "grok-4.7-xhigh",
     "effort": "high", "recorded_at": 1800000000, "capabilities": {"artifacts": "measured"},
     "source": "measured", "qualification": "hq-cursor-cloud-1"},
    {"provider": "gemini-cloud", "capable": true, "environment": "ci", "model": "gemini-4-neon",
     "effort": "low", "recorded_at": 1800000000, "capabilities": {"artifacts": "measured"},
     "source": "measured", "qualification": "hq-gemini-cloud-1"}
  ],
  "readers": [
    {"reader": "dispatch", "schemes": ["qa-alloc/v1", "qa-mixed-alloc/v1"]},
    {"reader": "qa-worker", "schemes": ["qa-alloc/v1", "qa-mixed-alloc/v1"]},
    {"reader": "explainer", "schemes": ["qa-alloc/v1", "qa-mixed-alloc/v1"]}
  ],
  "workers": [
    {"runner": "claude-cloud", "profiles": [["claude-opus-5-6", null]]},
    {"runner": "cursor-cloud", "profiles": [["grok-4.7-xhigh", "high"]]},
    {"runner": "gemini-trial", "profiles": [["gemini-4-neon-low", null]]}
  ],
  "now": 1800000600
}
```

## New tickets and rollback

Only a ticket with no earlier primary QA job can take a fresh mixed assignment.
Dispatch and the explainer look for a primary `qa_runs` row joined to a job. A
ticket first dispatched under the project policy keeps that policy. A primary run
that queued no job, such as a skipped head whose plan selected no scenarios
(`scope` `none`), does not fix the assignment: the ticket stays new, and its
first QA job, even an approver's **Re-run QA** after the opt-in, can draw a mixed lane
([`test_activate_3_skipped_primary_run_without_a_job_leaves_the_ticket_new`](../../tests/test_dispatch_qa.py)). A mixed
record carries through every
[retry, resume and rerun](../../tests/test_dispatch_qa.py) (`test_activate_1_mixed_record_carries_through_retry_resume_and_rerun`)
and every [new head](../../tests/test_dispatch_qa.py) (`test_activate_1_new_head_carries_the_mixed_record_without_redrawing`)
without a fresh draw, whether or not `qa.mix` is still enabled.

To roll back, set `enabled: false` or remove the block. Rollback is prospective.
New tickets return to `qa.runners` order, and tickets that already hold a mixed
record keep it. A ticket counts as new until its first primary QA job, so a ticket
with only a skipped primary run when the mix was enabled takes the policy in force
when its first job queues. Bumping `revision` or saving the mix again creates a new policy
version, which applies to new tickets only.

Without an opt-in, dispatch and the explainer behave exactly as before for ordered
runners, legacy `qa.allocation` weights, existing fallback history, `local-docker`
and shootout. [`test_activate_3_mix_disabled_dispatch_is_byte_identical`](../../tests/test_dispatch_qa.py)
and [`test_activate_3_explainer_unchanged_without_opt_in`](../../tests/test_qa_routing_explain.py)
pin that.

## Preview and audit

The [routing explainer](qa-routing-explain.md) previews an enabled `qa.mix` from a
standalone snapshot and the evidence file, and audits recorded mixed shares:

```sh
python3 scripts/qa_routing_explain.py --factory-md factory.md --db snapshot.db --repo maxharris1/factory --ticket 762 --mix-evidence mix-evidence.json --audit
```

With the samples above, ticket 762 is new and draws the Gemini lane:

```text
Ticket 1 mix: new | mixed gemini-trial (model gemini-4-neon, effort low) | requested claude-cloud 30%, cursor-cloud 40%, gemini-cloud 30%
```

A ticket with an earlier primary QA job reads `existing`, and `unreadable` when
the snapshot cannot tell. A ticket whose only primary run queued no job reads `new`. A refusal prints its codes and the current ordered or weighted
runner. The preview prints no assignment ids, policy digest, draw or evidence values.
[Audit observed mixed shares](qa-routing-explain.md#audit-observed-mixed-shares)
explains the audit, which counts each ticket once per policy even after rollback.

The explainer opens the snapshot read-only. It makes no socket connection,
starts no process, never calls `routing_settings.change` and writes nothing.
