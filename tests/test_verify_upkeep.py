import base64
import json
import shlex
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from lib import cli, verify_upkeep
from lib.dispatcher import Dispatcher
from lib.grok_delivery import PullDriverDelivery, WebhookGrokDelivery, WebhookResult
from lib.intake_live import GitHubIntakeClient
from lib.orch_yml import DriverInbox, OrchConfig, Project
from lib.orchestrator_pull import ack_wake, claim_next, finish_wake
from lib.poll_source import LivePollSource
from lib.queue import SQLiteJobQueue
from tests.test_dispatcher import FakeSource, setup as setup_dispatcher
from tests.test_driver_inbox import InboxIssue
from tests.test_hooks import TRUSTED_LOGINS
from tests.test_stopped_poll import _seed_states


PROJECT = Project("Example/App", factory_ref="release", grok_bot="app-bot")
SCOPE = ("a" * 40, "qa/nested/verify")


def request(queue, occurrence, project=PROJECT, resolve_scope=lambda: SCOPE):
    return verify_upkeep.request_pass(queue, project, occurrence, resolve_scope, timeout_seconds=600)


def test_lifecycle_racing_occurrences_and_replays(tmp_path):
    path = tmp_path / "queue.db"
    queues = [SQLiteJobQueue(path, clock=lambda: 0) for _ in range(3)]
    occurrences = ["week-1", "week-1", "pr-42"]
    resolving = Barrier(len(queues), timeout=5)

    def race(i):
        def resolve():
            resolving.wait()
            return SCOPE

        project = PROJECT if i == 0 else replace(PROJECT, repo="example/app")
        return request(queues[i], occurrences[i], project, resolve)

    with ThreadPoolExecutor(len(queues)) as workers:
        first, second, third = workers.map(race, range(len(queues)))
    assert first == second == third
    queue = SQLiteJobQueue(path, clock=lambda: 1)
    wake, = queue.outstanding()
    assert wake.request.ticket_id == first.id
    assert first.repo == "example/app"
    assert (first.revision, first.skill_dir) == SCOPE

    other = request(queue, "week-1", replace(PROJECT, repo="Example/Other"))
    assert other.id != first.id
    closed = verify_upkeep.complete_pass(queue, first.id, "clean", "All journeys passed")
    successor = request(queue, "week-2")
    assert successor.id != first.id
    for key in occurrences:
        assert request(queue, key, resolve_scope=lambda: pytest.fail("replayed lookup")) == closed
    assert verify_upkeep.complete_pass(queue, first.id, "clean", closed.report) == closed
    assert verify_upkeep.get_pass(queue, successor.id) == successor
    assert not successor.closed


