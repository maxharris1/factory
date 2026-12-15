from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from typing import Literal

import pytest

from lib.eval_build_trial import Observation

Outcome = Literal["pass", "fail"]


@dataclass(frozen=True)
class ControlObservation:
    collected: int | None
    outcomes: tuple[Outcome, ...]
    cost_usd: float | None
    runner_error: bool

    @property
    def single(self) -> Observation | None:
        if type(self.collected) is not int or self.collected != 1:
            return None
        if self.runner_error or self.outcomes not in (("pass",), ("fail",)):
            return None
        return Observation(self.outcomes[0], self.cost_usd)


class PytestControl:
    def __init__(self) -> None:
        self._collected: int | None = None
        self._outcomes: list[Outcome] = []
        self._runner_error = False

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if not report.passed:
            self._runner_error = True

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_makereport(
        self, call: pytest.CallInfo,
    ) -> Generator[None, pytest.TestReport, pytest.TestReport]:
        report = yield
        if report.when != "call":
            if not report.passed:
                self._runner_error = True
        elif report.passed and not hasattr(report, "wasxfail"):
            self._outcomes.append("pass")
        elif report.failed and call.excinfo and call.excinfo.errisinstance(AssertionError):
            self._outcomes.append("fail")
        else:
            self._runner_error = True
        return report

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        self._collected = session.testscollected
        if exitstatus not in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED):
            self._runner_error = True

    def observation(self, cost_usd: float | None) -> ControlObservation:
        return ControlObservation(self._collected, tuple(self._outcomes), cost_usd, self._runner_error)
