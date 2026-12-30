import copy
import hashlib
import os
import shutil
import socket
import stat
import subprocess
import sys
import unicodedata
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.correction_input import (
    CORRECTION_REASON_CODES, AllowedFile, BaseTree, CorrectionAuthorization, CorrectionBinding,
    CorrectionFilePlan, CorrectionRejection, PlannedFile, SourceEntry, SourceManifest,
    bind_correction, plan_correction_files,
)
from lib.feeder_gates import Ref
from lib.verified_dependency import evaluate_verified_dependency, verify_review_target
from tests.test_verified_dependency import DIGEST, GOOD, NOW, POLICY, PR, TRACKER

FIRST = AllowedFile("src/one.py", "sha256:" + "1" * 64)
SECOND = AllowedFile("docs/two.md", "sha256:" + "2" * 64)
CORRECTION = Ref("github", "org/repo", "9")
REQUEST = CorrectionAuthorization(
    CORRECTION, "factory/issue-9", POLICY.dependency, "Org/Repo", PR.head_sha,
    PR.base_sha, DIGEST, (FIRST, SECOND), operator="operator",
)
AUTH = replace(REQUEST, private=True, authorized=True)
VERIFIED = evaluate_verified_dependency(POLICY, GOOD, now=NOW)


@pytest.mark.parametrize("correction,branch", [
    (CORRECTION, "factory/issue-9"),
    (Ref("linear", "Org/Repo", "TEAM-9"), "user/team-9-fix"),
])
def test_ac1_binds_authorized_correction_to_verified_source(correction, branch):
    auth = replace(AUTH, correction=correction, correction_branch=branch)
    binding = bind_correction(auth, POLICY, VERIFIED, enabled=True)
    assert isinstance(binding, CorrectionBinding)
    assert binding.correction == correction and binding.correction_branch == branch
    assert binding.source == POLICY.dependency and binding.repo == "org/repo"
    assert binding.source_head_sha == PR.head_sha and binding.base_sha == PR.base_sha
    assert binding.source_artifact_digest == DIGEST
    assert binding.allowlisted_paths == frozenset({FIRST.path, SECOND.path})
    assert binding.blob_digests == {FIRST.path: FIRST.blob_digest, SECOND.path: SECOND.blob_digest}
    assert not any(hasattr(binding, name) for name in ("satisfied", "eligible", "review_credit", "approved", "merge"))
    with pytest.raises(FrozenInstanceError):
        binding.base_sha = "c" * 40
    with pytest.raises(TypeError):
        binding.blob_digests[FIRST.path] = SECOND.blob_digest


def test_ac1_default_off():
    assert bind_correction(AUTH, POLICY, VERIFIED).reason_code == "correction-disabled"
    assert bind_correction(AUTH, POLICY, VERIFIED, enabled=1).reason_code == "correction-disabled"
    assert bind_correction(REQUEST, POLICY, VERIFIED, enabled=True).reason_code == "unauthorized-correction"


def case(reason, *, policy=POLICY, decision=VERIFIED, **changes):
    return reason, replace(AUTH, **changes), policy, decision


