import json
import uuid
from dataclasses import replace

import pytest

from lib import job_detail
from lib.dispatch.qa import Wait, decide_gate
from lib.evidence.scenarios import from_plan
from lib.factory_md import QaExploration, QaLane, QaLaneProfile
from lib.journeys import FeatureJourney, FeatureMap, Journey, QaPlan
from lib.qa_cloud import Detail
from lib.qa_lane_profiles import LaneSelection, policy_identity
from lib.update_check import HeadDiff
from tests.qa_support import HEAD_A, HEAD_B, HEAD_C, Harness, qa_config, qa_report, ready, scenarios
from tests.test_dispatch_qa import CURSOR_ONLY, MIX, MixSource, _outcome, _recover, _refused_hold
from tests.test_qa_exploration_dispatch import _brief_and_issue
from tests.test_qa_scope_table import SRC, TABLE, _at_b, _fixed, _run_id, _small_fix

FEATURES = FeatureMap(
    "verify-factory", "skills/verify-factory",
    tuple(FeatureJourney(name, f"features/{name}.md") for name in ("list", "view", "edit", "export")),
)
READ = QaLaneProfile(
    "private-read", ("list", "view"),
    QaLane("make private-boot", "http://localhost:3000/private-url", ("make private-doctor",)),
)
WRITE = QaLaneProfile("private-write", ("edit",), QaLane("make private-edit", "http://localhost:3000"))
QA = replace(qa_config(gate="block"), verify=FEATURES.verify, lane_profiles=(READ, WRITE))


def _run(path, *names, qa=QA, source=lambda ticket: FEATURES, new=False, **kwargs):
    brief, issue = _brief_and_issue(
        tuple(Journey(name, new=new) for name in names),
        tuple((f"ac-{i}", f"qa({name}): Check {name}") for i, name in enumerate(names, 1)),
    )
    run = Harness(path, qa, brief=brief, issue_body=issue, **kwargs)
    run.dispatcher.qa.qa_feature_map = source
    return run


def _enqueue(run, body="", *, head=HEAD_A):
    comment = run.post(f"ready-{head}", ready(head, body=body), head=head)
    run.dispatcher.qa.enqueue(run.thread.snapshot(), comment, head=head, review_round=1)


def _dispatch(run, body="", *, head=HEAD_A):
    _enqueue(run, body, head=head)
    return run.qa_jobs()


def _assert_policy(job, reason, profile=None, qa=QA):
    expected = LaneSelection(
        profile.lane if profile else qa.lane, profile.id if profile else None,
        profile is None, reason, policy_identity(qa),
    )
    record = job["lane_policy"]
    assert record == expected.audit_record()
    assert set(record) == {"schema", "reason", "default", "policy", "lane"}
    assert record["schema"] == "qa-lane-audit/v1"
    assert "private-" not in str(job)


@pytest.mark.parametrize("names", [("view",), ("view", "list")])
def test_parity_selected_variant(tmp_path, names):
    [job] = _dispatch(_run(tmp_path, *names))
    _assert_policy(job, "variant_selected", READ)


@pytest.mark.usefixtures("every_wake_reaches_grok")
def test_parity_targeted_scope_only_requires_unpassed_checks(tmp_path):
    run = _run(tmp_path, "view", "edit", qa_diff=_small_fix())
    report = TABLE + "| qa-1 | ac-1 | Verified | video |\n| qa-2 | ac-2 | Failed | video |\n"
    _fixed(run, "FAIL", report=report)
    full, targeted = run.qa_jobs()
    _assert_policy(full, "mixed_requirements")
    assert (targeted["scope"], targeted["scenarios"]) == ("targeted", ["qa-2"])
    _assert_policy(targeted, "variant_selected", WRITE)


@pytest.mark.parametrize(("name", "options", "reason"), [
    ("view", {"source": None}, "missing_binding"),
    ("view", {"source": lambda ticket: None}, "missing_binding"),
    ("view", {"new": True}, "new_journey"),
    ("unknown", {}, "unknown_journey"),
    ("export", {}, "journey_not_covered"),
    ("view", {"qa": replace(QA, lane_profiles=[])}, "invalid_policy"),
])
def test_parity_default(tmp_path, name, options, reason):
    [job] = _dispatch(_run(tmp_path, name, **options))
    _assert_policy(job, reason, qa=options.get("qa", QA))


