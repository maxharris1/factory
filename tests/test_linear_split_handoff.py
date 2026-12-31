import hashlib
import json
import os
import stat
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Thread

import pytest

from lib import max_actions as actions
from lib import ownership
from lib.dispatch import plan
from lib.commands import ops
from lib.dispatch.constants import MAIN_FIX_PROOF_UNAVAILABLE, PAUSE_CLEARS, SIZE_APPROVAL_STALE
from lib.factory_md import FactoryContext
from lib.feeder import Feeder
from lib.github_actions import GhResult
from lib.intake_live import (
    LINEAR_BLOCKS_QUERY,
    LINEAR_INTAKE_QUERY,
    LINEAR_ISSUE_CREATE_MUTATION,
    LINEAR_ISSUE_RELATION_CREATE_MUTATION,
    LINEAR_RELATIONS_PAGE,
    LINEAR_RELATIONS_QUERY,
    LINEAR_SPLIT_CHILDREN_QUERY,
    LINEAR_SPLIT_ISSUE_QUERY,
    LINEAR_SPLIT_SOURCE_QUERY,
    LINEAR_TEAM_SCOPE_QUERY,
    LinearIntakeClient,
)
from lib.linear_split import (
    LINEAR_ISSUE_ID_QUERY,
    LinearPlanSnapshot,
    LinearSplitTarget,
    child_marker,
    find_child_markers,
    preview_linear_split,
    render_private_preview,
)
from lib.orch_yml import load_orch_yml
from lib.poll_source import HTTPResult, LivePollSource
from lib.queue import JobRequest, SQLiteJobQueue, ensure_ticket_state_table
from tests.test_approver_credential import MAX
from tests.test_dispatcher import GO, job_count
from tests.test_feeder import LINEAR_FACTORY_MD, FakeGitHub, FakeLinear, context_for, machines
from tests.test_linear_split_create import (
    ISSUE_ID,
    SCOPE_REPLY,
    SOURCE_REPLY,
    FakeSource,
    _changed,
    _page,
    _relation,
    _SharedLinearSplitStore,
)
from tests.test_plan_size import APPROVALS, SplitFlow, estimated, plan_header, post, size_wakes

FINGERPRINT = "a" * 64
OTHER = "b" * 64


def parked(tmp_path: Path, tickets: str = "linear") -> SplitFlow:
    flow = SplitFlow(tmp_path, tickets=tickets)
    assert flow.plan("500", "ac=met", estimated(760)) == "waiting-max-size"
    return flow


def claim(flow: SplitFlow, fingerprint: str = FINGERPRINT, comment: str = "500", decision: str = "first") -> str:
    with flow.queue.connect() as connection:
        result = plan.claim_linear_split_decision(
            connection,
            flow.snapshot(),
            plan_comment_id=comment,
            fingerprint=fingerprint,
            decided_by=MAX,
            decision_id=decision,
            now=flow.now[0],
        )
        assert not connection.in_transaction
        return result


def decisions(flow: SplitFlow) -> list[tuple]:
    with flow.queue.connect() as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'linear_split_decisions'").fetchone():
            return []
        rows = connection.execute(
            "SELECT fingerprint, decision_id, state, created_at, updated_at FROM linear_split_decisions"
        )
        return [tuple(row) for row in rows]


TICKET = "AUT-10"
SOURCE_BODY = (
    "Risk: high\nPlan first: yes\nDepends on: none\nConflicts with: none\n\n## Goal\nG\n\n"
    "## Acceptance criteria\n- Export [req:o1 proof:unit]\n- Docs [req:o2 proof:docs]\n"
)
PLAN = (
    "Estimate: 500\n\n## Proposed split\n\n"
    "### Part 1: Export\nEstimate: 250\nDepends on: none\n- ac-1: Export [req:o1 proof:unit]\n\n"
    "### Part 2: Docs\nEstimate: 250\nDepends on: part 1\n- ac-2: Docs [req:o2 proof:docs]\n"
)


def orch_yml(approver: str = "owner", *others: str) -> str:
    users = (approver, *others)
    trusted = "".join(f"  {user}: [codex-bot]\n" for user in users)
    return (
        "poll_seconds: 60\nlinear:\n  api_key_env: LINEAR_API_KEY\n"
        "projects:\n  - repo: Owner/Repo\n    factory_ref: main\n    linear_project_ids: [project-uuid-1]\n"
        f"trusted_linear_users:\n{trusted}approver_linear_users: [{', '.join(users)}]\n"
        "dashboard:\n  settings:\n    spool: /srv/spool\n    spool_owner: dash\n    approver: alice\n"
    )


ASSIGNEE = "3f1c2b4a-5d6e-4f70-8a9b-0c1d2e3f4a5b"
PLAN_IDS = {"github": "500", "linear": "5f0c1d3e-8a57-4c39-9d5e-0b6a7c2f1e44"}


def shared_orch(*users: str) -> str:
    return "factory_owner: alice\n" + orch_yml(*users).replace(
        "    linear_project_ids: [project-uuid-1]\n",
        "    linear_project_ids: [project-uuid-1]\n    shared_repo: true\n"
        f"    intake:\n      linear_state: Backlog\n      linear_assignees: {{project-uuid-1: [{ASSIGNEE}]}}\n",
    )


class LinkedFlow(SplitFlow):
    def snapshot(self):
        return replace(super().snapshot(), source_issue=TICKET, pr_number="42")


class PreviewDesk:
    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: str, body: str = SOURCE_BODY, text: str = PLAN,
        *, plan_id: str | None = None,
    ) -> None:
        self.home, self.plan_id, self.text = home, plan_id or PLAN_IDS[home], text
        self.flow = LinkedFlow(tmp_path, tickets="linear")
        assert self.flow.plan(self.plan_id, "ac=met", text) == "waiting-max-size"
        self.db = self.flow.queue.path
        self.rename("42", TICKET)
        self.orch = tmp_path / "orch.yml"
        self.orch.write_text(orch_yml(), encoding="utf-8")
        self.receipt_dir = tmp_path / "receipts"
        self.reply = _changed(SOURCE_REPLY, "issue.description", body)
        self.reply["issue"]["inverseRelations"] = _page()
        self.reply["comment"].update(id=self.plan_id, body=plan_header("ac=met") + text)
        self.pull_comment = {
            "id": 500, "user": {"login": "claude-login"}, "body": plan_header("ac=met") + text,
            "created_at": "2026-12-29T12:05:00Z", "updated_at": "2026-12-29T12:05:00Z",
            "html_url": "https://github.com/Owner/Repo/pull/42#issuecomment-500",
        }
        if home == "github":
            self.reply["comment"] = None
        self.pull_body = ""
        self.now = 1000.0
        self.status = 200
        self.relation_pages = 0  # of the parent, after its first
        self.events: list[str] = []  # each Linear query sent, and "wait" for each sleep
        self.on_sleep: Callable[[], None] = lambda: None
        self.on_request: Callable[[str], None] = lambda query: None
        self.on_after_request: Callable[[str], None] = lambda query: None
        self.branch_override: dict[str, str] = {}
        self.sources: list[LivePollSource] = []
        self.issues: list[dict] = []
        self.relations: list[list[str]] = []
        self.gh_calls: list[list[str]] = []
        self.on_pull_body: Callable[[], None] = lambda: None
        monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
        desk = self

        class Source(LivePollSource):
            """The poller's own source, its write gate and Linear budget included, over an offline store."""

            def __init__(self, config) -> None:
                super().__init__(
                    config, environ={"LINEAR_API_KEY": "key"}, gh_runner=desk.gh, linear_transport=self.answer,
                    clock=lambda: desk.now, sleep=desk.sleep,
                )
                self.store = _SharedLinearSplitStore(desk.reply, SCOPE_REPLY)
                self.store.issues, self.store.relations = desk.issues, desk.relations
                self.store._next_number = 11 + len(desk.issues)
                self.documents: list[dict] = []
                desk.sources.append(self)

            def answer(self, url: str, headers: object, payload: bytes, timeout: float) -> HTTPResult:
                document = json.loads(payload)
                self.documents.append(document)
                desk.events.append(document["query"])
                query, key = document["query"], document["variables"].get("issue")
                desk.on_request(query)
                if desk.status != 200:
                    return HTTPResult(desk.status, "{}")
                if query == LINEAR_SPLIT_ISSUE_QUERY:
                    reply = {"data": {"issue": desk.reply["issue"]}}
                elif query == LINEAR_RELATIONS_QUERY:
                    page = int(document["variables"]["after"])
                    more = page < desk.relation_pages
                    relations = _page(_relation("OPS-99", kind="related"), more=more, cursor=str(page + 1))
                    reply = {"data": {"issue": {"id": ISSUE_ID, "inverseRelations": relations}}}
                elif query == LINEAR_ISSUE_ID_QUERY:
                    reply = {"data": {"issue": {"id": ISSUE_ID if key == TICKET else f"id-{key}", "identifier": key}}}
                else:
                    self.store.source_reply = desk.reply
                    reply = self.store._linear_request(document)
                    if query == LINEAR_ISSUE_CREATE_MUTATION:
                        created_issue = reply["data"]["issueCreate"]["issue"]
                        if created_issue["identifier"] in desk.branch_override:
                            created_issue["gitBranchName"] = desk.branch_override[created_issue["identifier"]]
                if query == LINEAR_BLOCKS_QUERY:
                    blocks = reply["data"]["issue"]["inverseRelations"]
                    end = int(document["variables"]["after"] or 0) + LINEAR_RELATIONS_PAGE
                    more = len(blocks["nodes"]) > end
                    blocks.update(_page(*blocks["nodes"][end - LINEAR_RELATIONS_PAGE:end], more=more, cursor=str(end)))
                desk.on_after_request(query)
                return HTTPResult(desk.status, json.dumps(reply))

            def factory_context(self, project) -> FactoryContext:
                return FactoryContext(desk.flow.factory, "")

        monkeypatch.setattr(ops, "LivePollSource", Source)

    def gh(self, argv, timeout: float) -> GhResult:
        call = list(argv[argv.index("api") + 1:])
        if call[-1].endswith("/pulls/42"):
            self.on_pull_body()
            return GhResult(0, json.dumps({"body": self.pull_body}), "")
        self.gh_calls.append(call)
        return GhResult(0, json.dumps([{**self.pull_comment, "id": 499}, self.pull_comment]), "")

    def sleep(self, seconds: float) -> None:
        self.events.append("wait")
        self.now += seconds
        self.on_sleep()

    def share(self, state: ownership.State = "owned", ticket: str = TICKET) -> None:
        """Share the repo, with the ticket recorded in this Factory's database."""
        self.reply["issue"]["assignee"] = {"id": ASSIGNEE}
        self.orch.write_text(shared_orch(), encoding="utf-8")
        with self.flow.queue.connect() as connection:
            ownership.bind(connection, "alice", 1.0)
            ownership.put(
                connection, "owner/repo", ticket, slug="alice", state=state, source="feeder", now=1.0,
                ticket_id=ticket, pr_number="42", linear_id=ISSUE_ID,
            )

    def page_relations(self, pages: int) -> None:
        self.relation_pages = pages
        self.reply["issue"]["inverseRelations"]["pageInfo"] = {"hasNextPage": pages > 0, "endCursor": "1"}

    def database(self, statement: str, *values: object) -> None:
        with self.flow.queue.connect() as connection:
            connection.execute(statement, values)

    def run(self, *flags: str, actor: str = "linear:owner", command: str = "preview") -> int:
        return ops.linear_split_command([
            command, "--actor", actor, "--repo", "owner/repo", "--ticket", TICKET,
            "--orch", str(self.orch), "--db", str(self.db), *flags,
        ])

    def accept(
        self, fingerprint: str, state: str = "Todo", *, actor: str = "linear:owner", receipt_dir: Path | None = None,
    ) -> int:
        return self.run(
            "--child-state", state, "--fingerprint", fingerprint,
            "--receipt-dir", str(receipt_dir or self.receipt_dir), command="accept", actor=actor,
        )

    def receipt(self, fingerprint: str, receipt_dir: Path | None = None) -> actions.LinearSplitReceipt | None:
        key = actions.LinearSplitReceipt(
            repo="Owner/Repo", parent_ticket_id=TICKET, plan_comment_id=self.plan_id,
            fingerprint=fingerprint, decision_id="lookup", actor="lookup",
        ).receipt_key
        return actions.LinearSplitReceiptStore(receipt_dir or self.receipt_dir).read(key)

    def mutations(self) -> list[str]:
        return [q for q in self.events if q in (LINEAR_ISSUE_CREATE_MUTATION, LINEAR_ISSUE_RELATION_CREATE_MUTATION)]

    def during(self, query: str, change: Callable[[], None]) -> None:
        def on_request(sent: str) -> None:
            if sent == query:
                change()

        self.on_request = on_request

    def interrupt_second_create(self, fingerprint: str, capsys) -> None:
        def fail_second(query: str) -> None:
            self.status = 500 if query == LINEAR_ISSUE_CREATE_MUTATION and len(self.issues) == 1 else 200

        self.on_request = fail_second
        assert self.accept(fingerprint) == 7
        self.on_request = lambda query: None
        out, err = capsys.readouterr()
        assert "write-unconfirmed" in err
        stored = self.receipt(fingerprint)
        assert stored is not None
        assert out == stored.render()
        assert [(c.part_id, c.issue_key, c.status) for c in stored.children] == [("part-1", "AUT-11", "created")]
        assert self.events[-1] == LINEAR_SPLIT_CHILDREN_QUERY
        assert self.mutations() == [LINEAR_ISSUE_CREATE_MUTATION] * 2
        assert (len(self.issues), self.relations) == (1, [])
        self.events.clear()

    def previewed(self, capsys, state: str = "Todo") -> str:
        assert self.run("--child-state", state, "--json") == 0
        return json.loads(capsys.readouterr().out)["fingerprint"]

    def creates(self) -> int:
        sent = [document["query"] for source in self.sources for document in source.documents]
        return sent.count(LINEAR_ISSUE_CREATE_MUTATION)

    def created_inputs(self) -> list[dict]:
        sent = [document for source in self.sources for document in source.documents]
        return [
            document["variables"]["input"] for document in sent if document["query"] == LINEAR_ISSUE_CREATE_MUTATION
        ]

    def rename(self, old: str, new: str) -> None:
        with self.flow.queue.connect() as connection:
            tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            for table in {"ticket_state", "plan_events", "ticket_sources", "linear_split_decisions"} & tables:
                connection.execute(f"UPDATE {table} SET ticket_id = ? WHERE ticket_id = ?", (new, old))

    def resume(self, body: str, author: str) -> str:
        self.rename(TICKET, "42")
        outcome = self.flow.say("501", body, author)
        self.rename("42", TICKET)
        return outcome

    def state(self) -> str:
        with self.flow.queue.connect() as connection:
            [(state,)] = connection.execute("SELECT workflow_state FROM ticket_state WHERE ticket_id = ?", (TICKET,))
        return state

    def expected(self, state: str | None = None, kind: str | None = None):
        config, _ = load_orch_yml(self.orch)
        reply = {**self.reply, "comment": self.reply["comment"] or {**SOURCE_REPLY["comment"], "id": self.plan_id}}
        client = LinearIntakeClient(FakeSource(reply), {"project-uuid-1": "Owner/Repo"})
        source, comment = client.linear_split_source(ISSUE_ID, self.plan_id)
        if self.home == "github":
            comment = LinearPlanSnapshot(
                "500", plan_header("ac=met") + self.text, "claude-login", "2026-12-29T12:05:00+00:00",
                plan_url="https://github.com/Owner/Repo/pull/42#issuecomment-500",
            )
        return preview_linear_split(source, comment, LinearSplitTarget(self.flow.factory, config.projects[0], state, kind))

    def stored(self) -> tuple[str, int]:
        """The database file's hash and the size of its WAL, where an uncheckpointed write would be."""
        wal = Path(f"{self.db}-wal")
        return hashlib.sha256(self.db.read_bytes()).hexdigest(), wal.stat().st_size if wal.exists() else 0


