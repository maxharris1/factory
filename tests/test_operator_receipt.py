import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from functools import partial

import pytest

from lib import linear_act, max_actions, orch_yml, ownership
from lib.commands import ops
from lib.linear_upload import FakeLinear, LinearError
from lib.orch_yml import Approvals, load_approvals
from lib.settings_apply import AuditEntry, append_audit
from tests.test_dashboard import add_job, add_ticket, make_db
from tests.test_max_actions import body
from tests.test_plan_size import MAX, SLASH_GO, parked
from tests.test_settings_apply import Box, _linear_box

REPO = "owner/repo"
HEAD = "a" * 40


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "orch.db"
    make_db(path)
    with closing(sqlite3.connect(path)) as connection:
        yield connection


def source_row(db, ticket, source, pr):
    db.execute(
        "INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
        (REPO, ticket, source, pr),
    )


@pytest.mark.parametrize("tracker,ticket,source,pr,channel", [
    ("linear", "ENG-7", None, None, "pre-pr-linear"),
    ("linear", "ENG-7", "ENG-7", "42", "pr-backed"),
    ("github", "42", "#7", "42", "pr-backed"),
    ("github", "7", "#7", None, "github-issue"),
])
def test_channel_classifies_pre_pr_linear_pr_backed_and_github_issue(db, tracker, ticket, source, pr, channel):
    add_ticket(db, REPO, ticket, tracker=tracker)
    if source:
        source_row(db, ticket, source, pr)
    context = max_actions.ticket_action_context(db, REPO.upper(), ticket)
    assert context == max_actions.TicketActionContext(
        REPO, ticket, tracker, pr, channel, None, max_actions.ticket_wait(db, REPO, ticket),
    )
    assert db.in_transaction


@pytest.mark.parametrize("tracker,ticket,source,pr", [
    ("unknown", "42", "#7", "42"),
    ("linear", "eng-7", None, None),
    ("linear", "ENG-7", "ENG-7", "bad"),
    ("linear", "ENG-7", "#7", None),
    ("github", "0", None, None),
    ("github", "ENG-7", None, None),
    ("github", "7", "#0", None),
    ("github", "7", "7", "0"),
])
def test_context_fails_closed(db, tracker, ticket, source, pr):
    add_ticket(db, REPO, ticket, tracker=tracker)
    if source:
        source_row(db, ticket, source, pr)
    assert max_actions.ticket_action_context(db, REPO, ticket) is None


def test_untracked_and_foreign_tickets_have_no_context(db):
    source_row(db, "42", "#7", "42")
    assert max_actions.ticket_action_context(db, REPO, "42") is None
    ownership.activate(db, "local", {REPO: "github"}, 0)
    add_ticket(db, REPO, "42")
    assert max_actions.ticket_action_context(db, REPO, "42") is None


@pytest.mark.parametrize("table", ["tracked_tickets", "ticket_state", "ticket_sources"])
def test_missing_tables(db, table):
    add_ticket(db, REPO, "ENG-7", tracker="linear")
    add_ticket(db, REPO, "42")
    source_row(db, "42", "#7", "42")
    db.execute(f"DROP TABLE {table}")
    github = max_actions.ticket_action_context(db, REPO, "42")
    linear = max_actions.ticket_action_context(db, REPO, "ENG-7")
    if table == "ticket_sources":
        assert github is not None
        assert (github.channel, github.pr_number) == ("pr-backed", "42")
        assert linear.channel == "pre-pr-linear"
    else:
        assert github is None
        assert linear is None


def test_wait_still_works_without_tracker_but_context_fails_closed(db):
    add_ticket(db, REPO, "ENG-7", tracker="linear", state="waiting-max")
    db.execute("ALTER TABLE tracked_tickets DROP COLUMN tracker")
    assert max_actions.ticket_wait(db, REPO, "ENG-7").wait.why == "question"
    assert max_actions.ticket_action_context(db, REPO, "ENG-7") is None


def test_context_reads_a_read_only_database(db, tmp_path):
    add_ticket(db, REPO, "ENG-7", tracker="linear")
    add_ticket(db, REPO, "42", state="awaiting-ok")
    db.execute(
        "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
        "VALUES (?, '42', ?, 'alice', 'label', '123', 0)", (REPO, HEAD),
    )
    db.commit()
    path = tmp_path / "orch.db"
    before = hashlib.sha256(path.read_bytes()).digest()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as reader:
        assert max_actions.ticket_action_context(reader, REPO, "ENG-7").channel == "pre-pr-linear"
        github = max_actions.ticket_action_context(reader, REPO, "42")
        assert github is not None
        assert (github.channel, github.pr_number, github.head) == ("pr-backed", "42", HEAD)
        assert reader.total_changes == 0
        assert not reader.in_transaction
    assert hashlib.sha256(path.read_bytes()).digest() == before


@pytest.mark.parametrize("pr", [None, "42"])
def test_plan_size_wait_offers_approve_plan_and_split_through_actions(db, pr):
    add_ticket(db, REPO, "ENG-7", tracker="linear", state="waiting-max", paused_action="plan")
    source_row(db, "ENG-7", "ENG-7", pr)
    db.execute("UPDATE ticket_state SET paused_question_id = '123', paused_head = ?", (HEAD,))
    db.execute(
        "INSERT INTO plan_events (repo, ticket_id, comment_id, outcome) VALUES (?, 'ENG-7', '123', 'waiting-max-size')",
        (REPO,),
    )
    context = max_actions.ticket_action_context(db, REPO, "ENG-7")
    assert context.head is None
    found = context.ticket_wait
    assert found.wait == max_actions.Wait("plan-size", "123")
    assert found.actions == max_actions.applicable(found.wait, hand_off=True)
    assert {"approve-plan", "split"} <= set(found.actions)


@pytest.mark.parametrize("pr,reason,head,expected", [
    ("42", "label", HEAD, HEAD),
    ("42", "visual-qa-review", HEAD, HEAD),
    ("42", "label", HEAD.upper(), None),
    ("42", "label", HEAD[:7], None),
    (None, "label", HEAD, None),
])
def test_head_is_the_asked_head_or_none(db, pr, reason, head, expected):
    add_ticket(db, REPO, "ENG-7", tracker="linear", state="awaiting-ok")
    source_row(db, "ENG-7", "ENG-7", pr)
    db.execute(
        "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
        "VALUES (?, 'ENG-7', ?, 'alice', ?, '123', 0)", (REPO, head, reason),
    )
    assert max_actions.ticket_action_context(db, REPO, "ENG-7").head == expected


def test_parked_qa_uses_paused_head(db):
    add_ticket(db, REPO, "42", state="waiting-max", paused_action="qa")
    source_row(db, "42", "#7", "42")
    db.execute("UPDATE ticket_state SET paused_head = ?", (HEAD,))
    db.executemany(
        "INSERT INTO qa_runs (job_id, run_id, repo, ticket_id, head, round, scope, runner, arm, "
        "state, result, started_at) VALUES (?, ?, ?, '42', ?, 1, 'full', 'claude-cloud', 'primary', ?, 'BLOCKED', 0)",
        [("j1", "q1", REPO, HEAD, "stale"), ("j2", "q2", REPO, HEAD, "reported")],
    )
    context = max_actions.ticket_action_context(db, REPO, "42")
    assert context.ticket_wait.wait.why == "qa-parked"
    assert context.head == HEAD


@pytest.mark.parametrize("actor,approver,approvals,expected", [
    ("alice", None, Approvals(), False),
    ("alice", "", Approvals(), False),
    (None, "alice", Approvals(), False),
    (42, "alice", Approvals(), False),
    ("alice", 42, Approvals(), False),
    ("codex-bot", "codex-bot", Approvals(logins=frozenset({"codex-bot"})), False),
    ("bad login", "bad login", Approvals(), False),
    ("bob", "alice", Approvals(logins=frozenset({"bob"})), False),
    ("alice", "alice", Approvals(logins=frozenset({"bob"})), False),
    ("alice", "alice", Approvals(app_trust=True), False),
    ("Alice", "alice", None, False),
    ("Alice", "alice", Approvals(), True),
    ("Alice", "alice", Approvals(logins=frozenset({"alice"})), True),
])
def test_authority_fails_closed(actor, approver, approvals, expected):
    assert max_actions.is_authorized_actor(actor, approver=approver, approvals=approvals) is expected


@pytest.mark.parametrize("config", [
    None,
    "approver_logins: [bob",
    "approver_logins: [bob]\napprover_gh_config_dir: relative/path",
], ids=["missing", "invalid-yaml", "relative-path"])
def test_failed_approval_load_denies_dashboard_approver(tmp_path, config):
    path = tmp_path / "orch.yml"
    if config is not None:
        path.write_text(config)
    approvals, findings = load_approvals(path)
    assert findings and approvals is None
    assert not max_actions.is_authorized_actor("alice", approver="alice", approvals=approvals)


def test_authority_requires_approvals_argument():
    with pytest.raises(TypeError, match="approvals"):
        max_actions.is_authorized_actor("alice", approver="alice")


@pytest.fixture
def binding():
    return max_actions.ActionBinding(REPO, "42", "pr-backed", HEAD, "awaiting-ok", "awaiting-ok", "123", "ok")


def test_binding_key_is_canonical_sha256(binding):
    canonical = (
        b'["factory-operator-binding/v1","owner/repo","42","pr-backed",'
        b'"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","awaiting-ok","awaiting-ok","123","ok"]'
    )
    assert binding.binding_key == hashlib.sha256(canonical).hexdigest()
    assert replace(binding, project=REPO.upper()).binding_key == binding.binding_key


@pytest.mark.parametrize("field,value", [
    ("project", "owner/other"),
    ("ticket_id", "ENG-7"),
    ("head", "b" * 40),
    ("wait_state", "merge-queue"),
    ("wait_why", "visual-qa-review"),
    ("wait_comment_id", "124"),
    ("action", "close"),
])
def test_binding_key_changes_with_each_bound_field(binding, field, value):
    assert replace(binding, **{field: value}).binding_key != binding.binding_key


def test_binding_key_changes_with_channel(binding):
    close = replace(binding, head=None, action="close")
    assert replace(close, channel="github-issue").binding_key != close.binding_key


@pytest.mark.parametrize("changes", [
    {"project": "owner/repo/extra"},
    {"project": None},
    {"ticket_id": 42},
    {"ticket_id": "0"},
    {"channel": "github-issue", "ticket_id": "ENG-7"},
    {"channel": "github-issue"},
    {"channel": "github-issue", "action": "close"},
    {"channel": "unknown"},
    {"head": HEAD[:7]},
    {"head": HEAD.upper()},
    {"head": None},
    {"head": 42},
    {"wait_state": "unknown"},
    {"wait_why": "unknown", "action": "close"},
    {"wait_comment_id": "some words"},
    {"wait_comment_id": 123},
    {"action": []},
    {"action": "unknown"},
    {"action": "split"},
    {"channel": "pre-pr-linear", "head": None, "action": "close"},
    {"channel": "pre-pr-linear", "ticket_id": "eng-7", "head": None, "action": "close"},
    {"channel": "pre-pr-linear", "ticket_id": "ENG-7", "action": "close"},
    {"channel": "pre-pr-linear", "ticket_id": "ENG-7"},
    {"channel": "pre-pr-linear", "ticket_id": "ENG-7", "head": None, "wait_why": "unsat",
     "action": "change-criterion"},
])
def test_binding_rejects_invalid_fields(binding, changes):
    with pytest.raises(ValueError):
        replace(binding, **changes)


