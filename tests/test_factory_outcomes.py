import json
import socket
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from lib import cli
from lib import eval_qa_attribution as qa
from lib import eval_quality, eval_recovery, eval_report, handoff_check, intent_snapshot, knowledge_store
from lib import initiative_acceptance as acceptance
from lib import project_readiness as readiness
from lib import role_context as roles
from lib.brief import render_brief
from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt
from lib.experiment_replay import Obligation, Variant, WorkItem, replay
from lib.experiment_score import score
from lib.experiment_spec import AssignmentSubject, assign_experiment, parse_experiment_spec
from lib.feeder.template import parse_intake
from lib.followups import split_dependencies, split_issue, split_parts
from lib.initiative_evidence import Proof
from lib.initiative_requirements import DesignAsset, Initiative, Outcome, ProofMethod, Slice
from lib.knowledge_claims import ClaimResolutionQuery
from lib.knowledge_retrieval import RetrievalRequest, rebuild_index, retrieve
from lib.orch_yml import Project
from lib.project_identity import ProjectIdentityRegistry, project_id
from lib.project_manifest import TrustedSettings, validate_manifest
from lib.project_seed import OnboardingApproval, OnboardingRecord, SourceRevision, onboarding_digest, seed_project
from lib.project_verification_check import VerificationPath, rehearse
from lib.qa_attribution import Attribution
from lib.qa_audit import RunIdentity
from lib.queue import Job, JobRequest
from lib.retry_diagnosis import Attempt, diagnose_retry
from lib.split_coverage import check_coverage, claims_from_child
from tests.test_eval_report import _seed_scorecard_schema
from tests.test_experiment_spec import _valid_mapping
from tests.test_experiments_cli import _write_inputs

NOTES, BOOKS = "acme/notes-ui", "acme/book-vote"
ITEMS = {NOTES: "note", BOOKS: "vote"}
WAIT_HOURS = {NOTES: 1, BOOKS: 3}
BASE, HEAD = "a" * 40, "b" * 40
INTAKE = datetime(2026, 11, 1, tzinfo=UTC)
CUTOFF = "2026-12-01T00:00:00Z"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("delivery replay attempted network access")

    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket.socket, "sendto", blocked)


def _split(repo):
    item = ITEMS[repo]
    url = f"https://github.com/{repo}/issues/1"
    board = DesignAsset("board", f"docs/design/{item}.html", BASE)
    save = "Save one note." if repo == NOTES else "Cast one vote."
    progress = f"Show one progress segment per {item} after reload."
    body = f"""Risk: low
Plan first: yes
Depends on: none
Design ref: {board.path}
Features: reload

## Acceptance criteria
- {save}
- qa(reload): {progress}
"""
    parent = parse_intake(body, ())
    assert not parent.defects and parent.criteria == (save, f"qa(reload): {progress}")
    initiative = Initiative(
        item, 1, (Slice("store", "2"), Slice("header", "3")),
        (Outcome("persist", save, url, "store", ("read",)),
         Outcome("progress", progress, url, "header", ("count",), ("board",))),
        (ProofMethod("read", "Read the saved record."), ProofMethod("count", "Compare segments to saved records.")),
        design_assets=(board,),
    )
    parts = split_parts(f"""## Proposed split

### Store
- ac-1: {save} (req: persist) proof: read
Depends on: none

### Header
- ac-2: qa(reload): {progress} (req: progress) proof: count
Depends on: part 1
""")
    dependencies = split_dependencies(parts)
    assert dependencies == ((), (1,))
    claims = []
    children = []
    for n, (part, owner, deps) in enumerate(zip(parts, initiative.slices, dependencies, strict=True), 1):
        _, child_body = split_issue("1", url, "10", n, part, "low", tuple(i + 1 for i in deps),
                                    parent.journeys, parent.design_refs)
        child = parse_intake(child_body, ())
        assert not child.defects and child.design_refs == (board.path,)
        assert initiative.outcomes[n - 1].text in child.criteria[0]
        claims.extend(claims_from_child(owner.id, child_body))
        children.append(child)
    assert children[1].depends_on == "#2" and children[1].qa_criteria[0].journeys == ("reload",)
    assert check_coverage(initiative, claims[:1]).missing == ("progress",)
    assert check_coverage(initiative, claims).ok
    return initiative, children


