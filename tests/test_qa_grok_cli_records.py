import ast
from dataclasses import fields, replace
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


OTHER_BC, OTHER_WF, OTHER_SESS = (str(UUID(int=n)) for n in (901, 902, 903))
BYSTANDER = dict(TARGET, bcId=OTHER_BC, workflowId=OTHER_WF, agentSessionId=OTHER_SESS)
BYSTANDER_JSON = json.dumps(BYSTANDER)


def _row_json(**overrides) -> str:
    return json.dumps({**TARGET, **overrides})


def _bystander_rows(count: int) -> str:
    rows = [
        dict(
            TARGET,
            bcId=str(UUID(int=1000 + i)),
            workflowId=str(UUID(int=2000 + i)),
            agentSessionId=str(UUID(int=3000 + i)),
        )
        for i in range(count)
    ]
    return "".join(json.dumps(row) + "\n" for row in rows)


def _assert_refused(obs: records.RecordObservation, *, state: str, reason: str) -> None:
    assert (obs.state, obs.reason) == (state, reason)
    assert obs.reason in records.REASON_CODES
    assert obs.terminal_observed is False
    assert obs.matched_attempt is False
    assert obs.absence_proven is False
    assert obs.remote_status == "unknown"
    assert obs.claims == records.DownstreamClaims()
    assert obs.claims.lane_release_permitted is False
    assert obs.attribution == records.RecordAttribution()


_DUP_TOP = GET[:-1] + ', "status": "FINISHED"}'
_DUP_NESTED_DICT = GET[:-1] + ', "meta": {"a": 1, "a": 2}}'
_DUP_NESTED_LIST = GET[:-1] + ', "items": [{"k": 1, "k": 2}]}'
_DUP_BYSTANDER_TOP = BYSTANDER_JSON[:-1] + ', "status": "FINISHED"}'
_DUP_BYSTANDER_NESTED = BYSTANDER_JSON[:-1] + ', "meta": {"nested": {"x": 1, "x": 2}}}'
_DUP_BYSTANDER_LIST = BYSTANDER_JSON[:-1] + ', "items": [1, {"k": "v", "k": "v2"}]}'


@pytest.mark.parametrize("payload", [_DUP_TOP, _DUP_NESTED_DICT, _DUP_NESTED_LIST])
def test_negative_matrix_duplicate_keys_in_get_and_list(payload):
    get_res = records.decode_get_record(payload, cli_version=VERSION)
    assert not get_res.ok and get_res.record is None and get_res.error == "duplicate-key"
    list_res = records.decode_list_records(payload + "\n", cli_version=VERSION)
    assert not list_res.ok and list_res.records == () and list_res.error == "duplicate-key"

    obs_get = records.observe_records(BINDING, payload, LIST, cli_version=VERSION)
    _assert_refused(obs_get, state="unknown", reason="duplicate-key")

    obs_list = records.observe_records(BINDING, GET, payload + "\n", cli_version=VERSION)
    _assert_refused(obs_list, state="unknown", reason="duplicate-key")


@pytest.mark.parametrize(
    "list_payload",
    [
        GET + "\n" + _DUP_BYSTANDER_TOP + "\n",
        _DUP_BYSTANDER_NESTED + "\n" + GET + "\n",
        GET + "\n" + _DUP_BYSTANDER_LIST + "\n",
        "not-json\n" + _DUP_TOP + "\n",
        _DUP_TOP + "\nnot-json\n",
    ],
)
def test_negative_matrix_duplicate_keys_in_bystander_and_mixed_list(list_payload):
    list_res = records.decode_list_records(list_payload, cli_version=VERSION)
    assert not list_res.ok and list_res.error == "duplicate-key"
    obs = records.observe_records(BINDING, GET, list_payload, cli_version=VERSION)
    _assert_refused(obs, state="unknown", reason="duplicate-key")


def test_negative_matrix_duplicate_keys_error_priority():
    obs_dup_over_malformed = records.observe_records(BINDING, "{bad", _DUP_TOP + "\n", cli_version=VERSION)
    _assert_refused(obs_dup_over_malformed, state="unknown", reason="duplicate-key")

    obs_dup_over_malformed_rev = records.observe_records(BINDING, _DUP_TOP, "{bad\n", cli_version=VERSION)
    _assert_refused(obs_dup_over_malformed_rev, state="unknown", reason="duplicate-key")

    limits = records.DecodeLimits(max_get_bytes=len(_DUP_TOP), max_list_bytes=len(_DUP_TOP) + 10)
    obs_oversize_over_dup = records.observe_records(
        BINDING, _DUP_TOP + " ", _DUP_TOP + "\n", cli_version=VERSION, limits=limits
    )
    _assert_refused(obs_oversize_over_dup, state="unknown", reason="oversize")


_DEEP_OBJECT = '{"a":' * 1500 + "1" + "}" * 1500
_DEEP_ARRAY = "[" * 1500 + "]" * 1500

