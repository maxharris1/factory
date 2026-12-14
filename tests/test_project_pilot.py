from __future__ import annotations

from dataclasses import replace

from lib.project_identity import project_id
from lib.project_manifest import (
    ManifestRepo,
    ProductSource,
    ProjectManifest,
    Tracker,
    TrustedSettings,
    Verification,
)
from lib.project_pilot import (
    FAILED,
    INAPPLICABLE,
    MISSING,
    STEPS,
    VERIFIED,
    Ci,
    Evidence,
    Merge,
    PilotApproval,
    PilotQa,
    PilotRun,
    PilotTicket,
    assess_pilot,
)
from lib.project_readiness import CHECKS, Proof, QaRun, assess

HEAD = "a" * 40
NEW_HEAD = "b" * 40
REPO = "acme/shop-web"
PR = f"https://github.com/{REPO}/pull/12"
TRUSTED = TrustedSettings(reviewers=frozenset({"alice"}))


def _manifest(profile: str = "full-stack") -> ProjectManifest:
    return ProjectManifest(
        version=1,
        project_id=project_id("acme-shop"),
        name=None,
        trusted_ref="main",
        repos=(ManifestRepo(repo=REPO, base="main"),),
        product_source=ProductSource(kind="doc", location="docs/product.md"),
        tracker=Tracker(kind="github"),
        intake=None,
        review_owners=("alice",),
        verification=Verification(profile=profile),
        capabilities=(),
    )


APPROVAL = PilotApproval(approver="Alice", project_id=project_id("acme-shop"), repo=REPO)


def _qa(head: str = HEAD, **overrides) -> PilotQa:
    fields = dict(
        link=f"{PR}#qa-{head[:4]}",
        source="dispatched",
        result="PASS",
        configured_lane=True,
        live_scenarios=True,
        evidence_stored=True,
    )
    fields.update(overrides)
    return PilotQa(head, QaRun(**fields))


def _delivered(head: str = HEAD) -> PilotRun:
    return PilotRun(
        ticket=PilotTicket(issue=f"https://github.com/{REPO}/issues/11", pr=PR),
        head=head,
        ci=Ci(head, "success", f"{PR}/checks?sha={head}"),
        qa=(_qa(head),),
        evidence=(Evidence(head, f"https://example.test/evidence/{head[:4]}"),),
        merge=Merge(head, True, f"{PR}#merged"),
    )


def _statuses(report) -> dict[str, str]:
    return {step.name: step.status for step in report.steps}


def test_an_approved_delivered_pilot_reports_every_step_with_its_link():
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, _delivered())

    assert [step.name for step in report.steps] == list(STEPS)
    assert STEPS == ("approval", "ticket", "head", "ci", "qa", "evidence", "merge")
    assert _statuses(report) == {name: VERIFIED for name in STEPS}
    assert {step.name: step.links for step in report.steps} == {
        "approval": (),
        "ticket": (f"https://github.com/{REPO}/issues/11", PR),
        "head": (),
        "ci": (f"{PR}/checks?sha={HEAD}",),
        "qa": (f"{PR}#qa-aaaa",),
        "evidence": ("https://example.test/evidence/aaaa",),
        "merge": (f"{PR}#merged",),
    }
    assert report.step("head").detail == HEAD
    assert report.delivered
    assert report.repairs == ()
    assert report.resume_from is None


def test_a_simulated_success_is_not_a_delivered_change():
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), simulated=True))

    assert not report.delivered
    assert _statuses(report)["approval"] == VERIFIED
    for name in STEPS[1:]:
        step = report.step(name)
        assert step.status == MISSING
        assert "simulated" in step.detail
    assert report.resume_from == "ticket"


def test_missing_evidence_keeps_the_pilot_insufficient():
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), evidence=()))

    assert _statuses(report)["evidence"] == MISSING
    assert not report.delivered
    assert [repair.step for repair in report.repairs] == ["evidence"]


def test_evidence_and_checks_from_another_head_do_not_count():
    stale = replace(
        _delivered(),
        ci=Ci(NEW_HEAD, "success", "ci-link"),
        qa=(_qa(NEW_HEAD),),
        evidence=(Evidence(NEW_HEAD, "evidence-link"),),
        merge=Merge(NEW_HEAD, True, "merge-link"),
    )
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, stale)

    statuses = _statuses(report)
    assert statuses["ci"] == MISSING
    assert statuses["qa"] == MISSING
    assert statuses["evidence"] == MISSING
    assert statuses["merge"] == FAILED
    assert HEAD in report.step("ci").detail