OTHER = replace(POLICY, dependency=replace(POLICY.dependency, key="TEAM-8"))
FOREIGN = replace(POLICY, dependency=replace(AUTH.source, repo="org/other"), expected_pr_repo="org/other")
FOREIGN_EVIDENCE = replace(GOOD, pull_request=replace(GOOD.pull_request, repo="org/other"))
CASES = [
    ("unauthorized-correction", None, POLICY, VERIFIED),
    *(case("unauthorized-correction", **change) for change in (
        {"private": False}, {"authorized": False}, {"private": 1}, {"authorized": 1},
        {"operator": " "}, {"operator": None},
    )),
    case("unverified-source", policy=None),
    case("unverified-source", policy=replace(POLICY, authorized=1)),
    case("unverified-source", policy=replace(POLICY, mode="merged")),
    case("unverified-source", decision=None),
    case("unverified-source", decision=SimpleNamespace(**vars(VERIFIED))),
    case("unverified-source", decision=replace(VERIFIED, satisfied=1)),
    case("unverified-source", decision=replace(VERIFIED, mode="merged")),
    case("unverified-source", policy=replace(POLICY, required_checks=("extra",))),
    case("unverified-source", decision=replace(VERIFIED, verified_policy=None)),
    case("unverified-source", decision=replace(VERIFIED, reason_code="missing-approval")),
    case("unverified-source", decision=replace(VERIFIED, pr_number=43)),
    case("source-mismatch", source=None),
    case("source-mismatch", source=OTHER.dependency),
    case("source-mismatch", correction=replace(AUTH.source, key="team-7")),
    case("source-mismatch", correction=Ref("linear", AUTH.repo, "9")),
    case("source-mismatch", correction=Ref("github", AUTH.repo, "09")),
    case("source-mismatch", policy=replace(POLICY, dependency=None)),
    case("repo-mismatch", repo=None),
    case("repo-mismatch", repo="org/other"),
    case("repo-mismatch", correction=replace(CORRECTION, repo="org/other")),
    case("repo-mismatch", source=replace(AUTH.source, repo="org/other")),
    case("repo-mismatch", policy=replace(POLICY, expected_pr_repo=None)),
    case("repo-mismatch", policy=replace(POLICY, dependency=replace(AUTH.source, repo="org/other"))),
    case("invalid-sha", base_sha=None),
    case("invalid-sha", source_head_sha="a" * 7),
    case("invalid-sha", policy=replace(POLICY, expected_base_sha="B" * 40)),
    case("invalid-sha", decision=replace(VERIFIED, source_sha=1)),
    case("head-mismatch", source_head_sha="c" * 40),
    case("head-mismatch", policy=replace(POLICY, expected_source_sha="c" * 40)),
    case("head-mismatch", decision=replace(VERIFIED, source_sha="c" * 40)),
    case("base-mismatch", base_sha="c" * 40),
    case("base-mismatch", policy=replace(POLICY, expected_base_sha="c" * 40)),
    case("base-mismatch", decision=replace(VERIFIED, base_sha="c" * 40)),
    case("artifact-digest-mismatch", decision=verify_review_target(POLICY, TRACKER, PR, now=NOW)),
    case("artifact-digest-mismatch", source_artifact_digest=FIRST.blob_digest),
    case("artifact-digest-mismatch", source_artifact_digest=None),
    case("artifact-digest-mismatch", decision=replace(VERIFIED, artifact_digest=DIGEST.upper())),
    case("invalid-branch", correction=replace(CORRECTION, key="8")),
    case("invalid-branch", correction=Ref("linear", AUTH.repo, "TEAM-9"), correction_branch="user/team-8-team-9"),
    *(case("invalid-branch", correction_branch=value) for value in (None, "", "factory/issue-8", "refs/issue-9")),
    *(case("invalid-allowlist", files=value) for value in (
        None, (), [FIRST], (None,), (FIRST, replace(SECOND, path=FIRST.path)),
        (replace(FIRST, path=""),), (replace(FIRST, path="  "),),
    )),
    *(case("invalid-allowlist", files=(replace(FIRST, blob_digest=value),)) for value in (
        None, "", "a" * 64, "sha256:" + "A" * 64, DIGEST[:-1], "sha256:" + "g" * 64,
    )),
]


@pytest.mark.parametrize("reason,auth,policy,decision", CASES)
def test_ac1_rejects_missing_changed_or_mismatched_inputs(reason, auth, policy, decision):
    result = bind_correction(auth, policy, decision, enabled=True)
    assert isinstance(result, CorrectionRejection) and result.reason_code == reason


@pytest.mark.parametrize("policy,evidence", [(OTHER, GOOD), (FOREIGN, FOREIGN_EVIDENCE)])
def test_ac1_rejects_verified_decision_for_another_source(policy, evidence):
    decision = evaluate_verified_dependency(policy, evidence, now=NOW)
    assert decision.satisfied
    assert bind_correction(AUTH, POLICY, decision, enabled=True).reason_code == "unverified-source"


def test_ac1_closed_reasons():
    assert CORRECTION_REASON_CODES == {"correction-disabled", *(row[0] for row in CASES), *(row[0] for row in PLAN_CASES)}


def test_ac1_private_reason_redacted():
    detail = "ghp_" + "x" * 36 + " https://example.org/path operator@example.org"
    result = bind_correction(replace(AUTH, correction_branch=detail), POLICY, VERIFIED, enabled=True)
    assert result.private_reason and all(part not in result.private_reason for part in detail.split())
    bad_path = "../" + "ghp_" + "y" * 36
    binding = _bind_for(PR.base_sha, PR.head_sha, (AllowedFile(bad_path, _sha256(b"x")),))
    plan_res = plan_correction_files(
        binding, SourceManifest(PR.head_sha, PR.base_sha, (_entry(bad_path, b"x"),), True),
        BaseTree(PR.base_sha, {}, True), enabled=True,
    )
    assert isinstance(plan_res, CorrectionRejection) and plan_res.reason_code == "unsafe-path"
    assert "ghp_" not in plan_res.private_reason


def test_ac1_offline_and_no_side_effects(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("binding must stay offline")

    for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (socket, "socket")):
        monkeypatch.setattr(owner, name, forbidden)
    inputs = AUTH, POLICY, VERIFIED
    before = copy.deepcopy(inputs)
    assert isinstance(bind_correction(*inputs, enabled=True), CorrectionBinding)
    assert inputs == before


