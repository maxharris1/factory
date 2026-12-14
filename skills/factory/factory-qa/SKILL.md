---
name: factory-qa
description: Pointer to the factory QA lane brief renderer (`lib/brief/qa.py`) and rendered lane snapshots (`tests/snapshots/qa/`). QA lanes receive the rendered brief directly and never install this skill.
---

# Factory QA

QA lanes run in isolated cloud/Docker environments with no installed skills. `lib/brief/qa.py` renders the complete standalone lane brief (boot, health check, driving, evidence, result schema, and upload hand-over) from `LaneFacts` and `factory.md` `qa` settings.

Source of truth:
- Brief generator & schemas: `lib/brief/qa.py`
- Rendered lane snapshots (`head`, `regression`, `base-check`): `tests/snapshots/qa/`
- Receipt & result validation: `lib/qa_audit.py`, `lib/qa_cloud.py`

Visual targets are advisory. A scenario's `pass_test` stays the only binding claim, including any spatial claim in it, and `directional` drift is reported in `observed` only. Result ingest (`visual_claims` in `lib/qa_cloud.py`) stores a scenario's `visual.comparison` as `compared` only when its target was delivered and its `after-screenshot.png` is in `artifacts`; any other claim is stored as `unavailable`.
