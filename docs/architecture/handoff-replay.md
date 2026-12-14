# Handoff replay across harnesses and a fix round

[`tests/test_context_replay.py`](../../tests/test_context_replay.py) takes one ticket through each step. Every step runs on a different harness than the step before it:

| Step | Role packet | Harness | Head |
| --- | --- | --- | --- |
| plan | `plan` | Claude | `1111…` |
| build | `build` | Cursor | `1111…` |
| review | `review`, round 1 | Codex | `1111…` |
| fix | `fix`, round 2, with the replayed REVISE verdict | Gemini | `1111…` |
| verification | `review`, round 2, after the fix moved the head | Claude | `2222…` |
| merge preparation | the fix handoff's `## Handoff delta`, checked at the head that would merge | none | `2222…` |

The dispatcher builds each packet from the frozen intent, the receipts and the investigation inputs. It serializes the packet into the job detail and renders the brief. The worker side gets only the detail as JSON. It decodes the packet and renders the brief again with `ORCH_DB` unset, and a patched `sqlite3.connect` fails the test if anything opens a database. The canonical facts also hold a transcript sentinel in `brief_text` and `builder_conclusion`.

## What the fixture proves

- **No shared transcript.** The decoded packet equals the dispatcher's packet, and the worker's brief has the same bytes as the dispatcher's. The transcript sentinel is absent from every wire payload and every brief.
- **Decisions and supersession.** Every packet has the same intent revision and requirements. Its active decisions are the accepted `d-2` and the conflicting `d-3` and `d-4`. The superseded answer `d-1` never reaches a packet or brief, and neither does the unauthorized `d-5`. The worker's decoded `d-2` still names its predecessor in `supersedes: d-1`. The dispatcher's frozen intent record keeps the rest: `d-1`'s answer and the reverse ruling that `d-2` supersedes it.
- **Obligations.** The build packet keeps all three proof obligations, including the QA journey. The fix and verification packets keep open finding `f-1`, the reviewed head and the verdict URL.
- **Current proof.** The build, review and fix briefs run on three different harnesses but print the same `[valid]` line for the receipt tested at `1111…`.
- **No stale success.** At verification the head is `2222…`. The receipt tested at `1111…` and an expired receipt both show as `[stale]`, and only the fresh receipt shows as `[valid]`. At merge preparation the handoff validator rejects a passing fix that cites the old-head receipt (`stale-receipt`) or the expired one (`expired-receipt`). It accepts a fix that cites the fresh receipt.
- **Replay is deterministic.** A second run of the whole journey yields byte-identical wire payloads and briefs. Replaying the verdict comment gives the same open findings, reviewed head, reviewed base and verdict URL that the fix and verification packets carry.

## Unresolved gaps

1. **The brief does not recheck expiry when the worker runs.** A packet sets `stale` when the dispatcher builds it. `evidence_identity_lines` rechecks the head and the intent but not `expires_at`. A receipt that expires between dispatch and the worker's run still shows `[valid]`. The handoff validator still rejects the receipt, so success stays blocked. `test_gap_brief_rechecks_expiry_when_the_worker_runs` is a strict xfail.
2. **The plan brief omits open decisions.** It renders the requirements with their IDs and owners from the packet. Open decisions reach build, fix and review briefs but not plan briefs. `test_gap_plan_brief_shows_open_decisions` is a strict xfail.
3. **Workers see only open decisions.** Accepted decisions travel in the packet, but no brief prints them. `build_role_context` drops `missing-authority` rulings, so the renderer's `missing-authority` label never appears for a packet.
4. **Supersession history stays with the dispatcher.** Packets carry the surviving decision and its `supersedes` link, not the superseded answer or the reverse ruling. The worker takes the intent revision from the packet without recomputing it, so clearing the link in a packet leaves the revision unchanged.
5. **Not exercised.** The fixture runs no live harness, `orch job run`, GitHub API or QA journey. It models merge preparation with the handoff-delta validator, not the ship gate in `lib/dispatch/ship.py`. Byte equality holds for one harness's brief. Briefs for different harnesses differ outside the packet-derived lines.

## Replay

```sh
env -u ORCH_DB python -m pytest -q tests/test_context_replay.py
```
