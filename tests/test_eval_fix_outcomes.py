from dataclasses import FrozenInstanceError, replace
from datetime import datetime
from itertools import permutations

import pytest

from lib.eval_fix_outcomes import HandoffRecord, link_review_returns
from lib.handoff import format_header

A, B, C = (letter * 40 for letter in "abc")


def ready(at, head=B):
    header = format_header({"kind": "ready", "from": "build-bot", "role": "builder", "head": head})
    return HandoffRecord("Org/Repo", 1, str(at), at, header)


def review(at, verdict="APPROVE", head=B, round="2/3", **fields):
    header = {"kind": "verdict", "from": "review-bot", "role": "reviewer", "verdict": verdict, **fields}
    if head:
        header["head"] = head
    if round:
        header["round"] = round
    return HandoffRecord("org/repo", 1, str(at), at, format_header(header, visible=True))


REVISE = review(1, "REVISE", A, "1/3")


def test_join_matrix_next_matching_review_can_start_another_return():
    second = review(4, "REVISE", B[:8], repeat="f-1")
    records = [REVISE, ready(2), review(3, head=C), second, ready(5, C[:9]), review(6, head=C, round="3")]
    result = link_review_returns(records, cutoff=7)
    assert result.total_returns == result.eligible_returns == 2
    first, last = result.linked
    assert (first.revise, first.ready, first.review, first.reviewed_head) == (REVISE, ready(2), second, B)
    assert (last.revise, last.ready, last.review, last.reviewed_head) == (second, records[4], records[5], C)
    assert result.unmatched == result.superseded == result.ambiguous == result.right_censored == 0


@pytest.mark.parametrize(("records", "status"), [
    ([review(1, "REVISE", None), ready(2), review(3, round="3")], "unmatched"),
    ([REVISE, review(2), ready(3), review(4)], "unmatched"),
    ([REVISE, ready(2), review(3, head=C)], "unmatched"),
    ([REVISE, ready(2), review(3, "BLOCKED", None)], "unmatched"),
    ([review(1, "REVISE", A, "3"), ready(2), review(3)], "unmatched"),
    ([REVISE, review(2, head=A, round="1"), ready(3)], "superseded"),
    ([REVISE, ready(2), review(3, round="1")], "superseded"),
    ([REVISE, ready(2), ready(3, C), review(4, head=C)], "superseded"),
    ([REVISE, ready(2), review(3), review(4, "BLOCKED", round="2")], "ambiguous"),
    ([REVISE, replace(ready(2), created_at=1), review(3)], "ambiguous"),
    ([replace(REVISE, comment_id="later"), replace(ready(2), created_at=1)], "ambiguous"),
    ([REVISE, ready(2), replace(review(3), created_at=2)], "ambiguous"),
    ([REVISE, ready(2), review(3), replace(ready(4), created_at=3)], "ambiguous"),
    ([REVISE, ready(2, B[:7]), review(3), ready(4, B[:7] + "f" * 33)], "ambiguous"),
    ([REVISE], "right_censored"),
    ([REVISE, ready(2)], "right_censored"),
])
def test_join_matrix_exclusions(records, status):
    result = link_review_returns(records, cutoff=10)
    assert result.total_returns == 1
    assert result.linked == ()
    assert getattr(result, status) == 1
    assert result == link_review_returns(reversed(records * 2), cutoff=10)


def test_join_matrix_only_eligible_headers_on_the_same_project_and_pr():
    records = [
        REVISE, replace(ready(2), eligible=False), replace(ready(3), pr=2),
        replace(ready(4), project="org/other"), review(5, "REVISE", check="qa-evidence"),
        replace(ready(6), body="Quoted example\n" + ready(6).body),
        replace(ready(7), body=ready(7).body.replace("role=builder", "role=reviewer")),
        replace(ready(8), project=" ORG/REPO "), review(9, check="qa-evidence"),
        replace(review(10, "REVISE"), eligible=False), review(11, "REVISE", role="builder"),
        review(12, "BLOCKED", round=None),
    ]
    result = link_review_returns(records, cutoff=13)
    assert result.total_returns == result.eligible_returns == 1
    assert result.linked[0].ready.comment_id == "8"
    assert result.linked[0].ready.project == "org/repo"
    assert result.linked[0].review == records[-1]


def test_join_matrix_cutoff_hides_future_events_and_prefix_collisions():
    records = [REVISE, ready(2, B[:7]), review("1970-01-01T00:00:03Z"),
               ready(4, B[:7] + "a" * 33), review(5, "REVISE")]
    assert link_review_returns(records, cutoff=1).total_returns == 0
    assert link_review_returns(records, cutoff=2).right_censored == 1
    assert link_review_returns(records, cutoff="1970-01-01T00:00:03+00:00").right_censored == 1
    result = link_review_returns(records, cutoff=4)
    assert result.total_returns == result.eligible_returns == 1
    assert result.linked[0].reviewed_head == B


@pytest.mark.parametrize("invalid", [True, float("nan"), float("inf"), datetime(2026, 1, 1), "2026-01-01T00:00:00",
                                     "2026-01-01T00:00:00+02:00", "10", "bad"])
def test_join_matrix_rejects_invalid_utc_times(invalid):
    with pytest.raises(ValueError):
        link_review_returns([], cutoff=invalid)
    with pytest.raises(ValueError):
        link_review_returns([replace(REVISE, created_at=invalid)], cutoff=10)


def test_join_matrix_frozen_records_and_canonical_identity():
    with pytest.raises(FrozenInstanceError):
        REVISE.pr = 2
    records = [REVISE, ready(2), review(3)]
    other = [replace(record, project="other/repo") for record in records]
    result = link_review_returns(records + other, cutoff=4)
    assert [link.revise.project for link in result.linked] == ["org/repo", "other/repo"]
    for order in permutations(records):
        assert link_review_returns([*other, *order, *records], cutoff=4) == result
    for conflict in (ready(2, C), replace(ready(2), eligible=False), replace(ready(2), created_at=3)):
        with pytest.raises(ValueError, match="conflicting"):
            link_review_returns([*records, conflict], cutoff=4)


def test_join_matrix_counts_each_return_once_across_prs():
    histories = [
        [REVISE, ready(2), review(3)],
        [REVISE, ready(2), review(3, head=C)],
        [REVISE, ready(2), ready(3)],
        [REVISE, ready(2), review(3), review(4)],
        [REVISE, ready(2)],
        [REVISE],
    ]
    records = [replace(item, pr=pr) for pr, history in enumerate(histories, 1) for item in history]
    result = link_review_returns(reversed(records * 2), cutoff=5)
    assert result.total_returns == 6
    assert result.eligible_returns == result.unmatched == result.superseded == result.ambiguous == 1
    assert result.right_censored == 2