_MALFORMED_SINGLE_PAYLOADS = [
    pytest.param(GET[:-1] + ', "score": NaN}', id="nan"),
    pytest.param(GET[:-1] + ', "score": Infinity}', id="pos-infinity"),
    pytest.param(GET[:-1] + ', "score": -Infinity}', id="neg-infinity"),
    pytest.param(GET[:-1] + ', "score": 1e1000}', id="overflow-pos-float"),
    pytest.param(GET[:-1] + ', "score": -1e1000}', id="overflow-neg-float"),
    pytest.param(GET[:-1] + ', "nested": {"x": [NaN]}}', id="nested-nan"),
    pytest.param(_DEEP_OBJECT, id="deep-nesting-dict"),
    pytest.param(_DEEP_ARRAY, id="deep-nesting-array"),
    pytest.param(GET + GET, id="two-objects-one-line"),
    pytest.param(GET + " " + BYSTANDER_JSON, id="two-objects-spaced"),
    pytest.param(json.dumps([TARGET]), id="json-array"),
    pytest.param(json.dumps({"runs": [TARGET]}), id="legacy-runs-wrapper"),
    pytest.param(json.dumps({"runs": [TARGET], "next_cursor": "c1"}), id="legacy-runs-next-cursor"),
    pytest.param(_row_json(runs=[]), id="forbidden-key-runs"),
    pytest.param(_row_json(next_cursor="c1"), id="forbidden-key-next_cursor"),
    pytest.param(_row_json(next_cursor=None), id="forbidden-key-next_cursor-none"),
    pytest.param(_row_json(cursor="c1"), id="forbidden-key-cursor"),
    pytest.param(_row_json(nextCursor="c1"), id="forbidden-key-nextCursor"),
    pytest.param(_row_json(page_token="p1"), id="forbidden-key-page_token"),
    pytest.param(_row_json(next_page_token="p1"), id="forbidden-key-next_page_token"),
    pytest.param(_row_json(pageToken="p1"), id="forbidden-key-pageToken"),
    pytest.param(_row_json(nextPageToken="p1"), id="forbidden-key-nextPageToken"),
    pytest.param(json.dumps({"id": BC_ID, "account": ACCOUNT, "status": "completed"}), id="legacy-flat-shape"),
    pytest.param(json.dumps({k: v for k, v in TARGET.items() if k != "bcId"}), id="missing-bcId"),
    pytest.param(json.dumps({k: v for k, v in TARGET.items() if k != "workflowId"}), id="missing-workflowId"),
    pytest.param(json.dumps({k: v for k, v in TARGET.items() if k != "agentSessionId"}), id="missing-agentSessionId"),
    pytest.param(json.dumps({k: v for k, v in TARGET.items() if k != "status"}), id="missing-status"),
    pytest.param(json.dumps({k: v for k, v in TARGET.items() if k != "isArchived"}), id="missing-isArchived"),
    pytest.param(json.dumps({k: v for k, v in TARGET.items() if k != "isKilled"}), id="missing-isKilled"),
    pytest.param(_row_json(bcId=""), id="blank-bcId"),
    pytest.param(_row_json(workflowId="   "), id="whitespace-workflowId"),
    pytest.param(_row_json(agentSessionId=None), id="null-agentSessionId"),
    pytest.param(_row_json(status=123), id="int-status"),
    pytest.param(_row_json(bcId="a\nb"), id="newline-in-bcId"),
    pytest.param(_row_json(status="FIN\x00ISHED"), id="escaped-nul-in-status"),
    pytest.param(_row_json(isArchived=0), id="int-isArchived"),
    pytest.param(_row_json(isKilled="false"), id="str-isKilled"),
    pytest.param(_row_json(isKilled=None), id="null-isKilled"),
    pytest.param("\x00", id="raw-nul-only"),
    pytest.param(GET + "\x00", id="raw-nul-trailing"),
    pytest.param("\ud800", id="lone-surrogate-only"),
    pytest.param(GET + "\ud800", id="lone-surrogate-trailing"),
    pytest.param(None, id="non-string-none"),
    pytest.param(123, id="non-string-int"),
    pytest.param(b"{}", id="non-string-bytes"),
    pytest.param(TARGET, id="non-string-dict"),
]


@pytest.mark.parametrize("payload", _MALFORMED_SINGLE_PAYLOADS)
def test_negative_matrix_malformed_json_and_wrappers(payload):
    get_res = records.decode_get_record(payload, cli_version=VERSION)
    assert not get_res.ok and get_res.error == "malformed"

    list_input = payload + "\n" if isinstance(payload, str) else payload
    list_res = records.decode_list_records(list_input, cli_version=VERSION)
    assert not list_res.ok and list_res.error == "malformed"

    obs_get = records.observe_records(BINDING, payload, LIST, cli_version=VERSION)
    _assert_refused(obs_get, state="unknown", reason="malformed")

    obs_list = records.observe_records(BINDING, GET, list_input, cli_version=VERSION)
    _assert_refused(obs_list, state="unknown", reason="malformed")


@pytest.mark.parametrize(
    "list_payload",
    [
        pytest.param(GET + "\n\n" + BYSTANDER_JSON + "\n", id="blank-internal-line"),
        pytest.param(GET + "\n   \n" + BYSTANDER_JSON + "\n", id="whitespace-internal-line"),
        pytest.param("\n" + GET + "\n", id="blank-leading-line"),
        pytest.param(GET + "\n\n", id="blank-trailing-line"),
        pytest.param(json.dumps(TARGET, indent=2), id="pretty-printed-object-in-list"),
    ],
)
def test_negative_matrix_malformed_ndjson_lines(list_payload):
    list_res = records.decode_list_records(list_payload, cli_version=VERSION)
    assert not list_res.ok and list_res.error == "malformed"
    obs = records.observe_records(BINDING, GET, list_payload, cli_version=VERSION)
    _assert_refused(obs, state="unknown", reason="malformed")


def test_negative_matrix_no_invented_pagination_surface():
    forbidden = {
        "cursor",
        "next_cursor",
        "nextCursor",
        "page_token",
        "next_page_token",
        "pageToken",
        "nextPageToken",
        "paginate",
        "fetch_next_page",
    }
    list_fields = {f.name for f in fields(records.ListDecodeResult)}
    obs_fields = {f.name for f in fields(records.RecordObservation)}
    assert forbidden.isdisjoint(list_fields)
    assert forbidden.isdisjoint(obs_fields)
    assert forbidden.isdisjoint(dir(records))


