import hashlib
import json
from dataclasses import replace

import pytest

from lib import eval_prompt_cost, exposure, job_detail
from lib.checkout_sha import STARTED_SHA
from lib.dispatch.helpers import _retry_detail
from lib.pstack_pin import ROOT
from lib.queue import ensure_ticket_state_table
from tests.test_brief import detail
from tests.test_compact_handoffs import _valid_role_context
from tests.test_waiter import FakeSpawn, enqueue, make_queue
from tests.test_waiter_remote import make_waiter, remote_machines


@pytest.mark.parametrize("action", ["build", "fix", "review"])
@pytest.mark.parametrize("remote", [False, True], ids=["local", "remote"])
@pytest.mark.parametrize(("with_context", "flags", "expected"), [
    pytest.param(True, {}, "compact", id="valid"),
    pytest.param(True, {"legacy_handoff": True}, "legacy", id="fallback"),
    pytest.param(False, {"role_context": {"version": 999}}, "legacy", id="malformed"),
    pytest.param(False, {}, "legacy", id="absent"),
    pytest.param(True, {"legacy_handoff": 1}, "compact", id="truthy"),
])
def test_handoff_format_matches_rendered_instructions(tmp_path, action, remote, with_context, flags, expected):
    spawn = FakeSpawn()
    machines = remote_machines(tmp_path, pc=remote, box_enabled=not remote)
    waiter, queue, _ = make_waiter(tmp_path, machines, spawn)
    context = {"role_context": _valid_role_context(action)} if with_context else {}
    request = detail(action=action, round="2/3", **context, **flags)
    job_id = enqueue(queue, action, action=action, detail=request)
    assert waiter.step() == job_id
    spawn.end_runners()
    rendered = spawn.stdin[0]
    guidance = b"Compact follow-up verdict:" if action == "review" else b"Follow-up handoff format:"
    assert (guidance in rendered) == (expected == "compact")
    with queue.connect() as db:
        stored = job_detail.prompt_inputs(db, job_id)
    assert stored["handoff_format"] == expected
    assert stored["handoff_format_version"] == 1
    assert stored["placement"] == ("remote" if remote else "local")
    assert stored["role"] == action
    assert stored["brief_sha256"] == hashlib.sha256(rendered).hexdigest()


@pytest.mark.parametrize("fields", [{"round": "1/3"}, {"round": "2/3", "source": "qa-evidence"}])
def test_review_without_followup_guidance_is_legacy(tmp_path, fields):
    spawn = FakeSpawn()
    waiter, queue, _ = make_waiter(tmp_path, remote_machines(tmp_path, pc=False), spawn)
    request = detail(action="review", role_context=_valid_role_context("review"), **fields)
    job_id = enqueue(queue, "review", action="review", detail=request)
    assert waiter.step() == job_id
    assert b"Compact follow-up verdict:" not in spawn.stdin[0]
    with queue.connect() as db:
        assert eval_prompt_cost.read_prompt_cost(db, job_id)["handoff_format"] == "legacy"


@pytest.mark.parametrize("action", ["plan", "update-from-main"])
def test_other_roles_are_distinct_from_unknown_exposure(tmp_path, action):
    waiter, queue, _ = make_waiter(tmp_path, remote_machines(tmp_path, pc=False), FakeSpawn())
    job_id = enqueue(queue, action, action=action)
    with queue.connect() as db:
        assert eval_prompt_cost.read_prompt_cost(db, job_id) is None
    assert waiter.step() == job_id
    with queue.connect() as db:
        assert eval_prompt_cost.read_prompt_cost(db, job_id)["handoff_format"] == "not_applicable"