def _intent(repo, owner, child):
    url = f"https://github.com/{repo}/issues/{owner.ticket}"
    evidence = CriteriaEvidence(
        owner.ticket, url, "issue", url, child.criteria[0], (Criterion("ac-1", child.criteria[0]),),
        None, ("ac-1",) if child.qa_criteria else (),
    )
    return intent_snapshot.freeze(evidence)


def _handoff(intent, tested_head, current_head, observation):
    req, = intent.requirements
    data = observation.encode()
    receipt = EvidenceReceipt(
        intent.issue_key, intent.revision, req.id, tested_head, req.outcome, observation, "offline",
        "test-result", f"proof/{intent.revision}/{req.id}.txt", sha256(data).hexdigest(), None,
    )
    delta = handoff_check.HandoffDelta(receipts=(receipt,), intent_revision=intent.revision)
    return handoff_check.validate_handoff_delta(
        handoff_check.format_handoff_delta(delta), snapshot=intent, head=current_head,
        fetch={receipt.object_key: data}.get, now=100,
    )


@pytest.mark.parametrize("repo", ITEMS)
def test_split_and_integrated_acceptance(repo):
    initiative, children = _split(repo)
    slices, checks = [], []
    merged = {s.id for s in initiative.slices}
    for owner, child, outcome, method in zip(
        initiative.slices, children, initiative.outcomes, initiative.proof_methods, strict=True,
    ):
        intent = _intent(repo, owner, child)
        assets = initiative.design_assets if outcome.asset_ids else ()
        local, = _handoff(intent, BASE, BASE, "Slice passed").verified_receipts
        slices.append(Proof(outcome.id, owner.id, method, assets, local, True))
        combined = replace(intent, issue_key=acceptance.acceptance_key(initiative),
                           revision=acceptance.intent_revision(initiative))
        observed = f"One saved {ITEMS[repo]}" if method.id == "read" else "One segment after reload"
        independent, = _handoff(combined, HEAD, HEAD, observed).verified_receipts
        checks.append(acceptance.Check(outcome.id, method, assets, HEAD, independent, True))

    for header, status in ((replace(checks[1], passed=False), "failed"),
                           (replace(checks[1], verification=slices[1].verification), "stale")):
        failed, = acceptance.accept(initiative, slices, [checks[0], header], head=HEAD, merged=merged)
        gap, = failed.gaps
        assert (gap.obligation.outcome_id, gap.slice_status, gap.status) == ("progress", "satisfied", status)
        assert not failed.passed
    passed, = acceptance.accept(initiative, slices, checks, head=HEAD, merged=merged)
    assert passed.passed and len(passed.verdicts) == len(initiative.outcomes) == 2 and not passed.deferred


def test_cross_harness_retry():
    initiative, children = _split(NOTES)
    intent = _intent(NOTES, initiative.slices[1], children[1])
    verified, = _handoff(intent, BASE, BASE, "Slice passed").verified_receipts
    facts = roles.CanonicalFacts(
        intent=intent, receipts=(verified.receipt,), builder_conclusion="private conclusion",
        planner=roles.PlannerConstraints("full", risk="low"),
        obligations=roles.BuilderObligations("header", "main", (roles.ProofObligation("ac-1", "qa", ("reload",)),), BASE),
        fix_delta=roles.FixDelta(BASE, "2/3"), review_target=roles.ReviewTarget(HEAD, "main", "2/3"),
    )
    stages = (
        ("plan", "claude", BASE), ("build", "codex", BASE), ("fix", "gemini", BASE), ("review", "claude", HEAD),
    )
    for role, harness, head in stages:
        context = roles.build_role_context(role, facts, now=100)
        detail = dict(role_context=roles.to_record(context), round="2/3", plan_mode="full", base_branch="main",
                      brief=children[1].criteria[0], pr_number="3", risk="low")
        request = JobRequest(NOTES, "3", role, harness, "10", 3600, head=head, detail=json.dumps(detail))
        job = Job("1" * 32, "key", request, "running", 0, 0, None, None)
        remote = roles.from_job_detail(role, json.loads(job.request.detail))
        assert remote.intent == intent
        if role == "review":
            assert remote.evidence_identities[0].stale
        brief = render_brief(job, bot=f"{harness}-bot", context=None, factory_root="/factory", remote_device="pc")
        assert intent.requirements[0].id in brief and "private conclusion" not in brief
    check = _handoff(intent, BASE, HEAD, "Slice passed")
    assert not check.verified_receipts and [d.code for d in check.diagnostics] == ["stale-receipt"]
    fresh = _handoff(intent, HEAD, HEAD, "Reload verified")
    assert fresh.ok and len(fresh.verified_receipts) == 1

    first = Attempt(BASE, "build", 1, "missing-proof")
    diagnosis = diagnose_retry(replace(first, attempt=2), [first])
    assert (diagnosis.kind, diagnosis.owner) == ("missing-proof", "builder")
    case = dict(repo=NOTES, ticket="3", cause=diagnosis.kind, subject="reload")
    events = [
        dict(case, id=1, at=0, kind="attempt", job="build", status="failed", head=BASE),
        dict(case, id=2, at=10, kind="bot-reply"),
        dict(case, id=3, at=20, kind="human-decision"),
        dict(case, id=4, at=30, kind="sign-off"),
        dict(case, id=5, at=300, kind="attempt", job="fix", status="passed", head=HEAD),
    ]
    recovered = eval_recovery.build(events + events)
    assert recovered.total == eval_recovery.Tally(
        recovered=1, recovery_seconds=300, bot_replies=1, human_decisions=1, sign_offs=1,
    )


