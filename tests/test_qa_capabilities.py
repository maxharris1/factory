from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from lib import qa_capabilities as caps
from lib.factory_md import QA_PROFILES, QA_RUNNERS, QaLane, QaConfig, QaRunner
from lib.qa_smoke import Check

CAPABILITIES = {
    "app services",
    "fixture readiness",
    "isolated datastore",
    "browser diagnostics",
    "artifacts",
}


def _qa(profile: str, *, fixtures: str | None = None, secrets: tuple[str, ...] = ()) -> QaConfig:
    return QaConfig(
        runners=(QaRunner("claude-cloud", "qa-x"),),
        lane=QaLane(boot="make boot", base_url="http://127.0.0.1:3000"),
        profile=profile,
        fixtures_load=fixtures,
        secrets=secrets,
    )


def _by_name(report: tuple[caps.Capability, ...]) -> dict[str, caps.Capability]:
    return {capability.name: capability for capability in report}


def test_every_profile_describes_each_capability() -> None:
    for profile in QA_PROFILES:
        described = caps.describe(_qa(profile, fixtures="make seed"), browser=True)
        assert set(described) == CAPABILITIES


def test_full_stack_requires_every_capability() -> None:
    described = caps.describe(_qa("full-stack", fixtures="make seed"), browser=True)
    assert all(described.values())


def test_cli_only_fixture_needs_no_browser() -> None:
    described = caps.describe(_qa("none", fixtures="python -m seed"), browser=False)
    assert described["browser diagnostics"] is False
    assert described["fixture readiness"] is True
    assert described["app services"] is False
    assert described["isolated datastore"] is False

    report = _by_name(caps.assess(_qa("none", fixtures="python -m seed"), "local-docker", (), browser=False))
    assert report["browser diagnostics"].status == caps.INAPPLICABLE
    assert report["browser diagnostics"].remedy is None


def test_no_fixture_loader_makes_fixture_readiness_inapplicable() -> None:
    assert caps.describe(_qa("supabase"), browser=True)["fixture readiness"] is False


def test_declared_full_stack_capability_without_probe_is_unverified_with_remedy() -> None:
    report = caps.assess(_qa("full-stack", fixtures="make seed"), "claude-cloud", (), browser=True)
    assert {capability.status for capability in report} == {caps.UNVERIFIED}
    for capability in report:
        assert capability.remedy, capability.name
        assert not capability.verified


def test_measured_unavailable_unverified_and_inapplicable_stay_distinct() -> None:
    probes = (
        caps.Probe("app services", True, "doctor ok"),
        caps.Probe("isolated datastore", False, "connection refused"),
    )
    report = _by_name(caps.assess(_qa("supabase"), "cursor-cloud", probes, browser=True))
    assert report["app services"].status == caps.MEASURED
    assert report["app services"].verified
    assert report["app services"].remedy is None
    assert report["isolated datastore"].status == caps.UNAVAILABLE
    assert report["isolated datastore"].detail == "connection refused"
    assert report["isolated datastore"].remedy
    assert report["browser diagnostics"].status == caps.UNVERIFIED
    assert report["fixture readiness"].status == caps.INAPPLICABLE
    assert len({caps.MEASURED, caps.UNAVAILABLE, caps.UNVERIFIED, caps.INAPPLICABLE}) == 4


@pytest.mark.parametrize("success_first", [True, False], ids=["success-first", "failure-first"])
def test_conflicting_browser_probes_require_a_fresh_assessment(success_first: bool) -> None:
    qa = _qa("full-stack")
    success = caps.Probe(caps.BROWSER, True, "page opened")
    failure = caps.Probe(caps.BROWSER, False, "browser failed to start")
    probes = (success, failure) if success_first else (failure, success)

    browser = _by_name(caps.assess(qa, "claude-cloud", probes, browser=True))[caps.BROWSER]
    assert not browser.verified
    assert browser.detail == failure.detail
    assert browser.remedy and "qa.lane.base_url" in browser.remedy and "claude-cloud" in browser.remedy

    recheck = _by_name(caps.assess(qa, "claude-cloud", (success,), browser=True))[caps.BROWSER]
    assert recheck.verified
    assert recheck.remedy is None


def test_probe_for_inapplicable_capability_stays_inapplicable() -> None:
    probes = (caps.Probe("isolated datastore", True, "ok"),)
    report = _by_name(caps.assess(_qa("none"), "local-docker", probes, browser=False))
    assert report["isolated datastore"].status == caps.INAPPLICABLE


def test_successful_evidence_write_proves_only_artifacts() -> None:
    checks = (
        Check("project", True, "/srv/evidence"),
        Check("runner", True, "claude-cloud 1.0"),
        Check("evidence root", True, "/srv/evidence"),
        Check("evidence write", True, "/srv/evidence/x/result.json"),
    )
    report = _by_name(
        caps.assess(_qa("full-stack", fixtures="make seed"), "claude-cloud", caps.from_smoke(checks), browser=True)
    )
    assert report["artifacts"].status == caps.MEASURED
    for name in CAPABILITIES - {"artifacts"}:
        assert report[name].status == caps.UNVERIFIED, name


def test_failed_evidence_write_marks_artifacts_unavailable() -> None:
    checks = (Check("evidence write", False, "permission denied: /srv/evidence"),)
    report = _by_name(caps.assess(_qa("none"), "claude-cloud", caps.from_smoke(checks), browser=False))
    assert report["artifacts"].status == caps.UNAVAILABLE
    assert "orch qa smoke" in (report["artifacts"].remedy or "")


def test_skipped_smoke_check_is_not_a_probe() -> None:
    checks = (Check("evidence write", False, "skipped (evidence root failed)"),)
    assert caps.from_smoke(checks) == ()


def test_unknown_runner_or_capability_is_rejected() -> None:
    with pytest.raises(ValueError):
        caps.assess(_qa("none"), "laptop", (), browser=False)
    with pytest.raises(ValueError):
        caps.assess(_qa("none"), "claude-cloud", (caps.Probe("gpu", True, ""),), browser=False)


@pytest.mark.parametrize("runner", QA_RUNNERS)
def test_assessment_holds_no_credential_values(
    runner: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = "sk-live-do-not-store"
    monkeypatch.setenv("EXAMPLE_API_KEY", secret)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    qa = _qa("full-stack", fixtures="make seed", secrets=("EXAMPLE_API_KEY",))
    report = caps.assess(qa, runner, (caps.Probe("app services", True, "doctor ok"),), browser=True)
    assert secret not in repr(report)
    assert all(secret not in str(dataclasses.asdict(capability)) for capability in report)
    assert list(tmp_path.iterdir()) == []
