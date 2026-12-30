import logging
import traceback
from dataclasses import replace
from typing import get_args

import pytest

from lib import release_coordination
from lib.contract_packet import (
    VERSIONS, bind_private_record, check_binding, export_packet, generate_synthetic_example, verify_packet,
)
from lib.release_coordination import (
    COORDINATION_REASON_CODES, CoordinationReasonCode, CoordinationRefused, TrustedSource, check_side_source,
    trusted_source,
)
from lib.verified_dependency import evaluate_verified_dependency, verify_review_target
from tests.test_verified_dependency import GOOD, NOW, POLICY, PR, TRACKER

PACKET = export_packet(generate_synthetic_example("issue-state", seed=1), contract="issue-state")
EVIDENCE = b"private-evidence-body"
CONSUMER = "consumer-tracker"
OTHER_REPO = "other-owner/other-synthetic"
MALFORMED_REPO = "private-sentinel not a slug"
PIN = evaluate_verified_dependency(POLICY, GOOD, now=NOW)
RECORD = bind_private_record(
    PACKET, EVIDENCE, source_repo=PR.repo, source_revision=PR.head_sha, consumer=CONSUMER,
)


def check(record=RECORD, pin=PIN, evidence=EVIDENCE):
    return check_side_source(record, PACKET, evidence, consumer=CONSUMER, pin=pin)


def test_reason_codes_closed():
    assert COORDINATION_REASON_CODES == frozenset(get_args(CoordinationReasonCode)) == {
        "pin-missing", "pin-unsatisfied", "pin-stale", "binding-refused", "source-mismatch",
    }


def test_different_repo_identical_sha_refused_without_source_details(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    trusted = check()
    assert trusted == TrustedSource("org/repo", PR.head_sha)
    assert repr(trusted) == "TrustedSource()"
    assert check(replace(RECORD, source_repo="ORG/repo")) == trusted

    changed = replace(RECORD, source_repo=OTHER_REPO)
    check_binding(changed, PACKET, EVIDENCE, source_revision=PR.head_sha, consumer=CONSUMER)
    sentinels = (
        PR.repo, OTHER_REPO, MALFORMED_REPO, PR.head_sha, PIN.artifact_digest,
        RECORD.packet_digest, RECORD.evidence_sha256, CONSUMER,
    )
    for reason, record, evidence in (
        ("source-mismatch", changed, EVIDENCE),
        ("source-mismatch", replace(RECORD, source_repo=MALFORMED_REPO), EVIDENCE),
        ("binding-refused", RECORD, b"other-evidence"),
        ("binding-refused", replace(RECORD, source_revision="c" * 40), EVIDENCE),
    ):
        with pytest.raises(CoordinationRefused) as refused:
            check(record, evidence=evidence)
        exc = refused.value
        assert exc.reason == reason and exc.args == (reason,)
        assert exc.__cause__ is None and exc.__context__ is None
        surfaces = (str(exc), repr(exc), "".join(traceback.format_exception(exc)))
        assert not [s for s in sentinels for surface in surfaces if s.lower() in surface.lower()]
    assert caplog.text == "" and capsys.readouterr() == ("", "")
    assert verify_packet(PACKET).keys() == VERSIONS[1].top_level_fields


UNAPPROVED = evaluate_verified_dependency(
    POLICY, replace(GOOD, reviews=replace(GOOD.reviews, reviews=())), now=NOW,
)
STALE_READ = evaluate_verified_dependency(POLICY, GOOD, now=NOW + 10_000)
MOVED_HEAD = evaluate_verified_dependency(replace(POLICY, expected_source_sha="c" * 40), GOOD, now=NOW)


@pytest.mark.parametrize("reason,pin", [
    pytest.param("pin-missing", None, id="missing"),
    pytest.param("pin-missing", RECORD, id="record-as-pin"),
    pytest.param("pin-unsatisfied", UNAPPROVED, id="unapproved"),
    pytest.param("pin-unsatisfied", replace(PIN, satisfied=1), id="truthy-satisfied"),
    pytest.param("pin-stale", STALE_READ, id="stale-read"),
    pytest.param("pin-stale", MOVED_HEAD, id="moved-head"),
    pytest.param("pin-stale", verify_review_target(POLICY, TRACKER, PR, now=NOW), id="review-target-only"),
    pytest.param("pin-stale", replace(PIN, reason_code="moved-base"), id="satisfied-with-reason"),
    pytest.param("pin-stale", replace(PIN, source_sha="c" * 40), id="source-sha-replaced"),
    pytest.param("pin-stale", replace(PIN, artifact_digest=None), id="no-artifact-digest"),
    pytest.param(
        "pin-stale",
        replace(PIN, source_sha="main", verified_policy=replace(POLICY, expected_source_sha="main")),
        id="partial-sha",
    ),
    pytest.param("pin-stale", replace(PIN, verified_policy=replace(POLICY, expected_pr_repo=" ")), id="blank-repo"),
    pytest.param("pin-stale", replace(PIN, verified_policy=replace(POLICY, expected_pr_repo=None)), id="no-repo"),
])
def test_source_check_requires_satisfied_pin(monkeypatch, reason, pin):
    check_binding(RECORD, PACKET, EVIDENCE, source_revision=RECORD.source_revision, consumer=CONSUMER)
    assert isinstance(check(), TrustedSource)
    calls = []
    monkeypatch.setattr(release_coordination, "check_binding", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(CoordinationRefused) as refused:
        check(pin=pin)
    assert refused.value.reason == reason and refused.value.__context__ is None
    assert calls == []
    with pytest.raises(CoordinationRefused, match=f"^{reason}$"):
        trusted_source(pin)