@pytest.fixture
def desk(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PreviewDesk:
    return PreviewDesk(tmp_path, monkeypatch, getattr(request, "param", "github"))


@pytest.mark.parametrize("desk", ["github", "linear"], indirect=True)
@pytest.mark.parametrize("case", ["text", "json", "child-state", "not-parked", "nested", "edited", "other-issue"])
def test_preview_from_parked_plan_writes_nothing(desk: PreviewDesk, capsys, case: str) -> None:
    flags = {"json": ["--json"], "child-state": ["--child-state", "Todo"]}.get(case, [])
    if case == "not-parked":
        with desk.flow.queue.connect() as connection:
            connection.execute("UPDATE ticket_state SET workflow_state = 'building'")
    elif case == "nested":
        marker = child_marker("issue-uuid-0", FINGERPRINT, "part-1")
        desk.reply = _changed(desk.reply, "issue.description", f"{SOURCE_BODY}\n{marker}\n")
    elif case == "edited":
        if desk.home == "github":
            desk.pull_comment["updated_at"] = "2026-12-29T13:00:00Z"
        else:
            desk.reply = _changed(desk.reply, "comment.editedAt", "2026-12-29T13:00:00Z")
    elif case == "other-issue":
        desk.reply = _changed(desk.reply, "issue.identifier", "AUT-11")
    before = desk.stored()

    code = desk.run(*flags)

    out, err = capsys.readouterr()
    assert desk.stored() == before
    assert decisions(desk.flow) == []
    [source] = desk.sources
    sent = [(document["query"], document["variables"]) for document in source.documents]
    reads = [
        (LINEAR_ISSUE_ID_QUERY, {"issue": TICKET}),
        (LINEAR_SPLIT_ISSUE_QUERY, {"issue": ISSUE_ID}) if desk.home == "github"
        else (LINEAR_SPLIT_SOURCE_QUERY, {"issue": ISSUE_ID, "comment": desk.plan_id}),
    ]
    if case == "not-parked":
        assert (code, out, sent, desk.gh_calls) == (3, "", [], [])
        assert "no parked Linear size plan" in err
        return
    if case == "child-state":
        reads.append((LINEAR_TEAM_SCOPE_QUERY, {"team": "team-uuid-1", "labelTeam": "team-uuid-1"}))
    assert sent == reads
    assert desk.gh_calls == (
        [["--paginate", "repos/Owner/Repo/issues/42/comments?per_page=100"]] if desk.home == "github" else []
    )
    if case == "other-issue":
        assert (code, out) == (2, "")
        assert "AUT-11, not AUT-10" in err
        return
    if case in ("nested", "edited"):
        assert code == 4
        assert ("nested-split-unsupported" if case == "nested" else "plan-edited") in out
        assert "Fingerprint" not in out
        return
    expected = desk.expected(*(("Todo", "unstarted") if case == "child-state" else ()))
    assert code == 0
    assert expected.proposal is not None
    if case == "json":
        assert json.loads(out) == {
            "schema": "factory-linear-split-preview/v1", "plan_comment_id": desk.plan_id, "generation": 1,
            "fingerprint": expected.proposal.fingerprint, "preview": expected.to_dict(),
        }
    else:
        assert out == render_private_preview(expected)
        assert out.startswith("# Private Linear split preview: AUT-10\n")
        assert f"- Fingerprint: `{expected.proposal.fingerprint}`" in out
    if case == "child-state":
        assert expected.proposal.fingerprint != desk.expected().proposal.fingerprint


@pytest.mark.parametrize("case", ["not-on-the-pull", "no-linked-pull"])
def test_preview_refuses_a_github_plan_it_cannot_read(desk: PreviewDesk, capsys, case: str) -> None:
    if case == "not-on-the-pull":
        desk.pull_comment["id"] = 501
    else:
        with desk.flow.queue.connect() as connection:
            connection.execute("UPDATE ticket_sources SET pr_number = NULL")
    before = desk.stored()

    assert desk.run() == 2

    out, err = capsys.readouterr()
    assert out == ""
    assert ("Owner/Repo#42 has no plan comment 500" if case == "not-on-the-pull" else "no linked pull request") in err
    assert desk.stored() == before


@pytest.mark.parametrize("case", ["no-dashboard", "trusted-placeholder", "approver-placeholder"])
def test_preview_needs_only_the_linear_approver_list(desk: PreviewDesk, capsys, case: str) -> None:
    desk.orch.write_text({
        "no-dashboard": orch_yml().split("dashboard:")[0],
        "trusted-placeholder": orch_yml() + "trusted_logins:\n  REPLACE_WITH_LOGIN: [claude-bot]\n",
        "approver-placeholder": orch_yml() + "approver_logins: [REPLACE_WITH_LOGIN]\n",
    }[case], encoding="utf-8")

    assert desk.run() == 0
    assert "- Fingerprint: `" in capsys.readouterr().out
    assert desk.run(actor="linear:stranger") == 1
    assert desk.run(actor="alice") == 1


@pytest.mark.parametrize("command", ["preview", "accept"])
@pytest.mark.parametrize("case", ["github-login", "unlisted", "removed", "changed-while-loading"])
def test_preview_refuses_unauthorized_actor(
    desk: PreviewDesk, monkeypatch: pytest.MonkeyPatch, capsys, case: str, command: str,
) -> None:
    flags = (
        ["--child-state", "Todo", "--fingerprint", FINGERPRINT, "--receipt-dir", str(desk.receipt_dir)]
        if command == "accept" else []
    )
    actor = {"github-login": "alice", "unlisted": "linear:stranger"}.get(case, "linear:owner")
    if case == "removed":
        assert desk.run() == 0
        desk.sources.clear()
        capsys.readouterr()
        desk.orch.write_text(orch_yml("someone-else"), encoding="utf-8")
    elif case == "changed-while-loading":
        def load(path, **options):
            loaded = load_orch_yml(path, **options)
            desk.orch.write_text(orch_yml("someone-else"), encoding="utf-8")
            return loaded

        monkeypatch.setattr(ops, "load_orch_yml", load)
    monkeypatch.setattr(ops, "_read_only_db", lambda db: pytest.fail("the database was opened"))
    before = desk.stored()

    assert desk.run(*flags, actor=actor, command=command) == 1

    assert tuple(capsys.readouterr()) == ("", f"linear-split {command}: unauthorized\n")
    assert desk.sources == []
    assert desk.stored() == before


@pytest.mark.parametrize("desk", ["github", "linear"], indirect=True)
def test_accept_requires_the_exact_previewed_fingerprint(desk: PreviewDesk, capsys) -> None:
    fingerprint = desk.previewed(capsys)
    in_progress = desk.previewed(capsys, "In Progress")
    refused = [
        (fingerprint[:63], "Todo", 2), (fingerprint.upper(), "Todo", 2),
        (OTHER, "Todo", 5), (in_progress, "Todo", 5), (fingerprint, "In Progress", 5),
    ]
    for given, state, code in refused:
        desk.sources.clear()
        before = desk.stored()
        assert desk.accept(given, state) == code
        assert desk.stored() == before
        out, err = capsys.readouterr()
        assert out == ""
        assert fingerprint not in err and in_progress not in err
        assert ("fingerprint-mismatch" in err) == (code == 5)
        assert bool(desk.sources) == (code == 5)
        assert (desk.creates(), decisions(desk.flow)) == (0, [])
    for missing in (
        ["--child-state", "Todo", "--receipt-dir", str(desk.receipt_dir)],
        ["--fingerprint", fingerprint, "--receipt-dir", str(desk.receipt_dir)],
        ["--child-state", "Todo", "--fingerprint", fingerprint],
    ):
        assert desk.run(*missing, command="accept") == 2
    capsys.readouterr()

    assert desk.accept(fingerprint) == 0

    stored_receipt = desk.receipt(fingerprint)
    assert stored_receipt is not None and stored_receipt.stopped is None
    assert capsys.readouterr().out == stored_receipt.render()
    assert [(c.part_id, c.issue_key, c.status) for c in stored_receipt.children] == [
        ("part-1", "AUT-11", "created"), ("part-2", "AUT-12", "created"),
    ]
    [(stored, decision_id, state, _, _)] = decisions(desk.flow)
    assert (stored, state) == (fingerprint, "done")
    assert desk.state() == "abandoned"
    assert decision_id.startswith("cli:")
    with desk.flow.queue.connect() as connection:
        [(decided_by,)] = connection.execute("SELECT decided_by FROM linear_split_decisions")
    assert decided_by == "linear:owner"
    markers = [marker for issue in desk.issues for marker in find_child_markers(issue["description"])[0]]
    assert [(marker.fingerprint, marker.part_id) for marker in markers] == [
        (fingerprint, "part-1"), (fingerprint, "part-2"),
    ]
    assert desk.relations == [[issue["id"] for issue in desk.issues]]


@pytest.mark.parametrize("desk", ["github", "linear"], indirect=True)
@pytest.mark.parametrize("change", ["description", "labels", "plan", "after-claim"])
def test_accept_rereads_live_parent_and_refuses_drift(desk: PreviewDesk, capsys, change: str) -> None:
    fingerprint = desk.previewed(capsys)

    def edit_parent() -> None:
        desk.reply = _changed(desk.reply, "issue.description", SOURCE_BODY.replace("Goal\nG", "Goal\nChanged"))

    if change == "description":
        edit_parent()
    elif change == "labels":
        desk.reply = _changed(desk.reply, "issue.labels", _page({"name": "risk: high"}))
    elif change == "plan":
        if desk.home == "github":
            desk.pull_comment["updated_at"] = "2026-12-29T13:00:00Z"
        else:
            desk.reply["comment"]["editedAt"] = "2026-12-29T13:00:00Z"
    else:
        desk.during(LINEAR_SPLIT_CHILDREN_QUERY, edit_parent)

    code = desk.accept(fingerprint)
    out, err = capsys.readouterr()
    if change == "after-claim":
        assert code == 7 and "stale-proposal" in err
        assert [row[0] for row in decisions(desk.flow)] == [fingerprint]
    else:
        if change == "plan":
            assert code == 4 and "plan-edited" in out
        else:
            assert code == 5 and "fingerprint-mismatch" in err
        assert decisions(desk.flow) == []
    assert desk.mutations() == []


@pytest.mark.parametrize("state", ["queued", "running"])
def test_accept_refuses_active_work(desk: PreviewDesk, capsys, state: str) -> None:
    fingerprint = desk.previewed(capsys)
    queue = desk.flow.queue
    queue.enqueue(JobRequest("Owner/Repo", TICKET, "build", "claude", "501", 600), dedupe_key="active-build")
    if state == "running":
        assert queue.claim("claude") is not None

    assert desk.accept(fingerprint) == 6
    assert "active-work: nothing was created" in capsys.readouterr().err
    assert (decisions(desk.flow), desk.mutations()) == ([], [])


@pytest.mark.parametrize("parked", [False, True])
def test_accept_refuses_superseded_plan(desk: PreviewDesk, capsys, parked: bool) -> None:
    fingerprint = desk.previewed(capsys)
    desk.database(
        "INSERT INTO plan_events VALUES ('owner/repo', ?, '501', ?)", TICKET,
        "waiting-max-size" if parked else "queued-plan-build",
    )
    if parked:
        desk.database("UPDATE ticket_state SET paused_question_id = '501' WHERE ticket_id = ?", TICKET)
        desk.pull_comment["id"] = 501

    assert desk.accept(fingerprint) == (5 if parked else 6)
    assert ("fingerprint-mismatch" if parked else "superseded: nothing was created") in capsys.readouterr().err
    assert (decisions(desk.flow), desk.mutations()) == ([], [])


@pytest.mark.parametrize("when", ["before", "reading", "after-claim", "budget-wait", "blocker"])
def test_accept_refuses_stale_authority(desk: PreviewDesk, capsys, when: str) -> None:
    if when == "budget-wait":
        desk.page_relations(13)
    fingerprint = desk.previewed(capsys)
    desk.events.clear()
    desk.gh_calls.clear()

    def revoke() -> None:
        desk.orch.write_text(orch_yml("other"), encoding="utf-8")

    if when == "before":
        revoke()
    elif when == "budget-wait":
        desk.on_sleep = revoke
    else:
        trigger = {
            "reading": LINEAR_SPLIT_ISSUE_QUERY, "after-claim": LINEAR_SPLIT_CHILDREN_QUERY,
            "blocker": LINEAR_BLOCKS_QUERY,
        }[when]
        desk.during(trigger, revoke)

    if when in ("before", "reading"):
        before = desk.stored()
        assert desk.accept(fingerprint) == 1
        assert capsys.readouterr() == ("", "linear-split accept: unauthorized\n")
        assert desk.stored() == before
        assert decisions(desk.flow) == []
        if when == "before":
            assert (desk.events, desk.gh_calls) == ([], [])
    else:
        assert desk.accept(fingerprint) == 7
        assert "write-refused" in capsys.readouterr().err
        assert [row[0] for row in decisions(desk.flow)] == [fingerprint]
    assert desk.mutations() == ([LINEAR_ISSUE_CREATE_MUTATION] * 2 if when == "blocker" else [])


@pytest.mark.parametrize("desk", ["github", "linear"], indirect=True)
@pytest.mark.parametrize("replay", [False, True], ids=["claim", "replay"])
def test_accept_rechecks_authority_after_pull_body(desk: PreviewDesk, capsys, replay: bool) -> None:
    desk.share()
    fingerprint = desk.previewed(capsys)
    if replay:
        desk.interrupt_second_create(fingerprint, capsys)
    desk.orch.write_text(shared_orch("owner", "other"), encoding="utf-8")

    def revoke() -> None:
        desk.orch.write_text(shared_orch("other"), encoding="utf-8")

    desk.on_pull_body = revoke
    if replay:
        assert desk.accept(fingerprint, actor="linear:other") == 7
        out, err = capsys.readouterr()
        assert "untrusted-decision-author" in err
        assert "stopped: untrusted-decision-author" in out
        stored = desk.receipt(fingerprint)
        assert stored is not None
        assert [(c.part_id, c.issue_key, c.status) for c in stored.children] == [("part-1", "AUT-11", "created")]
        assert desk.mutations() == []
    else:
        status = desk.accept(fingerprint)
        assert (status, decisions(desk.flow), desk.mutations()) == (1, [], [])
        assert capsys.readouterr() == ("", "linear-split accept: unauthorized\n")
        assert desk.accept(fingerprint, actor="linear:other") == 0
        assert desk.relations == [["child-11", "child-12"]]


@pytest.mark.parametrize("when", ["before", "reading", "decider-removed", "actor-removed", "invalid-config"])
def test_accept_refuses_stale_authority_on_replay(desk: PreviewDesk, capsys, when: str) -> None:
    fingerprint = desk.previewed(capsys)
    desk.interrupt_second_create(fingerprint, capsys)

    def revoke() -> None:
        remaining = "owner" if when == "actor-removed" else "other"
        desk.orch.write_text("[" if when == "invalid-config" else orch_yml(remaining), encoding="utf-8")

    if when == "before":
        revoke()
    else:
        desk.orch.write_text(orch_yml("owner", "other"), encoding="utf-8")
        desk.during(LINEAR_SPLIT_ISSUE_QUERY if when == "reading" else LINEAR_SPLIT_CHILDREN_QUERY, revoke)

    assert desk.accept(fingerprint, actor="linear:other") == 7
    expected = "untrusted-decision-author" if when in ("before", "reading") else "write-refused"
    assert expected in capsys.readouterr().err
    assert desk.mutations() == []


@pytest.mark.parametrize("concurrent", [False, True])
def test_competing_decisions_refused(desk: PreviewDesk, capsys, monkeypatch, concurrent: bool) -> None:
    states = ["Todo", "In Progress"]
    fingerprints = [desk.previewed(capsys, state) for state in states]
    if concurrent:
        start = Barrier(2, timeout=10)

        def compete(*args, **kwargs):
            start.wait()
            return plan.claim_linear_split_decision(*args, **kwargs)

        monkeypatch.setattr(ops, "claim_linear_split_decision", compete)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(desk.accept, fingerprints, states))
        assert sorted(results) == [0, 6]
        winner = fingerprints[results.index(0)]
    else:
        winner = fingerprints[0]
        assert desk.accept(winner) == 0
        before = decisions(desk.flow)
        assert desk.accept(fingerprints[1], states[1]) == 6
        assert decisions(desk.flow) == before

    assert "competing-decision: nothing was created" in capsys.readouterr().err
    assert [row[0] for row in decisions(desk.flow)] == [winner]
    assert desk.mutations() == [LINEAR_ISSUE_CREATE_MUTATION] * 2 + [LINEAR_ISSUE_RELATION_CREATE_MUTATION]
    assert desk.relations == [["child-11", "child-12"]]
    markers = [marker for issue in desk.issues for marker in find_child_markers(issue["description"])[0]]
    assert [(marker.fingerprint, marker.part_id) for marker in markers] == [(winner, "part-1"), (winner, "part-2")]