def test_a_qa_rehearsal_or_run_without_stored_evidence_is_not_dispatched_qa():
    for run in (_qa(source="smoke"), _qa(source="manual"), _qa(evidence_stored=False), _qa(live_scenarios=False)):
        report = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), qa=(run,)))
        assert report.step("qa").status == MISSING, run
        assert not report.delivered


def test_qa_is_inapplicable_for_a_project_without_a_qa_profile():
    report = assess_pilot(_manifest("none"), TRUSTED, APPROVAL, replace(_delivered(), qa=()))

    assert report.step("qa").status == INAPPLICABLE
    assert report.delivered


def test_an_unmerged_or_unapproved_pilot_is_not_delivered():
    closed = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), merge=Merge(HEAD, False, "closed")))
    assert closed.step("merge").status == FAILED

    for approval in (
        None,
        replace(APPROVAL, approver="mallory"),
        replace(APPROVAL, repo="acme/other"),
        replace(APPROVAL, project_id=project_id("other")),
    ):
        report = assess_pilot(_manifest(), TRUSTED, approval, _delivered())
        assert report.step("approval").status == MISSING, approval
        assert not report.delivered
        assert report.resume_from == "approval"


def test_a_failed_pilot_offers_scoped_repairs_from_the_first_gap():
    failing = replace(
        _delivered(),
        ci=Ci(HEAD, "failure", "ci-red"),
        qa=(_qa(result="FAIL"),),
        evidence=(),
        merge=None,
    )
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, failing)

    assert _statuses(report) == {
        "approval": VERIFIED,
        "ticket": VERIFIED,
        "head": VERIFIED,
        "ci": FAILED,
        "qa": FAILED,
        "evidence": MISSING,
        "merge": MISSING,
    }
    assert report.resume_from == "ci"
    assert [repair.step for repair in report.repairs] == ["ci", "qa", "evidence", "merge"]
    ci = report.step("ci").repair
    assert HEAD in ci.action
    assert "ticket" not in ci.action


def test_resuming_keeps_verified_steps_and_repeats_the_same_repairs():
    failing = replace(_delivered(), ci=Ci(HEAD, "failure", "ci-red"), merge=None)
    first = assess_pilot(_manifest(), TRUSTED, APPROVAL, failing)
    again = assess_pilot(_manifest(), TRUSTED, APPROVAL, failing)

    assert again == first
    assert [repair.key for repair in again.repairs] == [repair.key for repair in first.repairs]

    repaired = replace(_delivered(NEW_HEAD), ticket=failing.ticket)
    resumed = assess_pilot(_manifest(), TRUSTED, APPROVAL, repaired)
    assert resumed.step("ticket").links == first.step("ticket").links
    assert resumed.delivered


def test_repair_keys_change_with_the_head_they_repair():
    old = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), ci=None))
    new = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(NEW_HEAD), ci=None))

    assert old.step("ci").repair.key != new.step("ci").repair.key


def test_activation_needs_readiness_and_a_delivered_pilot_and_flips_no_gate():
    manifest = _manifest("none")
    proofs = [Proof(check, True, f"https://example.test/{check}") for check in CHECKS if check != "pilot"]
    ready = assess(manifest, proofs, [_qa().run])
    unready = assess(manifest, [], [])
    pilot = assess_pilot(manifest, TRUSTED, APPROVAL, _delivered())
    rehearsal = assess_pilot(manifest, TRUSTED, APPROVAL, replace(_delivered(), simulated=True))

    assert pilot.recommend_activation(ready)
    assert not pilot.recommend_activation(unready)
    assert not rehearsal.recommend_activation(ready)
    assert pilot.operator_approval_required


def test_an_existing_project_without_a_pilot_assesses_its_gaps_without_raising():
    report = assess_pilot(_manifest(), TRUSTED, None, PilotRun())

    assert _statuses(report) == {name: MISSING for name in STEPS}
    assert [repair.step for repair in report.repairs] == list(STEPS)
    assert all(repair.action for repair in report.repairs)
    assert not report.delivered
