from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from lib.ticket_chains import tree_chains, tree_tickets

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=NY).timestamp()


def _item(
    issue: str = "100",
    *,
    repo: str = "maxharris1/factory",
    tracker: str = "github",
    title: str = "feat(dashboard): Add tree view",
    state: str = "eligible",
    depends_on: list[list[str]] | None = None,
    split_parent: str | None = None,
    ticket_type: str | None = None,
) -> dict:
    return {
        "repo": repo,
        "issue": issue,
        "tracker": tracker,
        "title": title,
        "state": state,
        "depends_on": depends_on,
        "split_parent": split_parent,
        "ticket_type": ticket_type,
    }


def _row(
    ticket_id: str = "200",
    *,
    repo: str = "maxharris1/factory",
    source: str | None = "#100",
    pr: str | None = "200",
    tracker: str = "github",
    state: str = "building",
    shipped_at: float | None = None,
    shipped_how: str | None = None,
    wait: dict | None = None,
    title: str | None = None,
) -> dict:
    row: dict = {
        "repo": repo,
        "ticket_id": ticket_id,
        "source": source,
        "pr": pr,
        "tracker": tracker,
        "state": state,
        "shipped_at": shipped_at,
        "shipped_how": shipped_how,
        "wait": wait,
    }
    if title is not None:
        row["title"] = title
    return row


def _filing(
    ticket_id: str = "200",
    issue_number: int | None = 300,
    *,
    repo: str = "maxharris1/factory",
    status: str = "filed",
) -> dict:
    return {"repo": repo, "ticket_id": ticket_id, "issue_number": issue_number, "status": status}


def _shipped(ticket_id: str, source: str, *, days_ago: int) -> dict:
    shipped_at = datetime(2026, 12, 14 - days_ago, 12, 0, tzinfo=NY).timestamp()
    return _row(
        ticket_id,
        source=source,
        pr=ticket_id,
        state="merged",
        shipped_at=shipped_at,
        shipped_how="merged",
    )