@pytest.mark.parametrize("first", ["go", "accept"])
def test_competing_decisions_refused_with_go(desk: PreviewDesk, capsys, monkeypatch, first: str) -> None:
    fingerprint = desk.previewed(capsys)
    flow = desk.flow
    desk.database("UPDATE handled_comments SET ticket_id = ? WHERE ticket_id = '42'", TICKET)
    desk.database("UPDATE jobs SET ticket_id = ? WHERE ticket_id = '42'", TICKET)
    desk.database(
        "UPDATE jobs SET detail = json_set(detail, '$.size_inputs.ticket_id', ?) WHERE action = 'clarify'", TICKET,
    )
    flow.now[0] += 10
    post(flow, "501", GO.format(state="building"), MAX, flow.now[0])
    both_read = Barrier(2, timeout=10)
    committed = Event()
    go_done = Event()

    def ordered(name, decide):
        def compete(*args, **kwargs):
            both_read.wait()
            if name != first:
                assert committed.wait(10)
            result = decide(*args, **kwargs)
            committed.set()
            if name == "go":
                go_done.set()
            return result

        return compete

    def complete_after_go(*args, **kwargs):
        if first == "accept":
            assert go_done.wait(10)
        return plan.complete_linear_split_decision(*args, **kwargs)

    monkeypatch.setattr(ops, "claim_linear_split_decision", ordered("accept", plan.claim_linear_split_decision))
    monkeypatch.setattr(ops, "complete_linear_split_decision", complete_after_go)
    monkeypatch.setattr(flow.dispatcher, "_resume_paused", ordered("go", flow.dispatcher._resume_paused))
    ticket = replace(flow.snapshot(), ticket_id=TICKET)
    with ThreadPoolExecutor(max_workers=1) as worker:
        accept = worker.submit(desk.accept, fingerprint)
        flow.dispatcher.process(ticket)
        code = accept.result()

    outcome = flow.dispatcher._handled_outcome(ticket, "501")
    with flow.queue.connect() as connection:
        builds = connection.execute("SELECT count(*) FROM jobs WHERE action = 'build'").fetchone()[0]
    if first == "go":
        assert (outcome, desk.state(), builds) == ("resumed-build", "building", 1)
        assert code == 3 and "not-parked" in capsys.readouterr().err
        assert (decisions(flow), desk.mutations()) == ([], [])
    else:
        assert (outcome, desk.state(), builds) == (SIZE_APPROVAL_STALE, "abandoned", 0)
        assert code == 0
        assert [(row[0], row[2]) for row in decisions(flow)] == [(fingerprint, "done")]
        assert desk.relations == [["child-11", "child-12"]]


def test_partial_creation_resumes_through_reconciler(desk: PreviewDesk, capsys) -> None:
    fingerprint = desk.previewed(capsys)
    desk.interrupt_second_create(fingerprint, capsys)
    [(stored, decision_id, state, created_at, _)] = decisions(desk.flow)
    assert (stored, state) == (fingerprint, "partial")
    desk.orch.write_text(orch_yml("owner", "other"), encoding="utf-8")

    assert desk.accept(fingerprint, actor="linear:other") == 0
    completed_receipt = desk.receipt(fingerprint)
    assert completed_receipt is not None and completed_receipt.stopped is None
    assert capsys.readouterr().out == completed_receipt.render()
    assert [(c.part_id, c.issue_key, c.status) for c in completed_receipt.children] == [
        ("part-1", "AUT-11", "adopted"), ("part-2", "AUT-12", "created"),
    ]
    assert desk.mutations() == [LINEAR_ISSUE_CREATE_MUTATION, LINEAR_ISSUE_RELATION_CREATE_MUTATION]
    assert desk.relations == [["child-11", "child-12"]]
    assert [row[:4] for row in decisions(desk.flow)] == [(fingerprint, decision_id, "done", created_at)]
    assert desk.state() == "abandoned"
    with desk.flow.queue.connect() as connection:
        [(decided_by,)] = connection.execute("SELECT decided_by FROM linear_split_decisions")
    assert decided_by == "linear:owner"

    desk.events.clear()
    assert desk.accept(fingerprint) == 0
    assert capsys.readouterr().out == completed_receipt.render()
    assert (desk.events, desk.mutations(), len(desk.issues), desk.relations) == (
        [], [], 2, [["child-11", "child-12"]],
    )


@pytest.mark.parametrize(
    "case", ["elsewhere", "other-owner", "handing-off", "released", "unrecorded", "their-pull-request"],
)
def test_accept_claims_and_writes_nothing_for_a_ticket_that_is_not_ours(desk: PreviewDesk, capsys, case: str) -> None:
    states = {"handing-off": ownership.HANDING_OFF, "released": ownership.RELEASED}
    desk.share(states.get(case, ownership.OWNED), "AUT-99" if case == "unrecorded" else TICKET)
    if case == "elsewhere":
        desk.database(f"UPDATE {ownership.INSTANCE_TABLE} SET instance_id = 'elsewhere'")
    elif case == "other-owner":
        desk.database(f"UPDATE {ownership.INSTANCE_TABLE} SET slug = 'bob'")
    elif case == "their-pull-request":
        desk.pull_body = ownership.marker_line("bob")
    fingerprint = desk.previewed(capsys)
    before = desk.stored()

    assert desk.accept(fingerprint) == 6

    out, err = capsys.readouterr()
    assert out == ""
    assert "not-owned: nothing was created" in err
    assert desk.stored() == before
    assert (desk.creates(), desk.issues, desk.relations, decisions(desk.flow)) == (0, [], [], [])


@pytest.mark.parametrize("state", [ownership.OWNED, ownership.UNCONFIRMED])
def test_accept_splits_a_shared_ticket_that_is_ours(desk: PreviewDesk, capsys, state: ownership.State) -> None:
    desk.share(state)
    desk.pull_body = ownership.marker_line("alice")
    fingerprint = desk.previewed(capsys)

    assert desk.accept(fingerprint) == 0

    stored = desk.receipt(fingerprint)
    assert stored is not None and stored.stopped is None
    assert capsys.readouterr().out == stored.render()
    assert [(c.part_id, c.issue_key, c.status) for c in stored.children] == [
        ("part-1", "AUT-11", "created"), ("part-2", "AUT-12", "created"),
    ]
    assert desk.relations == [["child-11", "child-12"]]


@pytest.mark.parametrize(("lost_at", "children"), [(LINEAR_ISSUE_CREATE_MUTATION, 1), (LINEAR_BLOCKS_QUERY, 2)])
def test_accept_checks_ownership_at_every_write(desk: PreviewDesk, capsys, lost_at: str, children: int) -> None:
    desk.share()
    fingerprint = desk.previewed(capsys)

    def lose(query: str) -> None:
        if query == lost_at:
            desk.database(f"UPDATE {ownership.TABLE} SET state = ?", ownership.HANDING_OFF)

    desk.on_request = lose

    assert desk.accept(fingerprint) == 7

    assert "write-refused" in capsys.readouterr().err
    assert (len(desk.issues), desk.relations) == (children, [])


THIRD = (
    f"{SOURCE_BODY}- Guide [req:o3 proof:docs]\n",
    f"{PLAN}\n### Part 3: Guide\nEstimate: 250\nDepends on: part 2\n- ac-3: Guide [req:o3 proof:docs]\n",
)
WINDOW_REQUESTS = 20  # at poll_seconds 60


def assert_paced(events: list[str]) -> None:
    """No budget window is overspent, and no wait comes between a source recheck and the write it allows."""
    text = "\n".join(
        {LINEAR_SPLIT_ISSUE_QUERY: "recheck", LINEAR_ISSUE_CREATE_MUTATION: "write",
         LINEAR_ISSUE_RELATION_CREATE_MUTATION: "write", "wait": "wait"}.get(event, "read")
        for event in events
    )
    windows = text.split("wait")
    assert len(windows) > 1
    assert max(len(window.split()) for window in windows) <= WINDOW_REQUESTS
    for before in text.split("write")[:-1]:
        assert "wait" not in before.rpartition("recheck")[2]


@pytest.mark.parametrize(
    ("parts", "blockers", "pages"), [(2, 0, 0), (3, 0, 0), (2, 13, 0), (3, 45, 0), (3, 0, 8), (2, 3, 12), (2, 0, 16), (2, 102, 15)],
)
def test_accept_finishes_a_split_larger_than_one_budget_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, parts: int, blockers: int, pages: int,
) -> None:
    desk = PreviewDesk(tmp_path, monkeypatch, "github", *(THIRD if parts == 3 else ()))
    keys = [f"OPS-{number}" for number in range(1, blockers + 1)]
    desk.reply["issue"]["inverseRelations"] = _page(*map(_relation, keys))
    planned = desk.expected("Todo", "unstarted").proposal.blocker_edges
    desk.page_relations(pages)
    fingerprint = desk.previewed(capsys)
    desk.events.clear()

    assert desk.accept(fingerprint) == 0

    assert len(desk.issues) == parts
    assert len(desk.relations) == len(planned) >= parts - 1 + blockers
    assert {f"id-{key}" for key in keys} <= {blocker for blocker, _ in desk.relations}
    if (parts, blockers, pages) == (2, 0, 0):
        assert "wait" not in desk.events
    else:
        assert_paced(desk.events)