def test_negative_matrix_pre_parse_bounds(monkeypatch):
    def _must_not_parse(_raw: str):
        pytest.fail("_loads_strict_json must not be called on pre-parse refusal")

    monkeypatch.setattr(records, "_loads_strict_json", _must_not_parse)

    limits = records.DecodeLimits(max_get_bytes=5, max_list_bytes=12, max_record_bytes=5, max_list_records=3)

    assert records.decode_get_record("ééé", cli_version=VERSION, limits=limits).error == "oversize"
    assert records.decode_get_record("123456", cli_version=VERSION, limits=limits).error == "oversize"
    assert records.decode_list_records("ééééééé", cli_version=VERSION, limits=limits).error == "oversize"
    assert records.decode_list_records("ok\nééé\nok", cli_version=VERSION, limits=limits).error == "oversize"
    assert records.decode_list_records("a\nb\nc\nd\n", cli_version=VERSION, limits=limits).error == "oversize"
    assert records.decode_list_records("x\n" * 21, cli_version=VERSION).error == "oversize"

    assert records.decode_get_record("a\x00b", cli_version=VERSION, limits=limits).error == "malformed"
    assert records.decode_get_record("\ud800", cli_version=VERSION, limits=limits).error == "malformed"
    assert records.decode_list_records("a\x00b", cli_version=VERSION, limits=limits).error == "malformed"
    assert records.decode_list_records("\ud800", cli_version=VERSION, limits=limits).error == "malformed"

    obs_get = records.observe_records(BINDING, "ééé", "", cli_version=VERSION, limits=limits)
    _assert_refused(obs_get, state="unknown", reason="oversize")

    obs_list = records.observe_records(BINDING, "", "ok\nééé", cli_version=VERSION, limits=limits)
    _assert_refused(obs_list, state="unknown", reason="oversize")

    obs_count = records.observe_records(BINDING, "", "x\n" * 21, cli_version=VERSION)
    _assert_refused(obs_count, state="unknown", reason="oversize")


@pytest.mark.parametrize("field_name", ["max_get_bytes", "max_list_bytes", "max_record_bytes", "max_list_records"])
@pytest.mark.parametrize("bad_value", [0, -1, False, True, 1.5, "10", None])
def test_negative_matrix_pre_parse_bounds_invalid_limits(field_name, bad_value):
    with pytest.raises(ValueError):
        records.DecodeLimits(**{field_name: bad_value})


def _bypassed_binding(**attrs) -> records.AttemptBinding:
    inst = object.__new__(records.AttemptBinding)
    for key, value in attrs.items():
        object.__setattr__(inst, key, value)
    return inst


def _bypassed_profile(**attrs) -> records.TrustedProfile:
    inst = object.__new__(records.TrustedProfile)
    for key, value in attrs.items():
        object.__setattr__(inst, key, value)
    return inst


@pytest.mark.parametrize(
    "bad_binding",
    [
        pytest.param(None, id="none"),
        pytest.param("not-a-binding", id="str"),
        pytest.param({}, id="dict"),
        pytest.param(PROFILE, id="profile-not-binding"),
        pytest.param(_bypassed_binding(), id="bypassed-empty"),
        pytest.param(
            _bypassed_binding(attempt_id=AGENT_ID, bc_id=BC_ID, workflow_id=WORKFLOW_ID, agent_session_id=SESSION_ID),
            id="bypassed-missing-profile",
        ),
        pytest.param(
            _bypassed_binding(
                attempt_id=AGENT_ID, bc_id="", workflow_id=WORKFLOW_ID, agent_session_id=SESSION_ID, profile=PROFILE
            ),
            id="bypassed-empty-bc-id",
        ),
        pytest.param(
            _bypassed_binding(
                attempt_id=AGENT_ID, bc_id=BC_ID, workflow_id=BC_ID, agent_session_id=SESSION_ID, profile=PROFILE
            ),
            id="bypassed-colliding-ids",
        ),
        pytest.param(
            _bypassed_binding(
                attempt_id=AGENT_ID,
                bc_id=BC_ID,
                workflow_id=WORKFLOW_ID,
                agent_session_id=SESSION_ID,
                profile=_bypassed_profile(account="", environment_name="qa-lab", requested_model=None, requested_effort=None),
            ),
            id="bypassed-invalid-profile",
        ),
    ],
)
def test_negative_matrix_absent_and_incomplete_binding(bad_binding, monkeypatch):
    def _must_not_decode(*_args, **_kwargs):
        pytest.fail("decode must not run when binding is absent or incomplete")

    monkeypatch.setattr(records, "decode_get_record", _must_not_decode)
    monkeypatch.setattr(records, "decode_list_records", _must_not_decode)

    obs = records.observe_records(bad_binding, "{bad", "{bad", cli_version=VERSION)
    _assert_refused(obs, state="unknown", reason="absent-binding")
    assert obs.cli_version == VERSION

    obs_bad_ver = records.observe_records(bad_binding, "{bad", "{bad", cli_version="2.0.24")
    _assert_refused(obs_bad_ver, state="unknown", reason="unsupported-cli-version")
    assert obs_bad_ver.cli_version == "unknown"


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param(dict(attempt_id="", bc_id=BC_ID, workflow_id=WORKFLOW_ID, agent_session_id=SESSION_ID, profile=PROFILE), id="empty-attempt"),
        pytest.param(dict(attempt_id=AGENT_ID, bc_id="  ", workflow_id=WORKFLOW_ID, agent_session_id=SESSION_ID, profile=PROFILE), id="blank-bc"),
        pytest.param(dict(attempt_id=AGENT_ID, bc_id=BC_ID, workflow_id="a\nb", agent_session_id=SESSION_ID, profile=PROFILE), id="newline-wf"),
        pytest.param(dict(attempt_id=AGENT_ID, bc_id=BC_ID, workflow_id=WORKFLOW_ID, agent_session_id="a\x00b", profile=PROFILE), id="nul-sess"),
        pytest.param(dict(attempt_id=AGENT_ID, bc_id=BC_ID, workflow_id=WORKFLOW_ID, agent_session_id=SESSION_ID, profile="bad"), id="bad-profile"),
        pytest.param(dict(attempt_id=AGENT_ID, bc_id=BC_ID, workflow_id=BC_ID, agent_session_id=SESSION_ID, profile=PROFILE), id="bc-eq-wf"),
        pytest.param(dict(attempt_id=AGENT_ID, bc_id=BC_ID, workflow_id=WORKFLOW_ID, agent_session_id=BC_ID, profile=PROFILE), id="bc-eq-sess"),
        pytest.param(dict(attempt_id=AGENT_ID, bc_id=BC_ID, workflow_id=SESSION_ID, agent_session_id=SESSION_ID, profile=PROFILE), id="wf-eq-sess"),
        pytest.param(dict(attempt_id=AGENT_ID, bc_id=BC_ID, workflow_id=BC_ID, agent_session_id=BC_ID, profile=PROFILE), id="all-three-equal"),
    ],
)
def test_negative_matrix_binding_constructor_rejects_invalid_and_colliding(kwargs):
    with pytest.raises(ValueError):
        records.AttemptBinding(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param(dict(account="", environment_name="qa-lab"), id="empty-account"),
        pytest.param(dict(account=ACCOUNT, environment_name="  "), id="blank-env"),
        pytest.param(dict(account=ACCOUNT, environment_name="qa-lab", requested_model=""), id="empty-model"),
        pytest.param(dict(account=ACCOUNT, environment_name="qa-lab", requested_effort="a\nb"), id="newline-effort"),
    ],
)
def test_negative_matrix_profile_constructor_rejects_invalid(kwargs):
    with pytest.raises(ValueError):
        records.TrustedProfile(**kwargs)