def test_same_job_local_and_remote_measures_stdin_and_joins_one_provider_row(tmp_path):
    spawn = FakeSpawn()
    waiter, queue, _ = make_waiter(tmp_path, remote_machines(tmp_path, pc=False), spawn)
    sentence = "A café receipt for €5."
    job_id = enqueue(queue, "build", detail=detail(brief_text=f"{sentence}\n{sentence}"))
    with queue.connect() as db:
        db.execute("CREATE TABLE job_telemetry(job_id TEXT PRIMARY KEY, tokens_in, tokens_out, tokens_unknown)")
    for placement in ("local", "remote"):
        assert waiter.step() == job_id
        spawn.end_runners()
        rendered = spawn.stdin[-1]
        assert (b"ORCH-HANDOFF: <comment-id>" in rendered) == (placement == "remote")
        assert sentence.encode() in rendered
        with queue.connect() as db:
            stored = json.loads(db.execute("SELECT detail FROM jobs").fetchone()[0])["prompt_cost"]
            assert "provider" not in stored
            assert "tokens_in" not in json.dumps(stored)
            assert stored["job_id"] == job_id
            assert stored["role"] == "build"
            assert stored["harness"] == "claude"
            assert stored["placement"] == placement
            assert stored["factory_revision"] == STARTED_SHA
            assert stored["brief_template_hash"] == exposure.brief_template_hash(ROOT) != "unknown"
            assert stored["skills_lock_sha"] == exposure.skills_lock_sha(ROOT) != "unknown"
            assert stored["brief_sha256"] == hashlib.sha256(rendered).hexdigest()
            assert stored["rendered"]["total_bytes"] == sum(stored["section_bytes"].values()) == len(rendered)
            assert stored["section_bytes"]["ticket"] > 0
            assert stored["section_redundant_bytes"]["ticket"] >= len(sentence.encode())
            assert stored["estimated_tokens"] == (len(rendered) + 3) // 4
            assert stored["estimate_method"] == "ceil(utf8_bytes/4)"
            assert eval_prompt_cost.read_prompt_cost(db, job_id)["provider"] is None
        if placement == "local":
            queue.release(job_id, owner="claude")
            waiter, queue, _ = make_waiter(tmp_path, remote_machines(tmp_path, box_enabled=False), spawn)

    with queue.connect() as db:
        db.execute("INSERT INTO job_telemetry VALUES (?, 104, 0, 0)", (job_id,))
        assert eval_prompt_cost.read_prompt_cost(db, job_id) == {
            **stored, "provider": {"tokens_in": 104, "tokens_cached": None, "tokens_out": 0},
        }
        assert db.execute("SELECT count(*) FROM job_telemetry").fetchone()[0] == 1


def test_archived_review_uses_only_numeric_counters(tmp_path, monkeypatch):
    waiter, queue, _ = make_waiter(tmp_path, remote_machines(tmp_path, pc=False), FakeSpawn())
    job_id = enqueue(queue, "review", action="review")
    assert waiter.step() == job_id
    queue.finish(job_id, owner="claude", handoff_comment_id="123")
    monkeypatch.setattr(job_detail, "INLINE_LIMIT", 100)
    with queue.connect() as db:
        ensure_ticket_state_table(db)
        db.execute("INSERT INTO ticket_state(repo, ticket_id, workflow_state) VALUES ('owner/repo', '42', 'merged')")
        db.execute("CREATE TABLE job_telemetry(job_id TEXT PRIMARY KEY, tokens_in, tokens_cached, "
                   "tokens_out, tokens_unknown)")
        db.execute("INSERT INTO job_telemetry VALUES (?, 104, 'private-value', 5, 0)", (job_id,))
        db.commit()
        assert job_detail.spill_cold(db) == 1
        report = eval_prompt_cost.read_prompt_cost(db, job_id)
        assert report["role"] == "review"
        assert report["handoff_format"] == "legacy"
        assert report["provider"] == {"tokens_in": 104, "tokens_cached": None, "tokens_out": 5}
        db.execute("UPDATE job_telemetry SET tokens_unknown = 1")
        assert eval_prompt_cost.read_prompt_cost(db, job_id)["provider"] is None


