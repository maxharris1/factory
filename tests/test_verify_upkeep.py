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
from lib.dispatch.poll import PollLoop
from lib.dispatcher import CIResult, Dispatcher
from lib.github_actions import GhResult
from lib.grok_delivery import PullDriverDelivery, WebhookGrokDelivery, WebhookResult
from lib.intake_live import GitHubIntakeClient
from lib.journeys import Journey, qa_plan
from lib.orch_yml import DriverInbox, OrchConfig, Project
from lib.orchestrator_pull import ack_wake, claim_next, finish_wake
from lib.poll_source import HTTPResult, LivePollSource
from lib.queue import SQLiteJobQueue
from tests.test_dispatcher import (
    BRIEF, READY, FakeGrokDelivery, FakeReviewActions, FakeSource, comment,
    setup as setup_dispatcher, ticket,
)
from tests.test_driver_inbox import InboxIssue
from tests.test_hooks import TRUSTED_LOGINS
from tests.test_live_poll import FakeGh, config, linear_issue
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


def test_correction_linked_and_closed_during_scope_read_does_not_start_a_pass(tmp_path):
    queue = SQLiteJobQueue(tmp_path / "queue.db", clock=lambda: 0)

    def resolve_scope():
        item = request(queue, "scheduled")
        verify_upkeep.complete_pass(queue, item.id, "changed", "Updated the journey.", 72)
        assert verify_upkeep.close_correction(queue, item.id, 72)
        return SCOPE

    item = verify_upkeep.request_pass(
        queue, PROJECT, "pr:72:head", resolve_scope, timeout_seconds=600, pr_number=72,
    )
    assert item.closed and item.correction_pr == 72
    assert [job.request.ticket_id for job in queue.outstanding()] == [item.id]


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
        db.execute("DROP TABLE verify_upkeep_cadence")
        db.execute("DROP TABLE verify_upkeep_events")
        db.execute("DROP TABLE verify_upkeep_occurrences")
        db.execute("DROP TABLE verify_upkeep")
    existing = ExistingJobQueue(path, clock=lambda: 0)
    StateSchema(state_path=path, connect=existing.connect).initialize()
    assert not verify_upkeep.pending_corrections(existing)
    assert not verify_upkeep.pending_events(existing)
    assert request(existing, "first").repo == "example/app"
    weekly = verify_upkeep.request_cadence_pass(
        existing, replace(PROJECT, repo="Example/Other"), lambda: SCOPE, timeout_seconds=600,
    )
    assert weekly.repo == "example/other"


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
        "If it has a saved result, stop.", "open and closed PRs", "then stop.", "open one PR",
        "Use clean when verification passes without edits.",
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


def test_brief_confirms_stale_journey_drift_and_sends_regressions_to_triage(upkeep_cli, skill_tree):
    run, _ = upkeep_cli
    item = run("request", "weekly")
    brief = item["brief"]
    for text in (
        "changed behavior and fixture drift", "add no journeys or coverage",
        f"rerun its steps at {item['revision']}", "product or fixture change that explains the difference",
        "Record in the report the journey, step, expected and observed behavior, and that change.",
        "for separate triage", "Never rewrite a journey to pass over a product regression.",
    ):
        assert text in brief


def test_brief_keeps_existing_scope_within_its_size_budget(upkeep_cli, skill_tree):
    run, original = upkeep_cli
    item = verify_upkeep.get_pass(original.queue, run("request", "weekly")["id"])
    assert_delivered_scope(item.brief, item)
    assert len(item.brief.split()) <= 240


PR_BASE = "a" * 40
PR_HEAD = "c" * 40
NEW_HEAD = "d" * 40
TRUSTED_REVISION = "b" * 40
SKILL = ".agents/skills/verify-app"


def _content(text):
    return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