class TestState:
    def test_done_when_row_has_shipped_how(self) -> None:
        result = tree_tickets(
            [_item("10", state="done")],
            [_row("110", source="#10", pr="110", state="merged", shipped_at=NOW, shipped_how="merged")],
            [],
            now=NOW,
        )
        assert [t["state"] for t in result] == ["done"]
        assert result[0]["leftover"] is False

    def test_done_takes_precedence_over_wait_and_refused_intake(self) -> None:
        result = tree_tickets(
            [_item("10", state="refused-intake")],
            [
                _row(
                    "110",
                    source="#10",
                    pr="110",
                    state="handed-off",
                    shipped_at=NOW,
                    shipped_how="handed-off",
                    wait={"why": "questions"},
                )
            ],
            [],
            now=NOW,
        )
        assert [t["state"] for t in result] == ["done"]

    def test_needs_you_from_row_wait_or_refused_intake(self) -> None:
        result = tree_tickets(
            [
                _item("10", state="done"),
                _item("11", state="refused-intake"),
            ],
            [
                _row("110", source="#10", pr="110", state="questions", wait={"why": "questions"}),
            ],
            [],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        assert by_key["maxharris1/factory#10"]["state"] == "needs-you"
        assert by_key["maxharris1/factory#11"]["state"] == "needs-you"

    @pytest.mark.parametrize("feeder_state", ["eligible", "waiting-capacity", "waiting-blocked"])
    def test_waiting_only_when_no_row(self, feeder_state: str) -> None:
        untracked = tree_tickets([_item("10", state=feeder_state)], [], [], now=NOW)
        assert [t["state"] for t in untracked] == ["waiting"]

        tracked = tree_tickets(
            [_item("10", state=feeder_state)],
            [_row("110", source="#10", pr="110", state="building")],
            [],
            now=NOW,
        )
        assert [t["state"] for t in tracked] == ["progress"]

    @pytest.mark.parametrize("feeder_state", ["feeding", "error", "fed", "done"])
    def test_progress_for_active_feeder_states_without_row(self, feeder_state: str) -> None:
        result = tree_tickets([_item("10", state=feeder_state)], [], [], now=NOW)
        assert [t["state"] for t in result] == ["progress"]

    def test_progress_for_tracked_row_without_item(self) -> None:
        result = tree_tickets(
            [],
            [_row("110", source="#10", pr="110", state="reviewing", title="fix(poller): retry once")],
            [],
            now=NOW,
        )
        assert len(result) == 1
        assert result[0]["state"] == "progress"
        assert result[0]["title"] == "retry once"
        assert result[0]["type"] == "bug fix"


class TestExclusions:
    def test_abandoned_row_excluded_even_with_active_item(self) -> None:
        result = tree_tickets(
            [_item("10", state="done")],
            [_row("110", source="#10", pr="110", state="abandoned")],
            [],
            now=NOW,
        )
        assert result == []

    @pytest.mark.parametrize("feeder_state", ["abandoned", "closed"])
    def test_abandoned_or_closed_item_without_shipped_row_excluded(self, feeder_state: str) -> None:
        assert tree_tickets([_item("10", state=feeder_state)], [], [], now=NOW) == []
        assert (
            tree_tickets(
                [_item("10", state=feeder_state)],
                [_row("110", source="#10", pr="110", state="building", shipped_how=None)],
                [],
                now=NOW,
            )
            == []
        )

    @pytest.mark.parametrize("feeder_state", ["abandoned", "closed"])
    def test_abandoned_or_closed_item_with_shipped_row_kept_as_done(self, feeder_state: str) -> None:
        result = tree_tickets(
            [_item("10", state=feeder_state)],
            [_row("110", source="#10", pr="110", state="merged", shipped_at=NOW, shipped_how="merged")],
            [],
            now=NOW,
        )
        assert len(result) == 1
        assert result[0]["state"] == "done"

    def test_replacement_active_row_wins_over_abandoned_row(self) -> None:
        result = tree_tickets(
            [_item("10", state="done")],
            [
                _row("110", source="#10", pr="110", state="abandoned"),
                _row("111", source="#10", pr="111", state="building"),
            ],
            [],
            now=NOW,
        )
        assert len(result) == 1
        assert result[0]["state"] == "progress"
        assert result[0]["address"] == "maxharris1/factory#111"


class TestTypeAndTitle:
    @pytest.mark.parametrize(
        ("ticket_type", "expected"),
        [
            ("feature", "feature"),
            ("bug-fix", "bug fix"),
            ("refactoring", "refactor"),
            ("perf-issue", "perf"),
        ],
    )
    def test_ticket_type_mapping_overrides_title_prefix(
        self, ticket_type: str, expected: str
    ) -> None:
        result = tree_tickets(
            [_item("10", ticket_type=ticket_type, title="docs(readme): Misleading prefix")],
            [],
            [],
            now=NOW,
        )
        assert result[0]["type"] == expected
        assert result[0]["title"] == "Misleading prefix"

    @pytest.mark.parametrize(
        ("raw_title", "expected_type", "expected_title"),
        [
            ("feat(dashboard): Tree ticket model", "feature", "Tree ticket model"),
            ("feat: Simple feature", "feature", "Simple feature"),
            ("fix(feeder/store)!: Handle null column", "bug fix", "Handle null column"),
            ("refactor(api): Drop dead wrapper", "refactor", "Drop dead wrapper"),
            ("perf: Cache parsed chart", "perf", "Cache parsed chart"),
            ("docs(design): Tree view reference", "docs", "Tree view reference"),
            ("chore(deps): Bump ruff", None, "Bump ruff"),
            ("test(chains): Add unit tests", None, "Add unit tests"),
            ("Plain ticket without prefix", None, "Plain ticket without prefix"),
            ("Fix the parser without colon", None, "Fix the parser without colon"),
            ("FEAT(UI): Uppercase prefix", "feature", "Uppercase prefix"),
            ("", None, ""),
        ],
    )
    def test_title_prefix_inference_and_stripping(
        self, raw_title: str, expected_type: str | None, expected_title: str
    ) -> None:
        result = tree_tickets([_item("10", title=raw_title, ticket_type=None)], [], [], now=NOW)
        assert result[0]["type"] == expected_type
        assert result[0]["title"] == expected_title

    def test_title_capped_at_120_chars_after_prefix_stripped(self) -> None:
        exact_120 = "a" * 120
        too_long = "b" * 150
        result = tree_tickets(
            [
                _item("10", title=f"feat(dashboard): {exact_120}"),
                _item("11", title=f"fix(dashboard): {too_long}"),
            ],
            [],
            [],
            now=NOW,
        )
        assert result[0]["title"] == exact_120
        assert len(result[1]["title"]) == 120
        assert result[1]["title"].startswith("b" * 119)


class TestIdentityAndJoin:
    def test_github_tracked_and_untracked_identity(self) -> None:
        result = tree_tickets(
            [
                _item("4464", repo="maxharris1/factory", state="done"),
                _item("4465", repo="maxharris1/factory", state="eligible"),
            ],
            [
                _row("4490", repo="MaxHarris1/Factory", source="#4464", pr="4490", state="building"),
            ],
            [],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        tracked = by_key["MaxHarris1/Factory#4464"]
        assert tracked["label"] == "Factory#4464"
        assert tracked["address"] == "MaxHarris1/Factory#4490"

        untracked = by_key["maxharris1/factory#4465"]
        assert untracked["label"] == "factory#4465"
        assert untracked["address"] == "maxharris1/factory#4465"

    def test_row_joins_by_ticket_id_when_source_is_none(self) -> None:
        result = tree_tickets(
            [_item("500", state="eligible", title="feat(core): Direct PR")],
            [_row("500", source=None, pr="500", state="building")],
            [],
            now=NOW,
        )
        assert len(result) == 1
        assert result[0]["key"] == "maxharris1/factory#500"
        assert result[0]["address"] == "maxharris1/factory#500"
        assert result[0]["state"] == "progress"
        assert result[0]["title"] == "Direct PR"

    def test_row_with_source_does_not_join_item_matching_ticket_id(self) -> None:
        result = tree_tickets(
            [
                _item("100", state="done", title="feat: Issue 100"),
                _item("200", state="eligible", title="feat: Issue 200"),
            ],
            [_row("200", source="#100", pr="200", state="building")],
            [],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        assert by_key["maxharris1/factory#100"]["address"] == "maxharris1/factory#200"
        assert by_key["maxharris1/factory#100"]["state"] == "progress"
        assert by_key["maxharris1/factory#200"]["address"] == "maxharris1/factory#200"
        assert by_key["maxharris1/factory#200"]["state"] == "waiting"

    def test_linear_identity(self) -> None:
        result = tree_tickets(
            [
                _item("AUT-2284", repo="owner/app", tracker="linear", state="done"),
                _item("AUT-2285", repo="owner/app", tracker="linear", state="eligible"),
            ],
            [
                _row(
                    "AUT-2284",
                    repo="Owner/App",
                    source="AUT-2284",
                    pr="77",
                    tracker="linear",
                    state="reviewing",
                ),
            ],
            [],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        assert by_key["Owner/App#AUT-2284"]["label"] == "AUT-2284"
        assert by_key["Owner/App#AUT-2284"]["address"] == "Owner/App#AUT-2284"
        assert by_key["owner/app#AUT-2285"]["label"] == "AUT-2285"
        assert by_key["owner/app#AUT-2285"]["address"] == "owner/app#AUT-2285"


class TestDependsOnAndDoneDaysAgo:
    def test_depends_on_resolves_pr_and_drops_self_and_unreturned(self) -> None:
        result = tree_tickets(
            [
                _item("10", repo="maxharris1/factory", state="done"),
                _item("11", repo="maxharris1/factory", state="abandoned"),
                _item("AUT-5", repo="owner/app", tracker="linear", state="done"),
                _item(
                    "12",
                    repo="maxharris1/factory",
                    state="waiting-blocked",
                    depends_on=[
                        ["github", "maxharris1/factory", "110"],
                        ["github", "maxharris1/factory", "10"],
                        ["github", "maxharris1/factory", "11"],
                        ["github", "maxharris1/factory", "999"],
                        ["github", "maxharris1/factory", "12"],
                        ["github", "maxharris1/factory", "112"],
                        ["github", "owner/app", "88"],
                    ],
                ),
                _item(
                    "AUT-6",
                    repo="owner/app",
                    tracker="linear",
                    state="waiting-blocked",
                    depends_on=[["linear", "owner/app", "AUT-5"]],
                ),
            ],
            [
                _row("110", repo="MaxHarris1/Factory", source="#10", pr="110", state="merged", shipped_at=NOW, shipped_how="merged"),
                _row("112", repo="maxharris1/factory", source="#12", pr="112", state="building"),
                _row("AUT-5", repo="Owner/App", source="AUT-5", pr="88", tracker="linear", state="building"),
            ],
            [],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        assert "maxharris1/factory#11" not in by_key
        assert by_key["maxharris1/factory#12"]["depends_on"] == [
            "MaxHarris1/Factory#10",
            "Owner/App#AUT-5",
        ]
        assert by_key["owner/app#AUT-6"]["depends_on"] == ["Owner/App#AUT-5"]

    def test_empty_inputs_return_empty_list(self) -> None:
        assert tree_tickets([], [], [], now=NOW) == []

    def test_depends_on_resolves_github_ticket_id_when_pr_field_is_none(self) -> None:
        result = tree_tickets(
            [
                _item("10", state="done"),
                _item("11", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "210"]]),
            ],
            [_row("210", source="#10", pr=None, state="building")],
            [],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        assert by_key["maxharris1/factory#11"]["depends_on"] == ["maxharris1/factory#10"]

    @pytest.mark.parametrize("reverse_rows", [False, True])
    def test_depends_on_resolves_any_non_abandoned_pr_for_same_issue(self, reverse_rows: bool) -> None:
        items = [
            _item("10", state="done"),
            _item("12", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "110"]]),
            _item("13", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "111"]]),
            _item(
                "14",
                state="waiting-blocked",
                depends_on=[
                    ["github", "maxharris1/factory", "110"],
                    ["github", "maxharris1/factory", "111"],
                ],
            ),
            _item("15", state="waiting-blocked", depends_on=[["github", "owner/app", "88"]]),
            _item("AUT-5", repo="owner/app", tracker="linear", state="done"),
        ]
        rows = [
            _row("110", source="#10", pr="110", state="building"),
            _row("111", source="#10", pr="111", state="building"),
            _row("AUT-5", repo="Owner/App", source="AUT-5", pr="88", tracker="linear", state="building"),
            _row("AUT-5-b", repo="Owner/App", source="AUT-5", pr="89", tracker="linear", state="building"),
        ]
        if reverse_rows:
            rows = list(reversed(rows))

        result = tree_tickets(items, rows, [], now=NOW)
        by_key = {t["key"]: t for t in result}
        assert by_key["maxharris1/factory#10"]["address"] == "maxharris1/factory#111"
        assert by_key["maxharris1/factory#12"]["depends_on"] == ["maxharris1/factory#10"]
        assert by_key["maxharris1/factory#13"]["depends_on"] == ["maxharris1/factory#10"]
        assert by_key["maxharris1/factory#14"]["depends_on"] == ["maxharris1/factory#10"]
        assert by_key["maxharris1/factory#15"]["depends_on"] == ["Owner/App#AUT-5"]

    @pytest.mark.parametrize("reverse_rows", [False, True])
    def test_depends_on_ignores_abandoned_pr_when_replacement_row_exists(self, reverse_rows: bool) -> None:
        items = [
            _item("10", state="done"),
            _item("12", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "110"]]),
            _item("13", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "111"]]),
        ]
        rows = [
            _row("110", source="#10", pr="110", state="abandoned"),
            _row("111", source="#10", pr="111", state="building"),
        ]
        if reverse_rows:
            rows = list(reversed(rows))

        result = tree_tickets(items, rows, [], now=NOW)
        by_key = {t["key"]: t for t in result}
        assert by_key["maxharris1/factory#10"]["address"] == "maxharris1/factory#111"
        assert by_key["maxharris1/factory#12"]["depends_on"] == []
        assert by_key["maxharris1/factory#13"]["depends_on"] == ["maxharris1/factory#10"]

    @pytest.mark.parametrize("reverse_rows", [False, True])
    def test_depends_on_resolves_non_preferred_github_ticket_id_when_shipped_row_wins(
        self, reverse_rows: bool
    ) -> None:
        items = [
            _item("10", state="done"),
            _item("12", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "111"]]),
            _item("13", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "110"]]),
        ]
        rows = [
            _row("110", source="#10", pr="110", state="merged", shipped_at=NOW, shipped_how="merged"),
            _row("111", source="#10", pr=None, state="building"),
        ]
        if reverse_rows:
            rows = list(reversed(rows))

        result = tree_tickets(items, rows, [], now=NOW)
        by_key = {t["key"]: t for t in result}
        assert by_key["maxharris1/factory#10"]["state"] == "done"
        assert by_key["maxharris1/factory#10"]["address"] == "maxharris1/factory#110"
        assert by_key["maxharris1/factory#12"]["depends_on"] == ["maxharris1/factory#10"]
        assert by_key["maxharris1/factory#13"]["depends_on"] == ["maxharris1/factory#10"]

    def test_done_days_ago_counts_new_york_calendar_days(self) -> None:
        shipped_late_yesterday = datetime(2026, 12, 13, 23, 50, tzinfo=NY).timestamp()
        just_after_midnight = datetime(2026, 12, 14, 0, 10, tzinfo=NY).timestamp()
        shipped_earlier_today = datetime(2026, 12, 14, 0, 1, tzinfo=NY).timestamp()
        shipped_three_days_ago = datetime(2026, 12, 11, 23, 59, tzinfo=NY).timestamp()

        result = tree_tickets(
            [
                _item("1", state="done"),
                _item("2", state="done"),
                _item("3", state="done"),
                _item("4", state="done"),
                _item("5", state="done"),
            ],
            [
                _row("101", source="#1", pr="101", state="merged", shipped_at=shipped_late_yesterday, shipped_how="merged"),
                _row("102", source="#2", pr="102", state="merged", shipped_at=shipped_earlier_today, shipped_how="merged"),
                _row("103", source="#3", pr="103", state="merged", shipped_at=shipped_three_days_ago, shipped_how="merged"),
                _row("104", source="#4", pr="104", state="merged", shipped_at=None, shipped_how="merged"),
                _row("105", source="#5", pr="105", state="building", shipped_at=shipped_late_yesterday, shipped_how=None),
            ],
            [],
            now=just_after_midnight,
        )
        by_key = {t["key"]: t for t in result}
        assert by_key["maxharris1/factory#1"]["done_days_ago"] == 1
        assert by_key["maxharris1/factory#2"]["done_days_ago"] == 0
        assert by_key["maxharris1/factory#3"]["done_days_ago"] == 3
        assert by_key["maxharris1/factory#4"]["done_days_ago"] is None
        assert by_key["maxharris1/factory#5"]["state"] == "progress"
        assert by_key["maxharris1/factory#5"]["done_days_ago"] is None

    def test_done_days_ago_across_dst_spring_forward(self) -> None:
        shipped = datetime(2026, 3, 8, 1, 30, tzinfo=NY).timestamp()
        next_day_23h_later = datetime(2026, 3, 9, 1, 30, tzinfo=NY).timestamp()
        assert next_day_23h_later - shipped == 23 * 3600

        result = tree_tickets(
            [],
            [_row("10", source="#1", pr="10", state="merged", shipped_at=shipped, shipped_how="merged")],
            [],
            now=next_day_23h_later,
        )
        assert result[0]["done_days_ago"] == 1


