import json
import os
import stat
from dataclasses import replace

import pytest

from lib import max_actions as actions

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
