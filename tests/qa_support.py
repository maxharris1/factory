"""A one-ticket QA thread driven through poll_once (#763)."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from pathlib import Path

from lib.brief.qa import RECEIPTS
from lib.dispatcher import CIResult, Comment, Dispatcher, TrackedTicket
from lib.factory_md import QaConfig, QaLane, QaRunner
from lib.orch_yml import Approvals
from lib.qa_storage import DownloadLink, StorageError, UploadLink
from lib.queue import SQLiteJobQueue
from tests.test_dispatcher import FakeGrokDelivery, FakeReviewActions, factory

REPO = "maxharris1/factory"
TICKET = "763"
TRUSTED = {"github": {"maxharris1": {"grok-bot", "claude-bot", "codex-bot"}}}
APPROVALS = Approvals(logins=frozenset({"maxharris1"}))
HEAD_A, HEAD_B, HEAD_C = "a" * 40, "b" * 40, "c" * 40
SIGNATURE = "sig-7f3c9e1d"
STORE = "https://store.invalid"

EVIDENCE_CHECK_FACTORY_MD = """---
base_branch: dev
tickets: github
builder:
  harness: claude
reviewer:
  harness: codex
review:
  rounds:
    low: 1
    high: 3
  verify: verify-demo
ship: handoff
skills:
  - verify-demo
qa:
  enabled: true
  gate: block
  runners: [claude-cloud]
  claude_cloud:
    environment: qa-env
  profile: full-stack
  verify: verify-demo
  lane:
    boot: bash scripts/qa/boot-lane.sh
    doctor: [bash scripts/qa/doctor.sh]
    base_url: http://127.0.0.1:8080
---

## Review
The reviewer checks verify-demo.