def test_independent_rulings_and_mature_findings():
    run = RunIdentity(NOTES, "reload", HEAD, BASE, HEAD)
    other = replace(run, repo=BOOKS)
    prediction = qa.ClassifiedRun(run, "claude", "PASS", {"reload": "verified"}, "clean")
    ruling = qa.OperatorRuling(run, "operator", "FAIL", {"reload": "product-defect"})
    good = replace(other, run_id="save")
    defect = Attribution("product-defect", "builder", "empty")
    rejected = qa.ClassifiedRun(good, "claude", "FAIL", {"save": defect}, "clean")
    report = qa.build([prediction, rejected, replace(prediction, identity=other)],
                      [ruling, qa.OperatorRuling(good, "operator", "PASS", {"save": "verified"})])
    assert report.false_passes == report.false_failures == (1, 1)
    assert report.unlabelled_runs == (1, 3)

    findings = [
        dict(repo=NOTES, ticket="3", id="f-1", outcome="fixed"),
        dict(repo=BOOKS, ticket="3", id="f-1", outcome="overruled", adjudication="false-positive"),
        dict(repo=BOOKS, ticket="2", id="f-2", outcome="open"),
    ]
    cohort = dict(cutoff=CUTOFF, maturity_seconds=7 * 86400, records=[
        dict(id=f"{repo}#{ticket}", source="regression-fix" if (repo, ticket) == (NOTES, 3) else "clean-shipped")
        for repo in ITEMS for ticket in (2, 3)
    ])
    wake = dict(repo=BOOKS, ticket="3", subject="setup", actor="bot", kind="wake")
    quality = eval_quality.build(cohort, findings, [wake, wake])
    rates = {r.name: r for r in quality.rates}
    assert rates["false-positive rate"] == eval_quality.Rate("false-positive rate", 1, 2, 1, "estimated")
    assert rates["escape rate"] == eval_quality.Rate("escape rate", 1, 4, 0, "measured")
    assert quality.overhead == eval_quality.Overhead(0, 0, 2, 1)


def _review_and_qa(db, repo, ticket, start):
    verdicts = ["APPROVE"]
    qa_states = ["done"]
    if (repo, ticket) == (NOTES, "3"):
        verdicts.insert(0, "REVISE")
    if (repo, ticket) == (BOOKS, "3"):
        qa_states.insert(0, "failed")
    for n, verdict in enumerate(verdicts, 1):
        comment = f"{repo}#{ticket}-{n}"
        head = HEAD if verdict == "APPROVE" else BASE
        db.execute("INSERT INTO verdict_heads VALUES (?,?,?,?,?,?,?)",
                   (repo, ticket, comment, head, n, start + n * 60, verdict))
        if verdict == "APPROVE":
            db.execute("INSERT INTO ship_intents VALUES (?,?,?)", (repo, ticket, comment))
        else:
            db.execute("INSERT INTO review_events VALUES (?,?,?,'queued-review-fix')", (repo, ticket, comment))
    attempts = [("review", "done") for _ in verdicts] + [("qa", state) for state in qa_states]
    for i, (action, state) in enumerate(attempts):
        job = f"{repo}#{ticket}-{i}"
        at = start + i * 60
        db.execute("INSERT INTO jobs(id,repo,ticket_id,action,recipient,state,detail,created_at) "
                   "VALUES (?,?,?,?,'claude',?,'{}',?)", (job, repo, ticket, action, state, at))
        db.execute("INSERT INTO job_telemetry VALUES (?,'claude',?,60,'{}',0.10,0,0,80,0,20)", (job, at))


