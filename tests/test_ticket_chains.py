from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from lib.ticket_chains import tree_tickets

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


class TestState:
    def test_done_when_row_has_shipped_how(self) -> None:
        result = tree_tickets(
            [_item("10", state="done")],
            [_row("110", source="#10", pr="110", state="merged", shipped_at=NOW, shipped_how="merged")],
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
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        assert by_key["maxharris1/factory#10"]["state"] == "needs-you"
        assert by_key["maxharris1/factory#11"]["state"] == "needs-you"

    @pytest.mark.parametrize("feeder_state", ["eligible", "waiting-capacity", "waiting-blocked"])
    def test_waiting_only_when_no_row(self, feeder_state: str) -> None:
        untracked = tree_tickets([_item("10", state=feeder_state)], [], now=NOW)
        assert [t["state"] for t in untracked] == ["waiting"]

        tracked = tree_tickets(
            [_item("10", state=feeder_state)],
            [_row("110", source="#10", pr="110", state="building")],
            now=NOW,
        )
        assert [t["state"] for t in tracked] == ["progress"]

    @pytest.mark.parametrize("feeder_state", ["feeding", "error", "fed", "done"])
    def test_progress_for_active_feeder_states_without_row(self, feeder_state: str) -> None:
        result = tree_tickets([_item("10", state=feeder_state)], [], now=NOW)
        assert [t["state"] for t in result] == ["progress"]

    def test_progress_for_tracked_row_without_item(self) -> None:
        result = tree_tickets(
            [],
            [_row("110", source="#10", pr="110", state="reviewing", title="fix(poller): retry once")],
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
            now=NOW,
        )
        assert result == []

    @pytest.mark.parametrize("feeder_state", ["abandoned", "closed"])
    def test_abandoned_or_closed_item_without_shipped_row_excluded(self, feeder_state: str) -> None:
        assert tree_tickets([_item("10", state=feeder_state)], [], now=NOW) == []
        assert (
            tree_tickets(
                [_item("10", state=feeder_state)],
                [_row("110", source="#10", pr="110", state="building", shipped_how=None)],
                now=NOW,
            )
            == []
        )

    @pytest.mark.parametrize("feeder_state", ["abandoned", "closed"])
    def test_abandoned_or_closed_item_with_shipped_row_kept_as_done(self, feeder_state: str) -> None:
        result = tree_tickets(
            [_item("10", state=feeder_state)],
            [_row("110", source="#10", pr="110", state="merged", shipped_at=NOW, shipped_how="merged")],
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
        result = tree_tickets([_item("10", title=raw_title, ticket_type=None)], [], now=NOW)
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
            now=NOW,
        )
        assert result[0]["title"] == exact_120
        assert len(result[1]["title"]) == 120
        assert result[1]["title"].startswith("b" * 119)


class TestIdentityAndJoin:
    def test_github_tracked_and_untracked_identity(self) -> None:
        result = tree_tickets(
            [
                _item("4464", repo="maxharris1/factory", state="done", split_parent="4400"),
                _item("4465", repo="maxharris1/factory", state="eligible"),
            ],
            [
                _row("4490", repo="MaxHarris1/Factory", source="#4464", pr="4490", state="building"),
            ],
            now=NOW,
        )
        by_key = {t["key"]: t for t in result}
        tracked = by_key["MaxHarris1/Factory#4464"]
        assert tracked["label"] == "Factory#4464"
        assert tracked["address"] == "MaxHarris1/Factory#4490"
        assert tracked["split_parent"] == "4400"

        untracked = by_key["maxharris1/factory#4465"]
        assert untracked["label"] == "factory#4465"
        assert untracked["address"] == "maxharris1/factory#4465"
        assert untracked["split_parent"] is None

    def test_row_joins_by_ticket_id_when_source_is_none(self) -> None:
        result = tree_tickets(
            [_item("500", state="eligible", title="feat(core): Direct PR")],
            [_row("500", source=None, pr="500", state="building")],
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
        assert tree_tickets([], [], now=NOW) == []

    def test_depends_on_resolves_github_ticket_id_when_pr_field_is_none(self) -> None:
        result = tree_tickets(
            [
                _item("10", state="done"),
                _item("11", state="waiting-blocked", depends_on=[["github", "maxharris1/factory", "210"]]),
            ],
            [_row("210", source="#10", pr=None, state="building")],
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

        result = tree_tickets(items, rows, now=NOW)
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

        result = tree_tickets(items, rows, now=NOW)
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

        result = tree_tickets(items, rows, now=NOW)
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
            now=next_day_23h_later,
        )
        assert result[0]["done_days_ago"] == 1
