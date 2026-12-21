"""No real account, remote work, or provider endpoint is used here."""

from dataclasses import asdict, replace
import json

import pytest

from lib.qa_runners import grok_cli_lifecycle as lifecycle
from lib.qa_runners.grok_cli_contract import (
    SYNTHETIC_COMPATIBLE_CLI_VERSION as SYNTHETIC,
    ListingObservation, evaluate_contract, synthetic_compatible_contract_inputs,
)
from lib.qa_runners.grok_cli_accounts import measure_profile
from lib.qa_runners.grok_cli_lifecycle import BoundRun, GrokCliLifecycle, RequestedProfile
from lib.qa_runners.grok_cli_plan import ChildProfile
from lib.qa_runners.grok_cli import observe_bound_attempt, observe_versioned_records
from lib.qa_runners.grok_cli_records import (
    VERSIONED_REASON_CODES, DecodeLimits, DownstreamClaims, SyntheticRunBinding,
)
from tests.test_qa_grok_cli_lifecycle import ACCOUNT, AGENT_ID, _make_lifecycle, _raw
from tests.test_qa_grok_cli_records import BC_ID, BINDING, GET, LIST, PROFILE, VERSION

BOUND = BoundRun(AGENT_ID, BC_ID, ACCOUNT, RequestedProfile(PROFILE.requested_model, PROFILE.requested_effort))


def _observe(reader, binding=BINDING):
    root = reader._config.work_root.parent
    saved = measure_profile(ChildProfile(root / "isolated-home", root / "cli-home"))
    obs = observe_bound_attempt(reader, binding, attempt_id=AGENT_ID, profile=PROFILE, profile_key=saved)
    assert obs.reason in VERSIONED_REASON_CODES
    assert not obs.absence_proven and obs.claims == DownstreamClaims()
    assert BC_ID not in repr(obs) and ACCOUNT not in repr(obs)
    return obs


def _reader(tmp_path, *, get=None, listing=None, version=VERSION):
    (tmp_path / "cli-home").mkdir(exist_ok=True)
    return _make_lifecycle(
        tmp_path, {"get": get or _raw(GET), "list": listing or _raw(LIST)}, bind=False,
        cli_version=version, max_output_bytes=65536, work_root=tmp_path / "worker",
        extra_env={"GROK_HOME": str(tmp_path / "cli-home")},
    )[:2]


def test_known_attempt_reads_real_shape_before_and_after_restart(tmp_path):
    reader, calls = _reader(tmp_path)
    reader.register_run(BOUND)
    state = reader.load_state(AGENT_ID)
    first = _observe(reader)
    assert first.terminal_observed and first.state == "ended" and first.list_at_limit
    assert first.attribution.served.model_status == "unknown"
    restarted, _ = _reader(tmp_path)
    assert _observe(restarted) == first
    assert restarted.load_state(AGENT_ID) == state
    assert [json.loads(row)["argv"] for row in calls.read_text().splitlines()] == [
        ["cloud", "get", BC_ID, "--format", "json"],
        ["cloud", "list", "--limit", "20", "--status", "all", "--format", "json"],
    ] * 2


@pytest.mark.parametrize("saved", [
    None, replace(BOUND, account="different"), replace(BOUND, run_id="another"),
    replace(BOUND, requested=RequestedProfile()), replace(BOUND, agent_id="different"),
])
def test_no_cli_without_independent_receipt(tmp_path, saved):
    reader, calls = _reader(tmp_path)
    if saved:
        reader.register_run(saved)
    assert _observe(reader).reason == "absent-binding"
    assert not calls.exists()


def test_wrong_profile_on_restart_is_refused_before_read(tmp_path):
    reader, calls = _reader(tmp_path)
    reader.register_run(BOUND)
    other = tmp_path / "other"
    other.mkdir()
    for change in (dict(home=other), dict(extra_env={}), dict(extra_env={"GROK_HOME": str(other)})):
        assert _observe(GrokCliLifecycle(replace(reader._config, **change))).reason == "absent-binding"
    assert not calls.exists()


def test_profile_or_attempt_drift_does_not_read_either_command(tmp_path):
    reader, calls = _reader(tmp_path)
    reader.register_run(BOUND)
    assert _observe(reader, None).state == "unknown"
    assert _observe(reader, replace(BINDING, attempt_id="changed")).state == "unknown"
    assert _observe(reader, replace(BINDING, profile=replace(PROFILE, environment_name="other"))).state == "unknown"
    wrong, _ = _reader(tmp_path, version="2.0.26")
    assert _observe(wrong).reason == "unsupported-cli-version"
    assert not calls.exists()