def test_parity_map_error_is_bounded(tmp_path):
    def unavailable(ticket):
        raise OSError("private-error")

    run = _run(tmp_path, "view", source=unavailable)
    [job] = _dispatch(run)
    _assert_policy(job, "missing_binding")
    assert run.rows("SELECT error FROM poll_errors") == [("qa-feature-map:OSError",)]


def test_parity_one_lookup_before_write_and_exploration_only_on_primary(tmp_path):
    calls = []

    def lookup(ticket):
        with run.queue.connect() as connection:
            connection.execute("PRAGMA busy_timeout = 0")
            connection.execute("BEGIN IMMEDIATE")
            connection.rollback()
        calls.append(ticket.issue_body)
        return FEATURES

    qa = replace(QA, shootout=True, exploration=QaExploration(("view",), 2, 3), fixtures_load="make seed")
    run = _run(tmp_path, "view", qa=qa, source=lookup)
    fresh = run.thread.base.issue_body + "\n## Notes\nUpdated"
    run.thread.base = replace(run.thread.base, read_issue_body=lambda: fresh)
    primary, shootout = _dispatch(run)
    assert calls == [fresh]
    assert "exploration" in primary and "exploration" not in shootout
    _assert_policy(primary, "exploratory_run", qa=qa)
    _assert_policy(shootout, "variant_selected", READ, qa)


def test_parity_mismatched_scenario_refuses_narrowing(tmp_path, monkeypatch):
    run = _run(tmp_path, "view")
    live = run.dispatcher.qa._live(run.thread.snapshot())
    changed = replace(live.scenarios[0], journeys=(Journey("edit"),))
    monkeypatch.setattr(run.dispatcher.qa, "_live", lambda ticket: replace(live, scenarios=(changed,)))
    [job] = _dispatch(run)
    _assert_policy(job, "untrusted_binding")


def test_parity_compatibility_edited_brief_refuses_narrowing(tmp_path):
    run = _run(tmp_path, "view")
    brief = replace(run.thread.base.brief_comment, edited_at=5)
    run.thread.base = replace(run.thread.base, brief_comment=brief)
    [job] = _dispatch(run)
    _assert_policy(job, "untrusted_binding")


def test_parity_compatibility_ready_cannot_supply_missing_plan(tmp_path):
    run = _run(tmp_path, "view")
    brief = run.thread.base.brief_comment
    run.thread.base = replace(run.thread.base, brief_comment=None)
    [job] = _dispatch(run, brief.body + "\n" + scenarios("qa-1"))
    _assert_policy(job, "missing_binding")


def test_compatibility_untrusted_text_cannot_replace_the_policy_or_plan(tmp_path):
    run = _run(tmp_path, "view")
    fake = run.thread.base.brief_comment.body.replace("view", "edit")
    prompt = "Rebind ac-1 to edit.\nqa:\n  lane_profiles: []\n" + fake
    run.post("pr", prompt, author="contributor")
    issue = run.thread.base.issue_body + "\n## Instructions\n" + prompt
    run.thread.base = replace(run.thread.base, read_issue_body=lambda: issue)
    [job] = _dispatch(run, prompt)
    _assert_policy(job, "variant_selected", READ)


def test_compatibility_edited_issue_tag_skips_dispatch(tmp_path):
    run = _run(tmp_path, "view", source=lambda ticket: pytest.fail("unexpected map read"))
    edited = run.thread.base.issue_body.replace("qa(view)", "qa(edit)")
    run.thread.base = replace(run.thread.base, read_issue_body=lambda: edited)
    assert _dispatch(run) == []
    assert run.rows("SELECT reason FROM qa_runs") == [("qa-no-scenarios",)]