## QA
Boot with bash scripts/qa/boot-lane.sh and check bash scripts/qa/doctor.sh.
"""


class FakeStorage:
    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects = {} if objects is None else objects
        self.signed: list[tuple[str, str, int]] = []
        self.fetched: list[str] = []
        self.fail: list[Exception] = []
        self.delete_fail: list[Exception] = []
        self.listed: list[str] = []

    def sign_upload(self, key: str, max_bytes: int, expires_s: int) -> UploadLink:
        self.signed.append(("upload", key, expires_s))
        return UploadLink(key, max_bytes, expires_s, url=f"{STORE}/{key}?up={SIGNATURE}",
                          fields={"key": key, "policy": SIGNATURE})

    def sign_download(self, key: str, expires_s: int) -> DownloadLink:
        self.signed.append(("download", key, expires_s))
        return DownloadLink(key, expires_s, url=f"{STORE}/{key}?down={SIGNATURE}")

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        self.fetched.append(key)
        if self.fail:
            raise self.fail.pop(0)
        data = self.objects.get(key)
        if data is None:
            return False
        if len(data) > max_bytes:
            raise StorageError(f"fetch {key}: over {max_bytes} bytes")
        dest.write_bytes(data)
        return True

    def list_keys(self, prefix: str) -> list[str]:
        self.listed.append(prefix)
        return sorted(key for key in self.objects if key.startswith(prefix))

    def delete_prefix(self, prefix: str) -> int:
        if self.delete_fail:
            raise self.delete_fail.pop(0)
        keys = self.list_keys(prefix)
        for key in keys:
            del self.objects[key]
        return len(keys)


def bundle(*members: tuple[tarfile.TarInfo, bytes | None]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info, data in members:
            tar.addfile(info, None if data is None else io.BytesIO(data))
    return buf.getvalue()


def receipts_bundle(
    ids: Sequence[str], *, omit: Collection[str] = (), corrupt: Collection[str] = (), empty: Collection[str] = ()
) -> tuple[bytes, list[dict]]:
    members: list[tuple[tarfile.TarInfo, bytes | None]] = []
    artifacts = []
    for path in (f"{sid}/{name}" for sid in ids for name in RECEIPTS):
        data = b"" if path in empty else f"{path}\n".encode()
        digest = "0" * 64 if path in corrupt else hashlib.sha256(data).hexdigest()
        artifacts.append({"path": path, "sha256": digest, "size": len(data)})
        if path not in omit:
            info = tarfile.TarInfo(path)
            info.size = len(data)
            members.append((info, data))
    return bundle(*members), artifacts


def qa_config(
    *,
    gate: str = "report",
    shootout: bool = False,
    paths: tuple[str, ...] = (),
    full_rerun_lines: int = 400,
) -> QaConfig:
    return QaConfig(
        runners=(QaRunner("claude-cloud", "full-stack"), QaRunner("cursor-cloud", "full-stack")),
        lane=QaLane(boot="make boot", base_url="http://localhost:3000"),
        profile="full-stack",
        gate=gate,
        shootout=shootout,
        paths=paths,
        full_rerun_lines=full_rerun_lines,
    )


def scenarios(*ids: str, pack: str | None = None) -> str:
    steps = f"open the page with pack {pack}." if pack else "open the page."
    lines = [f"- {qa} (ac-1): {steps} Pass: tests/test_x.py" for qa in ids]
    return "\n## Verify, live\n" + "\n".join(lines) + "\n"


def ready(head: str, round_: str = "1/3", *, body: str = "") -> str:
    return (
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder round={round_} head={head}"
        f" risk=high state=review builder=claude -->\n{body}"
    )


def verdict(head: str, verdict_: str, round_: str = "1/3") -> str:
    ac = "met" if verdict_ == "APPROVE" else "unmet"
    return (
        f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round={round_} head={head}"
        f" ac={ac} verdict={verdict_} risk=high -->\n"
    )


def evidence_verdict(
    head: str, round_: str = "1/3", *, verdict_: str = "APPROVE", body: str = ""
) -> str:
    ac = "met" if verdict_ == "APPROVE" else "unmet"
    return (
        f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round={round_} head={head}"
        f" ac={ac} verdict={verdict_} risk=high check=qa-evidence -->\n{body}"
    )


def qa_report(
    head: str, result: str, *, arm: str = "primary", runner: str = "claude-cloud", body: str | None = None,
    cause: str | None = None,
) -> str:
    text = ("Evidence: https://example.test/run/1\n" if result == "PASS" else "") if body is None else body
    return (
        f"<!-- orch:v1 kind=qa from=grok-bot role=qa head={head} result={result}"
        f"{f' cause={cause}' if cause else ''} scope=full runner={runner} arm={arm} -->\n{text}"
    )


class Thread:
    """A PollSource over one ticket whose comments the test appends."""

    def __init__(self, base: TrackedTicket):
        self.base = base
        self.comments: list[Comment] = []
        self.head: str | None = None
        self.merged = False
        self.ci: dict[str, CIResult] = {}
        self.config = type("Config", (), {"poll_seconds": 30})()

    def post(
        self,
        comment_id: str,
        body: str,
        *,
        at: float,
        head: str | None = None,
        author: str = "maxharris1",
        edited_at: float | None = None,
        url: str | None = None,
    ) -> Comment:
        item = Comment(
            id=comment_id,
            author=author,
            body=body,
            created_at=at,
            edited_at=edited_at,
            url=url,
        )
        self.comments.append(item)
        if head is not None:
            self.head = head
        return item

    def snapshot(self) -> TrackedTicket:
        ci = {self.head: self.ci.get(self.head, CIResult("success"))} if self.head else {}
        return replace(self.base, comments=tuple(self.comments), current_head=self.head, ci=ci)

    def github_candidates(self, label_prefix: str, *, exclude=frozenset()):
        return (self.snapshot(),)

    def linear_candidates(self, query, *, exclude, reserve):
        return ()

    def tracked_tickets(self, refs):
        found = []
        for ref in refs:
            if self.merged:
                self.dispatcher.record_terminal(ref.repo, ref.ticket_id, "merged")
                if not ref.allow_merged:
                    continue
            found.append(self.snapshot())
        return tuple(found)


class Harness:
    def __init__(
        self,
        tmp_path: Path,
        qa: QaConfig | None,
        *,
        qa_diff: Callable | None = None,
        qa_targets: Callable | None = None,
        ship: str = "handoff",
        approvals: Approvals = APPROVALS,
        brief: Comment | None = None,
        issue_body: str | None = None,
    ):
        self.now = [1000.0]
        path = tmp_path / "orch.db"
        self.queue = SQLiteJobQueue(path, clock=lambda: self.now[0])
        self.actions = FakeReviewActions()
        kwargs = {} if qa_diff is None else {"qa_diff": qa_diff}
        if qa_targets is not None:
            kwargs["qa_targets"] = qa_targets
        self.dispatcher = Dispatcher(
            path,
            self.queue,
            trusted_logins=TRUSTED,
            review_actions=self.actions,
            grok_delivery=FakeGrokDelivery(),
            approvals=approvals,
            **kwargs,
        )
        base = TrackedTicket(
            repo=REPO,
            ticket_id=TICKET,
            factory=replace(factory(ship=ship), qa=qa),
            comments=(),
            current_head=None,
            ci={},
            risk="high",
            ready_starts_review=True,
            pr_number="812",
            brief_comment=brief,
            issue_body=issue_body,
        )
        self.thread = Thread(base)
        self.thread.dispatcher = self.dispatcher

    def poll(self, cycles: int = 1) -> None:
        for _ in range(cycles):
            self.dispatcher.poll_once(self.thread)
            self.now[0] += 30

    def post(
        self,
        comment_id: str,
        body: str,
        *,
        head: str | None = None,
        author: str = "maxharris1",
        url: str | None = None,
    ) -> Comment:
        return self.thread.post(comment_id, body, at=self.now[0], head=head, author=author, url=url)

    def rows(self, sql: str, *args: object) -> list[tuple]:
        with self.queue.connect() as connection:
            return [tuple(row) for row in connection.execute(sql, args)]

    def qa_jobs(self) -> list[dict]:
        return [
            {"state": state, **json.loads(detail)}
            for state, detail in self.rows(
                "SELECT state, detail FROM jobs WHERE action = 'qa' ORDER BY rowid"
            )
        ]

    def qa_runs(self) -> list[tuple]:
        return self.rows(
            "SELECT head, scope, runner, arm, state, result, reason FROM qa_runs ORDER BY rowid"
        )

    def finish(self, recipient: str, handoff: str | None) -> None:
        job = self.queue.claim(recipient)
        assert job is not None, recipient
        self.queue.finish(job.id, owner=recipient, handoff_comment_id=handoff)


def approve_evidence_check(run: Harness, comment_id: str = "e1") -> None:
    job = run.queue.claim("codex")
    assert job is not None
    detail = json.loads(job.request.detail or "{}")
    assert detail["source"] == "qa-evidence", detail.get("source")
    assert job.request.head is not None
    run.post(comment_id, evidence_verdict(job.request.head, detail["round"]))
    run.queue.finish(job.id, owner="codex", handoff_comment_id=comment_id)
    run.poll()