def test_ac1_not_wired_live():
    root = Path(__file__).resolve().parents[1]
    files = [*(root / "lib").rglob("*.py"), *(path for path in (root / "bin").rglob("*") if path.is_file())]
    mentions = {
        path.relative_to(root).as_posix() for path in files
        if any(name in path.read_text(errors="ignore") for name in ("correction_input", "bind_correction", "plan_correction_files"))
    }
    assert mentions == {"lib/correction_input.py"}


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _init_synthetic_repo(root: Path):
    repo, outside = root / "repo", root / "outside"
    repo.mkdir()
    outside.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_bytes(b"base readme\n")
    (repo / "existing.txt").write_bytes(b"keep-me\n")
    (repo / "caf\u00e9.txt").write_bytes(b"base cafe\n")
    (repo / "src").mkdir()
    (repo / "src" / "existing.py").write_bytes(b"VALUE = 1\n")
    os.symlink(str(outside), repo / "parent_link")
    base_sha = _commit(repo, "base")

    _git(repo, "checkout", "-b", "source/pr-42")
    file_one, file_two = b"def answer():\n    return 42\n", b"# Notes\nExact bytes.\n"
    (repo / "src" / "added.py").write_bytes(file_one)
    (repo / "nested" / "dir").mkdir(parents=True)
    (repo / "nested" / "dir" / "notes.md").write_bytes(file_two)
    source_sha = _commit(repo, "source")
    _git(repo, "checkout", "main")

    base_tree = BaseTree(
        base_sha,
        {"README.md": "100644", "existing.txt": "100644", "caf\u00e9.txt": "100644", "src/existing.py": "100644", "parent_link": "120000"},
        complete=True,
    )
    return SimpleNamespace(repo=repo, outside=outside, base_sha=base_sha, source_sha=source_sha, base_tree=base_tree, file_one=file_one, file_two=file_two)


def _bind_for(base_sha: str, source_sha: str, files: tuple[AllowedFile, ...]) -> CorrectionBinding:
    policy = replace(POLICY, expected_base_sha=base_sha, expected_source_sha=source_sha)
    evidence = replace(
        GOOD,
        pull_request=replace(GOOD.pull_request, base_sha=base_sha, head_sha=source_sha),
        reviews=replace(GOOD.reviews, reviews=tuple(replace(r, head_sha=source_sha, base_sha=base_sha) for r in GOOD.reviews.reviews)),
        checks=replace(GOOD.checks, checks=tuple(replace(c, head_sha=source_sha, base_sha=base_sha) for c in GOOD.checks.checks)),
        contract_artifact=replace(GOOD.contract_artifact, head_sha=source_sha, base_sha=base_sha),
    )
    decision = evaluate_verified_dependency(policy, evidence, now=NOW)
    assert decision.satisfied
    binding = bind_correction(replace(AUTH, base_sha=base_sha, source_head_sha=source_sha, files=files), policy, decision, enabled=True)
    assert isinstance(binding, CorrectionBinding)
    return binding


def _entry(path: str, content: bytes = b"hello\n", *, status: str = "added", mode: str = "100644",
           size: int | None = None, complete: bool = True) -> SourceEntry:
    actual = len(content) if size is None and isinstance(content, bytes) else (size if size is not None else 0)
    return SourceEntry(path, status, mode, actual, content, complete)


def _norm_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _preflight_materialize(plan: CorrectionFilePlan, dest_resolved: Path) -> list[tuple[tuple[str, ...], Path, bytes]]:
    validated: list[tuple[tuple[str, ...], Path, bytes]] = []
    seen_keys: set[str] = set()
    seen_dirs: dict[str, str] = {}
    for item in plan.files:
        parts = tuple(item.path.split("/"))
        if not item.path or "\\" in item.path or any(part in ("", ".", "..") for part in parts):
            raise ValueError(f"Unsafe target path: {item.path}")

        key = _norm_key(item.path)
        ancs = tuple((_norm_key(p), p) for p in ("/".join(parts[:idx]) for idx in range(1, len(parts))))
        if key in seen_keys or key in seen_dirs:
            raise FileExistsError(f"Colliding target in plan: {item.path}")
        for anc_key, anc_raw in ancs:
            if anc_key in seen_keys or (anc_key in seen_dirs and seen_dirs[anc_key] != anc_raw):
                raise ValueError(f"Unsafe parent path: {dest_resolved / anc_raw}")
        seen_keys.add(key)
        for anc_key, anc_raw in ancs:
            seen_dirs[anc_key] = anc_raw

        current = dest_resolved
        parent_exists = True
        for part in parts[:-1]:
            entries = os.listdir(current)
            nxt = current / part
            try:
                st = os.lstat(nxt)
            except FileNotFoundError:
                if any(_norm_key(name) == _norm_key(part) for name in entries):
                    raise ValueError(f"Unsafe parent path: {nxt}")
                parent_exists = False
                break
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or part not in entries:
                raise ValueError(f"Unsafe parent path: {nxt}")
            current = nxt

        target = dest_resolved.joinpath(*parts)
        if parent_exists:
            entries = os.listdir(current)
            try:
                os.lstat(target)
            except FileNotFoundError:
                if any(_norm_key(name) == _norm_key(parts[-1]) for name in entries):
                    raise FileExistsError(f"Target collides with existing path: {target}")
            else:
                raise FileExistsError(f"Target already exists: {target}")
        resolved = target.resolve(strict=False)
        if not resolved.is_relative_to(dest_resolved) or resolved == dest_resolved:
            raise ValueError(f"Target escapes destination: {target}")
        validated.append((parts, target, item.content))
    return validated