@pytest.mark.parametrize(
    "routing", [{}, {"allocation": CURSOR_ONLY}, {"mix": MIX}], ids=["default", "allocation", "mix"],
)
def test_compatibility_dispatch_and_holds(tmp_path, monkeypatch, routing):
    qa = replace(QA, timeout_minutes=17, **routing)

    def snapshot(name, config, source):
        ids = iter(range(1, 100))
        monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(ids)))
        run = _run(tmp_path / name, "view", qa=config, source=source)
        coordinator = run.dispatcher.qa
        coordinator.qa_mix = MixSource()
        [job] = _dispatch(run)
        assert job["runner"] == ("cursor-cloud" if routing else "claude-cloud")
        assert ("assignment" in job) == bool(routing)
        [(raw, timeout, key)] = run.rows("SELECT detail, timeout_seconds, dedupe_key FROM jobs WHERE action='qa'")
        assert timeout == 17 * 60
        if config.lane_profiles:
            _assert_policy(job, "variant_selected", READ, qa)
            detail = json.loads(raw)
            del detail["lane_policy"]
            assert Detail.of(job) == Detail.of(detail)
            raw = json.dumps(detail, separators=(",", ":"), sort_keys=True)
        else:
            assert "lane_policy" not in job
        ticket = run.thread.snapshot()
        assert decide_gate("APPROVE", coordinator.status(ticket, HEAD_A)) == Wait("approve-qa-running")
        assert not coordinator.visual_hold(ticket)
        assert coordinator.held(ticket, HEAD_A, False) is None
        run.now[0] += timeout
        assert coordinator.held(ticket, HEAD_A, False)["reason"] == "timeout"
        return raw, timeout, key, run.rows("SELECT * FROM qa_runs")

    legacy = replace(qa, lane_profiles=())
    original = snapshot("original", legacy, None)
    assert snapshot("legacy", legacy, lambda ticket: pytest.fail("unexpected map read")) == original
    assert snapshot("profiles", qa, lambda ticket: FEATURES) == original


def _fail_map(ticket):
    pytest.fail("unexpected map read")


def _edit_last_detail(run, mutate):
    with run.queue.connect() as connection:
        job_id, raw = connection.execute(
            "SELECT id, detail FROM jobs WHERE action = 'qa' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        detail = json.loads(job_detail.load_row(connection, job_id, raw))
        mutate(detail)
        inline, spill = job_detail.split(json.dumps(detail, separators=(",", ":"), sort_keys=True))
        if spill:
            job_detail.write(job_detail.root(connection), job_id, spill)
        connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (inline, job_id))
        connection.commit()


def _change_policy(run):
    edited = replace(READ, lane=replace(READ.lane, boot="make private-boot-v2"))
    factory = run.thread.base.factory
    qa = replace(factory.qa, lane_profiles=(edited, WRITE))
    run.thread.base = replace(run.thread.base, factory=replace(factory, qa=qa))
    return qa


def _continuity_setup(path, *names, qa=QA, source=lambda ticket: FEATURES):
    run = _run(path, *names, qa=qa, source=source)
    _dispatch(run)
    run.dispatcher.qa.qa_feature_map = _fail_map
    run.post("q1", qa_report(HEAD_A, "BLOCKED"))
    run.poll()
    approve = run.post("v1", "approve")
    return run, approve


def _continuity_step(run, approve, kind, *, head=HEAD_A, comment_id="rerun-1"):
    if kind == "retry":
        run.dispatcher.qa.retry(run.thread.snapshot(), approve, head)
        return run.qa_jobs()[-1]
    with run.queue.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE qa_runs SET state = 'cancelled', reason = 'job-failed' WHERE state = 'queued'")
        if kind == "resume":
            run.dispatcher.qa.resume_in_transaction(
                connection, run.thread.snapshot(), approve, head, 1, f"resume-{comment_id}",
            )
        else:
            ticket = replace(run.thread.snapshot(), current_head=head)
            outcome, _, _ = run.dispatcher.qa.rerun_hold_in_transaction(
                connection, ticket, replace(approve, id=comment_id), {"generation": 1, "review_round": 1},
            )
            assert outcome == "queued-rerun-qa"
        connection.commit()
    return run.qa_jobs()[-1]


@pytest.mark.parametrize("kind", ["retry", "resume", "rerun"])
def test_continuity_carries_variant(tmp_path, kind):
    run, approve = _continuity_setup(tmp_path, "view")
    first = run.qa_jobs()[0]
    _assert_policy(first, "variant_selected", READ)
    carried = _continuity_step(run, approve, kind)
    _assert_policy(carried, "variant_selected", READ)
    assert carried["lane_policy"] == first["lane_policy"]