def test_binding_for_uses_context_and_refuses_unoffered_action(db, binding):
    add_ticket(db, REPO, "ENG-7", tracker="linear", state="waiting-max", paused_action="plan")
    db.execute("UPDATE ticket_state SET paused_question_id = '123'")
    db.execute(
        "INSERT INTO plan_events (repo, ticket_id, comment_id, outcome) VALUES (?, 'ENG-7', '123', 'waiting-max-size')",
        (REPO,),
    )
    plan = max_actions.ticket_action_context(db, REPO, "ENG-7")
    assert max_actions.binding_for(plan, "approve-plan") == max_actions.ActionBinding(
        REPO, "ENG-7", "pre-pr-linear", None, "waiting-max", "plan-size", "123", "approve-plan",
    )
    with pytest.raises(ValueError):
        max_actions.binding_for(plan, "ok")

    add_ticket(db, REPO, "42", state="awaiting-ok")
    db.execute(
        "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
        "VALUES (?, '42', ?, 'alice', 'label', '123', 0)", (REPO, HEAD),
    )
    assert max_actions.binding_for(max_actions.ticket_action_context(db, REPO, "42"), "ok") == binding

    source_row(db, "42", "#7", None)
    issue = max_actions.ticket_action_context(db, REPO, "42")
    assert (issue.channel, issue.pr_number, issue.head) == ("github-issue", None, None)
    with pytest.raises(ValueError, match="requires a head"):
        max_actions.binding_for(issue, "ok")
    assert max_actions.binding_for(issue, "close").head is None

    add_ticket(db, REPO, "43", state="waiting-max", paused_action="clarify")
    with pytest.raises(ValueError):
        max_actions.binding_for(max_actions.ticket_action_context(db, REPO, "43"), "hand-off")
    add_ticket(db, REPO, "44", state="building")
    with pytest.raises(ValueError):
        max_actions.binding_for(max_actions.ticket_action_context(db, REPO, "44"), "close")


@pytest.fixture
def receipt(binding):
    return max_actions.OperatorActionReceipt(binding, "alice", "request_12345678", 0, "submitted", "456", 201)


def test_change_criterion_requires_stop_comment(receipt):
    wait = max_actions.ticket_wait_of(
        "waiting-max", False, None, "review", {"parked": "waiting-max-unsat", "question_id": "private"},
    )
    context = max_actions.TicketActionContext(REPO, "42", "github", "42", "pr-backed", None, wait)
    with pytest.raises(ValueError, match="requires a stop comment"):
        max_actions.binding_for(context, "change-criterion")
    assert max_actions.binding_for(context, "another-round").wait_comment_id is None

    binding = replace(
        receipt.binding, head=None, wait_state="waiting-max", wait_why="unsat", action="change-criterion",
    )
    data = replace(receipt, binding=binding).as_dict()
    assert max_actions.OperatorActionReceipt.from_dict(data).binding == binding
    with pytest.raises(ValueError, match="requires a stop comment"):
        max_actions.OperatorActionReceipt.from_dict({**data, "wait_comment_id": None})


def test_receipt_round_trips_with_fixed_keys(receipt):
    data = receipt.as_dict()
    assert data == {
        "schema": "factory-operator-receipt/v1", "binding_key": receipt.binding.binding_key,
        "project": REPO, "ticket_id": "42", "channel": "pr-backed", "head": HEAD,
        "wait_state": "awaiting-ok", "wait_why": "awaiting-ok", "wait_comment_id": "123", "action": "ok",
        "actor": "alice", "request_id": "request_12345678", "created_at": 0, "submission_state": "submitted",
        "comment_id": "456", "http_status": 201,
    }
    assert set(data) == max_actions.RECEIPT_KEYS
    assert max_actions.OperatorActionReceipt.from_dict(data) == receipt
    pending = replace(receipt, submission_state="pending", comment_id=None, http_status=None)
    assert max_actions.OperatorActionReceipt.from_dict(json.loads(json.dumps(pending.as_dict()))) == pending


def test_receipt_refuses_extra_missing_or_tampered_fields(receipt):
    data = receipt.as_dict()
    parse = max_actions.OperatorActionReceipt.from_dict
    with pytest.raises(ValueError, match="invalid head"):
        parse({**data, "channel": "github-issue"})
    for key in data:
        with pytest.raises(ValueError):
            parse({k: v for k, v in data.items() if k != key})
    for key, value in [
        ("body", ""), ("token", ""), ("cookie", ""), ("authorization", ""),
        ("schema", "factory-operator-receipt/v2"), ("binding_key", "0" * 64), ("action", "close"),
        ("actor", "bad login"), ("actor", 123), ("request_id", "short"), ("request_id", None),
        ("created_at", -1), ("created_at", True), ("submission_state", "done"), ("comment_id", "bad"),
        ("http_status", True), ("http_status", 99), ("http_status", 600), ("http_status", 201.0),
    ]:
        with pytest.raises(ValueError):
            parse({**data, key: value})
    with pytest.raises(ValueError):
        parse(list(data))
    with pytest.raises(ValueError):
        replace(receipt, binding=data)


@pytest.mark.parametrize("token", [
    "lin_api_" + "x" * 24,
    "req_lin_api_" + "x" * 24,
    "AKIA" + "A" * 16 + "_1",
], ids=["bare", "prefixed", "suffixed"])
def test_receipt_rejects_recognizable_tokens_in_identifiers(receipt, token):
    with pytest.raises(ValueError):
        replace(receipt.binding, project=f"owner/{token}")
    for key in ("actor", "request_id"):
        with pytest.raises(ValueError):
            max_actions.OperatorActionReceipt.from_dict({**receipt.as_dict(), key: token})


def test_request_id_token_boundaries(receipt):
    token = "ghp_" + "A" * 36
    for request_id in ("req_" + token, token + "_1", "req_" + token + "_1"):
        with pytest.raises(ValueError):
            replace(receipt, request_id=request_id)
    ordinary = replace(receipt, request_id="task-" + "a" * 24)
    assert max_actions.OperatorActionReceipt.from_dict(ordinary.as_dict()) == ordinary


@pytest.fixture
def root(tmp_path):
    return tmp_path / "receipts"


@pytest.fixture
def store(root):
    return max_actions.PrivateReceiptStore(root)


def mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


def plant(root, key, content):
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / f"{key}.json"
    path.write_bytes(content)
    path.chmod(0o600)
    return path


def test_store_round_trips_with_private_modes(store, root, receipt):
    key = receipt.binding.binding_key
    assert store.read(key) is None
    assert not root.exists()

    pending = replace(receipt, submission_state="pending", comment_id=None, http_status=None)
    store.write(pending)
    path = root / f"{key}.json"
    assert (mode(root), mode(path)) == (0o700, 0o600)
    assert store.read(key) == pending
    store.write(receipt)
    assert store.read(key) == receipt
    assert mode(path) == 0o600
    assert os.listdir(root) == [path.name]
    assert json.loads(path.read_bytes()).keys() == max_actions.RECEIPT_KEYS
    assert store.read("0" * 64) is None


def test_store_refuses_a_missing_parent(tmp_path, receipt):
    with pytest.raises(max_actions.ReceiptStoreError):
        max_actions.PrivateReceiptStore(tmp_path / "missing" / "receipts").write(receipt)
    assert os.listdir(tmp_path) == []


def test_store_refuses_symlinked_root_and_receipt(store, root, tmp_path, receipt):
    key = receipt.binding.binding_key
    store.write(receipt)
    link = tmp_path / "link"
    link.symlink_to(root, target_is_directory=True)
    for linked in (link, f"{link}/"):
        with pytest.raises(max_actions.ReceiptStoreError):
            max_actions.PrivateReceiptStore(linked).read(key)
        with pytest.raises(max_actions.ReceiptStoreError):
            max_actions.PrivateReceiptStore(linked).write(receipt)

    path = root / f"{key}.json"
    target = tmp_path / "target.json"
    path.rename(target)
    before = target.read_bytes()
    path.symlink_to(target)
    with pytest.raises(max_actions.ReceiptStoreError):
        store.read(key)
    pending = replace(receipt, submission_state="pending")
    store.write(pending)
    assert not path.is_symlink()
    assert store.read(key) == pending
    assert target.read_bytes() == before


def test_store_refuses_loose_or_foreign_modes(store, root, receipt, monkeypatch):
    key = receipt.binding.binding_key
    store.write(receipt)
    path = root / f"{key}.json"
    for loose in (0o750, 0o701, 0o777):
        root.chmod(loose)
        with pytest.raises(max_actions.ReceiptStoreError):
            store.read(key)
        with pytest.raises(max_actions.ReceiptStoreError):
            store.write(receipt)
        assert mode(root) == loose
    root.chmod(0o700)
    for loose in (0o644, 0o640):
        path.chmod(loose)
        with pytest.raises(max_actions.ReceiptStoreError):
            store.read(key)
        assert mode(path) == loose
    path.chmod(0o600)
    assert store.read(key) == receipt

    owner = os.geteuid()
    with monkeypatch.context() as patch:
        patch.setattr(max_actions.os, "geteuid", lambda: owner + 1)
        with pytest.raises(max_actions.ReceiptStoreError):
            store.read(key)
        with pytest.raises(max_actions.ReceiptStoreError):
            store.write(receipt)
    owners = iter((owner, owner + 1))
    with monkeypatch.context() as patch:
        patch.setattr(max_actions.os, "geteuid", lambda: next(owners))
        with pytest.raises(max_actions.ReceiptStoreError):
            store.read(key)
    assert next(owners, None) is None

    path.unlink()
    path.mkdir(mode=0o700)
    with pytest.raises(max_actions.ReceiptStoreError):
        store.read(key)
    path.rmdir()
    os.mkfifo(path, 0o600)
    with pytest.raises(max_actions.ReceiptStoreError):
        store.read(key)


def test_store_write_is_atomic(store, root, receipt, monkeypatch):
    key = receipt.binding.binding_key
    pending = replace(receipt, submission_state="pending")
    store.write(pending)
    synced = []
    fsync = os.fsync

    def record(fd):
        synced.append(stat.S_ISREG(os.fstat(fd).st_mode))
        fsync(fd)

    def fail(*args, **kwargs):
        assert synced == [True]
        assert store.read(key) == pending
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(max_actions.os, "fsync", record)
        patch.setattr(max_actions.os, "replace", fail)
        with pytest.raises(max_actions.ReceiptStoreError):
            store.write(receipt)
    assert store.read(key) == pending
    assert os.listdir(root) == [f"{key}.json"]


def test_store_rejects_non_key_names(store, tmp_path, receipt):
    key = receipt.binding.binding_key
    for name in ("../x", "/etc/passwd", key.upper(), f"{key}.json", f"{key}\n", key[:63], "", 42, None):
        with pytest.raises(max_actions.ReceiptStoreError):
            store.read(name)
    assert os.listdir(tmp_path) == []


def test_store_refuses_oversize_or_mismatched_content(store, root, receipt):
    key = receipt.binding.binding_key
    data = receipt.as_dict()
    valid = json.dumps(data).encode()
    plant(root, key, valid.ljust(16 * 1024))
    assert store.read(key) == receipt
    for content in (
        valid.ljust(16 * 1024 + 1),
        b"",
        b"\xff",
        b"{private",
        b"[" * 16 * 1024,
        json.dumps({**data, "token": "private"}).encode(),
        json.dumps({**data, "cookie": "private"}).encode(),
        json.dumps({**data, "binding_key": "0" * 64}).encode(),
    ):
        plant(root, key, content)
        with pytest.raises(max_actions.ReceiptStoreError) as refused:
            store.read(key)
        assert "private" not in str(refused.value)

    other = replace(receipt.binding, wait_comment_id="124").binding_key
    plant(root, other, valid)
    with pytest.raises(max_actions.ReceiptStoreError):
        store.read(other)


