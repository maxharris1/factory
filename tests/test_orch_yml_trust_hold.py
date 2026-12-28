from pathlib import Path

import pytest
import yaml

from lib import orch_yml
from lib.dispatcher import TicketRef
from lib.hold import HoldDecision, decide
from lib.poll_source import LivePollSource
from tests.test_factory_hold import ORCH_YML, root_config
from tests.test_live_poll import config as poll_config
from tests.test_ship_hold import HEAD, TrustGh, approve, hold_factory, live_ticket, ok, ready, setup, snapshot


def decision(changed_files=("orch.yml",), **kwargs):
    config, _ = root_config()
    return decide(
        config.hold,
        labels=(),
        changed_files=changed_files,
        label_events=(),
        comments=(),
        approver_allowed=True,
        covers=lambda _head: False,
        factory_md_trust_changed=False,
        **kwargs,
    )


def test_unread_by_default_only_for_a_matched_root_orch_yml() -> None:
    assert decision() == HoldDecision(unread="orch.yml trust sections")
    assert not decision(("docs/orch.yml",)).blocks


def poll_decision(base: str | None, head: str | None, expected: bool | None) -> HoldDecision:
    gh = TrustGh(base, head, path="orch.yml")
    found, errors = live_ticket(gh)
    assert errors == []
    assert found.orch_yml_trust_changed is expected
    assert len(gh.trust_reads()) == 2
    return decision(found.changed_files, orch_yml_trust_changed=found.orch_yml_trust_changed)


@pytest.mark.parametrize("edit", ["comment", "poll_seconds", "job_timeout", "priority_labels"])
def test_routine_edit_does_not_hold(edit: str) -> None:
    base = ORCH_YML.read_text(encoding="utf-8")
    data = yaml.safe_load(base)
    if edit == "priority_labels":
        intake = next(project["intake"] for project in data["projects"] if "intake" in project)
        intake[edit] = ["priority:urgent"]
    elif edit == "poll_seconds":
        data[edit] = 60 if data[edit] == 30 else 30
    elif edit == "job_timeout":
        data[edit] = data.get(edit, 60) + 30
    head = base + "\n# Routine edit\n" if edit == "comment" else yaml.safe_dump(data)
    assert orch_yml.trust_values(base) == orch_yml.trust_values(head)
    result = poll_decision(base, head, False)
    assert result.reasons == ()
    assert not result.blocks


def test_routine_edit_leaves_other_path_holds_intact() -> None:
    result = decision(("orch.yml", "factory.md", "lib/hold.py"), orch_yml_trust_changed=False)
    assert result.paths == ("lib/hold.py",)
    assert result.blocks


@pytest.mark.parametrize("key", [
    "trusted_logins", "trusted_linear_users", "approver_logins", "approver_linear_users",
    "approver_gh_config_dir", "github_app", "poller_reads_app", "refused_harnesses",
    "linear_webhook", "dashboard", "driver", "grok", "claude", "linear", "security_scan",
    "change_classifier", "wait_brief",
])
def test_top_level_trust_edit(key: str) -> None:
    assert key in orch_yml.TRUST_KEYS
    result = poll_decision("{}", f"{key}: changed", True)
    assert result.paths == ("orch.yml",)
    assert result.reasons == ("paths",)
    assert result.blocks


@pytest.mark.parametrize("head", [
    "projects: [{repo: other/repo}]",
    "projects: [{repo: a/b, factory_ref: next}]",
    "projects: [{repo: a/b, grok_bot: other}]",
    "projects: [{repo: a/b, linear_project_id: abc}]",
    "projects: [{repo: a/b, linear_project_ids: [abc]}]",
    "projects: [{repo: a/b, intake: {trusted: [alice]}}]",
    "projects: [{repo: a/b, intake: {unknown: true}}]",
    "projects: [{repo: a/b, unknown: true}]",
    "projects: [{repo: a/b, intake: []}]",
    "projects: [a/b]",
    "projects: {}",
    "projects: [{repo: a/b}]\nunknown: true",
    "projects: [{repo: a/b}]\nqa: {future: true}",
    "projects: [{repo: a/b}]\nqa: {shares_usage_with: {unknown: claude}}",
    "projects: [{repo: a/b}]\njob_states: {future: true}",
    "projects: [{repo: a/b, qa_storage: {future: true}}]",
])
def test_project_trust_edit_or_unknown_schema_holds(head: str) -> None:
    base = "projects: [{repo: a/b}]"
    assert orch_yml.trust_values(base) != orch_yml.trust_values(head)
    result = poll_decision(base, head, True)
    assert result.paths == ("orch.yml",)
    assert result.blocks


