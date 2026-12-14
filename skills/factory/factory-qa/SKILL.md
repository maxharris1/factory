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

Visual targets are advisory; `pass_test` stays binding. Ingest stores an unbacked `compared` as `unavailable`.