@pytest.mark.parametrize(
    "get_overrides",
    [
        pytest.param({"bcId": OTHER_BC}, id="1-id-bc-mismatch"),
        pytest.param({"workflowId": OTHER_WF}, id="1-id-wf-mismatch"),
        pytest.param({"agentSessionId": OTHER_SESS}, id="1-id-sess-mismatch"),
        pytest.param({"bcId": OTHER_BC, "workflowId": OTHER_WF}, id="2-id-mismatch"),
        pytest.param({"bcId": OTHER_BC, "workflowId": OTHER_WF, "agentSessionId": OTHER_SESS}, id="3-id-mismatch"),
        pytest.param({"bcId": WORKFLOW_ID, "workflowId": BC_ID}, id="swap-bc-wf"),
        pytest.param({"workflowId": SESSION_ID, "agentSessionId": WORKFLOW_ID}, id="swap-wf-sess"),
        pytest.param({"bcId": SESSION_ID, "agentSessionId": BC_ID}, id="swap-bc-sess"),
        pytest.param({"bcId": WORKFLOW_ID, "workflowId": SESSION_ID, "agentSessionId": BC_ID}, id="rotate-all-3"),
        pytest.param({"bcId": BC_ID, "workflowId": BC_ID}, id="repeated-slot"),
        pytest.param({"bcId": AGENT_ID}, id="attempt-id-in-bcId"),
    ],
)
@pytest.mark.parametrize("list_raw,list_complete", [(LIST, True), ("", True), (LIST, False)])
def test_negative_matrix_identifier_conflicts_in_get(get_overrides, list_raw, list_complete):
    obs = records.observe_records(
        BINDING, _row_json(**get_overrides), list_raw, cli_version=VERSION, list_complete=list_complete
    )
    _assert_refused(obs, state="conflicting", reason="conflicting-identifiers")


@pytest.mark.parametrize(
    "conflict_row",
    [
        pytest.param(_row_json(workflowId=OTHER_WF, agentSessionId=OTHER_SESS), id="partial-bc-only"),
        pytest.param(_row_json(bcId=OTHER_BC, agentSessionId=OTHER_SESS), id="partial-wf-only"),
        pytest.param(_row_json(bcId=OTHER_BC, workflowId=OTHER_WF), id="partial-sess-only"),
        pytest.param(_row_json(agentSessionId=OTHER_SESS), id="partial-bc-and-wf"),
        pytest.param(_row_json(bcId=WORKFLOW_ID, workflowId=BC_ID), id="swap-bc-wf"),
        pytest.param(_row_json(bcId=WORKFLOW_ID, workflowId=SESSION_ID, agentSessionId=BC_ID), id="rotate-all-3"),
        pytest.param(_row_json(bcId=OTHER_BC, workflowId=BC_ID, agentSessionId=OTHER_SESS), id="cross-slot-single-overlap"),
        pytest.param(_row_json(workflowId=BC_ID, agentSessionId=BC_ID), id="repeated-slot"),
    ],
)
@pytest.mark.parametrize(
    "arrangement",
    [
        "alone",
        "exact-first",
        "conflict-first",
        "dup-exact-then-conflict",
        "conflict-then-dup-exact",
    ],
)
@pytest.mark.parametrize("get_raw,list_complete", [(GET, True), ("", True), (GET, False)])
def test_negative_matrix_identifier_conflicts_in_list(conflict_row, arrangement, get_raw, list_complete):
    if arrangement == "alone":
        rows = [BYSTANDER_JSON, conflict_row]
    elif arrangement == "exact-first":
        rows = [GET, conflict_row]
    elif arrangement == "conflict-first":
        rows = [conflict_row, GET]
    elif arrangement == "dup-exact-then-conflict":
        rows = [GET, GET, conflict_row]
    else:
        rows = [conflict_row, GET, GET]
    list_raw = "\n".join(rows) + "\n"
    obs = records.observe_records(BINDING, get_raw, list_raw, cli_version=VERSION, list_complete=list_complete)
    _assert_refused(obs, state="conflicting", reason="conflicting-identifiers")


@pytest.mark.parametrize(
    "list_raw",
    [
        pytest.param(GET + "\n" + GET + "\n", id="two-exact"),
        pytest.param(BYSTANDER_JSON + "\n" + GET + "\n" + BYSTANDER_JSON + "\n" + GET + "\n", id="interleaved-exact"),
        pytest.param(GET + "\n" + _row_json(status="RUNNING") + "\n", id="dup-exact-different-status"),
    ],
)
@pytest.mark.parametrize("get_raw,list_complete", [(GET, True), ("", True), (GET, False)])
def test_negative_matrix_identifier_ambiguity_in_list(list_raw, get_raw, list_complete):
    obs = records.observe_records(BINDING, get_raw, list_raw, cli_version=VERSION, list_complete=list_complete)
    _assert_refused(obs, state="conflicting", reason="ambiguous-match")