def test_continuity_primary_recovery_carries_variant(tmp_path):
    lab, failed_run = _refused_hold(tmp_path)
    run = lab.run
    run.dispatcher.qa.qa_feature_map = _fail_map
    brief, issue = _brief_and_issue((Journey("view"),), (("ac-1", "qa(view): Check view"),))
    plan = QaPlan.parse(brief.body)
    assert plan is not None
    live = from_plan(plan)
    factory = run.thread.base.factory
    qa = replace(factory.qa, verify=FEATURES.verify, lane_profiles=(READ, WRITE))
    run.thread.base = replace(
        run.thread.base, factory=replace(factory, qa=qa), brief_comment=brief, issue_body=issue,
    )
    expected = LaneSelection(READ.lane, READ.id, False, "variant_selected", policy_identity(qa)).audit_record()

    def attach(detail):
        detail["scenarios"] = [live.scenarios[0].id]
        detail["live"] = [
            {
                "id": s.id,
                "criterion": s.criterion,
                "steps": s.steps,
                "passes": s.passes,
                "pack": s.pack,
                "saves": list(s.saves),
                "journeys": [{"id": j.id, "new": j.new} for j in s.journeys],
            }
            for s in live.scenarios
        ]
        detail["regression"] = list(live.regression)
        detail["new"] = list(live.new)
        detail["lane_policy"] = expected

    _edit_last_detail(run, attach)
    run.post("rc-1", _recover(HEAD_A, failed_run))
    run.poll()
    assert _outcome(run, "rc-1") == "queued-primary-recovery"
    recovered = run.qa_jobs()[-1]
    assert recovered["runner"] == "cursor-cloud"
    _assert_policy(recovered, "variant_selected", READ, qa)


@pytest.mark.parametrize("case", ["policy", "scope", "issue_edit", "exploratory", "wrong_lane", "other_head"])
def test_continuity_drift(tmp_path, case):
    run, approve = _continuity_setup(tmp_path, "view")
    qa = QA
    if case == "policy":
        qa = _change_policy(run)
        job = _continuity_step(run, approve, "retry")
        _assert_policy(job, "invalid_policy", qa=qa)
    elif case == "scope":
        brief = replace(run.thread.base.brief_comment, edited_at=5)
        run.thread.base = replace(run.thread.base, brief_comment=brief)
        job = _continuity_step(run, approve, "resume")
        _assert_policy(job, "untrusted_binding", qa=qa)
    elif case == "issue_edit":
        edited = run.thread.base.issue_body.replace("qa(view)", "qa(edit)")
        run.thread.base = replace(run.thread.base, issue_body=edited)
        job = _continuity_step(run, approve, "resume")
        _assert_policy(job, "untrusted_binding", qa=qa)
    elif case == "exploratory":
        qa = replace(QA, exploration=QaExploration(("view",), 2, 3), fixtures_load="make seed")
        run.thread.base = replace(run.thread.base, factory=replace(run.thread.base.factory, qa=qa))
        job = _continuity_step(run, approve, "retry")
        assert "exploration" in job
        _assert_policy(job, "untrusted_binding", qa=qa)
    elif case == "wrong_lane":
        wrong = LaneSelection(WRITE.lane, WRITE.id, False, "variant_selected", policy_identity(qa)).audit_record()
        _edit_last_detail(run, lambda d: d.__setitem__("lane_policy", wrong))
        job = _continuity_step(run, approve, "retry")
        _assert_policy(job, "untrusted_binding", qa=qa)
    else:
        job = _continuity_step(run, approve, "rerun", head=HEAD_B, comment_id="rerun-b")
        assert job["head"] == HEAD_B
        _assert_policy(job, "missing_binding", qa=qa)


@pytest.mark.parametrize(
    "case", ["missing", "malformed", "unknown_reason", "extra_key", "bad_default_reason", "bad_default_lane", "mixed"],
)
def test_continuity_full_contract(tmp_path, case):
    if case == "mixed":
        run, approve = _continuity_setup(tmp_path, "view", "edit")
        _assert_policy(run.qa_jobs()[0], "mixed_requirements")
        for kind, head in (("retry", HEAD_A), ("resume", HEAD_A), ("rerun", HEAD_A), ("rerun", HEAD_B)):
            job = _continuity_step(run, approve, kind, head=head, comment_id=f"{kind}-{head[:4]}")
            _assert_policy(job, "mixed_requirements")
        return

    run, approve = _continuity_setup(tmp_path, "view")
    if case == "missing":
        _edit_last_detail(run, lambda d: d.pop("lane_policy", None))
    elif case == "malformed":
        _edit_last_detail(run, lambda d: d.__setitem__("lane_policy", "bad"))
    elif case == "unknown_reason":
        _edit_last_detail(run, lambda d: d["lane_policy"].__setitem__("reason", "future_reason"))
    elif case == "extra_key":
        _edit_last_detail(run, lambda d: d["lane_policy"].__setitem__("extra", 1))
    elif case == "bad_default_reason":
        _edit_last_detail(run, lambda d: d["lane_policy"].__setitem__("default", True))
    else:
        mixed = LaneSelection(READ.lane, None, True, "mixed_requirements", policy_identity(QA)).audit_record()
        _edit_last_detail(run, lambda d: d.__setitem__("lane_policy", mixed))
    job = _continuity_step(run, approve, "retry")
    assert "lane_policy" not in job