def test_snapshot_review_cost_and_lead_time(tmp_path):
    path = tmp_path / "snapshot.db"
    intake = INTAKE.timestamp()
    with closing(sqlite3.connect(path)) as db, db:
        _seed_scorecard_schema(db)
        db.execute("ALTER TABLE jobs ADD COLUMN handoff_comment_id")
        db.execute("CREATE TABLE ticket_transitions(id INTEGER PRIMARY KEY, repo, ticket_id, to_state, at)")
        for repo, wait_hours in WAIT_HOURS.items():
            start = intake + wait_hours * 3600
            db.executemany("INSERT INTO ticket_transitions(repo,ticket_id,to_state,at) VALUES (?,'1',?,?)", [
                (repo, "intake", intake), (repo, "building", start), (repo, "done", start + 3600),
            ])
            _review_and_qa(db, repo, "2", start)
            _review_and_qa(db, repo, "3", start + 1800)
        totals = db.execute("SELECT action, count(*), sum(elapsed_seconds), sum(tokens_in + tokens_out) "
                            "FROM jobs JOIN job_telemetry ON job_id = id GROUP BY action ORDER BY action")
        assert totals.fetchall() == [("qa", 5, 300, 500), ("review", 5, 300, 500)]

    metrics = eval_report.build_metrics(path, until=CUTOFF)
    review, = metrics.model_scorecard
    assert (review.role, review.jobs, review.tickets, review.r1_approve_pct) == ("review", 5, 4, 75)
    assert (review.avg_review_rounds, review.avg_total_tokens) == (1.25, 100)
    values = dict(metrics.values)
    assert (values["productive-cost-usd"], values["wasted-cost-usd"], values["failed-jobs"]) == (0.9, 0.1, 1)
    assert values["cycle-time-p50-hours"] == 3
    assert values["cycle-time-p90-hours"] == pytest.approx(3.8)


def test_onboarding_and_scoped_retrieval(tmp_path):
    registry = ProjectIdentityRegistry.empty()
    for repo, item in ITEMS.items():
        registry = registry.register_project(item).bind_repo(item, repo, trusted_ref="main")
    trusted = TrustedSettings(
        registrations=tuple(Project(repo=repo, factory_ref="main") for repo in ITEMS),
        reviewers=frozenset({"alice"}), journeys=frozenset({"reload"}), registry=registry,
    )
    path = tmp_path / "knowledge.db"
    with closing(sqlite3.connect(path)) as db:
        knowledge_store.upgrade(db)
    store = knowledge_store.KnowledgeStore(path)
    expected = {}
    for repo, item in ITEMS.items():
        pid = project_id(item)
        result = validate_manifest({
            "version": 1, "project": {"id": pid}, "trusted_ref": "main", "repos": [{"repo": repo}],
            "product_source": {"kind": "doc", "location": "vision.md"}, "tracker": {"kind": "github"},
            "review": {"owners": ["alice"]}, "verification": {"profile": "none", "journeys": ["reload"]},
        }, trusted)
        assert result.manifest is not None, result.findings
        expected[repo] = f"Show one progress segment per {item} after reload."
        text = f"""Vision: intent: {expected[repo]}
Users: intent: Members.
Exclusions: intent: Guest access.
Proof journeys: intent: Save a {item}.
Open decisions: Who can delete?
"""
        record = OnboardingRecord(1, result.manifest, text, (SourceRevision(repo, "main", BASE),))
        approval = OnboardingApproval("alice", INTAKE, onboarding_digest(record))
        assert seed_project(store, record, approval, trusted).recorded
        receipt = rehearse(VerificationPath(
            pid, BASE, "reload", "alice", launch=(sys.executable, "-V"),
            act=(sys.executable, "-c", "import os,sys; open('saved','w').write(os.getenv('BROKEN',sys.argv[1]))", item),
            read=(sys.executable, "-c", "print(open('saved').read())"), expect=item,
            exercises=frozenset({"cli"}), inapplicable=frozenset({"http", "database", "browser"}),
            negative_control={"BROKEN": "empty"},
        ))
        assert receipt.demonstrated and receipt.control.caught_at == "read"
        proofs = [readiness.Proof(c, True, f"https://example.org/{item}/{c}") for c in readiness.CHECKS if c != "pilot"]
        rehearsal = readiness.assess(result.manifest, proofs, [receipt.qa_run("https://example.org/manual")])
        assert not rehearsal.ready and rehearsal.item("pilot").status == readiness.MISSING
        pilot = readiness.QaRun(f"https://github.com/{repo}/pull/2#qa", "dispatched", "PASS", True, True, True)
        ready = readiness.assess(result.manifest, proofs, [pilot])
        assert ready.ready and not ready.promotion.bar_met

    index = tmp_path / "index.db"
    rebuild_index(index, store=store, built_at=INTAKE)
    for repo in ITEMS:
        query = ClaimResolutionQuery(requester_repo=repo, include_global=False)
        request = RetrievalRequest(query, "builder", "progress segment", 4096, {r: BASE for r in ITEMS})
        packet = retrieve(request, index_path=index, store=store, registry=registry, now=INTAKE)
        assert [fact.snippet for fact in packet.facts] == [expected[repo]]
        assert packet.stale == packet.omitted == 0