def _materialize(plan: CorrectionFilePlan, repo: Path, dest: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(dest), plan.base_sha], check=True, capture_output=True, text=True)
    head = _git(dest, "rev-parse", "HEAD")
    if head != plan.base_sha:
        raise ValueError(f"Worktree HEAD {head} does not match trusted base {plan.base_sha}")

    dest_resolved = dest.resolve()
    validated = _preflight_materialize(plan, dest_resolved)
    for parts, target, content in validated:
        current = dest_resolved
        for part in parts[:-1]:
            current = current / part
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                os.mkdir(current, 0o755)
                st = os.lstat(current)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"Unsafe parent path: {current}")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        try:
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(content)
        finally:
            if fd >= 0:
                os.close(fd)


def _good_inputs(env):
    files = (AllowedFile("nested/dir/notes.md", _sha256(env.file_two)), AllowedFile("src/added.py", _sha256(env.file_one)))
    binding = _bind_for(env.base_sha, env.source_sha, files)
    manifest = SourceManifest(env.source_sha, env.base_sha, (_entry("src/added.py", env.file_one), _entry("nested/dir/notes.md", env.file_two)), True)
    return binding, manifest, env.base_tree


def _one(env, path: str, content: bytes = b"ok\n", **kw):
    return (
        _bind_for(env.base_sha, env.source_sha, (AllowedFile(path, _sha256(content)),)),
        SourceManifest(env.source_sha, env.base_sha, (_entry(path, content, **kw),), True),
        env.base_tree, True,
    )


def _two(env, p1: str, p2: str):
    c1, c2 = b"one\n", b"two\n"
    return (
        _bind_for(env.base_sha, env.source_sha, (AllowedFile(p1, _sha256(c1)), AllowedFile(p2, _sha256(c2)))),
        SourceManifest(env.source_sha, env.base_sha, (_entry(p1, c1), _entry(p2, c2)), True),
        env.base_tree, True,
    )


def _mod(env, *, binding=None, manifest_fn=None, tree_fn=None, enabled=True):
    b, m, t = _good_inputs(env)
    return (b if binding is None else binding), (m if manifest_fn is None else manifest_fn(m)), (t if tree_fn is None else tree_fn(t)), enabled