class UpkeepPoll:
    def __init__(self, db, monkeypatch, *, weekly=False):
        self.db = db
        self.now = 100
        self.weekly = weekly
        self.delivery = FakeGrokDelivery()
        self.config = config(linear=True)
        self.project = replace(self.config.projects[0], ready_starts_review=True)
        factory_md = (Path(__file__).resolve().parents[1] / "examples/cleffy/factory.md").read_text()
        plain_md = factory_md.replace("base_branch: dev", "base_branch: main")
        self.factory_md = plain_md.replace(
            "enabled: false", "enabled: true\n  verify: verify-app\n  paths: ['screens/**']",
        )
        self.factories = {"acme/idle": self.factory_md, "acme/plain": plain_md} if weekly else {}
        self.factory_down = set()
        self.tree_down = set()
        projects = (self.project, *(Project(repo, factory_ref="main") for repo in self.factories))
        self.config = replace(self.config, projects=projects, trusted_logins=TRUSTED_LOGINS["github"])
        self.gh = FakeGh(self.factory_md)
        self.files = []
        self.ready_diffs = {(PR_BASE, PR_HEAD): ("screens/cart.ts",)}
        self.ready_reads = []
        self.scope_reads = []
        self.restart()
        upkeep_scope = LivePollSource.upkeep_scope

        def scope(source, project):
            with sqlite3.connect(self.db, timeout=0) as writer:
                writer.execute("BEGIN IMMEDIATE")
            self.scope_reads.append(project.repo)
            return upkeep_scope(source, project)

        monkeypatch.setattr(LivePollSource, "upkeep_scope", scope)

        def ready_diff(source, repo, base, head):
            assert repo == self.project.repo
            with sqlite3.connect(self.db, timeout=0) as writer:
                writer.execute("BEGIN IMMEDIATE")
            self.ready_reads.append((base, head))
            paths = self.ready_diffs[base, head]
            if isinstance(paths, OSError):
                raise paths
            return paths

        monkeypatch.setattr(LivePollSource, "_ready_diff", ready_diff)

    def github(self, argv, timeout):
        name = next((r for r in self.factories if any(a.startswith(f"repos/{r}/") for a in argv)), None)
        repo = f"repos/{name or self.project.repo}"
        if name and any(a.startswith(f"{repo}/contents/factory.md") for a in argv):
            if name in self.factory_down:
                return GhResult(1, "", "failed (HTTP 404)")
            return GhResult(0, json.dumps(_content(self.factories[name])), "")
        if name in self.tree_down and f"{repo}/git/trees/{TRUSTED_REVISION}?recursive=1" in argv:
            return GhResult(1, "", "failed (HTTP 404)")
        if f"{repo}/git/ref/heads/main" in argv:
            value = {"object": {"sha": TRUSTED_REVISION}}
        elif f"{repo}/git/trees/{TRUSTED_REVISION}?recursive=1" in argv:
            value = {"tree": [{"type": "blob", "path": f"{SKILL}/SKILL.md"}], "truncated": False}
        elif f"{repo}/contents/{SKILL}/features?ref={TRUSTED_REVISION}" in argv:
            value = [{"type": "file", "name": "checkout.md"}]
        elif f"{repo}/contents/{SKILL}/features/checkout.md" in argv:
            assert f"ref={TRUSTED_REVISION}" in argv
            value = _content("# Checkout\n\n## Source paths\n- `lib/checkout.ts`\n")
        elif any(arg.endswith("/files?per_page=100") for arg in argv):
            assert "--paginate" in argv and f"{repo}/pulls/{self.pr_number}/files?per_page=100" in argv
            return GhResult(0, "\n".join(map(json.dumps, self.files)), "")
        else:
            return self.gh(argv, timeout)
        return GhResult(0, json.dumps(value), "")

    def restart(self):
        self.queue = SQLiteJobQueue(self.db, clock=lambda: self.now)
        self.dispatcher = Dispatcher(
            self.db, self.queue, trusted_logins=TRUSTED_LOGINS, projects=self.config.projects,
            review_actions=FakeReviewActions(), grok_delivery=self.delivery,
        )
        self.live = LivePollSource(
            self.config, gh_runner=self.github, environ={"LINEAR_KEY": "fake"},
            linear_transport=lambda *args: HTTPResult(200, json.dumps({"data": {"issue": linear_issue()}})),
            terminal_sink=self.dispatcher.record_terminal,
        )

    def poll(self, source=None):
        source = source or FakeSource()
        source.upkeep_surface = self.live.upkeep_surface
        if self.weekly:
            self.live.begin_cycle()
            source.config = self.config
            source.factory_reads = self.live.factory_reads
            source.upkeep_scope = self.live.upkeep_scope
        PollLoop(self.dispatcher, source).run(max_polls=1)
        return source

    def ready(self, number="42", *, head=PR_HEAD, reported=PR_HEAD, author="claude-login", brief=None):
        ready = comment(f"ready-{number}", READY.format(head=reported), author=author, created_at=2)
        comments = (comment(f"brief-{number}", BRIEF, author="grok-login"), brief, ready)
        snapshot = replace(
            ticket(*(c for c in comments if c is not None), repo=self.project.repo,
                   head=head, ci={head: CIResult("success")}, ticket_id=number),
            pr_base="main", pr_base_sha=PR_BASE, pr_number=number, ready_starts_review=True,
        )
        self.poll(FakeSource(snapshot, github=(snapshot,)))

    def merge(self, number, *, tracker="github", ticket_id=None, head=PR_HEAD, count=1, closed=()):
        self.pr_number = str(number)
        self.gh = FakeGh(self.factory_md.replace("tickets: github", f"tickets: {tracker}"))
        self.gh.head = head
        self.gh.pull = {"merged": True, "changed_files": count,
                        "base": {"ref": "main", "sha": TRUSTED_REVISION}}
        self.gh.branch_pulls = [{"number": number, "state": "closed"}]
        key = ticket_id or self.pr_number
        with self.queue.connect() as db:
            db.execute("INSERT OR IGNORE INTO tracked_tickets VALUES (?, ?, ?, 0)",
                       (self.project.repo, key, tracker))
        source = FakeSource()

        def tracked(refs):
            return self.live.tracked_tickets(tuple(ref for ref in refs if ref.ticket_id == key))

        source.tracked_tickets = tracked
        source.closed_pulls = lambda refs: [(self.project.repo, str(n)) for n in closed]
        self.poll(source)

    def state(self, key):
        with self.queue.connect() as db:
            return db.execute("SELECT workflow_state FROM ticket_state WHERE repo = ? AND ticket_id = ?",
                              (self.project.repo, key)).fetchone()[0]

    def pass_ids(self):
        with self.queue.connect() as db:
            ids = [row[0] for row in db.execute("SELECT id FROM verify_upkeep ORDER BY rowid")]
            wakes = [row[0] for row in db.execute(
                "SELECT ticket_id FROM jobs WHERE action = 'verify-upkeep' ORDER BY rowid")]
        delivered = [job.request.ticket_id for job in self.delivery.jobs if job.request.action == "verify-upkeep"]
        assert ids == wakes and sorted(wakes) == sorted(delivered)
        return ids