@pytest.mark.parametrize("changed_after", ["get", "list", "profile"])
def test_receipt_replaced_mid_read_is_not_terminal(tmp_path, monkeypatch, changed_after):
    reader, calls = _reader(tmp_path)
    reader.register_run(BOUND)
    original = lifecycle._run_cli

    def change(config, args):
        result = original(config, args)
        if args[1] == changed_after:
            reader.register_run(replace(BOUND, account="another"))
        if changed_after == "profile" and args[1] == "get":
            (tmp_path / "cli-home").rename(tmp_path / "moved")
            (tmp_path / "cli-home").mkdir()
        return result

    monkeypatch.setattr(lifecycle, "_run_cli", change)
    assert _observe(reader).reason == "absent-binding"
    assert len(calls.read_text().splitlines()) == (2 if changed_after == "list" else 1)


@pytest.mark.parametrize("error", [
    {"get": _raw(GET, exit_code=1)}, {"listing": _raw(LIST, exit_code=1)},
    {"listing": _raw("")}, {"listing": _raw(GET + "\n" + GET)}, {"listing": _raw("bad")},
    {"get": _raw(GET.replace("FINISHED", "RUNNING"))},
])
def test_read_failure_never_becomes_terminal_or_permission_to_retry(tmp_path, error):
    reader, _ = _reader(tmp_path, **error)
    reader.register_run(BOUND)
    assert not _observe(reader).terminal_observed


FIXTURE = SyntheticRunBinding("abc", "offline", "lane", "a" * 40, "test/repo", "local")
ROW = dict(asdict(FIXTURE), status="completed")
COMPLETE = ListingObservation(truncated=False, paged=True, exhausted=True)


def _page(*rows, cursor=None):
    return json.dumps({"runs": rows, "next_cursor": cursor})


def _fixture(pages, *, get=json.dumps(ROW), listing=COMPLETE, limits=DecodeLimits()):
    example = synthetic_compatible_contract_inputs()
    contract = evaluate_contract(example.help, example.request, example.evidence,
                                 expected_cli_version=example.expected_cli_version)
    obs = observe_versioned_records(
        SYNTHETIC, FIXTURE, get, pages, contract=contract, listing=listing, limits=limits,
    )
    assert not obs.absence_proven and obs.claims == DownstreamClaims()
    assert obs.reason in VERSIONED_REASON_CODES
    return obs


def test_offline_paging_and_version_separation():
    assert _fixture(((None, _page(cursor="more")), ("more", _page(ROW)))).terminal_observed
    active = dict(ROW, status="running")
    assert _fixture(_page(active), get=json.dumps(active)).state == "active"
    assert observe_versioned_records("other", BINDING, GET, LIST).reason == "unsupported-cli-version"
    assert observe_versioned_records(SYNTHETIC, BINDING, GET, LIST).reason == "absent-binding"
    assert observe_versioned_records(VERSION, FIXTURE, GET, LIST).reason == "absent-binding"


@pytest.mark.parametrize("pages", [
    _page(), _page(ROW, cursor="missing"), _page(ROW, ROW), _page(ROW, dict(ROW, id="other")),
    _page(dict(ROW, status="running")), _page(dict(ROW, status="unexpected")), _page(dict(ROW, account="other")),
    _page(dict(ROW, lane_id="other")), _page(dict(ROW, head="other")), _page(dict(ROW, repo="other")),
    _page(dict(ROW, environment="other")), _page(ROW)[:-1] + ', "next_cursor":null}',
    _page(ROW).replace('"completed"', '1e999'), _page(ROW).replace('"completed"', 'NaN'), GET, LIST,
    ((None, _page(ROW)), (None, _page())), ((None, _page(ROW, cursor="more")), ("other", _page())),
    ((None, _page(ROW, cursor="a")), ("a", _page(cursor="a")), ("a", _page())),
])
def test_offline_disagreement_or_incomplete_cursor_chain(pages):
    assert not _fixture(pages).matched_attempt


def test_incomplete_search_or_oversize():
    assert not _fixture(_page(ROW), listing=replace(COMPLETE, limit=20)).matched_attempt
    assert not _fixture(_page(ROW), limits=DecodeLimits(max_get_bytes=1)).matched_attempt
    assert not _fixture(_page(ROW), limits=DecodeLimits(max_list_bytes=1)).matched_attempt
    assert not _fixture(_page(ROW), limits=DecodeLimits(max_record_bytes=1)).matched_attempt
    assert not _fixture(_page(ROW), get=json.dumps(ROW)[:-1] + ', "id":"abc"}').matched_attempt
