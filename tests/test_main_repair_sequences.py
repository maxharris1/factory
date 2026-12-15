from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations, product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from lib import main_fix
from lib.dispatch.types import BaseCheck
from lib.feeder import runner
from tests.test_feeder import (
    MAIN,
    NEW_SHA,
    NEWER_SHA,
    RED_SHA,
    REQUIRED_MD,
    FakeGitHub,
    issue,
    issue_comments,
    main_fix_rows,
    main_fixes,
    make_feeder,
    open_main_fixes,
    restart,
    rows,
)

REPO = MAIN[0]
CHECK = "test (2/3)"
OBSERVATIONS = {
    "red": BaseCheck(CHECK, "failure", "900", "1", RED_SHA),
    "pending": BaseCheck(CHECK, None, "910", "1", NEW_SHA),
    "cancelled": BaseCheck(CHECK, "cancelled", "920", "1", RED_SHA),
    "stale-green": BaseCheck(CHECK, "success", "880", "1", NEW_SHA),
    "rerun-green": BaseCheck(CHECK, "success", "930", "1", RED_SHA),
    "older-red": BaseCheck(CHECK, "failure", "890", "1", "a" * 40),
    "new-red": BaseCheck(CHECK, "failure", "960", "1", NEW_SHA),
    "green": BaseCheck(CHECK, "success", "970", "1", NEWER_SHA),
}


@dataclass
class Model:
    state: str = "clear"
    filed: list[BaseCheck] = field(default_factory=list)
    comments: list[BaseCheck] = field(default_factory=list)

    def step(self, event: str) -> tuple[type, ...]:
        if event in ("merge", "close"):
            self.state = "verifying" if event == "merge" else "closed"
            return ()
        if event == "green":
            self.state = "verified"
            return (main_fix.Retire,)
        if event in ("pending", "stale-green", "rerun-green"):
            return ()
        if self.state == "verifying" and event != "new-red":
            return ()
        failure = OBSERVATIONS[event]
        if self.state == "open":
            if failure.head_sha == (self.comments or self.filed)[-1].head_sha:
                return ()
            self.comments.append(failure)
            return (main_fix.Comment,)
        self.state = "open"
        self.filed.append(failure)
        return (main_fix.File,) if len(self.filed) == 1 else (main_fix.Retire, main_fix.File)

    def check(self, github: FakeGitHub, db: Path) -> None:
        numbers = list(range(900, 900 + len(self.filed)))
        assert main_fixes(github) == numbers
        assert open_main_fixes(github) == (numbers[-1:] if self.state == "open" else [])
        for number, failure in zip(numbers, self.filed):
            ticket = github.filed[REPO, number]
            assert "factory:main-fix" in ticket["labels"]
            assert failure.head_sha in ticket["body"]
            assert f"/actions/runs/{failure.run_id}" in ticket["body"]
        assert not issue_comments(github, 900)
        comments = issue_comments(github, 901)
        assert len(comments) == len(self.comments)
        for body, failure in zip(comments, self.comments):
            assert failure.head_sha in body
            assert f"/actions/runs/{failure.run_id}" in body
        verified = self.state == "verified"
        assert main_fix_rows(db) == [
            ("closed" if verified or number != numbers[-1] else "open", number)
            for number in numbers
        ]
        assert rows(db)["42"]["state"] == ("fed" if verified else "waiting-blocked")
        expected = numbers + ([42] if verified else [])
        assert sorted(pr["head"] for pr in github.pulls.values()) == sorted(
            f"factory/issue-{n}" for n in expected
        )
        open_prs = [pr["head"] for key, pr in github.pulls.items() if github.pull_state(*key) == "open"]
        actionable = [f"factory/issue-{n}" for n in open_main_fixes(github)]
        assert open_prs == (["factory/issue-42"] if verified else actionable)


def run_trace(path: Path, trace: tuple[str, ...]) -> None:
    now = [10_000.0]
    feeder, queue, github, _ = make_feeder(path, factory_text=REQUIRED_MD, now=now)
    github.issues[REPO] = [issue(42)]
    model = Model()
    decide = runner.decide
    decisions = []

    def record(*args, **kwargs):
        actions = decide(*args, **kwargs)
        decisions.append(tuple(type(action) for action in actions))
        return actions

    with patch.object(runner, "decide", record):
        for event in trace:
            if event == "restart":
                feeder = restart(feeder, now)
                continue
            expected = model.step(event)
            if event in ("merge", "close"):
                merged = event == "merge"
                github.pulls[REPO, 501].update(state="closed", merged=merged)
                github.close_issue(REPO, 900, completed=merged)
                continue
            github.main_checks[MAIN] = {CHECK: OBSERVATIONS[event]}
            now[0] += 60
            decisions.clear()
            assert feeder.feed_once().errors == 0
            assert decisions == [expected]
            model.check(github, queue.path)


def compare(path: Path, trace: tuple[str, ...]) -> None:
    try:
        run_trace(path, trace)
    except AssertionError as original:
        for size in range(len(trace) - 2):
            for tail in combinations(trace[2:], size):
                candidate = trace[:2] + tail if tail else trace[:1]
                with TemporaryDirectory(dir=path) as scratch:
                    try:
                        run_trace(Path(scratch), candidate)
                    except AssertionError as error:
                        raise AssertionError(" -> ".join(candidate)) from error
        raise AssertionError(" -> ".join(trace)) from original


def test_detects_a_forgotten_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def forget_merge(*args, **kwargs):
        kwargs["repaired_at"] = None
        return main_fix.decide(*args, **kwargs)

    monkeypatch.setattr(runner, "decide", forget_merge)
    with pytest.raises(AssertionError, match="^red -> merge -> red$"):
        compare(tmp_path, ("red", "merge", "pending", "restart", "red", "new-red"))


def traces():
    observations = ("red", "pending", "cancelled", "stale-green", "older-red", "new-red")
    for closure, alphabet in (("merge", observations + ("rerun-green",)), ("close", observations)):
        for first, second in product(alphabet, repeat=2):
            yield ("red", closure, first, "restart", second, "new-red", "new-red")
    yield ("red", "merge", "pending", "restart", "stale-green", "green")


@pytest.mark.parametrize("trace", list(traces()), ids="->".join)
def test_main_repair_sequences(tmp_path: Path, trace: tuple[str, ...]) -> None:
    compare(tmp_path, trace)