@pytest.mark.parametrize("home", ["github", "linear"])
@pytest.mark.parametrize(("blockers", "pages"), [(0, 17), (102, 16)])
def test_a_split_whose_write_cannot_fit_one_budget_window_gets_no_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, home: str, blockers: int, pages: int,
) -> None:
    desk = PreviewDesk(tmp_path, monkeypatch, home)
    desk.reply["issue"]["inverseRelations"] = _page(*(_relation(f"OPS-{n}") for n in range(1, blockers + 1)))
    fingerprint = desk.previewed(capsys)
    desk.page_relations(pages)
    before = desk.stored()

    for flags in ([], ["--child-state", "Todo"]):
        assert desk.run(*flags) == 4
        out = capsys.readouterr().out
        assert "split-exceeds-linear-budget" in out
        assert "Fingerprint" not in out
    assert desk.accept(fingerprint) == 4

    assert "split-exceeds-linear-budget" in capsys.readouterr().out
    assert desk.stored() == before
    assert (desk.creates(), desk.issues, desk.relations, decisions(desk.flow)) == (0, [], [], [])
    assert "wait" not in desk.events
    if home == "linear":
        assert desk.resume(GO.format(state="building"), MAX) == "resumed-build"


@pytest.mark.parametrize("desk", ["github", "linear"], indirect=True)
@pytest.mark.parametrize("pages", [18, 19])
def test_a_source_too_large_to_read_in_one_budget_window_is_refused(desk: PreviewDesk, capsys, pages: int) -> None:
    fingerprint = desk.previewed(capsys)
    desk.page_relations(pages)
    before = desk.stored()

    assert desk.run("--child-state", "Todo", "--json") == 2
    assert capsys.readouterr() == ("", "linear-split preview: Linear poll budget is exhausted\n")
    assert desk.accept(fingerprint) == 2
    assert capsys.readouterr() == ("", "linear-split accept: Linear poll budget is exhausted\n")

    assert desk.stored() == before
    assert (desk.creates(), decisions(desk.flow)) == (0, [])


def test_accept_refuses_a_write_the_grown_source_left_no_budget_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    desk = PreviewDesk(tmp_path, monkeypatch, "github")
    desk.page_relations(13)
    fingerprint = desk.previewed(capsys)
    desk.on_sleep = lambda: desk.page_relations(17)

    assert desk.accept(fingerprint) == 7

    err = capsys.readouterr().err
    assert "write-refused" in err
    assert "write-unconfirmed" not in err
    assert (desk.creates(), desk.issues) == (0, [])
    assert [row[0] for row in decisions(desk.flow)] == [fingerprint]


def test_accept_rechecks_the_plan_after_a_budget_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    desk = PreviewDesk(tmp_path, monkeypatch, "github", *THIRD)
    fingerprint = desk.previewed(capsys)
    written: list[int] = []

    def edit() -> None:
        written.append(len(desk.issues) + len(desk.relations))
        desk.pull_comment["updated_at"] = "2026-12-29T13:00:00Z"

    desk.on_sleep = edit

    assert desk.accept(fingerprint) == 7

    assert "stopped: " in capsys.readouterr().err
    assert written == [len(desk.issues) + len(desk.relations)]


def test_accept_never_waits_out_a_linear_rate_limit(desk: PreviewDesk, capsys) -> None:
    fingerprint = desk.previewed(capsys)

    def limit(query: str) -> None:
        if query == LINEAR_BLOCKS_QUERY:
            desk.status = 429

    desk.on_request = limit

    assert desk.accept(fingerprint) == 7

    assert "blocks-read-failed" in capsys.readouterr().err
    assert desk.events[-1] == LINEAR_BLOCKS_QUERY
    assert (len(desk.issues), desk.relations) == (2, [])


@APPROVALS
@pytest.mark.parametrize("order", ["resume-first", "accept-first"])
def test_normal_resume_is_never_split_consent(
    desk: PreviewDesk, monkeypatch: pytest.MonkeyPatch, capsys, order: str, author: str, body: str,
) -> None:
    fingerprint = desk.previewed(capsys)
    desk.sources.clear()
    if order == "resume-first":
        with monkeypatch.context() as patch:
            for name in ("create_linear_split_children", "claim_linear_split_decision"):
                patch.setattr(ops, name, lambda *args, **kwargs: pytest.fail("a resume tried to split"))
            patch.setattr(plan, "claim_linear_split_decision", ops.claim_linear_split_decision)
            assert desk.resume(body, author) == "resumed-build"
        assert (desk.sources, desk.issues, decisions(desk.flow)) == ([], [], [])
        assert job_count(desk.flow.queue, "build") == 1
        assert desk.accept(fingerprint) == 3
        assert (desk.creates(), decisions(desk.flow)) == (0, [])
    else:
        assert desk.accept(fingerprint) == 0
        before = decisions(desk.flow)
        assert [row[2] for row in before] == ["done"]
        assert desk.resume(body, author) == "ticket-abandoned"
        assert desk.state() == "abandoned"
        assert job_count(desk.flow.queue, "build") == 0
        assert decisions(desk.flow) == before


@APPROVALS
@pytest.mark.parametrize("case", ["no-row", "row"])
def test_normal_resume_is_never_split_consent_ledger(tmp_path: Path, case: str, author: str, body: str) -> None:
    flow = parked(tmp_path)
    with flow.queue.connect() as connection:
        hold = plan.parked_linear_plan(connection, flow.snapshot())
    assert hold == plan.ParkedLinearPlan("500", estimated(760).strip(), 1)
    if case == "row":
        assert claim(flow) == "claimed"
        before = decisions(flow)
        assert flow.say("501", body, author) == SIZE_APPROVAL_STALE
        with flow.queue.connect() as connection:
            assert flow.dispatcher.plan.size_approval_refused(connection, flow.snapshot(), "501")
        assert flow.restart_and_replay("501") == SIZE_APPROVAL_STALE
        assert flow.state()["workflow_state"] == "waiting-max"
        assert job_count(flow.queue, "build") == 0
        assert len(size_wakes(flow)) == 1
        assert decisions(flow) == before
        assert claim(flow) == "partial"
    else:
        assert flow.say("501", body, author) == "resumed-build"
        assert flow.state()["workflow_state"] == "building"
        assert flow.claim("build").request.generation == hold.generation
        with flow.queue.connect() as connection:
            assert plan.parked_linear_plan(connection, flow.snapshot()) is None
        assert claim(flow) == "not-parked"
        assert decisions(flow) == []


def test_github_size_hold_is_not_a_linear_plan(tmp_path: Path) -> None:
    flow = parked(tmp_path, "github")
    with flow.queue.connect() as connection:
        assert plan.parked_linear_plan(connection, flow.snapshot()) is None
    assert claim(flow) == "not-parked"


def test_stopped_plan_is_not_a_live_size_hold(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path, tickets="linear")
    job = flow.claim("plan")
    assert flow.say("500", plan_header("ac=met") + estimated(760), "claude-login") == "waiting-max-size"
    assert flow.queue.stop(job.id, actor=MAX).outcome == "stopped"
    with flow.queue.connect() as connection:
        hold = plan.parked_linear_plan(connection, flow.snapshot())
    assert (hold, claim(flow)) == (None, "not-parked")
    assert decisions(flow) == []


@pytest.mark.parametrize("with_state", [False, True], ids=["queue-only", "no-plan-events"])
@pytest.mark.parametrize("operation", ["read", "claim"])
def test_queue_without_dispatch_state_has_no_hold(tmp_path: Path, with_state: bool, operation: str) -> None:
    ticket = SplitFlow(tmp_path, tickets="linear").snapshot()
    queue = SQLiteJobQueue(tmp_path / "fresh.db", clock=lambda: 1000)
    with queue.connect() as connection:
        if with_state:
            ensure_ticket_state_table(connection)
        if operation == "read":
            assert plan.parked_linear_plan(connection, ticket) is None
        else:
            assert plan.claim_linear_split_decision(
                connection, ticket, plan_comment_id="500", fingerprint=FINGERPRINT,
                decided_by=MAX, decision_id="first", now=1000,
            ) == "not-parked"
        assert not connection.in_transaction
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'linear_split_decisions'").fetchone()