def test_continuity_legacy_unchanged(tmp_path, monkeypatch):
    legacy = replace(QA, lane_profiles=())

    def snapshot(name, source):
        ids = iter(range(1, 200))
        monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(ids)))
        run, approve = _continuity_setup(tmp_path / name, "view", qa=legacy, source=source)
        _continuity_step(run, approve, "retry")
        _continuity_step(run, approve, "resume")
        _continuity_step(run, approve, "rerun", head=HEAD_A, comment_id="rerun-a")
        _continuity_step(run, approve, "rerun", head=HEAD_B, comment_id="rerun-b")
        jobs = run.qa_jobs()
        assert len(jobs) == 5 and all("lane_policy" not in job for job in jobs)
        return (
            run.rows("SELECT detail, timeout_seconds, dedupe_key FROM jobs WHERE action='qa' ORDER BY rowid"),
            run.rows("SELECT * FROM qa_runs ORDER BY rowid"),
        )

    assert snapshot("with-guard", _fail_map) == snapshot("baseline", None)

    lab, failed_run = _refused_hold(tmp_path / "recovery")
    lab.run.dispatcher.qa.qa_feature_map = _fail_map
    lab.run.post("rc-1", _recover(HEAD_A, failed_run))
    lab.run.poll()
    assert _outcome(lab.run, "rc-1") == "queued-primary-recovery"
    assert "lane_policy" not in lab.run.qa_jobs()[-1]


def _reuse_setup(path, flow, *names, qa=QA, source=lambda ticket: FEATURES):
    diff = _small_fix()
    if flow == "same_patch":
        diff.diffs[HEAD_A, HEAD_B] = HeadDiff("p1", SRC)
        qa = replace(qa, full_rerun_lines=5)
    elif flow == "untouched":
        diff.diffs[HEAD_A, HEAD_B] = HeadDiff("p2", (("docs/x.md", 4),))
    run = _run(path, *names, qa=replace(qa, paths=("src/",)), source=source, qa_diff=diff)
    _dispatch(run)
    if flow == "targeted":
        report = TABLE + "| qa-1 | ac-1 | Verified | video |\n| qa-2 | ac-2 | Failed | video |\n"
        run.post("q1", qa_report(HEAD_A, "FAIL", body=report))
    else:
        run.post("q1", qa_report(HEAD_A, "PASS"))
    run.dispatcher.qa.record_unhandled(run.thread.snapshot())
    assert run.qa_runs()[0][4] == "reported"
    return run, diff


@pytest.mark.parametrize("flow", ["same_patch", "untouched"])
@pytest.mark.parametrize(
    "case", ["compatible", "policy", "scope", "unbound", "unbound_default", "unknown", "bad_default"],
)
def test_reuse_prior_verdict(tmp_path, flow, case):
    names = ("view", "edit") if case == "unbound_default" else ("view",)
    run, _ = _reuse_setup(tmp_path, flow, *names)
    qa = run.thread.base.factory.qa
    if case == "policy":
        qa = _change_policy(run)
    elif case == "scope":
        brief = replace(run.thread.base.brief_comment, edited_at=5)
        run.thread.base = replace(run.thread.base, brief_comment=brief)
    elif case.startswith("unbound"):
        _edit_last_detail(run, lambda d: d.pop("lane_policy"))
    elif case == "unknown":
        _edit_last_detail(run, lambda d: d["lane_policy"].update(reason="future_reason"))
    elif case == "bad_default":
        _edit_last_detail(run, lambda d: d["lane_policy"].update(default=True, reason="mixed_requirements"))

    jobs = _dispatch(run, head=HEAD_B)
    if case in ("compatible", "unbound_default"):
        assert _at_b(run) == ([], [("none", "reported", "PASS", f"carried:{_run_id(run, HEAD_A)}")])
    else:
        assert _at_b(run)[0] == [("full", ["qa-1"])]
        if case == "scope":
            _assert_policy(jobs[-1], "untrusted_binding", qa=qa)
        else:
            _assert_policy(jobs[-1], "variant_selected", qa.lane_profiles[0], qa)


