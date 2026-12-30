import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import replace

import pytest

from lib import max_actions, ownership
from lib.orch_yml import Approvals, load_approvals
from tests.test_dashboard import add_ticket, make_db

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
