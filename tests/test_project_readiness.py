from __future__ import annotations

import pytest

from lib.project_manifest import (
    ManifestRepo,
    ProductSource,
    ProjectManifest,
    Tracker,
    Verification,
)
from lib.project_identity import project_id
from lib.project_readiness import (
    CHECKS,
    FAILED,
    INAPPLICABLE,
    MISSING,
    READY,
    Proof,
    QaRun,
    assess,
)


def _manifest(profile: str) -> ProjectManifest:
    return ProjectManifest(
        version=1,
        project_id=project_id("acme-shop"),
        name=None,
        trusted_ref="main",
        repos=(ManifestRepo(repo="acme/shop-web", base="main"),),
        product_source=ProductSource(kind="doc", location="docs/product.md"),
        tracker=Tracker(kind="github"),
        intake=None,
        review_owners=("alice",),
        verification=Verification(profile=profile),
        capabilities=(),
    )


def _link(check: str) -> str:
    return f"https://example.test/proof/{check}"


def _proofs(*checks: str) -> list[Proof]:
    return [Proof(check, True, _link(check)) for check in checks]


def _run(n: int, **overrides) -> QaRun:
    fields = dict(
        link=f"https://github.com/acme/shop-web/pull/{n}#qa",
        source="dispatched",
        result="PASS",
        configured_lane=True,
        live_scenarios=True,
        evidence_stored=True,
    )
    fields.update(overrides)
    return QaRun(**fields)


ALL_BUT_PILOT = tuple(check for check in CHECKS if check != "pilot")


def test_full_stack_fixture_reports_every_check_with_its_proof_link():
    report = assess(_manifest("full-stack"), _proofs(*ALL_BUT_PILOT), [_run(1)])

    assert [item.check for item in report.items] == list(CHECKS)
    assert CHECKS == (
        "config", "installation", "build", "checks", "app", "data",
        "browser", "evidence", "isolation", "pilot",
    )
    for item in report.items:
        assert item.status == READY, item
        assert item.remedy is None
    assert {item.check: item.links for item in report.items} == {
        **{check: (_link(check),) for check in ALL_BUT_PILOT},
        "pilot": ("https://github.com/acme/shop-web/pull/1#qa",),
    }
    assert report.ready


def test_cli_profile_marks_app_data_and_browser_inapplicable():
    applicable = ("config", "installation", "build", "checks", "evidence", "isolation")
    report = assess(_manifest("none"), _proofs(*applicable), [_run(1)])

    statuses = {item.check: item.status for item in report.items}
    assert statuses == {
        **{check: READY for check in applicable},
        "app": INAPPLICABLE,
        "data": INAPPLICABLE,
        "browser": INAPPLICABLE,
        "pilot": READY,
    }
    assert report.ready
    assert report.remediation == ()


def test_cli_profile_ignores_proofs_for_inapplicable_checks():
    report = assess(_manifest("none"), [Proof("browser", False, _link("browser"), "no display")], [])

    browser = report.item("browser")
    assert browser.status == INAPPLICABLE
    assert browser.remedy is None


def test_missing_and_failed_capabilities_name_their_remedy():
    proofs = [*_proofs("config", "installation"), Proof("build", False, _link("build"), "tsc exited 2")]
    report = assess(_manifest("full-stack"), proofs, [])

    build = report.item("build")
    assert build.status == FAILED
    assert build.detail == "tsc exited 2"
    assert build.links == (_link("build"),)
    assert report.item("browser").status == MISSING
    assert report.item("browser").detail == "no proof has run"
    assert not report.ready
    remedied = dict(report.remediation)
    assert set(remedied) == set(CHECKS) - {"config", "installation"}
    assert all(remedied.values())
    assert "acme/shop-web" in remedied["evidence"]


def test_a_failing_proof_outranks_a_passing_one():
    report = assess(
        _manifest("full-stack"),
        [Proof("isolation", True, _link("a")), Proof("isolation", False, _link("b"), "port clash")],
        [],
    )

    isolation = report.item("isolation")
    assert isolation.status == FAILED
    assert isolation.links == (_link("a"), _link("b"))


def test_a_proof_needs_a_link():
    with pytest.raises(ValueError, match="link"):
        Proof("build", True, " ")


def test_unknown_check_is_refused():
    with pytest.raises(ValueError, match="unknown readiness check"):
        assess(_manifest("none"), [Proof("deploy", True, _link("deploy"))], [])


def test_a_smoke_pass_alone_is_not_a_dispatched_pilot():
    smoke = _run(1, source="smoke")
    report = assess(_manifest("full-stack"), _proofs(*ALL_BUT_PILOT), [smoke])

    pilot = report.item("pilot")
    assert pilot.status == MISSING
    assert pilot.links == (smoke.link,)
    assert "smoke" in pilot.detail
    assert "dispatcher" in pilot.remedy
    assert not report.ready
    assert report.promotion.real_proof is None


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"source": "manual"}, "manual"),
        ({"configured_lane": False}, "configured lane"),
        ({"live_scenarios": False}, "live scenarios"),
        ({"evidence_stored": False}, "evidence"),
        ({"result": "PARTIAL"}, "PARTIAL"),
    ],
)
def test_stand_in_runs_do_not_count_as_a_pilot(overrides, reason):
    report = assess(_manifest("none"), [], [_run(1, **overrides)])

    pilot = report.item("pilot")
    assert pilot.status == MISSING
    assert reason in pilot.detail


def test_a_failed_dispatched_run_fails_the_pilot():
    report = assess(_manifest("none"), [], [_run(1, result="FAIL")])

    assert report.item("pilot").status == FAILED


def test_promotion_keeps_the_real_proof_and_three_clean_runs_bar():
    runs = [_run(1, source="smoke"), _run(2), _run(3), _run(4, source="smoke"), _run(5)]
    report = assess(_manifest("full-stack"), _proofs(*ALL_BUT_PILOT), runs)

    promotion = report.promotion
    assert promotion.real_proof == runs[1].link
    assert promotion.clean_runs == (runs[2].link, runs[4].link)
    assert not promotion.bar_met
    assert report.ready

    met = assess(_manifest("full-stack"), [], [*runs, _run(6)]).promotion
    assert met.bar_met
    assert met.operator_approval_required


def test_a_dirty_run_resets_the_clean_streak():
    runs = [_run(1), _run(2), _run(3, env_failed=True), _run(4), _run(5)]
    promotion = assess(_manifest("none"), [], runs).promotion

    assert promotion.clean_runs == (runs[3].link, runs[4].link)
    assert not promotion.bar_met


def test_operator_approval_is_always_required():
    runs = [_run(n) for n in range(1, 10)]
    promotion = assess(_manifest("none"), [], runs).promotion

    assert promotion.bar_met
    assert promotion.operator_approval_required


@pytest.mark.parametrize("link", ["", " "])
def test_a_qa_run_needs_a_link(link):
    with pytest.raises(ValueError, match="link"):
        _run(1, link=link)


@pytest.mark.parametrize(
    "runs",
    [
        [_run(1)] * 4,
        [_run(1), _run(2), _run(3), _run(2), _run(4)],
        [_run(1), _run(2, link=_run(1).link + " ")],
    ],
)
def test_one_qa_comment_counts_as_one_run(runs):
    with pytest.raises(ValueError, match="more than once"):
        assess(_manifest("none"), [], runs)