@pytest.fixture
def upkeep_poll(tmp_path, monkeypatch):
    return UpkeepPoll(tmp_path / "poll.db", monkeypatch)


def test_merge_first_retries_partial_files_for_terminal_linear_ticket(upkeep_poll):
    run = upkeep_poll
    first_page = [{"status": "renamed", "filename": "archive/old.ts", "previous_filename": "lib/checkout.ts"}]
    first_page.extend({"status": "modified", "filename": f"docs/{i}.md"} for i in range(99))
    run.files = [first_page]
    run.merge(74, tracker="linear", ticket_id="AUT-42", count=101)
    assert run.state("AUT-42") == "merged"
    assert run.pass_ids() == []

    run.restart()
    run.files.append([{"status": "modified", "filename": "docs/index.md"}])
    assert run.poll().last_refs == ()
    item, = run.pass_ids()
    assert verify_upkeep.get_pass(run.queue, item).revision == TRUSTED_REVISION


@pytest.mark.parametrize(("reported", "author", "path", "brief_author", "qualifies"), [
    (PR_HEAD[:12], "claude-login", "screens/cart.ts", None, True),
    (PR_HEAD, "claude-login", "docs/overview.md", "grok-login", True),
    (NEW_HEAD, "claude-login", "screens/cart.ts", None, False),
    (PR_HEAD, "contributor", "screens/cart.ts", None, False),
    (PR_HEAD, "claude-login", "docs/overview.md", None, False),
    (PR_HEAD, "claude-login", "docs/overview.md", "contributor", False),
], ids=["qa-paths", "validated-journey", "stale-ready", "untrusted-ready", "unrelated", "untrusted-brief"])
def test_only_a_trusted_matching_ready_queues_upkeep(upkeep_poll, reported, author, path, brief_author, qualifies):
    run = upkeep_poll
    run.ready_diffs[PR_BASE, PR_HEAD] = (path,)
    brief = None
    if brief_author:
        plan = qa_plan("verify-app", PR_BASE, (Journey("checkout"),), [("ac-1", "qa: Checkout works.")])
        brief = comment("qa-plan", BRIEF + "\n".join(plan.render()), author=brief_author, created_at=1.5)
    run.ready(reported=reported, author=author, brief=brief)
    assert len(run.pass_ids()) == int(qualifies)
    reads = [(PR_BASE, PR_HEAD)] if reported != NEW_HEAD and author == "claude-login" else []
    assert run.ready_reads == reads
    run.poll()
    assert run.ready_reads == reads


