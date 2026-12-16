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
It is separate from the project's one or two configured runners. There is no new
`factory.md` syntax. Missing or disabled opt-in produces no candidate.

The [scratch database test](../../tests/test_qa_mixed_policy.py) stages this saved
pool in canonical order. The saved QA pool supplies the exact model and effort.

| Provider | Harness | Share | Model | Effort | Project environment |
| --- | --- | ---: | --- | --- | --- |
| claude-cloud | claude | 30% | claude-opus-5-5 | medium | ci |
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
Cursor and observe 39.88% Cursor across tickets 1 through 10,000 for the same
40% request.