@pytest.mark.parametrize(
    "get_status,list_status",
    [
        ("FINISHED", "RUNNING"),
        ("RUNNING", "FINISHED"),
        ("FINISHED", "FAILED"),
    ],
)
@pytest.mark.parametrize("list_complete", [True, False])
def test_negative_matrix_conflicting_status(get_status, list_status, list_complete):
    obs = records.observe_records(
        BINDING,
        _row_json(status=get_status),
        _row_json(status=list_status) + "\n",
        cli_version=VERSION,
        list_complete=list_complete,
    )
    _assert_refused(obs, state="conflicting", reason="conflicting-status")


@pytest.mark.parametrize(
    "get_raw,list_raw,list_complete,expected_reason,expected_at_limit",
    [
        pytest.param(GET, LIST, False, "list-incomplete", True, id="incomplete-with-match"),
        pytest.param(GET, _bystander_rows(5), False, "list-incomplete", False, id="incomplete-missing-row"),
        pytest.param(GET, "", False, "list-incomplete", False, id="incomplete-empty-list"),
        pytest.param("", LIST, False, "list-incomplete", True, id="incomplete-empty-get"),
        pytest.param(GET, LIST, None, "list-incomplete", True, id="non-true-list-complete"),
        pytest.param(GET, _bystander_rows(20), True, "list-incomplete", True, id="at-limit-20-missing-row"),
        pytest.param(GET, _bystander_rows(19), True, "not-listed", False, id="under-limit-19-missing-row"),
        pytest.param(GET, _bystander_rows(1), True, "not-listed", False, id="under-limit-1-missing-row"),
        pytest.param("", LIST, True, "no-remote-evidence", True, id="empty-get"),
        pytest.param("   \n\t", LIST, True, "no-remote-evidence", True, id="whitespace-get"),
        pytest.param(GET, "", True, "no-remote-evidence", False, id="empty-list"),
        pytest.param(GET, "  \n\t ", True, "no-remote-evidence", False, id="whitespace-list"),
        pytest.param("", "", True, "no-remote-evidence", False, id="both-empty"),
    ],
)
def test_negative_matrix_non_absence_guarantees(
    get_raw, list_raw, list_complete, expected_reason, expected_at_limit
):
    obs = records.observe_records(
        BINDING, get_raw, list_raw, cli_version=VERSION, list_complete=list_complete
    )
    _assert_refused(obs, state="unknown", reason=expected_reason)
    assert obs.list_at_limit is expected_at_limit


def test_negative_matrix_reason_codes_closed_set():
    assert records.REASON_CODES == frozenset(
        {
            "matched-terminal",
            "absent-binding",
            "unsupported-cli-version",
            "oversize",
            "duplicate-key",
            "malformed",
            "no-remote-evidence",
            "not-listed",
            "list-incomplete",
            "conflicting-identifiers",
            "conflicting-status",
            "contradictory-flags",
            "ambiguous-match",
            "unrecognized-status",
        }
    )


_ABSENT = object()


def _row_with_model(model_value: object = _ABSENT, **overrides: object) -> str:
    row: dict[str, object] = {**TARGET, **overrides}
    if model_value is _ABSENT:
        row.pop("modelName", None)
    else:
        row["modelName"] = model_value
    return json.dumps(row)


@pytest.mark.parametrize(
    "get_model,list_model,expected_name,expected_status",
    [
        pytest.param("grok-4.7", "grok-4.7", "grok-4.7", "observed", id="safe-equal"),
        pytest.param("grok-4-fast", "grok-4-fast", "grok-4-fast", "observed", id="safe-equal-hyphen"),
        pytest.param(_ABSENT, _ABSENT, None, "unknown", id="both-absent"),
        pytest.param(None, None, None, "unknown", id="both-null"),
        pytest.param(_ABSENT, None, None, "unknown", id="absent-vs-null"),
        pytest.param(
            "xai-1234567890abcdefghij1234", "xai-1234567890abcdefghij1234", None, "unknown", id="both-xai-key"
        ),
        pytest.param("grok-api-key", "grok-api-key", None, "unknown", id="both-api-key"),
        pytest.param("grok-bearer-1", "grok-secret-2", None, "unknown", id="both-secret-words"),
        pytest.param("grok-auto", "grok-auto", None, "unknown", id="both-grok-auto"),
        pytest.param("grok-default", "grok-latest", None, "unknown", id="both-unresolved-auto"),
        pytest.param("grok-unknown", "grok-unknown", None, "unknown", id="both-grok-unknown"),
        pytest.param("grok", "grok", None, "unknown", id="both-bare-grok"),
        pytest.param("GROK-4.7", "GROK-4.7", None, "unknown", id="both-uppercase"),
        pytest.param("free text with spaces", "free text with spaces", None, "unknown", id="both-free-text"),
        pytest.param("free text with spaces", _ABSENT, None, "unknown", id="unsafe-free-text-vs-absent"),
        pytest.param(42, 42, None, "unknown", id="both-int"),
        pytest.param(["grok-4.7"], ["grok-4.7"], None, "unknown", id="both-list"),
        pytest.param({"name": "grok-4.7"}, True, None, "unknown", id="dict-vs-bool"),
        pytest.param("grok-" + "a" * 65, "grok-" + "a" * 65, None, "unknown", id="both-over-64-chars"),
        pytest.param("grok-4.7", _ABSENT, None, "conflicting", id="safe-vs-absent"),
        pytest.param(_ABSENT, "grok-4.7", None, "conflicting", id="absent-vs-safe"),
        pytest.param("grok-4.7", None, None, "conflicting", id="safe-vs-null"),
        pytest.param(None, "grok-4.7", None, "conflicting", id="null-vs-safe"),
        pytest.param("grok-4.7", "xai-1234567890abcdefghij1234", None, "conflicting", id="safe-vs-xai-key"),
        pytest.param("grok-4.7", "grok-api-key", None, "conflicting", id="safe-vs-api-key"),
        pytest.param("grok-4.7", "grok-auto", None, "conflicting", id="safe-vs-grok-auto"),
        pytest.param("grok-4.7", "grok", None, "conflicting", id="safe-vs-bare-grok"),
        pytest.param("grok-4.7", "GROK-4.7", None, "conflicting", id="safe-vs-uppercase"),
        pytest.param("grok-4.7", "free text with spaces", None, "conflicting", id="safe-vs-free-text"),
        pytest.param("grok-4.7", 42, None, "conflicting", id="safe-vs-int"),
        pytest.param(["grok-4.7"], "grok-4.7", None, "conflicting", id="list-vs-safe"),
        pytest.param("grok-4.7", "grok-4.6", None, "conflicting", id="two-different-safe-slugs"),
    ],
)
def test_attribution_model_name_matrix(get_model, list_model, expected_name, expected_status):
    get_raw = _row_with_model(get_model)
    list_raw = _row_with_model(list_model) + "\n"
    obs = records.observe_records(BINDING, get_raw, list_raw, cli_version=VERSION)
    assert (obs.state, obs.reason, obs.remote_status) == ("ended", "matched-terminal", "FINISHED")
    assert obs.terminal_observed is True and obs.matched_attempt is True
    assert obs.claims == records.DownstreamClaims()
    attr = obs.attribution
    assert (attr.reported_model_name, attr.reported_model_name_status) == (expected_name, expected_status)
    assert attr.served == ServedAttribution()
    assert attr.served.model is None and attr.served.effort is None
    assert attr.served.model_status == "unknown" and attr.served.effort_status == "unknown"