class TestSlices:
    def _three_slices(self, slice_rows: list[dict]) -> list[dict]:
        return tree_tickets(
            [
                _item("10", state="split-parent", title="feat(dashboard): Whole tree view"),
                _item("11", state="fed", split_parent="10", title="feat: Slice one"),
                _item("12", state="fed", split_parent="#10", title="feat: Slice two"),
                _item("13", state="eligible", split_parent="10", title="feat: Slice three"),
            ],
            slice_rows,
            [],
            now=NOW,
        )

    def test_parent_returned_once_in_progress_while_a_slice_is_in_progress(self) -> None:
        result = self._three_slices(
            [
                _shipped("111", "#11", days_ago=3),
                _row("112", source="#12", pr="112", state="building"),
            ]
        )
        assert [t["key"] for t in result] == ["maxharris1/factory#10"]
        parent = result[0]
        assert parent["state"] == "progress"
        assert parent["done_days_ago"] is None
        assert parent["address"] == "maxharris1/factory#112"
        assert parent["title"] == "Whole tree view"

    def test_parent_done_with_newest_slice_days_once_all_shipped(self) -> None:
        result = self._three_slices(
            [
                _shipped("111", "#11", days_ago=3),
                _shipped("112", "#12", days_ago=1),
                _shipped("113", "#13", days_ago=2),
            ]
        )
        assert [t["key"] for t in result] == ["maxharris1/factory#10"]
        assert result[0]["state"] == "done"
        assert result[0]["done_days_ago"] == 1
        assert result[0]["address"] == "maxharris1/factory#112"

    def test_needs_you_beats_progress_and_waiting_when_none_progress(self) -> None:
        needs_you = self._three_slices(
            [
                _row("111", source="#11", pr="111", state="questions", wait={"why": "questions"}),
                _row("112", source="#12", pr="112", state="building"),
            ]
        )
        assert needs_you[0]["state"] == "needs-you"

        waiting = tree_tickets(
            [
                _item("11", state="eligible", split_parent="10"),
                _item("12", state="eligible", split_parent="10"),
            ],
            [_shipped("111", "#11", days_ago=0)],
            [],
            now=NOW,
        )
        assert [t["state"] for t in waiting] == ["waiting"]

    def test_parent_without_item_takes_lowest_slice_title_and_type(self) -> None:
        result = tree_tickets(
            [
                _item("12", state="eligible", split_parent="10", title="fix: Later slice"),
                _item("11", state="eligible", split_parent="10", title="perf: First slice"),
            ],
            [],
            [],
            now=NOW,
        )
        assert len(result) == 1
        assert result[0]["key"] == "maxharris1/factory#10"
        assert result[0]["label"] == "factory#10"
        assert result[0]["title"] == "First slice"
        assert result[0]["type"] == "perf"
        assert result[0]["state"] == "waiting"
        assert result[0]["address"] == "maxharris1/factory#11"

    def test_slice_of_a_slice_folds_to_the_top_ticket(self) -> None:
        result = tree_tickets(
            [
                _item("10", state="split-parent"),
                _item("11", state="split-parent", split_parent="10"),
                _item("12", state="fed", split_parent="11"),
            ],
            [_row("112", source="#12", pr="112", state="building")],
            [],
            now=NOW,
        )
        assert [(t["key"], t["state"]) for t in result] == [("maxharris1/factory#10", "progress")]

    @pytest.mark.parametrize(
        "rows",
        [[], [_row("111", source="#11", pr="111", state="abandoned")]],
        ids=["split-again", "auto-split"],
    )
    def test_parent_without_item_takes_title_from_lowest_slice_even_when_split_again(
        self, rows: list[dict]
    ) -> None:
        result = tree_tickets(
            [
                _item("11", state="split-parent", split_parent="10", title="perf: Speed up imports"),
                _item("12", state="eligible", split_parent="10", title="fix: Retry exports"),
                _item("13", state="eligible", split_parent="11", title="feat: Cache reads"),
            ],
            rows,
            [],
            now=NOW,
        )
        assert [(t["key"], t["title"], t["type"]) for t in result] == [
            ("maxharris1/factory#10", "Speed up imports", "perf")
        ]

    def _nested_split(self, extra_rows: list[dict]) -> dict[str, dict]:
        result = tree_tickets(
            [
                _item("5", state="done"),
                _item("10", state="split-parent"),
                _item(
                    "11",
                    state="split-parent",
                    split_parent="10",
                    depends_on=[["github", "maxharris1/factory", "5"]],
                ),
                _item("12", state="fed", split_parent="11"),
                _item("13", state="fed", split_parent="11"),
                _item("14", state="fed", split_parent="10"),
                _item("15", state="fed", split_parent="10"),
                _item("20", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "11"]]),
            ],
            [
                _shipped("112", "#12", days_ago=4),
                _shipped("113", "#13", days_ago=3),
                _shipped("114", "#14", days_ago=2),
                _shipped("115", "#15", days_ago=1),
                *extra_rows,
            ],
            [],
            now=NOW,
        )
        return {t["key"]: t for t in result}

    def test_split_again_slice_takes_its_children_state(self) -> None:
        parent = self._nested_split([])["maxharris1/factory#10"]
        assert parent["state"] == "done"
        assert parent["address"] == "maxharris1/factory#115"
        assert parent["done_days_ago"] == 1

    def test_auto_split_slice_keeps_its_dependencies_in_the_fold(self) -> None:
        by_key = self._nested_split([_row("111", source="#11", pr="111", state="abandoned")])
        assert sorted(by_key) == [
            "maxharris1/factory#10",
            "maxharris1/factory#20",
            "maxharris1/factory#5",
        ]
        assert by_key["maxharris1/factory#10"]["state"] == "done"
        assert by_key["maxharris1/factory#10"]["depends_on"] == ["maxharris1/factory#5"]
        assert by_key["maxharris1/factory#20"]["depends_on"] == ["maxharris1/factory#10"]

    def test_slice_dependencies_fold_into_the_parent(self) -> None:
        result = tree_tickets(
            [
                _item("5", state="done"),
                _item("10", state="split-parent"),
                _item(
                    "11",
                    state="fed",
                    split_parent="10",
                    depends_on=[["github", "maxharris1/factory", "5"]],
                ),
                _item(
                    "12",
                    state="waiting-blocked",
                    split_parent="10",
                    depends_on=[["github", "maxharris1/factory", "111"]],
                ),
                _item("20", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "12"]]),
                _item("21", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "111"]]),
            ],
            [_row("111", source="#11", pr="111", state="building")],
            [],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        assert sorted(by_key) == [
            "maxharris1/factory#10",
            "maxharris1/factory#20",
            "maxharris1/factory#21",
            "maxharris1/factory#5",
        ]
        assert by_key["maxharris1/factory#10"]["depends_on"] == ["maxharris1/factory#5"]
        assert by_key["maxharris1/factory#20"]["depends_on"] == ["maxharris1/factory#10"]
        assert by_key["maxharris1/factory#21"]["depends_on"] == ["maxharris1/factory#10"]


