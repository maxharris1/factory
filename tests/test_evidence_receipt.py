from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt, read_record, to_record, verify
from lib.intent_snapshot import freeze
from lib.qa_storage import LIVE_DIR, DownloadLink, lane_prefix

HEAD = "ab" * 20
OUTPUT = b"test_save PASSED\n1 passed\n"
SIGNED_URL = "https://store.invalid/frame.png?X-Amz-Signature=private-value"
STILLS = Path(__file__).resolve().parents[1] / "docs/design/mission-control/live-qa/stills"
CRITERIA = CriteriaEvidence(
    issue_key="4899",
    issue_url=None,
    source="issue",
    source_url=None,
    text="",
    criteria=(Criterion("ac-1", "Save succeeds"), Criterion("ac-2", "Show the saved state")),
    cut=None,
    qa_criteria=("ac-2",),
)
INTENT = freeze(CRITERIA)
REVIEW, LIVE = INTENT.requirements


@pytest.fixture
def result():
    return EvidenceReceipt(
        issue_key=INTENT.issue_key,
        intent_revision=INTENT.revision,
        requirement_id=REVIEW.id,
        tested_head=HEAD,
        claim="Save succeeds",
        observation="test_save passed",
        environment="Linux, Python 3.12",
        kind="test-result",
        object_key="review/job-31/pytest.txt",
        sha256=hashlib.sha256(OUTPUT).hexdigest(),
        expires_at=None,
    )


class TestVerification:
    def test_resolves_stable_criterion_and_artifact_after_renumbering(self, result):
        criteria = (Criterion("ac-1", LIVE.outcome), Criterion("ac-2", REVIEW.outcome))
        reordered = freeze(replace(CRITERIA, criteria=criteria, qa_criteria=("ac-1",)))
        objects = {result.object_key: OUTPUT}
        check = verify(result, snapshot=reordered, head=HEAD, fetch=objects.get, now=10)

        assert check.status == "verified"
        assert check.requirement == replace(REVIEW, ac="ac-2")
        assert check.receipt.object_key == result.object_key
        assert check.receipt.sha256 == hashlib.sha256(OUTPUT).hexdigest()

    def test_wrong_revision_or_criterion_never_fetches(self, result):
        changed = freeze(CRITERIA, exclusions=("No edits",))
        for snapshot, head, status in (
            (INTENT, "ac" * 20, "wrong-revision"),
            (changed, HEAD, "wrong-revision"),
            (replace(INTENT, issue_key="4900"), HEAD, "wrong-criterion"),
            (replace(INTENT, requirements=(LIVE,)), HEAD, "wrong-criterion"),
        ):
            check = verify(result, snapshot=snapshot, head=head, fetch=pytest.fail, now=10)
            assert check.status == status
            assert check.receipt is None

    def test_expired_at_retention_boundary(self, result):
        expired = replace(result, expires_at=10)
        assert verify(expired, snapshot=INTENT, head=HEAD, fetch=pytest.fail, now=10).status == "expired"

    def test_absent_receipt_or_object(self, result):
        for receipt in (None, result):
            objects = {"other/job/pytest.txt": OUTPUT}
            assert verify(receipt, snapshot=INTENT, head=HEAD, fetch=objects.get, now=10).status == "absent"

    @pytest.mark.parametrize("content", [b"test_save FAILED", b""])
    def test_digest_mismatch(self, result, content):
        objects = {result.object_key: content}
        check = verify(result, snapshot=INTENT, head=HEAD, fetch=objects.get, now=10)
        assert check.status == "digest-mismatch"
        assert check.receipt is None


class TestPersistence:
    def test_review_result_round_trip_without_log(self, result):
        encoded = json.dumps(to_record(result))
        assert "1 passed" not in encoded
        restored = read_record(json.loads(encoded))
        assert restored == result
        check = verify(restored, snapshot=INTENT, head=HEAD, fetch={result.object_key: OUTPUT}.get, now=10)
        assert check.requirement.owner == "review"

    def test_live_screenshot_round_trip_without_download_link(self, result):
        key = lane_prefix("o/factory", "ab12" * 8, 1) + LIVE_DIR + "s-1.png"
        link = DownloadLink(key, expires_s=60, url=SIGNED_URL)
        image = (STILLS / "QaLane.png").read_bytes()
        screenshot = replace(
            result,
            requirement_id=LIVE.id,
            claim="Show the saved state",
            observation="Saved state visible",
            environment="Chromium 1280x720",
            kind="screenshot",
            object_key=link.key,
            sha256=hashlib.sha256(image).hexdigest(),
            expires_at=3600,
        )
        encoded = json.dumps(to_record(screenshot))
        assert key in encoded
        assert "private-value" not in encoded
        restored = read_record(json.loads(encoded))
        assert restored == screenshot
        check = verify(restored, snapshot=INTENT, head=HEAD, fetch={key: image}.get, now=61)
        assert check.status == "verified"
        assert check.requirement == LIVE

    @pytest.mark.parametrize(("field", "value"), [
        ("object_key", SIGNED_URL),
        ("object_key", "qa/live/s-1.png?X-Amz-Signature=private-value"),
        ("object_key", "qa/../live/frame.png"),
        ("object_key", "qa/ghp_" + "a" * 24 + "/frame.png"),
        ("issue_key", "token=private-value"),
        ("claim", "See " + SIGNED_URL),
        ("claim", "See //store.invalid/frame?sig=private-value"),
        ("observation", "frame.png?sig=private-value"),
        ("observation", "Authorization: Bearer private-value"),
        ("environment", "API_KEY=private-value"),
        ("tested_head", HEAD[:8]),
        ("sha256", "abc"),
        ("expires_at", True),
        ("kind", "unknown"),
        ("observation", ""),
    ])
    def test_rejects_unsafe_or_invalid_metadata_on_write_and_read(self, result, field, value):
        with pytest.raises(ValueError) as caught:
            replace(result, **{field: value})
        assert "private-value" not in str(caught.value)
        with pytest.raises(ValueError):
            read_record({**to_record(result), field: value})

    @pytest.mark.parametrize("extra", [{"version": 2}, {"url": SIGNED_URL}])
    def test_rejects_unknown_records(self, result, extra):
        with pytest.raises(ValueError):
            read_record({**to_record(result), **extra})

    def test_missing_expiry_field_cannot_extend_retention(self, result):
        record = to_record(replace(result, expires_at=10))
        del record["expires_at"]
        with pytest.raises(ValueError):
            read_record(record)

    def test_download_link_cannot_be_serialized_as_a_receipt(self, result):
        with pytest.raises(TypeError):
            to_record(DownloadLink(result.object_key, expires_s=60, url=SIGNED_URL))