def test_pending_ready_retries_the_accepted_commits_after_branch_advance(upkeep_poll):
    run = upkeep_poll
    run.ready_diffs[PR_BASE, PR_HEAD] = OSError("comparison unavailable")
    run.ready()
    assert run.ready_reads == [(PR_BASE, PR_HEAD)]
    assert run.pass_ids() == []

    run.dispatcher.record_terminal(run.project.repo, "42", "done")
    run.restart()
    run.gh.head = NEW_HEAD
    run.ready_diffs[TRUSTED_REVISION, NEW_HEAD] = ("docs/index.md",)
    run.ready_diffs[PR_BASE, PR_HEAD] = ("screens/cart.ts",)
    assert run.poll().last_refs == ()
    assert run.ready_reads == [(PR_BASE, PR_HEAD)] * 2
    assert len(run.pass_ids()) == 1


def test_ready_then_merge_and_repeated_polls_keep_the_delivered_pass(upkeep_poll):
    run = upkeep_poll
    run.ready()
    first, = run.pass_ids()
    run.restart()
    run.files = [[{"status": "modified", "filename": "screens/cart.ts"}]]
    run.merge(42)
    assert run.state("42") == "merged"
    run.poll()
    assert run.pass_ids() == [first]


def test_correction_ready_and_merge_do_not_request_upkeep_and_successor_does(upkeep_poll):
    run = upkeep_poll
    run.ready()
    first, = run.pass_ids()
    verify_upkeep.complete_pass(run.queue, first, "changed", "Updated checkout instructions", 71)
    run.ready("71")
    run.files = [[{"status": "modified", "filename": "screens/cart.ts"}]]
    run.merge(71, closed=(71,))
    assert verify_upkeep.get_pass(run.queue, first).closed
    assert run.state("71") == "merged"
    run.merge(42)
    assert run.pass_ids() == [first]
    with run.queue.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM verify_upkeep_occurrences").fetchone()[0] == 1
    run.ready("73")
    original, successor = run.pass_ids()
    assert original == first and successor != original


