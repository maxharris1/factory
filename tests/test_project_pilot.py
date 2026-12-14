from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from lib.factory_md import QaConfig, QaLane, QaRunner, load_factory_md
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
API = "acme/shop-api"
PR = f"https://github.com/{REPO}/pull/12"
TRUSTED = TrustedSettings(reviewers=frozenset({"alice"}))
QA = QaConfig(
    runners=(QaRunner("claude-cloud", "factory-qa"),),
    lane=QaLane("make serve", "http://127.0.0.1:8000"),
    profile="full-stack",
    gate="block",
)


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
        repo=REPO,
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
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, _delivered(), qa=QA)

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
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), simulated=True), qa=QA)

    assert not report.delivered
    assert _statuses(report)["approval"] == VERIFIED
    for name in STEPS[1:]:
        step = report.step(name)
        assert step.status == MISSING
        assert "simulated" in step.detail
    assert report.resume_from == "ticket"


def test_missing_evidence_keeps_the_pilot_insufficient():
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), evidence=()), qa=QA)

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
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, stale, qa=QA)

    statuses = _statuses(report)
    assert statuses["ci"] == MISSING
    assert statuses["qa"] == MISSING
    assert statuses["evidence"] == MISSING
    assert statuses["merge"] == FAILED
    assert HEAD in report.step("ci").detail


def test_a_qa_rehearsal_or_run_without_stored_evidence_is_not_dispatched_qa():
    for run in (_qa(source="smoke"), _qa(source="manual"), _qa(evidence_stored=False), _qa(live_scenarios=False)):
        report = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), qa=(run,)), qa=QA)
        assert report.step("qa").status == MISSING, run
        assert not report.delivered


def test_qa_is_inapplicable_when_no_trusted_qa_config_would_dispatch_it():
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), qa=()), qa=None)

    assert report.step("qa").status == INAPPLICABLE
    assert report.delivered


def test_qa_is_inapplicable_when_the_pilot_touches_none_of_qa_paths():
    scoped = replace(QA, paths=("lib/dashboard*.py",))
    outside = replace(_delivered(), qa=(), files=("README.md",))
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, outside, qa=scoped)

    assert report.step("qa").status == INAPPLICABLE
    assert report.delivered

    inside = replace(outside, files=("README.md", "lib/dashboard.py"))
    assert assess_pilot(_manifest(), TRUSTED, APPROVAL, inside, qa=scoped).step("qa").status == MISSING


def test_trusted_qa_config_makes_qa_applicable_whatever_the_manifest_profile():
    factory, _ = load_factory_md(Path(__file__).resolve().parents[1] / "factory.md")
    assert factory is not None and factory.qa is not None
    manifest = replace(_manifest(), verification=Verification("none", "verify-factory"))
    failing = replace(_delivered(), qa=(_qa(result="FAIL"),), files=("lib/dashboard.py",))
    report = assess_pilot(manifest, TRUSTED, APPROVAL, failing, qa=factory.qa)

    assert report.step("qa").status == FAILED
    assert report.step("qa").links == (f"{PR}#qa-aaaa",)
    assert not report.delivered
    proofs = [Proof(check, True, f"https://example.test/{check}") for check in CHECKS if check != "pilot"]
    assert not report.recommend_activation(assess(manifest, proofs, [_qa(NEW_HEAD).run]))

    for run in (replace(failing, qa=()), replace(failing, files=None, qa=())):
        assert assess_pilot(manifest, TRUSTED, APPROVAL, run, qa=factory.qa).step("qa").status == MISSING


