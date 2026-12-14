from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass

from lib import qa_browser_evidence, qa_capabilities, qa_fixture_db
from lib.factory_md import QaConfig
from lib.qa_capabilities import INAPPLICABLE, UNAVAILABLE, Capability, Probe
from lib.qa_fixture_db import FixtureRefused
from lib.redact import redact

DETAIL_CAP = 240
_DOCKER_BINS = frozenset({"docker", "docker-compose"})
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


@dataclass(frozen=True)
class ProbeJob:
    lane: str
    run_id: str
    runner: str
    probes: tuple[str, ...]
    limitations: tuple[Capability, ...] = ()

    def payload(self) -> dict[str, object]:
        limited = {cap.name for cap in self.limitations}
        return {
            "lane": self.lane,
            "run_id": self.run_id,
            "runner": self.runner,
            "probes": [probe for probe in self.probes if probe not in limited],
        }


@dataclass(frozen=True)
class Observations:
    capabilities: tuple[Capability, ...]
    data: tuple[dict[str, object], ...]
    browser: tuple[dict[str, object], ...]
    complete: bool
    diagnostics: tuple[str, ...]


def _command_uses_docker(command: str) -> bool:
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    for token in tokens:
        if _ENV_ASSIGN.match(token):
            continue
        return os.path.basename(token) in _DOCKER_BINS
    return False


def needs_docker(qa: QaConfig) -> bool:
    commands = [qa.lane.boot, *qa.lane.doctor]
    if qa.fixtures_load is not None:
        commands.append(qa.fixtures_load)
    return any(_command_uses_docker(command) for command in commands)


def _sanitize_detail(text: str) -> str:
    return " ".join(redact(text).split())[:DETAIL_CAP]


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


def read_observations(
    job: ProbeJob,
    raw: bytes,
    qa: QaConfig,
    *,
    browser: bool,
) -> Observations:
    limited = {cap.name: cap for cap in job.limitations}
    allowed_probes = set(job.probes) - set(limited)
    probes: list[Probe] = []
    data: list[dict[str, object]] = []
    browser_reports: list[dict[str, object]] = []
    diagnostics: list[str] = []
    complete = False

    for lineno, raw_line in enumerate(raw.split(b"\n"), start=1):
        raw_line = raw_line.removesuffix(b"\r")
        if not raw_line.strip(b" \t"):
            continue
        try:
            line = raw_line.decode("utf-8")
        except UnicodeDecodeError:
            diagnostics.append(f"line {lineno}: invalid utf-8")
            continue
        try:
            record = json.loads(line, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            diagnostics.append(f"line {lineno}: malformed JSON")
            continue
        if not isinstance(record, dict):
            diagnostics.append(f"line {lineno}: record is not a JSON object")
            continue

        kind = record.get("kind")
        if kind == "probe":
            capability = record.get("capability")
            ok = record.get("ok")
            detail = record.get("detail", "")
            if type(capability) is not str or type(ok) is not bool or type(detail) is not str:
                diagnostics.append(f"line {lineno}: invalid probe record")
                continue
            if capability not in allowed_probes:
                diagnostics.append(f"line {lineno}: unrequested probe capability")
                continue
            probes.append(Probe(capability, ok, _sanitize_detail(detail)))
        elif kind == "data":
            payload = {key: value for key, value in record.items() if key != "kind"}
            try:
                qa_fixture_db.check_record(payload)
            except FixtureRefused:
                diagnostics.append(f"line {lineno}: invalid data record")
                continue
            if (payload["lane"], payload["run_id"]) != (job.lane, job.run_id):
                diagnostics.append(f"line {lineno}: data record lane or run_id mismatch")
                continue
            data.append(payload)
        elif kind == "browser":
            payload = {key: value for key, value in record.items() if key != "kind"}
            try:
                browser_reports.append(qa_browser_evidence.sanitize_report(payload))
            except ValueError:
                diagnostics.append(f"line {lineno}: invalid browser record")
        elif kind == "done":
            complete = True
        else:
            diagnostics.append(f"line {lineno}: unknown record kind")

    assessed = qa_capabilities.assess(qa, job.runner, probes, browser=browser)
    capabilities = tuple(
        Capability(
            cap.name,
            UNAVAILABLE,
            _sanitize_detail(limited[cap.name].detail),
            limited[cap.name].remedy or cap.remedy,
        )
        if cap.name in limited and cap.status != INAPPLICABLE
        else cap
        for cap in assessed
    )
    return Observations(
        capabilities=capabilities,
        data=tuple(data),
        browser=tuple(browser_reports),
        complete=complete,
        diagnostics=tuple(diagnostics),
    )