WEEK = 7 * 24 * 60 * 60
WIDGETS, IDLE, PLAIN = "acme/widgets", "acme/idle", "acme/plain"


@pytest.fixture
def cadence_poll(tmp_path, monkeypatch):
    return UpkeepPoll(tmp_path / "poll.db", monkeypatch, weekly=True)


def passes(run):
    run.pass_ids()
    with run.queue.connect() as db:
        rows = db.execute("SELECT repo, id, closed FROM verify_upkeep ORDER BY rowid").fetchall()
    return {repo: [(row["id"], bool(row["closed"])) for row in rows if row["repo"] == repo]
            for repo in (WIDGETS, IDLE, PLAIN)}


def counts(run):
    return [len(items) for items in passes(run).values()]


def wakes(run):
    jobs = [job for job in run.delivery.jobs if job.request.action == "verify-upkeep"]
    return [sum(job.request.repo == repo for job in jobs) for repo in (WIDGETS, IDLE, PLAIN)]


def checkpoints(run):
    with run.queue.connect() as db:
        return dict(db.execute("SELECT repo, last_at FROM verify_upkeep_cadence").fetchall())


def close_open(run):
    for items in passes(run).values():
        for pass_id, closed in items:
            if not closed:
                verify_upkeep.complete_pass(run.queue, pass_id, "clean", "Journeys still match.")


def test_cadence_reaches_idle_projects_skips_skill_less_and_keeps_the_boundary_across_restart(cadence_poll):
    run = cadence_poll
    active = replace(ticket(comment("brief-9", BRIEF, author="grok-login"), repo=WIDGETS, ticket_id="9"),
                     pr_number="9")
    run.poll(FakeSource(active, github=(active,)))
    assert counts(run) == [1, 1, 0]
    assert wakes(run) == [1, 1, 0]
    assert sorted(run.scope_reads) == [IDLE, WIDGETS]
    for job in run.delivery.jobs:
        detail = json.loads(job.request.detail)["detail"]
        assert f"Run `maintain-verification-skill` in `{SKILL}`" in detail
        assert job.request.timeout_seconds == 60 * 60
    assert checkpoints(run) == {WIDGETS: 100, IDLE: 100}

    close_open(run)
    run.restart()
    run.now = 100 + WEEK - 1
    run.poll()
    assert counts(run) == [1, 1, 0]
    assert len(run.scope_reads) == 2
    run.now = 100 + WEEK
    run.poll()
    assert counts(run) == [2, 2, 0]
    assert wakes(run) == [2, 2, 0]

    close_open(run)
    run.restart()
    run.now = 100 + 4 * WEEK
    run.poll()
    assert counts(run) == [3, 3, 0]
    close_open(run)
    reads = len(run.scope_reads)
    run.poll()
    assert counts(run) == [3, 3, 0]
    assert len(run.scope_reads) == reads
    assert checkpoints(run) == {WIDGETS: 100 + 4 * WEEK, IDLE: 100 + 4 * WEEK}


def widget_passes(run):
    return [pass_id for pass_id, _ in passes(run)[WIDGETS]]


def test_cadence_after_an_event_joins_the_open_pass_and_restarts_the_week(cadence_poll):
    run = cadence_poll
    run.weekly = False
    run.ready()
    first, = widget_passes(run)
    run.weekly = True
    run.now = 200
    run.poll()
    assert passes(run)[WIDGETS] == [(first, False)]
    assert wakes(run)[0] == 1
    assert run.scope_reads.count(WIDGETS) == 2
    assert checkpoints(run)[WIDGETS] == 200

    verify_upkeep.complete_pass(run.queue, first, "clean", "Journeys still match.")
    run.restart()
    run.now = 200 + WEEK - 1
    run.poll()
    assert widget_passes(run) == [first]
    run.now = 200 + WEEK
    run.poll()
    original, successor = widget_passes(run)
    assert original == first and successor != first