UUID = "0f8fad5b-d9cb-469f-a165-70867728950e"
SLOTS = (
    "CREATE TABLE IF NOT EXISTS device_slots (job_id TEXT PRIMARY KEY, device TEXT NOT NULL, "
    "harness TEXT NOT NULL, os_user TEXT NOT NULL, placed_at REAL NOT NULL)"
)


def reconcile(binding, store, db, **options):
    options = {"actor": "alice", "approver": "alice", "approvals": Approvals(), **options}
    return max_actions.reconcile_receipt(binding, db=db, store=store, **options)


def unposted(receipt, state, status=None):
    return replace(receipt, submission_state=state, comment_id=None, http_status=status)


def hold(db):
    add_ticket(db, REPO, "42", state="awaiting-ok")
    db.execute(
        "INSERT INTO ship_holds (repo, ticket_id, head, approver, reasons, approve_comment_id, held_at) "
        "VALUES (?, '42', ?, 'alice', 'label', '123', 0)", (REPO, HEAD),
    )
    db.commit()


def handle(db, outcome):
    db.execute("INSERT INTO handled_comments VALUES (?, '42', '456', ?)", (REPO, outcome))
    db.execute("INSERT INTO handled_times VALUES (?, '42', '456', 7.0)", (REPO,))
    db.commit()


def linked_job(db, job_id, key, state="queued", created_at=1.0):
    add_job(db, job_id, repo=REPO, ticket_id="42", state=state, created_at=created_at)
    db.execute("UPDATE jobs SET source_comment_id = '456', dedupe_key = ? WHERE id = ?", (key, job_id))
    db.commit()


def parked_receipt(tmp_path, store, action):
    flow = parked(tmp_path)
    with closing(sqlite3.connect(flow.queue.path)) as connection:
        binding = max_actions.binding_for(max_actions.ticket_action_context(connection, REPO, "42"), action)
    store.write(max_actions.OperatorActionReceipt(binding, MAX, "request_12345678", 0, "submitted", "501", 201))

    def report():
        return reconcile(binding, store, flow.queue.path, actor=MAX, approver=MAX)

    return flow, report


def test_reconcile_replays_approve_plan_through_dispatcher(tmp_path, store):
    flow, report = parked_receipt(tmp_path, store, "approve-plan")
    before = report()
    assert (before.submitted, before.evidence, before.comment_id) == ("submitted", "receipt", "501")
    assert (before.handled, before.job_pickup, before.wait) == ("not_handled", "unknown", "current")
    assert before.decision == "suppress_duplicate"

    assert flow.say("501", SLASH_GO, MAX) == "resumed-build"
    queued = report()
    assert (queued.handled, queued.outcome, queued.handled_at) == ("handled", "resumed-build", flow.now[0])
    assert (queued.job_pickup, queued.job_state, queued.device) == ("queued", "queued", None)
    assert (queued.wait, queued.decision) == ("stale", "suppress_duplicate")

    job = flow.claim("build")
    with flow.queue.connect() as connection:
        connection.execute(SLOTS)
        connection.execute(
            "INSERT INTO device_slots (job_id, device, harness, os_user, placed_at) VALUES (?, 'pc', 'claude', 'u', 0)",
            (job.id,),
        )
    picked = report()
    assert (picked.job_pickup, picked.job_id, picked.job_state, picked.device) == (
        "picked_up", job.id, "running", "pc")
    assert flow.restart_and_replay("501") == "resumed-build"
    assert replace(report(), handled_at=None) == replace(picked, handled_at=None)
    with flow.queue.connect() as connection:
        assert connection.execute("SELECT count(*) FROM jobs WHERE action = 'build'").fetchone()[0] == 1


def test_reconcile_replays_split_as_not_applicable(tmp_path, store):
    flow, report = parked_receipt(tmp_path, store, "split")
    assert flow.say("501", body("split", plan_comment_id="500"), MAX) == "abandoned"
    found = report()
    assert (found.submitted, found.handled, found.outcome) == ("submitted", "handled", "abandoned")
    assert (found.job_pickup, found.job_id) == ("not_applicable", None)
    assert (found.wait, found.decision) == ("stale", "suppress_duplicate")


@pytest.mark.parametrize("state,status,submitted,evidence", [
    ("submitted", 200, "unknown", "http-status-insufficient"),
    ("submitted", 201, "unknown", "http-status-insufficient"),
    ("pending", 201, "unknown", "http-status-insufficient"),
    ("spooled", 202, "spooled", "receipt-spooled"),
])
def test_reconcile_http_status_alone_is_not_submitted(
    db, tmp_path, store, receipt, state, status, submitted, evidence,
):
    hold(db)
    store.write(unposted(receipt, state, status))
    found = reconcile(receipt.binding, store, tmp_path / "orch.db")
    assert (found.submitted, found.evidence, found.comment_id) == (submitted, evidence, None)
    assert (found.handled, found.job_pickup) == ("unknown", "unknown")


@pytest.fixture
def spooled(receipt, store):
    binding = max_actions.ActionBinding(
        REPO, "ENG-7", "pre-pr-linear", None, "waiting-max", "plan-size", "123", "approve-plan",
    )
    found = unposted(replace(receipt, binding=binding), "spooled", 202)
    store.write(found)
    return found


def audit_line(path, receipt, result, new=None, **changes):
    entry = AuditEntry(
        id=receipt.request_id, actor="alice", requested_at=None, applied_at="now", device=None,
        field=receipt.binding.action, previous="waiting-max", new=new, result=result, target="linear-act",
    )
    append_audit(path, replace(entry, **changes))


@pytest.mark.parametrize("result,new,submitted,evidence", [
    ("applied", UUID, "submitted", "audit"),
    ("applied", "not an id", "unknown", "audit-applied-missing-id"),
    ("refused", None, "not_submitted", "audit-refused"),
    ("failed", None, "unknown", "audit-failed"),
])
def test_reconcile_spooled_linear_confirms_from_audit(
    db, tmp_path, store, spooled, result, new, submitted, evidence,
):
    audit = tmp_path / "settings-audit.jsonl"
    options = {"audit_path": audit}
    assert reconcile(spooled.binding, store, tmp_path / "orch.db", **options).evidence == "receipt-spooled"
    for changes in ({"id": "another_request_1"}, {"field": "split"}, {"target": "settings"}):
        audit_line(audit, spooled, "applied", UUID, **changes)
    assert reconcile(spooled.binding, store, tmp_path / "orch.db", **options).evidence == "receipt-spooled"
    audit_line(audit, spooled, result, new)
    with audit.open("ab") as file:
        file.write(b"{broken\n\xff\n[]\n")
    found = reconcile(spooled.binding, store, tmp_path / "orch.db", **options)
    assert (found.submitted, found.evidence) == (submitted, evidence)
    assert found.comment_id == (UUID if submitted == "submitted" else None)


def park_plan_size(db):
    add_ticket(db, REPO, "ENG-7", tracker="linear", state="waiting-max")
    db.execute("UPDATE ticket_state SET paused_question_id = '123' WHERE ticket_id = 'ENG-7'")
    db.execute(
        "INSERT INTO plan_events (repo, ticket_id, comment_id, outcome) VALUES (?, 'ENG-7', '123', 'waiting-max-size')",
        (REPO,),
    )
    db.commit()


@pytest.mark.parametrize("mode,omit,error", [(0o666, (), "untrusted-mode"), (0o644, ("body",), "bad-keys")])
def test_reconcile_reads_a_refusal_made_before_the_request_was_parsed(
    db, tmp_path, store, spooled, mode, omit, error,
):
    park_plan_size(db)
    box = Box(tmp_path)
    request_id = box.linear_act(action="approve-plan", omit=omit)
    (box.spool / f"{request_id}.json").chmod(mode)
    store.write(replace(spooled, request_id=request_id))

    def report():
        return reconcile(spooled.binding, store, tmp_path / "orch.db", audit_path=box.applier.audit_path)

    assert (report().evidence, report().decision) == ("receipt-spooled", "suppress_duplicate")
    (entry,) = box.run()
    assert (entry.result, entry.error, entry.target, entry.field) == ("refused", error, None, None)
    assert box.run() == []
    found = report()
    assert (found.submitted, found.evidence, found.wait, found.decision) == (
        "not_submitted", "audit-refused", "current", "allow_submit")
    db.execute("UPDATE ticket_state SET paused_question_id = '124'")
    db.commit()
    assert report().decision == "refuse_stale_wait"


@pytest.mark.parametrize("changes", [
    {"id": "another_request_1"}, {"device": "pc"}, {"field": "slot_max"}, {"target": "job"}, {"result": "pending"},
])
def test_reconcile_ignores_untargeted_lines_that_are_not_its_refusal(db, tmp_path, store, spooled, changes):
    audit = tmp_path / "settings-audit.jsonl"
    audit_line(audit, spooled, **{"result": "refused", "target": None, "field": None, **changes})
    found = reconcile(spooled.binding, store, tmp_path / "orch.db", audit_path=audit)
    assert (found.evidence, found.decision) == ("receipt-spooled", "suppress_duplicate")


APPLIED, MISSING_ID, FAILED = ("applied", UUID), ("applied", "not an id"), ("failed", None)
REFUSED, UNPARSED = ("refused", None), ("refused", None, {"target": None, "field": None})


@pytest.mark.parametrize("lines,submitted,evidence,decision", [
    ((APPLIED, REFUSED), "submitted", "audit", "suppress_duplicate"),
    ((APPLIED, UNPARSED), "submitted", "audit", "suppress_duplicate"),
    ((APPLIED, FAILED), "submitted", "audit", "suppress_duplicate"),
    ((APPLIED, MISSING_ID), "submitted", "audit", "suppress_duplicate"),
    ((MISSING_ID, REFUSED), "unknown", "audit-applied-missing-id", "suppress_ambiguous"),
    ((MISSING_ID, FAILED), "unknown", "audit-applied-missing-id", "suppress_ambiguous"),
    ((FAILED, REFUSED), "unknown", "audit-failed", "suppress_ambiguous"),
    ((FAILED, UNPARSED), "unknown", "audit-failed", "suppress_ambiguous"),
    ((REFUSED, UNPARSED), "not_submitted", "audit-refused", "allow_submit"),
])
def test_reconcile_audit_keeps_the_strongest_evidence_in_any_order(
    db, tmp_path, store, spooled, lines, submitted, evidence, decision,
):
    park_plan_size(db)
    for name, ordered in (("forward", lines), ("backward", lines[::-1])):
        audit = tmp_path / name
        for result, new, *changes in ordered:
            audit_line(audit, spooled, result, new, **(changes[0] if changes else {}))
        found = reconcile(spooled.binding, store, tmp_path / "orch.db", audit_path=audit)
        assert (found.submitted, found.evidence, found.wait, found.decision) == (
            submitted, evidence, "current", decision)
        assert found.comment_id == (UUID if submitted == "submitted" else None)


def test_reconcile_reads_only_a_bounded_regular_audit_file(db, tmp_path, store, spooled, monkeypatch):
    audit = tmp_path / "settings-audit.jsonl"
    audit_line(audit, spooled, "applied", UUID)
    line = audit.read_bytes()
    monkeypatch.setattr(max_actions, "_MAX_AUDIT_BYTES", len(line) + 10)

    def evidence(path):
        return reconcile(spooled.binding, store, tmp_path / "orch.db", audit_path=path).evidence

    audit.write_bytes(b"x" * 100 + b"\n" + line)
    assert evidence(audit) == "audit"
    audit.write_bytes(line + b"x" * 100 + b"\n")
    assert evidence(audit) == "receipt-spooled"
    link = tmp_path / "link"
    link.symlink_to(audit)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    for path in (link, fifo, tmp_path):
        assert evidence(path) == "audit-unreadable"