def test_retry_drops_previous_inputs_and_keeps_private_text_out_of_metrics(tmp_path):
    spawn = FakeSpawn()
    waiter, queue, _ = make_waiter(tmp_path, remote_machines(tmp_path, pc=False), spawn)
    private = "Private transcript\nhttps://example.org/upload?X-Amz-Signature=signed-value\nSECRET=hidden-value"
    private += "\n## Handoff delta\nFollow-up handoff format: private comment"
    first = enqueue(queue, "first", detail=detail(brief_text=private, role_context=_valid_role_context("build")))
    assert waiter.step() == first
    assert private in spawn.stdin[0].decode()
    failed = queue.finish(first, owner="claude", handoff_comment_id=None)
    waiter.pool.release(first, owner="claude")
    retry_detail = json.loads(_retry_detail(failed))
    retry_detail["legacy_handoff"] = True
    request = replace(failed.request, attempt=2, generation=2, detail=json.dumps(retry_detail))
    retry, inserted = queue.enqueue_retry(first, request, dedupe_key="second")
    assert inserted and "prompt_cost" not in json.loads(retry.request.detail)
    assert waiter.step() == retry.id
    assert private in spawn.stdin[1].decode()
    with queue.connect() as db:
        original = eval_prompt_cost.read_prompt_cost(db, first)
        second = eval_prompt_cost.read_prompt_cost(db, retry.id)
    assert original["attempt_id"] != second["attempt_id"]
    assert original["handoff_format"] == "compact"
    assert second["handoff_format"] == "legacy"
    assert second["job_id"] == retry.id
    assert original["provider"] is second["provider"] is None
    metrics = json.dumps([original, second])
    for value in ("Private transcript", "example.org", "signed-value", "hidden-value", "private comment", "github.com"):
        assert value not in metrics


def test_old_prompt_cost_does_not_infer_format_from_job_context(tmp_path):
    _, queue = make_queue(tmp_path)
    job_id = enqueue(queue, "build", detail=detail(role_context=_valid_role_context("build")))
    with queue.connect() as db:
        old = {"job_id": job_id, "role": "build", "estimated_tokens": 50}
        db.execute("UPDATE jobs SET detail = json_set(detail, '$.prompt_cost', json(?))", (json.dumps(old),))
        assert eval_prompt_cost.read_prompt_cost(db, job_id) == {**old, "provider": None}


def test_accounting_preserves_dispatch_arguments_and_brief(tmp_path, monkeypatch):
    spawn = FakeSpawn()
    machines = remote_machines(tmp_path, pc=False)
    waiter, queue, _ = make_waiter(tmp_path, machines, spawn)
    job_id = enqueue(queue, "build", detail=detail(role_context=_valid_role_context("build")))
    with monkeypatch.context() as patch:
        patch.setattr(eval_prompt_cost, "record_prompt_cost", lambda *args, **kwargs: None)
        assert waiter.step() == job_id
    queue.release(job_id, owner="claude")
    waiter, queue, _ = make_waiter(tmp_path, machines, spawn)
    assert waiter.step() == job_id
    assert spawn.calls[1][0] == spawn.calls[0][0]
    assert spawn.stdin[1] == spawn.stdin[0]
    with queue.connect() as db:
        stored = job_detail.prompt_inputs(db, job_id)
        assert stored["brief_sha256"] == hashlib.sha256(spawn.stdin[0]).hexdigest()
        assert stored["brief_template_hash"] == exposure.brief_template_hash(ROOT)


@pytest.mark.parametrize("failure", ["measure", "write"])
def test_optional_collection_failure_still_launches_without_logging_input(tmp_path, monkeypatch, failure):
    spawn = FakeSpawn()
    log = []
    waiter, queue, _ = make_waiter(tmp_path, remote_machines(tmp_path, pc=False), spawn, log=log)
    job_id = enqueue(queue, "build", detail=detail(brief_text="private-input"))
    if failure == "measure":
        def broken(role, brief):
            raise RuntimeError(brief)

        monkeypatch.setattr(eval_prompt_cost, "measure_prompt", broken)
    else:
        with queue.connect() as db:
            db.execute("""
                CREATE TRIGGER refuse_cost BEFORE UPDATE OF detail ON jobs
                WHEN json_extract(NEW.detail, '$.prompt_cost') IS NOT NULL
                BEGIN SELECT RAISE(ABORT, 'private-input'); END
            """)
    assert waiter.step() == job_id
    assert b"private-input" in spawn.stdin[0]
    assert any("prompt cost" in line for line in log)
    assert "private-input" not in "\n".join(log)
    assert "prompt_cost" not in json.loads(queue.outstanding()[0].request.detail)