def test_decision_for_another_plan_does_not_block_resume(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    assert claim(flow) == "claimed"
    with flow.queue.connect() as connection:
        connection.execute("UPDATE linear_split_decisions SET plan_comment_id = '499'")
    before = decisions(flow)
    assert flow.say("501", GO.format(state="building"), MAX) == "resumed-build"
    assert decisions(flow) == before


def test_decision_ledger_claims_once_and_refuses_competitors(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    with flow.queue.connect() as connection:
        assert connection.execute(
            "SELECT 1 FROM jobs WHERE action = 'clarify' AND recipient = 'grok' AND state = 'queued'"
        ).fetchone()
    first = flow.now[0]
    assert claim(flow) == "claimed"
    assert decisions(flow) == [(FINGERPRINT, "first", "claimed", first, first)]
    flow.now[0] += 10
    assert claim(flow, decision="retry") == "partial"
    replayed = decisions(flow)
    assert replayed == [(FINGERPRINT, "first", "partial", first, flow.now[0])]
    flow.now[0] += 10
    assert claim(flow, OTHER, decision="rival") == "competing-decision"
    assert decisions(flow) == replayed


def test_failed_claim_rolls_back_and_releases_the_lock(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    with flow.queue.connect() as connection:
        plan._ensure_split_decisions(connection)
        connection.execute(
            """
            CREATE TEMP TRIGGER fail_claim AFTER INSERT ON linear_split_decisions
            BEGIN SELECT RAISE(FAIL, 'write failed'); END
            """
        )
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        with pytest.raises(sqlite3.IntegrityError, match="write failed"):
            plan.claim_linear_split_decision(
                connection, flow.snapshot(), plan_comment_id="500", fingerprint=FINGERPRINT,
                decided_by=MAX, decision_id="failed", now=flow.now[0],
            )
        assert statements[0] == "BEGIN IMMEDIATE"
        assert not connection.in_transaction
        assert claim(flow) == "claimed"


def test_concurrent_claims_have_one_winner(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    start = Barrier(2)

    def compete(fingerprint: str) -> str:
        start.wait(timeout=5)
        return claim(flow, fingerprint)

    candidates = [FINGERPRINT, OTHER]
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(compete, candidates))
    assert sorted(results) == ["claimed", "competing-decision"]
    [winner] = decisions(flow)
    assert winner[0] == candidates[results.index("claimed")]


@pytest.mark.parametrize("state", ["queued", "running"])
def test_active_harness_work_blocks_claim(tmp_path: Path, state: str) -> None:
    flow = parked(tmp_path)
    with flow.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = ? WHERE action = 'plan'", (state,))
    assert claim(flow) == "active-work"
    assert decisions(flow) == []


@pytest.mark.parametrize("state", ["queued", "running"])
@pytest.mark.parametrize(
    "work",
    [
        JobRequest("Owner/Repo", "42", "qa", "qa", "200", 600),
        JobRequest(
            "Owner/Repo", "42", "review", "codex", "200", 600, detail='{"source":"qa-evidence","qa_gate":"report"}',
        ),
    ],
    ids=["qa", "report-review"],
)
def test_qa_and_report_reviews_block_claim_until_done(tmp_path: Path, work: JobRequest, state: str) -> None:
    flow = parked(tmp_path)
    job = flow.queue.enqueue(work, dedupe_key="earlier-ready")
    if state == "running":
        assert flow.queue.claim(work.recipient) is not None
    assert claim(flow) == "active-work"
    assert decisions(flow) == []
    if state == "running":
        flow.queue.finish(job.id, owner=work.recipient, handoff_comment_id="501")
        assert claim(flow) == "claimed"


def test_only_the_newest_parked_size_plan_can_be_claimed(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    assert claim(flow, comment="499") == "not-parked"
    with flow.queue.connect() as connection:
        connection.execute("INSERT INTO plan_events VALUES ('owner/repo', '42', 'newer', 'queued-plan-build')")
    assert claim(flow) == "superseded"
    with flow.queue.connect() as connection:
        connection.execute("UPDATE plan_events SET outcome = 'auto-split' WHERE comment_id = '500'")
    assert claim(flow) == "not-parked"
    assert decisions(flow) == []


def test_claim_requires_a_lowercase_sha256(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    for invalid in ("A" * 64, "g" * 64, "a" * 63, "a" * 65):
        with pytest.raises(ValueError, match="fingerprint"):
            claim(flow, invalid)
    assert decisions(flow) == []


def mark_partial(flow: SplitFlow, fingerprint: str = FINGERPRINT) -> bool:
    with flow.queue.connect() as connection:
        marked = plan.mark_linear_split_partial(
            connection, flow.snapshot(), plan_comment_id="500", fingerprint=fingerprint, now=flow.now[0],
        )
        assert not connection.in_transaction
        return marked


def complete(flow: SplitFlow, fingerprint: str = FINGERPRINT) -> str:
    with flow.queue.connect() as connection:
        outcome = plan.complete_linear_split_decision(
            connection, flow.snapshot(), plan_comment_id="500", fingerprint=fingerprint, now=flow.now[0],
        )
        assert not connection.in_transaction
        return outcome


def completed(flow: SplitFlow) -> plan.CompletedLinearSplit | None:
    with flow.queue.connect() as connection:
        return plan.completed_linear_split_decision(connection, flow.snapshot())


def ledger(flow: SplitFlow) -> dict[str, list[tuple]]:
    with flow.queue.connect() as connection:
        return {
            table: [tuple(row) for row in connection.execute(f"SELECT * FROM {table}")]
            for table in ("ticket_state", "ticket_transitions", "jobs", "job_events")
        } | {"decisions": decisions(flow)}


def test_linear_split_parent_completion_ledger(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    claimed_at = flow.now[0]
    assert claim(flow) == "claimed"
    assert completed(flow) is None

    flow.now[0] += 10
    assert mark_partial(flow)
    assert decisions(flow) == [(FINGERPRINT, "first", "partial", claimed_at, flow.now[0])]
    assert (flow.state()["workflow_state"], flow.state()["paused_question_id"]) == ("waiting-max", "500")
    assert completed(flow) is None

    flow.now[0] += 10
    assert complete(flow) == "done"
    state = flow.state()
    assert state["workflow_state"] == "abandoned"
    assert {column: state[column] for column in PAUSE_CLEARS} == PAUSE_CLEARS
    assert flow.transitions("abandoned") == [("waiting-max", "plan-linear-split")]
    with flow.queue.connect() as connection:
        [wake] = connection.execute(
            """
            SELECT jobs.state, failure_handled, finished_at, event.event FROM jobs
            JOIN job_events AS event ON event.job_id = jobs.id AND event.event = 'abandoned'
            WHERE jobs.action = 'clarify' AND jobs.recipient = 'grok'
            """
        )
    assert tuple(wake) == ("failed", 1, flow.now[0], "abandoned")
    assert job_count(flow.queue, "build") == 0
    assert decisions(flow) == [(FINGERPRINT, "first", "done", claimed_at, flow.now[0])]
    assert completed(flow) == plan.CompletedLinearSplit("500", FINGERPRINT, MAX, "first", claimed_at)

    after = ledger(flow)
    flow.now[0] += 10
    assert complete(flow) == "not-parked"
    assert not mark_partial(flow)
    assert ledger(flow) == after


@pytest.mark.parametrize("case", ["active-work", "superseded", "wrong-fingerprint", "no-claim", "already-done"])
def test_linear_split_parent_completion_ledger_refuses_a_changed_basis(tmp_path: Path, case: str) -> None:
    flow = parked(tmp_path)
    if case != "no-claim":
        assert claim(flow) == "claimed"
    if case == "active-work":
        flow.queue.enqueue(JobRequest("Owner/Repo", "42", "qa", "qa", "200", 600), dedupe_key="late-qa")
    if case == "superseded":
        with flow.queue.connect() as connection:
            connection.execute("INSERT INTO plan_events VALUES ('owner/repo', '42', 'newer', 'queued-plan-build')")
    if case == "already-done":
        with flow.queue.connect() as connection:
            connection.execute("UPDATE linear_split_decisions SET state = 'done'")
    fingerprint = OTHER if case == "wrong-fingerprint" else FINGERPRINT
    before = ledger(flow)
    flow.now[0] += 10
    assert complete(flow, fingerprint) == (case if case in ("active-work", "superseded") else "not-claimed")
    if case in ("wrong-fingerprint", "no-claim", "already-done"):
        assert not mark_partial(flow, fingerprint)
    assert ledger(flow) == before
    assert completed(flow) is None


def test_linear_split_parent_completion_ledger_is_atomic(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    assert claim(flow) == "claimed"
    before = ledger(flow)
    with flow.queue.connect() as connection:
        connection.execute(
            """
            CREATE TEMP TRIGGER fail_event AFTER INSERT ON job_events
            BEGIN SELECT RAISE(FAIL, 'write failed'); END
            """
        )
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        with pytest.raises(sqlite3.IntegrityError, match="write failed"):
            plan.complete_linear_split_decision(
                connection, flow.snapshot(), plan_comment_id="500", fingerprint=FINGERPRINT, now=flow.now[0],
            )
        connection.set_trace_callback(None)
        for table in ("ticket_state", "linear_split_decisions", "jobs"):
            assert any(f"UPDATE {table} SET" in statement for statement in statements)
        assert not connection.in_transaction
    assert ledger(flow) == before
    assert complete(flow) == "done"


def test_linear_split_parent_completion_ledger_on_a_plain_connection(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    assert claim(flow) == "claimed"
    flow.queue.enqueue(
        JobRequest("Owner/Repo", "42", MAIN_FIX_PROOF_UNAVAILABLE, "grok", "200", 600, head="a" * 40),
        dedupe_key="proof",
    )
    with flow.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'done' WHERE action = ?", (MAIN_FIX_PROOF_UNAVAILABLE,))
    with closing(sqlite3.connect(flow.queue.path, isolation_level=None)) as connection:
        assert plan.complete_linear_split_decision(
            connection, flow.snapshot(), plan_comment_id="500", fingerprint=FINGERPRINT, now=flow.now[0],
        ) == "done"
        assert connection.row_factory is None
        replay = plan.completed_linear_split_decision(connection, flow.snapshot())
    assert replay == plan.CompletedLinearSplit("500", FINGERPRINT, MAX, "first", flow.now[0])


def test_linear_split_parent_completion_ledger_reads_nothing_for_other_tickets(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    assert claim(flow) == "claimed"
    assert complete(flow) == "done"
    assert completed(flow) is not None
    flow.factory = replace(flow.factory, tickets="github")
    assert completed(flow) is None
    fresh = SQLiteJobQueue(tmp_path / "fresh.db", clock=lambda: 1000)
    with fresh.connect() as connection:
        ticket = replace(flow.snapshot(), factory=replace(flow.factory, tickets="linear"))
        assert plan.completed_linear_split_decision(connection, ticket) is None
        assert not plan.mark_linear_split_partial(
            connection, ticket, plan_comment_id="500", fingerprint=FINGERPRINT, now=1000,
        )


BRANCH = "Max/eng-101-store-private-linear-split-receipt"
RELATION = "01952a24-1000-7000-8000-008cb026f201"


@pytest.fixture
def receipt():
    return actions.LinearSplitReceipt(
        repo="Example/Factory", parent_ticket_id="ENG-100", plan_comment_id="comment-9",
        fingerprint="ab12" * 16, decision_id="decision-10", actor="linear:owner",
        children=(
            actions.LinearSplitChildReceipt("part-1", "ENG-101", BRANCH, "created"),
            actions.LinearSplitChildReceipt("part-2", "ENG-102", "team/fix", "adopted"),
        ),
        blockers=(
            actions.LinearSplitBlockerReceipt("ENG-101", "ENG-102", "added", (RELATION, "rel-2")),
            actions.LinearSplitBlockerReceipt("ENG-98", "ENG-101", "present"),
            actions.LinearSplitBlockerReceipt("ENG-102", "part-3", "missing"),
        ),
        stopped="part-3 failed token=private",
    )


def test_split_receipt_is_private_and_stable(tmp_path, monkeypatch, receipt):
    root = tmp_path / "receipts"
    store = actions.LinearSplitReceiptStore(root)
    key = receipt.receipt_key
    assert store.read(key) is None
    assert not root.exists()
    opens = []
    real_open = os.open

    def observe(path, flags, mode=0o777, **kwargs):
        if flags & os.O_CREAT:
            opens.append((flags, mode))
        return real_open(path, flags, mode, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", observe)
        path = store.write(receipt)
    [(flags, mode)] = opens
    assert flags & os.O_EXCL and flags & os.O_NOFOLLOW and mode == 0o600
    assert path == root / f"split-{key}.json"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert store.read(key) == receipt
    content = path.read_bytes()
    assert json.loads(content) == receipt.as_dict()
    rendered = receipt.render()
    assert rendered.endswith("\n")
    assert rendered.splitlines() == [
        f"split: Example/Factory ENG-100 plan=comment-9 fingerprint={receipt.fingerprint} "
        "decision=decision-10 actor=linear:owner",
        "stopped: part-3 failed token=[redacted]",
        f"child: part-1 ENG-101 branch={BRANCH} status=created",
        "child: part-2 ENG-102 branch=team/fix status=adopted",
        f"blocker: ENG-101 -> ENG-102 status=added relations={RELATION},rel-2",
        "blocker: ENG-98 -> ENG-101 status=present relations=none",
        "blocker: ENG-102 -> part-3 status=missing relations=none",
    ]

    inode = path.stat().st_ino
    assert store.write(actions.LinearSplitReceipt.from_dict(json.loads(content))) == path
    assert list(root.iterdir()) == [path]
    assert path.stat().st_ino == inode
    assert path.read_bytes() == content
    assert store.read(key) == receipt
    assert store.read(key).render() == rendered


@pytest.mark.parametrize("sensitive", [
    "lin_api_" + "A" * 24, "ghp_" + "B" * 36, "user@example.org", "https://internal.invalid/path",
    "token=hidden", "token%253Dhidden", r"token\u003dhidden", "Authorization%3A%20Bearer%20hidden",
    "prefix_xai-" + "C" * 24, "%78ai-" + "D" * 24, "-----BEGIN%20PRIVATE%20KEY-----hidden",
])
def test_split_receipt_redacts_on_render_only(receipt, sensitive):
    child, safe = receipt.children
    edge = replace(receipt.blockers[0], relation_ids=(sensitive, RELATION))
    private = replace(
        receipt, actor=f"linear:{sensitive}", plan_comment_id=sensitive, decision_id=sensitive,
        children=(replace(child, branch=f"team/{sensitive}"), safe), blockers=(edge,),
        stopped=f"failure {sensitive}",
    )
    rendered = private.render()
    assert sensitive not in rendered and "hidden" not in rendered
    assert "[redacted" in rendered and RELATION in rendered and safe.branch in rendered
    assert private.as_dict()["children"][0]["branch"] == f"team/{sensitive}"


def test_split_receipt_redacts_free_text(receipt):
    armor = "-----BEGIN " + "PRIVATE KEY-----"
    for reason in ("Authorization: Bearer hidden", armor + "hidden", "hidden12" * 6):
        assert "hidden" not in replace(receipt, stopped=reason).render()


def test_split_receipt_updates_atomically(tmp_path, receipt, monkeypatch):
    store = actions.LinearSplitReceiptStore(tmp_path / "store")
    key = receipt.receipt_key
    complete = replace(receipt, stopped=None, blockers=receipt.blockers[:2])
    assert complete.receipt_key == replace(receipt, repo=receipt.repo.lower()).receipt_key == key
    assert replace(receipt, plan_comment_id="other").receipt_key != key
    with store.locked(key):
        path = store.write(receipt)
        files = set(path.parent.iterdir())

        def interrupt(*args, **kwargs):
            assert store.read(key) == receipt
            raise OSError("interrupted")

        with monkeypatch.context() as patch, pytest.raises(actions.ReceiptStoreError):
            patch.setattr(os, "replace", interrupt)
            store.write(complete)
        assert set(path.parent.iterdir()) == files
        assert store.read(key) == receipt
        assert store.write(complete) == path
        assert store.read(key) == complete


def test_split_receipt_under_setgid_parent(tmp_path, receipt):
    tmp_path.chmod(0o2750)
    root = tmp_path / "receipts"
    store = actions.LinearSplitReceiptStore(root)
    path = store.write(receipt)
    assert stat.S_IMODE(root.stat().st_mode) & ~stat.S_ISGID == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert store.read(receipt.receipt_key) == receipt


def test_split_receipt_shares_setgid_operator_directory(tmp_path, receipt):
    root = tmp_path / "receipts"
    binding = actions.ActionBinding(
        receipt.repo, receipt.parent_ticket_id, "pre-pr-linear", None, "waiting-max", "plan-size", "12345", "split",
    )
    operator = actions.PrivateReceiptStore(root)
    pending = actions.OperatorActionReceipt(binding, "max", "req_1234567890abcdef", 1700000000, "pending", None, None)
    operator.write(pending)
    root.chmod(0o2700)
    store = actions.LinearSplitReceiptStore(root)
    with store.locked(receipt.receipt_key):
        store.write(receipt)
        assert store.read(receipt.receipt_key) == receipt
    assert stat.S_IMODE(root.stat().st_mode) == 0o2700
    assert operator.read(binding.binding_key) == pending


@pytest.mark.parametrize("mode", [0o2750, 0o1700])
def test_split_receipt_rejects_other_directory_modes(tmp_path, receipt, mode):
    tmp_path.chmod(mode)
    store = actions.LinearSplitReceiptStore(tmp_path)
    with pytest.raises(actions.ReceiptStoreError):
        store.write(receipt)


def test_split_receipt_refuses_missing_parent(tmp_path, receipt):
    with pytest.raises(actions.ReceiptStoreError):
        actions.LinearSplitReceiptStore(tmp_path / "absent" / "store").write(receipt)


@pytest.mark.parametrize("unsafe", ["root-link", "root-mode", "file-link", "file-mode",
                                    "foreign-root", "foreign-file", "fifo", "directory"])
def test_split_receipt_refuses_unsafe_paths(tmp_path, receipt, monkeypatch, unsafe):
    root = tmp_path / "store"
    store = actions.LinearSplitReceiptStore(root)
    path = store.write(receipt)
    uid = os.geteuid()
    if unsafe == "root-link":
        link = tmp_path / "link"
        link.symlink_to(root)
        store = actions.LinearSplitReceiptStore(link)
    elif unsafe == "root-mode":
        root.chmod(0o750)
    elif unsafe == "file-mode":
        path.chmod(0o644)
    elif unsafe == "file-link":
        target = path.rename(tmp_path / "moved")
        path.symlink_to(target)
    elif unsafe == "fifo":
        path.unlink()
        os.mkfifo(path, 0o600)
    elif unsafe == "directory":
        path.unlink()
        path.mkdir(mode=0o700)
    for operation in (lambda: store.read(receipt.receipt_key), lambda: store.write(receipt)):
        if unsafe.startswith("foreign"):
            owners = iter([uid, uid + 1] if unsafe == "foreign-file" else [uid + 1])
            monkeypatch.setattr(os, "geteuid", lambda: next(owners))
        with pytest.raises(actions.ReceiptStoreError):
            operation()


def test_split_receipt_refuses_unsafe_lock(tmp_path, receipt):
    store = actions.LinearSplitReceiptStore(tmp_path)
    key = receipt.receipt_key
    lock = tmp_path / f".split-{key}.lock"
    with store.locked(key):
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    lock.chmod(0o644)
    with pytest.raises(actions.ReceiptStoreError), store.locked(key):
        pytest.fail("locked a readable file")
    lock.unlink()
    lock.symlink_to(store.write(receipt))
    with pytest.raises(actions.ReceiptStoreError), store.locked(key):
        pytest.fail("followed a symlink")


def test_split_receipt_rejects_invalid_content_and_keys(tmp_path, receipt):
    store = actions.LinearSplitReceiptStore(tmp_path / "store")
    path = store.write(receipt)
    other = replace(receipt, fingerprint="0" * 64)
    for content in (b"{", b"x" * 65537, json.dumps(other.as_dict()).encode(),
                    json.dumps(dict(receipt.as_dict(), receipt_key=other.receipt_key)).encode()):
        path.write_bytes(content)
        with pytest.raises(actions.ReceiptStoreError):
            store.read(receipt.receipt_key)
    with pytest.raises(actions.ReceiptStoreError):
        store.write(replace(receipt, stopped="x" * 65537))
    with pytest.raises(actions.ReceiptStoreError):
        store.read("../other")
    with pytest.raises(actions.ReceiptStoreError), store.locked("../other"):
        pytest.fail("acquired invalid lock")


def test_split_receipt_validates_schema_and_rows(receipt):
    data = receipt.as_dict()
    child, edge = data["children"][0], data["blockers"][0]
    for invalid in (
        dict(data, schema="unknown"), dict(data, extra=None), dict(data, actor="two\nlines"),
        dict(data, stopped=0), dict(data, children=None), dict(data, blockers=[edge, edge]),
        dict(data, children=[child, dict(child, part_id="part-4")]),
        dict(data, children=[child, dict(child, issue_key="ENG-999")]),
        dict(data, children=[dict(child, branch="bad branch")]),
        dict(data, children=[dict(child, status="pending")]),
        dict(data, blockers=[dict(edge, relation_ids=[])]),
        dict(data, blockers=[dict(edge, relation_ids=["id", "id"])]),
        dict(data, blockers=[dict(edge, status="missing")]),
        dict(data, blockers=[dict(edge, relation_ids="id")]),
    ):
        with pytest.raises(ValueError):
            actions.LinearSplitReceipt.from_dict(invalid)


def test_receipt_lists_every_child_and_blocker_privately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    branch_secret = "lin_api_" + "A" * 24
    plan_secret = "ghp_" + "B" * 36
    seeded_plan_id = f"plan-{plan_secret}"
    seeded_branch = f"Max/AUT-11-{branch_secret}"
    happy_dir = tmp_path / "happy"
    happy_dir.mkdir()
    desk = PreviewDesk(happy_dir, monkeypatch, "linear", plan_id=seeded_plan_id)
    desk.reply["issue"]["inverseRelations"] = _page(_relation("OPS-1"))
    desk.branch_override["AUT-11"] = seeded_branch
    fingerprint = desk.previewed(capsys)

    receipt_dir = happy_dir / "private-receipts"
    assert desk.run("--receipt-dir", str(receipt_dir), command="preview") == 2
    assert desk.run("--child-state", "Todo", "--fingerprint", fingerprint, command="accept") == 2
    assert decisions(desk.flow) == []
    capsys.readouterr()

    desk.events.clear()
    assert desk.run(
        "--child-state", "Todo", "--fingerprint", fingerprint, "--receipt-dir", str(receipt_dir), command="accept",
    ) == 0
    out, err = capsys.readouterr()
    assert "stopped:" not in err and branch_secret not in err and plan_secret not in err
    assert stat.S_IMODE(receipt_dir.stat().st_mode) & ~stat.S_ISGID == 0o700
    store = actions.LinearSplitReceiptStore(receipt_dir)
    key = actions.LinearSplitReceipt(
        repo="Owner/Repo", parent_ticket_id=TICKET, plan_comment_id=seeded_plan_id,
        fingerprint=fingerprint, decision_id="lookup", actor="lookup",
    ).receipt_key
    receipt_path = receipt_dir / f"split-{key}.json"
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    stored = store.read(key)
    assert stored is not None
    assert json.loads(receipt_path.read_bytes()) == stored.as_dict()
    assert stored.stopped is None
    assert stored.children == (
        actions.LinearSplitChildReceipt("part-1", "AUT-11", seeded_branch, "created"),
        actions.LinearSplitChildReceipt("part-2", "AUT-12", "Max/AUT-12-part-2", "created"),
    )
    assert stored.blockers == (
        actions.LinearSplitBlockerReceipt("OPS-1", "part-1", "added", ("relation-1",)),
        actions.LinearSplitBlockerReceipt("part-1", "part-2", "added", ("relation-2",)),
        actions.LinearSplitBlockerReceipt("OPS-1", "part-2", "added", ("relation-3",)),
    )
    assert out == stored.render()
    assert branch_secret not in out and plan_secret not in out
    assert "[redacted" in out
    assert [(row[0], row[2]) for row in decisions(desk.flow)] == [(fingerprint, "done")]
    assert desk.state() == "abandoned"

    desk.events.clear()
    assert desk.run(
        "--child-state", "Todo", "--fingerprint", fingerprint, "--receipt-dir", str(receipt_dir), command="accept",
    ) == 0
    replay_out, replay_err = capsys.readouterr()
    assert (replay_out, replay_err, desk.events, desk.mutations()) == (out, "", [], [])

    empty_dir = happy_dir / "other-receipts"
    empty_dir.mkdir(mode=0o700)
    assert desk.run(
        "--child-state", "Todo", "--fingerprint", fingerprint, "--receipt-dir", str(empty_dir), command="accept",
    ) == 2
    assert "receipt-dir:" in capsys.readouterr().err
    assert desk.mutations() == []

    assert desk.run(
        "--child-state", "Todo", "--fingerprint", OTHER, "--receipt-dir", str(receipt_dir), command="accept",
    ) == 6
    assert "competing-decision: nothing was created" in capsys.readouterr().err
    assert desk.mutations() == []

    loose_case = tmp_path / "loose-case"
    loose_case.mkdir()
    loose_desk = PreviewDesk(loose_case, monkeypatch, "github")
    loose_fp = loose_desk.previewed(capsys)
    loose_dir = loose_case / "loose"
    loose_dir.mkdir(mode=0o755)
    loose_dir.chmod(0o755)
    loose_desk.events.clear()
    assert loose_desk.run(
        "--child-state", "Todo", "--fingerprint", loose_fp, "--receipt-dir", str(loose_dir), command="accept",
    ) == 2
    assert "receipt-dir:" in capsys.readouterr().err
    assert (decisions(loose_desk.flow), loose_desk.mutations(), loose_desk.state()) == ([], [], "waiting-max")

    missing_case = tmp_path / "missing-case"
    missing_case.mkdir()
    missing_desk = PreviewDesk(missing_case, monkeypatch, "github")
    missing_fp = missing_desk.previewed(capsys)
    missing_receipts = missing_case / "receipts"

    def drop_after_create(query: str) -> None:
        if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION:
            missing_desk.relations.clear()

    missing_desk.on_after_request = drop_after_create
    assert missing_desk.run(
        "--child-state", "Todo", "--fingerprint", missing_fp, "--receipt-dir", str(missing_receipts), command="accept",
    ) == 7
    missing_out, missing_err = capsys.readouterr()
    missing_desk.on_after_request = lambda query: None
    missing_store = actions.LinearSplitReceiptStore(missing_receipts)
    missing_key = actions.LinearSplitReceipt(
        repo="Owner/Repo", parent_ticket_id=TICKET, plan_comment_id=missing_desk.plan_id,
        fingerprint=missing_fp, decision_id="lookup", actor="lookup",
    ).receipt_key
    missing_receipt = missing_store.read(missing_key)
    assert missing_receipt is not None
    assert missing_receipt.blockers == (actions.LinearSplitBlockerReceipt("part-1", "part-2", "missing"),)
    assert missing_receipt.stopped is not None and "blocker-missing" in missing_receipt.stopped
    assert missing_out == missing_receipt.render()
    assert "blocker-missing" in missing_err
    assert [(row[0], row[2]) for row in decisions(missing_desk.flow)] == [(missing_fp, "partial")]
    assert missing_desk.state() == "waiting-max"

    missing_desk.relations.append(["child-11", "child-12"])
    assert missing_desk.run(
        "--child-state", "Todo", "--fingerprint", missing_fp, "--receipt-dir", str(missing_receipts), command="accept",
    ) == 0
    resumed_out, resumed_err = capsys.readouterr()
    resumed_receipt = missing_store.read(missing_key)
    assert resumed_receipt is not None and resumed_receipt.stopped is None
    assert resumed_receipt.blockers == (actions.LinearSplitBlockerReceipt("part-1", "part-2", "present"),)
    assert [child.status for child in resumed_receipt.children] == ["adopted", "adopted"]
    assert (resumed_out, resumed_err) == (resumed_receipt.render(), "")
    assert [(row[0], row[2]) for row in decisions(missing_desk.flow)] == [(missing_fp, "done")]
    assert missing_desk.state() == "abandoned"

    for drift_kind, new_body, expected_gate in (
        ("fingerprint", SOURCE_BODY.replace("Goal\nG", "Goal\nEdited"), "fingerprint-mismatch"),
        ("coverage", SOURCE_BODY + "- Extra (req: o3) proof: unit\n", "coverage-gap"),
    ):
        drift_case = tmp_path / f"drift-{drift_kind}"
        drift_case.mkdir()
        drift_desk = PreviewDesk(drift_case, monkeypatch, "github")
        drift_fp = drift_desk.previewed(capsys)
        drift_receipts = drift_case / "receipts"

        def edit_after_last_write(query: str, target_body: str = new_body, target_desk: PreviewDesk = drift_desk) -> None:
            if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION:
                target_desk.reply = _changed(target_desk.reply, "issue.description", target_body)

        drift_desk.on_after_request = edit_after_last_write
        assert drift_desk.run(
            "--child-state", "Todo", "--fingerprint", drift_fp, "--receipt-dir", str(drift_receipts), command="accept",
        ) == 7
        drift_out, drift_err = capsys.readouterr()
        drift_store = actions.LinearSplitReceiptStore(drift_receipts)
        drift_key = actions.LinearSplitReceipt(
            repo="Owner/Repo", parent_ticket_id=TICKET, plan_comment_id=drift_desk.plan_id,
            fingerprint=drift_fp, decision_id="lookup", actor="lookup",
        ).receipt_key
        drift_receipt = drift_store.read(drift_key)
        assert drift_receipt is not None
        assert drift_receipt.stopped is not None and expected_gate in drift_receipt.stopped
        assert drift_receipt.blockers == (
            actions.LinearSplitBlockerReceipt("part-1", "part-2", "added", ("relation-1",)),
        )
        assert drift_out == drift_receipt.render()
        assert expected_gate in drift_err
        assert [(row[0], row[2]) for row in decisions(drift_desk.flow)] == [(drift_fp, "partial")]
        assert drift_desk.state() == "waiting-max"

    refused_case = tmp_path / "refused-case"
    refused_case.mkdir()
    refused_desk = PreviewDesk(refused_case, monkeypatch, "github")
    refused_fp = refused_desk.previewed(capsys)
    refused_receipts = refused_case / "receipts"
    enqueued = False

    def enqueue_late_work(query: str) -> None:
        nonlocal enqueued
        if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION and not enqueued:
            enqueued = True
            refused_desk.flow.queue.enqueue(
                JobRequest("Owner/Repo", TICKET, "qa", "qa", "200", 600), dedupe_key="late-qa",
            )

    refused_desk.on_after_request = enqueue_late_work
    assert refused_desk.run(
        "--child-state", "Todo", "--fingerprint", refused_fp, "--receipt-dir", str(refused_receipts), command="accept",
    ) == 7
    refused_out, refused_err = capsys.readouterr()
    refused_store = actions.LinearSplitReceiptStore(refused_receipts)
    refused_key = actions.LinearSplitReceipt(
        repo="Owner/Repo", parent_ticket_id=TICKET, plan_comment_id=refused_desk.plan_id,
        fingerprint=refused_fp, decision_id="lookup", actor="lookup",
    ).receipt_key
    refused_receipt = refused_store.read(refused_key)
    assert refused_receipt is not None
    assert refused_receipt.stopped is not None and "active-work" in refused_receipt.stopped
    assert refused_out == refused_receipt.render()
    assert "active-work" in refused_err
    assert [(row[0], row[2]) for row in decisions(refused_desk.flow)] == [(refused_fp, "partial")]
    assert refused_desk.state() == "waiting-max"


def test_partial_receipt_reports_confirmed_and_observed_blockers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    desk = PreviewDesk(tmp_path, monkeypatch, "linear")
    desk.reply["issue"]["inverseRelations"] = _page(_relation("OPS-1"))
    fp = desk.previewed(capsys)
    relation_calls = 0

    def fail_second_relation(query: str) -> None:
        nonlocal relation_calls
        if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION:
            relation_calls += 1
            desk.status = 500 if relation_calls == 2 else 200
        else:
            desk.status = 200

    desk.on_request = fail_second_relation
    assert desk.accept(fp) == 7
    desk.on_request = lambda query: None
    desk.status = 200
    out, err = capsys.readouterr()
    assert "write-unconfirmed" in err
    stored = desk.receipt(fp)
    assert stored is not None and stored.stopped is not None
    assert out == stored.render()
    assert desk.relations == [["id-OPS-1", "child-11"]]
    assert stored.blockers == (
        actions.LinearSplitBlockerReceipt("OPS-1", "part-1", "added", ("relation-1",)),
        actions.LinearSplitBlockerReceipt("part-1", "part-2", "missing"),
        actions.LinearSplitBlockerReceipt("OPS-1", "part-2", "missing"),
    )

    # Nearby case: on a retry that observes OPS-1 -> part-1 as pre-existing and fails on the second edge,
    # OPS-1 -> part-1 is reported as present while the uncreated edges stay missing.
    retry_calls = 0

    def fail_first_new_relation(query: str) -> None:
        nonlocal retry_calls
        if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION:
            retry_calls += 1
            desk.status = 500 if retry_calls == 1 else 200
        else:
            desk.status = 200

    desk.on_request = fail_first_new_relation
    assert desk.accept(fp) == 7
    desk.on_request = lambda query: None
    desk.status = 200
    capsys.readouterr()
    retried = desk.receipt(fp)
    assert retried is not None and retried.stopped is not None
    assert retried.blockers == (
        actions.LinearSplitBlockerReceipt("OPS-1", "part-1", "present"),
        actions.LinearSplitBlockerReceipt("part-1", "part-2", "missing"),
        actions.LinearSplitBlockerReceipt("OPS-1", "part-2", "missing"),
    )


def test_failed_retry_preserves_confirmed_child_records(desk: PreviewDesk, capsys) -> None:
    fp = desk.previewed(capsys)
    desk.interrupt_second_create(fp, capsys)

    def fail_children_read(query: str) -> None:
        desk.status = 503 if query == LINEAR_SPLIT_CHILDREN_QUERY else 200

    desk.on_request = fail_children_read
    assert desk.accept(fp) == 7
    desk.on_request = lambda query: None
    desk.status = 200
    out, err = capsys.readouterr()
    assert "reconcile-read-failed" in err
    assert desk.mutations() == []
    stored = desk.receipt(fp)
    assert stored is not None and stored.stopped is not None
    assert out == stored.render()
    assert [(c.part_id, c.issue_key, c.status) for c in stored.children] == [("part-1", "AUT-11", "created")]

    # Nearby case: if the child is genuinely gone from Linear and reconciliation completes cleanly
    # before creation stops, the receipt reflects the empty live child list.
    desk.issues.clear()

    def fail_first_create(query: str) -> None:
        desk.status = 500 if query == LINEAR_ISSUE_CREATE_MUTATION else 200

    desk.on_request = fail_first_create
    assert desk.accept(fp) == 7
    desk.on_request = lambda query: None
    desk.status = 200
    capsys.readouterr()
    cleared = desk.receipt(fp)
    assert cleared is not None and cleared.stopped is not None
    assert cleared.children == ()


@pytest.mark.parametrize("complete_at", ["resume-entry", "in-resume-before-tx", "enqueue-entry"])
def test_competing_go_refuses_completed_split_without_enqueue(
    desk: PreviewDesk, capsys, monkeypatch: pytest.MonkeyPatch, complete_at: str,
) -> None:
    fp = desk.previewed(capsys)
    flow = desk.flow
    desk.database("UPDATE handled_comments SET ticket_id = ? WHERE ticket_id = '42'", TICKET)
    desk.database("UPDATE jobs SET ticket_id = ? WHERE ticket_id = '42'", TICKET)
    desk.database(
        "UPDATE jobs SET detail = json_set(detail, '$.size_inputs.ticket_id', ?) WHERE action = 'clarify'", TICKET,
    )
    flow.now[0] += 10
    post(flow, "501", GO.format(state="building"), MAX, flow.now[0])

    orig_resume = flow.dispatcher._resume_paused
    orig_fresh = flow.dispatcher._fresh_issue
    orig_t1 = flow.dispatcher._t1
    completed = False

    def complete_once() -> None:
        nonlocal completed
        if not completed:
            completed = True
            assert desk.accept(fp) == 0

    if complete_at == "resume-entry":
        def resume_after_complete(*args, **kwargs):
            complete_once()
            return orig_resume(*args, **kwargs)

        monkeypatch.setattr(flow.dispatcher, "_resume_paused", resume_after_complete)
    elif complete_at == "in-resume-before-tx":
        def fresh_after_complete(*args, **kwargs):
            complete_once()
            return orig_fresh(*args, **kwargs)

        monkeypatch.setattr(flow.dispatcher, "_fresh_issue", fresh_after_complete)
    else:
        def t1_after_complete(*args, **kwargs):
            complete_once()
            return orig_t1(*args, **kwargs)

        monkeypatch.setattr(flow.dispatcher, "_t1", t1_after_complete)

    ticket = replace(flow.snapshot(), ticket_id=TICKET)
    flow.dispatcher.process(ticket)

    outcome = flow.dispatcher._handled_outcome(ticket, "501")
    with flow.queue.connect() as connection:
        builds = connection.execute("SELECT count(*) FROM jobs WHERE action = 'build'").fetchone()[0]
    assert (outcome, desk.state(), builds) == ("ticket-abandoned", "abandoned", 0)
    assert [(row[0], row[2]) for row in decisions(flow)] == [(fp, "done")]


@pytest.mark.parametrize("revoke_kind", ["actor-removed", "decider-removed", "handing-off", "valid-adoption"])
def test_adoption_only_completion_rechecks_authority_and_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, revoke_kind: str,
) -> None:
    desk = PreviewDesk(tmp_path, monkeypatch, "linear")
    if revoke_kind == "handing-off":
        desk.share()
    else:
        desk.orch.write_text(orch_yml("owner", "other"), encoding="utf-8")
    fp = desk.previewed(capsys)

    block_reads = 0

    def fail_final_blocker_read(query: str) -> None:
        nonlocal block_reads
        if query == LINEAR_BLOCKS_QUERY:
            block_reads += 1
            # Creation reads linear_blocks twice for part-2 (initial + claim), then final verify reads once.
            desk.status = 503 if block_reads >= 3 else 200
        else:
            desk.status = 200

    desk.on_request = fail_final_blocker_read
    assert desk.accept(fp) == 7
    desk.on_request = lambda query: None
    desk.status = 200
    capsys.readouterr()
    assert [(row[0], row[2]) for row in decisions(desk.flow)] == [(fp, "partial")]
    assert desk.state() == "waiting-max"
    assert (len(desk.issues), desk.relations) == (2, [["child-11", "child-12"]])
    desk.events.clear()

    def mutate_during_children_read(query: str) -> None:
        if query != LINEAR_SPLIT_CHILDREN_QUERY:
            return
        if revoke_kind == "actor-removed":
            desk.orch.write_text(orch_yml("owner"), encoding="utf-8")
        elif revoke_kind == "decider-removed":
            desk.orch.write_text(orch_yml("other"), encoding="utf-8")
        elif revoke_kind == "handing-off":
            desk.database(f"UPDATE {ownership.TABLE} SET state = ?", ownership.HANDING_OFF)

    desk.on_request = mutate_during_children_read
    actor = "linear:owner" if revoke_kind == "handing-off" else "linear:other"
    code = desk.accept(fp, actor=actor)
    desk.on_request = lambda query: None
    out, err = capsys.readouterr()
    assert desk.mutations() == []
    if revoke_kind == "valid-adoption":
        assert (code, err) == (0, "")
        assert [(row[0], row[2]) for row in decisions(desk.flow)] == [(fp, "done")]
        assert desk.state() == "abandoned"
    else:
        assert code == 7
        assert ("not-owned" if revoke_kind == "handing-off" else "unauthorized") in err
        assert [(row[0], row[2]) for row in decisions(desk.flow)] == [(fp, "partial")]
        assert desk.state() == "waiting-max"
        stored = desk.receipt(fp)
        assert stored is not None and stored.stopped is not None
        assert out == stored.render()


def test_concurrent_accepts_of_same_decision_preserve_completed_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    desk = PreviewDesk(tmp_path, monkeypatch, "linear")
    fp = desk.previewed(capsys)
    dir1 = tmp_path / "receipts-1"
    dir2 = tmp_path / "receipts-2"
    orig_complete = ops._complete_split
    in_complete = Event()
    release_first = Event()
    first_paused = False

    def pause_first(*args, **kwargs):
        nonlocal first_paused
        if not first_paused:
            first_paused = True
            in_complete.set()
            assert release_first.wait(10)
        return orig_complete(*args, **kwargs)

    monkeypatch.setattr(ops, "_complete_split", pause_first)

    with ThreadPoolExecutor(max_workers=1) as worker:
        first = worker.submit(desk.accept, fp, receipt_dir=dir1)
        assert in_complete.wait(10)
        assert desk.accept(fp, receipt_dir=dir2) == 0
        release_first.set()
        assert first.result() == 0

    capsys.readouterr()
    r1 = desk.receipt(fp, receipt_dir=dir1)
    r2 = desk.receipt(fp, receipt_dir=dir2)
    assert r1 is not None and r1.stopped is None
    assert r2 is not None and r2.stopped is None
    assert [(row[0], row[2]) for row in decisions(desk.flow)] == [(fp, "done")]
    assert desk.state() == "abandoned"

    desk.events.clear()
    assert desk.accept(fp, receipt_dir=dir1) == 0
    replay_out, replay_err = capsys.readouterr()
    assert (replay_out, replay_err, desk.events, desk.mutations()) == (r1.render(), "", [], [])


def _fail_final_blocker_read_once(desk: PreviewDesk, fp: str, capsys) -> actions.LinearSplitReceipt:
    block_reads = 0

    def fail_third(query: str) -> None:
        nonlocal block_reads
        if query == LINEAR_BLOCKS_QUERY:
            block_reads += 1
            desk.status = 503 if block_reads >= 3 else 200
        else:
            desk.status = 200

    desk.on_request = fail_third
    assert desk.accept(fp) == 7
    desk.on_request = lambda query: None
    desk.status = 200
    capsys.readouterr()
    stored = desk.receipt(fp)
    assert stored is not None and stored.stopped is not None
    assert stored.blockers == (actions.LinearSplitBlockerReceipt("part-1", "part-2", "added", ("relation-1",)),)
    return stored


@pytest.mark.parametrize("case", ["part-1-removed", "part-2-replaced", "part-1-replaced", "both-unchanged"])
def test_partial_receipt_reuses_prior_blocker_only_when_both_endpoints_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, case: str,
) -> None:
    desk = PreviewDesk(tmp_path, monkeypatch, "linear")
    fp = desk.previewed(capsys)
    _fail_final_blocker_read_once(desk, fp, capsys)

    if case == "part-1-removed":
        desk.issues[:] = [issue for issue in desk.issues if issue["identifier"] != "AUT-11"]
        desk.relations.clear()

        def fail_create(query: str) -> None:
            desk.status = 500 if query == LINEAR_ISSUE_CREATE_MUTATION else 200

        desk.on_request = fail_create
    elif case == "part-2-replaced":
        for issue in desk.issues:
            if issue["identifier"] == "AUT-12":
                issue["id"] = "child-13"
                issue["identifier"] = "AUT-13"
                issue["gitBranchName"] = "Max/AUT-13-part-2"
        desk.relations.clear()
        desk.on_request = lambda query: setattr(desk, "status", 503 if query == LINEAR_BLOCKS_QUERY else 200)
    elif case == "part-1-replaced":
        for issue in desk.issues:
            if issue["identifier"] == "AUT-11":
                issue["id"] = "child-14"
                issue["identifier"] = "AUT-14"
                issue["gitBranchName"] = "Max/AUT-14-part-1"
        desk.relations.clear()
        desk.on_request = lambda query: setattr(desk, "status", 503 if query == LINEAR_BLOCKS_QUERY else 200)
    else:
        desk.on_request = lambda query: setattr(desk, "status", 503 if query == LINEAR_BLOCKS_QUERY else 200)

    assert desk.accept(fp) == 7
    desk.on_request = lambda query: None
    desk.status = 200
    out, _ = capsys.readouterr()
    stored = desk.receipt(fp)
    assert stored is not None and stored.stopped is not None
    assert out == stored.render()
    if case == "both-unchanged":
        assert "blocks-read-failed" in stored.stopped
        assert [(c.part_id, c.issue_key) for c in stored.children] == [("part-1", "AUT-11"), ("part-2", "AUT-12")]
        assert stored.blockers == (actions.LinearSplitBlockerReceipt("part-1", "part-2", "added", ("relation-1",)),)
    else:
        assert stored.blockers == (actions.LinearSplitBlockerReceipt("part-1", "part-2", "missing"),)
        assert "relation-1" not in out
        assert "status=added" not in out
        if case == "part-1-removed":
            assert "write-unconfirmed" in stored.stopped
            assert [(c.part_id, c.issue_key) for c in stored.children] == [("part-2", "AUT-12")]
        elif case == "part-2-replaced":
            assert "blocks-read-failed" in stored.stopped
            assert [(c.part_id, c.issue_key) for c in stored.children] == [("part-1", "AUT-11"), ("part-2", "AUT-13")]
        else:
            assert "blocks-read-failed" in stored.stopped
            assert [(c.part_id, c.issue_key) for c in stored.children] == [("part-1", "AUT-14"), ("part-2", "AUT-12")]


@pytest.mark.parametrize("case", ["actor-revoked", "decider-revoked", "ownership-lost", "control-retained"])
def test_completion_rechecks_authority_after_acquiring_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, case: str,
) -> None:
    desk = PreviewDesk(tmp_path, monkeypatch, "linear")
    if case == "ownership-lost":
        desk.share()
    elif case == "decider-revoked":
        desk.orch.write_text(orch_yml("owner", "other"), encoding="utf-8")
    fp = desk.previewed(capsys)
    if case == "decider-revoked":
        _fail_final_blocker_read_once(desk, fp, capsys)

    lock_acquired = Event()
    holder_errors: list[BaseException] = []

    def hold_write_lock() -> None:
        conn = sqlite3.connect(desk.db, timeout=10, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            lock_acquired.set()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                stored = desk.receipt(fp)
                if stored is not None and stored.stopped is None:
                    break
                time.sleep(0.01)
            else:
                raise TimeoutError("receipt did not appear before deadline")
            if case == "actor-revoked":
                desk.orch.write_text(orch_yml("other"), encoding="utf-8")
                conn.execute("ROLLBACK")
            elif case == "decider-revoked":
                desk.orch.write_text(orch_yml("other"), encoding="utf-8")
                conn.execute("ROLLBACK")
            elif case == "ownership-lost":
                conn.execute(f"UPDATE {ownership.TABLE} SET state = ?", (ownership.HANDING_OFF,))
                conn.execute("COMMIT")
            else:
                conn.execute("ROLLBACK")
        except BaseException as exc:
            holder_errors.append(exc)
            lock_acquired.set()
        finally:
            conn.close()

    holder: Thread | None = None
    block_reads = 0
    target_block_read = 2 if case == "decider-revoked" else 3

    def trigger_lock(query: str) -> None:
        nonlocal block_reads, holder
        if query == LINEAR_BLOCKS_QUERY:
            block_reads += 1
            if block_reads == target_block_read and holder is None:
                holder = Thread(target=hold_write_lock, daemon=True)
                holder.start()
                assert lock_acquired.wait(10)

    desk.on_request = trigger_lock
    actor = "linear:other" if case == "decider-revoked" else "linear:owner"
    code = desk.accept(fp, actor=actor)
    desk.on_request = lambda query: None
    assert holder is not None
    holder.join(timeout=10)
    assert not holder_errors
    out, err = capsys.readouterr()

    if case == "control-retained":
        assert (code, err) == (0, "")
        assert [(row[0], row[2]) for row in decisions(desk.flow)] == [(fp, "done")]
        assert desk.state() == "abandoned"
    else:
        assert code == 7
        expected_reason = "not-owned" if case == "ownership-lost" else "unauthorized"
        assert expected_reason in err
        assert [(row[0], row[2]) for row in decisions(desk.flow)] == [(fp, "partial")]
        assert desk.state() == "waiting-max"
        stored = desk.receipt(fp)
        assert stored is not None and stored.stopped is not None and expected_reason in stored.stopped
        assert out == stored.render()


def _copy_sqlite(src: Path, dst: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = Path(f"{dst}{suffix}")
        if target.exists():
            target.unlink()
    with closing(sqlite3.connect(src)) as src_conn, closing(sqlite3.connect(dst)) as dst_conn:
        src_conn.backup(dst_conn)


def test_retry_and_replay_ignore_receipt_from_another_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    desk = PreviewDesk(tmp_path, monkeypatch, "linear")
    fp = desk.previewed(capsys)
    backup = tmp_path / "parked-backup.db"
    _copy_sqlite(desk.db, backup)
    dir_a = tmp_path / "receipts-a"
    dir_b = tmp_path / "receipts-b"

    assert desk.accept(fp, receipt_dir=dir_a) == 0
    capsys.readouterr()
    receipt_a = desk.receipt(fp, receipt_dir=dir_a)
    assert receipt_a is not None and receipt_a.stopped is None
    assert [c.status for c in receipt_a.children] == ["created", "created"]

    _copy_sqlite(backup, desk.db)
    assert desk.accept(fp, receipt_dir=dir_b) == 0
    out_b, err_b = capsys.readouterr()
    receipt_b = desk.receipt(fp, receipt_dir=dir_b)
    assert receipt_b is not None and receipt_b.stopped is None
    assert receipt_b.decision_id != receipt_a.decision_id
    assert [c.status for c in receipt_b.children] == ["adopted", "adopted"]
    assert (out_b, err_b) == (receipt_b.render(), "")

    desk.events.clear()
    assert desk.accept(fp, receipt_dir=dir_b) == 0
    assert capsys.readouterr() == (receipt_b.render(), "")
    assert desk.events == []

    # Replaying from A against B's completed database must fail instead of returning A's old decision receipt.
    desk.events.clear()
    assert desk.accept(fp, receipt_dir=dir_a) == 2
    replay_a_out, replay_a_err = capsys.readouterr()
    assert replay_a_out == ""
    assert "receipt-dir:" in replay_a_err
    assert desk.events == []

    # On a fresh restore, a 503 on LINEAR_SPLIT_CHILDREN_QUERY must not copy A's old children or relation.
    _copy_sqlite(backup, desk.db)
    desk.on_request = lambda query: setattr(desk, "status", 503 if query == LINEAR_SPLIT_CHILDREN_QUERY else 200)
    assert desk.accept(fp, receipt_dir=dir_a) == 7
    desk.on_request = lambda query: None
    desk.status = 200
    retry_out, retry_err = capsys.readouterr()
    assert "reconcile-read-failed" in retry_err
    [(stored_fp, new_decision_id, stored_state, _, _)] = decisions(desk.flow)
    assert (stored_fp, stored_state) == (fp, "partial")
    assert new_decision_id not in (receipt_a.decision_id, receipt_b.decision_id)
    stored_a = desk.receipt(fp, receipt_dir=dir_a)
    assert stored_a is not None and stored_a.stopped is not None
    assert stored_a.decision_id == new_decision_id
    assert stored_a.children == ()
    assert stored_a.blockers == (actions.LinearSplitBlockerReceipt("part-1", "part-2", "missing"),)
    assert retry_out == stored_a.render()
    assert "AUT-11" not in retry_out and "relation-1" not in retry_out


class IntakeBoard(FakeLinear):
    def __init__(self, desk: PreviewDesk) -> None:
        super().__init__()
        self.desk = desk
        self.moves: dict[str, tuple[str, str]] = {}
        self.client = LinearIntakeClient(self, {"project-uuid-1": "Owner/Repo"})

    def linear_intake(self, project_ids, state, assignees):
        return self.client.linear_intake(project_ids, state, assignees)

    def _node(self, issue: dict, created_state: str) -> tuple[str, dict]:
        moved_to, actor = self.moves.get(issue["identifier"], (created_state, None))
        history = [] if actor is None else [
            {"createdAt": "2026-12-30T12:00:00Z", "actor": {"id": actor}, "toState": {"name": moved_to}},
        ]
        keys = {child["id"]: child["identifier"] for child in self.desk.issues}
        blockers = [_relation(keys[one]) for one, blocked in self.desk.relations if blocked == issue["id"]]
        return moved_to, {
            **issue, "url": "", "priority": 3, "createdAt": "2026-12-30T11:00:00Z", "creator": {"id": "owner"},
            "labels": _page(), "history": _page(*history), "inverseRelations": _page(*blockers),
        }

    def _linear_request(self, document: dict) -> dict:
        assert document["query"] == LINEAR_INTAKE_QUERY
        names = {state["id"]: state["name"] for state in SCOPE_REPLY["team"]["states"]["nodes"]}
        parent = self.desk.reply["issue"]
        listed = [self._node(parent, parent["state"]["name"])]
        listed += [
            self._node(child, names[sent["stateId"]])
            for child, sent in zip(self.desk.issues, self.desk.created_inputs(), strict=True)
        ]
        wanted = document["variables"]
        return {"data": {"issues": _page(*(
            node for state, node in listed
            if state == wanted["state"] and node["project"]["id"] in wanted["projects"]
        ))}}


def tables_naming(desk: PreviewDesk, *keys: str) -> list[str]:
    with desk.flow.queue.connect() as connection:
        tables = [name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return [
            table for table in tables
            if any(key in str(tuple(row)) for row in connection.execute(f"SELECT * FROM {table}") for key in keys)
        ]


def test_children_wait_for_trusted_native_intake(desk: PreviewDesk, tmp_path: Path, capsys) -> None:
    orch = orch_yml().replace("    linear_project_ids", "    intake: {linear_state: In Progress}\n    linear_project_ids")
    desk.orch.write_text(orch, encoding="utf-8")
    fingerprint = desk.previewed(capsys)

    assert desk.accept(fingerprint, "In Progress") == 4
    assert "child-state-intake" in capsys.readouterr().out
    assert (desk.mutations(), decisions(desk.flow), desk.state()) == ([], [], "waiting-max")

    assert desk.accept(fingerprint) == 0
    assert [sent["stateId"] for sent in desk.created_inputs()] == ["state-1", "state-1"]
    assert tables_naming(desk, "AUT-11", "AUT-12") == []

    board = IntakeBoard(desk)
    github = FakeGitHub()
    config, _ = load_orch_yml(desk.orch)
    feeder = Feeder(
        desk.flow.queue, config, machines(tmp_path), github=github, linear=board,
        factory_for=lambda project: context_for(LINEAR_FACTORY_MD), head=lambda: None, log=lambda line: None,
    )

    def feed() -> list[str]:
        return [ref.ticket_id for ref in feeder.feed_once().fed]

    listed = board.linear_intake(frozenset({"project-uuid-1"}), "In Progress", {})
    assert [(issue.key, issue.applied_by) for issue in listed] == [(TICKET, "owner")]
    assert feed() == []
    board.moves = {"AUT-11": ("In Progress", "stranger"), "AUT-12": ("In Progress", "stranger")}
    assert feed() == []
    assert (github.pulls, board.posted, tables_naming(desk, "AUT-11", "AUT-12")) == ({}, {}, [])

    board.moves = {"AUT-11": ("In Progress", "owner"), "AUT-12": ("In Progress", "owner")}
    assert feed() == ["AUT-11"]
    assert feed() == []
    assert [pull["head"] for pull in github.pulls.values()] == ["Max/AUT-11-part-1"]
    assert list(board.posted) == ["child-11"]
    assert desk.state() == "abandoned"


@pytest.mark.parametrize(
    ("gate", "stop"), [("child", "write-unconfirmed"), ("coverage", "coverage-gap"), ("blocker", "blocker-missing")],
)
def test_parent_completes_only_with_coverage(desk: PreviewDesk, capsys, gate: str, stop: str) -> None:
    fingerprint = desk.previewed(capsys)
    covered = desk.reply

    def abandoned() -> list[tuple]:
        with desk.flow.queue.connect() as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT from_state, source FROM ticket_transitions WHERE ticket_id = ? AND to_state = 'abandoned'",
                (TICKET,),
            )]

    def fail_second_child(query: str) -> None:
        desk.status = 500 if query == LINEAR_ISSUE_CREATE_MUTATION and desk.issues else 200

    def after_last_write(query: str) -> None:
        if query == LINEAR_ISSUE_RELATION_CREATE_MUTATION and gate == "coverage":
            desk.reply = _changed(covered, "issue.description", SOURCE_BODY + "- Extra (req: o3) proof: unit\n")
        elif query == LINEAR_ISSUE_RELATION_CREATE_MUTATION:
            desk.relations.clear()

    if gate == "child":
        desk.on_request = fail_second_child
    else:
        desk.on_after_request = after_last_write
    assert desk.accept(fingerprint) == 7
    desk.on_request = desk.on_after_request = lambda query: None
    out, err = capsys.readouterr()
    stopped = desk.receipt(fingerprint)
    assert stopped is not None and stopped.stopped is not None and stopped.stopped.startswith(stop)
    assert out == stopped.render() and stop in err
    assert [row[2] for row in decisions(desk.flow)] == ["partial"]
    assert (desk.state(), abandoned()) == ("waiting-max", [])

    if gate == "coverage":
        desk.events.clear()
        assert desk.accept(fingerprint) == 4
        assert "coverage-gap" in capsys.readouterr().out
        assert (desk.mutations(), desk.state(), abandoned()) == ([], "waiting-max", [])
        desk.reply = covered

    assert desk.accept(fingerprint) == 0
    finished = desk.receipt(fingerprint)
    assert finished is not None and finished.stopped is None
    assert [(child.part_id, child.issue_key) for child in finished.children] == [("part-1", "AUT-11"), ("part-2", "AUT-12")]
    assert (len(desk.issues), desk.relations) == (2, [["child-11", "child-12"]])
    assert [row[2] for row in decisions(desk.flow)] == ["done"]
    assert (desk.state(), abandoned()) == ("abandoned", [("waiting-max", "plan-linear-split")])


def test_replay_and_refusal_with_fakes(desk: PreviewDesk, capsys) -> None:
    fingerprint = desk.previewed(capsys)
    original = desk.reply
    edited = _changed(original, "issue.description", SOURCE_BODY.replace("Goal\nG", "Goal\nEdited"))

    def refused(code: int, reason: str, named: str = fingerprint, actor: str = "linear:owner") -> None:
        before = desk.stored()
        desk.events.clear()
        assert desk.accept(named, actor=actor) == code
        out, err = capsys.readouterr()
        assert (out, desk.mutations(), desk.stored()) == ("", [], before)
        assert reason in err

    refused(1, "unauthorized", actor="linear:stranger")
    refused(5, "fingerprint-mismatch", OTHER)
    desk.reply = edited
    refused(5, "fingerprint-mismatch")
    desk.reply = original
    assert (decisions(desk.flow), desk.receipt_dir.exists(), desk.state()) == ([], False, "waiting-max")

    desk.events.clear()
    desk.interrupt_second_create(fingerprint, capsys)
    desk.reply = edited
    competing = desk.previewed(capsys)
    assert competing != fingerprint
    refused(6, "competing-decision", competing)
    desk.reply = original
    refused(1, "unauthorized", actor="linear:stranger")

    desk.events.clear()
    assert desk.accept(fingerprint) == 0
    out, err = capsys.readouterr()
    receipt = desk.receipt(fingerprint)
    assert receipt is not None and (out, err) == (receipt.render(), "")
    assert [child.status for child in receipt.children] == ["adopted", "created"]
    assert desk.mutations() == [LINEAR_ISSUE_CREATE_MUTATION, LINEAR_ISSUE_RELATION_CREATE_MUTATION]
    assert [(row[0], row[2]) for row in decisions(desk.flow)] == [(fingerprint, "done")]

    path = desk.receipt_dir / f"split-{receipt.receipt_key}.json"
    saved, database = (path.stat().st_ino, path.read_bytes()), desk.stored()
    desk.events.clear()
    assert desk.accept(fingerprint) == 0
    assert (capsys.readouterr(), desk.events, desk.stored()) == ((out, ""), [], database)
    refused(6, "competing-decision", OTHER)
    refused(1, "unauthorized", actor="linear:stranger")
    assert desk.events == []
    assert (path.stat().st_ino, path.read_bytes()) == saved
    assert (len(desk.issues), desk.state()) == (2, "abandoned")
