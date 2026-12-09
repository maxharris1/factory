from __future__ import annotations

import builtins
import dis
import re
import sqlite3
from collections import Counter
from pathlib import Path

import pytest

import lib.dashboard_flow as flow
from lib.dashboard_pages import tickets2
from lib.dashboard_pages.common import ticket_page_href
from lib.dashboard import collect_snapshot, render_pages
from tests.dashboard_test_support import (
    CHART,
    _all,
    _dom,
    _dom_text as _text,
    _inner,
    _one,
)
from tests.test_dashboard_layout import _slots_table
from tests.test_dashboard import NOW, add_job, add_ticket, make_db

PROJECTS = (("maxharris1/factory", "github"), ("maxharris1/cleffy", "github"), ("aut0-code/aut0", "linear"))
STUCK = ("maxharris1/cleffy", "200")
APPROVER = "maxharris1"
JOBS = {"planning": ("j-plan01", "plan", "claude", None),
        "building": ("j-build1", "build", "claude", '{"round":"1/1"}'),
        "review": ("j-review", "review", "codex", '{"round":"1/3"}'),
        "fixing": ("j-fix001", "fix", "claude", '{"round":"2/3"}')}
QUEUED = ("plan-check", "j-queue1")
VERDICT = ("post-merge", "queued-review")
COLUMNS = ["Ask", "Plan", "Build", "Review", "Ship", "Stop"]


def _state_tickets() -> dict[str, tuple[str, str]]:
    chart = flow.load_chart(CHART)
    assert chart is not None
    found = {}
    for index, state in enumerate(item["name"] for item in chart["states"]):
        repo, tracker = PROJECTS[index % len(PROJECTS)]
        found[state] = (repo, f"AUT-{100 + index}" if tracker == "linear" else str(100 + index))
    return found