@pytest.mark.parametrize(
    "name,status",
    [
        pytest.param(None, "observed", id="observed-none"),
        pytest.param("xai-1234567890abcdefghij1234", "observed", id="observed-xai-key"),
        pytest.param("grok-api-key", "observed", id="observed-api-key"),
        pytest.param("grok-auto", "observed", id="observed-grok-auto"),
        pytest.param("grok", "observed", id="observed-bare-grok"),
        pytest.param("GROK-4.7", "observed", id="observed-uppercase"),
        pytest.param("free text with spaces", "observed", id="observed-free-text"),
        pytest.param(123, "observed", id="observed-int"),
        pytest.param(["grok-4.7"], "observed", id="observed-list"),
        pytest.param("grok-4.7", "unknown", id="unknown-with-safe-name"),
        pytest.param("free text", "unknown", id="unknown-with-unsafe-name"),
        pytest.param("grok-4.7", "conflicting", id="conflicting-with-safe-name"),
        pytest.param("free text", "conflicting", id="conflicting-with-unsafe-name"),
        pytest.param(None, "", id="bad-status-empty"),
        pytest.param(None, "matched", id="bad-status-matched"),
        pytest.param("grok-4.7", "OBSERVED", id="bad-status-uppercase"),
        pytest.param(None, None, id="bad-status-none"),
        pytest.param(None, 123, id="bad-status-int"),
        pytest.param(None, ["observed"], id="bad-status-list"),
    ],
)
def test_attribution_record_rejects_inconsistent_construction(name, status):
    with pytest.raises(ValueError) as exc_info:
        records.RecordAttribution(name, status)
    if isinstance(name, str) and name:
        assert name not in str(exc_info.value)
    if isinstance(status, str) and status and status not in {"observed", "unknown", "conflicting"}:
        assert status not in str(exc_info.value)


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"served": ServedAttribution("grok-4.7", None, "observed", "unknown")}, id="served"),
        pytest.param({"remote_account": ACCOUNT}, id="remote-account"),
        pytest.param({"remote_effort": "high"}, id="remote-effort"),
        pytest.param({"remote_speed": "fast"}, id="remote-speed"),
        pytest.param({"remote_environment": "qa-lab"}, id="remote-environment"),
    ],
)
def test_attribution_record_rejects_fixed_field_kwargs(kwargs):
    with pytest.raises(TypeError):
        records.RecordAttribution(**kwargs)
    with pytest.raises(ValueError):
        replace(records.RecordAttribution(), **kwargs)


@pytest.mark.parametrize(
    "profile,row_model,extra_keys,expected_name,expected_status",
    [
        pytest.param(
            records.TrustedProfile("acct-a", "env-a", "grok-4.6", "high"),
            _ABSENT,
            {},
            None,
            "unknown",
            id="absent-model-no-extra-keys",
        ),
        pytest.param(
            records.TrustedProfile("acct-a", "env-a", "grok-4.6", "high"),
            "grok-4.7",
            {},
            "grok-4.7",
            "observed",
            id="present-model-no-extra-keys",
        ),
        pytest.param(
            records.TrustedProfile("acct-a", "env-a", "grok-4.6", "high"),
            "grok-4.7",
            {
                "account": "remote-acct",
                "effort": "max",
                "speed": "turbo",
                "environment": "remote-env",
                "environmentName": "remote-env-name",
            },
            "grok-4.7",
            "observed",
            id="cli-remote-keys-ignored",
        ),
        pytest.param(
            records.TrustedProfile("acct-a", "env-a", "grok-4.7", "high"),
            "grok-4.7",
            {},
            "grok-4.7",
            "observed",
            id="requested-model-matches-row",
        ),
        pytest.param(
            records.TrustedProfile("acct-a", "env-a", "grok-4.6", "high"),
            _ABSENT,
            {"account": "remote-acct", "effort": "high", "speed": "fast", "environment": "env-a"},
            None,
            "unknown",
            id="requested-model-differs-and-row-absent",
        ),
        pytest.param(
            records.TrustedProfile("acct-a", "env-a", None, None),
            "grok-4.7",
            {},
            "grok-4.7",
            "observed",
            id="profile-without-requested-model",
        ),
    ],
)
def test_attribution_never_synthesized_from_profile(
    profile, row_model, extra_keys, expected_name, expected_status
):
    binding = records.AttemptBinding(AGENT_ID, BC_ID, WORKFLOW_ID, SESSION_ID, profile)
    row = _row_with_model(row_model, **extra_keys)
    obs = records.observe_records(binding, row, row + "\n", cli_version=VERSION)
    assert (obs.state, obs.reason, obs.remote_status) == ("ended", "matched-terminal", "FINISHED")
    attr = obs.attribution
    assert (attr.reported_model_name, attr.reported_model_name_status) == (expected_name, expected_status)
    assert attr.served == ServedAttribution()
    assert attr.served.model is None and attr.served.effort is None
    assert attr.remote_account == "unknown"
    assert attr.remote_effort == "unknown"
    assert attr.remote_speed == "unknown"
    assert attr.remote_environment == "unknown"