def test_reconcile_tracker_lookup_confirms_and_ignores_bad_ids(db, tmp_path, store, receipt):
    lost = unposted(receipt, "timeout_uncertain")
    store.write(lost)
    seen = []

    def lookup(answer):
        def call(found):
            seen.append(found)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return reconcile(receipt.binding, store, tmp_path / "orch.db", tracker_lookup=call)

    found = lookup("456")
    assert (found.submitted, found.comment_id, found.evidence) == ("submitted", "456", "tracker")
    for bad in (None, "not an id", 456):
        found = lookup(bad)
        assert (found.submitted, found.comment_id, found.evidence) == ("unknown", None, "receipt-timeout_uncertain")
    found = lookup(RuntimeError("down"))
    assert (found.submitted, found.evidence) == ("unknown", "tracker-lookup-error")
    assert found.decision == "suppress_ambiguous"
    assert seen == [lost] * 5


@pytest.mark.parametrize("outcome,key", [
    ("resumed-build", "t5:x"),
    ("queued-retry-fix", "retry:x"),
    ("overruled-finding", "t1:x"),
])
def test_reconcile_job_pickup_states_and_latest_event(db, tmp_path, store, receipt, outcome, key):
    store.write(receipt)
    hold(db)
    handle(db, outcome)
    linked_job(db, "wake", "t7:x", created_at=0.0)

    def report():
        db.commit()
        return reconcile(receipt.binding, store, tmp_path / "orch.db")

    missing = report()
    assert (missing.handled, missing.handled_at, missing.job_pickup, missing.job_id) == (
        "handled", 7.0, "unknown", None)
    linked_job(db, "work", key)
    linked_job(db, "later", f"{key}:2", created_at=2.0)
    assert (report().job_pickup, report().job_id) == ("queued", "work")
    db.execute(SLOTS)
    db.execute(
        "INSERT INTO device_slots (job_id, device, harness, os_user, placed_at) VALUES ('work', 'pc', 'claude', 'u', 0)")
    assert (report().job_pickup, report().device) == ("picked_up", "pc")
    db.executemany(
        "INSERT INTO job_events (job_id, repo, ticket_id, action, recipient, event, detail, recorded_at) "
        "VALUES ('work', ?, '42', 'build', 'claude', ?, '', 0)",
        [(REPO, "released-claimed"), (REPO, "dead")],
    )
    for state in ("done", "failed", "cancelled"):
        db.execute("UPDATE jobs SET state = ? WHERE id = 'work'", (state,))
        found = report()
        assert (found.job_pickup, found.job_state, found.job_event) == ("finished", state, "dead")
    db.execute("DROP TABLE jobs")
    assert report().job_pickup == "unknown"


def test_reconcile_never_writes_orch_db(db, tmp_path, store, receipt):
    store.write(receipt)
    hold(db)
    handle(db, "queued-retry-fix")
    linked_job(db, "work", "retry:x")
    path = tmp_path / "orch.db"
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    path.chmod(0o400)
    before = hashlib.sha256(path.read_bytes()).digest()
    found = reconcile(receipt.binding, store, path)
    assert (found.handled, found.job_pickup, found.wait) == ("handled", "queued", "current")
    assert hashlib.sha256(path.read_bytes()).digest() == before


class Untouchable:
    def __getattr__(self, name):
        raise AssertionError(f"read {name}")

    def __fspath__(self):
        raise AssertionError("opened")

    def __call__(self, receipt):
        raise AssertionError("looked up")


@pytest.mark.parametrize("options", [{"actor": "mallory"}, {"approver": None}, {"approvals": None}])
def test_unauthorized_reads_nothing(binding, options):
    trap = Untouchable()
    assert reconcile(binding, trap, trap, audit_path=trap, tracker_lookup=trap, **options) == max_actions.ReceiptReport(
        binding.binding_key, evidence="unauthorized", decision="refuse_unauthorized",
    )


@pytest.mark.parametrize("state,status,current,stale", [
    (None, None, "allow_submit", "refuse_stale_wait"),
    ("refused", 409, "allow_submit", "refuse_stale_wait"),
    ("posted", 201, "suppress_duplicate", "suppress_duplicate"),
    ("spooled", 202, "suppress_duplicate", "suppress_duplicate"),
    ("pending", None, "suppress_ambiguous", "suppress_ambiguous"),
    ("timeout_uncertain", None, "suppress_ambiguous", "suppress_ambiguous"),
    ("failed", 502, "suppress_ambiguous", "suppress_ambiguous"),
    ("submitted", 201, "suppress_ambiguous", "suppress_ambiguous"),
    ("unknown", None, "suppress_ambiguous", "suppress_ambiguous"),
])
def test_reconcile_decision_table(db, tmp_path, store, receipt, state, status, current, stale):
    hold(db)
    if state == "posted":
        store.write(receipt)
    elif state is not None:
        store.write(unposted(receipt, state, status))
    path = tmp_path / "orch.db"
    unreadable = "suppress_duplicate" if current == "suppress_duplicate" else "suppress_ambiguous"

    found = reconcile(receipt.binding, store, path)
    assert (found.wait, found.decision) == ("current", current)
    db.execute("UPDATE ship_holds SET approve_comment_id = '124'")
    db.commit()
    found = reconcile(receipt.binding, store, path)
    assert (found.wait, found.decision) == ("stale", stale)
    db.execute("ALTER TABLE tracked_tickets DROP COLUMN tracker")
    db.commit()
    found = reconcile(receipt.binding, store, path)
    assert (found.wait, found.decision) == ("unknown", unreadable)
    found = reconcile(receipt.binding, store, tmp_path / "missing.db")
    assert (found.handled, found.job_pickup, found.wait, found.decision) == (
        "unknown", "unknown", "unknown", unreadable)
    assert not (tmp_path / "missing.db").exists()


def test_reconcile_decision_refuses_a_changed_plan_event(tmp_path, store):
    flow = parked(tmp_path)
    with flow.queue.connect() as connection:
        binding = max_actions.binding_for(max_actions.ticket_action_context(connection, REPO, "42"), "approve-plan")
    assert reconcile(binding, store, flow.queue.path).decision == "allow_submit"
    with flow.queue.connect() as connection:
        connection.execute("DELETE FROM plan_events")
    assert reconcile(binding, store, flow.queue.path).decision == "refuse_stale_wait"


def test_reconcile_decision_fails_closed_on_a_bad_receipt(db, tmp_path, store, root, receipt):
    hold(db)
    plant(root, receipt.binding.binding_key, b"{private")
    trap = Untouchable()
    assert reconcile(
        receipt.binding, store, tmp_path / "orch.db", audit_path=trap, tracker_lookup=trap,
    ) == max_actions.ReceiptReport(
        receipt.binding.binding_key, evidence="receipt-store-error", decision="suppress_ambiguous",
    )


class Transport:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.sent = []

    def __call__(self, pending):
        self.sent.append(pending)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def submit(binding, store, db, transport, request_id="request_12345678", **options):
    options = {
        "actor": "alice", "approver": "alice", "approvals": Approvals(), "clock": lambda: 9.5, **options,
    }
    return max_actions.submit_guarded_action(
        binding, request_id=request_id, db=db, store=store, transport=transport, **options)


@pytest.mark.parametrize("options", [{"actor": "mallory"}, {"approver": None}, {"approvals": None}])
def test_guarded_unauthorized_touches_nothing(binding, options):
    trap = Untouchable()
    assert submit(
        binding, trap, trap, trap, audit_path=trap, tracker_lookup=trap, **options,
    ) == max_actions.ReceiptReport(binding.binding_key, evidence="unauthorized", decision="refuse_unauthorized")


def test_guarded_sends_once_and_suppresses_repeat_click(db, tmp_path, store, root, binding):
    hold(db)
    path = tmp_path / "orch.db"
    on_disk = []

    def transport(pending):
        on_disk.append((store.read(binding.binding_key), pending))
        return 201, "456"

    first = submit(binding, store, path, transport)
    pending = max_actions.OperatorActionReceipt(binding, "alice", "request_12345678", 9, "pending", None, None)
    assert on_disk == [(pending, pending)]
    assert (first.submitted, first.comment_id, first.decision) == ("submitted", "456", "suppress_duplicate")

    again = submit(binding, store, path, transport, request_id="request_87654321")
    assert (again, len(on_disk)) == (first, 1)
    assert store.read(binding.binding_key) == replace(
        pending, submission_state="submitted", comment_id="456", http_status=201)
    assert {mode(path) for path in root.iterdir()} == {0o600}


def test_guarded_concurrent_clicks_send_once(db, tmp_path, store, binding):
    hold(db)
    path = tmp_path / "orch.db"
    repeat = Transport()
    clicks = []

    def click_again_before_pending_is_written():
        clicks.append(pool.submit(submit, binding, store, path, repeat, request_id="request_87654321"))
        with pytest.raises(TimeoutError):
            clicks[0].result(timeout=0.3)
        return 9.5

    def finish_repeat_click_in_flight(pending):
        clicks.append(clicks[0].result(timeout=30))
        return 201, "456"

    with ThreadPoolExecutor(1) as pool:
        first = submit(binding, store, path, finish_repeat_click_in_flight, clock=click_again_before_pending_is_written)
    assert (clicks[1].evidence, clicks[1].decision) == ("receipt-pending", "suppress_ambiguous")
    assert (first.submitted, repeat.sent) == ("submitted", [])


def test_guarded_timeout_after_commit_suppresses_retry(db, tmp_path, store, binding):
    hold(db)
    path = tmp_path / "orch.db"
    transport = Transport(TimeoutError())
    for request_id in ("request_12345678", "request_87654321"):
        found = submit(binding, store, path, transport, request_id=request_id)
        assert (found.evidence, found.decision) == ("receipt-timeout_uncertain", "suppress_ambiguous")
    found = submit(binding, store, path, transport, tracker_lookup=lambda receipt: "456")
    assert (found.submitted, found.evidence, found.decision) == ("submitted", "tracker", "suppress_duplicate")
    assert len(transport.sent) == 1


@pytest.mark.parametrize("answer,state,status,evidence,decision", [
    ((201, "456"), "submitted", 201, "receipt", "suppress_duplicate"),
    ((200, None), "unknown", 200, "http-status-insufficient", "suppress_ambiguous"),
    ((201, None), "unknown", 201, "http-status-insufficient", "suppress_ambiguous"),
    ((201, "not an id"), "unknown", 201, "http-status-insufficient", "suppress_ambiguous"),
    ((202, None), "unknown", 202, "http-status-insufficient", "suppress_ambiguous"),
    ((302, None), "failed", 302, "receipt-failed", "suppress_ambiguous"),
    ((409, None), "refused", 409, "receipt-refused", "allow_submit"),
    ((502, None), "failed", 502, "receipt-failed", "suppress_ambiguous"),
    (ConnectionError(), "timeout_uncertain", None, "receipt-timeout_uncertain", "suppress_ambiguous"),
    (RuntimeError(), "unknown", None, "receipt-unknown", "suppress_ambiguous"),
    ((999, None), "unknown", None, "receipt-unknown", "suppress_ambiguous"),
    (("x", None), "unknown", None, "receipt-unknown", "suppress_ambiguous"),
    (None, "unknown", None, "receipt-unknown", "suppress_ambiguous"),
])
def test_guarded_maps_transport_results(
    db, tmp_path, store, binding, answer, state, status, evidence, decision,
):
    hold(db)
    found = submit(binding, store, tmp_path / "orch.db", Transport(answer))
    assert (found.evidence, found.decision) == (evidence, decision)
    kept = store.read(binding.binding_key)
    assert (kept.submission_state, kept.http_status) == (state, status)
    assert kept.comment_id == ("456" if state == "submitted" else None)