def board_snapshot(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    tickets = _state_tickets()
    trackers = dict(PROJECTS)
    with sqlite3.connect(db) as connection:
        for index, (state, (repo, ticket_id)) in enumerate(tickets.items()):
            add_ticket(connection, repo, ticket_id, tracker=trackers[repo], state=state,
                       review_round=index % 4)
        add_ticket(connection, *STUCK, state="building", stuck=1,
                   stuck_reason="cancelled: superseded by sanctioned intake (Factory 2026-11-13)")
        repo, ticket_id = tickets["awaiting-ok"]
        connection.execute(
            "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
            "VALUES (?, ?, 'abc123', ?, 'label', 'c-hold', ?)", (repo, ticket_id, APPROVER, NOW - 300))
        _slots_table(connection)
        for state, (job_id, action, recipient, detail) in JOBS.items():
            repo, ticket_id = tickets[state]
            add_job(connection, job_id, action=action, recipient=recipient, state="running", repo=repo,
                    ticket_id=ticket_id, created_at=NOW - 246, last_activity_at=NOW - 6, detail=detail)
        connection.execute("INSERT INTO device_slots VALUES ('j-review', 'pc', 'codex', 'codex-bot', ?)",
                           (NOW - 460,))
        repo, ticket_id = tickets[QUEUED[0]]
        add_job(connection, QUEUED[1], state="queued", repo=repo, ticket_id=ticket_id, created_at=NOW - 120)
        repo, ticket_id = tickets[VERDICT[0]]
        connection.execute("INSERT INTO handled_comments (repo, ticket_id, comment_id, outcome) "
                           "VALUES (?, ?, 'c-verdict', ?)", (repo, ticket_id, VERDICT[1]))
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    return collect_snapshot(db, log, now=NOW, chart_path=CHART)


def _cls(name: str):
    return lambda node: name in node["attrs"].get("class", "").split()


def _attr(name: str, value: str | None = None):
    return lambda node: name in node["attrs"] and (value is None or node["attrs"][name] == value)


def _mc(snapshot: dict) -> dict[str, dict]:
    html = render_pages(snapshot)["tickets.html"]
    return {ident: _dom(_inner(html, ident)) for ident in ("mc-tk-open", "mc-tk-shipped")}


def _cards(board: dict) -> list[dict]:
    return [card for col in board["columns"] for card in col["cards"]] + board["shelf"]["tiles"]


def _tickets(node: dict, cls: str) -> list[str]:
    return [found["attrs"]["data-ticket"] for found in _all(node, _cls(cls))]


def _key(row: dict) -> str:
    return f"{row['repo']}#{row['ticket_id']}"


def _number(text: str) -> int:
    return int(re.search(r"\d+", text).group(0))


def _global_reads(code) -> set[str]:
    reads = {ins.argval for ins in dis.get_instructions(code) if ins.opname == "LOAD_GLOBAL"}
    for const in code.co_consts:
        if hasattr(const, "co_code"):
            reads |= _global_reads(const)
    return reads


def test_every_name_this_module_reads_is_defined() -> None:
    code = compile(Path(__file__).read_text(encoding="utf-8"), __file__, "exec")
    assert sorted(_global_reads(code) - set(globals()) - set(dir(builtins))) == []


@pytest.fixture(scope="module")
def snapshot(tmp_path_factory) -> dict:
    return board_snapshot(tmp_path_factory.mktemp("board"))


def test_every_chart_state_has_exactly_one_phase_from_its_legend_group() -> None:
    chart = flow.load_chart(CHART)
    phases = flow.ticket_phases(chart)
    assert sorted(phases) == sorted(state["name"] for state in chart["states"])
    legend = {item["group"]: item["name"] for item in chart["legend"]}
    for state in chart["states"]:
        name = state["name"]
        if name == "capped":
            assert phases[name] == "Stop"
        elif name in ("handed-off", "handed-off-externally", "merged", "done"):
            assert phases[name] == "Shipped"
        else:
            assert phases[name] == legend[state["group"]], name
    assert phases["stuck"] == "Stop"
    assert [s for s, p in phases.items() if p == "Ship"] == [
        "ship", "awaiting-ok", "merge-queue", "waiting-external", "updating", "post-merge"]
    assert [s for s, p in phases.items() if p == "Review"] == ["review"]


def test_a_new_teal_chart_state_joins_ship_with_no_code_change() -> None:
    text = CHART.read_text(encoding="utf-8")
    text = text.replace("  s22: capped\n", "  s22: capped\n  s23: launch-pad\n")
    text = text.replace("  class s22 yellow\n", "  class s22 yellow\n  class s23 teal\n")
    text = text.replace("  s3 --> s3: CI red, fix\n", "  s3 --> s3: CI red, fix\n  s14 --> s23: go\n")
    phases = flow.ticket_phases(flow.parse_chart(text))
    assert phases["launch-pad"] == "Ship"


def test_stuck_and_unknown_tickets_go_to_stop() -> None:
    phases = flow.ticket_phases(flow.load_chart(CHART))
    assert flow.ticket_phase(phases, "building", False) == "Build"
    assert flow.ticket_phase(phases, "building", True) == "Stop"
    assert flow.ticket_phase(phases, "other", False) == "Stop"
    assert flow.ticket_phases(None) == {}


def test_the_fixture_covers_every_chart_state(snapshot: dict) -> None:
    chart = flow.load_chart(CHART)
    states = Counter(row["state"] for row in snapshot["tickets"])
    assert set(states) == {state["name"] for state in chart["states"]}
    assert len({row["repo"] for row in snapshot["tickets"]}) == 3
    assert {row["action"] for row in snapshot["running"]} == {"plan", "build", "review", "fix"}
    assert len(snapshot["queued"]) == 1


def test_board_places_every_ticket_once(snapshot: dict) -> None:
    board = tickets2.board(snapshot)
    placed = [_key(card["ticket"]) for card in _cards(board)]
    assert sorted(placed) == sorted(_key(row) for row in snapshot["tickets"])
    assert len(placed) == len(set(placed))
    phases = {col["phase"]: [_key(card["ticket"]) for card in col["cards"]] for col in board["columns"]}
    stuck = "#".join(STUCK)
    assert stuck in phases["Stop"] and stuck not in phases["Build"]
    mc = _mc(snapshot)
    rendered = _tickets(mc["mc-tk-open"], "mc-tk-card") + _tickets(mc["mc-tk-shipped"], "mc-tk-tile")
    assert sorted(rendered) == sorted(placed)


def _check_board(board: dict, rows: list[dict]) -> None:
    columns = [_key(card["ticket"]) for col in board["columns"] for card in col["cards"]]
    tiles = [_key(tile["ticket"]) for tile in board["shelf"]["tiles"]]
    assert board["open"] == len(columns)
    assert board["shipped"] == len(tiles) == board["shelf"]["merged"] + board["shelf"]["handed"]
    assert board["tracked"] == board["open"] + board["shipped"] == len(rows)
    assert sorted(columns + tiles) == sorted(_key(row) for row in rows)


def test_board_counts_equal_its_cards_in_every_project(snapshot: dict) -> None:
    rows = snapshot["tickets"]
    board = tickets2.board(snapshot)
    _check_board(board, rows)
    assert board["total"] == len(rows)
    assert dict(board["projects"]) == Counter(row["repo"] for row in rows)
    counts = [count for _, count in board["projects"]]
    assert counts == sorted(counts, reverse=True)
    assert len(counts) == len(PROJECTS)
    for repo, count in board["projects"]:
        scoped = tickets2.board(snapshot, repo)
        mine = [row for row in rows if row["repo"] == repo]
        assert len(mine) == count, repo
        _check_board(scoped, mine)
        assert scoped["total"] == len(rows), repo
    columns = _all(_mc(snapshot)["mc-tk-open"], _cls("mc-tk-col"))
    assert [column["attrs"]["data-phase"] for column in columns] == COLUMNS
    for column in columns:
        cards = _all(column, _cls("mc-tk-card"))
        assert _number(_text(_one(column, _cls("mc-tk-count")))) == len(cards), column["attrs"]["data-phase"]


def test_shelf_tiles_carry_their_revise_rounds(snapshot: dict) -> None:
    rounds = {_key(row): row["round"] for row in snapshot["tickets"]}
    tiles = _all(_mc(snapshot)["mc-tk-shipped"], _cls("mc-tk-tile"))
    assert len(tiles) == 4 and len({rounds[t["attrs"]["data-ticket"]] for t in tiles}) > 1
    for tile in tiles:
        assert "#" in _text(_one(tile, lambda n: n["tag"] == "b"))
        meta = _text(_one(tile, _cls("mc-tk-tile-meta"))).split(" · ")
        assert f"r{rounds[tile['attrs']['data-ticket']]}" in meta


def test_stopped_is_the_sixth_column_with_every_stuck_and_capped_ticket(snapshot: dict) -> None:
    rows = snapshot["tickets"]
    assert any(row["state"] == "capped" for row in rows)
    columns = tickets2.board(snapshot)["columns"]
    assert [col["phase"] for col in columns] == COLUMNS
    assert [col["name"] for col in columns] == [*COLUMNS[:-1], "Stopped"]
    states = {col["phase"]: col["states"] for col in columns}
    assert states["Review"] == ["review"]
    assert "capped" in states["Stop"]
    stopped = {_key(row) for row in rows if row["stuck"] or row["state"] in states["Stop"]}
    assert sorted(_key(card["ticket"]) for card in columns[-1]["cards"]) == sorted(stopped)
    counts = {col["attrs"]["data-phase"]: _one(col, _cls("mc-tk-count"))["attrs"]["class"]
              for col in _all(_mc(snapshot)["mc-tk-open"], _cls("mc-tk-col"))}
    assert counts == {phase: "mc-tk-count mc-tk-stopped" if phase == "Stop" else "mc-tk-count" for phase in COLUMNS}


HOUR = 3600
CLOSED_LONG_AGO = ("maxharris1/cleffy", "98")
CLOSED_RECENTLY = ("maxharris1/cleffy", "103")
RECORDED_LONG_AGO = ("maxharris1/factory", "939")
RECORDED_RECENTLY = ("maxharris1/factory", "940")
OLD_CAPPED = ("maxharris1/factory", "941")
OLD_STUCK = ("maxharris1/factory", "942")
OLD_MERGED = ("maxharris1/factory", "984")


def closed_snapshot(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        def ticket(key: tuple[str, str], state: str, moved: str, at: float, closed_at: float | None = None,
                   **kw) -> None:
            add_ticket(connection, *key, state=state, **kw)
            connection.execute("UPDATE ticket_state SET closed_at = ? WHERE repo = ? AND ticket_id = ?",
                               (closed_at, *key))
            connection.execute(
                "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                "VALUES (?, ?, 'review', ?, ?, ?)", (*key, state, at, moved))

        ticket(CLOSED_LONG_AGO, "abandoned", "closed-unmerged", NOW - HOUR, NOW - 25 * HOUR)
        ticket(CLOSED_RECENTLY, "abandoned", "closed-unmerged", NOW - HOUR, NOW - 23 * HOUR)
        ticket(RECORDED_LONG_AGO, "abandoned", "closed-unmerged", NOW - 25 * HOUR)
        ticket(RECORDED_RECENTLY, "abandoned", "closed-unmerged", NOW - 23 * HOUR)
        ticket(OLD_CAPPED, "capped", "poller", NOW - 48 * HOUR)
        ticket(OLD_STUCK, "building", "poller", NOW - 48 * HOUR, stuck=1, stuck_reason="job-timeout")
        ticket(OLD_MERGED, "merged", "poller", NOW - 48 * HOUR)
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    return collect_snapshot(db, log, now=NOW, chart_path=CHART)


def test_an_abandoned_card_leaves_stopped_a_day_after_its_close(tmp_path: Path) -> None:
    snapshot = closed_snapshot(tmp_path)
    ages = {_key(row): row["state_age_seconds"] for row in snapshot["tickets"]}
    assert ages["#".join(CLOSED_RECENTLY)] == 23 * HOUR
    assert ages["#".join(CLOSED_LONG_AGO)] == 25 * HOUR
    board = tickets2.board(snapshot)
    stopped = sorted("#".join(key) for key in (CLOSED_RECENTLY, RECORDED_RECENTLY, OLD_CAPPED, OLD_STUCK))
    assert sorted(_key(card["ticket"]) for card in board["columns"][-1]["cards"]) == stopped
    assert [_key(tile["ticket"]) for tile in board["shelf"]["tiles"]] == ["#".join(OLD_MERGED)]
    assert (board["tracked"], board["open"], board["shipped"]) == (7, 4, 1)
    stop = _one(_mc(snapshot)["mc-tk-open"], _attr("data-phase", "Stop"))
    assert sorted(_tickets(stop, "mc-tk-card")) == stopped


def test_every_card_and_shelf_tile_links_its_ticket_page(snapshot: dict, shelf: dict) -> None:
    for snap in (snapshot, shelf):
        by_key = {_key(row): row for row in snap["tickets"]}
        board = tickets2.board(snap)
        mc = _mc(snap)
        cards = _all(mc["mc-tk-open"], _cls("mc-tk-card"))
        tiles = _all(mc["mc-tk-shipped"], _cls("mc-tk-tile"))
        assert (len(cards), len(tiles)) == (board["open"], board["shipped"])
        for found in (cards, tiles):
            keys = [node["attrs"]["data-ticket"] for node in found]
            assert len(keys) == len(set(keys))
            for node in found:
                key = node["attrs"]["data-ticket"]
                assert node["tag"] == "a", key
                assert node["attrs"]["href"] == ticket_page_href(by_key[key]), key
    earlier = _one(_mc(shelf)["mc-tk-shipped"], _cls("mc-tk-earlier"))
    assert len(_all(earlier, _cls("mc-tk-tile"))) == len(tickets2.board(shelf)["shelf"]["earlier"]) > 0


def _recased(snapshot: dict) -> dict:
    def upper(rows: list) -> list:
        return [{**row, "repo": row["repo"].upper()} for row in rows]

    return {
        **snapshot,
        "running": upper(snapshot["running"]),
        "queued": upper(snapshot["queued"]),
        "poller": {**snapshot["poller"], "verdicts": upper(snapshot["poller"]["verdicts"])},
        "stuck": {**snapshot["stuck"], "tickets": upper(snapshot["stuck"]["tickets"])},
    }


def _joins(snapshot: dict) -> dict[str, tuple]:
    def unrepo(row: dict | None) -> dict | None:
        return None if row is None else {k: v for k, v in row.items() if k != "repo"}

    return {_key(card["ticket"]): (*(unrepo(card[kind]) for kind in ("live", "queued", "verdict")), card["reason"])
            for card in _cards(tickets2.board(snapshot))}


def test_cards_join_jobs_whatever_the_repo_case(snapshot: dict) -> None:
    running = snapshot["running"][0]
    live = {_key(card["ticket"]): card["live"] for card in _cards(tickets2.board(snapshot))}
    assert live[_key(running)] == running
    joins = _joins(snapshot)
    assert all(any(join[kind] is not None for join in joins.values()) for kind in range(4))
    assert _joins(_recased(snapshot)) == joins
    assert _mc(_recased(snapshot)) == _mc(snapshot)


CI_WAIT = ("maxharris1/factory", "591")
CI_WAIT_LINEAR = ("aut0-code/aut0", "AUT-591")
NO_JOB = ("maxharris1/factory", "592")


def ci_wait_snapshot(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, *CI_WAIT, state="building")
        add_ticket(connection, *CI_WAIT_LINEAR, tracker="linear", state="building")
        add_ticket(connection, *NO_JOB, state="building")
        connection.executemany(
            "INSERT INTO ci_waits (repo, ticket_id, comment_id, head, reason, checks, since) "
            "VALUES (?, ?, 'c-ready', ?, ?, ?, ?)",
            [(*CI_WAIT, "a" * 40, "ci-pending", '["build", "lint"]', NOW - 125),
             (*CI_WAIT_LINEAR, "b" * 40, "approved-ci-pending", "[]", NOW - 5)],
        )
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    return collect_snapshot(db, log, now=NOW, chart_path=CHART)


def test_a_ready_held_for_ci_shows_waiting_on_ci(tmp_path: Path) -> None:
    snapshot = ci_wait_snapshot(tmp_path)
    rows = {_key(row): row for row in snapshot["tickets"]}
    wait = rows["#".join(CI_WAIT)]["ci_wait"]
    assert (wait["checks"], wait["waiting_seconds"]) == (["build", "lint"], 125)
    assert rows["#".join(NO_JOB)].get("ci_wait") is None
    build = next(col for col in tickets2.board(snapshot)["columns"] if col["phase"] == "Build")
    assert {"#".join(CI_WAIT), "#".join(NO_JOB)} <= {_key(card["ticket"]) for card in build["cards"]}
    cards = {card["attrs"]["data-ticket"]: card for card in _all(_mc(snapshot)["mc-tk-open"], _cls("mc-tk-card"))}
    for ticket, cls, status, age in ((CI_WAIT, "mc-tk-warn", "waiting on CI", ["2m 05s"]),
                                     (NO_JOB, "mc-tk-muted", "building", [])):
        card = cards["#".join(ticket)]
        assert card["attrs"]["class"].split() == ["mc-tk-card", cls], ticket
        assert _text(_one(card, _cls("mc-tk-status"))) == status, ticket
        assert [_text(node) for node in _all(card, _cls("mc-tk-age"))] == age, ticket


NO_CI = ("maxharris1/Factory", "615")
ON_CI = ("maxharris1/factory", "616")


def no_ci_snapshot(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, *NO_CI, state="building")
        add_ticket(connection, *ON_CI, state="building")
        connection.execute(
            "INSERT INTO no_ci_bases (repo, ticket_id, base) VALUES (?, ?, 'release/1.x')",
            (NO_CI[0].lower(), NO_CI[1]),
        )
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    return collect_snapshot(db, log, now=NOW, chart_path=CHART)


def test_a_ticket_on_a_base_without_ci_carries_its_base(tmp_path: Path) -> None:
    snapshot = no_ci_snapshot(tmp_path)
    assert {row["ticket_id"]: row.get("no_ci") for row in snapshot["tickets"]} == {
        NO_CI[1]: {"base": "release/1.x"}, ON_CI[1]: None,
    }


GATE_HEAD = "c0ffee" + "1" * 34


def gate_snapshot(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        add_ticket(connection, *NO_CI, state="review")
        add_ticket(connection, *ON_CI, state="review")
        connection.execute(
            "INSERT INTO no_ci_bases (repo, ticket_id, base) VALUES (?, ?, 'release/1.x')",
            (NO_CI[0].lower(), NO_CI[1]),
        )
        for key, at, head in ((NO_CI, 1.0, "d" * 40), (NO_CI, 2.0, GATE_HEAD), (ON_CI, 3.0, "f" * 40)):
            connection.execute(
                "INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail, recorded_at) "
                "VALUES ('j', ?, ?, 'build', 'claude', 'local-gate-passed', ?, ?)",
                (key[0].lower(), key[1], f"handoff 7: at {head}", at),
            )
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    return collect_snapshot(db, log, now=NOW, chart_path=CHART)


def test_a_base_without_ci_carries_the_newest_local_gate_pass(tmp_path: Path) -> None:
    snapshot = gate_snapshot(tmp_path)
    assert {row["ticket_id"]: row.get("no_ci") for row in snapshot["tickets"]} == {
        NO_CI[1]: {"base": "release/1.x", "gate_head": GATE_HEAD[:12]}, ON_CI[1]: None,
    }


STALE = ("maxharris1/cleffy", "131")
LIVE = {("maxharris1/factory", "474"): ("fixing", 665), ("maxharris1/factory", "478"): ("building", 372)}
QUEUED_FOR = ("maxharris1/factory", "472")
QUEUED_LATER = ("maxharris1/factory", "476")
IDLE_AGES = {("maxharris1/factory", "471"): 840, ("maxharris1/factory", "470"): 300}
HELD = ("maxharris1/factory", "490")
STOPPED = ("maxharris1/cleffy", "103")
STOPPED_AGE = 3 * 86400 + 2 * 3600
ASK_AGES = dict(zip((f"{n}" for n in range(479, 487)), (180, 840, 540, None, 1320, 60, 1800, 300)))
BUILD_ORDER = ["maxharris1/cleffy#131", "maxharris1/factory#474", "maxharris1/factory#478",
               "maxharris1/factory#472", "maxharris1/factory#476", "maxharris1/factory#471",
               "maxharris1/factory#470"]
ASK_ORDER = [f"maxharris1/factory#{n}" for n in (485, 483, 480, 481, 486, 479, 484, 482)]


def order_snapshot(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        def ticket(repo: str, ticket_id: str, state: str, age: int | None, **kw) -> None:
            add_ticket(connection, repo, ticket_id, state=state, **kw)
            if age is not None:
                connection.execute(
                    "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                    "VALUES (?, ?, NULL, ?, ?, 'poller')", (repo, ticket_id, state, NOW - age))

        for (repo, ticket_id), age in IDLE_AGES.items():
            ticket(repo, ticket_id, "building", age)
        ticket(*QUEUED_FOR, "building", 60)
        add_job(connection, "j-queued", recipient="codex", repo=QUEUED_FOR[0], ticket_id=QUEUED_FOR[1],
                created_at=NOW - 90)
        ticket(*QUEUED_LATER, "building", 30)
        add_job(connection, "j-queued-later", recipient="codex", repo=QUEUED_LATER[0], ticket_id=QUEUED_LATER[1],
                created_at=NOW - 15)
        for (repo, ticket_id), (state, elapsed) in LIVE.items():
            ticket(repo, ticket_id, state, None, review_round=1)
            add_job(connection, f"j-{ticket_id}", state="running", repo=repo, ticket_id=ticket_id,
                    created_at=NOW - elapsed, last_activity_at=NOW - 6, detail='{"round":"1/1"}')
        ticket(*STALE, "building", None)
        add_job(connection, "j-stale", state="running", repo=STALE[0], ticket_id=STALE[1],
                created_at=NOW - 1180, last_activity_at=NOW - 250, detail='{"round":"1/1"}')
        for ticket_id, age in ASK_AGES.items():
            ticket("maxharris1/factory", ticket_id, "intake", age)
        ticket(*HELD, "awaiting-ok", 420)
        connection.execute(
            "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
            "VALUES (?, ?, 'abc123', ?, 'label', 'c-hold', ?)", (*HELD, APPROVER, NOW - 420))
        ticket(*STOPPED, "planning", STOPPED_AGE, stuck=1,
               stuck_reason="cancelled: superseded by sanctioned intake (Factory 2026-11-13)")
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    return collect_snapshot(db, log, now=NOW, chart_path=CHART)


@pytest.fixture(scope="module")
def ordered(tmp_path_factory) -> dict:
    return order_snapshot(tmp_path_factory.mktemp("order"))


def test_a_ticket_row_carries_its_records_time_in_state(ordered: dict) -> None:
    from lib.dashboard import RECORDS

    ages = {_key(row): row["state_age_seconds"] for row in ordered["tickets"]}
    assert ages == {key: record["state_age_seconds"] for key, record in ordered[RECORDS].items()}
    assert ages["#".join(STOPPED)] == STOPPED_AGE and ages["maxharris1/factory#482"] is None
    assert all(ages["#".join(key)] == age for key, age in IDLE_AGES.items())


def test_live_jobs_come_first_then_queued_then_idle_longest_first(ordered: dict) -> None:
    cols = {col["phase"]: col for col in tickets2.board(ordered)["columns"]}
    pipeline = _mc(ordered)["mc-tk-open"]
    for phase, order in (("Build", BUILD_ORDER), ("Ask", ASK_ORDER)):
        assert [_key(card["ticket"]) for card in cols[phase]["cards"]] == order
        assert _tickets(_one(pipeline, _attr("data-phase", phase)), "mc-tk-card") == order


def test_a_column_shows_six_cards_and_folds_the_rest(ordered: dict) -> None:
    cols = {col["phase"]: col for col in tickets2.board(ordered)["columns"]}
    for phase, order in (("Ask", ASK_ORDER), ("Build", BUILD_ORDER)):
        assert [_key(card["ticket"]) for card in cols[phase]["shown"]] == order[:6]
        assert [_key(card["ticket"]) for card in cols[phase]["more"]] == order[6:]
    assert cols["Stop"]["more"] == []
    pipeline = _mc(ordered)["mc-tk-open"]
    for phase, order in (("Ask", ASK_ORDER), ("Build", BUILD_ORDER)):
        col = _one(pipeline, _attr("data-phase", phase))
        shown = [kid for kid in col["kids"] if isinstance(kid, dict) and _cls("mc-tk-item")(kid)]
        assert [_one(item, _cls("mc-tk-card"))["attrs"]["data-ticket"] for item in shown] == order[:6]
        (more,) = [kid for kid in col["kids"] if isinstance(kid, dict) and kid["tag"] == "details"]
        assert "open" not in more["attrs"] and more["attrs"]["class"] == "mc-tk-more"
        assert _text(_one(more, lambda n: n["tag"] == "summary")) == f"+{len(order) - 6} more"
        assert _tickets(more, "mc-tk-card") == order[6:]
    assert _text(_one(_one(pipeline, _attr("data-phase", "Ask")), _cls("mc-tk-count"))) == "8"
    assert not _all(_one(pipeline, _attr("data-phase", "Stop")), lambda n: n["tag"] == "details")


SHIPPED_COUNT = 70
HANDED = {4, 18, 35, 47, 63}
UNDATED = SHIPPED_COUNT - 1
SHELF_OPEN = (("maxharris1/factory", "2001", "building"), ("maxharris1/factory", "2002", "intake"),
              ("maxharris1/cleffy", "2003", "review"))


def _shipped(i: int) -> tuple[str, str]:
    return ("maxharris1/cleffy" if i % 3 == 0 else "maxharris1/factory"), str(1000 + i)


def _shipped_age(i: int) -> int:
    return 60 * (i + 1)


def shelf_snapshot(tmp_path: Path) -> dict:
    db = tmp_path / "orch.db"
    make_db(db)
    with sqlite3.connect(db) as connection:
        def moved(repo: str, ticket_id: str, from_state: str | None, to_state: str, at: float) -> None:
            connection.execute(
                "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                "VALUES (?, ?, ?, ?, ?, 'poller')", (repo, ticket_id, from_state, to_state, at))

        for i in range(SHIPPED_COUNT):
            repo, ticket_id = _shipped(i)
            state = "handed-off" if i in HANDED else "done" if i % 10 == 7 else "merged"
            add_ticket(connection, repo, ticket_id, state=state, review_round=i % 4)
            if i == UNDATED:
                continue
            at = NOW - _shipped_age(i)
            if state == "done":
                moved(repo, ticket_id, "post-merge", "merged", at)
                moved(repo, ticket_id, "merged", "done", at + 30)
            else:
                moved(repo, ticket_id, "ship", state, at)
        for repo, ticket_id, state in SHELF_OPEN:
            add_ticket(connection, repo, ticket_id, state=state)
            moved(repo, ticket_id, None, state, NOW - 100)
    log = tmp_path / "poller.log"
    log.write_text("cycle\n", encoding="utf-8")
    return collect_snapshot(db, log, now=NOW, chart_path=CHART)


@pytest.fixture(scope="module")
def shelf(tmp_path_factory) -> dict:
    return shelf_snapshot(tmp_path_factory.mktemp("shelf"))


SHIP_ORDER = [i for i in range(SHIPPED_COUNT) if i != UNDATED] + [UNDATED]


def test_a_ticket_row_carries_when_and_how_it_shipped(shelf: dict) -> None:
    from lib.dashboard import RECORDS

    rows = {_key(row): row for row in shelf["tickets"]}
    for key, record in shelf[RECORDS].items():
        found = record["shipped"]
        assert (rows[key]["shipped_at"], rows[key]["shipped_how"]) == (
            (found["at"], found["how"]) if found else (None, None)), key
    for i in range(SHIPPED_COUNT):
        row = rows["#".join(_shipped(i))]
        assert row["shipped_at"] == (None if i == UNDATED else NOW - _shipped_age(i)), i
        assert row["shipped_how"] == ("handed-off" if i in HANDED else "merged"), i
    for repo, ticket_id, _ in SHELF_OPEN:
        assert (rows[f"{repo}#{ticket_id}"]["shipped_at"], rows[f"{repo}#{ticket_id}"]["shipped_how"]) == (None, None)


def test_the_shelf_shows_the_ten_newest_then_the_rest_earlier(shelf: dict) -> None:
    for repo in (None, "maxharris1/cleffy", "maxharris1/factory"):
        order = [i for i in SHIP_ORDER if repo in (None, _shipped(i)[0])]
        keys, handed = ["#".join(_shipped(i)) for i in order], sum(i in HANDED for i in order)
        found = tickets2.board(shelf, repo)
        _check_board(found, [row for row in shelf["tickets"] if repo in (None, row["repo"])])
        assert [_key(tile["ticket"]) for tile in found["shelf"]["newest"]] == keys[:10], repo
        assert [_key(tile["ticket"]) for tile in found["shelf"]["earlier"]] == keys[10:], repo
        assert (found["shelf"]["merged"], found["shelf"]["handed"]) == (len(order) - handed, handed), repo
    keys = ["#".join(_shipped(i)) for i in SHIP_ORDER]
    shipped = _mc(shelf)["mc-tk-shipped"]
    assert _tickets(_all(shipped, _cls("mc-tk-tiles"))[0], "mc-tk-tile") == keys[:10]
    drawer = _one(shipped, _cls("mc-tk-earlier"))
    assert drawer["tag"] == "details" and "open" not in drawer["attrs"]
    assert _text(_one(drawer, lambda n: n["tag"] == "summary")) == f"{len(keys) - 10} earlier"
    assert _tickets(drawer, "mc-tk-tile") == keys[10:]
    assert _text(_one(shipped, _attr("id", "mc-tk-shipped-count"))) == "70 · 65 merged · 5 handed off"