_PRIVACY_SENTINELS = {
    "attempt": "SENTINEL_ATTEMPT_9a1b",
    "bc": "SENTINEL_BC_2c3d",
    "wf": "SENTINEL_WF_4e5f",
    "sess": "SENTINEL_SESS_6a7b",
    "other_bc": "SENTINEL_OTHER_BC_8c9d",
    "other_wf": "SENTINEL_OTHER_WF_0e1f",
    "other_sess": "SENTINEL_OTHER_SESS_2a3b",
    "account": "SENTINEL_ACCOUNT_4c5d",
    "env": "SENTINEL_ENV_6e7f",
    "req_model": "SENTINEL_REQ_MODEL_8a9b",
    "req_effort": "SENTINEL_REQ_EFFORT_0c1d",
    "unsafe_model": "SENTINEL_UNSAFE_MODEL_2e3f free text",
    "bad_status": "SENTINEL_STATUS_4a5b",
    "dup_key": "SENTINEL_DUP_KEY_6c7d",
    "free_text": "SENTINEL_FREE_TEXT_8e9f",
    "malformed_line": "SENTINEL_MALFORMED_LINE_0a1b",
    "bad_version": "SENTINEL_CLI_VER_2c3d",
}


def _sentinel_row(
    *,
    bc: str = _PRIVACY_SENTINELS["bc"],
    wf: str = _PRIVACY_SENTINELS["wf"],
    sess: str = _PRIVACY_SENTINELS["sess"],
    status: str = "FINISHED",
    is_archived: bool = False,
    is_killed: bool = False,
    model_name: object = _PRIVACY_SENTINELS["unsafe_model"],
) -> str:
    return json.dumps(
        {
            "bcId": bc,
            "workflowId": wf,
            "agentSessionId": sess,
            "status": status,
            "isArchived": is_archived,
            "isKilled": is_killed,
            "modelName": model_name,
            "extraFreeText": _PRIVACY_SENTINELS["free_text"],
        }
    )


def _privacy_case(reason: str):
    s = _PRIVACY_SENTINELS
    profile = records.TrustedProfile(s["account"], s["env"], s["req_model"], s["req_effort"])
    binding = records.AttemptBinding(s["attempt"], s["bc"], s["wf"], s["sess"], profile)
    base_row = _sentinel_row()
    bystander = _sentinel_row(bc=s["other_bc"], wf=s["other_wf"], sess=s["other_sess"])
    limits = records.DecodeLimits()
    cli_version = VERSION
    list_complete = True

    if reason == "matched-terminal":
        return binding, base_row, base_row + "\n", cli_version, limits, list_complete
    if reason == "absent-binding":
        return None, base_row, base_row + "\n", cli_version, limits, list_complete
    if reason == "unsupported-cli-version":
        return binding, base_row, base_row + "\n", s["bad_version"], limits, list_complete
    if reason == "oversize":
        limits = records.DecodeLimits(max_get_bytes=10, max_list_bytes=10, max_record_bytes=10)
        return binding, base_row, base_row + "\n", cli_version, limits, list_complete
    if reason == "duplicate-key":
        dup_row = base_row[:-1] + f', "{s["dup_key"]}": 1, "{s["dup_key"]}": 2}}'
        return binding, dup_row, dup_row + "\n", cli_version, limits, list_complete
    if reason == "malformed":
        return binding, s["malformed_line"], s["malformed_line"] + "\n", cli_version, limits, list_complete
    if reason == "no-remote-evidence":
        return binding, "", base_row + "\n", cli_version, limits, list_complete
    if reason == "not-listed":
        return binding, base_row, bystander + "\n", cli_version, limits, list_complete
    if reason == "list-incomplete":
        return binding, base_row, base_row + "\n", cli_version, limits, False
    if reason == "conflicting-identifiers":
        conflict = _sentinel_row(bc=s["other_bc"])
        return binding, conflict, base_row + "\n", cli_version, limits, list_complete
    if reason == "conflicting-status":
        running = _sentinel_row(status=s["bad_status"])
        return binding, base_row, running + "\n", cli_version, limits, list_complete
    if reason == "contradictory-flags":
        killed = _sentinel_row(is_killed=True)
        return binding, killed, base_row + "\n", cli_version, limits, list_complete
    if reason == "ambiguous-match":
        return binding, base_row, base_row + "\n" + base_row + "\n", cli_version, limits, list_complete
    if reason == "unrecognized-status":
        bad = _sentinel_row(status=s["bad_status"])
        return binding, bad, bad + "\n", cli_version, limits, list_complete
    raise AssertionError(f"unhandled reason: {reason}")