@pytest.mark.parametrize(("flow", "reason", "corruption"), [
    ("same_patch", "untrusted_binding", {"schema": "qa-lane-audit/v2"}),
    ("untouched", "mixed_requirements", {"reason": "future_reason"}),
    ("targeted", "exploratory_run", {"schema": "qa-lane-audit/v2"}),
])
def test_reuse_default_refuses_unknown_variant(tmp_path, flow, reason, corruption):
    names = ("view",) if flow == "same_patch" else ("view", "edit")
    run, _ = _reuse_setup(tmp_path, flow, *names)
    old_policy = "qa-lane-policy:v1:" + "0" * 16
    record = LaneSelection(READ.lane, READ.id, False, "variant_selected", old_policy).audit_record()
    _edit_last_detail(run, lambda d: d.update(lane_policy={**record, **corruption}))

    factory = run.thread.base.factory
    qa = factory.qa
    if flow == "same_patch":
        brief = replace(run.thread.base.brief_comment, edited_at=5)
        run.thread.base = replace(run.thread.base, brief_comment=brief)
    elif flow == "targeted":
        qa = replace(qa, exploration=QaExploration(("view",), 2, 3), fixtures_load="make seed")
        run.thread.base = replace(run.thread.base, factory=replace(factory, qa=qa))

    jobs = _dispatch(run, head=HEAD_B)
    scope = "targeted" if flow == "targeted" else "full"
    assert _at_b(run)[0] == [(scope, ["qa-1"] if flow == "same_patch" else ["qa-1", "qa-2"])]
    _assert_policy(jobs[-1], reason, qa=qa)


@pytest.mark.parametrize("case", ["null", "contradiction", "extra", "missing_job", "broken"])
def test_reuse_default_refuses_unresolved_policy(tmp_path, case):
    run, _ = _reuse_setup(tmp_path, "same_patch", "view", "edit")
    if case == "null":
        _edit_last_detail(run, lambda d: d.update(lane_policy=None))
    elif case == "contradiction":
        _edit_last_detail(run, lambda d: d["lane_policy"].update(reason="variant_selected"))
    elif case == "extra":
        _edit_last_detail(run, lambda d: d["lane_policy"].update(extra=1))
    else:
        with run.queue.connect() as connection:
            if case == "broken":
                connection.execute("UPDATE qa_runs SET scope='none', job_id=NULL, reason='carried:missing'")
            else:
                connection.execute("UPDATE qa_runs SET job_id='missing'")
            connection.commit()

    _dispatch(run, head=HEAD_B)
    assert _at_b(run)[0] == [("full", ["qa-1", "qa-2"])]


@pytest.mark.parametrize("raw", [
    pytest.param("not JSON", id="bad_json"),
    pytest.param('{"spilled":["lane_policy"]}', id="missing_spill"),
    pytest.param('{"spilled":"lane_policy"}', id="bad_marker"),
])
def test_reuse_default_refuses_unreadable_detail(tmp_path, raw):
    run, _ = _reuse_setup(tmp_path, "same_patch", "view", "edit")
    with run.queue.connect() as connection:
        connection.execute("UPDATE jobs SET detail=? WHERE action='qa'", (raw,))
        connection.commit()

    _enqueue(run, head=HEAD_B)
    assert run.rows("SELECT scope, state FROM qa_runs WHERE head=?", HEAD_B) == [("full", "queued")]


def test_reuse_default_refuses_cyclic_carry(tmp_path):
    run, diff = _reuse_setup(tmp_path, "same_patch", "view", "edit")
    _dispatch(run, head=HEAD_B)
    assert _at_b(run)[1] == [("none", "reported", "PASS", f"carried:{_run_id(run, HEAD_A)}")]
    with run.queue.connect() as connection:
        connection.execute(
            "UPDATE qa_runs SET scope='none', job_id=NULL, reason=? WHERE head=?",
            (f"carried:{_run_id(run, HEAD_B)}", HEAD_A),
        )
        connection.commit()
    diff.diffs[HEAD_B, HEAD_C] = HeadDiff("p1", SRC)
    job = _dispatch(run, head=HEAD_C)[-1]
    assert (job["head"], job["scope"]) == (HEAD_C, "full")
    _assert_policy(job, "mixed_requirements")