SHORT_PROOF = "- ac-1 (review)"
FULL_PROOF = SHORT_PROOF + "\n- ac-2 (qa): reload"


def _spec():
    mapping = _valid_mapping()
    mapping["eligibility"]["include_repos"] = list(ITEMS)
    for arm, proof in (("baseline", FULL_PROOF), ("treatment", SHORT_PROOF)):
        mapping[arm] = dict(name="proof", version=arm, sha256=sha256(proof.encode()).hexdigest())
    mapping["rollback"] = dict(target=mapping["baseline"], procedure="Set mode to off and restore proof@baseline.")
    return parse_experiment_spec(mapping)


@pytest.mark.parametrize("repo", ITEMS)
def test_default_off_and_replay_preserve_baseline(repo):
    spec = _spec()
    subject = AssignmentSubject(repo, "2", initiative_id="1", risk="low", ticket_type="feature",
                                harness="codex", role="builder")
    disabled = assign_experiment(spec, subject)
    assert spec.mode == "off" and not spec.is_enabled
    assert not disabled.assigned and disabled.reason == "experiment_off"
    trial = assign_experiment(replace(spec, mode="replay"), subject)
    assert trial.assigned and trial.candidate_artifact == spec.treatment
    assert disabled.active_artifact == trial.active_artifact == spec.baseline == spec.rollback_target
    assert not disabled.exercises_live_changes and not trial.exercises_live_changes


def test_matched_structural_replay():
    spec = replace(_spec(), mode="replay")
    records, work = [], {}
    for repo in ITEMS:
        _, children = _split(repo)
        key = f"{repo}#1"
        shipped = INTAKE + timedelta(hours=WAIT_HOURS[repo] + 1)
        records.append(dict(id=key, project=repo, ticket_id="1", work_type="feature", risk="low",
                            shipped_at=shipped.isoformat()))
        ticket = "\n".join(child.criteria[0] for child in children)
        work[key] = WorkItem(key, INTAKE.isoformat(), ticket, ("ac-1", "ac-2"))

    def render(inputs, sources):
        return f"## Ticket\n{inputs.ticket}\n## Proof\n{sources['proof']}"

    baseline = Variant(spec.baseline, render, {"proof": FULL_PROOF})
    shorter = Variant(spec.treatment, render, {"proof": SHORT_PROOF})
    cohort = dict(baseline_revision="1f05a0da", cutoff=CUTOFF, records=records)
    result = replay(spec, cohort, work, baseline, shorter, [Obligation("progress", "reload")])
    assert not result["excluded"]
    assert {p["id"] for p in result["pairs"]} == set(work)
    assert result["summary"]["treatment_shorter_and_omits_obligation"] == 2
    for pair in result["pairs"]:
        assert pair["baseline"]["structural_failures"] == []
        assert pair["treatment"]["obligations_omitted"] == ["progress"]
        assert pair["treatment"]["proof_coverage"]["missing"] == ["ac-2"]
        assert pair["comparison"]["prompt_bytes_delta"] == -20
        assert pair["comparison"]["provider_tokens_delta"] == "unknown"