def test_an_unmerged_or_unapproved_pilot_is_not_delivered():
    closed = assess_pilot(
        _manifest(), TRUSTED, APPROVAL, replace(_delivered(), merge=Merge(HEAD, False, "closed")), qa=QA
    )
    assert closed.step("merge").status == FAILED

    for approval in (
        None,
        replace(APPROVAL, approver="mallory"),
        replace(APPROVAL, repo="acme/other"),
        replace(APPROVAL, project_id=project_id("other")),
    ):
        report = assess_pilot(_manifest(), TRUSTED, approval, _delivered(), qa=QA)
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
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, failing, qa=QA)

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
    first = assess_pilot(_manifest(), TRUSTED, APPROVAL, failing, qa=QA)
    again = assess_pilot(_manifest(), TRUSTED, APPROVAL, failing, qa=QA)

    assert again == first
    assert [repair.key for repair in again.repairs] == [repair.key for repair in first.repairs]

    repaired = replace(_delivered(NEW_HEAD), ticket=failing.ticket)
    resumed = assess_pilot(_manifest(), TRUSTED, APPROVAL, repaired, qa=QA)
    assert resumed.step("ticket").links == first.step("ticket").links
    assert resumed.delivered


def test_repair_keys_change_with_the_head_they_repair():
    old = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), ci=None), qa=QA)
    new = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(NEW_HEAD), ci=None), qa=QA)

    assert old.step("ci").repair.key != new.step("ci").repair.key


def test_activation_needs_readiness_and_a_delivered_pilot_and_flips_no_gate():
    manifest = _manifest("none")
    proofs = [Proof(check, True, f"https://example.test/{check}") for check in CHECKS if check != "pilot"]
    ready = assess(manifest, proofs, [_qa().run])
    unready = assess(manifest, [], [])
    pilot = assess_pilot(manifest, TRUSTED, APPROVAL, _delivered(), qa=QA)
    rehearsal = assess_pilot(manifest, TRUSTED, APPROVAL, replace(_delivered(), simulated=True), qa=QA)

    assert pilot.recommend_activation(ready)
    assert not pilot.recommend_activation(unready)
    assert not rehearsal.recommend_activation(ready)
    assert pilot.operator_approval_required


def test_an_existing_project_without_a_pilot_assesses_its_gaps_without_raising():
    report = assess_pilot(_manifest(), TRUSTED, None, PilotRun(), qa=QA)

    assert _statuses(report) == {name: MISSING for name in STEPS}
    assert [repair.step for repair in report.repairs] == list(STEPS)
    assert all(repair.action for repair in report.repairs)
    assert not report.delivered


def _two_repos() -> ProjectManifest:
    manifest = _manifest()
    return replace(manifest, repos=(*manifest.repos, ManifestRepo(API, "main")))


def test_an_approval_for_one_repo_does_not_cover_a_pilot_on_another():
    report = assess_pilot(_two_repos(), TRUSTED, replace(APPROVAL, repo=API), _delivered(), qa=QA)

    assert report.step("approval").status == MISSING
    assert API in report.step("approval").detail and REPO in report.step("approval").detail
    assert not report.delivered
    assert assess_pilot(_two_repos(), TRUSTED, APPROVAL, _delivered(), qa=QA).delivered


@pytest.mark.parametrize("observed", [None, "acme/elsewhere", "not a repo"])
def test_a_pilot_pr_without_an_observed_project_repo_is_not_delivered(observed):
    report = assess_pilot(_manifest(), TRUSTED, APPROVAL, replace(_delivered(), repo=observed), qa=QA)

    assert not report.delivered
    assert MISSING in {report.step("approval").status, report.step("ticket").status}


def test_repairs_name_the_selected_pilot_repo_and_stay_distinct_per_repo():
    api = assess_pilot(_two_repos(), TRUSTED, replace(APPROVAL, repo=API), PilotRun(), qa=QA)
    web = assess_pilot(_two_repos(), TRUSTED, APPROVAL, PilotRun(), qa=QA)

    for name in ("ticket", "head"):
        assert API in api.step(name).repair.action and REPO not in api.step(name).repair.action
        assert REPO in web.step(name).repair.action
    assert {r.key for r in api.repairs}.isdisjoint({r.key for r in web.repairs})

    observed = assess_pilot(_two_repos(), TRUSTED, None, PilotRun(repo=API), qa=QA)
    assert API in observed.step("ticket").repair.action
    assert observed.step("ticket").repair.key == api.step("ticket").repair.key