def test_lifecycle_request_failure_is_retryable(tmp_path, monkeypatch):
    queue = SQLiteJobQueue(tmp_path / "queue.db", clock=lambda: 0)

    def unavailable():
        raise RuntimeError("scope unavailable")

    with pytest.raises(RuntimeError, match="scope unavailable"):
        request(queue, "key", resolve_scope=unavailable)
    enqueue = queue.enqueue_in_transaction

    def interrupted(*args, **kwargs):
        enqueue(*args, **kwargs)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(queue, "enqueue_in_transaction", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            request(queue, "key")
    assert not queue.outstanding()
    first = request(queue, "key")
    wake, = queue.outstanding()
    assert wake.request.ticket_id == first.id
    assert request(queue, "key", resolve_scope=unavailable) == first


def test_lifecycle_correction_holds_pass_until_observed_pr_closes(tmp_path):
    queue = SQLiteJobQueue(tmp_path / "queue.db", clock=lambda: 0)
    item = request(queue, "week-1")
    for result, report, pr in [("changed", "patched", None), ("clean", "", None),
                               ("clean", "passed", 71), ("changed", "patched", -3),
                               ("changed", "patched", 2**65)]:
        with pytest.raises(ValueError):
            verify_upkeep.complete_pass(queue, item.id, result, report, pr)
    assert verify_upkeep.get_pass(queue, item.id) == item

    changed = verify_upkeep.complete_pass(queue, item.id, "changed", "patched", 71)
    assert not changed.closed
    assert verify_upkeep.pending_corrections(queue) == [(item.repo, item.id, 71)]
    assert request(queue, "week-2", resolve_scope=lambda: pytest.fail("open pass lookup")) == changed
    with pytest.raises(ValueError):
        verify_upkeep.complete_pass(queue, item.id, "blocked", "missing", None)
    assert not verify_upkeep.close_correction(queue, item.id, 72)
    assert verify_upkeep.get_pass(queue, item.id) == changed
    assert verify_upkeep.close_correction(queue, item.id, 71)
    assert not verify_upkeep.pending_corrections(queue)
    closed = verify_upkeep.complete_pass(queue, item.id, "changed", "patched", 71)
    assert closed.closed
    for key in ("week-1", "week-2"):
        assert request(queue, key) == closed
    successor = request(queue, "week-3")
    verify_upkeep.complete_pass(queue, successor.id, "changed", "extra fix", 71)
    assert not verify_upkeep.close_correction(queue, item.id, 71)
    assert not verify_upkeep.get_pass(queue, successor.id).closed


def test_lifecycle_existing_database_migrates_on_dispatcher_start(tmp_path):
    from lib.dispatch.schema import StateSchema
    from lib.wait import ExistingJobQueue

    path = tmp_path / "queue.db"
    queue = SQLiteJobQueue(path, clock=lambda: 0)
    with queue.connect() as db:
        db.execute("DROP TABLE verify_upkeep_occurrences")
        db.execute("DROP TABLE verify_upkeep")
    existing = ExistingJobQueue(path, clock=lambda: 0)
    StateSchema(state_path=path, connect=existing.connect).initialize()
    assert not verify_upkeep.pending_corrections(existing)
    assert request(existing, "first").repo == "example/app"


@pytest.fixture
def upkeep_cli(tmp_path, capsys):
    dispatcher, queue = setup_dispatcher(tmp_path)
    orch = tmp_path / "orch.yml"
    orch.write_text(
        "poll_seconds: 30\nprojects:\n  - repo: Owner/Repo\n"
        "    factory_ref: dev\n    grok_bot: product-orchestrator\n"
    )

    def run(command, *args, ok=True):
        options = ["--db", str(queue.path)]
        if command == "request":
            options += ["--orch", str(orch), "--repo", "OWNER/REPO", "--occurrence"]
        code = cli.main(["qa", "upkeep-" + command, *options, *args])
        output = capsys.readouterr()
        if ok:
            assert code == 0, output.err
            return json.loads(output.out)
        assert code != 0 and output.err
        return output.err

    return run, dispatcher


@pytest.fixture
def skill_tree(monkeypatch):
    revision = "b" * 40
    skill = "packages/client/.agents/skills/verify-app"
    paths = [skill + "/SKILL.md"]
    factory = (Path(__file__).resolve().parents[1] / "examples/cleffy/factory.md").read_text()
    factory = factory.replace("enabled: false", "enabled: true\n  verify: verify-app")

    def branch_sha(self, repo, branch):
        assert (repo, branch) == ("Owner/Repo", "dev")
        return revision

    def contents(self, *args):
        assert "repos/Owner/Repo/contents/factory.md" in args
        assert f"ref={revision}" in args
        encoded = base64.b64encode(factory.encode()).decode()
        return json.dumps({"encoding": "base64", "content": encoded})

    def tree_paths(self, repo, sha, path=""):
        assert (repo, sha, path) == ("Owner/Repo", revision, "")
        return paths, False

    monkeypatch.setattr(GitHubIntakeClient, "branch_sha", branch_sha)
    monkeypatch.setattr(GitHubIntakeClient, "tree_paths", tree_paths)
    monkeypatch.setattr(LivePollSource, "_gh_call", contents)
    return paths


def test_brief_request_retries_scope_lookup_at_the_pinned_revision(upkeep_cli, skill_tree):
    run, _ = upkeep_cli
    skill_file = skill_tree.pop()
    assert "verify-app" in run("request", "weekly-1", ok=False)
    skill_tree.append(skill_file)
    item = run("request", "weekly-1")
    assert item["skill_dir"] == "packages/client/.agents/skills/verify-app"
    assert (item["base"], item["revision"]) == ("dev", "b" * 40)
    assert item["skill_dir"] in item["brief"]
    skill_tree.clear()
    assert run("request", "weekly-1") == run("request", "weekly-2") == item


@pytest.mark.parametrize("result", ["blocked", "clean"])
def test_lifecycle_cli_records_completion_once(upkeep_cli, skill_tree, result):
    run, _ = upkeep_cli
    item = run("request", "weekly-1")["id"]
    args = (item, "--result", result, "--report", "Journey checked against the saved trace.")
    done = run("complete", *args)
    assert done["result"] == result and done["closed"]
    assert done["report"] == args[-1]
    assert run("complete", *args) == done
    run("complete", item, "--result", "changed", "--report", "conflict", "--correction-pr", "18", ok=False)
    assert run("request", "weekly-1") == run("show", item) == done
    successor = run("request", "weekly-2")
    assert successor["id"] != item and not successor["closed"]
    assert run("complete", *args) == done
    assert run("show", successor["id"]) == successor


@pytest.mark.parametrize("terminal", ["CLOSED", "MERGED"])
def test_lifecycle_poll_reconciles_untracked_correction(upkeep_cli, skill_tree, terminal):
    run, dispatcher = upkeep_cli
    item = run("request", "weekly-1")["id"]
    report = "Rechecked checkout. Corrected the feature map."
    args = (item, "--result", "changed", "--report", report, "--correction-pr", "18")
    pending = run("complete", *args)
    assert pending["report"] == report and pending["correction_pr"] == 18 and not pending["closed"]

    project = Project("Owner/Repo", factory_ref="dev")
    live = LivePollSource(OrchConfig(poll_seconds=30, projects=(project,)))
    source = FakeSource()
    source.closed_pulls = live.closed_pulls
    observations = iter([{"18": "OPEN"}, OSError("offline"), {}, {"18": terminal}])

    expected_numbers = ["18"]
    if terminal == "MERGED":
        _seed_states(dispatcher.queue, {"71": ("handed-off", False)})
        expected_numbers = ["71", "18"]

    def pull_states(repo, numbers):
        assert (repo, numbers) == ("Owner/Repo", expected_numbers)
        with sqlite3.connect(dispatcher.queue.path, timeout=0) as writer:
            writer.execute("BEGIN IMMEDIATE")
        observation = next(observations)
        if isinstance(observation, Exception):
            raise observation
        return observation

    live.github.pull_states = pull_states
    for occurrence in ("open", "unread", "missing"):
        dispatcher.poll_once(source)
        assert run("request", occurrence) == pending
    dispatcher.poll_once(source)
    closed = run("show", item)
    assert closed["closed"] and closed["report"] == report
    successor = run("request", "after-closure")
    assert not successor["closed"] and successor["id"] != item
    assert run("complete", *args) == closed
    for occurrence in ("weekly-1", "open", "unread", "missing"):
        assert run("request", occurrence) == closed
    assert run("show", successor["id"]) == successor


def assert_delivered_scope(brief, item):
    for text in (
        item.id, item.repo, item.base, item.revision,
        f"Run `maintain-verification-skill` in `{item.skill_dir}`",
        f"Edit only files inside `{item.skill_dir}`",
        "source review", "live verification", "product code untouched",
        "preserve the documented expectation", "journey", "reproduction steps",
        "expected and observed behavior", "concrete evidence",
        f"orch qa upkeep-show {item.id}", f"<!-- orch-upkeep pass={item.id} -->",
        "saved result", "open and closed PRs", "open one PR",
    ):
        assert text in brief
    for result in ("clean", "blocked", "changed"):
        assert f"orch qa upkeep-complete {item.id} --result {result} --report" in brief


@pytest.mark.parametrize("route", ["webhook", "pull", "restricted-inbox"])
def test_brief_lifecycle_delivery_and_receipt(upkeep_cli, skill_tree, capsys, route):
    run, original = upkeep_cli
    queue = original.queue
    db = queue.path
    project = Project(
        "Owner/Repo", grok_bot="product-orchestrator", factory_ref="dev",
        driver_inbox=DriverInbox("monitor/inbox", 7) if route == "restricted-inbox" else None,
        grok_webhook=route != "restricted-inbox",
    )
    attempts = []

    def receive(url, auth, body, timeout):
        attempts.append(json.loads(body))
        if len(attempts) == 1:
            raise TimeoutError("lost acknowledgement")
        return WebhookResult(202, {})

    webhook = WebhookGrokDelivery(
        url_env="URL", key_env="KEY", environ={"URL": "https://example.test", "KEY": "test"},
        transport=receive,
    )
    delivery = PullDriverDelivery() if route == "pull" else webhook
    issue = InboxIssue()

    def dispatcher_at_db():
        return Dispatcher(db, queue, trusted_logins=TRUSTED_LOGINS, projects=(project,),
                          grok_delivery=delivery, review_actions=issue)

    dispatcher = dispatcher_at_db()
    item = verify_upkeep.get_pass(queue, run("request", "first")["id"])
    assert item.skill_dir == skill_tree[0].removesuffix("/SKILL.md")
    dispatcher.reconcile_jobs()
    if route == "webhook":
        restarted = dispatcher_at_db()
        restarted.reconcile_jobs()
        restarted.reconcile_jobs()
        assert len(attempts) == 2
        wake, retry = attempts
        assert wake == retry
    elif route == "pull":
        claim = claim_next(db, claimer=project.grok_bot)
        assert claim is not None
        wake = claim.wake
        assert ack_wake(db, claim.job_id, lease_token=claim.lease_token)
        assert finish_wake(db, claim.job_id, lease_token=claim.lease_token, result="runner exited 0")
        assert claim_next(db, claimer=project.grok_bot) is None
    else:
        [(repo, number, body)] = issue.posts
        assert (repo, number) == ("monitor/inbox", 7)
        assert attempts == []
        assert item.skill_dir not in body and "maintain-verification-skill" not in body
        [reference] = [s.removeprefix("Brief: ") for s in body.splitlines() if s.startswith("Brief: ")]
        assert shlex.split(reference) == ["orch", "qa", "upkeep-show", item.id]
        assert cli.main([*shlex.split(reference)[1:], "--db", str(db)]) == 0
        brief = json.loads(capsys.readouterr().out)["brief"]

    if route != "restricted-inbox":
        assert (wake["action"], wake["target_bot"], wake["ticket_id"]) == (
            "verify-upkeep", project.grok_bot, item.id,
        )
        assert item.id in wake["logical_key"].split("\x1f")
        detail = json.loads(wake["detail"])
        assert detail["pass_id"] == item.id
        brief = detail["detail"]
    assert brief == item.brief
    assert_delivered_scope(brief, item)
    assert run("request", "after-receipt") == run("show", item.id)
    assert not verify_upkeep.get_pass(queue, item.id).closed

    [command] = [line for line in brief.splitlines() if "--result changed" in line]
    args = shlex.split(command)
    report = "Checkout showed a blank page. Evidence in the correction PR."
    args[args.index("--report") + 1] = report
    args[args.index("--correction-pr") + 1] = "77"
    assert cli.main([*args[1:], "--db", str(db)]) == 0
    saved = verify_upkeep.get_pass(queue, item.id)
    assert (saved.result, saved.report, saved.correction_pr, saved.closed) == ("changed", report, 77, False)


def test_brief_resolves_a_top_level_skill(upkeep_cli, skill_tree):
    run, _ = upkeep_cli
    skill_tree[:] = ["verify-app/SKILL.md"]
    assert run("request", "weekly")["skill_dir"] == "verify-app"