@pytest.mark.parametrize("before,after", [
    ("qa_storage: {endpoint: https://old.example}", "qa_storage: {endpoint: https://new.example}"),
    ("qa_storage: {access_key_env: OLD_KEY}", "qa_storage: {access_key_env: NEW_KEY}"),
    ("qa_storage: {secret_key_env: OLD_SECRET}", "qa_storage: {secret_key_env: NEW_SECRET}"),
    ("ready_starts_review: false", "ready_starts_review: true"),
    ("", "driver_inbox: a/b#42"),
    ("devices: [pc]", "devices: [pc, laptop]"),
    ("shared_repo: true", "shared_repo: false"),
    ("driver_inbox: a/b#42\n    grok_webhook: true", "driver_inbox: a/b#42\n    grok_webhook: false"),
    ("", "intake: {}"),
    ("intake: {}", "intake: {trusted: [alice]}"),
    ("intake: {linear_assignees: {abc: [alice]}}", "intake: {}"),
    ("intake: {github_assignees: [alice]}", "intake: {github_assignees: [alice, bob]}"),
    ("intake: {base_branches: {abc: main}}", "intake: {base_branches: {abc: next}}"),
    ("intake: {label: ready}", "intake: {label: approved}"),
    ("intake: {}", "intake: {natural_label: idea}"),
    ("intake: {linear_state: Ready}", "intake: {linear_state: Backlog}"),
    ("intake: {}", "intake: {natural_linear_state: Idea}"),
])
def test_project_trust_edit_keeps_path_hold(before: str, after: str) -> None:
    project = "projects:\n  - repo: a/b\n    "
    result = poll_decision(project + before, project + after, True)
    assert result == HoldDecision(reasons=("paths",), paths=("orch.yml",))
    assert result.blocks


def test_trust_edit_in_unknown_schema_stays_held() -> None:
    assert orch_yml.trust_values("future: 1") != orch_yml.trust_values("future: 2")
    assert poll_decision("future: 1", "future: 1\n# comment", True).blocks


def test_trust_edit_preserves_nested_types() -> None:
    assert poll_decision("github_app: {enabled: true}", "github_app: {enabled: 1}", True).blocks


@pytest.mark.parametrize("base,head", [(None, "{}"), ("{}", None)])
def test_trust_edit_add_or_remove_is_a_clearable_path_hold(base, head) -> None:
    assert poll_decision(base, head, True) == HoldDecision(reasons=("paths",), paths=("orch.yml",))


@pytest.mark.parametrize("text", ["a: [", "a: 1\na: 2", "[]", "", "driver: &loop [*loop]"])
def test_unread_yaml_blocks_on_either_side(text: str) -> None:
    assert orch_yml.trust_values(text) is None
    for base, head in [(text, "{}"), ("{}", text)]:
        result = poll_decision(base, head, None)
        assert result == HoldDecision(unread="orch.yml trust sections")
        assert result.blocks


@pytest.mark.parametrize("base,head", [("error", "{}"), ("{}", "error")])
def test_unread_content_records_failure(base: str, head: str) -> None:
    found, errors = live_ticket(TrustGh(base, head, path="orch.yml"))
    assert found.orch_yml_trust_changed is None
    assert [(repo, number) for repo, number, _ in errors] == [("acme/widgets", "12")]


def test_unread_both_missing_cannot_be_cleared() -> None:
    assert poll_decision(None, None, None) == HoldDecision(unread="orch.yml trust sections")


def test_unread_blocks_dispatch_even_with_ok(tmp_path: Path) -> None:
    dispatcher, queue, actions = setup(tmp_path)
    ready(dispatcher, queue)
    factory = hold_factory(paths=("orch.yml",))
    ticket = snapshot(approve(), ok(HEAD), factory=factory, files=("orch.yml",), orch_trust=None)
    assert dispatcher.holds.gate(ticket, approve(), HEAD) == (False, "hold-unread")
    dispatcher.process(ticket)
    assert actions.merges == []

    dispatcher.process(snapshot(approve(), factory=factory, files=("orch.yml",), orch_trust=False))
    assert actions.merges == [(True, HEAD)]


def test_no_orch_reads_for_an_unrelated_diff() -> None:
    gh = TrustGh("{}", "{}", path="orch.yml", files=("other/orch.yml",))
    found, errors = live_ticket(gh)
    assert errors == []
    assert found.orch_yml_trust_changed is False
    assert gh.trust_reads() == []


def test_unread_retries_then_caches_until_the_base_moves() -> None:
    gh = TrustGh("{}", "driver: [", path="orch.yml")
    source = LivePollSource(poll_config(), gh_runner=gh)

    def poll():
        source.begin_cycle()
        (found,) = source.tracked_tickets((TicketRef("acme/widgets", "12", "github"),))
        return found.orch_yml_trust_changed

    assert poll() is None
    gh.texts[gh.inner.head] = "poll_seconds: 60"
    assert poll() is False
    assert poll() is False
    assert len(gh.trust_reads()) == 4
    new_base = "c" * 40
    gh.inner.pull["base"]["sha"] = new_base
    gh.texts[new_base] = "driver: pull"
    assert poll() is True
