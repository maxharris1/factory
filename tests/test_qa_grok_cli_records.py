import ast
import json
from pathlib import Path
from uuid import UUID

import pytest

from lib.qa_runners import grok_cli_records as records, registered
from lib.qa_runners.grok_cli_lifecycle import BoundRun, ServedAttribution
from tests.test_qa_grok_cli_lifecycle import ACCOUNT, AGENT_ID, _make_lifecycle, _raw

VERSION = "2.0.25"
BC_ID, WORKFLOW_ID, SESSION_ID = (str(UUID(int=n)) for n in (1, 2, 3))
TARGET = {
    "bcId": BC_ID, "workflowId": WORKFLOW_ID, "agentSessionId": SESSION_ID,
    "status": "FINISHED", "isArchived": False, "isKilled": False, "modelName": "grok-4.7",
}
GET = json.dumps(TARGET)


def _listing() -> str:
    rows = [
        dict(
            TARGET, bcId=str(UUID(int=i)), workflowId=str(UUID(int=i + 100)),
            agentSessionId=str(UUID(int=i + 200)), status="RUNNING" if i % 2 else "FINISHED",
            isArchived=i == 10, isKilled=i == 12,
        )
        for i in range(10, 29)
    ]
    rows.insert(9, TARGET)
    return "".join(json.dumps(row) + "\n" for row in rows)


LIST = _listing()
PROFILE = records.TrustedProfile(ACCOUNT, "qa-lab", "grok-4.6", "high")
BINDING = records.AttemptBinding(AGENT_ID, BC_ID, WORKFLOW_ID, SESSION_ID, PROFILE)


def test_pinned_replay_baseline_lifecycle_reports_unknown_malformed(tmp_path):
    lifecycle, _, _ = _make_lifecycle(
        tmp_path, {"get": _raw(GET), "list": _raw(LIST)}, bind=False, cli_version=VERSION, max_output_bytes=65536,
    )
    lifecycle.register_run(BoundRun(AGENT_ID, BC_ID, ACCOUNT))
    obs = lifecycle.observe_run(AGENT_ID)
    assert (obs.state, obs.reason) == ("unknown", "malformed")


def test_pinned_replay_matches_single_finished_amid_19():
    get = records.decode_get_record(GET, cli_version=VERSION)
    listing = records.decode_list_records(LIST, cli_version=VERSION)
    assert get.ok and get.record is not None and get.record.status == "FINISHED"
    assert listing.ok and listing.at_limit and len(listing.records) == 20
    assert listing.records.count(get.record) == 1
    obs = records.observe_records(BINDING, GET, LIST, cli_version=VERSION)
    assert (obs.state, obs.reason, obs.remote_status) == ("ended", "matched-terminal", "FINISHED")
    assert obs.terminal_observed and obs.matched_attempt
    assert obs.list_records_seen == 20 and obs.list_at_limit and not obs.absence_proven
    assert obs.claims == records.DownstreamClaims("unknown", "unknown", "unknown", False)
    assert obs.claims.lane_release_permitted is False
    attr = obs.attribution
    assert (attr.reported_model_name, attr.reported_model_name_status) == ("grok-4.7", "observed")
    assert attr.served == ServedAttribution()
    assert attr.remote_account == attr.remote_environment == attr.remote_effort == attr.remote_speed == "unknown"


@pytest.mark.parametrize("version", ["2.0.24", "2.1.0", ""])
def test_pinned_replay_unsupported_version_refused(version):
    get = records.decode_get_record(GET, cli_version=version)
    listing = records.decode_list_records(LIST, cli_version=version)
    obs = records.observe_records(BINDING, GET, LIST, cli_version=version)
    assert not get.ok and not listing.ok
    assert get.error == listing.error == obs.reason == "unsupported-cli-version"
    assert obs.state == "unknown" and not obs.terminal_observed


def test_pinned_replay_bounds_refuse_before_parse():
    limits = records.DecodeLimits(max_get_bytes=3, max_list_bytes=10, max_record_bytes=3)
    assert records.decode_get_record("éé", cli_version=VERSION, limits=limits).error == "oversize"
    assert records.decode_list_records("bad\néé", cli_version=VERSION, limits=limits).error == "oversize"
    assert records.decode_list_records("x\n" * 6, cli_version=VERSION, limits=limits).error == "oversize"
    assert records.decode_list_records("bad\n" + LIST, cli_version=VERSION).error == "oversize"


@pytest.mark.parametrize("get, listing", [
    (GET.replace(BC_ID, SESSION_ID), LIST),
    (GET, LIST.replace(WORKFLOW_ID, SESSION_ID)),
    (GET, LIST.replace(GET + "\n", "")),
    (GET.replace("FINISHED", "OTHER"), LIST.replace("FINISHED", "OTHER")),
    (GET, GET + "\n" + GET),
    (GET, GET + "\n" + GET.replace(BC_ID, WORKFLOW_ID)),
    (GET, json.dumps(dict(TARGET, runs=[], next_cursor="more"))),
    (GET, LIST.replace('"isKilled": false', '"isKilled": true')),
    (GET, LIST.replace('"isArchived": false', '"isArchived": 0')),
    (GET, LIST.replace(GET, GET.replace("FINISHED", "RUNNING"))),
    (GET, LIST.replace(GET, "bad")),
])
def test_pinned_replay_requires_single_corroborated_attempt(get, listing):
    obs = records.observe_records(BINDING, get, listing, cli_version=VERSION)
    assert obs.state in {"unknown", "conflicting"}
    assert not obs.terminal_observed and not obs.matched_attempt and not obs.absence_proven
    assert obs.claims == records.DownstreamClaims()


def test_records_module_offline_and_unregistered():
    path = Path(records.__file__)
    banned = {"subprocess", "socket", "ssl", "urllib", "requests", "httpx", "aiohttp", "http", "os"}
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] not in banned for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in banned
    assert "grok_cli_records" not in path.with_name("__init__.py").read_text(encoding="utf-8")
    assert "grok-cli" not in registered()