PLAN_CASES = [
    ("path-collision", "parent-symlink", lambda e: _one(e, "parent_link/escape.py")),
    ("path-collision", "parent-file", lambda e: _one(e, "existing.txt/child.py")),
    ("path-collision", "base-directory", lambda e: _one(e, "src")),
    ("path-collision", "exact-collision", lambda e: _one(e, "README.md")),
    ("path-collision", "case-alias", lambda e: _one(e, "readme.MD")),
    ("path-collision", "nfc-nfd-alias", lambda e: _one(e, "cafe\u0301.txt")),
    ("path-collision", "base-dir-case-alias", lambda e: _one(e, "SRC/new.py")),
    ("path-collision", "new-dir-case-alias", lambda e: _two(e, "Mixed/a", "mixed/b")),
    ("path-collision", "nested-dir-case-alias", lambda e: _two(e, "src/Sub/a.py", "src/sub/b.py")),
    ("path-collision", "new-dir-nfc-nfd-alias", lambda e: _two(e, "caf\u00e9/a.py", "cafe\u0301/b.py")),
    ("path-collision", "new-file-alias", lambda e: _two(e, "new/File.txt", "new/file.txt")),
    ("path-collision", "new-file-ancestor", lambda e: _two(e, "new/dir", "new/dir/child.txt")),
    ("unsafe-path", "parent-traversal", lambda e: _one(e, "../x")),
    ("unsafe-path", "leading-slash", lambda e: _one(e, "/abs")),
    ("unsafe-path", "empty-segment", lambda e: _one(e, "a//b")),
    ("unsafe-path", "dot-segment", lambda e: _one(e, "a/./b")),
    ("unsafe-path", "backslash", lambda e: _one(e, "a\\b")),
    ("unsafe-path", "control-char", lambda e: _one(e, "a/\x01b")),
    ("metadata-path", "dot-git", lambda e: _one(e, ".git/config")),
    ("metadata-path", "dot-gitmodules", lambda e: _one(e, ".GITMODULES")),
    ("metadata-path", "nested-gitattributes", lambda e: _one(e, "x/.gitattributes")),
    ("metadata-path", "nested-gitignore", lambda e: _one(e, "sub/.GitIgnore")),
    ("unsupported-entry", "executable-100755", lambda e: _one(e, "run.sh", mode="100755")),
    ("unsupported-entry", "symlink-120000", lambda e: _one(e, "link", mode="120000")),
    ("unsupported-entry", "submodule-160000", lambda e: _one(e, "submod", mode="160000")),
    ("unsupported-entry", "modified-status", lambda e: _one(e, "new.py", status="modified")),
    ("manifest-mismatch", "extra-path", lambda e: _mod(e, manifest_fn=lambda m: replace(m, entries=(*m.entries, _entry("extra.py"))))),
    ("manifest-mismatch", "missing-allowlisted", lambda e: _mod(e, manifest_fn=lambda m: replace(m, entries=(m.entries[0],)))),
    ("manifest-mismatch", "duplicate-entry", lambda e: _mod(e, manifest_fn=lambda m: replace(m, entries=(*m.entries, m.entries[0])))),
    ("manifest-mismatch", "head-mismatch", lambda e: _mod(e, manifest_fn=lambda m: replace(m, head_sha="f" * 40))),
    ("manifest-mismatch", "manifest-base-mismatch", lambda e: _mod(e, manifest_fn=lambda m: replace(m, base_sha="e" * 40))),
    ("manifest-mismatch", "base-tree-sha-mismatch", lambda e: _mod(e, tree_fn=lambda t: replace(t, sha="e" * 40))),
    ("incomplete-manifest", "manifest-incomplete", lambda e: _mod(e, manifest_fn=lambda m: replace(m, complete=False))),
    ("incomplete-manifest", "base-tree-incomplete", lambda e: _mod(e, tree_fn=lambda t: replace(t, complete=False))),
    ("incomplete-manifest", "entry-incomplete", lambda e: _one(e, "new.py", complete=False)),
    ("incomplete-manifest", "content-none", lambda e: (
        _bind_for(e.base_sha, e.source_sha, (AllowedFile("new.py", _sha256(b"x")),)),
        SourceManifest(e.source_sha, e.base_sha, (SourceEntry("new.py", "added", "100644", 1, None, True),), True),
        e.base_tree, True,
    )),
    ("incomplete-manifest", "short-read", lambda e: _one(e, "new.py", b"abc", size=10)),
    ("not-text", "invalid-utf8", lambda e: _one(e, "bin.txt", b"\xff\xfe\xfd")),
    ("not-text", "nul-byte", lambda e: _one(e, "nul.txt", b"ok\x00bad")),
    ("blob-digest-mismatch", "digest-mismatch", lambda e: (
        _bind_for(e.base_sha, e.source_sha, (AllowedFile("new.py", _sha256(b"expected\n")),)),
        SourceManifest(e.source_sha, e.base_sha, (_entry("new.py", b"tampered\n"),), True),
        e.base_tree, True,
    )),
    ("invalid-binding", "non-binding-none", lambda e: (None, _good_inputs(e)[1], e.base_tree, True)),
    ("invalid-binding", "non-binding-auth", lambda e: _mod(e, binding=AUTH)),
    ("correction-disabled", "disabled-false", lambda e: _mod(e, enabled=False)),
    ("correction-disabled", "disabled-int-1", lambda e: _mod(e, enabled=1)),
]


@pytest.fixture(scope="module")
def rejection_repo(tmp_path_factory):
    return _init_synthetic_repo(tmp_path_factory.mktemp("correction-reject"))