SAFETY = dict(escaped_defect_rate=0, missing_mandatory_proof_count=0)


def _pairs(numbers, before, after):
    pairs = []
    for repo in ITEMS:
        for number in numbers:
            key = f"{repo}#{number}"
            unit = dict(project=repo, work_id=key, work_type="feature", observed_hours=168)
            pairs.append(dict(id=key, baseline=dict(unit, outcomes=before.copy()),
                              treatment=dict(unit, outcomes=after.copy())))
    return pairs


def _matched_pairs(numbers):
    return _pairs(numbers, dict(SAFETY, first_review_approval_rate=0), dict(SAFETY, first_review_approval_rate=1))


def _report(tmp_path, capsys, pairs, *, false_pass=False):
    spec = _spec()
    data = spec.to_dict()
    data["safety_metrics"].append(dict(metric="qa_false_pass_rate", comparator="max", threshold=0, required=True))
    attribution, recovery = {}, {}
    for arm, head in (("baseline", HEAD), ("treatment", "c" * 40)):
        runs, rulings, events = [], [], []
        for repo in ITEMS:
            identity = dict(repo=repo, run_id=f"{arm}-10", head=head, base_commit=BASE, current_head=head)
            runs.append(dict(identity=identity, runner="codex", result="PASS", scenarios={"reload": "verified"},
                             audit="clean"))
            defect = false_pass and arm == "treatment" and repo == NOTES
            rulings.append(dict(identity=identity, ruled_by="operator", result="FAIL" if defect else "PASS",
                                scenarios={"reload": "product-defect" if defect else "verified"}))
            events.append(dict(id=f"{arm}-{repo}", kind="attempt", repo=repo, ticket="10", job=arm, head=head,
                               status="passed", cause="clean", at=0))
        attribution[arm] = dict(runs=runs, rulings=rulings)
        recovery[arm] = events
    paths = _write_inputs(tmp_path, spec_data=data, pairs=pairs, attribution=attribution, recovery=recovery)
    args = [arg for key, path in paths.items() for arg in (f"--{key}", str(path))]
    assert cli.main(["experiments", "report", *args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "off" and report["experiment_enabled"] is False
    assert report["promoted"] is False and report["routing_altered"] is False
    assert report["rollback"]["target"] == report["baseline_revision"] == spec.baseline.to_dict()
    assert report["candidate_revision"] == spec.treatment.to_dict()
    primary = report["matched_outcomes"]["primary_outcome"]
    assert primary["effect"] == 1 and primary["ci"][0] > 0
    return report


@pytest.mark.parametrize("regression", [pytest.param(None, id="all-pass"), *SAFETY, "qa_false_pass_rate"])
def test_matched_report_guardrails(tmp_path, capsys, regression):
    pairs = _matched_pairs(range(10, 15))
    if regression in SAFETY:
        pairs[0]["treatment"]["outcomes"][regression] = 1
    report = _report(tmp_path, capsys, pairs, false_pass=regression == "qa_false_pass_rate")
    measured = report["measured"]["matched_outcomes"]
    assert measured["eligible_pairs"] == measured["scored_pairs"] == measured["joint_pairs"] == 10
    guards = {g["metric"]: g for g in report["guardrails"]}
    assert set(guards) == {*SAFETY, "qa_false_pass_rate"}
    for metric, guard in guards.items():
        assert guard["required"] and guard["status"] == ("fail" if metric == regression else "pass")
        assert guard["source"] == ("matched_outcomes" if metric in SAFETY else "attribution")
    if regression is None:
        assert report["verdict"] == "retain" and not report["reasons"]
    else:
        assert guards[regression]["observed"] == (0.1 if regression in SAFETY else 0.5)
        assert report["verdict"] == "rollback" and f"guardrail-failed:{regression}" in report["reasons"]


def test_unrecorded_proof_count_blocks_retain(tmp_path, capsys):
    pairs = _matched_pairs(range(10, 16))
    del pairs[0]["treatment"]["outcomes"]["missing_mandatory_proof_count"]
    report = _report(tmp_path, capsys, pairs)
    assert all(g["status"] == "pass" for g in report["guardrails"])
    assert report["measured"]["matched_outcomes"]["joint_pairs"] == 11
    assert report["verdict"] == "inconclusive"
    assert report["reasons"] == ["missing-evidence:matched_outcomes:joint-safety:missing_mandatory_proof_count"]


def test_improvement_with_safety_on_different_work_is_inconclusive(tmp_path, capsys):
    pairs = _pairs(range(10, 15), dict(first_review_approval_rate=0), dict(first_review_approval_rate=1))
    pairs += _pairs(range(15, 20), SAFETY, SAFETY)
    result = score(_spec(), pairs)
    assert result["primary_outcome"]["effect"] == 1 and result["primary_outcome"]["ci"][0] > 0
    assert all(g["status"] == "pass" and g["pairs"] == 10 for g in result["guardrails"])
    assert result["joint_coverage"]["credited"] == 10 and result["joint_coverage"]["joint"] == 0
    assert result["verdict"] == "inconclusive" and not result["promoted"]
    assert result["reasons"] == [
        "joint-evidence-missing:escaped_defect_rate", "joint-evidence-missing:missing_mandatory_proof_count",
    ]
    report = _report(tmp_path, capsys, pairs)
    measured = report["measured"]["matched_outcomes"]
    assert measured["eligible_pairs"] == 20 and measured["scored_pairs"] == 10
    assert measured["joint_pairs"] == 0 and measured["joint_missing"] == dict.fromkeys(SAFETY, 10)
    assert all(g["status"] == "pass" for g in report["guardrails"])
    assert report["verdict"] == "inconclusive"
    assert report["reasons"] == [f"missing-evidence:matched_outcomes:joint-safety:{metric}" for metric in SAFETY]


def test_published_measurements():
    root = Path(__file__).resolve().parents[1]
    page = root / "docs/architecture/factory-outcomes.md"
    report = page.read_text()
    sections = dict(section.split("\n", 1) for section in report.split("\n## ")[1:])
    fixture = sections["Fixture results"]
    production = sections["Measured production cohorts"]
    unknowns = sections["Remaining unknowns"]
    assert "[1f05a0da](../initiatives/factory-intelligence/evaluation.md#baseline)" in production
    assert "orch eval-report --db" in production and "orch experiments report --spec" in production
    assert "billed cost" in unknowns and "human decisions" in unknowns
    assert "env -u ORCH_DB python3 -m pytest -q tests/test_factory_outcomes.py" in fixture
    assert "](../../tests/test_factory_outcomes.py)" in fixture
    for module in ("intent_snapshot", "role_context", "handoff_check", "experiment_replay", "experiment_score",
                   "experiment_spec", "commands/experiments"):
        assert f"](../../lib/{module}.py)" in fixture
    assert _spec().baseline.sha256 in fixture
    for metric in ("missing_mandatory_proof_count", "escaped_defect_rate", "qa_false_pass_rate"):
        row, = (line for line in fixture.splitlines() if line.startswith(f"| `{metric}` |"))
        assert "`rollback`" in row and "`proof@baseline`" in row
    control, = (line for line in fixture.splitlines() if "Disjoint work" in line)
    assert "`joint_pairs = 0`" in control and "`inconclusive`" in control
    for metric in SAFETY:
        assert f"missing-evidence:matched_outcomes:joint-safety:{metric}" in control
    measurements = {
        "Product completion": ("4/4", "initiative_acceptance", "split_coverage", "feeder/template", "followups"),
        "First review approval": ("3/4", "eval_report"),
        "Review and QA cost": ("5 reviews", "eval_report"),
        "Lead time": ("3 h", "eval_report"),
        "Finding quality": ("1/2", "eval_quality", "eval_qa_attribution"),
        "Intervention": ("1/4", "eval_recovery", "retry_diagnosis"),
        "Knowledge": ("2/2", "knowledge_retrieval", "project_seed"),
        "Onboarding": ("2/2", "project_readiness", "project_verification_check", "project_manifest"),
    }
    for outcome, (result, *modules) in measurements.items():
        row, = (line for line in fixture.splitlines() if line.startswith(f"| {outcome} |"))
        assert result in row
        for module in modules:
            target = f"../../lib/{module}.py"
            assert f"]({target})" in row and (page.parent / target).is_file()