def test_cadence_before_an_event_absorbs_the_ready_without_a_later_replay(cadence_poll):
    run = cadence_poll
    run.poll()
    weekly, = widget_passes(run)
    run.now = 200
    run.ready()
    assert passes(run)[WIDGETS] == [(weekly, False)]
    assert wakes(run)[0] == 1
    assert run.ready_reads == [(PR_BASE, PR_HEAD)]

    verify_upkeep.complete_pass(run.queue, weekly, "clean", "Journeys still match.")
    run.now = 300
    run.poll()
    assert widget_passes(run) == [weekly]
    run.restart()
    run.now = 100 + WEEK - 1
    run.poll()
    assert widget_passes(run) == [weekly]
    run.now = 100 + WEEK
    run.poll()
    assert len(widget_passes(run)) == 2


def test_cadence_failed_factory_read_retries_without_a_checkpoint(cadence_poll):
    run = cadence_poll
    run.factory_down.add(IDLE)
    run.poll()
    assert counts(run) == [1, 0, 0]
    assert checkpoints(run) == {WIDGETS: 100}
    assert run.scope_reads == [WIDGETS]
    with run.queue.connect() as db:
        reason, = db.execute("SELECT reason FROM project_rules WHERE repo = ?", (IDLE,)).fetchone()
        errors = db.execute("SELECT error FROM poll_errors WHERE repo = ?", (IDLE,)).fetchall()
    assert "HTTP 404" in reason and errors == []

    run.factory_down.clear()
    run.now = 160
    run.poll()
    assert counts(run) == [1, 1, 0]
    assert wakes(run) == [1, 1, 0]
    assert checkpoints(run) == {WIDGETS: 100, IDLE: 160}


def test_cadence_failed_scope_read_is_recorded_and_retried_without_blocking_others(cadence_poll):
    run = cadence_poll
    run.tree_down.add(IDLE)
    run.poll()
    assert counts(run) == [1, 0, 0]
    assert checkpoints(run) == {WIDGETS: 100}
    with run.queue.connect() as db:
        errors = db.execute("SELECT error FROM poll_errors WHERE repo = ? AND ticket_id = 'weekly'",
                            (IDLE,)).fetchall()
    assert [row[0].startswith("verify-upkeep:") for row in errors] == [True]

    run.tree_down.clear()
    run.now = 160
    run.poll()
    assert counts(run) == [1, 1, 0]
    assert wakes(run) == [1, 1, 0]
    assert checkpoints(run) == {WIDGETS: 100, IDLE: 160}


@pytest.mark.parametrize("broken", ["verify-missing", "malformed"])
def test_cadence_ineligible_while_a_pass_is_open_keeps_the_week_due(cadence_poll, broken):
    run = cadence_poll
    run.poll()
    healthy = run.factories[IDLE]
    run.factories[IDLE] = (
        healthy.replace("verify: verify-app", "verify: verify-missing") if broken == "verify-missing"
        else "# factory\n\n```yaml\nnot: [valid\n```\n"
    )
    run.now = 100 + WEEK
    run.poll()
    assert counts(run) == [1, 1, 0]
    assert checkpoints(run) == {WIDGETS: 100 + WEEK, IDLE: 100}
    assert run.scope_reads.count(IDLE) == 2
    with run.queue.connect() as db:
        errors = db.execute("SELECT error FROM poll_errors WHERE repo = ? AND ticket_id = 'weekly'",
                            (IDLE,)).fetchall()
    assert [row[0].startswith("verify-upkeep:") for row in errors] == [True]

    close_open(run)
    run.factories[IDLE] = healthy
    run.now = 100 + WEEK + 60
    run.poll()
    assert [sum(not closed for _, closed in items) for items in passes(run).values()] == [0, 1, 0]
    assert counts(run) == [1, 2, 0]
    assert checkpoints(run) == {WIDGETS: 100 + WEEK, IDLE: 100 + WEEK + 60}
