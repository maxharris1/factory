"""A ci.branches that misses factory.md's own base_branch never turns CI off for it.

The board parses factory.md and applies pr_ci as the poller does."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from lib import cli
from lib.dispatch.types import CheckRow, pr_ci
from lib.dispatcher import CIResult, TicketRef
from lib.factory_md import parse_factory_md
from lib.github_actions import GhResult
from lib.poll_source import LivePollSource
from tests.merge_queue_support import PR, Board, sha
from tests.test_check_config_qa_storage import write_orch
from tests.test_factory_md import VALID, write_factory
from tests.test_live_poll import FACTORY, FakeGh, config

pytestmark = pytest.mark.usefixtures("every_wake_reaches_grok")
SILENT = CIResult("pending", reported=False)
GATE = {"command": "make gate", "timeout_seconds": 60}
TYPOS = pytest.mark.parametrize("branch", ["mian", "your-branch", "Main"])


def green(name: str) -> CIResult:
    return CIResult("success", checks=(CheckRow(name=name, status="completed", conclusion="success"),))


class FactoryBoard(Board):
    def __init__(self, tmp_path: Path, ci: dict, pr_base: str = "main") -> None:
        super().__init__(tmp_path)
        self.pr_base = pr_base
        self.configure(ci)

    def configure(self, ci: dict) -> None:
        data = {**copy.deepcopy(VALID), "ci": ci}
        parsed, findings = parse_factory_md(f"---\n{yaml.safe_dump(data)}---\n", strict=False)
        assert parsed is not None and findings == []
        self.factory = replace(parsed, base_branch=self.pr_base)

    def snapshot(self, pr: PR, *, fresh: bool = False):
        ticket = replace(super().snapshot(pr, fresh=fresh), pr_base=self.pr_base)
        return replace(
            ticket, ci={head: pr_ci(raw, ticket.factory, ticket.pr_base) for head, raw in ticket.ci.items()}
        )

    def approved(self, raw: CIResult) -> PR:
        pr = self.open("42", sha(1))
        pr.ci = {sha(1): raw}
        self.build_and_approve(pr)
        self.poll()
        return pr

    def silent(self) -> list[str]:
        with self.queue.connect() as connection:
            rows = connection.execute("SELECT detail FROM needs_attention WHERE reason = 'ci-silent'")
            return [row[0] for row in rows]


@TYPOS
def test_an_untested_pr_into_the_unlisted_base_branch_waits_and_says_why(
    tmp_path: Path, branch: str
) -> None:
    board = FactoryBoard(tmp_path, {"branches": [branch]})
    pr = board.open("42", sha(1))
    pr.ci = {sha(1): SILENT}
    board.go(pr, "go")
    board.poll()
    board.finish("claude")
    board.ready(pr, sha(1))
    board.poll()
    if board.jobs("review"):
        board.finish("codex")
        board.approve(pr)
        board.poll()
        board.poll()
    assert not pr.merged

    board.now[0] += 700
    board.poll()
    assert board.silent() == [
        f"no check run or status on {sha(1)[:12]} after 10 minutes on base_branch main, which factory.md "
        "ci.branches does not list: list it, or set ci.local_gate if CI never runs there"
    ]


@TYPOS
def test_a_queued_pr_whose_base_branch_drops_out_of_ci_branches_waits_for_ci(
    tmp_path: Path, branch: str
) -> None:
    board = FactoryBoard(tmp_path, {"branches": ["main"]})
    pr = board.open("42", sha(1))
    pr.ci = {sha(1): green("test")}
    board.build_and_approve(pr, mergeable=None)
    board.configure({"branches": [branch]})
    pr.ci = {sha(1): SILENT}
    pr.mergeable, pr.mergeable_state = True, "clean"
    for _ in range(3):
        board.poll()
    assert not pr.merged
    with board.queue.connect() as connection:
        assert connection.execute("SELECT reason, ci FROM merge_queue_observations").fetchone()[:] == (
            "ci", "pending",
        )

    pr.ci = {sha(1): green("test")}
    board.poll()
    assert pr.merged


@TYPOS
def test_required_checks_still_apply_on_the_unlisted_base_branch(tmp_path: Path, branch: str) -> None:
    board = FactoryBoard(tmp_path, {"branches": ["main"], "required_checks": ["ci-ok"]})
    pr = board.open("42", sha(1))
    pr.ci = {sha(1): green("ci-ok")}
    board.build_and_approve(pr, mergeable=None)
    board.configure({"branches": [branch], "required_checks": ["ci-ok"]})
    pr.ci = {sha(1): green("lint")}
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    assert not pr.merged

    pr.ci = {sha(1): green("ci-ok")}
    board.poll()
    assert pr.merged


def test_a_pr_into_the_unlisted_base_branch_merges_once_its_ci_is_green(tmp_path: Path) -> None:
    assert FactoryBoard(tmp_path, {"branches": ["mian"]}).approved(green("test")).merged


@pytest.mark.parametrize("branches", [["main"], ["mian"]])
def test_a_feature_base_ci_never_runs_on_still_merges_without_a_gate(
    tmp_path: Path, branches: list[str]
) -> None:
    board = FactoryBoard(tmp_path, {"branches": branches}, pr_base="feature/x")
    assert board.approved(SILENT).merged


def test_an_unlisted_base_branch_with_a_local_gate_is_a_base_without_ci(tmp_path: Path) -> None:
    board = FactoryBoard(tmp_path, {"branches": ["release"], "local_gate": GATE})
    ticket = board.snapshot(PR("owner/repo", "42", sha(1), ci={sha(1): SILENT}))
    assert (ticket.no_ci_base, ticket.ci[sha(1)].status) == ("main", "not-run")


@pytest.mark.parametrize(
    ("branches", "base", "status"),
    [("mian", "main", "pending"), ("main", "main", "pending"), ("main", "feature/x", "not-run")],
)
def test_the_live_poller_reads_an_unlisted_base_branch_as_waiting(
    branches: str, base: str, status: str
) -> None:
    text = FACTORY.format(tickets="github", ship="merge")
    gh = FakeGh(text.replace("skills: []", f"skills: []\nci:\n  branches: [{branches}]"))
    gh.pull = {"state": "open", "base": {"ref": base}}

    def runner(argv, timeout):
        if any(part.endswith("/check-runs?per_page=100") for part in argv):
            return GhResult(0, json.dumps({"total_count": 0, "check_runs": []}), "")
        return gh(argv, timeout)

    ticket = LivePollSource(config(), gh_runner=runner).fresh_ticket(
        TicketRef("acme/widgets", "12", "github")
    )
    assert ticket is not None
    assert ticket.ci[gh.head].status == status


@pytest.mark.parametrize(
    ("ci", "code", "message"),
    [
        ({"branches": ["mian"]}, 1, "factory.md: ci.branches [mian] does not list base_branch main: its PRs wait"),
        ({"branches": ["mian"], "local_gate": GATE}, 0,
         "main: its PRs merge once ci.local_gate passes, without waiting for CI to report and with ci.required_checks ignored"),
        ({"branches": ["main", "dev"]}, 0, None),
        ({"required_checks": ["ci-ok"]}, 0, None),
    ],
)
def test_check_config_reports_an_unlisted_base_branch(
    tmp_path: Path, capsys, ci: dict, code: int, message: str | None
) -> None:
    path = write_factory(tmp_path, {**copy.deepcopy(VALID), "ci": ci})
    argv = ["check-config", "--orch", str(write_orch(tmp_path)), "--factory", f"owner/repo={path}"]
    assert cli.main(argv) == code
    err = capsys.readouterr().err
    assert ("ci.branches" in err) == (message is not None)
    assert message is None or message in err