@pytest.mark.parametrize("reason", sorted(records.REASON_CODES))
def test_privacy_sentinels_never_echoed(reason):
    binding, get_raw, list_raw, cli_version, limits, list_complete = _privacy_case(reason)
    get_res = records.decode_get_record(get_raw, cli_version=cli_version, limits=limits)
    list_res = records.decode_list_records(list_raw, cli_version=cli_version, limits=limits)
    obs = records.observe_records(
        binding, get_raw, list_raw, cli_version=cli_version, limits=limits, list_complete=list_complete
    )
    assert obs.reason == reason
    assert obs.remote_status == ("FINISHED" if reason == "matched-terminal" else "unknown")

    surfaces = [
        repr(obs),
        str(obs),
        repr(obs.attribution),
        str(obs.attribution),
        repr(get_res),
        str(get_res),
        repr(list_res),
        str(list_res),
    ]
    if binding is not None:
        surfaces.extend([repr(binding), str(binding), repr(binding.profile), str(binding.profile)])

    for sentinel in _PRIVACY_SENTINELS.values():
        for text in surfaces:
            assert sentinel not in text


def test_privacy_sentinels_never_echoed_in_constructor_errors():
    s = _PRIVACY_SENTINELS
    profile = records.TrustedProfile(s["account"], s["env"], s["req_model"], s["req_effort"])
    bad_calls = [
        lambda: records.TrustedProfile(s["account"] + "\n", s["env"]),
        lambda: records.TrustedProfile(s["account"], s["env"] + "\x00"),
        lambda: records.TrustedProfile(s["account"], s["env"], requested_model=s["req_model"] + "\r"),
        lambda: records.TrustedProfile(s["account"], s["env"], requested_effort=s["req_effort"] + "\n"),
        lambda: records.AttemptBinding(s["attempt"] + "\n", s["bc"], s["wf"], s["sess"], profile),
        lambda: records.AttemptBinding(s["attempt"], s["bc"], s["bc"], s["sess"], profile),
        lambda: records.AttemptBinding(s["attempt"], s["bc"], s["wf"], s["sess"], s["account"]),
        lambda: records.RecordAttribution(s["unsafe_model"], "observed"),
        lambda: records.RecordAttribution(None, s["bad_status"]),
    ]
    for call in bad_calls:
        with pytest.raises(ValueError) as exc_info:
            call()
        message = str(exc_info.value)
        for sentinel in s.values():
            assert sentinel not in message


@pytest.mark.parametrize(
    "status",
    ["finished", "Finished", "RUNNING", "FAILED", "CANCELLED", "KILLED", "ARCHIVED", "QUEUED", "FINISHED "],
)
def test_unrecognized_status_matrix(status):
    row = _row_json(status=status)
    obs = records.observe_records(BINDING, row, row + "\n", cli_version=VERSION)
    _assert_refused(obs, state="unknown", reason="unrecognized-status")


@pytest.mark.parametrize(
    "get_flags,list_flags",
    [
        ({"isKilled": True}, {}),
        ({}, {"isKilled": True}),
        ({"isArchived": True}, {"isKilled": True}),
        ({"isArchived": True, "isKilled": True}, {"isArchived": True, "isKilled": True}),
    ],
)
def test_unrecognized_status_wins_over_contradictory_flags(get_flags, list_flags):
    get_row = _row_json(status="RUNNING", **get_flags)
    list_row = _row_json(status="RUNNING", **list_flags) + "\n"
    obs = records.observe_records(BINDING, get_row, list_row, cli_version=VERSION)
    _assert_refused(obs, state="unknown", reason="unrecognized-status")


@pytest.mark.parametrize(
    "flags",
    [
        pytest.param({"isArchived": True}, id="archived"),
        pytest.param({"isKilled": True}, id="killed"),
        pytest.param({"isArchived": True, "isKilled": True}, id="archived-and-killed"),
    ],
)
@pytest.mark.parametrize("location", ["get-only", "list-only", "both"])
def test_contradictory_flags_matrix(flags, location):
    get_row = _row_json(**flags) if location in {"get-only", "both"} else GET
    list_row = (_row_json(**flags) if location in {"list-only", "both"} else GET) + "\n"
    obs = records.observe_records(BINDING, get_row, list_row, cli_version=VERSION)
    _assert_refused(obs, state="unknown", reason="contradictory-flags")


def test_archived_killed_bystanders_permitted():
    bystanders = [
        dict(
            TARGET,
            bcId=str(UUID(int=401)),
            workflowId=str(UUID(int=501)),
            agentSessionId=str(UUID(int=601)),
            isArchived=True,
        ),
        dict(
            TARGET,
            bcId=str(UUID(int=402)),
            workflowId=str(UUID(int=502)),
            agentSessionId=str(UUID(int=602)),
            isKilled=True,
        ),
        dict(
            TARGET,
            bcId=str(UUID(int=403)),
            workflowId=str(UUID(int=503)),
            agentSessionId=str(UUID(int=603)),
            isArchived=True,
            isKilled=True,
        ),
        dict(
            TARGET,
            bcId=str(UUID(int=404)),
            workflowId=str(UUID(int=504)),
            agentSessionId=str(UUID(int=604)),
            status="RUNNING",
            isKilled=True,
        ),
    ]
    list_raw = "".join(json.dumps(row) + "\n" for row in [bystanders[0], TARGET, *bystanders[1:]])
    obs = records.observe_records(BINDING, GET, list_raw, cli_version=VERSION)
    assert (obs.state, obs.reason, obs.remote_status) == ("ended", "matched-terminal", "FINISHED")
    assert obs.terminal_observed is True and obs.matched_attempt is True
    assert obs.list_records_seen == 5 and obs.list_at_limit is False
    assert obs.claims == records.DownstreamClaims()
    assert (obs.attribution.reported_model_name, obs.attribution.reported_model_name_status) == (
        "grok-4.7",
        "observed",
    )
    assert obs.attribution.served == ServedAttribution()
    assert (
        obs.attribution.remote_account
        == obs.attribution.remote_effort
        == obs.attribution.remote_speed
        == obs.attribution.remote_environment
        == "unknown"
    )