class TestLeftovers:
    def test_filed_leftover_without_item_or_row_is_not_started(self) -> None:
        result = tree_tickets(
            [_item("100", state="done")],
            [_shipped("200", "#100", days_ago=1)],
            [_filing("200", 300, status="filed")],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        leftover = by_key["maxharris1/factory#300"]
        assert leftover["leftover"] is True
        assert leftover["state"] == "not-started"
        assert leftover["title"] == "Fixes left by the review of #100"
        assert leftover["depends_on"] == ["maxharris1/factory#100"]
        assert leftover["address"] == "maxharris1/factory#300"
        assert leftover["label"] == "factory#300"
        assert leftover["done_days_ago"] is None
        assert by_key["maxharris1/factory#100"]["leftover"] is False

    @pytest.mark.parametrize(
        "filing",
        [_filing("200", 300, status="auto_closed"), _filing("200", None, status="filed")],
    )
    def test_auto_closed_or_unnumbered_filing_returns_nothing(self, filing: dict) -> None:
        result = tree_tickets(
            [_item("100", state="done")],
            [_shipped("200", "#100", days_ago=1)],
            [filing],
            now=NOW,
        )
        assert [t["key"] for t in result] == ["maxharris1/factory#100"]

    def test_fed_leftover_takes_its_own_state_once_with_one_source_link(self) -> None:
        result = tree_tickets(
            [
                _item("100", state="done"),
                _item(
                    "300",
                    state="fed",
                    title="fix(review): Address leftovers",
                    depends_on=[["github", "maxharris1/factory", "200"]],
                ),
            ],
            [
                _shipped("200", "#100", days_ago=1),
                _row("400", source="#300", pr="400", state="building"),
            ],
            [_filing("200", 300, status="commented")],
            now=NOW,
        )
        leftovers = [t for t in result if t["key"] == "maxharris1/factory#300"]
        assert len(leftovers) == 1
        leftover = leftovers[0]
        assert leftover["leftover"] is True
        assert leftover["state"] == "progress"
        assert leftover["address"] == "maxharris1/factory#400"
        assert leftover["title"] == "Fixes left by the review of #100"
        assert leftover["depends_on"] == ["maxharris1/factory#100"]

    def test_leftover_of_unreturned_source_has_no_links(self) -> None:
        result = tree_tickets(
            [_item("100", state="abandoned")],
            [_row("200", source="#100", pr="200", state="abandoned")],
            [_filing("200", 300), _filing("999", 301)],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        assert sorted(by_key) == ["maxharris1/factory#300", "maxharris1/factory#301"]
        assert by_key["maxharris1/factory#300"]["depends_on"] == []
        assert by_key["maxharris1/factory#300"]["title"] == "Fixes left by the review of #100"
        assert by_key["maxharris1/factory#301"]["depends_on"] == []
        assert by_key["maxharris1/factory#301"]["state"] == "not-started"

    def test_fed_leftover_of_unreturned_source_drops_its_other_links(self) -> None:
        result = tree_tickets(
            [
                _item("5", state="fed"),
                _item(
                    "60",
                    state="fed",
                    depends_on=[
                        ["github", "maxharris1/factory", "51"],
                        ["github", "maxharris1/factory", "5"],
                    ],
                ),
            ],
            [],
            [_filing("51", 60, status="filed")],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        assert by_key["maxharris1/factory#60"]["leftover"] is True
        assert by_key["maxharris1/factory#60"]["depends_on"] == []

    def test_leftover_of_a_slice_belongs_to_the_parent(self) -> None:
        result = tree_tickets(
            [
                _item("10", state="split-parent"),
                _item("11", state="fed", split_parent="10"),
            ],
            [_shipped("111", "#11", days_ago=0)],
            [_filing("111", 300)],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        assert sorted(by_key) == ["maxharris1/factory#10", "maxharris1/factory#300"]
        assert by_key["maxharris1/factory#300"]["depends_on"] == ["maxharris1/factory#10"]
        assert by_key["maxharris1/factory#300"]["title"] == "Fixes left by the review of #11"


def _ticket(
    issue: str,
    *,
    repo: str = "maxharris1/factory",
    title: str | None = None,
    ticket_type: str | None = "feature",
    state: str = "progress",
    leftover: bool = False,
    depends_on: list[str] | None = None,
    done_days_ago: int | None = None,
    label: str | None = None,
    address: str | None = None,
    extra: dict | None = None,
) -> dict:
    key = f"{repo}#{issue}"
    ticket = {
        "key": key,
        "address": address or key,
        "label": label or f"{repo.rsplit('/', 1)[-1]}#{issue}",
        "title": f"Ticket {issue}" if title is None else title,
        "type": ticket_type,
        "state": state,
        "leftover": leftover,
        "depends_on": list(depends_on or []),
        "done_days_ago": done_days_ago,
    }
    if extra:
        ticket.update(extra)
    return ticket


class TestTreeChainsGrouping:
    def test_joins_tickets_by_depends_on_in_either_direction_and_isolates_unlinked(self) -> None:
        a = _ticket("1", state="done", done_days_ago=1)
        b = _ticket("2", state="progress", depends_on=[a["key"]])
        c = _ticket("3", state="waiting", depends_on=[a["key"]])
        d = _ticket("4", state="waiting", depends_on=[b["key"]])
        e = _ticket("5", state="progress")

        result = tree_chains([d, e, c, b, a])
        assert result["days"] == 2
        assert [[t["key"] for t in ch["tickets"]] for ch in result["chains"]] == [
            [a["key"], b["key"], c["key"], d["key"]],
            [e["key"]],
        ]

    def test_tickets_inside_chain_sorted_lowest_issue_first_numeric_and_linear(self) -> None:
        t100 = _ticket("100", state="waiting", depends_on=["maxharris1/factory#12"])
        t9 = _ticket("9", state="done", done_days_ago=0)
        t12 = _ticket("12", state="progress", depends_on=["maxharris1/factory#9"])

        numeric = tree_chains([t100, t12, t9])
        assert [t["key"] for t in numeric["chains"][0]["tickets"]] == [
            "maxharris1/factory#9",
            "maxharris1/factory#12",
            "maxharris1/factory#100",
        ]

        lin2 = _ticket("AUT-2", repo="owner/app", label="AUT-2", state="progress", depends_on=["owner/app#AUT-10"])
        lin10 = _ticket("AUT-10", repo="owner/app", label="AUT-10", state="done", done_days_ago=0)
        lin_eng = _ticket("ENG-1", repo="owner/app", label="ENG-1", state="waiting", depends_on=["owner/app#AUT-2"])

        linear = tree_chains([lin_eng, lin2, lin10])
        assert [t["key"] for t in linear["chains"][0]["tickets"]] == [
            "owner/app#AUT-10",
            "owner/app#AUT-2",
            "owner/app#ENG-1",
        ]

    def test_drops_private_fields_and_external_or_duplicate_depends_on_without_mutating_input(self) -> None:
        a = _ticket(
            "10",
            state="done",
            done_days_ago=1,
            extra={"split_parent": "5", "tracker": "github", "shipped": 12345},
        )
        b = _ticket(
            "11",
            state="progress",
            depends_on=[
                "maxharris1/factory#10",
                "maxharris1/factory#999",
                "maxharris1/factory#11",
                "maxharris1/factory#10",
            ],
            extra={"split_parent": None, "private_flag": True},
        )
        original_deps = list(b["depends_on"])

        result = tree_chains([a, b])
        expected_keys = {
            "key",
            "address",
            "label",
            "title",
            "type",
            "state",
            "leftover",
            "depends_on",
            "done_days_ago",
        }
        for ticket in result["chains"][0]["tickets"]:
            assert set(ticket) == expected_keys
        assert result["chains"][0]["tickets"][1]["depends_on"] == ["maxharris1/factory#10"]
        assert b["depends_on"] == original_deps
        assert "split_parent" in a

    def test_empty_input_returns_zero_days_and_no_chains(self) -> None:
        assert tree_chains([]) == {"days": 0, "chains": []}


class TestTreeChainsRoots:
    def test_multiple_roots_picks_lowest_numbered_root_and_counts_more(self) -> None:
        r30 = _ticket("30", title="Later root", ticket_type="bug fix", state="done", done_days_ago=1)
        r12 = _ticket("12", title="Primary root", ticket_type="feature", state="done", done_days_ago=2)
        child = _ticket(
            "40",
            title="Joined child",
            ticket_type="refactor",
            state="progress",
            depends_on=[r30["key"], r12["key"]],
        )

        result = tree_chains([r30, child, r12])
        assert len(result["chains"]) == 1
        chain = result["chains"][0]
        assert chain["id"] == "maxharris1/factory#12"
        assert chain["name"] == "Primary root"
        assert chain["type"] == "feature"
        assert chain["more"] == 1

    def test_numeric_root_comparison_beats_lexicographic(self) -> None:
        r9 = _ticket("9", title="Single digit", ticket_type="perf", state="progress")
        r12 = _ticket("12", title="Two digits", ticket_type="feature", state="progress")
        r100 = _ticket("100", title="Three digits", ticket_type="docs", state="progress")
        join = _ticket(
            "101",
            state="waiting",
            depends_on=[r100["key"], r12["key"], r9["key"]],
        )

        chain = tree_chains([r100, r12, join, r9])["chains"][0]
        assert chain["id"] == "maxharris1/factory#9"
        assert chain["name"] == "Single digit"
        assert chain["type"] == "perf"
        assert chain["more"] == 2

    def test_linear_roots_compare_as_text(self) -> None:
        r2 = _ticket("AUT-2", repo="owner/app", label="AUT-2", title="Two", ticket_type="bug fix", state="progress")
        r10 = _ticket("AUT-10", repo="owner/app", label="AUT-10", title="Ten", ticket_type="feature", state="progress")
        child = _ticket(
            "AUT-99",
            repo="owner/app",
            label="AUT-99",
            state="waiting",
            depends_on=[r2["key"], r10["key"]],
        )

        chain = tree_chains([r2, child, r10])["chains"][0]
        assert chain["id"] == "owner/app#AUT-10"
        assert chain["name"] == "Ten"
        assert chain["type"] == "feature"
        assert chain["more"] == 1

    def test_older_done_root_keeps_chain_id_name_and_type_stable(self) -> None:
        root = _ticket("10", title="Original root", ticket_type="feature", state="done", done_days_ago=20)
        child = _ticket(
            "20",
            title="Active follow-up",
            ticket_type="bug fix",
            state="progress",
            depends_on=[root["key"]],
        )

        chain = tree_chains([root, child])["chains"][0]
        assert chain["id"] == "maxharris1/factory#10"
        assert chain["name"] == "Original root"
        assert chain["type"] == "feature"
        assert chain["more"] == 0
        assert chain["older_done"] == 1
        assert [t["key"] for t in chain["tickets"]] == ["maxharris1/factory#20"]
        assert chain["tickets"][0]["depends_on"] == []

    def test_cycle_without_root_falls_back_to_lowest_ticket(self) -> None:
        a = _ticket("10", title="Cycle A", ticket_type="feature", state="progress", depends_on=["maxharris1/factory#20"])
        b = _ticket("20", title="Cycle B", ticket_type="bug fix", state="waiting", depends_on=["maxharris1/factory#10"])

        chain = tree_chains([b, a])["chains"][0]
        assert chain["id"] == "maxharris1/factory#10"
        assert chain["name"] == "Cycle A"
        assert chain["type"] == "feature"
        assert chain["more"] == 0


class TestTreeChainsWindowAndDays:
    def test_done_ticket_at_14_days_excluded_counted_in_older_done_and_dropped_from_deps(self) -> None:
        old14 = _ticket("10", state="done", done_days_ago=14)
        old20 = _ticket("11", state="done", done_days_ago=20, depends_on=[old14["key"]])
        recent13 = _ticket("12", state="done", done_days_ago=13, depends_on=[old14["key"], old20["key"]])
        active = _ticket("13", state="progress", depends_on=[old14["key"], recent13["key"]])

        result = tree_chains([old14, old20, recent13, active])
        assert result["days"] == 14
        chain = result["chains"][0]
        assert chain["older_done"] == 2
        assert [t["key"] for t in chain["tickets"]] == [recent13["key"], active["key"]]
        assert chain["tickets"][0]["depends_on"] == []
        assert chain["tickets"][1]["depends_on"] == [recent13["key"]]

    def test_days_is_zero_when_no_done_ticket_is_listed_and_one_for_today(self) -> None:
        no_done = tree_chains([_ticket("1", state="progress")])
        assert no_done["days"] == 0

        only_older = tree_chains(
            [
                _ticket("1", state="done", done_days_ago=14),
                _ticket("2", state="progress", depends_on=["maxharris1/factory#1"]),
            ]
        )
        assert only_older["days"] == 0
        assert only_older["chains"][0]["older_done"] == 1

        today_done = tree_chains(
            [
                _ticket("1", state="done", done_days_ago=0),
                _ticket("2", state="progress", depends_on=["maxharris1/factory#1"]),
            ]
        )
        assert today_done["days"] == 1

    def test_done_ticket_with_missing_done_days_ago_counted_in_older_done(self) -> None:
        unknown = _ticket("1", state="done", done_days_ago=None)
        active = _ticket("2", state="progress", depends_on=[unknown["key"]])

        result = tree_chains([unknown, active])
        assert result["days"] == 0
        assert result["chains"][0]["older_done"] == 1
        assert [t["key"] for t in result["chains"][0]["tickets"]] == [active["key"]]
        assert result["chains"][0]["tickets"][0]["depends_on"] == []


class TestTreeChainsPublishedFinished:
    def test_finished_chain_published_only_when_shipped_today_without_unfinished_done(self) -> None:
        today = _ticket("10", state="done", done_days_ago=0)
        yesterday = _ticket("11", state="done", done_days_ago=1)
        active_no_done = _ticket("20", state="progress")

        result = tree_chains([today, yesterday, active_no_done])
        assert [ch["id"] for ch in result["chains"]] == [
            "maxharris1/factory#20",
            "maxharris1/factory#10",
        ]
        assert result["days"] == 1

        only_finished = tree_chains([today, yesterday])
        assert [ch["id"] for ch in only_finished["chains"]] == ["maxharris1/factory#10"]
        assert only_finished["days"] == 1

    def test_finished_chain_published_up_to_oldest_listed_done_of_unfinished_chain(self) -> None:
        u_done = _ticket("1", state="done", done_days_ago=4)
        u_open = _ticket("2", state="waiting", depends_on=[u_done["key"]])

        f_edge = _ticket("10", state="done", done_days_ago=4)
        f_too_old = _ticket("11", state="done", done_days_ago=5)
        f_span_root = _ticket("12", state="done", done_days_ago=10)
        f_span_leaf = _ticket("13", state="done", done_days_ago=3, depends_on=[f_span_root["key"]])
        f_mid = _ticket("14", state="done", done_days_ago=6)

        result = tree_chains([u_done, u_open, f_edge, f_too_old, f_span_root, f_span_leaf, f_mid])
        assert [ch["id"] for ch in result["chains"]] == [
            "maxharris1/factory#1",
            "maxharris1/factory#10",
            "maxharris1/factory#12",
        ]
        assert result["days"] == 11

    def test_unfinished_chain_with_only_older_done_does_not_extend_finished_cutoff(self) -> None:
        u_old = _ticket("1", state="done", done_days_ago=20)
        u_open = _ticket("2", state="progress", depends_on=[u_old["key"]])
        f_yesterday = _ticket("10", state="done", done_days_ago=1)
        f_today = _ticket("11", state="done", done_days_ago=0)

        result = tree_chains([u_old, u_open, f_yesterday, f_today])
        assert [ch["id"] for ch in result["chains"]] == [
            "maxharris1/factory#1",
            "maxharris1/factory#11",
        ]

    def test_finished_chain_with_older_done_root_and_today_leaf_keeps_root_and_counts_older_done(self) -> None:
        old_root = _ticket("10", title="Long running", ticket_type="feature", state="done", done_days_ago=15)
        today_leaf = _ticket("11", state="done", done_days_ago=0, depends_on=[old_root["key"]])

        result = tree_chains([old_root, today_leaf])
        assert result["days"] == 1
        assert len(result["chains"]) == 1
        chain = result["chains"][0]
        assert chain["id"] == "maxharris1/factory#10"
        assert chain["name"] == "Long running"
        assert chain["older_done"] == 1
        assert [t["key"] for t in chain["tickets"]] == ["maxharris1/factory#11"]
        assert chain["tickets"][0]["depends_on"] == []


class TestTreeChainsOrdering:
    def test_three_groups_and_lowest_root_first_inside_each_group(self) -> None:
        tickets = [
            _ticket("5", state="done", done_days_ago=0),
            _ticket("30", state="done", done_days_ago=0),
            _ticket("8", state="done", done_days_ago=1),
            _ticket("80", state="not-started", leftover=True, depends_on=["maxharris1/factory#8"]),
            _ticket("15", state="not-started", leftover=True),
            _ticket("100", state="progress"),
            _ticket("20", state="waiting"),
            _ticket("9", state="needs-you"),
        ]

        result = tree_chains(tickets)
        assert [ch["id"] for ch in result["chains"]] == [
            "maxharris1/factory#9",
            "maxharris1/factory#20",
            "maxharris1/factory#100",
            "maxharris1/factory#8",
            "maxharris1/factory#15",
            "maxharris1/factory#5",
            "maxharris1/factory#30",
        ]

    def test_readme_qa_pack_order_and_days(self) -> None:
        tickets = [
            _ticket("201", title="Publish the tree block", ticket_type="feature", state="done", done_days_ago=2),
            _ticket("202", title="Lay out the columns", state="done", done_days_ago=1, depends_on=["maxharris1/factory#201"]),
            _ticket("203", title="Lay out the rows", state="done", done_days_ago=0, depends_on=["maxharris1/factory#202"]),
            _ticket("204", title="Draw the tiles", state="progress", depends_on=["maxharris1/factory#203"]),
            _ticket("205", title="Draw the lines", state="waiting", depends_on=["maxharris1/factory#204"]),
            _ticket("206", title="Add the controls", state="waiting", depends_on=["maxharris1/factory#205"]),
            _ticket(
                "207",
                title="Fixes left by the review of #204",
                ticket_type=None,
                state="not-started",
                leftover=True,
                depends_on=["maxharris1/factory#204"],
            ),
            _ticket("211", title="Read the clock once per poll", ticket_type="bug fix", state="needs-you"),
            _ticket("212", title="Show the poll time on Machine", state="waiting", depends_on=["maxharris1/factory#211"]),
            _ticket("231", title="Record the poll time", ticket_type=None, state="progress"),
            _ticket("221", title="Rename the report columns", ticket_type="refactor", state="done", done_days_ago=0),
            _ticket("222", title="Drop the unused report totals", state="done", done_days_ago=0, depends_on=["maxharris1/factory#221"]),
        ]

        result = tree_chains(tickets)
        assert result["days"] == 3
        assert [(ch["id"], ch["name"], ch["type"], ch["more"], ch["older_done"]) for ch in result["chains"]] == [
            ("maxharris1/factory#201", "Publish the tree block", "feature", 0, 0),
            ("maxharris1/factory#211", "Read the clock once per poll", "bug fix", 0, 0),
            ("maxharris1/factory#231", "Record the poll time", None, 0, 0),
            ("maxharris1/factory#221", "Rename the report columns", "refactor", 0, 0),
        ]

    def test_end_to_end_from_tree_tickets(self) -> None:
        tickets = tree_tickets(
            [
                _item("10", state="done", title="feat(tree): Build model"),
                _item("11", state="eligible", title="feat(tree): Wire snapshot", depends_on=[["github", "maxharris1/factory", "10"]]),
                _item("20", state="done", title="fix(poller): Retry timeout"),
            ],
            [
                _shipped("110", "#10", days_ago=2),
                _shipped("120", "#20", days_ago=1),
            ],
            [_filing("110", 300, status="filed")],
            now=NOW,
        )
        result = tree_chains(tickets)
        assert result["days"] == 3
        assert [ch["id"] for ch in result["chains"]] == [
            "maxharris1/factory#10",
            "maxharris1/factory#20",
        ]
        assert [t["key"] for t in result["chains"][0]["tickets"]] == [
            "maxharris1/factory#10",
            "maxharris1/factory#11",
            "maxharris1/factory#300",
        ]