@pytest.fixture
def linear(spooled, store, root):
    (root / f"{spooled.binding.binding_key}.json").unlink()
    return spooled


def test_guarded_spooled_linear_waits_for_audit(db, tmp_path, store, linear):
    park_plan_size(db)
    path, audit = tmp_path / "orch.db", tmp_path / "settings-audit.jsonl"
    transport = Transport((202, None))
    found = submit(linear.binding, store, path, transport, audit_path=audit)
    assert (found.submitted, found.evidence, found.decision) == ("spooled", "receipt-spooled", "suppress_duplicate")
    audit_line(audit, linear, "applied", UUID)
    found = submit(linear.binding, store, path, transport, audit_path=audit, request_id="request_87654321")
    assert (found.submitted, found.evidence, found.comment_id) == ("submitted", "audit", UUID)
    assert len(transport.sent) == 1


def test_guarded_late_result_keeps_a_newer_attempt(db, tmp_path, store, linear):
    park_plan_size(db)
    path, audit = tmp_path / "orch.db", tmp_path / "settings-audit.jsonl"
    retry = Transport(TimeoutError())

    def refused_then_retried(pending):
        audit_line(audit, linear, "refused")
        submit(linear.binding, store, path, retry, audit_path=audit, request_id="request_87654321")
        return 202, None

    found = submit(linear.binding, store, path, refused_then_retried, audit_path=audit)
    assert len(retry.sent) == 1
    assert store.read(linear.binding.binding_key).request_id == "request_87654321"
    assert (found.evidence, found.decision) == ("receipt-timeout_uncertain", "suppress_ambiguous")


def test_guarded_never_sends_under_an_audited_request_id(db, tmp_path, store, linear):
    park_plan_size(db)
    path, audit = tmp_path / "orch.db", tmp_path / "settings-audit.jsonl"

    def refused(pending):
        audit_line(audit, pending, "refused")
        return 202, None

    assert submit(linear.binding, store, path, refused, audit_path=audit).decision == "allow_submit"
    retry = Transport((409, None), TimeoutError())
    for request_id in ("request_12345678", "request_87654321", "request_12345678"):
        found = submit(linear.binding, store, path, retry, audit_path=audit, request_id=request_id)
    assert (found.evidence, found.decision) == ("request-id-audit-refused", "suppress_ambiguous")
    assert [sent.request_id for sent in retry.sent] == ["request_87654321"]

    for request_id in ("request_fresh_id_1", "request_fresh_id_2"):
        found = submit(linear.binding, store, path, retry, audit_path=audit, request_id=request_id)
        assert (found.evidence, found.decision) == ("receipt-timeout_uncertain", "suppress_ambiguous")
    assert [sent.request_id for sent in retry.sent] == ["request_87654321", "request_fresh_id_1"]


@pytest.mark.parametrize("changes", [{}, {"target": None, "field": None}])
def test_guarded_first_send_rejects_an_id_audited_for_another_request(db, tmp_path, store, linear, changes):
    park_plan_size(db)
    audit = tmp_path / "settings-audit.jsonl"
    audit_line(audit, linear, "refused", **changes)
    transport = Transport()
    found = submit(linear.binding, store, tmp_path / "orch.db", transport, audit_path=audit)
    assert (found.evidence, found.decision) == ("request-id-audit-refused", "suppress_ambiguous")
    assert (store.read(linear.binding.binding_key), transport.sent) == (None, [])


def test_guarded_unreadable_audit_never_sends(db, tmp_path, store, linear):
    park_plan_size(db)
    transport = Transport()
    found = submit(linear.binding, store, tmp_path / "orch.db", transport, audit_path=tmp_path)
    assert (found.evidence, found.decision) == ("request-id-audit-unreadable", "suppress_ambiguous")
    assert transport.sent == []