def test_ac2_plans_exact_new_regular_text_files(tmp_path):
    env = _init_synthetic_repo(tmp_path)
    binding, manifest, base_tree = _good_inputs(env)
    plan = plan_correction_files(binding, manifest, base_tree, enabled=True)

    assert isinstance(plan, CorrectionFilePlan)
    assert plan.base_sha == binding.base_sha and plan.source_sha == binding.source_head_sha and plan.branch == binding.correction_branch
    assert isinstance(plan.files, tuple) and [item.path for item in plan.files] == ["nested/dir/notes.md", "src/added.py"]
    assert not any(hasattr(plan, name) for name in ("satisfied", "eligible", "review_credit", "approved", "merge"))

    expected = {"nested/dir/notes.md": env.file_two, "src/added.py": env.file_one}
    for item in plan.files:
        assert isinstance(item, PlannedFile) and item.content == expected[item.path]
        assert item.digest == _sha256(item.content) == binding.blob_digests[item.path]
    with pytest.raises(FrozenInstanceError):
        plan.base_sha = "c" * 40
    with pytest.raises(FrozenInstanceError):
        plan.files[0].content = b"mutated"

    dest = tmp_path / "worktree"
    _materialize(plan, env.repo, dest)
    assert _git(dest, "rev-parse", "HEAD") == env.base_sha
    assert _git(dest, "status", "--porcelain", "--untracked-files=all").splitlines() == ["?? nested/dir/notes.md", "?? src/added.py"]
    for item in plan.files:
        written = dest / item.path
        assert written.read_bytes() == item.content and stat.S_IMODE(os.lstat(written).st_mode) == 0o644
    assert _git(env.repo, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(env.repo, "rev-parse", "source/pr-42") == env.source_sha
    assert list(env.outside.iterdir()) == [] and {p.name for p in tmp_path.iterdir()} == {"repo", "outside", "worktree"}


@pytest.mark.parametrize("reason,case_id,builder", PLAN_CASES, ids=[row[1] for row in PLAN_CASES])
def test_ac2_rejects_before_any_write(reason, case_id, builder, rejection_repo, monkeypatch):
    binding, manifest, base_tree, enabled = builder(rejection_repo)
    called = []
    monkeypatch.setattr(sys.modules[__name__], "_materialize", lambda *a, **kw: called.append((a, kw)))

    result = plan_correction_files(binding, manifest, base_tree, enabled=enabled)
    if isinstance(result, CorrectionFilePlan):
        _materialize(result, rejection_repo.repo, rejection_repo.repo.parent / "never")

    assert isinstance(result, CorrectionRejection) and result.reason_code == reason and result.private_reason
    assert called == []
    assert _git(rejection_repo.repo, "status", "--porcelain", "--untracked-files=all") == ""
    assert len(_git(rejection_repo.repo, "worktree", "list", "--porcelain").split("\n\n")) == 1
    assert _git(rejection_repo.repo, "rev-parse", "HEAD") == rejection_repo.base_sha
    assert _git(rejection_repo.repo, "rev-parse", "source/pr-42") == rejection_repo.source_sha


def test_ac2_approved_input_unchanged(tmp_path):
    env = _init_synthetic_repo(tmp_path)
    inputs = _good_inputs(env)
    before = copy.deepcopy(inputs)
    plan = plan_correction_files(*inputs, enabled=True)
    assert isinstance(plan, CorrectionFilePlan) and inputs == before

    rejected_inputs = (inputs[0], replace(inputs[1], complete=False), inputs[2])
    before_rejected = copy.deepcopy(rejected_inputs)
    assert isinstance(plan_correction_files(*rejected_inputs, enabled=True), CorrectionRejection)
    assert rejected_inputs == before_rejected

    _materialize(plan, env.repo, tmp_path / "wt")
    assert _git(env.repo, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(env.repo, "rev-parse", "HEAD") == env.base_sha
    assert _git(env.repo, "rev-parse", "source/pr-42") == env.source_sha


def test_ac2_materializer_refuses_wrong_base_or_existing_path(tmp_path):
    env = _init_synthetic_repo(tmp_path)
    good_plan = plan_correction_files(*_good_inputs(env), enabled=True)
    assert isinstance(good_plan, CorrectionFilePlan)

    with pytest.raises(subprocess.CalledProcessError):
        _materialize(replace(good_plan, base_sha="d" * 40), env.repo, tmp_path / "wt-missing-sha")
    with pytest.raises(ValueError, match="does not match trusted base"):
        _materialize(replace(good_plan, base_sha=env.base_sha[:12]), env.repo, tmp_path / "wt-short-sha")

    wt_existing = tmp_path / "wt-existing"
    with pytest.raises(FileExistsError):
        _materialize(replace(good_plan, files=(PlannedFile("existing.txt", b"overwrite\n", _sha256(b"overwrite\n")),)), env.repo, wt_existing)
    assert (wt_existing / "existing.txt").read_bytes() == b"keep-me\n"

    with pytest.raises(ValueError, match="Unsafe parent path"):
        _materialize(replace(good_plan, files=(PlannedFile("parent_link/escape.txt", b"escaped\n", _sha256(b"escaped\n")),)), env.repo, tmp_path / "wt-symlink")

    assert list(env.outside.iterdir()) == []
    assert _git(env.repo, "status", "--porcelain", "--untracked-files=all") == ""


def test_ac2_plan_is_offline(tmp_path, monkeypatch):
    env = _init_synthetic_repo(tmp_path)
    binding, manifest, base_tree = _good_inputs(env)

    def forbidden(*args, **kwargs):
        pytest.fail("planning must stay offline")

    for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (socket, "socket")):
        monkeypatch.setattr(owner, name, forbidden)
    assert isinstance(plan_correction_files(binding, manifest, base_tree, enabled=True), CorrectionFilePlan)
    assert isinstance(plan_correction_files(binding, replace(manifest, complete=False), base_tree, enabled=True), CorrectionRejection)


def test_ac2_allows_identical_shared_parents_and_rejects_dir_aliases(tmp_path):
    env = _init_synthetic_repo(tmp_path)

    for builder in (lambda e: _one(e, "SRC/new.py"), lambda e: _two(e, "Mixed/a", "mixed/b")):
        binding, manifest, base_tree, enabled = builder(env)
        result = plan_correction_files(binding, manifest, base_tree, enabled=enabled)
        assert isinstance(result, CorrectionRejection) and result.reason_code == "path-collision"

    for name, paths in (("base-parent", ("src/one.py", "src/two.py")), ("new-parent", ("Mixed/a", "Mixed/b"))):
        binding, manifest, base_tree, enabled = _two(env, *paths)
        plan = plan_correction_files(binding, manifest, base_tree, enabled=enabled)
        assert isinstance(plan, CorrectionFilePlan)
        dest = tmp_path / f"wt-{name}"
        _materialize(plan, env.repo, dest)
        _git(dest, "-c", "core.ignorecase=true", "add", "-A")
        assert _git(dest, "diff", "--cached", "--name-only").splitlines() == sorted(paths)


def test_ac2_materializer_rejects_later_collision_before_any_write(tmp_path, monkeypatch):
    env = _init_synthetic_repo(tmp_path)
    plan = plan_correction_files(*_good_inputs(env), enabled=True)
    assert isinstance(plan, CorrectionFilePlan)
    real_git = _git

    def run_with_hook(dest: Path, hook):
        def wrapped(repo: Path, *args: str) -> str:
            if repo == dest and args == ("rev-parse", "HEAD"):
                hook(dest)
            return real_git(repo, *args)

        monkeypatch.setattr(sys.modules[__name__], "_git", wrapped)
        return _materialize(plan, env.repo, dest)

    wt_file = tmp_path / "wt-collision-file"
    with pytest.raises(FileExistsError):
        run_with_hook(wt_file, lambda d: (d / "src" / "added.py").write_bytes(b"preexisting\n"))
    assert not (wt_file / "nested").exists()
    assert real_git(wt_file, "status", "--porcelain", "-uall").splitlines() == ["?? src/added.py"]
    assert (wt_file / "src" / "added.py").read_bytes() == b"preexisting\n"

    wt_symlink = tmp_path / "wt-collision-symlink"
    def plant_parent_symlink(d: Path) -> None:
        shutil.rmtree(d / "src")
        os.symlink(str(env.outside), d / "src")

    with pytest.raises(ValueError, match="Unsafe parent path"):
        run_with_hook(wt_symlink, plant_parent_symlink)
    assert not (wt_symlink / "nested").exists()
    assert "?? nested/dir/notes.md" not in real_git(wt_symlink, "status", "--porcelain", "-uall").splitlines()
    assert list(env.outside.iterdir()) == []

    wt_dangling = tmp_path / "wt-collision-dangling"
    with pytest.raises(FileExistsError):
        run_with_hook(wt_dangling, lambda d: os.symlink(str(env.outside / "pwned"), d / "src" / "added.py"))
    assert not (wt_dangling / "nested").exists()
    assert "?? nested/dir/notes.md" not in real_git(wt_dangling, "status", "--porcelain", "-uall").splitlines()
    assert list(env.outside.iterdir()) == []

    monkeypatch.setattr(sys.modules[__name__], "_git", real_git)
    real_open = os.open
    seen_flags: list[int] = []

    def tracking_open(path, flags, *args, **kwargs):
        seen_flags.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", tracking_open)
    wt_clean = tmp_path / "wt-clean"
    _materialize(plan, env.repo, wt_clean)
    assert real_git(wt_clean, "status", "--porcelain", "-uall").splitlines() == ["?? nested/dir/notes.md", "?? src/added.py"]
    assert len(seen_flags) == 2 and all((f & os.O_EXCL) and (f & os.O_NOFOLLOW) for f in seen_flags)


AC3_SOURCE = {
    "checks/check_report.py": (
        b"import sys\nfrom pathlib import Path\n\n"
        b"sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))\n"
        b"from report import render\n\n"
        b"actual = render([2, 3])\nassert actual == 'total: 5', actual\n"
    ),
    "docs/report.md": b"# Report\n\n`render` prints the total of its items.\n",
    "src/report.py": b"from totals import total\n\n\ndef render(items):\n    return f'total: {total(items)}'\n",
    "src/totals.py": b"def total(items):\n    return sum(items[1:])\n",
}
AC3_FIXED = b"def total(items):\n    return sum(items)\n"


def _commit_ac3_source(env, branch: str) -> list[str]:
    _git(env.repo, "checkout", "-b", branch, env.base_sha)
    commits = []
    for paths in (("src/totals.py", "src/report.py"), ("checks/check_report.py", "docs/report.md")):
        for path in paths:
            (env.repo / path).parent.mkdir(exist_ok=True)
            (env.repo / path).write_bytes(AC3_SOURCE[path])
        commits.append(_commit(env.repo, f"source: {paths[0]}"))
    _git(env.repo, "checkout", "main")
    return commits


def _manifest_from_git(repo: Path, base_sha: str, source_sha: str) -> SourceManifest:
    entries = []
    for line in _git(repo, "diff-tree", "-r", "--no-renames", base_sha, source_sha).splitlines():
        meta, path = line.split("\t")
        _, mode, _, blob, status = meta.split()
        content = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", blob], check=True, capture_output=True).stdout
        size = int(_git(repo, "cat-file", "-s", blob))
        entries.append(_entry(path, content, status={"A": "added"}.get(status, status), mode=mode, size=size))
    return SourceManifest(source_sha, base_sha, tuple(entries), True)


def _check_in_fresh_clone(repo: Path, branch: str, dest: Path) -> subprocess.CompletedProcess[str]:
    _git(repo, "clone", "--no-local", "--single-branch", "--branch", branch, str(repo), str(dest))
    return subprocess.run([sys.executable, "-I", "-B", "checks/check_report.py"], cwd=dest, capture_output=True, text=True)


def test_ac3_corrects_one_of_four_added_files_without_stacking_the_source(tmp_path):
    env = _init_synthetic_repo(tmp_path)
    source_branch = "source/four-files"
    source_commits = _commit_ac3_source(env, source_branch)
    source_sha = source_commits[-1]
    refs_before = _git(env.repo, "for-each-ref").splitlines()

    manifest = _manifest_from_git(env.repo, env.base_sha, source_sha)
    assert {entry.path: entry.content for entry in manifest.entries} == AC3_SOURCE
    binding = _bind_for(env.base_sha, source_sha, tuple(AllowedFile(p, _sha256(c)) for p, c in AC3_SOURCE.items()))
    plan = plan_correction_files(binding, manifest, env.base_tree, enabled=True)
    assert isinstance(plan, CorrectionFilePlan)

    correction = tmp_path / "correction"
    _materialize(plan, env.repo, correction)
    assert {path: (correction / path).read_bytes() for path in AC3_SOURCE} == AC3_SOURCE
    _git(correction, "checkout", "-b", plan.branch)
    (correction / "src/totals.py").write_bytes(AC3_FIXED)
    correction_sha = _commit(correction, "correction")

    original_check = _check_in_fresh_clone(env.repo, source_branch, tmp_path / "original-clone")
    assert original_check.returncode == 1 and "AssertionError: total: 3" in original_check.stderr
    corrected_clone = tmp_path / "corrected-clone"
    corrected_check = _check_in_fresh_clone(env.repo, plan.branch, corrected_clone)
    assert corrected_check.returncode == 0, corrected_check.stderr
    assert _git(corrected_clone, "rev-parse", "HEAD") == correction_sha

    assert _git(env.repo, "diff", "--name-status", env.base_sha, correction_sha).splitlines() == [f"A\t{p}" for p in AC3_SOURCE]
    corrected = {**AC3_SOURCE, "src/totals.py": AC3_FIXED}
    assert _git(env.repo, "diff", "--numstat", env.base_sha, correction_sha).splitlines() == [
        f"{len(content.splitlines())}\t0\t{path}" for path, content in corrected.items()
    ]
    assert _git(env.repo, "diff", "--name-status", source_sha, correction_sha) == "M\tsrc/totals.py"
    diagnosis = _git(env.repo, "diff", source_sha, correction_sha)
    assert [line for line in diagnosis.splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---")] == [
        "-    return sum(items[1:])", "+    return sum(items)",
    ]
    print("Review diff against base:", _git(env.repo, "diff", "--stat", "--patch", env.base_sha, correction_sha), sep="\n")
    print("Diagnosis diff against source:", diagnosis, sep="\n")

    assert _git(env.repo, "rev-list", correction_sha).splitlines() == [correction_sha, env.base_sha]
    for commit in source_commits:
        assert subprocess.run(["git", "-C", str(corrected_clone), "cat-file", "-e", commit], capture_output=True).returncode != 0
    refs_after = _git(env.repo, "for-each-ref").splitlines()
    assert [ref for ref in refs_after if not ref.endswith(f"refs/heads/{plan.branch}")] == refs_before
    assert _git(env.repo, "rev-parse", "main", source_branch).splitlines() == [env.base_sha, source_sha]
    assert _git(env.repo, "status", "--porcelain", "--untracked-files=all") == ""