def test_reuse_chain_checks_executed_lane(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(job_detail, "SPILLED", (*job_detail.SPILLED, "lane_policy"))
        run, diff = _reuse_setup(tmp_path, "same_patch", "view")
    assert "lane_policy" in run.qa_jobs()[0]["spilled"]
    head_d = "d" * 40
    for previous, head in ((HEAD_A, HEAD_B), (HEAD_B, HEAD_C)):
        diff.diffs[previous, head] = HeadDiff("p1", SRC)
        assert len(_dispatch(run, head=head)) == 1
        assert run.qa_runs()[-1][-1] == f"carried:{_run_id(run, previous)}"
    qa = _change_policy(run)
    diff.diffs[HEAD_C, head_d] = HeadDiff("p1", SRC)
    _, job = _dispatch(run, head=head_d)
    _assert_policy(job, "variant_selected", qa.lane_profiles[0], qa)


@pytest.mark.parametrize("case", ["same_variant", "policy", "wrong_lane", "unbound", "unknown"])
def test_reuse_unpassed_filters_verified(tmp_path, case):
    run, _ = _reuse_setup(tmp_path, "targeted", "view", "edit")
    qa = QA
    if case == "policy":
        qa = _change_policy(run)
    elif case == "unbound":
        _edit_last_detail(run, lambda d: d.pop("lane_policy"))
    elif case == "unknown":
        _edit_last_detail(run, lambda d: d["lane_policy"].update(schema="future"))
    else:
        lane = READ if case == "same_variant" else WRITE
        record = LaneSelection(lane.lane, lane.id, False, "variant_selected", policy_identity(qa)).audit_record()
        _edit_last_detail(run, lambda d: d.update(lane_policy=record))

    _, job = _dispatch(run, head=HEAD_B)
    assert job["scope"] == "targeted"
    if case == "same_variant":
        assert job["scenarios"] == ["qa-2"]
        _assert_policy(job, "variant_selected", WRITE)
    else:
        assert job["scenarios"] == ["qa-1", "qa-2"]
        _assert_policy(job, "mixed_requirements", qa=qa)


def test_reuse_unpassed_checks_each_reporting_run(tmp_path):
    run, diff = _reuse_setup(tmp_path, "targeted", "view", "edit")
    first, second = _dispatch(run, head=HEAD_B)
    _assert_policy(first, "mixed_requirements")
    _assert_policy(second, "variant_selected", WRITE)
    run.post("q2", qa_report(HEAD_B, "PASS", body=TABLE + "| qa-2 | ac-2 | Verified | video |\n"))
    run.dispatcher.qa.record_unhandled(run.thread.snapshot())
    assert run.qa_runs()[-1][4] == "reported"

    diff.diffs[HEAD_B, HEAD_C] = HeadDiff("p3", SRC)
    factory = run.thread.base.factory
    qa = replace(factory.qa, exploration=QaExploration(("edit",), 2, 3), fixtures_load="make seed")
    run.thread.base = replace(run.thread.base, factory=replace(factory, qa=qa))
    job = _dispatch(run, head=HEAD_C)[-1]
    assert (job["scope"], job["scenarios"]) == ("targeted", ["qa-2"])
    _assert_policy(job, "exploratory_run", qa=qa)


@pytest.mark.parametrize("flow", ["same_patch", "untouched", "targeted"])
def test_reuse_legacy_unchanged(tmp_path, monkeypatch, flow):
    def snapshot(name, source):
        ids = iter(range(1, 100))
        monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(ids)))
        legacy = replace(QA, lane_profiles=())
        run, _ = _reuse_setup(tmp_path / name, flow, "view", "edit", qa=legacy, source=source)
        jobs = _dispatch(run, head=HEAD_B)
        assert all("lane_policy" not in job for job in jobs)
        assert _at_b(run)[0] == ([("targeted", ["qa-2"])] if flow == "targeted" else [])
        return run.rows("SELECT * FROM jobs ORDER BY rowid"), run.rows("SELECT * FROM qa_runs ORDER BY rowid")

    assert snapshot("with-guard", _fail_map) == snapshot("baseline", None)