def test_guarded_missing_event_is_ambiguous(db, tmp_path, store, binding):
    hold(db)
    transport = Transport(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        submit(binding, store, tmp_path / "orch.db", transport)
    found = submit(binding, store, tmp_path / "orch.db", transport)
    assert (found.evidence, found.decision, len(transport.sent)) == ("receipt-pending", "suppress_ambiguous", 1)


class FailingStore(max_actions.PrivateReceiptStore):
    def __init__(self, root, writes):
        super().__init__(root)
        self.writes = writes

    def write(self, receipt):
        if self.writes == 0:
            raise max_actions.ReceiptStoreError("disk full")
        self.writes -= 1
        super().write(receipt)


@pytest.mark.parametrize("writes,evidence,sends", [(0, "receipt-store-error", 0), (1, "receipt-pending", 1)])
def test_guarded_write_failure_is_ambiguous(db, tmp_path, root, binding, writes, evidence, sends):
    hold(db)
    transport = Transport((201, "456"))
    found = submit(binding, FailingStore(root, writes), tmp_path / "orch.db", transport)
    assert (found.evidence, found.decision) == (evidence, "suppress_ambiguous")
    assert len(transport.sent) == sends


def test_guarded_unsafe_lock_never_sends(db, tmp_path, store, root, binding):
    hold(db)
    root.mkdir(mode=0o700)
    lock = root / f".{binding.binding_key}.lock"

    def refused():
        found = submit(binding, store, tmp_path / "orch.db", Transport())
        return (found.evidence, found.decision) == ("receipt-store-error", "suppress_ambiguous")

    lock.symlink_to(tmp_path / "elsewhere")
    assert refused() and not (tmp_path / "elsewhere").exists()
    lock.unlink()
    lock.touch()
    lock.chmod(0o644)
    assert refused()
    lock.unlink()
    root.chmod(0o755)
    assert refused()


def test_guarded_stale_wait_refuses(db, tmp_path, store, binding):
    hold(db)
    db.execute("UPDATE ship_holds SET approve_comment_id = '124'")
    db.commit()
    found = submit(binding, store, tmp_path / "orch.db", Transport())
    assert (found.wait, found.decision) == ("stale", "refuse_stale_wait")
    assert store.read(binding.binding_key) is None


def test_guarded_refused_allows_retry(db, tmp_path, store, binding):
    hold(db)
    path = tmp_path / "orch.db"
    transport = Transport((409, None), (201, "456"))
    assert submit(binding, store, path, transport).decision == "allow_submit"
    found = submit(binding, store, path, transport, request_id="request_87654321")
    assert (found.submitted, found.decision, len(transport.sent)) == ("submitted", "suppress_duplicate", 2)
    assert store.read(binding.binding_key).request_id == "request_87654321"


def test_guarded_never_writes_orch_db(db, tmp_path, store, binding):
    hold(db)
    path = tmp_path / "orch.db"
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    path.chmod(0o400)
    before = hashlib.sha256(path.read_bytes()).digest()
    assert submit(binding, store, path, Transport((201, "456"))).submitted == "submitted"
    assert hashlib.sha256(path.read_bytes()).digest() == before


class UuidLinear(FakeLinear):
    def __init__(self):
        super().__init__(issues={"ENG-7": "issue"})
        self.lookups = []
        self.markers = []
        self.posts = []
        self.timeout = None

    def issue_id(self, identifier):
        self.lookups.append(identifier)
        return super().issue_id(identifier)

    def find_comment(self, issue_id, marker):
        self.markers.append(marker)
        return super().find_comment(issue_id, marker)

    def comment(self, issue_id, body):
        self.posts.append((issue_id, body))
        if self.timeout != "before":
            self.comments.setdefault(issue_id, []).append((UUID, body))
        if self.timeout:
            raise LinearError("commentCreate: TimeoutError")
        return UUID


@pytest.fixture
def plan_request(db):
    park_plan_size(db)
    return linear_act.LinearActRequest(
        "request_12345678", "alice", "2026-01-01T00:00:00Z", REPO, "ENG-7", "approve-plan",
        "waiting-max", "plan-size", "123", body("approve-plan", ticket_id="ENG-7", plan_comment_id="123"),
    )


@pytest.fixture
def client():
    return UuidLinear()


@pytest.fixture
def apply_plan(tmp_path, root, client):
    return partial(
        linear_act.apply, approver="alice", db=tmp_path / "orch.db", clock=lambda: 10, linear=client,
        approvals=Approvals(logins=frozenset({"alice"})), receipt_dir=root,
    )


def test_linear_act_approve_plan_posts_once_on_pre_pr_linear(db, plan_request, apply_plan, client, store):
    entry = apply_plan(plan_request)
    assert (entry.result, entry.error, entry.new) == ("applied", None, UUID)
    marker = f"<!-- dashboard-act {plan_request.id} -->"
    assert client.posts == [("issue", plan_request.body.rstrip("\n") + "\n\n" + marker)]
    binding = max_actions.binding_for(max_actions.ticket_action_context(db, REPO, "ENG-7"), "approve-plan")
    receipt = store.read(binding.binding_key)
    assert (receipt.actor, receipt.request_id, receipt.submission_state, receipt.comment_id) == (
        "alice", plan_request.id, "submitted", UUID)


@pytest.mark.parametrize("source,pr", [("ENG-7", "42"), ("#7", None)])
@pytest.mark.parametrize("guarded", [False, True])
def test_linear_act_refuses_pr_backed_and_non_linear_channels(
    db, tmp_path, plan_request, client, root, source, pr, guarded,
):
    source_row(db, "ENG-7", source, pr)
    db.commit()
    options = dict(receipt_dir=root, approvals=Approvals()) if guarded else {}
    entry = linear_act.apply(
        plan_request, approver="alice", db=tmp_path / "orch.db", clock=lambda: 10, linear=client, **options,
    )
    assert (entry.result, entry.error) == ("refused", "not-pre-pr-linear")
    assert not (client.lookups or client.markers or client.posts or root.exists())


def test_linear_act_without_receipt_dir_is_unchanged(tmp_path, plan_request, client, root):
    entry = linear_act.apply(plan_request, approver="alice", db=tmp_path / "orch.db", clock=lambda: 10, linear=client)
    assert (entry.result, entry.new, len(client.posts)) == ("applied", UUID, 1)
    assert not root.exists()


def test_linear_act_adopts_existing_marker_without_a_receipt(plan_request, apply_plan, client):
    client.comments["issue"] = [(UUID, f"<!-- dashboard-act {plan_request.id} -->")]
    entry = apply_plan(plan_request)
    assert (entry.result, entry.new) == ("applied", UUID)
    assert client.posts == []


def test_linear_act_timeout_after_commit_is_found_and_never_reposted(plan_request, apply_plan, client):
    client.timeout = "after"
    for _ in range(2):
        entry = apply_plan(plan_request)
        assert (entry.result, entry.error, entry.new) == ("applied", None, UUID)
    repeat = apply_plan(replace(plan_request, id="request_87654321"))
    assert (repeat.result, repeat.error, repeat.new) == ("refused", "already-posted", UUID)
    assert client.markers[-1] == f"<!-- dashboard-act {plan_request.id} -->"
    assert len(client.posts) == 1


def test_linear_act_timeout_before_commit_suppresses_ambiguous_retry(plan_request, apply_plan, client):
    client.timeout = "before"
    entry = apply_plan(plan_request)
    assert (entry.result, entry.error) == ("failed", "linear-uncertain")
    repeat = apply_plan(replace(plan_request, id="request_87654321"))
    assert (repeat.result, repeat.error, repeat.new) == ("refused", "receipt-ambiguous", None)
    assert len(client.posts) == 1


def test_linear_act_repeated_clicks_with_new_request_ids_post_once(plan_request, apply_plan, client):
    assert apply_plan(plan_request).result == "applied"
    for request_id in ("request_87654321", "request_00000000"):
        entry = apply_plan(replace(plan_request, id=request_id))
        assert (entry.result, entry.error, entry.new) == ("refused", "already-posted", UUID)
    assert len(client.posts) == 1


def test_linear_act_stale_wait_refuses_without_posting(db, plan_request, apply_plan, client, spooled):
    entry = apply_plan(replace(plan_request, expect_why="question"))
    assert (entry.result, entry.error) == ("refused", "changed")
    db.execute("UPDATE ticket_state SET paused_question_id = '124'")
    db.execute("UPDATE plan_events SET comment_id = '124'")
    db.commit()
    entry = apply_plan(plan_request)
    assert (entry.result, entry.error) == ("refused", "already-answered")
    assert not (client.lookups or client.markers or client.posts)
    current = max_actions.binding_for(max_actions.ticket_action_context(db, REPO, "ENG-7"), "approve-plan")
    assert current.binding_key != spooled.binding.binding_key


def test_linear_act_pr_attached_during_issue_lookup_stops_submission(db, plan_request, apply_plan, client, monkeypatch):
    def attach_pr(ticket):
        source_row(db, ticket, ticket, "42")
        db.commit()
        return "issue"

    monkeypatch.setattr(client, "issue_id", attach_pr)
    entry = apply_plan(plan_request)
    assert (entry.result, entry.error) == ("refused", "changed")
    assert not (client.markers or client.posts)


def test_linear_act_pr_attached_during_marker_lookup_stops_submission(
    db, plan_request, apply_plan, client, monkeypatch,
):
    def attach_pr(issue, marker):
        source_row(db, "ENG-7", "ENG-7", "42")
        db.commit()

    monkeypatch.setattr(client, "find_comment", attach_pr)
    entry = apply_plan(plan_request)
    assert (entry.result, entry.error) == ("refused", "changed")
    assert client.posts == []


@pytest.mark.parametrize("actor,approvals", [
    ("bob", Approvals()), ("alice", None), ("alice", Approvals(logins=frozenset({"bob"}))),
])
def test_linear_act_unauthorized_actor_touches_nothing(
    plan_request, apply_plan, client, root, actor, approvals, monkeypatch,
):
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened orch.db"))
    entry = apply_plan(replace(plan_request, actor=actor), approvals=approvals)
    assert (entry.result, entry.error) == ("refused", "not-approver")
    assert not (client.lookups or client.markers or client.posts or root.exists())


@pytest.mark.parametrize("options", [
    {"receipt_dir": None}, {"db": None}, {"linear": None}, {"linear": None, "linear_configured": True},
])
def test_linear_act_explicit_approvals_take_precedence(plan_request, apply_plan, client, options):
    entry = apply_plan(plan_request, approvals=Approvals(logins=frozenset({"bob"})), **options)
    assert (entry.result, entry.error) == ("refused", "not-approver")
    assert not (client.lookups or client.markers or client.posts)


def test_linear_act_unsafe_receipt_store_never_posts(plan_request, apply_plan, client, root):
    root.mkdir()
    root.chmod(0o755)
    entry = apply_plan(plan_request)
    assert (entry.result, entry.error) == ("refused", "receipt-ambiguous")
    assert client.posts == []


def test_linear_act_invalid_receipt_id_never_posts(plan_request, apply_plan, client, root):
    entry = apply_plan(replace(plan_request, id="short"))
    assert (entry.result, entry.error) == ("refused", "bad-receipt-id")
    assert not (client.lookups or client.posts or root.exists())


def test_linear_act_issue_lookup_failure_leaves_no_receipt(plan_request, apply_plan, client, root):
    client.issues.clear()
    entry = apply_plan(plan_request)
    assert (entry.result, entry.error) == ("failed", "issue: KeyError")
    assert not (client.posts or root.exists())


@pytest.mark.parametrize("request_id", ["request_12345678", "request_87654321"])
def test_linear_act_marker_lookup_failure_allows_retry(plan_request, apply_plan, client, monkeypatch, request_id, root):
    def unavailable(issue, marker):
        raise LinearError("comments: HTTP 502")

    with monkeypatch.context() as patch:
        patch.setattr(client, "find_comment", unavailable)
        entry = apply_plan(plan_request)
    assert (entry.result, entry.error) == ("failed", "comments: HTTP 502")
    assert not (client.posts or root.exists())
    retry = apply_plan(replace(plan_request, id=request_id))
    assert (retry.result, retry.new, len(client.posts)) == ("applied", UUID, 1)


@pytest.mark.parametrize("fault", ["unconfirmed-id", "write", "read", "replay", "confirmed-read"])
def test_linear_act_ambiguous_audit_blocks_resubmission(
    plan_request, apply_plan, client, monkeypatch, tmp_path, store, spooled, fault,
):
    worker = partial(apply_plan, receipt_dir=tmp_path / "worker")

    def unavailable(*args):
        raise max_actions.ReceiptStoreError("unavailable")

    with monkeypatch.context() as patch:
        def send(issue, body):
            client.posts.append((issue, body))
            if fault in ("read", "write"):
                patch.setattr(max_actions.PrivateReceiptStore, fault, unavailable)
            return "invalid" if fault == "unconfirmed-id" else UUID

        def confirm_then_lose_store(issue, marker):
            if client.posts:
                patch.setattr(max_actions.PrivateReceiptStore, "read", unavailable)
                return UUID

        if fault == "replay":
            client.timeout = "before"
            assert worker(plan_request).result == "failed"  # Crash before appending the audit.
        elif fault == "confirmed-read":
            client.timeout = "after"
            patch.setattr(client, "find_comment", confirm_then_lose_store)
        else:
            patch.setattr(client, "comment", send)
        entry = worker(plan_request)
    assert len(client.posts) == 1
    audit = tmp_path / "settings-audit.jsonl"
    append_audit(audit, entry)
    transport = Transport((202, None))
    report = submit(
        spooled.binding, store, tmp_path / "orch.db", transport, request_id="request_87654321", audit_path=audit,
    )
    assert (report.submitted, report.evidence, report.decision, transport.sent) == (
        "unknown", "audit-failed", "suppress_ambiguous", [])
    assert (entry.result, entry.new) == ("failed", None)


def test_linear_act_unconfirmed_comment_id_is_ambiguous(plan_request, apply_plan, client, monkeypatch):
    monkeypatch.setattr(client, "comment", lambda issue, body: "invalid")
    entry = apply_plan(plan_request)
    assert (entry.result, entry.error, entry.new) == ("failed", "receipt-ambiguous", None)


NESTED_KEYS = {
    "binding": {"key", "project", "ticket_id", "channel", "head", "wait_state", "wait_why", "wait_comment_id",
                "action"},
    "submitted": {"state", "comment_id", "evidence"},
    "handled": {"state", "outcome", "handled_at"},
    "job_pickup": {"state", "job_id", "job_state", "device", "job_event"},
}
LINE_PREFIXES = ["receipt", "submitted", "handled", "job pickup", "wait", "retry"]


def orch_config(approver="alice", *, settings=True, extra=""):
    text = f"poll_seconds: 30\nprojects:\n  - repo: {REPO}\n{extra}"
    if settings:
        text += f"dashboard:\n  settings:\n    spool: /srv/spool\n    spool_owner: dash\n    approver: {approver}\n"
    return text


def wait_flags(binding):
    flags = ["--channel", binding.channel, "--wait-state", binding.wait_state, "--wait-why", binding.wait_why]
    if binding.wait_comment_id is not None:
        flags += ["--wait-comment", binding.wait_comment_id]
    if binding.head is not None:
        flags += ["--head", binding.head]
    return flags


@pytest.fixture
def cli_args(tmp_path, root):
    orch = tmp_path / "orch.yml"
    orch.write_text(orch_config(), encoding="utf-8")

    def build(*flags, actor="alice", ticket="42", action="ok", db=tmp_path / "orch.db"):
        return ["--actor", actor, "--repo", REPO, "--ticket", ticket, "--action", action, "--receipt-dir", str(root),
                "--db", str(db), "--orch", str(orch), *flags]

    return build


@pytest.fixture
def cli(cli_args, capsys):
    def run(*flags, **options):
        code = ops.operator_receipt_command(cli_args("--json", *flags, **options))
        out = capsys.readouterr().out
        return code, json.loads(out) if out else None

    return run


def test_operator_receipt_cli_binds_the_wait_acted_on(db, store, receipt, cli):
    hold(db)
    store.write(receipt)
    flags = wait_flags(receipt.binding)
    code, current = cli()
    assert (code, current["binding"]["key"]) == (0, receipt.binding.binding_key)
    assert (current["submitted"]["state"], current["submitted"]["comment_id"]) == ("submitted", "456")
    assert (current["handled"]["state"], current["job_pickup"]["state"]) == ("not_handled", "unknown")
    assert cli(*flags) == (0, current)

    for changed in (replace(receipt.binding, head="b" * 40), replace(receipt.binding, wait_comment_id="124")):
        code, other = cli(*wait_flags(changed))
        assert (code, other["binding"]["key"]) == (0, changed.binding_key)
        assert (other["submitted"]["state"], other["submitted"]["evidence"]) == ("unknown", "no-receipt")
        assert (other["wait"], other["retry"]) == ("stale", "refuse_stale_wait")

    db.execute("DELETE FROM ship_holds")
    db.execute("UPDATE ticket_state SET workflow_state = 'building'")
    db.commit()
    assert cli() == (3, None)
    code, after = cli(*flags)
    assert (code, after["submitted"], after["wait"]) == (0, current["submitted"], "stale")


@pytest.mark.parametrize("flags", [
    ["--head", HEAD],
    ["--wait-comment", "123"],
    ["--channel", "pr-backed", "--wait-state", "awaiting-ok"],
    ["--channel", "pr-backed", "--wait-state", "awaiting-ok", "--wait-why", "awaiting-ok", "--head", "abc"],
    ["--channel", "pr-backed", "--wait-state", "nowhere", "--wait-why", "awaiting-ok", "--head", HEAD],
    ["--channel", "pr-backed", "--wait-state", "awaiting-ok", "--wait-why", "capped", "--head", HEAD],
    ["--channel", "email"],
    ["--unknown"],
])
def test_operator_receipt_cli_refuses_a_partial_or_invalid_wait(db, cli, flags):
    hold(db)
    assert cli(*flags) == (2, None)


def test_operator_receipt_cli_missing_database(tmp_path, store, receipt, cli):
    store.write(receipt)
    missing = tmp_path / "missing.db"
    assert cli(db=missing) == (3, None)
    code, found = cli(*wait_flags(receipt.binding), db=missing)
    assert (code, found["submitted"]["state"]) == (0, "submitted")
    assert (found["handled"]["state"], found["job_pickup"]["state"], found["wait"]) == ("unknown",) * 3
    assert not missing.exists()


def test_operator_receipt_cli_usage_exit_codes(capsys):
    assert ops.operator_receipt_command([]) == 2
    assert ops.operator_receipt_command(["--help"]) == 0
    assert "--wait-why" in capsys.readouterr().out


def test_operator_receipt_cli_reports_states_through_dispatcher(tmp_path, store, cli):
    flow, _ = parked_receipt(tmp_path, store, "approve-plan")
    (tmp_path / "orch.yml").write_text(orch_config(MAX), encoding="utf-8")
    run = partial(cli, actor=MAX, action="approve-plan", db=flow.queue.path)
    code, before = run()
    assert (code, before["wait"], before["retry"]) == (0, "current", "suppress_duplicate")
    assert [before[key]["state"] for key in ("submitted", "handled", "job_pickup")] == [
        "submitted", "not_handled", "unknown"]
    bound = {key: value for key, value in before["binding"].items() if key != "key"}
    flags = wait_flags(max_actions.ActionBinding(**bound))

    assert flow.say("501", SLASH_GO, MAX) == "resumed-build"
    assert run() == (3, None)
    _, queued = run(*flags)
    assert (queued["handled"]["state"], queued["handled"]["outcome"]) == ("handled", "resumed-build")
    assert (queued["job_pickup"]["state"], queued["job_pickup"]["device"]) == ("queued", None)

    job = flow.claim("build")
    with flow.queue.connect() as connection:
        connection.execute(SLOTS)
        connection.execute(
            "INSERT INTO device_slots (job_id, device, harness, os_user, placed_at) VALUES (?, 'pc', 'claude', 'u', 0)",
            (job.id,),
        )
    _, picked = run(*flags)
    assert (picked["job_pickup"]["state"], picked["job_pickup"]["job_id"], picked["job_pickup"]["device"]) == (
        "picked_up", job.id, "pc")
    assert picked["submitted"] == before["submitted"]


def test_operator_receipt_cli_reports_split_without_a_job(tmp_path, store, cli):
    flow, _ = parked_receipt(tmp_path, store, "split")
    (tmp_path / "orch.yml").write_text(orch_config(MAX), encoding="utf-8")
    with closing(sqlite3.connect(flow.queue.path)) as connection:
        bound = max_actions.binding_for(max_actions.ticket_action_context(connection, REPO, "42"), "split")
    assert flow.say("501", body("split", plan_comment_id="500"), MAX) == "abandoned"
    code, found = cli(*wait_flags(bound), actor=MAX, action="split", db=flow.queue.path)
    assert (code, found["handled"]["outcome"], found["job_pickup"]["state"]) == (0, "abandoned", "not_applicable")


@pytest.mark.parametrize("status", [200, 201])
def test_operator_receipt_cli_http_status_alone_is_not_success(db, store, receipt, cli, status):
    hold(db)
    store.write(unposted(receipt, "submitted", status))
    code, found = cli()
    assert code == 0
    assert found["submitted"] == {"state": "unknown", "comment_id": None, "evidence": "http-status-insufficient"}
    assert (found["handled"]["state"], found["job_pickup"]["state"]) == ("unknown", "unknown")
    assert found["retry"] == "suppress_ambiguous"


def test_operator_receipt_cli_output_is_bounded(db, store, receipt, cli, cli_args, capsys):
    hold(db)
    store.write(receipt)
    token = "ghp_" + "a1B2" * 9
    handle(db, f"queued-\x1b[31m\n\u202e{token} " + "word\n" * 800)
    linked_job(db, "work", "retry:x")
    code, found = cli()
    assert code == 0
    assert found.keys() == {"schema", "wait", "retry", *NESTED_KEYS}
    assert found["schema"] == "factory-operator-receipt-report/v1"
    assert {key: found[key].keys() for key in NESTED_KEYS} == NESTED_KEYS
    outcome = found["handled"]["outcome"]
    assert outcome.startswith("queued-") and len(outcome) == 80 and outcome.isprintable()
    assert (found["job_pickup"]["state"], found["job_pickup"]["job_id"]) == ("queued", "work")

    assert ops.operator_receipt_command(cli_args()) == 0
    text = capsys.readouterr().out
    lines = text.splitlines()
    assert [line.partition(":")[0] for line in lines] == LINE_PREFIXES
    assert outcome in lines[2] and all(line.isprintable() and len(line) < 500 for line in lines)
    for private in (token, receipt.request_id):
        assert private not in text + json.dumps(found)


def forbid_private_reads(monkeypatch):
    for name in ("read", "write", "locked", "_open_root"):
        monkeypatch.setattr(max_actions.PrivateReceiptStore, name, lambda *a, **kw: pytest.fail("opened receipts"))
    monkeypatch.setattr(max_actions, "_audit_result", lambda *a: pytest.fail("opened audit log"))
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened orch.db"))


@pytest.mark.parametrize("actor,config", [
    ("mallory", orch_config()),
    ("alice", orch_config(extra="approver_logins: [bob]\n")),
    ("claude-bot", orch_config("claude-bot", extra="approver_logins: [claude-bot]\n")),
    ("app[bot]", orch_config()),
    ("bob", orch_config(extra="approver_logins: [bob]\n")),
    ("alice", None),
    ("alice", orch_config(settings=False)),
    ("alice", orch_config(extra="approver_logins: alice\n")),
    ("alice", orch_config(extra="approver_logins: ['alice', 'app[bot]']\n")),
    ("alice", orch_config(extra="approver_logins: [REPLACE_WITH_LOGIN]\n")),
    ("alice", orch_config(extra="approver_logins: [alice, REPLACE_WITH_LOGIN]\n")),
    ("alice", orch_config(extra="trusted_logins:\n  REPLACE_WITH_LOGIN: [approver]\n")),
    ("alice", "projects: [\n"),
    ("alice", b"\xff\xfe"),
], ids=[
    "unlisted", "approver-not-listed", "bot", "app-bot", "approver-mismatch", "missing-orch", "no-settings",
    "logins-not-a-list", "logins-with-app-bot", "logins-placeholder",
    "logins-with-placeholder", "trusted-placeholder", "invalid-yaml", "not-utf8",
])
@pytest.mark.parametrize("explicit", [False, True], ids=["current-wait", "explicit-wait"])
def test_operator_receipt_cli_unauthorized_reads_nothing(
    tmp_path, root, binding, cli, cli_args, capsys, monkeypatch, actor, config, explicit,
):
    path = tmp_path / "orch.yml"
    if config is None:
        path.unlink()
    else:
        path.write_bytes(config if isinstance(config, bytes) else config.encode())
    forbid_private_reads(monkeypatch)
    flags = ["--audit-log", str(tmp_path / "audit"), *(wait_flags(binding) if explicit else [])]

    code, found = cli(*flags, actor=actor)
    assert (code, found["retry"], found["submitted"]["evidence"]) == (1, "refuse_unauthorized", "unauthorized")
    assert (found["binding"] and found["binding"]["key"]) == (binding.binding_key if explicit else None)
    assert ops.operator_receipt_command(cli_args(*flags, actor=actor)) == 1
    lines = capsys.readouterr().out.splitlines()
    assert [line.partition(":")[0] for line in lines] == LINE_PREFIXES
    assert not root.exists()


def test_operator_receipt_cli_never_creates_the_receipt_directory(db, root, cli):
    hold(db)
    code, found = cli()
    assert (code, found["submitted"]["state"], found["retry"]) == (0, "unknown", "suppress_ambiguous")
    assert not root.exists()


def test_operator_receipt_cli_post_without_a_receipt_is_unknown(tmp_path, root, client, cli_args, capsys):
    box, path = _linear_box(tmp_path, client)
    (tmp_path / "orch.yml").write_text(orch_config("maxharris1"), encoding="utf-8")
    box.linear_act()
    assert [entry.result for entry in box.run()] == ["applied"]
    assert (len(client.posts), root.exists()) == (1, False)

    args = cli_args("--ticket", "ENG-7", "--audit-log", str(box.applier.audit_path),
                    actor="maxharris1", action="answer", db=path)
    assert ops.operator_receipt_command([*args, "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["submitted"] == {"state": "unknown", "comment_id": None, "evidence": "no-receipt"}
    assert (found["wait"], found["retry"]) == ("current", "suppress_ambiguous")
    assert ops.operator_receipt_command(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert (lines[1], lines[-1]) == ("submitted: unknown evidence=no-receipt", "retry: suppress_ambiguous")


def test_operator_receipt_cli_refusal_before_an_unrecorded_post_is_unknown(tmp_path, store, client, cli):
    box, path = _linear_box(tmp_path, client)
    (tmp_path / "orch.yml").write_text(orch_config("maxharris1"), encoding="utf-8")
    with closing(sqlite3.connect(path)) as connection:
        bound = max_actions.binding_for(max_actions.ticket_action_context(connection, REPO, "ENG-7"), "answer")
    refused = submit(bound, store, path, Transport((409, None)), actor="maxharris1", approver="maxharris1")
    assert (refused.submitted, refused.decision) == ("not_submitted", "allow_submit")
    box.linear_act()
    assert [entry.result for entry in box.run()] == ["applied"]
    assert len(client.posts) == 1

    code, found = cli("--ticket", "ENG-7", "--audit-log", str(box.applier.audit_path),
                      actor="maxharris1", action="answer", db=path)
    assert (code, found["binding"]["key"]) == (0, bound.binding_key)
    assert found["submitted"] == {"state": "unknown", "comment_id": None, "evidence": "receipt-refused"}
    assert (found["wait"], found["retry"]) == ("current", "suppress_ambiguous")


def test_operator_receipt_cli_refusal_is_unknown_on_every_channel(db, tmp_path, store, receipt, spooled, cli):
    hold(db)
    store.write(unposted(receipt, "refused", 409))
    code, found = cli()
    assert (code, found["submitted"]["state"], found["submitted"]["evidence"], found["retry"]) == (
        0, "unknown", "receipt-refused", "suppress_ambiguous")
    assert reconcile(receipt.binding, store, tmp_path / "orch.db").decision == "allow_submit"

    park_plan_size(db)
    audit = tmp_path / "audit"
    audit_line(audit, spooled, "refused")
    bound = spooled.binding
    code, found = cli("--ticket", bound.ticket_id, "--audit-log", str(audit), *wait_flags(bound), action=bound.action)
    assert (code, found["submitted"]["state"], found["submitted"]["evidence"]) == (0, "unknown", "audit-refused")
    assert (found["wait"], found["retry"]) == ("current", "suppress_ambiguous")


def test_operator_receipt_cli_reads_authority_from_one_config(tmp_path, db, store, receipt, cli, monkeypatch):
    hold(db)
    store.write(receipt)
    path = tmp_path / "orch.yml"
    before = orch_config("bob", extra="approver_logins: [bob, alice]\n")
    after = orch_config("alice", extra="approver_logins: [bob]\n")
    flags = wait_flags(receipt.binding)
    for text in (before, after):
        path.write_text(text, encoding="utf-8")
        assert cli(*flags)[0] == 1

    load = orch_yml.load_yaml

    def replaced_after_read(text):
        path.write_text(after, encoding="utf-8")
        return load(text)

    path.write_text(before, encoding="utf-8")
    monkeypatch.setattr(orch_yml, "load_yaml", replaced_after_read)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened orch.db"))
    code, found = cli(*flags)
    assert (code, found["retry"], found["submitted"]["comment_id"]) == (1, "refuse_unauthorized", None)
    assert path.read_text(encoding="utf-8") == after


OVERLAY = "dashboard:\n  settings:\n    approver: {}\n"


def test_operator_receipt_cli_refuses_a_config_changed_while_loading(
    tmp_path, db, store, receipt, cli, monkeypatch, local_overlay,
):
    hold(db)
    store.write(receipt)
    base, local = tmp_path / "orch.yml", tmp_path / "orch.local.yml"
    old, new = (orch_config("bob", extra=f"approver_logins: {logins}\n") for logins in ("[bob, alice]", "[bob]"))
    flags = wait_flags(receipt.binding)
    for text, approver in ((old, "bob"), (new, "bob"), (new, "alice")):
        base.write_text(text, encoding="utf-8")
        local.write_text(OVERLAY.format(approver), encoding="utf-8")
        assert cli(*flags)[0] == 1

    load = orch_yml.load_yaml

    def replaced_after_read(text):
        base.write_text(new, encoding="utf-8")
        local.write_text(OVERLAY.format("alice"), encoding="utf-8")
        return load(text)

    base.write_text(old, encoding="utf-8")
    local.write_text(OVERLAY.format("bob"), encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(orch_yml, "load_yaml", replaced_after_read)
        patch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("opened orch.db"))
        patch.setattr(max_actions.PrivateReceiptStore, "read", lambda *a: pytest.fail("opened receipts"))
        code, found = cli(*flags)
    assert (code, found["retry"], found["submitted"]["comment_id"]) == (1, "refuse_unauthorized", None)


@pytest.mark.parametrize("restored", [False, True], ids=["added", "added-then-removed"])
def test_operator_receipt_cli_refuses_an_overlay_that_appears_while_loading(
    tmp_path, db, store, receipt, cli, monkeypatch, local_overlay, restored,
):
    hold(db)
    store.write(receipt)
    (tmp_path / "orch.yml").write_text(orch_config("bob"), encoding="utf-8")
    local = tmp_path / "orch.local.yml"
    apply = orch_yml.apply_overlay

    def appears(path, data):
        local.write_text(OVERLAY.format("alice"), encoding="utf-8")
        merged = apply(path, data)
        if restored:
            local.unlink()
        return merged

    monkeypatch.setattr(orch_yml, "apply_overlay", appears)
    code, found = cli(*wait_flags(receipt.binding))
    assert (code, found["submitted"]["comment_id"]) == (1, None)


def test_operator_receipt_cli_accepts_an_unchanged_overlay(tmp_path, db, store, receipt, cli, local_overlay):
    hold(db)
    store.write(receipt)
    (tmp_path / "orch.yml").write_text(orch_config("bob"), encoding="utf-8")
    (tmp_path / "orch.local.yml").write_text(OVERLAY.format("alice"), encoding="utf-8")
    code, found = cli()
    assert (code, found["submitted"]["comment_id"]) == (0, "456")


def test_operator_receipt_cli_accepts_an_unrelated_placeholder(tmp_path, db, store, receipt, cli):
    hold(db)
    store.write(receipt)
    extra = "    linear_project_id: REPLACE_WITH_PROJECT\nlinear:\n  api_key_env: TEST_LINEAR_KEY\n"
    (tmp_path / "orch.yml").write_text(orch_config(extra=extra + "approver_logins: [alice]\n"), encoding="utf-8")
    code, found = cli()
    assert (code, found["submitted"]["state"]) == (0, "submitted")


def test_operator_receipt_module_entrypoint(db, store, receipt, cli, cli_args):
    hold(db)
    store.write(receipt)

    def module(*argv):
        return subprocess.run(
            [sys.executable, "-W", "error", "-m", "lib.commands.ops", *argv],
            cwd=ops.ROOT, capture_output=True, text=True, timeout=60,
        )

    done = module("operator-receipt", *cli_args("--json"))
    assert (done.returncode, done.stderr) == (0, "")
    assert (0, json.loads(done.stdout)) == cli()
    assert module("usage").returncode == 2


@pytest.fixture
def snapshot(tmp_path, root):
    def receipt_files():
        if not root.exists():
            return None
        entries = {}
        for path in root.iterdir():
            info = path.stat()
            entries[path.name] = (path.read_bytes(), info.st_mode, info.st_ino)
        return entries

    def capture(*, receipts=True):
        files = {"orch.db": hashlib.sha256((tmp_path / "orch.db").read_bytes()).digest()}
        for name in ("orch.db-wal", "orch.db-journal", "audit"):
            path = tmp_path / name
            files[name] = path.read_bytes() if path.exists() else None
        if receipts:
            files["receipts"] = receipt_files()
        return files

    return capture


@pytest.fixture
def report(cli, snapshot, tmp_path):
    def read(acted_on, actor="alice"):
        before = snapshot()
        code, found = cli(
            *wait_flags(acted_on), "--audit-log", str(tmp_path / "audit"),
            ticket=acted_on.ticket_id, action=acted_on.action, actor=actor,
        )
        assert snapshot() == before
        assert code == (0 if actor == "alice" else 1)
        assert found["binding"]["key"] == acted_on.binding_key
        return found

    return read


def check_report(found, evidence, decision, comment_id=None):
    assert found["retry"] == decision
    assert found["submitted"] == {
        "state": "submitted" if comment_id else "unknown", "comment_id": comment_id, "evidence": evidence,
    }
    refused_waits = {"refuse_stale_wait": "stale", "refuse_unauthorized": "unknown"}
    assert found["wait"] == refused_waits.get(decision, "current")
    assert found["handled"]["state"] == ("not_handled" if comment_id else "unknown")
    assert found["job_pickup"]["state"] == "unknown"


@pytest.mark.parametrize("fault,answer,evidence,decision", [
    ("timeout-after-commit", TimeoutError(), "receipt-timeout_uncertain", "suppress_ambiguous"),
    ("repeated-click", (201, "456"), "receipt", "suppress_duplicate"),
    ("missing-event", KeyboardInterrupt(), "receipt-pending", "suppress_ambiguous"),
    ("stale-wait", None, "no-receipt", "refuse_stale_wait"),
    ("unauthorized-actor", None, "unauthorized", "refuse_unauthorized"),
])
def test_e2e_pr_backed_fault_reconciles_before_retry(
    db, tmp_path, binding, store, root, snapshot, report, fault, answer, evidence, decision,
):
    hold(db)
    if fault == "stale-wait":
        db.execute("UPDATE ship_holds SET approve_comment_id = '124'")
        db.commit()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = snapshot(receipts=False)
    transport = Transport(answer)
    actor = "mallory" if fault == "unauthorized-actor" else "alice"
    click = partial(submit, binding, store, tmp_path / "orch.db", transport, actor=actor, audit_path=tmp_path / "audit")
    if fault == "missing-event":
        with pytest.raises(KeyboardInterrupt):
            click()
    elif fault == "unauthorized-actor":
        trap = Untouchable()
        assert submit(binding, trap, trap, trap, actor=actor, audit_path=trap, tracker_lookup=trap).decision == decision
    else:
        assert click().decision == decision

    sends = 0 if answer is None else 1
    assert len(transport.sent) == sends
    found = report(binding, actor)
    check_report(found, evidence, decision, "456" if fault == "repeated-click" else None)
    after = snapshot()
    assert click(request_id="request_87654321").decision == decision
    assert len(transport.sent) == sends
    assert snapshot() == after
    assert snapshot(receipts=False) == before
    assert report(binding, actor) == found
    if fault == "unauthorized-actor":
        assert not root.exists()
        check_report(report(binding), "no-receipt", "suppress_ambiguous")


@pytest.mark.parametrize("fault,evidence,decision,retry_error", [
    ("timeout-after-commit", "receipt-unknown", "suppress_ambiguous", "already-posted"),
    ("timeout-before-commit", "receipt-unknown", "suppress_ambiguous", "receipt-ambiguous"),
    ("repeated-click", "receipt", "suppress_duplicate", "already-posted"),
    ("missing-event", "receipt-pending", "suppress_ambiguous", "already-posted"),
    ("stale-wait", "no-receipt", "refuse_stale_wait", "already-answered"),
    ("unauthorized-actor", "unauthorized", "refuse_unauthorized", "not-approver"),
])
def test_e2e_pre_pr_linear_fault_reconciles_before_retry(
    db, tmp_path, plan_request, apply_plan, client, root, snapshot, report, monkeypatch,
    fault, evidence, decision, retry_error,
):
    acted_on = max_actions.binding_for(max_actions.ticket_action_context(db, REPO, "ENG-7"), "approve-plan")
    (tmp_path / "audit").write_bytes(b'{"id":"earlier_request"}\n')
    if fault == "stale-wait":
        db.execute("UPDATE ticket_state SET paused_question_id = '124'")
        db.execute("UPDATE plan_events SET comment_id = '124'")
        db.commit()
    elif fault == "unauthorized-actor":
        plan_request = replace(plan_request, actor="bob")
    elif fault.startswith("timeout-"):
        client.timeout = "after" if fault == "timeout-after-commit" else "before"

    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = snapshot(receipts=False)
    if fault == "missing-event":
        comment = client.comment

        def interrupt_after_commit(issue, body):
            comment(issue, body)
            raise KeyboardInterrupt

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(client, "comment", interrupt_after_commit)
            apply_plan(plan_request)
    elif fault == "unauthorized-actor":
        with monkeypatch.context() as patch:
            forbid_private_reads(patch)
            entry = apply_plan(plan_request)
        assert (entry.result, entry.error) == ("refused", "not-approver")
    else:
        entry = apply_plan(plan_request)
        if fault == "timeout-before-commit":
            assert (entry.result, entry.error) == ("failed", "linear-uncertain")
        elif fault == "stale-wait":
            assert (entry.result, entry.error) == ("refused", "already-answered")
        else:
            assert (entry.result, entry.error, entry.new) == ("applied", None, UUID)

    posts = 0 if fault in ("stale-wait", "unauthorized-actor") else 1
    assert len(client.posts) == posts
    found = report(acted_on, plan_request.actor)
    check_report(found, evidence, decision, UUID if fault == "repeated-click" else None)
    after = snapshot()
    client.timeout = None
    retry = apply_plan(replace(plan_request, id="request_87654321"))
    assert (retry.result, retry.error) == ("refused", retry_error)
    assert retry.new == (UUID if retry_error == "already-posted" else None)
    assert len(client.posts) == posts
    assert snapshot() == after
    assert snapshot(receipts=False) == before
    assert report(acted_on, plan_request.actor) == found
    if fault == "unauthorized-actor":
        assert not (client.lookups or client.markers or root.exists())
        check_report(report(acted_on), "no-receipt", "suppress_ambiguous")


@pytest.mark.parametrize("channel", ["pr-backed", "pre-pr-linear"])
def test_e2e_access_check_precedes_every_read(
    db, tmp_path, store, binding, plan_request, apply_plan, snapshot, report, monkeypatch, channel,
):
    if channel == "pr-backed":
        hold(db)
        assert submit(binding, store, tmp_path / "orch.db", Transport((201, "456"))).comment_id == "456"
        comment_id = "456"
    else:
        binding = max_actions.binding_for(max_actions.ticket_action_context(db, REPO, "ENG-7"), "approve-plan")
        assert apply_plan(plan_request).new == UUID
        comment_id = UUID

    before = snapshot()
    with monkeypatch.context() as patch:
        forbid_private_reads(patch)
        check_report(report(binding, "mallory"), "unauthorized", "refuse_unauthorized")
        if channel == "pr-backed":
            retry = submit(binding, store, tmp_path / "orch.db", Untouchable(), "request_87654321", actor="mallory")
            assert retry.decision == "refuse_unauthorized"
        else:
            retry = apply_plan(replace(plan_request, actor="mallory", id="request_87654321"), linear=Untouchable())
            assert (retry.result, retry.error) == ("refused", "not-approver")
    assert snapshot() == before
    check_report(report(binding), "receipt", "suppress_duplicate", comment_id)
