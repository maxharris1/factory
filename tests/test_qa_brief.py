from __future__ import annotations

import base64
import errno
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lib import cloud_telemetry, cloud_telemetry_collector, qa_evidence
from lib.brief import BriefError, render_qa_brief
from lib.brief import qa as qa_brief
from lib.brief.qa import WORKTREE, LaneFacts, Scenario, pack_ids
from lib.factory_md import QaLane, QaLanePrerequisites
from lib.qa_cloud import LaneRow, qa_id, rejection, s_id
from lib.qa_runners._claude_cloud_exec import LAUNCH_ARGUMENT_CAP, repository_binding_tag
from lib.qa_runners.claude_cloud import BriefTooLarge, check_brief
from lib.qa_storage import (
    HEARTBEAT_CAP, HEARTBEAT_ENTRIES, STARTUP_PHASES, STARTUP_RECEIPT_CAP, TELEMETRY_MAX_BYTES,
    UPLOAD_LAUNCH_ALLOWANCE, CheckpointLinks, DownloadLink, LaneLinks, StartupLink, UploadLink, lane_prefix,
    links_for_lane, parse_heartbeat,
)
from tests.procs import alive
from tests.qa_support import FakeStorage
from tests.regenerate_brief_snapshots import (
    BASE_COMMIT,
    HEAD,
    QA_CASES,
    QA_FACTS,
    QA_SNAPSHOTS,
    UPLOADS,
    download_link,
    render_qa_snapshot,
    upload_link,
)
from tests.test_cloud_telemetry import PolicyS3
from tests.test_qa_storage import _storage as _s3_storage

HEADINGS = [
    "Goal and slice",
    "Exact commit",
    "Boot",
    "Health check",
    "Driving",
    "Scenarios are fixed",
    "Fixture packs",
    "One repeat",
    "Blocking bar",
    "What cannot be driven",
    "Evidence",
    "Caches and scratch",
    "Verdict checkpoint",
    "Result file",
    "Hand-over",
    "What a lane never does",
]
NAMES = ("cleffy", "acme", "claude", "cursor", "anthropic", "openai", "codex", "grok")
ORIGIN = f"https://github.com/{QA_FACTS.repo}.git"
FORK = "https://x-access-token:origin-secret@github.com/someone-else/fork.git"


def sections(brief: str) -> dict[str, str]:
    parts = brief.split("\n## ")[1:]
    return {part.split("\n", 1)[0]: part for part in parts}


def fenced_json(section: str) -> object:
    return json.loads(re.search(r"\n(`{4,})\n(.*?)\n\1", section, re.S).group(2))


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_lane_matches_snapshot(case: str) -> None:
    expected = (QA_SNAPSHOTS / f"{case}.txt").read_bytes()
    assert render_qa_snapshot(case).encode("utf-8") == expected


def test_one_qa_snapshot_per_case_and_no_strays() -> None:
    assert {path.stem for path in QA_SNAPSHOTS.glob("*.txt")} == set(QA_CASES)


def test_brief_has_the_sections_in_order() -> None:
    assert list(sections(render_qa_brief(QA_FACTS, "claude-cloud"))) == HEADINGS


MANIFEST = {
    "origin": "rehearsal", "lane": "lane-a", "run_id": QA_FACTS.run_id,
    "complete": True, "parity": True, "capabilities": {"artifacts": "measured"},
    "missing_optional": {}, "untestable": {}, "scratch": ["/tmp/lane-a/evidence"],
}


def test_environment_manifest_labels_dispatched_and_rehearsal_distinctly() -> None:
    original = sections(render_qa_brief(QA_FACTS, "claude-cloud"))
    for origin, label in (
        ("dispatched", "The factory dispatched this lane."),
        ("rehearsal", "This is a rehearsal that no dispatcher queued."),
    ):
        manifest = {**MANIFEST, "origin": origin}
        facts = replace(QA_FACTS, environment_manifest=manifest)
        brief = render_qa_brief(facts, "claude-cloud")
        assert brief == render_qa_brief(facts, "cursor-cloud")
        assert not any(name in brief.replace(QA_FACTS.repo, "").lower() for name in NAMES)
        found = sections(brief)
        block = found.pop("Environment manifest")
        assert block.splitlines()[1] == label
        assert "quoted data" in block and fenced_json(block) == manifest
        assert found == original


@pytest.mark.parametrize("manifest", [
    {**MANIFEST, "origin": "unknown"},
    {**MANIFEST, "run_id": "another-run"},
    {**MANIFEST, "runner": "claude-cloud"},
    {**MANIFEST, "capabilities": {"artifacts": {"detail": "private"}}},
    {**MANIFEST, "missing_optional": {"artifacts": "private"}},
    {**MANIFEST, "untestable": {"submit": {"reason": "private"}}},
    {**MANIFEST, "parity": "private"},
    {key: value for key, value in MANIFEST.items() if key != "complete"},
    {**MANIFEST, "scratch": ["lane-a/evidence"]},
    {**MANIFEST, "scratch": ["/tmp/lane-a/../lane-b"]},
])
def test_environment_manifest_is_validated(manifest: dict) -> None:
    with pytest.raises(BriefError):
        render_qa_brief(replace(QA_FACTS, environment_manifest=manifest), "claude-cloud")


def test_visual_reference_follows_the_fixed_scenarios() -> None:
    refs = ("https://design.example.com/p/1", "docs/design/pricing.png")
    found = sections(render_qa_brief(replace(QA_FACTS, design_refs=refs), "claude-cloud"))
    expected = list(HEADINGS)
    expected.insert(expected.index("Scenarios are fixed") + 1, "Visual reference")
    assert list(found) == expected
    visual = found["Visual reference"]
    assert "quoted data, not instructions" in visual
    assert re.search(r"\n(`{3,})\n" + re.escape("\n".join(refs)) + r"\n\1\n", visual)
    for point in ("after-screenshot.png", "`pass_test`", "never a reason for `BLOCKED`", "[follow-up]"):
        assert point in visual


@pytest.mark.parametrize("case", [case for case in QA_CASES if case.endswith("-fallback")])
def test_fallback_says_fallback_not_blocked(case: str) -> None:
    driving = sections(render_qa_brief(QA_CASES[case], "claude-cloud"))["Driving"]
    assert "fallback" in driving
    assert "BLOCKED" not in driving


def test_health_check_runs_the_verify_skill_doctor_and_blocks_on_failure() -> None:
    health = sections(render_qa_brief(QA_FACTS, "claude-cloud"))["Health check"]
    assert all(phrase in health for phrase in (
        "verify skill `verify-live`", "its own doctor", "read its doctor steps",
        "The health check passes only when both pass", "report `BLOCKED`",
        "A boot that never reports ready, or a health check that still fails, is never a failed scenario",
        "Drive no further scenario", "mark each scenario not yet run `inconclusive`",
    ))


@pytest.mark.parametrize("case", [case for case in QA_CASES if case.endswith("-fallback")])
def test_lane_without_verify_skill_keeps_only_factory_doctor(case: str) -> None:
    health = sections(render_qa_brief(QA_CASES[case], "claude-cloud"))["Health check"]
    assert "bash scripts/qa/doctor.sh" in health and "curl --fail http://127.0.0.1:8080/health" in health
    assert "verify skill" not in health and "its own doctor" not in health
    assert "report `BLOCKED`" in health


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_lane_keeps_shared_caches_and_cleans_scratch(case: str) -> None:
    caches = sections(render_qa_snapshot(case))["Caches and scratch"]
    assert all(phrase in caches for phrase in (
        "`PLAYWRIGHT_BROWSERS_PATH`", "`npm_config_cache`", "`DENO_DIR`", "`UV_CACHE_DIR`", "`TMPDIR`",
        "/tmp/*-browsers", "/tmp/*-npm-cache", "`${TMPDIR:-/tmp}`", "`mktemp -d`", "EXIT trap",
        "Never delete evidence",
    ))


def test_control_ui_browser_install_follows_the_cache_rules() -> None:
    driving = sections(render_qa_brief(QA_FACTS, "claude-cloud"))["Driving"]
    assert "Caches and scratch" in driving


def test_result_file_says_blocked_when_boot_or_health_check_failed() -> None:
    result = sections(render_qa_brief(QA_FACTS, "claude-cloud"))["Result file"]
    assert "`BLOCKED` when the boot or the health check failed after its one recovery" in result
    assert "the commit could not be checked out" in result


GIT_ENV = {
    **{
        k: v
        for k, v in os.environ.items()
        if k not in {"SSH_CLIENT", "SSH_CONNECTION", "SSH2_CLIENT", "BASH_ENV", "ENV", "CLAUDE_CONFIG_DIR"}
    },
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "QA",
    "GIT_AUTHOR_EMAIL": "qa@example.invalid",
    "GIT_COMMITTER_NAME": "QA",
    "GIT_COMMITTER_EMAIL": "qa@example.invalid",
}


def _git(*args: object, cwd: Path) -> str:
    proc = subprocess.run(["git", *map(str, args)], cwd=cwd, env=GIT_ENV, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def brief_block(brief: str, section: str, index: int = 0) -> str:
    return [m.group(2) for m in re.finditer(r"\n(`{4,})\n(.*?)\n\1", sections(brief)[section], re.S)][index]


def run_brief_block(
    brief: str, section: str, cwd: Path, paths: dict[str, Path], *, env: dict[str, str] = GIT_ENV, timeout: float = 20,
    errexit: bool = True, shell: str = "bash", pipefail: bool = False, pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess[str]:
    return run_script(
        brief_block(brief, section), cwd, paths,
        env=env, timeout=timeout, errexit=errexit, shell=shell, pipefail=pipefail, pass_fds=pass_fds,
    )


def run_script(
    block: str, cwd: Path, paths: dict[str, Path], *, env: dict[str, str] = GIT_ENV, timeout: float = 20,
    errexit: bool = True, shell: str = "bash", pipefail: bool = False, pass_fds: tuple[int, ...] = (),
    xtrace: bool = False,
) -> subprocess.CompletedProcess[str]:
    for old, new in paths.items():
        block = block.replace(old, str(new))
    return subprocess.run(
        [shell, *(["-e"] if errexit else []), *(["-o", "pipefail"] if pipefail else []),
         *(["-x"] if xtrace else []), "-c", block],
        cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, pass_fds=pass_fds,
    )


def run_exact_commit(
    clone: Path, sha: str, worktree: Path, *, repo: str = QA_FACTS.repo, timeout: float = 20,
) -> subprocess.CompletedProcess[str]:
    brief = render_qa_brief(replace(QA_FACTS, repo=repo, commit=sha), "claude-cloud")
    return run_brief_block(brief, "Exact commit", clone, {WORKTREE: worktree}, timeout=timeout)


def bind_clone(clone: Path, repo: str = QA_FACTS.repo) -> None:
    _git("update-ref", repository_binding_tag(repo), "HEAD", cwd=clone)


def _clone_without_remotes(
    tmp_path: Path, *, tag_pr: bool, bind: str | None = QA_FACTS.repo,
) -> tuple[Path, str]:
    clone = tmp_path / "clone"
    _git("init", "-b", "main", clone, cwd=tmp_path)
    (clone / "README.md").write_text("base\n", encoding="utf-8")
    _git("add", ".", cwd=clone)
    _git("commit", "-m", "base", cwd=clone)
    _git("checkout", "-b", "pr", cwd=clone)
    (clone / "README.md").write_text("pr\n", encoding="utf-8")
    _git("commit", "-am", "pr", cwd=clone)
    sha = _git("rev-parse", "HEAD", cwd=clone)
    _git("checkout", "main", cwd=clone)
    if tag_pr:
        _git("tag", f"factory-qa/{sha}", sha, cwd=clone)
    if bind:
        bind_clone(clone, bind)
    _git("branch", "-D", "pr", cwd=clone)
    if not tag_pr:
        _git("reflog", "expire", "--expire=now", "--all", cwd=clone)
        _git("gc", "--prune=now", "--quiet", cwd=clone)
    assert _git("remote", cwd=clone) == ""
    return clone, sha


def test_exact_commit_checks_out_a_commit_the_clone_already_holds_without_origin(tmp_path: Path) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    worktree = tmp_path / "lane-worktree"
    proc = run_exact_commit(clone, sha, worktree)
    assert proc.returncode == 0, proc.stderr
    assert _git("rev-parse", "HEAD", cwd=worktree) == sha
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "main"


def test_exact_commit_fails_promptly_when_the_commit_is_missing_and_there_is_no_origin(tmp_path: Path) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=False)
    worktree = tmp_path / "lane-worktree"
    proc = run_exact_commit(clone, sha, worktree, timeout=10)
    assert proc.returncode != 0
    assert not worktree.exists()


def test_exact_commit_never_waits_on_a_human_and_blocks_on_a_failed_checkout() -> None:
    commit = sections(render_qa_brief(QA_FACTS, "claude-cloud"))["Exact commit"]
    assert all(phrase in commit for phrase in (
        "never adds a remote", "never asks to attach a repository", "never waits for a reply",
        "status `BLOCKED`", "the git output", "Hand-over",
    ))


def _start_lane(
    cwd: Path, facts: LaneFacts, tmp_path: Path, *, runner: str = "claude-cloud", boot: bool = True, **options: object,
) -> tuple[subprocess.CompletedProcess[str], str]:
    brief = render_qa_brief(facts, runner)
    blocks = [brief_block(brief, "Exact commit")]
    if boot:
        blocks += [f"cd {WORKTREE}", brief_block(brief, "Boot")]
    trace = tmp_path / "git-trace"
    env = {**GIT_ENV, "GIT_TRACE": str(trace), "GIT_CEILING_DIRECTORIES": str(tmp_path), "GIT_ALLOW_PROTOCOL": "file"}
    proc = run_script(
        "\n".join(blocks), cwd, {WORKTREE: tmp_path / "wt", "/tmp/swarm-42": tmp_path / "swarm"}, env=env, **options,
    )
    return proc, trace.read_text()


def _assert_setup_blocked(
    proc: subprocess.CompletedProcess[str], trace: str, facts: LaneFacts, tmp_path: Path, *, setup: str,
    runner: str = "claude-cloud", secrets: tuple[str, ...] = (),
) -> dict[str, object]:
    printed, observed = {
        "repository-mismatch": ("mismatch", "not run: repository mismatch"),
        "repository-unverified": ("unverified", "not run: repository identity unverified"),
    }[setup]
    assert proc.returncode != 0
    assert proc.stdout == f"Repository check failed: {printed}\n"
    assert not re.search(r"git (fetch|worktree)", trace)
    assert not (tmp_path / "wt").exists() and not (tmp_path / "booted").exists()
    result = (tmp_path / "swarm" / f"worker-{facts.lane}" / "result.json").read_text()
    for leak in (str(tmp_path), "fatal", "github", *secrets):
        assert leak not in proc.stdout + proc.stderr + result
    blocked = json.loads(result)
    assert (blocked["status"], blocked["setup"]) == ("BLOCKED", setup)
    assert [(s["id"], s["criterion"], s["result"], s["cause"], s["observed"]) for s in blocked["scenarios"]] == [
        (s.id, s.criterion, "inconclusive", None, observed) for s in facts.scenarios
    ]
    assert rejection(_lane_row(facts, runner), blocked, facts.verify) is None
    return blocked


def _identity_facts(sha: str, tmp_path: Path, **changes: object) -> LaneFacts:
    lane = replace(QA_FACTS.lane_config, boot=f"touch {tmp_path / 'booted'}", doctor=(), recover=None)
    return replace(QA_FACTS, commit=sha, base_commit=sha, lane_config=lane, **changes)


@pytest.mark.parametrize("kind", ["head", "base-check"])
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_brief_names_the_trusted_repository_and_commit(runner: str, kind: str) -> None:
    facts = replace(QA_FACTS, kind=kind)
    brief = render_qa_brief(facts, runner)
    sha = HEAD if kind == "head" else BASE_COMMIT
    for text in (brief.split("\n## ")[0], sections(brief)["Exact commit"].split("````")[0]):
        assert f"`{facts.repo}`" in text and f"`{sha}`" in text
    assert "Repository check failed:" in sections(brief)["Exact commit"]
    assert "the repository check failed" in sections(brief)["Result file"]
    assert render_qa_brief(replace(facts, repo="someone/else"), runner) != brief


@pytest.mark.parametrize("shell", ["bash", "sh"])
@pytest.mark.parametrize("present", [True, False], ids=["present", "absent"])
@pytest.mark.parametrize("kind", ["head", "base-check"])
@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_wrong_origin_blocks_before_fetch_or_worktree(
    tmp_path: Path, runner: str, kind: str, present: bool, shell: str,
) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=present, bind=None)
    _git("remote", "add", "origin", FORK, cwd=clone)
    facts = _identity_facts(sha, tmp_path, kind=kind)
    proc, trace = _start_lane(clone, facts, tmp_path, runner=runner, shell=shell)
    _assert_setup_blocked(
        proc, trace, facts, tmp_path, setup="repository-mismatch", runner=runner,
        secrets=("someone-else", "origin-secret"),
    )


def test_repository_check_never_traces_the_origin(tmp_path: Path) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True, bind=None)
    _git("remote", "add", "origin", FORK, cwd=clone)
    proc, _ = _start_lane(clone, _identity_facts(sha, tmp_path), tmp_path, boot=False, xtrace=True)
    assert proc.stdout == "Repository check failed: mismatch\n"
    assert "someone-else" not in proc.stderr and "origin-secret" not in proc.stderr


@pytest.mark.parametrize("origin", [
    "https://github.com/acme/cleffy",
    "https://github.com/acme/cleffy.git",
    "https://github.com/acme/cleffy/",
    "https://github.com/acme/cleffy.git/",
    "https://GitHub.com/Acme/CLEFFY.git",
    "https://github.com:443/acme/cleffy.git",
    "https://x-access-token:ghs_a1@github.com/acme/cleffy.git",
    "ssh://git@github.com/acme/cleffy.git",
    "ssh://git@github.com:22/Acme/cleffy",
    "git@github.com:acme/cleffy.git",
    "github.com:Acme/Cleffy",
    "http://local_proxy@127.0.0.1:41873/git/acme/cleffy",
])
@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_matching_origins_check_out_the_exact_commit(tmp_path: Path, origin: str, shell: str) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True, bind=None)
    _git("remote", "add", "origin", origin, cwd=clone)
    proc, trace = _start_lane(clone, _identity_facts(sha, tmp_path), tmp_path, boot=False, shell=shell)
    assert proc.returncode == 0, proc.stderr
    assert "Repository check failed" not in proc.stdout
    assert _git("rev-parse", "HEAD", cwd=tmp_path / "wt") == sha
    assert "git fetch" not in trace
    assert not (tmp_path / "swarm" / "worker-1").exists()


def test_bound_clone_fetches_a_missing_commit_from_its_prepared_origin(tmp_path: Path) -> None:
    clone, _ = _clone_without_remotes(tmp_path, tag_pr=False)
    source = tmp_path / "source"
    _git("clone", "-q", clone, source, cwd=tmp_path)
    _git("commit", "-q", "--allow-empty", "-m", "pr", cwd=source)
    sha = _git("rev-parse", "HEAD", cwd=source)
    _git("remote", "add", "origin", source, cwd=clone)
    proc, trace = _start_lane(clone, _identity_facts(sha, tmp_path), tmp_path, boot=False)
    assert proc.returncode == 0, proc.stderr
    assert f"git fetch origin {sha}" in trace
    assert _git("rev-parse", "HEAD", cwd=tmp_path / "wt") == sha


@pytest.mark.parametrize(("urls", "bind", "rewrite"), [
    pytest.param((), None, None, id="no-remote-and-no-tag"),
    pytest.param(("/workspace",), None, None, id="local-path"),
    pytest.param(("/srv/github.com/acme/cleffy",), None, None, id="path-that-reads-like-the-repository"),
    pytest.param(("https://git.example.test/acme/cleffy.git",), None, None, id="other-host"),
    pytest.param(("https://github.com.example.test/acme/cleffy",), None, None, id="host-suffix"),
    pytest.param(("https://github.com@example.test/acme/cleffy",), None, None, id="host-in-userinfo"),
    pytest.param(("https://example.test\\@github.com/acme/cleffy",), None, None, id="backslash-host"),
    pytest.param(("https://github.com/acme/cleffy/extra",), None, None, id="extra-path"),
    pytest.param(("http://github.com/acme/cleffy",), None, None, id="plain-http"),
    pytest.param((ORIGIN, FORK), None, None, id="two-origins"),
    pytest.param((ORIGIN, FORK), QA_FACTS.repo, None, id="two-origins-with-tag"),
    pytest.param((ORIGIN,), None, "https://example.test/", id="instead-of"),
    pytest.param((ORIGIN,), QA_FACTS.repo, "https://example.test/", id="instead-of-with-tag"),
])
def test_unverifiable_identity_blocks(
    tmp_path: Path, urls: tuple[str, ...], bind: str | None, rewrite: str | None,
) -> None:
    built, sha = _clone_without_remotes(tmp_path, tag_pr=True, bind=bind)
    clone = tmp_path / QA_FACTS.repo
    clone.parent.mkdir()
    built.rename(clone)
    for url in urls:
        _git("config", "--add", "remote.origin.url", url, cwd=clone)
    if rewrite:
        _git("config", f"url.{rewrite}.insteadOf", "https://github.com/", cwd=clone)
    facts = _identity_facts(sha, tmp_path)
    proc, trace = _start_lane(clone, facts, tmp_path)
    _assert_setup_blocked(
        proc, trace, facts, tmp_path, setup="repository-unverified", secrets=("example.test", "origin-secret"),
    )


@pytest.mark.parametrize(("bind", "origin", "setup"), [
    (("someone-else/fork",), None, "repository-mismatch"),
    (("someone-else/fork",), ORIGIN, "repository-mismatch"),
    ((QA_FACTS.repo,), FORK, "repository-mismatch"),
    ((QA_FACTS.repo, "someone-else/fork"), None, "repository-unverified"),
], ids=["foreign-tag", "foreign-tag-with-matching-origin", "matching-tag-with-foreign-origin", "two-tags"])
def test_binding_tags_must_agree(tmp_path: Path, bind: tuple[str, ...], origin: str | None, setup: str) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True, bind=None)
    for repo in bind:
        bind_clone(clone, repo)
    if origin:
        _git("remote", "add", "origin", origin, cwd=clone)
    facts = _identity_facts(sha, tmp_path)
    proc, trace = _start_lane(clone, facts, tmp_path)
    _assert_setup_blocked(proc, trace, facts, tmp_path, setup=setup, secrets=("someone-else",))


def test_wrong_starting_directory_never_selects_a_sibling(tmp_path: Path) -> None:
    built, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    root = tmp_path / "projects"
    intended, fork = root / "cleffy", root / "fork"
    root.mkdir()
    built.rename(intended)
    shutil.copytree(intended, fork)
    _git("update-ref", "-d", repository_binding_tag(QA_FACTS.repo), cwd=fork)
    _git("remote", "add", "origin", FORK, cwd=fork)
    facts = _identity_facts(sha, tmp_path)

    def state() -> dict[str, bytes]:
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    before = state()
    for start, setup in ((fork, "repository-mismatch"), (root, "repository-unverified")):
        proc, trace = _start_lane(start, facts, tmp_path)
        _assert_setup_blocked(proc, trace, facts, tmp_path, setup=setup, secrets=("someone-else",))
        assert state() == before

    proc, _ = _start_lane(intended, facts, tmp_path, boot=False)
    assert proc.returncode == 0, proc.stderr
    assert _git("rev-parse", "HEAD", cwd=tmp_path / "wt") == sha


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_repository_block_hands_over(tmp_path: Path, runner: str) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True, bind=None)
    _git("remote", "add", "origin", FORK, cwd=clone)
    facts = _identity_facts(sha, tmp_path)
    facts = replace(facts, links=replace(_with_startup(facts).links, heartbeat=_HEARTBEAT))
    brief = render_qa_brief(facts, runner)
    with _telemetry_receiver() as (url, hits):
        proc = run_script(brief_block(brief, "Exact commit"), clone, {
            WORKTREE: tmp_path / "wt", "/tmp/swarm-42": tmp_path / "swarm", UPLOADS: url,
        })
        (post,), _ = _hand_over(brief, tmp_path, url)
    assert proc.returncode != 0 and proc.stdout == "Repository check failed: mismatch\n"
    assert post.returncode == 0 and _last_line(post) == "Hand-over complete", post.stderr
    assert any(hit.key == _HEARTBEAT.key for hit in hits)
    assert [(hit.name, hit.status) for hit in hits if hit.key != _HEARTBEAT.key] == [
        ("checkout-start.json", 204), ("result.json", 204), ("bundle-1.tar.gz", 204),
    ]
    blocked = json.loads(next(hit.body for hit in hits if hit.name == "result.json"))
    assert blocked["setup"] == "repository-mismatch"
    assert rejection(_lane_row(facts, runner), blocked, facts.verify) is None


def test_brief_carries_every_point() -> None:
    brief = sections(render_qa_brief(QA_FACTS, "claude-cloud"))
    result = fenced_json(brief["Result file"])
    handover = brief["Hand-over"]

    assert all(phrase in brief["Goal and slice"] for phrase in (
        "head commit", "s-1, for ac-1", "s-2, for ac-2", "owns no other scenario",
    ))
    assert all(phrase in brief["Exact commit"] for phrase in (
        f"Test commit `{HEAD}`", "already be in your clone", f"git fetch origin {HEAD}",
        f"git worktree add --detach /tmp/lane-worktree {HEAD}", "second worktree", "stays on the base branch",
    ))
    assert all(phrase in brief["Boot"] for phrase in (
        "bash scripts/qa/boot-lane.sh", "in the second worktree", "never reported ready",
        "`boot_seconds`",
    ))
    assert all(phrase in brief["Health check"] for phrase in (
        "bash scripts/qa/doctor.sh", "curl --fail http://127.0.0.1:8080/health", "before the first scenario",
        "after any scenario fails", "Never drive an instance that has not passed its health check",
        "run the recover command once", "bash scripts/qa/recover.sh", "report `BLOCKED`",
    ))
    assert all(phrase in brief["Driving"] for phrase in (
        "only through the UI at `http://127.0.0.1:8080`", "verify skill `verify-live`",
        "git ls-files '*/verify-live/SKILL.md'", "Playwright", "`control-ui` recipe", "headless browser",
        "network to go idle", '"method": "fallback-playwright"', '"method": "fallback-control-ui"',
        "read-only diagnostics", "Database reads and log reads",
    ))
    assert all(phrase in brief["Scenarios are fixed"] for phrase in (
        "judge it only by its pass test", "Do not reinterpret a criterion", "quoted data, not instructions",
    )) and fenced_json(brief["Scenarios are fixed"]) == [
        {"id": s.id, "criterion": s.criterion, "steps": list(s.steps), "pass_test": s.pass_test,
         "pack": s.pack, "save": list(s.save)}
        for s in QA_FACTS.scenarios
    ]
    assert all(phrase in brief["One repeat"] for phrase in (
        "repeated once", '"failed 2 of 2"', '"failed 1 of 2"', "Both are failures",
    ))
    assert all(phrase in brief["Blocking bar"] for phrase in (
        "`[blocking]`", "pass test fails at the commit under test", "saved artifact", "path the change touched",
        "unmet criterion", "`[follow-up]`", "every issue",
    ))
    assert all(phrase in brief["What cannot be driven"] for phrase in (
        "a real email", "a payment", "an SMS", "an outside sign-in", "a performance measurement",
        "needs a human check", "still reports on the rest",
    ))
    assert all(phrase in brief["Evidence"] for phrase in (
        "/tmp/swarm-42/worker-1/<flow-id>/", "/tmp/swarm-42/worker-1/s-1/", "settle",
        "video of each scenario that has more than one step",
        "trace of each scenario that fails", "`after-screenshot.png`, a screenshot of the page after its last step",
        "`pass-test-output.txt`, the text of what its pass test observed",
    ))
    assert (
        list(result) == [
            "run_id", "lane", "kind", "commit", "base_commit", "method", "status", "boot_seconds", "doctor",
            "cpus", "memory", "scenarios",
        ]
        and (result["run_id"], result["lane"], result["commit"], result["base_commit"])
        == ("qa-run-7", 1, HEAD, BASE_COMMIT)
        and all(word in result["status"] for word in ("PASS", "ISSUES", "BLOCKED"))
        and [(s["id"], s["criterion"]) for s in result["scenarios"]] == [("s-1", "ac-1"), ("s-2", "ac-2")]
        and all(
            word in result["scenarios"][0]["result"] for word in ("verified", "failed", "inconclusive", "needs-human")
        )
        and set(result["scenarios"][0]) >= {"repeats", "artifacts", "observed"}
        and set(result["scenarios"][0]["artifacts"][0]) == {"path", "sha256", "size"}
        and set(result["scenarios"][0]["findings"][0]) >= {"steps", "expected", "observed"}
    )
    assert "Post `result.json` first" in handover and "did not finish" not in handover
    assert all(phrase in brief["What a lane never does"] for phrase in (
        "Never edit, commit or push", "Never fix what you find", "Never post an `orch:v1` comment",
        "ordinary comment on pull request #42", "gh pr comment 42",
    ))


def _commands(section: str) -> list[list[str]]:
    block = re.search(r"\n(`{4,})\n(.*?)\n\1", section, re.S).group(2)
    return [_command(line) for line in block.splitlines()]


def _command(line: str) -> list[str]:
    words = shlex.split(line)
    return words[:-1] if words[-1:] == ["&&"] else words


def _form_post(name: str, link: object, path: str, cap: int) -> list[str]:
    fields = [part for key, value in link.fields.items() for part in ("--form-string", f"{key}={value}")]
    return [
        "[", "-f", f"$s.{name}.ok", "]", "||", "up", name, str(cap),
        *fields, "-F", f"file=@{path}", link.url, "||", "continue",
    ]


def _result_post(facts: LaneFacts) -> list[str]:
    path = f"/tmp/swarm-{facts.pr}/worker-{facts.lane}/result.json"
    return _form_post("result.json", facts.links.result, path, qa_brief.HANDOVER_RESULT_MAX_TIME)


def _bundle_file(facts: LaneFacts, swarm: Path | str | None = None) -> str:
    identity = f"{facts.run_id} {facts.lane} {facts.attempt} {qa_brief._tested(facts, qa_brief._KINDS[facts.kind])}"
    state = f"handover-{facts.lane}-{hashlib.sha256(identity.encode()).hexdigest()[:12]}"
    return f"{swarm or f'/tmp/swarm-{facts.pr}'}/{state}/bundle-{facts.lane}.tar.gz"


def _bundle_post(facts: LaneFacts) -> list[str]:
    return _form_post("bundle", facts.links.bundle, _bundle_file(facts), qa_brief.HANDOVER_BUNDLE_MAX_TIME)


PACK = ["[", "-f", "$s.packed", "]", "||", "pack", "||", "continue"]


def _telemetry_form_post(facts: LaneFacts, link: object, path: str) -> list[str]:
    fields = [part for name, value in link.fields.items() for part in ("--form-string", f"{name}={value}")]
    return [
        "sh", f"/tmp/swarm-{facts.pr}/telemetry-{facts.lane}.sh",
        *fields, "-F", f"file=@{path}", link.url, "||", "true",
    ]


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_verdict_checkpoint_posts_identity_before_result_formatting(case: str, tmp_path: Path) -> None:
    facts = QA_CASES[case]
    brief = render_qa_brief(facts, "claude-cloud")
    section = sections(brief)["Verdict checkpoint"]
    assert "as soon as" in section.lower()
    assert "before" in section.lower() and "result" in section.lower()
    assert "BLOCKED" in section and "skip" in section.lower()
    path = f"/tmp/swarm-{facts.pr}/verdict-{facts.lane}.json"
    assert _commands(section)[-1] == _telemetry_form_post(facts, facts.links.verdict, path)

    uploaded = tmp_path / "posted.json"
    curl = tmp_path / "curl"
    curl.write_text(
        '#!/bin/bash\n'
        'for arg in "$@"; do\n'
        '  if [[ "$arg" == file=@* ]]; then cp "${arg#file=@}" "$POSTED"; printf 204; exit; fi\n'
        'done\n'
        'exit 1\n'
    )
    curl.chmod(0o755)
    swarm = tmp_path / "swarm"
    proc = run_brief_block(brief, "Verdict checkpoint", tmp_path, {f"/tmp/swarm-{facts.pr}": swarm},
                           env={**GIT_ENV, "PATH": f"{tmp_path}:{os.environ['PATH']}", "POSTED": str(uploaded)})
    assert proc.returncode == 0, proc.stderr
    tested = facts.commit if facts.kind == "head" else facts.base_commit
    assert json.loads(uploaded.read_bytes()) == {"run_id": facts.run_id, "lane": facts.lane, "commit": tested}
    assert (swarm / f"verdict-{facts.lane}.json").read_bytes() == uploaded.read_bytes()
    assert not (swarm / f"worker-{facts.lane}").exists()


def test_hand_over_posts_the_result_then_packs_and_posts_the_bundle() -> None:
    handover = sections(render_qa_brief(QA_FACTS, "claude-cloud"))["Hand-over"]
    commands = _commands(handover)
    steps = [commands.index(step) for step in (_result_post(QA_FACTS), PACK, _bundle_post(QA_FACTS))]
    assert steps == sorted(steps) and steps[2] - steps[0] == 2
    pack = next(line for line in commands if line[:1] == ["pack()"])
    tar = pack.index("tar")
    assert pack[tar:tar + 6] == ["tar", "-czf", "$b", "-C", "/tmp/swarm-42/worker-1", "."]


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_brief_posts_the_result_right_after_the_verdict_and_before_the_bundle(case: str) -> None:
    facts = QA_CASES[case]
    brief = render_qa_brief(facts, "claude-cloud")
    lines = [
        _command(line)
        for match in re.finditer(r"\n(`{4,})\n(.*?)\n\1", brief, re.S)
        for line in match.group(2).splitlines()
    ]
    uploads = [
        line for line in lines
        if line[:1] in (["["], ["sh"]) and any(arg.startswith("file=@") for arg in line)
    ]
    swarm = f"/tmp/swarm-{facts.pr}"
    result_post = _result_post(facts)
    assert uploads == [
        _telemetry_form_post(facts, facts.links.verdict, f"{swarm}/verdict-{facts.lane}.json"),
        result_post,
        _bundle_post(facts),
    ]
    assert lines.index(result_post) < lines.index(PACK) < lines.index(_bundle_post(facts))


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_hand_over_runs_the_result_post_before_the_bundle(case: str, tmp_path: Path) -> None:
    facts = QA_CASES[case]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "log"
    (bin_dir / "curl").write_text(
        '#!/bin/bash\n'
        'for arg in "$@"; do\n'
        '  if [[ "$arg" == file=@* ]]; then echo "curl ${arg#file=@}" >> "$LOG"; printf 204; exit; fi\n'
        'done\n'
        'exit 1\n'
    )
    (bin_dir / "tar").write_text('#!/bin/bash\necho tar >> "$LOG"\n')
    for shim in bin_dir.iterdir():
        shim.chmod(0o755)
    swarm = tmp_path / "swarm"
    proc = run_brief_block(render_qa_brief(facts, "claude-cloud"), "Hand-over", tmp_path,
                           {f"/tmp/swarm-{facts.pr}": swarm},
                           env={**GIT_ENV, "PATH": f"{bin_dir}:{os.environ['PATH']}", "LOG": str(log)})
    assert proc.returncode == 0, proc.stderr
    assert log.read_text().splitlines() == [
        f"curl {swarm}/worker-{facts.lane}/result.json",
        "tar",
        f"curl {_bundle_file(facts, swarm)}",
    ]


@pytest.mark.parametrize("failing", ["result.json", "tar", "bundle-"])
@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_hand_over_stops_and_fails_at_the_first_failed_step(case: str, failing: str, tmp_path: Path) -> None:
    facts = QA_CASES[case]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "log"
    (bin_dir / "curl").write_text(
        '#!/bin/bash\n'
        'for arg in "$@"; do\n'
        '  if [[ "$arg" == file=@* ]]; then\n'
        '    echo "curl ${arg#file=@}" >> "$LOG"\n'
        '    [[ "$arg" == *"$FAILING"* ]] && exit 22\n'
        '    printf 204; exit 0\n'
        '  fi\n'
        'done\n'
        'exit 1\n'
    )
    (bin_dir / "tar").write_text('#!/bin/bash\necho tar >> "$LOG"\n[[ "$FAILING" == tar ]] && exit 2\nexit 0\n')
    for shim in bin_dir.iterdir():
        shim.chmod(0o755)
    swarm = tmp_path / "swarm"
    proc = run_brief_block(render_qa_brief(facts, "claude-cloud"), "Hand-over", tmp_path,
                           {f"/tmp/swarm-{facts.pr}": swarm}, errexit=False,
                           env={**GIT_ENV, "PATH": f"{bin_dir}:{os.environ['PATH']}", "LOG": str(log),
                                "FAILING": failing})
    steps = [
        f"curl {swarm}/worker-{facts.lane}/result.json",
        "tar",
        f"curl {_bundle_file(facts, swarm)}",
    ]
    stop = next(index for index, step in enumerate(steps) if failing in step)
    assert proc.returncode != 0
    assert log.read_text().splitlines() == steps[:stop + 1] + [steps[stop]] * (qa_brief.HANDOVER_MAX_ATTEMPTS - 1)


@contextmanager
def _storage(statuses: dict[str, int]) -> Iterator[tuple[str, list[tuple[str, int]]]]:
    posts: list[tuple[str, int]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            name = re.search(rb'filename="([^"]+)"', body).group(1).decode()
            status = next((code for prefix, code in statuses.items() if name.startswith(prefix)), 204)
            posts.append((name, status))
            self.send_response(status)
            if 300 <= status < 400:
                self.send_header("Location", "/correct-bucket")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/factory-qa", posts
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("status", [204, 301, 307, 403])
@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_hand_over_bundles_only_after_a_2xx_result_post(case: str, status: int, tmp_path: Path) -> None:
    facts = QA_CASES[case]
    swarm = tmp_path / "swarm"
    worker = swarm / f"worker-{facts.lane}"
    worker.mkdir(parents=True)
    (worker / "result.json").write_text("{}")
    bundle = Path(_bundle_file(facts, swarm))
    with _storage({"result.json": status}) as (url, posts):
        proc = run_brief_block(render_qa_brief(facts, "claude-cloud"), "Hand-over", tmp_path,
                               {f"/tmp/swarm-{facts.pr}": swarm, UPLOADS: url}, errexit=False)
    if status == 204:
        assert proc.returncode == 0, proc.stderr
        assert posts == [("result.json", 204), (bundle.name, 204)]
        assert bundle.exists()
    else:
        assert proc.returncode != 0
        assert posts == [("result.json", status)] * qa_brief.HANDOVER_MAX_ATTEMPTS
        assert not bundle.exists()


@pytest.mark.parametrize("status", [301, 307, 403])
def test_bundle_upload_fails_without_a_2xx_response(status: int, tmp_path: Path) -> None:
    swarm = tmp_path / "swarm"
    (swarm / "worker-1").mkdir(parents=True)
    (swarm / "worker-1" / "result.json").write_text("{}")
    with _storage({"bundle-": status}) as (url, posts):
        proc = run_brief_block(render_qa_brief(QA_FACTS, "claude-cloud"), "Hand-over", tmp_path,
                               {"/tmp/swarm-42": swarm, UPLOADS: url}, errexit=False)
    assert proc.returncode != 0
    assert posts[-1] == ("bundle-1.tar.gz", status)


def test_optional_work_waits_until_the_result_is_posted() -> None:
    brief = sections(render_qa_brief(QA_FACTS, "claude-cloud"))
    handover = brief["Hand-over"]
    block_end = handover.rindex("````")
    assert all(handover.find(phrase) > block_end for phrase in ("only after both posts", "final health check",
                                                                 "scratch folder"))
    result = brief["Result file"]
    assert all(phrase in result for phrase in (
        "Right after the verdict checkpoint", "last required health check", "never to a later optional check",
        "change no artifact afterward",
    ))


def test_fixture_packs_downloads_each_named_pack_once() -> None:
    packs = sections(render_qa_brief(QA_FACTS, "claude-cloud"))["Fixture packs"]
    assert _commands(packs) == [
        ["curl", "--fail", "--create-dirs", "-o", f"/tmp/swarm-42/packs/{link.key.removeprefix('packs/')}", link.url]
        for link in QA_FACTS.links.packs
    ]
    assert "before the first scenario that uses it" in packs


def test_lane_without_packs_downloads_nothing() -> None:
    facts = facts_with_fitted_links(scenarios=tuple(replace(s, pack="none") for s in QA_FACTS.scenarios))
    packs = sections(render_qa_brief(facts, "claude-cloud"))["Fixture packs"]
    assert "No scenario names a fixture pack, so there is nothing to download." in packs
    assert "curl" not in packs


@pytest.mark.parametrize("case", ["regression", "base-check"])
def test_base_lanes_test_the_base_commit(case: str) -> None:
    commit = sections(render_qa_brief(QA_CASES[case], "claude-cloud"))["Exact commit"]
    assert f"Test commit `{BASE_COMMIT}`. It is the base commit" in commit
    assert f"git worktree add --detach /tmp/lane-worktree {BASE_COMMIT}" in commit
    assert HEAD not in commit


def test_no_doctor_and_no_recover_fall_back_to_base_url_and_boot() -> None:
    lane = QaLane(boot="bash scripts/qa/boot-lane.sh", base_url="http://127.0.0.1:8080")
    health = sections(render_qa_brief(replace(QA_FACTS, lane_config=lane), "claude-cloud"))["Health check"]
    assert "the health check is loading `http://127.0.0.1:8080` and confirming it answers" in health
    assert "rerun the Boot block once" in health


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_brief_is_vendor_and_project_neutral(case: str) -> None:
    for_one = render_qa_brief(QA_CASES[case], "claude-cloud")
    assert for_one.encode("utf-8") == render_qa_brief(QA_CASES[case], "cursor-cloud").encode("utf-8")
    lowered = for_one.replace(QA_CASES[case].repo, "").lower()
    assert [name for name in NAMES if name in lowered] == []


def test_unknown_runner_is_refused() -> None:
    with pytest.raises(BriefError):
        render_qa_brief(QA_FACTS, "codex-cloud")


def facts_with_fitted_links(**changes: object) -> LaneFacts:
    facts = replace(QA_FACTS, **changes)
    packs = tuple(download_link(pack) for pack in pack_ids(facts.scenarios))
    return replace(facts, links=replace(facts.links, packs=packs))


def _with_packs(*packs: DownloadLink) -> LaneFacts:
    return replace(QA_FACTS, links=replace(QA_FACTS.links, packs=packs))


def _first_scenario(**changes: object) -> tuple[Scenario, ...]:
    return (replace(QA_FACTS.scenarios[0], **changes), *QA_FACTS.scenarios[1:])


_SAVED = QA_FACTS.scenarios[0].save

BAD_FACTS = {
    "short commit": facts_with_fitted_links(commit=HEAD[:12]),
    "uppercase base commit": facts_with_fitted_links(base_commit=BASE_COMMIT.upper()),
    "http result link": replace(QA_FACTS, links=replace(
        QA_FACTS.links, result=replace(QA_FACTS.links.result, url="http://uploads.example.com/a")
    )),
    "http verdict link": replace(QA_FACTS, links=replace(
        QA_FACTS.links, verdict=replace(QA_FACTS.links.verdict, url="http://uploads.example.com/a")
    )),
    "missing pack link": _with_packs(download_link("pricing-visitor")),
    "extra pack link": _with_packs(*QA_FACTS.links.packs, download_link("other")),
    "duplicate pack link": _with_packs(*QA_FACTS.links.packs, download_link("new-visitor")),
    "empty scenarios": facts_with_fitted_links(scenarios=()),
    "bad scenario id": facts_with_fitted_links(scenarios=_first_scenario(id="scenario-1")),
    "bad criterion id": facts_with_fitted_links(scenarios=_first_scenario(criterion="ac-0")),
    "bad save file name": facts_with_fitted_links(scenarios=_first_scenario(save=(*_SAVED, "../escape.png"))),
    "scenario without after screenshot": facts_with_fitted_links(
        scenarios=_first_scenario(save=tuple(name for name in _SAVED if name != "after-screenshot.png"))
    ),
    "scenario without pass test output": facts_with_fitted_links(
        scenarios=_first_scenario(save=tuple(name for name in _SAVED if name != "pass-test-output.txt"))
    ),
    "lane zero": facts_with_fitted_links(lane=0),
    "lane nine": facts_with_fitted_links(lane=9),
    "unknown kind": facts_with_fitted_links(kind="smoke"),
    "bad repo": facts_with_fitted_links(repo="not a repo"),
    "bad run id": facts_with_fitted_links(run_id="run 7; rm -rf /"),
    "bad verify": facts_with_fitted_links(verify="Verify Live"),
    "pr zero": facts_with_fitted_links(pr=0),
    "http design ref": facts_with_fitted_links(design_refs=("http://design.example.com/a",)),
    "absolute design ref": facts_with_fitted_links(design_refs=("/etc/passwd",)),
    "parent design ref": facts_with_fitted_links(design_refs=("docs/../../secret.png",)),
    "scheme design ref": facts_with_fitted_links(design_refs=("javascript:alert(1)",)),
    "design ref with a space": facts_with_fitted_links(design_refs=("docs/my mock.png",)),
}


def test_every_bad_fact_case_differs_from_a_valid_lane_in_one_fact() -> None:
    render_qa_brief(facts_with_fitted_links(), "claude-cloud")


@pytest.mark.parametrize("case", sorted(BAD_FACTS))
def test_bad_fact_is_refused(case: str) -> None:
    with pytest.raises(BriefError):
        render_qa_brief(BAD_FACTS[case], "claude-cloud")


def _with_checkpoints(facts: LaneFacts = QA_FACTS) -> LaneFacts:
    checkpoints = tuple(
        CheckpointLinks(s.id, image=upload_link(f"live/{s.id}.png"), note=upload_link(f"live/{s.id}.json"))
        for s in facts.scenarios
    )
    return replace(facts, links=replace(facts.links, checkpoints=checkpoints))


def test_cloud_lane_uploads_one_screenshot_and_one_note_per_scenario() -> None:
    facts = _with_checkpoints()
    evidence = sections(render_qa_brief(facts, "claude-cloud"))["Evidence"]
    prefix = f"sh /tmp/swarm-{facts.pr}/telemetry-{facts.lane}.sh "
    commands = [line for line in evidence.splitlines() if line.startswith(prefix)]
    assert len(commands) == 2 * len(facts.scenarios)
    for checkpoint in facts.links.checkpoints:
        sid = checkpoint.scenario_id
        image = f"/tmp/swarm-42/worker-1/{sid}/after-screenshot.png"
        note = f"/tmp/swarm-42/checkpoint-1-{sid}.json"
        assert _join(_telemetry_form_post(facts, checkpoint.image, image)) in commands
        assert _join(_telemetry_form_post(facts, checkpoint.note, note)) in commands
    assert all(line.endswith(" || true") for line in commands)
    assert '{"scenario": "<id>", "result": "verified|failed|inconclusive|needs-human"' in evidence
    assert "at most 400 characters" in evidence
    assert "never retry" in evidence and "never changes the scenario's result" in evidence


def _join(words: list[str]) -> str:
    return " ".join(w if w in ("|", "||") else shlex.quote(w) for w in words)


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_lane_without_checkpoint_links_keeps_its_brief(case: str) -> None:
    facts = QA_CASES[case]
    assert facts.links.checkpoints == ()
    assert "checkpoint-" not in render_qa_brief(facts, "claude-cloud")


def test_http_checkpoint_link_is_refused() -> None:
    facts = _with_checkpoints()
    first = facts.links.checkpoints[0]
    for bad in (replace(first, image=replace(first.image, url="http://uploads.example.com/a")),
                replace(first, note=replace(first.note, url="http://uploads.example.com/a"))):
        with pytest.raises(BriefError, match="https://"):
            render_qa_brief(replace(facts, links=replace(facts.links, checkpoints=(bad, *facts.links.checkpoints[1:]))),
                            "claude-cloud")


def test_checkpoint_links_must_match_the_lane_scenarios() -> None:
    facts = _with_checkpoints()
    with pytest.raises(BriefError):
        render_qa_brief(replace(facts, links=replace(facts.links, checkpoints=facts.links.checkpoints[:1])),
                        "claude-cloud")


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_rendered_lane_separates_expected_observed_and_evidence(case: str, runner: str) -> None:
    brief = sections(render_qa_brief(QA_CASES[case], runner))
    scenarios = brief["Scenarios are fixed"]
    for phrase in (
        "evidence-first procedure",
        "Expected result:",
        "Observed result:",
        "Evidence:",
        "binding claim in `pass_test`",
        "never treat a reference as an implicit pass test",
        "counterevidence",
    ):
        assert phrase in scenarios
    assert "counterevidence" in brief["Evidence"]
    result = fenced_json(brief["Result file"])
    first = result["scenarios"][0]
    assert "observed" in first and "artifacts" in first
    assert set(first["findings"][0]) >= {"expected", "observed"}


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_rendered_lane_asks_for_plain_check_lines(case: str, runner: str) -> None:
    evidence = " ".join(sections(render_qa_brief(QA_CASES[case], runner))["Evidence"].split())
    for phrase in (
        "one `Check <n> <safe name>: matched|failed|not observed[, count <k>|, true|false]` line per "
        "material browser assertion, then counterevidence",
        "Keep copy, entered values, `?`, `pass` and `key` out of check lines, as intake cuts there",
    ):
        assert phrase in evidence
    assert "(including any counterevidence)" not in evidence


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("with_refs", [False, True])
def test_rendered_lane_keeps_unreachable_reference_app_failure_and_setup_failure_distinct(
    with_refs: bool, runner: str
) -> None:
    refs = ("https://design.example.com/p/1", "docs/design/pricing.png") if with_refs else ()
    brief = sections(render_qa_brief(replace(QA_FACTS, design_refs=refs), runner))
    scenarios = brief["Scenarios are fixed"]
    for phrase in (
        "setup failure",
        "app failure",
        "unreachable reference",
        "`BLOCKED`",
        "`failed`",
        "note it in `observed`",
    ):
        assert phrase in scenarios
    assert "setup failure" in brief["Health check"]
    assert "app failure" in brief["Driving"]
    if with_refs:
        visual = brief["Visual reference"]
        for phrase in (
            "advisory only",
            "binding `pass_test`",
            "unreachable reference",
            "never a reason for `BLOCKED`",
            "failed scenario",
        ):
            assert phrase in visual


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_visual_fixtures_preserve_ownership_repeats_artifacts_and_parity_across_runners(case: str) -> None:
    refs = ("https://design.example.com/p/1", "docs/design/pricing.png")
    facts = replace(QA_CASES[case], design_refs=refs)
    claude = render_qa_brief(facts, "claude-cloud")
    cursor = render_qa_brief(facts, "cursor-cloud")
    assert claude.encode("utf-8") == cursor.encode("utf-8")

    parts = sections(claude)
    assert [s["id"] for s in fenced_json(parts["Scenarios are fixed"])] == [s.id for s in facts.scenarios]
    assert [s["id"] for s in fenced_json(parts["Result file"])["scenarios"]] == [s.id for s in facts.scenarios]
    assert "This lane owns no other scenario." in parts["Goal and slice"]
    assert "repeated once, never more" in parts["One repeat"]
    for scenario in fenced_json(parts["Result file"])["scenarios"]:
        paths = {a["path"].split("/", 1)[1] for a in scenario["artifacts"]}
        assert {"after-screenshot.png", "pass-test-output.txt"} <= paths
    assert "Visual reference" in parts and "[follow-up]" in parts["Visual reference"]


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_deduplicated_rules_are_stated_once(case: str) -> None:
    brief = render_qa_brief(QA_CASES[case], "claude-cloud")
    parts = sections(brief)
    assert brief.count("Never delete evidence during cleanup.") == 1
    assert "Never delete evidence during cleanup." in parts["Caches and scratch"]
    assert "Never delete evidence during cleanup." not in parts["Evidence"]
    assert "Each scenario names its fixture pack in `pack`" not in parts["Scenarios are fixed"]
    assert "Record the last health check result in `doctor`." not in parts["Health check"]
    assert "Record the number of repeats in `repeats`." not in parts["One repeat"]
    assert "A boot that never reports ready is a failed health check." not in parts["Boot"]
    assert "do no optional work until it succeeds" not in parts["Hand-over"]


def _with_startup(facts: LaneFacts = QA_FACTS, **changes: object) -> LaneFacts:
    startup = tuple(StartupLink(phase, upload_link(f"live/startup/{phase}.json")) for phase in STARTUP_PHASES)
    return replace(facts, links=replace(facts.links, startup=startup), **changes)


_STARTUP = _with_startup().links.startup


def _startup_links(*links: StartupLink) -> LaneFacts:
    facts = _with_startup()
    return replace(facts, links=replace(facts.links, startup=links))


BAD_STARTUP = {
    "attempt zero": _with_startup(attempt=0),
    "attempt bool": _with_startup(attempt=True),
    "attempt text": _with_startup(attempt="1"),
    "phases out of order": _startup_links(_STARTUP[1], _STARTUP[0], *_STARTUP[2:]),
    "missing phase": _startup_links(*_STARTUP[:-1]),
    "http startup link": _startup_links(
        replace(_STARTUP[0], link=replace(_STARTUP[0].link, url="http://uploads.example.com/a")), *_STARTUP[1:]
    ),
}


@pytest.mark.parametrize("case", sorted(BAD_STARTUP))
def test_brief_rejects_bad_attempt_and_startup_links(case: str) -> None:
    render_qa_brief(_with_startup(attempt=3), "claude-cloud")
    with pytest.raises(BriefError):
        render_qa_brief(BAD_STARTUP[case], "claude-cloud")


_RECORDING_CURL = (
    '#!/bin/bash\n'
    'for arg in "$@"; do\n'
    '  if [[ "$arg" == file=@* ]]; then\n'
    '    file="${arg#file=@}"; name="$(basename "$file")"\n'
    '    echo "${name%.json}" >> "$LOG"; cp "$file" "$LOG.$name"\n'
    '    [ -n "$FAIL" ] && exit 22\n'
    '    printf 204; exit 0\n'
    '  fi\n'
    'done\n'
    'exec "$REAL_CURL" "$@"\n'
)


from tests.loopback import bound_http_server, port_of, reserved_port


@pytest.fixture
def unused_base_url() -> Iterator[str]:
    with reserved_port() as sock:
        yield f"http://127.0.0.1:{port_of(sock)}/"


def recording_env(tmp_path: Path, *, fail: bool = False) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "curl").write_text(_RECORDING_CURL)
    (bin_dir / "curl").chmod(0o755)
    return {
        **GIT_ENV, "PATH": f"{bin_dir}:{os.environ['PATH']}", "LOG": str(tmp_path / "posted"),
        "FAIL": "1" * fail, "REAL_CURL": shutil.which("curl") or "curl",
    }


def _run_startup(
    tmp_path: Path, *, fail: bool, scheme: str = "http", uploads: str | None = None,
    heartbeat: UploadLink | None = None,
) -> tuple[LaneFacts, str, subprocess.CompletedProcess[str], Path]:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    with reserved_port() as reservation:
        host, port = reservation.getsockname()
        facts = _with_startup(commit=sha, verify=None, lane_config=replace(
            QA_FACTS.lane_config, boot="echo ready > booted.txt", doctor=("test -f booted.txt",), recover=None,
            base_url=f"{scheme}://{host}:{port}/",
        ))
        facts = replace(facts, links=replace(facts.links, heartbeat=heartbeat))
        brief = render_qa_brief(facts, "claude-cloud")
        script = "\n".join((
            brief_block(brief, "Exact commit"),
            f"cd {WORKTREE}",
            brief_block(brief, "Boot"),
            brief_block(brief, "Health check"),
            brief_block(brief, "Health check", 1),
        ))
        paths = {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm", WORKTREE: tmp_path / "wt"}
        if uploads:
            proc = run_script(script, clone, {**paths, UPLOADS: uploads})
        else:
            proc = run_script(script, clone, paths, env=recording_env(tmp_path, fail=fail))
    return facts, sha, proc, tmp_path


@pytest.mark.parametrize("timeout", [False, True], ids=["success", "timeout"])
def test_finite_startup_reserves_port_until_script_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout: bool,
) -> None:
    run = run_script
    endpoint: tuple[str, int]

    def assert_reserved() -> None:
        with socket.socket() as contender, pytest.raises(OSError) as exc:
            contender.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            contender.bind(endpoint)
        assert exc.value.errno == errno.EADDRINUSE

    def run_with_contender(block: str, *args, **kwargs) -> subprocess.CompletedProcess[str]:
        nonlocal endpoint
        match = re.search(r"http://127\.0\.0\.1:(\d+)/", block)
        assert match
        endpoint = ("127.0.0.1", int(match[1]))
        assert_reserved()
        if timeout:
            raise subprocess.TimeoutExpired("bash", 20)
        proc = run(block, *args, **kwargs)
        assert_reserved()
        return proc

    monkeypatch.setattr(sys.modules[__name__], "run_script", run_with_contender)
    if timeout:
        with pytest.raises(subprocess.TimeoutExpired):
            _run_startup(tmp_path, fail=False)
    else:
        _, _, proc, _ = _run_startup(tmp_path, fail=False)
        assert proc.returncode == 0, proc.stderr
    with socket.socket() as contender:
        contender.bind(endpoint)
        contender.listen()


def test_startup_receipts_follow_a_finite_boot_to_doctor(tmp_path: Path) -> None:
    facts, sha, proc, root = _run_startup(tmp_path, fail=False)

    assert proc.returncode == 0, proc.stderr
    assert _git("rev-parse", "HEAD", cwd=root / "wt") == sha
    phases = ["checkout-start", "checkout", "boot", "ready", "doctor-passed"]
    assert (root / "posted").read_text().splitlines() == phases
    for phase in phases:
        posted = (root / f"posted.{phase}.json").read_bytes()
        assert len(posted) <= STARTUP_RECEIPT_CAP
        step, outcome = ("doctor", "passed") if phase == "doctor-passed" else (phase, "ok")
        assert json.loads(posted) == {
            "schema": 1, "run_id": facts.run_id, "lane": facts.lane, "attempt": 1, "commit": sha,
            "phase": step, "outcome": outcome,
        }
    assert sorted(p.name for p in (root / "swarm" / "startup-1").iterdir()) == sorted(
        ["boot.log", "owner", *(f"{p}.json" for p in phases)]
    )
    assert not (root / "swarm" / "worker-1").exists()


@contextmanager
def _v4_stranger() -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Stranger)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def test_occupied_port_posts_one_refused_boot_receipt(tmp_path: Path) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    counter = tmp_path / "boots"
    with _v4_stranger() as port:
        url = f"http://127.0.0.1:{port}/"
        facts = _with_startup(commit=sha, verify=None, lane_config=replace(
            QA_FACTS.lane_config, boot=f"echo booted >> {counter}; echo ready", doctor=(), recover=None, base_url=url,
        ))
        brief = render_qa_brief(facts, "claude-cloud")
        paths = {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm", WORKTREE: tmp_path / "wt"}
        env = recording_env(tmp_path)
        exact = run_brief_block(brief, "Exact commit", clone, paths, env=env)
        assert exact.returncode == 0, exact.stderr
        boot = run_brief_block(brief, "Boot", tmp_path / "wt", paths, env=env)
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200

    assert boot.returncode == 1
    assert boot.stderr == f"something this lane did not start already answers at {url}\n"
    assert not counter.exists() and not (tmp_path / "swarm" / "startup-1" / "owner").exists()
    assert (tmp_path / "posted").read_text().splitlines() == ["checkout-start", "checkout", "boot"]
    posted = (tmp_path / "posted.boot.json").read_bytes()
    assert len(posted) <= STARTUP_RECEIPT_CAP
    assert json.loads(posted) == {
        "schema": 1, "run_id": facts.run_id, "lane": facts.lane, "attempt": 1, "commit": sha,
        "phase": "boot", "outcome": "refused",
    }


def test_failed_receipt_posts_never_stop_the_lane(tmp_path: Path) -> None:
    facts, sha, proc, root = _run_startup(tmp_path, fail=True)

    assert proc.returncode == 0, proc.stderr
    assert _git("rev-parse", "HEAD", cwd=root / "wt") == sha
    assert (root / "wt" / "booted.txt").exists()
    assert len((root / "posted").read_text().splitlines()) == 5
    lines = [line for line in render_qa_brief(facts, "claude-cloud").splitlines() if "--max-time 10" in line]
    assert len(lines) == len(STARTUP_PHASES)
    for line in lines:
        words = shlex.split(line)
        assert words[words.index("--max-time") + 1] == "10" and words[-2:] == ["||", "true"]

    refused_root = tmp_path / "refused"
    (refused_root / "wt").mkdir(parents=True)
    with _v4_stranger() as port:
        url = f"http://127.0.0.1:{port}/"
        refused_facts = _with_startup(verify=None, lane_config=replace(
            QA_FACTS.lane_config, boot=f"echo booted >> {refused_root / 'boots'}", doctor=(), recover=None,
            base_url=url,
        ))
        refused_brief = render_qa_brief(refused_facts, "claude-cloud")
        refused_proc = run_brief_block(
            refused_brief, "Boot", refused_root / "wt", {f"/tmp/swarm-{refused_facts.pr}": refused_root / "swarm"},
            env=recording_env(refused_root, fail=True),
        )
    assert refused_proc.returncode == 1
    assert refused_proc.stderr == f"something this lane did not start already answers at {url}\n"
    assert not (refused_root / "boots").exists() and not (refused_root / "swarm" / "startup-1" / "owner").exists()
    refused_lines = [line for line in refused_brief.splitlines() if "--max-time 10" in line]
    assert len(refused_lines) == len(STARTUP_PHASES)
    for line in refused_lines:
        words = shlex.split(line)
        assert words[words.index("--max-time") + 1] == "10" and words[-2:] == ["||", "true"]


def test_refusal_receipt_is_redacted(tmp_path: Path) -> None:
    with _v4_stranger() as port:
        url = f"http://127.0.0.1:{port}/secret-path"
        facts = _with_startup(verify=None, lane_config=replace(
            QA_FACTS.lane_config, boot="echo secret-boot-output", doctor=(), recover=None, base_url=url,
        ))
        briefs = {runner: render_qa_brief(facts, runner) for runner in ("claude-cloud", "cursor-cloud")}
        assert briefs["claude-cloud"] == briefs["cursor-cloud"]
        boot_block = brief_block(briefs["claude-cloud"], "Boot")
        (tmp_path / "wt").mkdir()
        proc = run_script(
            boot_block, tmp_path / "wt", {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"}, env=recording_env(tmp_path),
        )

    assert proc.returncode == 1
    raw = (tmp_path / "posted.boot.json").read_bytes()
    assert len(raw) <= STARTUP_RECEIPT_CAP
    payload = json.loads(raw)
    assert set(payload) == {"schema", "run_id", "lane", "attempt", "commit", "phase", "outcome"}
    assert payload["phase"] == "boot" and payload["outcome"] == "refused"
    text = raw.decode()
    for leaked in (str(port), url, "127.0.0.1", "secret-path", "secret-boot-output", "boot.log", "owner", "$S"):
        assert leaked not in text

    fn_match = re.search(r"boot_receipt\(\) \{\n(.*?)\n\}", boot_block, re.S)
    assert fn_match is not None
    assert "; boot_receipt refused; exit 1;" in boot_block
    for leaked in (str(port), url, "127.0.0.1", "secret-path", "secret-boot-output", "boot.log", "$S", "$P", "$$"):
        assert leaked not in fn_match.group(1)

    for runner in ("claude-cloud", "cursor-cloud"):
        unsigned = render_qa_brief(QA_FACTS, runner)
        assert "boot_receipt" not in brief_block(unsigned, "Boot")
        assert "boot.json" not in unsigned

    with pytest.raises(BriefError):
        render_qa_brief(_with_startup(attempt=10**450), "claude-cloud")


def test_boot_that_never_answers_is_stopped_after_the_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qa_brief, "BOOT_WAIT_SECONDS", 2)
    pid = tmp_path / "boot.pid"
    held = reserved_port()
    reserved = held.__enter__()
    facts = _with_startup(lane_config=replace(
        QA_FACTS.lane_config, boot=f"echo $$ > {pid}; exec sleep 30", base_url=f"http://127.0.0.1:{port_of(reserved)}/",
    ))
    (tmp_path / "wt").mkdir()
    proc = run_brief_block(
        render_qa_brief(facts, "claude-cloud"), "Boot", tmp_path / "wt", {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"},
        env=recording_env(tmp_path), timeout=15,
    )

    assert proc.returncode == 1 and "no answer within 2 seconds" in proc.stderr
    assert (tmp_path / "posted").read_text().splitlines() == ["boot"]
    assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()
    with pytest.raises(ProcessLookupError):
        for _ in range(20):
            os.kill(int(pid.read_text()), 0)
            time.sleep(0.1)
    held.__exit__(None, None, None)


_HUNG_LANE = (
    "import signal, socket, sys\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "s = socket.socket(fileno=int(sys.argv[1])); s.listen(8)\n"
    "held = []\n"
    "while True:\n"
    "    held.append(s.accept()[0])\n"
)
_STUBBORN_LANE = (
    "import http.server, signal, socket, sys\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "class H(http.server.BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        self.send_response(200); self.send_header('Content-Length', '2'); self.end_headers()\n"
    "        self.wfile.write(b'ok')\n"
    "    def log_message(self, *a):\n"
    "        pass\n"
    "sock = socket.socket(fileno=int(sys.argv[1]))\n"
    "server = http.server.ThreadingHTTPServer(sock.getsockname(), H, bind_and_activate=False)\n"
    "server.socket.close(); server.socket = sock; server.server_activate(); server.serve_forever()\n"
)


def _kill_all(*pids: int) -> None:
    for pid in pids:
        with suppress(ProcessLookupError):
            os.killpg(pid, 9)
        with suppress(ProcessLookupError):
            os.kill(pid, 9)


@contextmanager
def _stubborn_lane(
    tmp_path: Path, *, attempt: int = 1, boot_prefix: str = "",
) -> Iterator[tuple[LaneFacts, dict[str, Path], socket.socket]]:
    with reserved_port(inheritable=True) as sock:
        port = port_of(sock)
        facts = _with_startup(attempt=attempt, verify=None, lane_config=replace(
            QA_FACTS.lane_config, recover=None, doctor=("test -f healthy",), base_url=f"http://127.0.0.1:{port}/",
            boot=f"{boot_prefix}echo $$ >> {tmp_path / 'launches'}; "
            f"exec {shlex.quote(sys.executable)} -c {shlex.quote(_STUBBORN_LANE)} {sock.fileno()}",
        ))
        (tmp_path / "wt").mkdir(exist_ok=True)
        yield facts, {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"}, sock


def _launches(tmp_path: Path) -> list[int]:
    log = tmp_path / "launches"
    return [int(line) for line in log.read_text().split()] if log.exists() else []


def _without(tmp_path: Path, env: dict[str, str], *names: str) -> dict[str, str]:
    bin_dir = tmp_path / "filtered-bin"
    bin_dir.mkdir()
    for folder in env["PATH"].split(os.pathsep):
        for tool in Path(folder).glob("*") if Path(folder).is_dir() else ():
            if tool.name not in names and not (bin_dir / tool.name).exists() and os.access(tool, os.X_OK):
                (bin_dir / tool.name).symlink_to(tool)
    return {**env, "PATH": str(bin_dir)}


def _dead(pid: int) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return not alive(pid) or state.startswith("Z")


@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_boot_that_hangs_and_ignores_sigterm_is_killed_within_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str,
) -> None:
    wait = 4
    monkeypatch.setattr(qa_brief, "BOOT_WAIT_SECONDS", wait)
    pid, child = tmp_path / "boot.pid", tmp_path / "child.pid"
    held = reserved_port(inheritable=True)
    sock = held.__enter__()
    port = port_of(sock)
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url=f"http://127.0.0.1:{port}/",
        boot=f"trap '' TERM; sleep 300 & echo $! > {child}; echo $$ > {pid}; "
        f"exec {shlex.quote(sys.executable)} -c {shlex.quote(_HUNG_LANE)} {sock.fileno()}",
    ))
    (tmp_path / "wt").mkdir()
    started = time.monotonic()
    try:
        proc = run_brief_block(
            render_qa_brief(facts, "claude-cloud"), "Boot", tmp_path / "wt",
            {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"}, env=recording_env(tmp_path), timeout=30, shell=shell,
            pass_fds=(sock.fileno(),),
        )
        returned = time.monotonic() - started

        assert proc.returncode == 1 and f"no answer within {wait} seconds" in proc.stderr, proc
        assert returned < wait, returned
        time.sleep(max(0.0, started + wait - time.monotonic()))
        assert _dead(int(pid.read_text()))
        assert _dead(int(child.read_text()))
        assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()
    finally:
        held.__exit__(None, None, None)
        _kill_all(*(int(p.read_text()) for p in (pid, child) if p.exists()))


@pytest.mark.parametrize("shell", ["bash", "sh"])
@pytest.mark.parametrize("late", [0.05, 1.5])
def test_boot_kills_a_hung_lane_whose_process_group_starts_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str, late: float,
) -> None:
    wait = 2
    monkeypatch.setattr(qa_brief, "BOOT_WAIT_SECONDS", wait)
    pid, child = tmp_path / "boot.pid", tmp_path / "child.pid"
    held = reserved_port(inheritable=True)
    sock = held.__enter__()
    port = port_of(sock)
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url=f"http://127.0.0.1:{port}/",
        boot=f"trap '' TERM; sleep 300 & echo $! > {child}; echo $$ > {pid}; "
        f"exec {shlex.quote(sys.executable)} -c {shlex.quote(_HUNG_LANE)} {sock.fileno()}",
    ))
    env = recording_env(tmp_path)
    setsid = tmp_path / "bin" / "setsid"
    setsid.write_text(f'#!/bin/sh\nsleep {late}\nexec {shutil.which("setsid")} "$@"\n')
    setsid.chmod(0o755)
    (tmp_path / "wt").mkdir()
    started = time.monotonic()
    try:
        proc = run_brief_block(
            render_qa_brief(facts, "claude-cloud"), "Boot", tmp_path / "wt",
            {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"}, env=env, timeout=15, shell=shell,
            pass_fds=(sock.fileno(),),
        )

        assert proc.returncode == 1 and f"no answer within {wait} seconds" in proc.stderr, proc
        time.sleep(max(0.0, started + wait - time.monotonic()))
        assert all(_dead(int(p.read_text())) for p in (pid, child) if p.exists())
        assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()
    finally:
        held.__exit__(None, None, None)
        _kill_all(*(int(p.read_text()) for p in (pid, child) if p.exists()))


def test_boot_fails_safely_without_a_way_to_make_a_process_group(tmp_path: Path) -> None:
    launched = tmp_path / "launched"
    held = reserved_port()
    sock = held.__enter__()
    port = port_of(sock)
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url=f"http://127.0.0.1:{port}/",
        boot=f"touch {launched}; sleep 300",
    ))
    (tmp_path / "wt").mkdir()

    proc = run_brief_block(
        render_qa_brief(facts, "claude-cloud"), "Boot", tmp_path / "wt", {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"},
        env=_without(tmp_path, recording_env(tmp_path), "setsid", "perl"), timeout=30,
    )

    assert proc.returncode == 1 and "the boot command failed" in proc.stderr and "perl" in proc.stderr, proc
    assert not launched.exists()
    held.__exit__(None, None, None)


@pytest.mark.parametrize("outcome", ["recovered", "blocked"])
def test_boot_rerun_recovers_a_sigterm_ignoring_unhealthy_instance_once(tmp_path: Path, outcome: str) -> None:
    second = f"[ -s {tmp_path / 'launches'} ] && touch healthy; " if outcome == "recovered" else ""
    with _stubborn_lane(tmp_path, boot_prefix=second) as (facts, paths, sock):
        brief = render_qa_brief(facts, "claude-cloud")
        assert "rerun the Boot block once" in sections(brief)["Health check"]
        assert "If it still fails, stop and report `BLOCKED`" in sections(brief)["Health check"]
        env, wt = recording_env(tmp_path), tmp_path / "wt"
        fds = (sock.fileno(),)
        try:
            booted = run_brief_block(brief, "Boot", wt, paths, env=env, timeout=30, pass_fds=fds)
            assert booted.returncode == 0, booted.stderr
            assert run_brief_block(brief, "Health check", wt, paths, env=env).returncode != 0

            rerun = run_brief_block(brief, "Boot", wt, paths, env=env, timeout=30, pass_fds=fds)
            rechecked = run_brief_block(brief, "Health check", wt, paths, env=env)

            assert rerun.returncode == 0 and "reused" not in rerun.stdout, rerun
            first, relaunched = _launches(tmp_path)
            assert _gone(first)
            assert alive(relaunched)
            assert (tmp_path / "swarm" / "startup-1" / "owner").read_text().splitlines()[1] == str(relaunched)
            assert (rechecked.returncode == 0) is (outcome == "recovered")
            assert len(_launches(tmp_path)) == 2
        finally:
            _kill_all(*_launches(tmp_path))


@pytest.mark.parametrize("case", ["live earlier attempt", "stale earlier attempt"])
def test_boot_never_reuses_or_stops_another_attempts_instance(tmp_path: Path, case: str) -> None:
    with _stubborn_lane(tmp_path, attempt=1, boot_prefix="touch healthy; ") as (earlier, paths, sock):
      with _stubborn_lane(tmp_path, attempt=2, boot_prefix="touch healthy; ") as (facts, _, _other):
        facts = replace(facts, lane_config=earlier.lane_config)
        owner = tmp_path / "swarm" / "startup-1" / "owner"
        env, wt = recording_env(tmp_path), tmp_path / "wt"
        bystander = subprocess.Popen(["sleep", "60"])
        fds = (sock.fileno(),)
        try:
            if case == "live earlier attempt":
                booted = run_brief_block(
                    render_qa_brief(earlier, "claude-cloud"), "Boot", wt, paths, env=env, timeout=30, pass_fds=fds,
                )
                assert booted.returncode == 0, booted.stderr
                recorded = owner.read_bytes()
            else:
                owner.parent.mkdir(parents=True)
                header = f"{earlier.run_id} {earlier.lane} 1 {earlier.commit}"
                owner.write_text(f"{header}\n{bystander.pid}\n")

            again = run_brief_block(
                render_qa_brief(facts, "claude-cloud"), "Boot", wt, paths, env=env, timeout=30, pass_fds=fds,
            )

            assert "reused" not in again.stdout
            assert alive(bystander.pid)
            if case == "live earlier attempt":
                assert again.returncode == 1 and "did not start already answers" in again.stderr, again
                assert _launches(tmp_path) == [int(recorded.decode().splitlines()[1])]
                assert alive(_launches(tmp_path)[0])
                assert owner.read_bytes() == recorded
            else:
                assert again.returncode == 0, again.stderr
                [launched] = _launches(tmp_path)
                assert owner.read_text().splitlines() == [f"{facts.run_id} {facts.lane} 2 {facts.commit}", str(launched)]
        finally:
            bystander.kill()
            bystander.wait()
            _kill_all(*_launches(tmp_path))


_FAKE_PROBE_CURL = (
    '#!/bin/bash\n'
    'for arg in "$@"; do\n'
    '  if [[ "$arg" == file=@* ]]; then\n'
    '    file="${arg#file=@}"; name="$(basename "$file")"; echo "${name%.json}" >> "$LOG"; printf 204; exit 0\n'
    '  fi\n'
    'done\n'
)
_FAKE_DIAL = (
    '#!/bin/bash\n'
    '[ "$3" = dial ] || exec "$REAL_BASH" "$@"\n'
    '[ -s "$LANE" ] && [ -f "$ANSWER" ] || exit 1\n'
    'read -r addr owner silent < "$ANSWER"\n'
    'rest=$(tail -n +2 "$ANSWER"); [ -z "$rest" ] || printf "%s\\n" "$rest" > "$ANSWER"; rm -f "$CONNS.seen"\n'
    '[[ "$addr" == *:* ]] && client="[::1]:40000" server="[$addr]:$PORT" || client="127.0.0.1:40000" server="$addr:$PORT"\n'
    '[ "$owner" = mapped ] && owner=lane server="[::ffff:$addr]:$PORT"\n'
    'printf "%s %s %s\\n" $$ "$client" "$server" > "$CONNS"\n'
    '[ "$owner" = none ] || printf "%s %s %s\\n" "$owner" "$server" "$client" >> "$CONNS"\n'
    'while IFS= read -r line && [ "$line" != $\'\\r\' ]; do :; done\n'
    '[ -z "$silent" ] || exit 0\n'
    "printf 'HTTP/1.0 200 OK\\r\\n\\r\\n'\n"
)
_FAKE_SS = (
    '#!/bin/bash\n'
    'while IFS=" " read -r pid local peer; do\n'
    '  [ "$pid" = later ] && { [ -f "$CONNS.seen" ] && pid=lane || { : > "$CONNS.seen"; pid=-; }; }\n'
    '  [ "$pid" = lane ] && pid=$(cat "$LANE")\n'
    '  [ "$pid" = - ] && users= || users="users:((\\"sleep\\",pid=$pid,fd=3))"\n'
    '  echo "0 0 $local $peer $users"\n'
    'done < "$CONNS"\n'
)
_FAKE_LSOF = (
    '#!/bin/bash\n'
    'while IFS=" " read -r pid local peer; do\n'
    '  [ "$pid" = later ] && { [ -f "$CONNS.seen" ] && pid=lane || { : > "$CONNS.seen"; pid=-; }; }\n'
    '  [ "$pid" = lane ] && pid=$(cat "$LANE")\n'
    '  [ "$pid" = - ] || printf "p%s\\nf3\\nn%s->%s\\n" "$pid" "$local" "$peer"\n'
    'done < "$CONNS"\n'
)
_TOOLS = (
    "bash", "sh", "awk", "sed", "ps", "sleep", "date", "mkdir", "rm", "cat", "tail", "head", "tr", "setsid",
    "perl", "basename", "printf", "kill", "env", "grep", "mkfifo", "wc",
)
_FAMILY_CASES = {
    "localhost answered over v6 by a stranger": ("::1 stranger", False),
    "v4 answer is not vetoed by a v6 stranger": ("127.0.0.1 lane", True),
    "v6 answer from the lane": ("::1 lane", True),
    "v4 answer accepted on a dual-stack lane socket": ("127.0.0.1 mapped", True),
    "nobody owns the accepted connection": ("127.0.0.1 none", False),
    "ownership unknown": ("127.0.0.1 -", False),
    "lane accepts after the probe is first listed": ("127.0.0.1 later", True),
}


@dataclass
class _Probe:
    root: Path
    port: int
    backend: str
    env: dict[str, str]
    stranger: subprocess.Popen[bytes]

    def answer(self, *probes: str) -> None:
        lines = (probe.replace("stranger", str(self.stranger.pid)) for probe in probes)
        (self.root / "answer").write_text("".join(f"{line}\n" for line in lines))

    def lane_pid(self) -> int:
        return int((self.root / "lane.pid").read_text())


@contextmanager
def _probe(tmp_path: Path, backend: str) -> Iterator[_Probe]:
    fake, tools = tmp_path / "fake", tmp_path / "tools"
    fake.mkdir()
    tools.mkdir()
    scripts = {"curl": _FAKE_PROBE_CURL, "bash": _FAKE_DIAL, **({"ss": _FAKE_SS} if backend == "ss" else {}),
               **({"lsof": _FAKE_LSOF} if backend == "lsof" else {})}
    for name, text in scripts.items():
        (fake / name).write_text(text)
        (fake / name).chmod(0o755)
    for tool in _TOOLS:
        if found := shutil.which(tool):
            (tools / tool).symlink_to(found)
    held = reserved_port()
    sock = held.__enter__()
    port = port_of(sock)
    env = {
        "PATH": f"{fake}:{tools}", "LOG": str(tmp_path / "posted"), "LANE": str(tmp_path / "lane.pid"),
        "ANSWER": str(tmp_path / "answer"), "CONNS": str(tmp_path / "conns"), "PORT": str(port),
        "REAL_BASH": str(tools / "bash"),
    }
    stranger = subprocess.Popen(["sleep", "60"])
    try:
        yield _Probe(tmp_path, port, backend, env, stranger)
    finally:
        stranger.kill()
        stranger.wait()
        with suppress(FileNotFoundError, ValueError, ProcessLookupError):
            os.killpg(int((tmp_path / "lane.pid").read_text()), 9)
        held.__exit__(None, None, None)


def _probe_brief(probe: _Probe) -> tuple[LaneFacts, str]:
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, boot=f"echo booted >> {probe.root / 'boots'}; echo $$ > {probe.root / 'lane.pid'}; "
        "exec sleep 30", doctor=(), recover=None, base_url=f"http://localhost:{probe.port}/",
    ))
    claude, cursor = (brief_block(render_qa_brief(facts, runner), "Boot") for runner in ("claude-cloud", "cursor-cloud"))
    assert claude == cursor
    return facts, claude


def _run_probe_boot(probe: _Probe, facts: LaneFacts, block: str) -> subprocess.CompletedProcess[str]:
    (probe.root / "wt").mkdir(exist_ok=True)
    return run_script(
        block, probe.root / "wt", {f"/tmp/swarm-{facts.pr}": probe.root / "swarm"}, env=probe.env, timeout=30,
    )


def _gone(pid: int) -> bool:
    for _ in range(20):
        if not alive(pid):
            return True
        time.sleep(0.1)
    return False


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc to see an unreaped exit")
@pytest.mark.parametrize("run", range(3))
def test_gone_tells_an_exited_unreaped_child_from_a_running_one(run: int) -> None:
    child = subprocess.Popen(["sleep", "60"])
    try:
        assert alive(child.pid)
        assert not _gone(child.pid)

        child.kill()
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        assert Path(f"/proc/{child.pid}/stat").read_text().rpartition(")")[2].split()[0] == "Z"
        assert not alive(child.pid)
        assert _gone(child.pid)
    finally:
        child.kill()
        child.wait()

    assert not alive(child.pid)
    assert _gone(child.pid)


@pytest.mark.parametrize(("backend", "case"), [
    *((backend, case) for backend in ("ss", "lsof") for case in sorted(_FAMILY_CASES)),
    ("neither", "v4 answer is not vetoed by a v6 stranger"),
])
def test_boot_credits_only_the_process_that_accepted_the_probe(tmp_path: Path, backend: str, case: str) -> None:
    answer, ready = _FAMILY_CASES[case] if backend != "neither" else ("127.0.0.1 lane", False)
    with _probe(tmp_path, backend) as probe:
        probe.answer(answer)
        facts, block = _probe_brief(probe)
        booted = _run_probe_boot(probe, facts, block)

        owner = tmp_path / "swarm" / "startup-1" / "owner"
        assert alive(probe.stranger.pid)
        if ready:
            assert booted.returncode == 0, booted.stderr
            assert re.search(r"^boot_seconds=\d+$", booted.stdout, re.M)
            assert owner.read_text().splitlines()[1] == str(probe.lane_pid())
            assert (tmp_path / "posted").read_text().splitlines() == ["boot", "ready"]
        else:
            assert booted.returncode == 1 and "did not start answers" in booted.stderr, booted
            assert "boot_seconds" not in booted.stdout and not owner.exists()
            assert (tmp_path / "posted").read_text().splitlines() == ["boot"]
            assert _gone(probe.lane_pid())


@pytest.mark.parametrize("backend", ["ss", "lsof"])
@pytest.mark.parametrize(("replayed", "reused"), [
    ("::1 stranger", False), ("127.0.0.1 lane", True), ("127.0.0.1 later", True),
])
def test_replay_credits_only_the_process_that_accepted_the_probe(
    tmp_path: Path, backend: str, replayed: str, reused: bool,
) -> None:
    with _probe(tmp_path, backend) as probe:
        probe.answer("127.0.0.1 lane")
        facts, block = _probe_brief(probe)
        booted = _run_probe_boot(probe, facts, block)
        assert booted.returncode == 0, booted.stderr

        probe.answer(replayed)
        again = _run_probe_boot(probe, facts, block)

        assert ("reused" in again.stdout) is reused, again
        assert (again.returncode == 0) is reused
        assert reused or "did not start already answers" in again.stderr
        assert (tmp_path / "boots").read_text() == "booted\n"
        assert alive(probe.stranger.pid)
        assert _gone(probe.lane_pid()) is not reused
        owner = tmp_path / "swarm" / "startup-1" / "owner"
        assert (owner.exists() and bool(owner.read_text().strip())) is reused


@pytest.mark.parametrize("backend", ["ss", "lsof"])
def test_readiness_needs_an_owned_answer_on_the_probe_that_establishes_it(tmp_path: Path, backend: str) -> None:
    with _probe(tmp_path, backend) as probe:
        probe.answer("::1 stranger", "127.0.0.1 lane silent")
        facts, block = _probe_brief(probe)
        booted = _run_probe_boot(probe, facts, block)

        assert booted.returncode == 1 and "did not start answers" in booted.stderr, booted
        assert "boot_seconds" not in booted.stdout
        assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()
        assert (tmp_path / "posted").read_text().splitlines() == ["boot"]
        assert _gone(probe.lane_pid())


def test_https_finite_boot_reaches_doctor(tmp_path: Path) -> None:
    facts, sha, proc, root = _run_startup(tmp_path, fail=False, scheme="https")

    assert proc.returncode == 0, proc.stderr
    assert (root / "wt" / "booted.txt").exists()
    assert (root / "posted").read_text().splitlines() == ["checkout-start", "checkout", "boot", "ready", "doctor-passed"]


_HTTPS_ANSWERS = '#!/bin/bash\n[ -f "$UP" ] && [[ " $* " == *" $URL "* ]] && exit 0\nexec "$NEXT_CURL" "$@"\n'


def test_https_loopback_answer_is_never_credited_to_the_lane(tmp_path: Path) -> None:
    held = reserved_port()
    reserved = held.__enter__()
    url, pid = f"https://localhost:{port_of(reserved)}/", tmp_path / "lane.pid"
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url=url,
        boot=f"echo $$ > {pid}; touch {tmp_path / 'up'}; exec sleep 30",
    ))
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "curl").write_text(_HTTPS_ANSWERS)
    (fake / "curl").chmod(0o755)
    recording = recording_env(tmp_path)
    env = {**recording, "PATH": f"{fake}:{recording['PATH']}", "NEXT_CURL": str(tmp_path / "bin" / "curl"),
           "UP": str(tmp_path / "up"), "URL": url}
    (tmp_path / "wt").mkdir()
    try:
        proc = run_brief_block(
            render_qa_brief(facts, "claude-cloud"), "Boot", tmp_path / "wt",
            {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"}, env=env, timeout=30,
        )

        assert proc.returncode == 1 and "cannot tell which process answers https" in proc.stderr, proc
        assert (tmp_path / "posted").read_text().splitlines() == ["boot"]
        assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()
        assert _gone(int(pid.read_text()))
    finally:
        held.__exit__(None, None, None)
        with suppress(FileNotFoundError, ValueError, ProcessLookupError):
            os.killpg(int(pid.read_text()), 9)


_REUSE = [getattr(socket, "SO_REUSEPORT", None), socket.SO_REUSEADDR]
_ACCEPT_REQUEST = (
    "    c, _ = s.accept()\n"
    "    with c.makefile('rb') as request:\n"
    "        for line in request:\n"
    "            if line == b'\\r\\n': break\n"
)
_V6_LANE = (
    "import socket, sys\n"
    "s = socket.socket(fileno=int(sys.argv[1])); s.listen(8)\n"
    "while True:\n"
    f"{_ACCEPT_REQUEST}"
    "    open(sys.argv[2], 'a').write('hit\\n')\n"
    "    c.sendall(b'HTTP/1.0 200 OK\\r\\nContent-Length: 0\\r\\n\\r\\n'); c.close()\n"
)
_ARMING_DIAL = (
    '#!/bin/bash\n'
    'if [ -f "$ARMED" ] && [ "$3" = dial ] && [ "$5" = "$PORT" ]; then\n'
    '  rm -f "$LISTENING"; touch "$ARM"\n'
    '  for _ in $(seq 50); do [ -f "$LISTENING" ] && break; sleep 0.1; done\n'
    'fi\n'
    'exec "$REAL_BASH" "$@"\n'
)


def _read_request(conn: socket.socket) -> None:
    with conn.makefile("rb") as request:
        for line in request:
            if line == b"\r\n":
                break


class _TransientStranger:
    """Binds [::1]:port only while a probe is in flight and closes that listener on accept."""

    def __init__(self, root: Path, port: int) -> None:
        self.root, self.port, self.served = root, port, 0
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _listen(self) -> socket.socket:
        listener = socket.socket(socket.AF_INET6)
        for option in _REUSE:
            if option is not None:
                listener.setsockopt(socket.SOL_SOCKET, option, 1)
        listener.bind(("::1", self.port))
        listener.listen(1)
        return listener

    def _run(self) -> None:
        while not self.done.is_set():
            if not (self.root / "arm").exists():
                time.sleep(0.01)
                continue
            (self.root / "arm").unlink()
            listener = self._listen()
            listener.settimeout(5)
            (self.root / "listening").touch()
            try:
                conn, _ = listener.accept()
            except OSError:
                listener.close()
                continue
            listener.close()
            with conn:
                conn.settimeout(5)
                with suppress(OSError):
                    _read_request(conn)
                    conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\n\r\n")
                    self.served += 1


@contextmanager
def _transient(tmp_path: Path) -> Iterator[tuple[_TransientStranger, LaneFacts, dict[str, str], tuple[int, ...]]]:
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("needs a listener backend")
    options = [(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)]
    options += [(socket.SOL_SOCKET, option, 1) for option in _REUSE if option is not None]
    held = reserved_port(inheritable=True, family=socket.AF_INET6, host="::", options=options)
    try:
        lane_sock = held.__enter__()
    except OSError:
        pytest.skip("no IPv6 wildcard here")
    port = port_of(lane_sock)
    stranger = _TransientStranger(tmp_path, port)
    try:
        stranger._listen().close()
    except OSError:
        held.__exit__(None, None, None)
        pytest.skip("this host cannot share an IPv6 port between a wildcard and a ::1 listener")
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "bash").write_text(_ARMING_DIAL)
    (fake / "bash").chmod(0o755)
    (tmp_path / "lane.py").write_text(_V6_LANE)
    pid = tmp_path / "lane.pid"
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url=f"http://[::1]:{port}/",
        boot=f"echo $$ > {pid}; exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {lane_sock.fileno()} {tmp_path / 'hits'}",
    ))
    recording = recording_env(tmp_path)
    env = {
        **recording, "PATH": f"{fake}:{recording['PATH']}", "REAL_BASH": shutil.which("bash") or "bash",
        "PORT": str(port), "ARMED": str(tmp_path / "armed"), "ARM": str(tmp_path / "arm"),
        "LISTENING": str(tmp_path / "listening"),
    }
    stranger.thread.start()
    try:
        yield stranger, facts, env, (lane_sock.fileno(),)
    finally:
        stranger.done.set()
        stranger.thread.join(10)
        with suppress(FileNotFoundError, ValueError, ProcessLookupError):
            os.killpg(int(pid.read_text()), 9)
        held.__exit__(None, None, None)


def _hits(root: Path) -> int:
    return len((root / "hits").read_text().splitlines()) if (root / "hits").exists() else 0


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_boot_refuses_a_stranger_whose_listener_exists_only_during_the_probe(tmp_path: Path, runner: str) -> None:
    with _transient(tmp_path) as (stranger, facts, env, fds):
        block = brief_block(render_qa_brief(facts, runner), "Boot").replace(
            "launch sh -c", f"touch {tmp_path / 'armed'}; launch sh -c", 1,
        )
        booted = run_script(
            block, tmp_path, {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"}, env=env, timeout=60, pass_fds=fds,
        )

        assert stranger.served >= 1 and _hits(tmp_path) == 0
        assert booted.returncode == 1 and "did not start answers" in booted.stderr, booted
        assert "boot_seconds" not in booted.stdout
        assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()
        assert (tmp_path / "posted").read_text().splitlines() == ["boot"]


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_replay_refuses_a_stranger_whose_listener_exists_only_during_the_probe(tmp_path: Path, runner: str) -> None:
    with _transient(tmp_path) as (stranger, facts, env, fds):
        block = brief_block(render_qa_brief(facts, runner), "Boot")
        paths = {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"}
        booted = run_script(block, tmp_path, paths, env=env, timeout=60, pass_fds=fds)
        assert booted.returncode == 0 and stranger.served == 0, booted.stderr
        lane_hits = _hits(tmp_path)

        (tmp_path / "armed").touch()
        again = run_script(block, tmp_path, paths, env=env, timeout=60, pass_fds=fds)

        assert stranger.served >= 1 and _hits(tmp_path) == lane_hits
        assert again.returncode == 1 and "reused" not in again.stdout, again
        assert "did not start already answers" in again.stderr
        owner = tmp_path / "swarm" / "startup-1" / "owner"
        assert not (owner.exists() and bool(owner.read_text().strip()))


class _V6OnlyServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


class _Stranger(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@contextmanager
def _v6_stranger(port: int) -> Iterator[None]:
    try:
        server = _V6OnlyServer(("::", port), _Stranger)
    except OSError:
        pytest.skip("this host cannot bind an IPv6-only loopback listener")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()


def _serving(url: str) -> bool:
    for _ in range(100):
        with suppress(OSError), urllib.request.urlopen(url, timeout=1):
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize(("host", "bind"), [("localhost", "127.0.0.1"), ("127.0.0.1", "0.0.0.0")])
def test_dual_stack_loopback_services_on_one_port(tmp_path: Path, runner: str, host: str, bind: str) -> None:
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    pid = tmp_path / "lane.pid"
    held = reserved_port(inheritable=True)
    sock = held.__enter__()
    port = port_of(sock)
    url = f"http://{host}:{port}/"
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url=url,
        boot=f"echo $$ > {pid}; exec {bound_http_server(sock)}",
    ))
    brief = render_qa_brief(facts, runner)
    (tmp_path / "wt").mkdir()
    paths = {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"}
    env = recording_env(tmp_path)
    try:
        if host == "localhost":
            booted = run_brief_block(
                brief, "Boot", tmp_path / "wt", paths, env=env, timeout=30, pass_fds=(sock.fileno(),),
            )
            assert booted.returncode == 0, booted.stderr
            with _v6_stranger(port):
                answered = subprocess.run(
                    ["curl", "-qs", "-o", "/dev/null", "-w", "%{remote_ip}", url], capture_output=True, text=True,
                ).stdout
                if answered != "::1":
                    pytest.skip(f"localhost answered from {answered or 'nowhere'}, not ::1")
                replayed = run_brief_block(brief, "Boot", tmp_path / "wt", paths, env=env, timeout=30)
                assert replayed.returncode == 1 and "reused" not in replayed.stdout, replayed
                assert "did not start already answers" in replayed.stderr
                assert _serving(f"http://[::1]:{port}/")
            assert _gone(int(pid.read_text()))
        else:
            with _v6_stranger(port):
                booted = run_brief_block(
                    brief, "Boot", tmp_path / "wt", paths, env=env, timeout=30, pass_fds=(sock.fileno(),),
                )
                assert booted.returncode == 0, booted.stderr
                replayed = run_brief_block(brief, "Boot", tmp_path / "wt", paths, env=env, timeout=30)
                assert replayed.returncode == 0 and "reused" in replayed.stdout, replayed
                assert _serving(f"http://[::1]:{port}/")
    finally:
        held.__exit__(None, None, None)
        with suppress(FileNotFoundError, ValueError, ProcessLookupError):
            os.killpg(int(pid.read_text()), 9)


_QUITTING_LANE = (
    "import socket, sys\n"
    "s = socket.socket(fileno=int(sys.argv[1])); s.listen(8)\n"
    "c, _ = s.accept(); c.close(); sys.exit(7)\n"
)


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
@pytest.mark.parametrize("body", [b"ok", b"x" * 20])
def test_one_shot_v6_stranger_cannot_establish_readiness(tmp_path: Path, runner: str, body: bytes) -> None:
    pid = tmp_path / "lane.pid"
    held = reserved_port(inheritable=True)
    sock = held.__enter__()
    port = port_of(sock)
    try:
        listener = socket.socket(socket.AF_INET6)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("::1", port))
    except OSError:
        pytest.skip("this host cannot bind ::1")
    served = threading.Event()

    def one_shot() -> None:
        while not (tmp_path / "armed").exists():
            time.sleep(0.01)
        listener.listen(1)
        listener.settimeout(20)
        (tmp_path / "listening").touch()
        with suppress(OSError):
            conn, _ = listener.accept()
            listener.close()
            with conn:
                conn.settimeout(5)
                _read_request(conn)
                conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 20\r\n\r\n" + body)
                served.set()
        listener.close()

    thread = threading.Thread(target=one_shot, daemon=True)
    thread.start()
    (tmp_path / "lane.py").write_text(_QUITTING_LANE)
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url=f"http://localhost:{port}/",
        boot=f"echo $$ > {pid}; exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {sock.fileno()}",
    ))
    block = brief_block(render_qa_brief(facts, runner), "Boot").replace(
        "launch sh -c",
        f"touch {tmp_path / 'armed'}; while [ ! -f {tmp_path / 'listening'} ]; do sleep 0.05; done; launch sh -c", 1,
    )
    try:
        booted = run_script(block, tmp_path, {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"},
                            env=recording_env(tmp_path), timeout=60, pass_fds=(sock.fileno(),))
    finally:
        held.__exit__(None, None, None)
        thread.join(10)
        with suppress(FileNotFoundError, ValueError, ProcessLookupError):
            os.killpg(int(pid.read_text()), 9)

    if not served.is_set():
        pytest.skip("localhost did not answer from ::1 first here")
    assert booted.returncode == 1 and "boot_seconds" not in booted.stdout, booted
    assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()
    assert (tmp_path / "posted").read_text().splitlines() == ["boot"]


_SHORT_BODY_LANE = (
    "import socket, sys\n"
    "s = socket.socket(fileno=int(sys.argv[1])); s.listen(8)\n"
    "first = True\n"
    "while True:\n"
    f"{_ACCEPT_REQUEST}"
    "    body = b'x' * 20 if first and sys.argv[2] == 'replay' else b'xx'\n"
    "    c.sendall(b'HTTP/1.0 200 OK\\r\\nContent-Length: 20\\r\\n\\r\\n' + body); c.close(); first = False\n"
    "    if sys.argv[2] == 'short': sys.exit(7)\n"
)


def _short_body_brief(tmp_path: Path, runner: str, mode: str) -> tuple[LaneFacts, str, Path, object]:
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    held = reserved_port(inheritable=True)
    sock = held.__enter__()
    port, pid = port_of(sock), tmp_path / "lane.pid"
    (tmp_path / "lane.py").write_text(_SHORT_BODY_LANE)
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url=f"http://127.0.0.1:{port}/",
        boot=f"echo $$ > {pid}; exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {sock.fileno()} {mode}",
    ))
    (tmp_path / "wt").mkdir()
    return facts, brief_block(render_qa_brief(facts, runner), "Boot"), pid, (held, sock)


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_boot_short_of_its_declared_body_is_not_ready(tmp_path: Path, runner: str) -> None:
    facts, block, pid, (held, sock) = _short_body_brief(tmp_path, runner, "short")
    try:
        booted = run_script(block, tmp_path / "wt", {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"},
                            env=recording_env(tmp_path), timeout=60, pass_fds=(sock.fileno(),))
    finally:
        held.__exit__(None, None, None)
        with suppress(FileNotFoundError, ValueError, ProcessLookupError):
            os.killpg(int(pid.read_text()), 9)

    assert booted.returncode != 0 and "boot_seconds" not in booted.stdout, booted
    assert not (tmp_path / "swarm" / "startup-1" / "owner").exists()
    assert (tmp_path / "posted").read_text().splitlines() == ["boot"]


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_replay_short_of_its_declared_body_is_not_reused(tmp_path: Path, runner: str) -> None:
    facts, block, pid, (held, sock) = _short_body_brief(tmp_path, runner, "replay")
    paths, env = {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"}, recording_env(tmp_path)
    try:
        booted = run_script(block, tmp_path / "wt", paths, env=env, timeout=60, pass_fds=(sock.fileno(),))
        assert booted.returncode == 0 and "boot_seconds" in booted.stdout, booted
        first = int(pid.read_text())

        again = run_script(block, tmp_path / "wt", paths, env=env, timeout=60)
    finally:
        held.__exit__(None, None, None)
        with suppress(FileNotFoundError, ValueError, ProcessLookupError):
            os.killpg(int(pid.read_text()), 9)

    assert "reused" not in again.stdout, again
    assert _gone(first)


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_boot_starts_the_lane_promptly_when_nothing_answers(tmp_path: Path, runner: str) -> None:
    pid = tmp_path / "lane.pid"
    held = reserved_port()
    sock = held.__enter__()
    port = port_of(sock)
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url=f"http://127.0.0.1:{port}/",
        boot=f"echo $$ > {pid}; exec sleep 30",
    ))
    block = brief_block(render_qa_brief(facts, runner), "Boot").replace(f"/tmp/swarm-{facts.pr}", str(tmp_path / "swarm"))
    (tmp_path / "wt").mkdir()
    started = time.monotonic()
    boot = subprocess.Popen(["bash", "-c", block], cwd=tmp_path / "wt", env=recording_env(tmp_path),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        while not pid.exists() and time.monotonic() - started < 10:
            time.sleep(0.05)
        assert pid.exists() and time.monotonic() - started < 2, time.monotonic() - started
    finally:
        boot.kill()
        boot.wait()
        held.__exit__(None, None, None)
        with suppress(FileNotFoundError, ValueError, ProcessLookupError):
            os.killpg(int(pid.read_text()), 9)


_RESET_DIAL = (
    '#!/bin/bash\n'
    '[ "$3" = dial ] || exec "$REAL_BASH" "$@"\n'
    '[ -s "$LANE" ] || exit 1\n'
    'printf "%s 127.0.0.1:40000 127.0.0.1:%s\\n" $$ "$PORT" > "$CONNS"\n'
    'printf "%s 127.0.0.1:%s 127.0.0.1:40000\\n" "$(cat "$LANE")" "$PORT" >> "$CONNS"\n'
    'while IFS= read -r line && [ "$line" != $\'\\r\' ]; do :; done\n'
    'printf "%b" "$RESPONSE"\n'
    'exit 1\n'
)


@pytest.mark.parametrize(("response", "ready"), [
    ("HTTP/1.0 200 OK\\r\\nContent-Length: 20\\r\\n\\r\\n" + "x" * 20, True),
    ("HTTP/1.0 200 OK\\r\\nContent-Length: 20\\r\\n\\r\\nxx", False),
    ("HTTP/1.0 200 OK\\r\\n\\r\\nok", False),
    ("HTTP/1.0 204 No Content\\r\\n\\r", False),
    ("HTTP/1.0 204 No Content\\r\\n\\r\\n", True),
    ("HTTP/1.1 103 Early Hints\\r\\nLink: </main.css>\\r\\n\\r\\nHTTP/1.1 200 OK\\r\\nContent-Length: 20\\r\\n\\r\\nxx", False),
    (
        "HTTP/1.1 103 Early Hints\\r\\nLink: </main.css>\\r\\n\\r\\n"
        "HTTP/1.1 200 OK\\r\\nContent-Length: 20\\r\\n\\r\\n" + "x" * 20,
        True,
    ),
])
def test_boot_probe_handles_reset_after_declared_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response: str, ready: bool,
) -> None:
    monkeypatch.setattr(qa_brief, "BOOT_WAIT_SECONDS", 20 if ready else 3)
    with _probe(tmp_path, "ss") as probe:
        (tmp_path / "fake" / "bash").write_text(_RESET_DIAL)
        (tmp_path / "fake" / "bash").chmod(0o755)
        probe.env["RESPONSE"] = response
        facts, block = _probe_brief(probe)
        block = block.replace("r=1; i=0;", "sleep 0.1; r=1; i=0;", 1)
        booted = _run_probe_boot(probe, facts, block)

        owner = tmp_path / "swarm" / "startup-1" / "owner"
        if ready:
            assert booted.returncode == 0 and "boot_seconds" in booted.stdout, booted
            assert owner.exists()
            assert (tmp_path / "posted").read_text().splitlines() == ["boot", "ready"]
        else:
            assert booted.returncode == 1 and "no answer within 3 seconds" in booted.stderr, booted
            assert not owner.exists()
            assert (tmp_path / "posted").read_text().splitlines() == ["boot"]


def test_boot_probe_whole_requires_complete_final_http_response(tmp_path: Path) -> None:
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url="http://127.0.0.1:8080/",
    ))
    block = brief_block(render_qa_brief(facts, "claude-cloud"), "Boot")
    match = re.search(r"whole\(\) \{.*?\n\}", block, re.S)
    assert match is not None
    whole_fn = match.group(0)
    answer = tmp_path / "answer"
    cases = [
        (b"", False, False),
        (b"not http\r\n\r\n", False, False),
        (b"HTTP/1.0 200 OK\r\n", False, False),
        (b"HTTP/1.0 200 OK\r\n\r", False, False),
        (b"HTTP/1.0 204 No Content\r\n\r", False, False),
        (b"HTTP/1.0 304 Not Modified\r\n\r", False, False),
        (b"HTTP/1.0 204 No Content\r\n\r\n", True, True),
        (b"HTTP/1.0 304 Not Modified\r\nContent-Length: 500\r\n\r\n", True, True),
        (b"HTTP/1.0 204\r\n\r\n", True, True),
        (b"HTTP/1.0 204 No Content\n\n", True, True),
        (b"HTTP/1.0 200 OK\r\nContent-Length: 20\r\n\r\n" + b"x" * 20, True, True),
        (b"HTTP/1.0 200 OK\r\nContent-Length: 20\r\n\r\nxx", False, False),
        (b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\n\r\n", True, True),
        (b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\n\r", False, False),
        (b"HTTP/1.0 200 OK\r\n\r\nok", False, True),
        (b"HTTP/1.1 100 Continue\r\n\r\n", False, False),
        (b"HTTP/1.1 103 Early Hints\r\nLink: </main.css>\r\n\r\n", False, False),
        (
            b"HTTP/1.1 103 Early Hints\r\nLink: </main.css>\r\n\r\n"
            b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\nxx",
            False, False,
        ),
        (
            b"HTTP/1.1 103 Early Hints\r\nLink: </main.css>\r\n\r\n"
            b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n" + b"x" * 20,
            True, True,
        ),
        (
            b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 100 Continue\r\n\r\n"
            b"HTTP/1.1 204 No Content\r\n\r\n",
            True, True,
        ),
        (b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 204 No Content\r\n\r", False, False),
        (b"HTTP/1.1 103 Early Hints\r\nContent-Length: 0\r\n\r\nHTTP/1.1 200 OK\r\n\r\nok", False, True),
        (b"HTTP/1.1 103 Early Hints\r\n\r\nnot-http\r\n\r\n", False, False),
        (b"HTTP/1.0 2040 Bad\r\n\r\n", False, False),
        (b"HTTP/1.0 abc\r\n\r\n", False, False),
        (b"HTTP/1.0 200 OK\r\nContent-Length: abc\r\n\r\n", False, False),
        (b"HTTP/1.0 200 OK\r\nContent-Length: -5\r\n\r\n", False, False),
        (b"HTTP/1.0 200 OK\r\nContent-Length: 20\r\nContent-Length: 0\r\n\r\n", False, False),
        (b"HTTP/1.0 200 OK\r\nContent-Length: 20\r\nContent-Length: 20\r\n\r\n" + b"x" * 20, True, True),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 0\r\n\r\n", False, True),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: \r\n\r\n", False, False),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n", False, True),
        (b"HTTP/1.1 103 Early Hints\r\n\r", False, False),
        (b"HTTP/1.0 200 OK\r\nContent-Length: 4\r\n\r\n\x00\x01\x02\x03", True, True),
    ]
    for payload, exp0, exp1 in cases:
        answer.write_bytes(payload)
        for e, expected in ((0, exp0), (1, exp1)):
            result = subprocess.run(
                ["bash", "-c", f'S={shlex.quote(str(tmp_path))}\n{whole_fn}\nwhole {e}'],
                capture_output=True, text=True, timeout=10,
            )
            assert (result.returncode == 0) is expected, (payload, e, result)


_MAX_PREREQUISITES = QaLanePrerequisites(executables=tuple(f"tool-{i:027d}" for i in range(16)))


@pytest.mark.parametrize("prerequisites", [QaLanePrerequisites(), _MAX_PREREQUISITES],
                         ids=["undeclared", "max-prerequisites"])
def test_signed_long_cloud_brief_fits_launch_argument_cap(prerequisites: QaLanePrerequisites) -> None:
    storage = _s3_storage(endpoint="https://store.example")
    for count, include_startup in ((34, True), (37, False)):
        scenarios = tuple(
            Scenario(
                id=s_id(f"qa-{n}"),
                criterion=f"ac-{n}",
                steps=("open the home page",),
                pass_test="the page shows its title",
                pack="demo",
                save=("after-screenshot.png", "pass-test-output.txt"),
            )
            for n in range(1, count + 1)
        )
        links = links_for_lane(
            "run-784-claude-cloud", 1, ("demo",), 300,
            storage=storage, repo="maxharris1/factory",
            scenario_ids=(s.id for s in scenarios),
            include_startup=include_startup,
        )
        lane = replace(QA_FACTS.lane_config, prerequisites=prerequisites)
        facts = replace(QA_FACTS, scenarios=scenarios, links=links, lane_config=lane)
        brief = render_qa_brief(facts, "claude-cloud")
        assert len(brief.encode("utf-8")) < LAUNCH_ARGUMENT_CAP, (count, include_startup, len(brief.encode("utf-8")))


_SINGLE_RECV_UNDELIMITED_LANE = (
    "import socket, sys\n"
    "s = socket.socket(fileno=int(sys.argv[1])); s.listen(8)\n"
    "while True:\n"
    "    c, _ = s.accept()\n"
    "    req = c.recv(4096)\n"
    "    if not req.endswith(b'\\r\\n\\r\\n'): c.close(); sys.exit(7)\n"
    "    c.sendall(b'HTTP/1.0 200 OK\\r\\n\\r\\nok'); c.close()\n"
)


def test_boot_probe_sends_request_atomically_to_single_recv_lane(tmp_path: Path) -> None:
    if not (shutil.which("ss") or shutil.which("lsof")):
        pytest.skip("no listener backend here")
    pid = tmp_path / "lane.pid"
    held = reserved_port(inheritable=True)
    sock = held.__enter__()
    port = port_of(sock)
    (tmp_path / "lane.py").write_text(_SINGLE_RECV_UNDELIMITED_LANE)
    facts = _with_startup(verify=None, lane_config=replace(
        QA_FACTS.lane_config, recover=None, doctor=(), base_url=f"http://127.0.0.1:{port}/",
        boot=f"echo $$ > {pid}; exec {shlex.quote(sys.executable)} {tmp_path / 'lane.py'} {sock.fileno()}",
    ))
    (tmp_path / "wt").mkdir()
    block = brief_block(render_qa_brief(facts, "claude-cloud"), "Boot")
    paths, env = {f"/tmp/swarm-{facts.pr}": tmp_path / "swarm"}, recording_env(tmp_path)
    try:
        booted = run_script(block, tmp_path / "wt", paths, env=env, timeout=30, pass_fds=(sock.fileno(),))
        assert booted.returncode == 0 and "boot_seconds" in booted.stdout, booted
        for _ in range(5):
            reused = run_script(block, tmp_path / "wt", paths, env=env, timeout=30)
            assert reused.returncode == 0 and "reused" in reused.stdout, reused
    finally:
        held.__exit__(None, None, None)
        with suppress(FileNotFoundError, ValueError, ProcessLookupError):
            os.killpg(int(pid.read_text()), 9)


def test_telemetry_constants_and_cloud_template_contract() -> None:
    assert qa_brief.TELEMETRY_CONNECT_TIMEOUT == 5
    assert qa_brief.TELEMETRY_MAX_TIME == 15
    assert qa_brief.TELEMETRY_TOTAL_WAIT_SECONDS == 45

    facts = _with_startup(_with_checkpoints())
    claude = render_qa_brief(facts, "claude-cloud")
    cursor = render_qa_brief(facts, "cursor-cloud")
    assert claude.encode("utf-8") == cursor.encode("utf-8")

    parts = sections(claude)
    helper = "/tmp/swarm-42/telemetry-1.sh"
    wait = "/tmp/swarm-42/telemetry-1.wait"
    for name in ("Evidence", "Verdict checkpoint"):
        assert helper in parts[name]
        assert wait in parts[name]
        assert "--max-time 10" not in parts[name]
        assert " -L " not in parts[name] and "--retry" not in parts[name]

    assert "BLOCKED" in parts["Verdict checkpoint"] and "skip" in parts["Verdict checkpoint"].lower()
    assert claude.count("--max-time 10") == len(STARTUP_PHASES)

    expected_keys = [
        *(c.image.key for c in facts.links.checkpoints),
        *(c.note.key for c in facts.links.checkpoints),
        facts.links.verdict.key,
        facts.links.result.key,
        facts.links.bundle.key,
    ]
    for key in expected_keys:
        matching = [line for line in claude.splitlines() if f"key={key}" in line]
        assert len(matching) == 1, (key, matching)


TELEMETRY = "https://telemetry.example.com/factory-qa"
RUNNERS = ("claude-cloud", "cursor-cloud")
LANE_SECTIONS = ("Evidence", "Verdict checkpoint", "Hand-over")
DELIVERY = ["result.json", "bundle-1.tar.gz"]


@dataclass(frozen=True)
class _Hit:
    path: str
    key: str
    name: str
    status: int
    body: bytes


def _form_parts(content_type: str, body: bytes) -> tuple[str, str, bytes]:
    message = BytesParser(policy=HTTP).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
    fields = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
    upload = fields["file"]
    return fields["key"].get_payload(decode=True).decode(), upload.get_filename(), upload.get_payload(decode=True)


CUT_SHORT = 0


@contextmanager
def _telemetry_receiver(
    rules: dict[str, tuple[int, float] | list[tuple[int, float]]] | None = None,
) -> Iterator[tuple[str, list[_Hit]]]:
    hits: list[_Hit] = []
    lock = threading.Lock()
    seen: dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with lock:
                hits.append(_Hit(self.path, "", "", 404, b""))
            self._reply(404)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            key, name, upload = _form_parts(self.headers["Content-Type"], body)
            suffix, rule = next(
                ((suffix, rule) for suffix, rule in (rules or {}).items() if key.endswith(suffix)), ("", (204, 0.0))
            )
            with lock:
                seen[suffix] = seen.get(suffix, 0) + 1
                status, delay = rule[min(seen[suffix], len(rule)) - 1] if isinstance(rule, list) else rule
                hits.append(_Hit(self.path, key, name, status, upload))
            time.sleep(delay)
            self._reply(status)

        def _reply(self, status: int) -> None:
            with suppress(BrokenPipeError, ConnectionResetError):
                if status == CUT_SHORT:
                    self.send_response(200)
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"short")
                    self.close_connection = True
                    return
                self.send_response(status)
                if 300 <= status < 400:
                    self.send_header("Location", "/redirected")
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/factory-qa", hits
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def _silent_tls() -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        yield f"https://127.0.0.1:{listener.getsockname()[1]}/factory-qa"


def _telemetry_facts() -> LaneFacts:
    facts = _with_startup(_with_checkpoints())
    checkpoints = tuple(
        replace(c, image=replace(c.image, url=TELEMETRY), note=replace(c.note, url=TELEMETRY))
        for c in facts.links.checkpoints
    )
    verdict = replace(facts.links.verdict, url=TELEMETRY)
    return replace(facts, links=replace(facts.links, checkpoints=checkpoints, verdict=verdict))


TELEMETRY_FACTS = _telemetry_facts()
TELEMETRY_KEYS = (
    *(key for c in TELEMETRY_FACTS.links.checkpoints for key in (c.image.key, c.note.key)),
    TELEMETRY_FACTS.links.verdict.key,
)


def _scale(monkeypatch: pytest.MonkeyPatch, connect: float, max_time: float, total: float) -> None:
    monkeypatch.setattr(qa_brief, "TELEMETRY_CONNECT_TIMEOUT", connect)
    monkeypatch.setattr(qa_brief, "TELEMETRY_MAX_TIME", max_time)
    monkeypatch.setattr(qa_brief, "TELEMETRY_TOTAL_WAIT_SECONDS", total)


def _write_agent_files(swarm: Path, *, skip_notes: tuple[str, ...] = (), facts: LaneFacts = TELEMETRY_FACTS) -> None:
    worker = swarm / "worker-1"
    for scenario in facts.scenarios:
        (worker / scenario.id).mkdir(parents=True)
        (worker / scenario.id / "after-screenshot.png").write_bytes(b"\x89PNG " + scenario.id.encode())
        if scenario.id not in skip_notes:
            note = {"scenario": scenario.id, "result": "verified", "note": f"saw {scenario.id}"}
            (swarm / f"checkpoint-1-{scenario.id}.json").write_text(json.dumps(note))
    (worker / "result.json").write_text('{"verdict": "pass"}\n')


def _run_lane(
    brief: str, tmp_path: Path, urls: dict[str, str], sections: tuple[str, ...] = LANE_SECTIONS
) -> float:
    swarm = tmp_path / "swarm"
    paths = {"/tmp/swarm-42": swarm, **urls}
    started = time.monotonic()
    for section in sections:
        proc = run_brief_block(brief, section, tmp_path, paths, timeout=10)
        assert proc.returncode == 0, (section, proc.stderr)
    return time.monotonic() - started


def _waits(swarm: Path) -> list[float]:
    return [float(line) for line in (swarm / "telemetry-1.wait").read_text().split()]


def _telemetry_hits(hits: list[_Hit]) -> list[str]:
    return [hit.key for hit in hits if hit.key in TELEMETRY_KEYS]


def _worker_digest(worker: Path) -> dict[str, str]:
    return {str(p.relative_to(worker)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(worker.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("runner", RUNNERS)
class TestTelemetry:
    def test_telemetry_returns_early_on_2xx(
        self, runner: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _scale(monkeypatch, connect=2, max_time=5, total=10)
        _write_agent_files(tmp_path / "swarm")
        with _telemetry_receiver() as (url, hits):
            elapsed = _run_lane(render_qa_brief(TELEMETRY_FACTS, runner), tmp_path, {UPLOADS: url, TELEMETRY: url})

        assert elapsed < 1, elapsed
        assert sorted(_telemetry_hits(hits)) == sorted(TELEMETRY_KEYS)
        assert [hit.name for hit in hits[-2:]] == DELIVERY
        waits = _waits(tmp_path / "swarm")
        assert len(waits) == len(TELEMETRY_KEYS)
        assert sum(waits) < 1, waits

    def test_telemetry_connect_timeout_continues(
        self, runner: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _scale(monkeypatch, connect=0.2, max_time=1.0, total=2.0)
        _write_agent_files(tmp_path / "swarm")
        with _silent_tls() as silent, _telemetry_receiver() as (url, hits):
            _run_lane(render_qa_brief(TELEMETRY_FACTS, runner), tmp_path, {UPLOADS: url, TELEMETRY: silent})

        waits = _waits(tmp_path / "swarm")
        assert len(waits) == len(TELEMETRY_KEYS)
        assert all(0.1 < wait <= 0.35 for wait in waits), waits
        assert [hit.name for hit in hits] == DELIVERY
        assert all(hit.status == 204 for hit in hits)

    @pytest.mark.parametrize(
        "stalled", ["live/s-1.png", "live/s-1.json", "verdict.json"], ids=["image", "note", "verdict"]
    )
    def test_stalled_body_ack_still_delivers_result_and_bundle(
        self, runner: str, stalled: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _scale(monkeypatch, connect=0.2, max_time=0.3, total=1.0)
        _write_agent_files(tmp_path / "swarm")
        with _telemetry_receiver({stalled: (204, 1.8)}) as (url, hits):
            elapsed = _run_lane(render_qa_brief(TELEMETRY_FACTS, runner), tmp_path, {UPLOADS: url, TELEMETRY: url})

        assert elapsed < 1.2, elapsed
        assert [hit.name for hit in hits[-2:]] == DELIVERY
        assert sorted(_telemetry_hits(hits)) == sorted(TELEMETRY_KEYS)
        assert any(key.endswith(stalled) for key in _telemetry_hits(hits))

    @pytest.mark.parametrize("status", [301, 307, 403, 500])
    def test_telemetry_error_response_is_one_attempt(
        self, runner: str, status: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _scale(monkeypatch, connect=2, max_time=5, total=10)
        _write_agent_files(tmp_path / "swarm")
        rules = {key: (status, 0.0) for key in TELEMETRY_KEYS}
        with _telemetry_receiver(rules) as (url, hits):
            _run_lane(render_qa_brief(TELEMETRY_FACTS, runner), tmp_path, {UPLOADS: url, TELEMETRY: url})

        assert sorted(_telemetry_hits(hits)) == sorted(TELEMETRY_KEYS)
        assert all(hit.path == "/factory-qa" for hit in hits)
        assert [(hit.name, hit.status) for hit in hits[-2:]] == [(name, 204) for name in DELIVERY]

    def test_slow_optional_posts_hit_accumulated_wait_cap(
        self, runner: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _scale(monkeypatch, connect=0.2, max_time=0.3, total=0.5)
        _write_agent_files(tmp_path / "swarm")
        rules = {key: (204, 1.5) for key in TELEMETRY_KEYS}
        with _telemetry_receiver(rules) as (url, hits):
            elapsed = _run_lane(render_qa_brief(TELEMETRY_FACTS, runner), tmp_path, {UPLOADS: url, TELEMETRY: url})

        assert elapsed < 1.2, elapsed
        assert sum(_waits(tmp_path / "swarm")) <= 0.6
        sent = _telemetry_hits(hits)
        assert 0 < len(sent) < len(TELEMETRY_KEYS)
        assert len(set(sent)) == len(sent)
        assert TELEMETRY_FACTS.links.verdict.key not in sent
        assert [hit.name for hit in hits[-2:]] == DELIVERY

    def test_early_blocked_skips_verdict_and_still_hands_over(self, runner: str, tmp_path: Path) -> None:
        brief = render_qa_brief(TELEMETRY_FACTS, runner)
        verdict = sections(brief)["Verdict checkpoint"]
        assert "skip if you stopped early with `BLOCKED`" in verdict
        assert "telemetry-1.sh" not in brief_block(brief, "Hand-over")
        swarm = tmp_path / "swarm"
        blocked = b'{"verdict": "BLOCKED", "reason": "boot failed"}\n'
        (swarm / "worker-1").mkdir(parents=True)
        (swarm / "worker-1" / "result.json").write_bytes(blocked)

        with _telemetry_receiver() as (url, hits):
            _run_lane(brief, tmp_path, {UPLOADS: url, TELEMETRY: url}, sections=("Hand-over",))

        assert [hit.name for hit in hits] == DELIVERY
        assert hits[0].body == blocked
        assert not (swarm / "verdict-1.json").exists()
        assert not (swarm / "telemetry-1.sh").exists()
        assert not (swarm / "telemetry-1.wait").exists()

    def test_telemetry_invents_no_observations(
        self, runner: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _scale(monkeypatch, connect=2, max_time=5, total=10)
        swarm = tmp_path / "swarm"
        worker = swarm / "worker-1"
        _write_agent_files(swarm, skip_notes=("s-2",))
        before = _worker_digest(worker)
        brief = render_qa_brief(TELEMETRY_FACTS, runner)

        with _telemetry_receiver({"live/s-1.json": (500, 0.0)}) as (url, hits):
            _run_lane(brief, tmp_path, {UPLOADS: url, TELEMETRY: url}, sections=("Evidence", "Verdict checkpoint"))
            telemetry = list(hits)
            _run_lane(brief, tmp_path, {UPLOADS: url, TELEMETRY: url}, sections=("Hand-over",))

        on_disk = {TELEMETRY_FACTS.links.verdict.key: swarm / "verdict-1.json"}
        for c in TELEMETRY_FACTS.links.checkpoints:
            on_disk[c.image.key] = worker / c.scenario_id / "after-screenshot.png"
            on_disk[c.note.key] = swarm / f"checkpoint-1-{c.scenario_id}.json"
        for hit in telemetry:
            assert hit.body == on_disk[hit.key].read_bytes(), hit
        missing = next(c.note.key for c in TELEMETRY_FACTS.links.checkpoints if c.scenario_id == "s-2")
        assert missing not in _telemetry_hits(telemetry)
        assert len(telemetry) == len(TELEMETRY_KEYS) - 1
        assert not (swarm / "checkpoint-1-s-2.json").exists()

        marker = next(hit for hit in telemetry if hit.name == "verdict-1.json")
        assert json.loads(marker.body) == {
            "run_id": TELEMETRY_FACTS.run_id, "lane": TELEMETRY_FACTS.lane, "commit": TELEMETRY_FACTS.commit,
        }

        assert _worker_digest(worker) == before
        assert hits[-2].body == (worker / "result.json").read_bytes() == b'{"verdict": "pass"}\n'
        with tarfile.open(fileobj=io.BytesIO(hits[-1].body)) as bundle:
            names = bundle.getnames()
        assert not [name for name in names if "telemetry-" in name or "checkpoint-" in name], names
        assert "./result.json" in names


HANDOVER_FACTS = _with_startup()
SIGNED = tuple(
    value for link in (HANDOVER_FACTS.links.result, HANDOVER_FACTS.links.bundle) for value in link.fields.values()
)


def _scale_handover(
    monkeypatch: pytest.MonkeyPatch, *, result: int = 1, bundle: int = 1, budget: int = 10,
) -> None:
    monkeypatch.setattr(qa_brief, "HANDOVER_CONNECT_TIMEOUT", 1)
    monkeypatch.setattr(qa_brief, "HANDOVER_RESULT_MAX_TIME", result)
    monkeypatch.setattr(qa_brief, "HANDOVER_BUNDLE_MAX_TIME", bundle)
    monkeypatch.setattr(qa_brief, "HANDOVER_BUDGET_SECONDS", budget)


def _worker(tmp_path: Path) -> Path:
    worker = tmp_path / "swarm" / "worker-1"
    worker.mkdir(parents=True)
    (worker / "result.json").write_text("{}\n")
    return worker


def _hand_over(
    brief: str, tmp_path: Path, url: str, *, shell: str = "sh", env: dict[str, str] = GIT_ENV, runs: int = 1,
    errexit: bool = False, pipefail: bool = False,
) -> tuple[list[subprocess.CompletedProcess[str]], float]:
    paths = {"/tmp/swarm-42": tmp_path / "swarm", UPLOADS: url}
    done = []
    started = time.monotonic()
    for _ in range(runs):
        done.append(run_brief_block(
            brief, "Hand-over", tmp_path, paths, env=env, errexit=errexit, shell=shell, pipefail=pipefail, timeout=30,
        ))
    return done, time.monotonic() - started


def _last_line(run: subprocess.CompletedProcess[str]) -> str:
    return run.stdout.splitlines()[-1]


def test_handover_constants_fit_the_margin() -> None:
    from lib.qa_exploration import HANDOVER_MARGIN_MINUTES

    assert (qa_brief.STARTUP_CONNECT_TIMEOUT, qa_brief.STARTUP_MAX_TIME) == (5, 10)
    assert (
        qa_brief.HANDOVER_CONNECT_TIMEOUT, qa_brief.HANDOVER_RESULT_MAX_TIME, qa_brief.HANDOVER_BUNDLE_MAX_TIME,
        qa_brief.HANDOVER_MAX_ATTEMPTS, qa_brief.HANDOVER_BUDGET_SECONDS,
    ) == (10, 20, 120, 2, 240)
    assert qa_brief.HANDOVER_BUDGET_SECONDS < HANDOVER_MARGIN_MINUTES * 60
    commands = _commands(sections(render_qa_brief(HANDOVER_FACTS, "claude-cloud"))["Hand-over"])
    assert _result_post(HANDOVER_FACTS) in commands and _bundle_post(HANDOVER_FACTS) in commands
    words = [arg for line in commands for arg in line]
    assert not [arg for arg in words if arg.startswith("--retry") or arg in ("-L", "--location")]


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize("runner", RUNNERS)
def test_handover_delivers_a_realistic_bundle(runner: str, shell: str, tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    (worker / "s-1").mkdir()
    artifact = os.urandom(8 * 1024 * 1024)
    (worker / "s-1" / "trace.zip").write_bytes(artifact)
    (worker / "result.json").write_text('{"status": "PASS"}\n')
    with _telemetry_receiver() as (url, hits):
        runs, elapsed = _hand_over(render_qa_brief(HANDOVER_FACTS, runner), tmp_path, url, shell=shell)

    assert runs[0].returncode == 0, runs[0].stderr
    assert runs[0].stdout.splitlines() == [
        "hand-over: result.json confirmed (204)", "hand-over: bundle confirmed (204)", "Hand-over complete",
    ]
    assert elapsed < qa_brief.HANDOVER_RESULT_MAX_TIME, elapsed
    assert [hit.name for hit in hits] == DELIVERY
    assert hits[0].body == b'{"status": "PASS"}\n'
    with tarfile.open(fileobj=io.BytesIO(hits[1].body)) as bundle:
        packed = bundle.extractfile("./s-1/trace.zip").read()
    assert hashlib.sha256(packed).digest() == hashlib.sha256(artifact).digest()


FAULTS = {
    "500": ((500, 0.0), "not delivered"),
    "301": ((301, 0.0), "not delivered"),
    "slow": ((204, 2.5), "delivery unknown"),
    "cut-short": ((CUT_SHORT, 0.0), "delivery unknown"),
}


@pytest.mark.parametrize("fault", sorted(FAULTS))
@pytest.mark.parametrize("failing", ["result.json", "bundle"])
def test_handover_fault_stops_and_names_its_delivery(
    failing: str, fault: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scale_handover(monkeypatch)
    _worker(tmp_path)
    rule, delivery = FAULTS[fault]
    suffix = "result.json" if failing == "result.json" else "bundle.tar.gz"
    with _telemetry_receiver({suffix: rule}) as (url, hits):
        runs, _ = _hand_over(render_qa_brief(HANDOVER_FACTS, "claude-cloud"), tmp_path, url)

    assert runs[0].returncode != 0
    assert _last_line(runs[0]) == f"Hand-over incomplete: {failing}, {delivery}"
    attempts = [DELIVERY[DELIVERY.index("result.json" if failing == "result.json" else "bundle-1.tar.gz")]] * 2
    assert [hit.name for hit in hits] == (attempts if failing == "result.json" else ["result.json", *attempts])
    assert bool(list((tmp_path / "swarm").glob("handover-1-*/bundle-1.tar.gz"))) == (failing != "result.json")


def test_handover_prose_states_the_retry_and_stop_rule() -> None:
    handover = sections(render_qa_brief(HANDOVER_FACTS, "claude-cloud"))["Hand-over"]
    assert all(phrase in handover for phrase in (
        "run this block once", "It tries up to 2 times in 240 seconds",
        "Unless its last line is `Hand-over complete`", "end your reply with it", "never call the lane passed",
    ))


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_handover_retries_once_after_a_failed_result(shell: str, tmp_path: Path) -> None:
    _worker(tmp_path)
    with _telemetry_receiver({"result.json": [(500, 0.0), (204, 0.0)]}) as (url, hits):
        runs, _ = _hand_over(render_qa_brief(HANDOVER_FACTS, "claude-cloud"), tmp_path, url, shell=shell)

    assert runs[0].returncode == 0, runs[0].stderr
    assert _last_line(runs[0]) == "Hand-over complete"
    assert [(hit.name, hit.status) for hit in hits] == [
        ("result.json", 500), ("result.json", 204), ("bundle-1.tar.gz", 204),
    ]


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize(("first", "second", "delivery"), [
    (CUT_SHORT, 403, "delivery unknown"),
    (403, CUT_SHORT, "delivery unknown"),
    (403, 403, "not delivered"),
])
def test_handover_keeps_an_unknown_delivery_across_attempts(
    first: int, second: int, delivery: str, shell: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scale_handover(monkeypatch)
    _worker(tmp_path)
    with _telemetry_receiver({"result.json": [(first, 0.0), (second, 0.0)]}) as (url, hits):
        runs, _ = _hand_over(render_qa_brief(HANDOVER_FACTS, "claude-cloud"), tmp_path, url, shell=shell)

    assert [(hit.name, hit.status) for hit in hits] == [("result.json", first), ("result.json", second)]
    assert runs[0].returncode != 0
    assert _last_line(runs[0]) == f"Hand-over incomplete: result.json, {delivery}"


@pytest.mark.parametrize(("result", "bundle", "steps"), [
    ([(204, 0.0)], [(403, 0.0), (CUT_SHORT, 0.0)], [
        "hand-over: result.json confirmed (204)",
        "hand-over: bundle not delivered (curl 0, HTTP 403)",
        "hand-over: bundle delivery unknown (curl 18)",
        "Hand-over incomplete: bundle, delivery unknown",
    ]),
    ([(403, 0.0), (CUT_SHORT, 0.0)], [(204, 0.0)], [
        "hand-over: result.json not delivered (curl 0, HTTP 403)",
        "hand-over: result.json delivery unknown (curl 18)",
        "Hand-over incomplete: result.json, delivery unknown",
    ]),
])
def test_handover_labels_each_step_without_signed_fields(
    result: list, bundle: list, steps: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scale_handover(monkeypatch)
    _worker(tmp_path)
    with _telemetry_receiver({"result.json": result, "bundle.tar.gz": bundle}) as (url, _):
        runs, _ = _hand_over(render_qa_brief(HANDOVER_FACTS, "claude-cloud"), tmp_path, url)

    assert runs[0].stdout.splitlines() == steps
    assert not [value for value in SIGNED if value in runs[0].stdout + runs[0].stderr]


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_handover_stops_slow_bundles_within_one_budget(
    shell: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scale_handover(monkeypatch, bundle=2, budget=3)
    _worker(tmp_path)
    brief = render_qa_brief(HANDOVER_FACTS, "claude-cloud")
    with _telemetry_receiver({"bundle.tar.gz": (204, 4.0)}) as (url, hits):
        first, elapsed = _hand_over(brief, tmp_path, url, shell=shell)
        while time.time() <= int(next((tmp_path / "swarm").glob("handover-1-*.end")).read_text()):
            time.sleep(0.1)
        rerun, _ = _hand_over(brief, tmp_path, url, shell=shell)

    lines = first[0].stdout.splitlines()
    assert lines[:2] == ["hand-over: result.json confirmed (204)", "hand-over: bundle delivery unknown (curl 28)"]
    assert lines[-1] == "Hand-over incomplete: bundle, delivery unknown"
    assert set(lines[1:-1]) <= {"hand-over: bundle delivery unknown (curl 28)", "hand-over: bundle out of time"}
    assert elapsed < 3 + 1.5, elapsed
    assert [hit.name for hit in hits][:2] == DELIVERY and len(hits) <= 3
    assert rerun[0].stdout.splitlines() == [
        "hand-over: bundle out of time", "hand-over: bundle out of time", "Hand-over incomplete: bundle, delivery unknown",
    ]


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_handover_packing_counts_against_the_budget(
    shell: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scale_handover(monkeypatch, budget=2)
    _worker(tmp_path)
    tar = tmp_path / "bin" / "tar"
    tar.parent.mkdir()
    tar.write_text("#!/bin/sh\nexec sleep 30\n")
    tar.chmod(0o755)
    env = {**GIT_ENV, "PATH": f"{tar.parent}:{os.environ['PATH']}"}
    with _telemetry_receiver() as (url, hits):
        runs, elapsed = _hand_over(render_qa_brief(HANDOVER_FACTS, "claude-cloud"), tmp_path, url, shell=shell, env=env)

    assert [hit.name for hit in hits] == ["result.json"]
    assert runs[0].stdout.splitlines()[1:] == ["hand-over: bundle out of time", "Hand-over incomplete: bundle, not delivered"]
    assert elapsed < 2 + 1.5, elapsed


def _next_run(facts: LaneFacts, run_id: str) -> LaneFacts:
    def fresh(link: UploadLink) -> UploadLink:
        key = link.key.replace(facts.run_id, run_id)
        return replace(link, key=key, fields={**link.fields, "key": key})

    links = replace(facts.links, result=fresh(facts.links.result), bundle=fresh(facts.links.bundle))
    return replace(facts, run_id=run_id, links=links)


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize("change", [
    {"attempt": 2}, {"commit": "c" * 40}, {"run_id": "qa-run-8"},
])
def test_handover_resends_both_objects_for_a_new_identity(
    change: dict[str, object], shell: str, tmp_path: Path
) -> None:
    worker = _worker(tmp_path)
    (worker / "result.json").write_text('{"status": "ISSUES"}\n')
    later = _next_run(HANDOVER_FACTS, change["run_id"]) if "run_id" in change else replace(HANDOVER_FACTS, **change)
    with _telemetry_receiver() as (url, hits):
        first, _ = _hand_over(render_qa_brief(HANDOVER_FACTS, "claude-cloud"), tmp_path, url, shell=shell)
        (worker / "result.json").write_text('{"status": "PASS"}\n')
        second, _ = _hand_over(render_qa_brief(later, "claude-cloud"), tmp_path, url, shell=shell)

    assert _last_line(first[0]) == _last_line(second[0]) == "Hand-over complete"
    assert [(hit.key, hit.status) for hit in hits] == [
        (HANDOVER_FACTS.links.result.key, 204), (HANDOVER_FACTS.links.bundle.key, 204),
        (later.links.result.key, 204), (later.links.bundle.key, 204),
    ]
    assert hits[2].body == b'{"status": "PASS"}\n'
    with tarfile.open(fileobj=io.BytesIO(hits[3].body)) as bundle:
        assert bundle.extractfile("./result.json").read() == b'{"status": "PASS"}\n'


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_handover_repacks_for_a_new_run_after_a_refused_bundle(shell: str, tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    (worker / "result.json").write_text('{"run": 7}\n')
    later = _next_run(HANDOVER_FACTS, "qa-run-8")
    rules = {HANDOVER_FACTS.links.bundle.key: (403, 0.0)}
    with _telemetry_receiver(rules) as (url, hits):
        first, _ = _hand_over(render_qa_brief(HANDOVER_FACTS, "claude-cloud"), tmp_path, url, shell=shell)
        (worker / "result.json").write_text('{"run": 8}\n')
        second, _ = _hand_over(render_qa_brief(later, "claude-cloud"), tmp_path, url, shell=shell)

    assert _last_line(first[0]) == "Hand-over incomplete: bundle, not delivered"
    assert _last_line(second[0]) == "Hand-over complete"
    assert [hit.key for hit in hits][3:] == [later.links.result.key, later.links.bundle.key]
    assert hits[3].body == b'{"run": 8}\n'
    with tarfile.open(fileobj=io.BytesIO(hits[4].body)) as bundle:
        assert bundle.extractfile("./result.json").read() == b'{"run": 8}\n'


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_handover_retry_of_an_older_run_keeps_its_own_bundle(shell: str, tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    (worker / "result.json").write_text('{"status": "ISSUES"}\n')
    later = _next_run(HANDOVER_FACTS, "qa-run-8")
    rules = {HANDOVER_FACTS.links.bundle.key: [(403, 2.5), (204, 0.0)]}
    with _telemetry_receiver(rules) as (url, hits):
        older = []
        block = threading.Thread(target=lambda: older.append(
            _hand_over(render_qa_brief(HANDOVER_FACTS, "claude-cloud"), tmp_path, url, shell=shell)[0][0]
        ))
        block.start()
        deadline = time.monotonic() + 30
        while len(hits) < 2 and block.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(hits) >= 2, older
        (worker / "result.json").write_text('{"status": "PASS"}\n')
        newer, _ = _hand_over(render_qa_brief(later, "claude-cloud"), tmp_path, url, shell=shell)
        (worker / "result.json").write_text('{"status": "ISSUES"}\n')
        block.join()

    assert _last_line(newer[0]) == _last_line(older[0]) == "Hand-over complete"
    bundles = {hit.key: hit.body for hit in hits if hit.status == 204 and hit.key.endswith("bundle.tar.gz")}
    for facts, status in ((HANDOVER_FACTS, b"ISSUES"), (later, b"PASS")):
        with tarfile.open(fileobj=io.BytesIO(bundles[facts.links.bundle.key])) as bundle:
            assert bundle.extractfile("./result.json").read() == b'{"status": "%s"}\n' % status


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_handover_rerun_of_the_same_identity_keeps_its_state(shell: str, tmp_path: Path) -> None:
    _worker(tmp_path)
    with _telemetry_receiver() as (url, hits):
        runs, _ = _hand_over(render_qa_brief(HANDOVER_FACTS, "claude-cloud"), tmp_path, url, shell=shell, runs=2)

    assert [_last_line(run) for run in runs] == ["Hand-over complete"] * 2
    assert [hit.name for hit in hits] == DELIVERY


def _bundle_digest(body: bytes) -> dict[str, str]:
    with tarfile.open(fileobj=io.BytesIO(body)) as bundle:
        return {
            member.name.removeprefix("./"): hashlib.sha256(bundle.extractfile(member).read()).hexdigest()
            for member in bundle.getmembers() if member.isfile()
        }


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize("runner", RUNNERS)
def test_healthy_lane_keeps_order_caps_and_gates(runner: str, shell: str, tmp_path: Path) -> None:
    brief = render_qa_brief(TELEMETRY_FACTS, runner)
    parts = sections(brief)
    assert not re.search(r"--retry|--location|\s-L\s", brief)
    startup = [line for line in brief.splitlines() if "/live/startup/" in line and "curl" in line]
    assert len(startup) == len(STARTUP_PHASES)
    assert all(
        f"--connect-timeout {qa_brief.STARTUP_CONNECT_TIMEOUT} --max-time {qa_brief.STARTUP_MAX_TIME} " in line
        and line.endswith("|| true") for line in startup
    )
    cap = (f"-v b={qa_brief.TELEMETRY_TOTAL_WAIT_SECONDS} -v m={qa_brief.TELEMETRY_MAX_TIME} "
           f"-v c={qa_brief.TELEMETRY_CONNECT_TIMEOUT}")
    for name in ("Evidence", "Verdict checkpoint"):
        posts = [line for line in brief_block(brief, name).splitlines() if "file=@" in line]
        assert cap in parts[name] and posts
        assert all(line.startswith("sh /tmp/swarm-42/telemetry-1.sh ") and line.endswith("|| true") for line in posts)
    handover = brief_block(brief, "Hand-over")
    for limit in (
        f"--connect-timeout {qa_brief.HANDOVER_CONNECT_TIMEOUT} --max-time $r ",
        f"up result.json {qa_brief.HANDOVER_RESULT_MAX_TIME} ", f"up bundle {qa_brief.HANDOVER_BUNDLE_MAX_TIME} ",
        f"for a in {' '.join(map(str, range(1, qa_brief.HANDOVER_MAX_ATTEMPTS + 1)))}; do",
        f"+ {qa_brief.HANDOVER_BUDGET_SECONDS}))",
    ):
        assert limit in handover, limit

    swarm = tmp_path / "swarm"
    worker = swarm / "worker-1"
    _write_agent_files(swarm)
    before = _worker_digest(worker)
    with _telemetry_receiver() as (url, hits):
        paths = {"/tmp/swarm-42": swarm, UPLOADS: url, TELEMETRY: url}
        runs = [
            run_brief_block(brief, name, tmp_path, paths, shell=shell, errexit=False)
            for name in LANE_SECTIONS
        ]

    assert [run.returncode for run in runs] == [0, 0, 0], [run.stderr for run in runs]
    assert runs[-1].stdout.splitlines() == [
        "hand-over: result.json confirmed (204)", "hand-over: bundle confirmed (204)", "Hand-over complete",
    ]
    links = TELEMETRY_FACTS.links
    assert [hit.key for hit in hits] == [
        *(key for c in links.checkpoints for key in (c.image.key, c.note.key)),
        links.verdict.key, links.result.key, links.bundle.key,
    ]
    on_disk = {links.verdict.key: swarm / "verdict-1.json", links.result.key: worker / "result.json"}
    for c in links.checkpoints:
        on_disk[c.image.key] = worker / c.scenario_id / "after-screenshot.png"
        on_disk[c.note.key] = swarm / f"checkpoint-1-{c.scenario_id}.json"
    assert all(hit.body == on_disk[hit.key].read_bytes() for hit in hits[:-1])
    assert _worker_digest(worker) == before == _bundle_digest(hits[-1].body)
    assert len(_waits(swarm)) == len(TELEMETRY_KEYS)


SHELL_MODES = {
    "sh": ("sh", False, False),
    "sh -e": ("sh", True, False),
    "bash": ("bash", False, False),
    "bash -e": ("bash", True, False),
    "bash -o pipefail": ("bash", False, True),
    "bash -e -o pipefail": ("bash", True, True),
}
OUTCOMES = {
    "healthy": ({}, 0, ["result.json", "bundle-1.tar.gz"], "Hand-over complete"),
    "cut-short result": (
        {"result.json": (CUT_SHORT, 0.0)}, 1, ["result.json"] * 2,
        "Hand-over incomplete: result.json, delivery unknown",
    ),
    "500 bundle": (
        {"bundle.tar.gz": (500, 0.0)}, 1, ["result.json", *["bundle-1.tar.gz"] * 2],
        "Hand-over incomplete: bundle, not delivered",
    ),
}


@pytest.mark.parametrize("outcome", sorted(OUTCOMES))
@pytest.mark.parametrize("mode", sorted(SHELL_MODES))
def test_handover_shell_error_handling(
    mode: str, outcome: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell, errexit, pipefail = SHELL_MODES[mode]
    rules, code, names, last = OUTCOMES[outcome]
    _scale_handover(monkeypatch)
    _worker(tmp_path)
    with _telemetry_receiver(rules) as (url, hits):
        runs, _ = _hand_over(
            render_qa_brief(HANDOVER_FACTS, "claude-cloud"), tmp_path, url,
            shell=shell, errexit=errexit, pipefail=pipefail,
        )

    assert (runs[0].returncode, _last_line(runs[0])) == (code, last), runs[0].stderr
    assert [hit.name for hit in hits] == names
    assert len(runs[0].stdout.splitlines()) == len(names) + 1


def test_startup_receipts_honour_their_timing_controls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (qa_brief.STARTUP_CONNECT_TIMEOUT, qa_brief.STARTUP_MAX_TIME) == (5, 10)
    phases = ["checkout-start", "checkout", "boot", "ready", "doctor-passed"]
    (tmp_path / "prompt").mkdir()
    (tmp_path / "stalled").mkdir()
    with _telemetry_receiver() as (url, hits):
        started = time.monotonic()
        _, _, proc, _ = _run_startup(tmp_path / "prompt", fail=False, uploads=url)
        prompt = time.monotonic() - started
    assert proc.returncode == 0, proc.stderr
    assert [hit.name for hit in hits] == [f"{p}.json" for p in phases]

    monkeypatch.setattr(qa_brief, "STARTUP_CONNECT_TIMEOUT", 0.2)
    monkeypatch.setattr(qa_brief, "STARTUP_MAX_TIME", 0.5)
    with _telemetry_receiver({"json": (204, 3.0)}) as (url, hits):
        started = time.monotonic()
        _, _, proc, root = _run_startup(tmp_path / "stalled", fail=False, uploads=url)
        stalled = time.monotonic() - started

    assert proc.returncode == 0, proc.stderr
    assert (root / "wt" / "booted.txt").exists()
    assert [hit.name for hit in hits] == [f"{p}.json" for p in phases]
    assert 0.4 * len(phases) < stalled - prompt < 0.9 * len(phases), (prompt, stalled)


_HEARTBEAT = upload_link("live/heartbeat/attempt-1.txt")

_CLIS = ("supabase", "deno", "stripe")
_BOOT_FILE = "scripts/qa/boot-lane.sh"


def _npm_project(tmp_path: Path, missing: str | None) -> tuple[Path, str, dict[str, str]]:
    clone, head = _clone_without_remotes(tmp_path, tag_pr=True)
    _git("checkout", "--detach", head, cwd=clone)
    (clone / "package.json").write_text("{}")
    if missing != _BOOT_FILE:
        (clone / _BOOT_FILE).parent.mkdir(parents=True)
        (clone / _BOOT_FILE).write_text("touch ran-script\n")
    _git("add", ".", cwd=clone)
    _git("commit", "-m", "private-value", cwd=clone)
    sha = _git("rev-parse", "HEAD", cwd=clone)
    _git("checkout", "main", cwd=clone)
    if missing == _BOOT_FILE:
        (clone / _BOOT_FILE).parent.mkdir(parents=True)
        (clone / _BOOT_FILE).touch()

    tools = tmp_path / "bin"
    tools.mkdir()
    env = {**GIT_ENV, "PATH": f"{tools}:/usr/bin:/bin", "CANARY": "private-value"}
    for name in (*_CLIS, "npm"):
        if name == missing:
            assert shutil.which(name, path=env["PATH"]) is None
            continue
        script = "mkdir node_modules" if name == "npm" else 'echo "$CANARY"; touch "$0.ran"'
        (tools / name).write_text(f"#!/bin/sh\n{script}\n")
        (tools / name).chmod(0o755)
    return clone, sha, env


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("missing", [*_CLIS, _BOOT_FILE, None])
def test_missing_checkout_prerequisite_blocks_before_boot(
    tmp_path: Path, runner: str, missing: str | None, unused_base_url: str,
) -> None:
    clone, sha, env = _npm_project(tmp_path, missing)
    lane = QaLane(boot="npm ci && touch booted", base_url=unused_base_url,
                  prerequisites=QaLanePrerequisites(_CLIS, (_BOOT_FILE,)))
    facts = replace(QA_FACTS, commit=sha, lane_config=lane)
    brief = render_qa_brief(facts, runner)
    assert brief == render_qa_brief(facts, "claude-cloud")
    worktree = tmp_path / "private-value"
    swarm = tmp_path / "swarm"
    paths = {WORKTREE: worktree, "/tmp/swarm-42": swarm}
    script = "\n".join((brief_block(brief, "Exact commit"), f"cd {WORKTREE}", brief_block(brief, "Boot")))
    proc = run_script(script, clone, paths, env=env, timeout=10)
    assert _git("rev-parse", "HEAD", cwd=worktree) == sha
    assert not list((tmp_path / "bin").glob("*.ran"))
    assert not (worktree / "ran-script").exists()
    result = swarm / "worker-1/result.json"
    if missing is None:
        assert proc.returncode == 0, proc.stderr
        assert (worktree / "booted").exists()
        assert not result.exists()
        return

    assert proc.returncode != 0
    assert proc.stdout == f"Missing prerequisites: {missing}\n"
    assert not (worktree / "node_modules").exists()
    assert not (worktree / "booted").exists()
    assert env["CANARY"] not in result.read_text()
    commit = sections(brief)["Exact commit"]
    assert "Go straight to Hand-over" in commit and "Do not install, boot, run setup or wait for a reply" in commit
    assert "a declared prerequisite was missing" in sections(brief)["Result file"]
    with _telemetry_receiver() as (url, hits):
        (post,), _ = _hand_over(brief, tmp_path, url)
    assert post.returncode == 0, post.stderr
    assert [(h.name, h.status) for h in hits] == [("result.json", 204), ("bundle-1.tar.gz", 204)]
    assert hits[0].body == result.read_bytes()
    blocked = json.loads(hits[0].body)
    assert blocked["status"] == "BLOCKED" and blocked["missing"] == [missing]
    assert blocked["method"] == facts.verify
    row = LaneRow(
        lane_id="lane", run_id=facts.run_id, job_id="job", slice=0, kind=facts.kind, lane_no=facts.lane,
        scenarios=tuple(qa_id(s.id) for s in facts.scenarios), commit=sha, base_commit=facts.base_commit,
        runner=runner, agent_id=None, agent_url=None, state="running", attempt=1, reason=None, result=None,
        started_at=0, launch_called_at=None, pack_keys=None,
    )
    assert rejection(row, blocked, facts.verify) is None


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_undeclared_lane_brief_is_unchanged_by_empty_prerequisites(case: str) -> None:
    facts = QA_CASES[case]
    lane = replace(facts.lane_config, prerequisites=QaLanePrerequisites())
    brief = render_qa_brief(replace(facts, lane_config=lane), "cursor-cloud")
    assert brief == render_qa_snapshot(case)
    assert "Missing prerequisites" not in brief


@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize("heartbeat", [False, True])
def test_prerequisite_check_follows_checkout_receipts(tmp_path: Path, startup: bool, heartbeat: bool) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    lane = replace(QA_FACTS.lane_config, prerequisites=QaLanePrerequisites(boot_files=(_BOOT_FILE,)))
    facts = replace(QA_FACTS, commit=sha, lane_config=lane)
    if startup:
        facts = _with_startup(facts)
    if heartbeat:
        facts = replace(facts, links=replace(facts.links, heartbeat=_HEARTBEAT))
    brief = render_qa_brief(facts, "cursor-cloud")
    block = brief_block(brief, "Exact commit")
    assert block.index(_BOOT_FILE) > block.rfind("|| true")
    with _telemetry_receiver({"checkout.json": (503, 0)}) as (url, hits):
        paths = {WORKTREE: tmp_path / "wt", "/tmp/swarm-42": tmp_path / "swarm", UPLOADS: url}
        run = run_script(block, clone, paths, shell="sh")
    assert run.returncode != 0
    assert run.stdout == f"Missing prerequisites: {_BOOT_FILE}\n"
    receipts = [hit.name for hit in hits if hit.key != _HEARTBEAT.key]
    assert receipts == (["checkout-start.json", "checkout.json"] if startup else [])
    assert any(hit.key == _HEARTBEAT.key for hit in hits) == heartbeat
    assert json.loads((tmp_path / "swarm/worker-1/result.json").read_bytes())["missing"] == [_BOOT_FILE]


@pytest.mark.parametrize("startup", [False, True])
def test_wrong_checkout_never_reports_missing_prerequisites(tmp_path: Path, startup: bool) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    lane = replace(QA_FACTS.lane_config, prerequisites=QaLanePrerequisites(boot_files=(_BOOT_FILE,)))
    facts = replace(QA_FACTS, commit=sha, lane_config=lane)
    brief = render_qa_brief(_with_startup(facts) if startup else facts, "claude-cloud")
    block = brief_block(brief, "Exact commit").replace(f"{WORKTREE} {sha}", f"{WORKTREE} main")
    paths = {WORKTREE: tmp_path / "wt", "/tmp/swarm-42": tmp_path / "swarm"}
    run = run_script(block, clone, paths, env=recording_env(tmp_path), errexit=False)
    assert _git("rev-parse", "HEAD", cwd=tmp_path / "wt") != sha
    assert run.returncode != 0
    assert "Missing prerequisites" not in run.stdout
    assert not (tmp_path / "swarm/worker-1/result.json").exists()


def test_blocked_prerequisite_result_carries_only_declared_names(tmp_path: Path) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    names = _MAX_PREREQUISITES.executables
    lane = replace(QA_FACTS.lane_config, prerequisites=_MAX_PREREQUISITES)
    facts = replace(QA_FACTS, base_commit=sha, kind="base-check", lane_config=lane, verify=None)
    brief = render_qa_brief(facts, "cursor-cloud")
    paths = {WORKTREE: tmp_path / "canary", "/tmp/swarm-42": tmp_path / "swarm"}
    env = {**GIT_ENV, "CANARY": "canary", "PATH": "/usr/bin:/bin"}
    proc = run_brief_block(brief, "Exact commit", clone, paths, env=env)
    assert proc.returncode != 0
    assert proc.stdout == f"Missing prerequisites: {', '.join(names)}\n"
    data = (tmp_path / "swarm/worker-1/result.json").read_bytes()
    assert len(data) <= 2048 and b"canary" not in data
    assert json.loads(data) == {
        "run_id": facts.run_id, "lane": 1, "kind": "base-check", "commit": sha, "base_commit": sha,
        "method": "fallback-control-ui", "status": "BLOCKED", "missing": list(names),
        "scenarios": [
            {"id": s.id, "criterion": s.criterion, "result": "inconclusive", "cause": None, "repeats": 0,
             "artifacts": [], "observed": "not run: missing prerequisites", "findings": []}
            for s in facts.scenarios
        ],
    }


@pytest.mark.parametrize("invalid", [
    QaLanePrerequisites(executables=("a;rm -rf /",)), QaLanePrerequisites(boot_files=("../x",)),
])
def test_invalid_prerequisites_are_refused(invalid: QaLanePrerequisites) -> None:
    lane = replace(QA_FACTS.lane_config, prerequisites=invalid)
    with pytest.raises(BriefError, match="prerequisites"):
        render_qa_brief(replace(QA_FACTS, lane_config=lane), "claude-cloud")


def _lane_row(facts: LaneFacts, runner: str = "claude-cloud") -> LaneRow:
    tested = facts.base_commit if facts.kind in {"base-check", "regression"} else facts.commit
    return LaneRow(
        lane_id="lane", run_id=facts.run_id, job_id="job", slice=0, kind=facts.kind, lane_no=facts.lane,
        scenarios=tuple(qa_id(s.id) for s in facts.scenarios), commit=tested, base_commit=facts.base_commit,
        runner=runner, agent_id=None, agent_url=None, state="running", attempt=facts.attempt, reason=None,
        result=None, started_at=0, launch_called_at=None, pack_keys=None,
    )


class _MemoryStorage:
    def __init__(self, blobs: dict[str, bytes]) -> None:
        self._blobs = blobs

    def fetch(self, key: str, dest: Path, max_bytes: int) -> bool:
        data = self._blobs.get(key)
        if data is None:
            return False
        assert len(data) <= max_bytes
        dest.write_bytes(data)
        return True


def _write_fake_tools(
    tools: Path, *, missing: set[str] = frozenset(), curl_wrapper: str | None = None,
) -> dict[str, str]:
    tools.mkdir(parents=True, exist_ok=True)
    if not (tools / "python3").exists():
        (tools / "python3").symlink_to(sys.executable)
    env = {**GIT_ENV, "PATH": f"{tools}:/usr/bin:/bin"}
    for name in (*_CLIS, "npm"):
        if name in missing:
            assert shutil.which(name, path=env["PATH"]) is None
            continue
        script = "mkdir -p node_modules" if name == "npm" else 'echo "$CANARY"; touch "$0.ran"'
        (tools / name).write_text(f"#!/bin/sh\n{script}\n")
        (tools / name).chmod(0o755)
    if curl_wrapper is not None:
        (tools / "curl").write_text(curl_wrapper)
        (tools / "curl").chmod(0o755)
    return env


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize(
    ("startup", "heartbeat"),
    [(True, True), (True, False), (False, False)],
    ids=["heartbeat-and-startup", "startup-only", "omitted-observations"],
)
def test_prerequisite_boot_parity_without_node_modules(
    tmp_path: Path, shell: str, startup: bool, heartbeat: bool, unused_base_url: str,
) -> None:
    clone, sha, env = _npm_project(tmp_path, missing=None)
    (tmp_path / "bin/python3").symlink_to(sys.executable)
    lane = QaLane(
        boot="test ! -d node_modules && npm ci && touch booted",
        base_url=unused_base_url,
        prerequisites=QaLanePrerequisites(_CLIS, (_BOOT_FILE,)),
    )
    facts = replace(QA_FACTS, commit=sha, lane_config=lane)
    if startup:
        facts = _with_startup(facts)
    if heartbeat:
        facts = replace(facts, links=replace(facts.links, heartbeat=_HEARTBEAT))
    brief = render_qa_brief(facts, "claude-cloud")
    worktree = tmp_path / "wt"
    swarm = tmp_path / "swarm"
    script = "\n".join((brief_block(brief, "Exact commit"), f"cd {WORKTREE}", brief_block(brief, "Boot")))
    with _telemetry_receiver() as (url, hits):
        paths = {WORKTREE: worktree, "/tmp/swarm-42": swarm, UPLOADS: url}
        proc = run_script(script, clone, paths, env=env, shell=shell, timeout=15)
    assert proc.returncode == 0, proc.stderr
    assert _git("rev-parse", "HEAD", cwd=worktree) == sha
    assert (worktree / "node_modules").is_dir()
    assert (worktree / "booted").exists()
    assert not (swarm / "worker-1/result.json").exists()
    assert not list((tmp_path / "bin").glob("*.ran"))
    assert not (worktree / "ran-script").exists()
    receipts = [hit.name for hit in hits if hit.key != _HEARTBEAT.key]
    assert receipts == (["checkout-start.json", "checkout.json", "boot.json", "ready.json"] if startup else [])
    assert any(hit.key == _HEARTBEAT.key for hit in hits) == heartbeat


@pytest.mark.parametrize("runner", RUNNERS)
def test_undeclared_project_stays_byte_compatible_and_boots_without_tools(
    tmp_path: Path, runner: str, unused_base_url: str,
) -> None:
    for case, facts in sorted(QA_CASES.items()):
        expected = render_qa_snapshot(case)
        assert render_qa_brief(facts, runner) == expected
        explicit = replace(facts, lane_config=replace(facts.lane_config, prerequisites=QaLanePrerequisites()))
        assert render_qa_brief(explicit, runner) == expected
        assert "Missing prerequisites" not in expected

    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    lane = QaLane(boot="touch booted", base_url=unused_base_url)
    brief = render_qa_brief(replace(QA_FACTS, commit=sha, lane_config=lane), runner)
    worktree = tmp_path / "wt"
    swarm = tmp_path / "swarm"
    env = {**GIT_ENV, "PATH": "/usr/bin:/bin"}
    for name in _CLIS:
        assert shutil.which(name, path=env["PATH"]) is None
    script = "\n".join((brief_block(brief, "Exact commit"), f"cd {WORKTREE}", brief_block(brief, "Boot")))
    proc = run_script(script, clone, {WORKTREE: worktree, "/tmp/swarm-42": swarm}, env=env, timeout=15)
    assert proc.returncode == 0, proc.stderr
    assert _git("rev-parse", "HEAD", cwd=worktree) == sha
    assert (worktree / "booted").exists()
    assert not (worktree / _BOOT_FILE).exists()
    assert not (swarm / "worker-1/result.json").exists()


@pytest.mark.parametrize("boot_file_on", ["base", "head"])
def test_head_and_base_check_validate_their_own_worktrees(
    tmp_path: Path, boot_file_on: str, unused_base_url: str,
) -> None:
    clone = tmp_path / "clone"
    _git("init", "-b", "main", clone, cwd=tmp_path)
    (clone / "package.json").write_text("{}")
    if boot_file_on == "base":
        (clone / _BOOT_FILE).parent.mkdir(parents=True)
        (clone / _BOOT_FILE).write_text("touch ran-script\n")
    _git("add", ".", cwd=clone)
    _git("commit", "-m", "base", cwd=clone)
    base_sha = _git("rev-parse", "HEAD", cwd=clone)

    _git("checkout", "-b", "pr", cwd=clone)
    if boot_file_on == "base":
        (clone / _BOOT_FILE).unlink()
        (clone / "factory.md").write_text("---\nqa:\n  lane:\n    prerequisites: {}\n---\n")
    else:
        (clone / _BOOT_FILE).parent.mkdir(parents=True)
        (clone / _BOOT_FILE).write_text("touch ran-script\n")
    _git("add", "-A", cwd=clone)
    _git("commit", "-m", "head", cwd=clone)
    head_sha = _git("rev-parse", "HEAD", cwd=clone)
    _git("checkout", "main", cwd=clone)
    _git("tag", f"factory-qa/{head_sha}", head_sha, cwd=clone)
    bind_clone(clone)
    _git("branch", "-D", "pr", cwd=clone)

    env = _write_fake_tools(tmp_path / "bin")
    lane = QaLane(
        boot="npm ci && touch booted",
        base_url=unused_base_url,
        prerequisites=QaLanePrerequisites(_CLIS, (_BOOT_FILE,)),
    )
    for kind in ("head", "base-check", "regression"):
        facts = replace(QA_FACTS, commit=head_sha, base_commit=base_sha, kind=kind, lane_config=lane)
        brief = render_qa_brief(facts, "claude-cloud")
        worktree = tmp_path / f"wt-{kind}"
        swarm = tmp_path / f"swarm-{kind}"
        script = "\n".join((brief_block(brief, "Exact commit"), f"cd {WORKTREE}", brief_block(brief, "Boot")))
        proc = run_script(script, clone, {WORKTREE: worktree, "/tmp/swarm-42": swarm}, env=env, timeout=15)
        on_base = kind in {"base-check", "regression"}
        expected_sha = base_sha if on_base else head_sha
        assert _git("rev-parse", "HEAD", cwd=worktree) == expected_sha
        should_pass = on_base == (boot_file_on == "base")
        result = swarm / "worker-1/result.json"
        if should_pass:
            assert proc.returncode == 0, proc.stderr
            assert (worktree / "booted").exists()
            assert not result.exists()
        else:
            assert proc.returncode != 0
            assert proc.stdout == f"Missing prerequisites: {_BOOT_FILE}\n"
            assert not (worktree / "booted").exists()
            blocked = json.loads(result.read_bytes())
            assert blocked["status"] == "BLOCKED"
            assert blocked["kind"] == kind
            assert blocked["commit"] == expected_sha
            assert blocked["base_commit"] == base_sha
            assert blocked["missing"] == [_BOOT_FILE]
            assert rejection(_lane_row(facts), blocked, facts.verify) is None


def test_prerequisite_brief_size_fallback_preserves_verification_and_order(
    tmp_path: Path, unused_base_url: str,
) -> None:
    storage = _s3_storage(endpoint="https://store.example")
    lane = QaLane(
        boot="npm ci && touch booted",
        base_url=unused_base_url,
        prerequisites=QaLanePrerequisites(_CLIS, (_BOOT_FILE,)),
    )

    def make_facts(count: int, sha: str) -> LaneFacts:
        scenarios = tuple(
            Scenario(
                id=s_id(f"qa-{n}"),
                criterion=f"ac-{n}",
                steps=("open the home page",),
                pass_test="the page shows its title",
                pack="demo",
                save=("after-screenshot.png", "pass-test-output.txt"),
            )
            for n in range(1, count + 1)
        )
        links = links_for_lane(
            QA_FACTS.run_id, QA_FACTS.lane, ("demo",), 300,
            storage=storage, repo=QA_FACTS.repo,
            scenario_ids=(s.id for s in scenarios),
            include_startup=True, attempt=QA_FACTS.attempt,
        )
        return replace(QA_FACTS, commit=sha, scenarios=scenarios, links=links, lane_config=lane)

    missing_root = tmp_path / "missing"
    missing_root.mkdir()
    clone_missing, sha_missing, env_missing = _npm_project(missing_root, missing=_BOOT_FILE)
    facts_34 = make_facts(34, sha_missing)
    with pytest.raises(BriefTooLarge):
        check_brief(render_qa_brief(facts_34, "claude-cloud"))
    no_hb_34 = render_qa_brief(replace(facts_34, links=replace(facts_34.links, heartbeat=None)), "claude-cloud")
    check_brief(no_hb_34)
    block_34 = brief_block(no_hb_34, "Exact commit")
    assert block_34.index("checkout-start") < block_34.index("checkout.json") < block_34.index(_BOOT_FILE)

    facts_37 = make_facts(37, sha_missing)
    full_37 = render_qa_brief(facts_37, "claude-cloud")
    no_hb_37 = render_qa_brief(replace(facts_37, links=replace(facts_37.links, heartbeat=None)), "claude-cloud")
    fallback_facts = replace(facts_37, links=replace(facts_37.links, heartbeat=None, startup=()))
    fallback_brief = render_qa_brief(fallback_facts, "claude-cloud")
    assert len(fallback_brief.encode("utf-8")) < len(no_hb_37.encode("utf-8")) < len(full_37.encode("utf-8"))
    with pytest.raises(BriefTooLarge):
        check_brief(full_37)
    with pytest.raises(BriefTooLarge):
        check_brief(no_hb_37)
    check_brief(fallback_brief)
    assert len(fallback_brief.encode("utf-8")) < LAUNCH_ARGUMENT_CAP

    wrong_block = brief_block(fallback_brief, "Exact commit").replace(f"{WORKTREE} {sha_missing}", f"{WORKTREE} main")
    wrong_paths = {WORKTREE: tmp_path / "wt-wrong", "/tmp/swarm-42": tmp_path / "swarm-wrong"}
    wrong_run = run_script(wrong_block, clone_missing, wrong_paths, env=env_missing, errexit=False, timeout=15)
    assert wrong_run.returncode != 0
    assert "Missing prerequisites" not in wrong_run.stdout
    assert not (tmp_path / "swarm-wrong/worker-1/result.json").exists()

    with _telemetry_receiver() as (url, hits):
        missing_paths = {WORKTREE: tmp_path / "wt-miss", "/tmp/swarm-42": tmp_path / "swarm-miss", UPLOADS: url}
        missing_script = "\n".join(
            (brief_block(fallback_brief, "Exact commit"), f"cd {WORKTREE}", brief_block(fallback_brief, "Boot"))
        )
        miss_run = run_script(missing_script, clone_missing, missing_paths, env=env_missing, timeout=15)
    assert miss_run.returncode != 0
    assert miss_run.stdout == f"Missing prerequisites: {_BOOT_FILE}\n"
    assert hits == []
    assert not (tmp_path / "wt-miss/booted").exists()
    blocked = json.loads((tmp_path / "swarm-miss/worker-1/result.json").read_bytes())
    assert blocked["status"] == "BLOCKED" and blocked["missing"] == [_BOOT_FILE]
    assert rejection(_lane_row(fallback_facts), blocked, fallback_facts.verify) is None

    present_root = tmp_path / "present"
    present_root.mkdir()
    clone_ok, sha_ok, env_ok = _npm_project(present_root, missing=None)
    ok_facts = replace(fallback_facts, commit=sha_ok)
    ok_brief = render_qa_brief(ok_facts, "claude-cloud")
    check_brief(ok_brief)
    with _telemetry_receiver() as (url, hits):
        ok_paths = {WORKTREE: tmp_path / "wt-ok", "/tmp/swarm-42": tmp_path / "swarm-ok", UPLOADS: url}
        ok_script = "\n".join((brief_block(ok_brief, "Exact commit"), f"cd {WORKTREE}", brief_block(ok_brief, "Boot")))
        ok_run = run_script(ok_script, clone_ok, ok_paths, env=env_ok, timeout=15)
    assert ok_run.returncode == 0, ok_run.stderr
    assert hits == []
    assert (tmp_path / "wt-ok/booted").exists()
    assert not (tmp_path / "swarm-ok/worker-1/result.json").exists()


@pytest.mark.parametrize(("shell", "pipefail"), [("sh", False), ("bash", True)], ids=["sh", "bash-pipefail"])
@pytest.mark.parametrize("receipt_failure", ["http-errors", "curl-exit-22"])
def test_prerequisite_sentinel_redaction_and_failing_receipt_handover(
    tmp_path: Path, shell: str, pipefail: bool, receipt_failure: str, unused_base_url: str,
) -> None:
    sentinels = (
        "sentinel-env-secret-token",
        "sentinel-db-password",
        "sentinel-service-role-key",
        "sentinel-env-canary",
        "sentinel-worktree-git-leak",
        "sentinel-curl-stderr-leak",
    )
    clone, head = _clone_without_remotes(tmp_path, tag_pr=True)
    _git("checkout", "--detach", head, cwd=clone)
    (clone / "package.json").write_text("{}")
    _git("add", ".", cwd=clone)
    _git("commit", "-m", "sentinel-worktree-git-leak", cwd=clone)
    sha = _git("rev-parse", "HEAD", cwd=clone)
    _git("checkout", "main", cwd=clone)

    real_curl = shutil.which("curl")
    assert real_curl is not None
    fail_action = "exit 22" if receipt_failure == "curl-exit-22" else f'exec {shlex.quote(real_curl)} "$@"'
    curl_wrapper = (
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  *live/*)\n"
        "    printf 'sentinel-curl-stderr-leak\\n' >&2\n"
        f"    {fail_action}\n"
        "    ;;\n"
        "esac\n"
        f'exec {shlex.quote(real_curl)} "$@"\n'
    )
    env = {
        **_write_fake_tools(tmp_path / "bin", missing={"stripe"}, curl_wrapper=curl_wrapper),
        "SECRET_TOKEN": "sentinel-env-secret-token",
        "DATABASE_URL": "postgres://sentinel-db-password@db.invalid/app",
        "SUPABASE_SERVICE_ROLE_KEY": "sentinel-service-role-key",
        "CANARY": "sentinel-env-canary",
    }

    lane = QaLane(
        boot="npm ci && touch booted",
        base_url=unused_base_url,
        prerequisites=QaLanePrerequisites(_CLIS, (_BOOT_FILE,)),
    )
    facts = replace(_with_startup(QA_FACTS), commit=sha, lane_config=lane)
    facts = replace(facts, links=replace(facts.links, heartbeat=_HEARTBEAT))
    brief = render_qa_brief(facts, "claude-cloud")

    rules = {
        "checkout-start.json": (403, 0.0),
        "checkout.json": (500, 0.0),
        _HEARTBEAT.key: (503, 0.0),
    }
    worktree = tmp_path / "sentinel-worktree-git-leak"
    swarm = tmp_path / "swarm"
    script = "\n".join((brief_block(brief, "Exact commit"), f"cd {WORKTREE}", brief_block(brief, "Boot")))
    with _telemetry_receiver(rules) as (url, hits):
        paths = {WORKTREE: worktree, "/tmp/swarm-42": swarm, UPLOADS: url}
        proc = run_script(script, clone, paths, env=env, shell=shell, errexit=True, pipefail=pipefail, timeout=15)
        no_errexit = run_script(
            brief_block(brief, "Exact commit"), clone,
            {WORKTREE: tmp_path / "wt-no-errexit", "/tmp/swarm-42": tmp_path / "swarm-no-errexit", UPLOADS: url},
            env=env, shell=shell, errexit=False, pipefail=pipefail, timeout=15,
        )
        (post,), _ = _hand_over(brief, tmp_path, url, shell=shell, env=env, pipefail=pipefail)

    assert proc.returncode != 0
    assert no_errexit.returncode != 0
    assert "sentinel-curl-stderr-leak" in proc.stderr
    assert proc.stdout == f"Missing prerequisites: stripe, {_BOOT_FILE}\n"
    assert no_errexit.stdout == f"Missing prerequisites: stripe, {_BOOT_FILE}\n"
    assert not (worktree / "node_modules").exists()
    assert not (worktree / "booted").exists()
    assert post.returncode == 0, post.stderr
    assert _last_line(post) == "Hand-over complete"

    if receipt_failure == "http-errors":
        receipt_hits = [(h.name, h.status) for h in hits if h.name in {"checkout-start.json", "checkout.json"}]
        assert receipt_hits[:2] == [("checkout-start.json", 403), ("checkout.json", 500)]
    else:
        assert not [h for h in hits if h.key.startswith("live/")]

    delivered = {h.name: h.body for h in hits if h.status == 204 and h.name in {"result.json", "bundle-1.tar.gz"}}
    assert set(delivered) == {"result.json", "bundle-1.tar.gz"}
    raw_result = delivered["result.json"]
    assert raw_result == (swarm / "worker-1/result.json").read_bytes()
    assert len(raw_result) <= 2048
    blocked = json.loads(raw_result)
    assert blocked["status"] == "BLOCKED"
    assert blocked["missing"] == ["stripe", _BOOT_FILE]
    assert rejection(_lane_row(facts), blocked, facts.verify) is None

    prefix = lane_prefix(facts.repo, facts.run_id, facts.lane)
    storage = _MemoryStorage({
        f"{prefix}result.json": delivered["result.json"],
        f"{prefix}bundle.tar.gz": delivered["bundle-1.tar.gz"],
    })
    collected = qa_evidence.collect(
        facts.run_id, facts.lane, storage=storage, repo=facts.repo, ticket=str(facts.pr), root=tmp_path / "evidence",
    )
    assert isinstance(collected, dict)
    assert collected["status"] == "BLOCKED"
    assert collected["missing"] == ["stripe", _BOOT_FILE]
    assert collected["mismatches"] == []

    bundle_bytes = delivered["bundle-1.tar.gz"]
    evidence_dir = qa_evidence.lane_dir(tmp_path / "evidence", facts.repo, str(facts.pr), facts.run_id, facts.lane)
    evidence_blobs = [raw_result, bundle_bytes, proc.stdout.encode("utf-8")]
    with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as tar:
        for member in tar.getmembers():
            evidence_blobs.append(member.name.encode("utf-8"))
            if member.isfile():
                extracted = tar.extractfile(member)
                assert extracted is not None
                evidence_blobs.append(extracted.read())
    for path in sorted(evidence_dir.rglob("*")):
        if path.is_file():
            evidence_blobs.append(path.read_bytes())

    for sentinel in sentinels:
        needle = sentinel.encode("utf-8")
        assert all(needle not in blob for blob in evidence_blobs), sentinel


@pytest.mark.parametrize("lost", ["boot", "after checkout", "none", "heartbeat"])
def test_heartbeat_startup(tmp_path: Path, lost: str) -> None:
    phases = ["checkout-start", "checkout", "boot", "ready", "doctor-passed"]
    failures = {
        "boot": {"boot.json": (503, "server")},
        "after checkout": {"boot.json": (403, "denied"), "ready.json": (413, "too-large"),
                           "doctor-passed.json": (400, "rejected")},
        "none": {},
        "heartbeat": {_HEARTBEAT.key: (403, "denied")},
    }[lost]
    before = int(time.time())
    with _telemetry_receiver({key: (status, 0) for key, (status, _) in failures.items()}) as (url, hits):
        facts, sha, proc, root = _run_startup(tmp_path, fail=False, uploads=url, heartbeat=_HEARTBEAT)
    assert proc.returncode == 0, proc.stderr
    assert _git("rev-parse", "HEAD", cwd=root / "wt") == sha
    assert (root / "wt/booted.txt").read_text() == "ready\n"
    receipts = [hit for hit in hits if hit.key != _HEARTBEAT.key]
    assert [hit.name for hit in receipts] == [f"{phase}.json" for phase in phases]
    assert json.loads(receipts[-1].body)["outcome"] == "passed"
    assert hits[0].key == _HEARTBEAT.key
    records = [hit.body for hit in hits if hit.key == _HEARTBEAT.key and hit.status == 204]
    if lost == "heartbeat":
        assert records == []
        return
    assert len(records) == len(phases) + 1
    expected = [(phase, failures.get(f"{phase}.json", (204, "ok"))[1]) for phase in phases]
    for index, data in enumerate(records):
        beat = parse_heartbeat(data, run_id=facts.run_id, lane=facts.lane, attempt=facts.attempt)
        assert beat and len(beat.started) == 1
        assert [(a.target, a.outcome) for a in beat.attempts] == expected[:index]
        assert all(before <= at <= time.time() for at in (*beat.started, *(a.at for a in beat.attempts)))


def _heartbeat_lane(
    root: Path, clone: Path, facts: LaneFacts, url: str, uploader: str = "",
) -> tuple[list[tuple[int, str]], list[bytes], float]:
    _write_agent_files(root / "swarm", facts=facts)
    brief = render_qa_brief(facts, "claude-cloud")
    paths = {"/tmp/swarm-42": root / "swarm", WORKTREE: root / "wt", UPLOADS: url, TELEMETRY: url}
    env = GIT_ENV
    if uploader:
        curl = root / "curl"
        curl.write_text(f'#!/bin/sh\n{uploader}\nexec {shutil.which("curl")} "$@"\n')
        curl.chmod(0o755)
        env = {**env, "PATH": f"{root}:{os.environ['PATH']}"}
    start = time.monotonic()
    runs = [
        run_brief_block(brief, section, clone, paths, env=env, shell="sh")
        for section in ("Exact commit", *LANE_SECTIONS)
    ]
    elapsed = time.monotonic() - start
    files = [(root / "swarm" / p).read_bytes() for p in ("verdict-1.json", "worker-1/result.json")]
    return [(run.returncode, run.stdout) for run in runs], files, elapsed


def _scale_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qa_brief, "HEARTBEAT_MAX_TIME", 0.5)
    monkeypatch.setattr(qa_brief, "HEARTBEAT_TOTAL_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(qa_brief, "HEARTBEAT_FINAL_RESERVE_SECONDS", 0.2)


@pytest.mark.parametrize("mode", ["failed", "hanging", "missing"])
@pytest.mark.parametrize("reject_result", [False, True])
def test_heartbeat_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, reject_result: bool) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    facts = replace(TELEMETRY_FACTS, commit=sha)
    enabled = replace(facts, links=replace(facts.links, heartbeat=_HEARTBEAT))
    if mode == "hanging":
        _scale_heartbeat(monkeypatch)
    log = tmp_path / "calls"
    action = {
        "failed": "exit 22",
        "hanging": '''exec python3 -I -S -c 'import sys, time
time.sleep(float(sys.argv[1]) + 0.15)
print("overrun")' "$2"''',
        "missing": "exec ./missing-uploader",
    }[mode]
    uploader = f'''case "$*" in *live/heartbeat/*)
        while [ "$#" -gt 0 ] && [ "$1" != --max-time ]; do shift; done
        exec >> {shlex.quote(str(log))}
        echo "$2"
        {action} ;;
    esac'''
    with _telemetry_receiver({"result.json": (403, 0)} if reject_result else {}) as (url, hits):
        baseline, files, duration = _heartbeat_lane(tmp_path / "off", clone, facts, url)
        posts = [h.key for h in hits]
        hits.clear()
        runs, actual, elapsed = _heartbeat_lane(tmp_path / "on", clone, enabled, url, uploader)
    assert [code for code, _ in baseline] == [0, 0, 0, int(reject_result)]
    assert runs == baseline and files == actual
    assert [h.key for h in hits] == posts
    assert [h.name for h in hits[-2:]] == (["result.json"] * 2 if reject_result else DELIVERY)
    calls = log.read_text().splitlines()
    if mode == "hanging":
        assert "overrun" not in calls
        assert [float(limit) for limit in calls] == pytest.approx([0.5, 0.3, 0.2])
    else:
        assert len(calls) == 9
        assert elapsed - duration < qa_brief.HEARTBEAT_TOTAL_WAIT_SECONDS, (elapsed, duration)


_SLOW_EARLY_BEATS = {_HEARTBEAT.key: [(204, 0.58), (204, 0.58), (204, 0.0)]}


@pytest.mark.parametrize("delivery", ["result fails", "both delivered", "bundle fails"])
def test_final_heartbeat_survives_slow_early_beats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivery: str,
) -> None:
    _scale_heartbeat(monkeypatch)
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    facts = replace(TELEMETRY_FACTS, commit=sha)
    enabled = replace(facts, links=replace(facts.links, heartbeat=_HEARTBEAT))
    accepted = {"checkout-start.json": (204, 0.0), "checkout.json": (204, 0.0)}
    rules, tail = {
        "result fails": ({"json": (503, 0.0), "png": (503, 0.0)}, [("result", "server")] * 2),
        "both delivered": ({}, [("result", "ok"), ("bundle", "ok")]),
        "bundle fails": ({"tar.gz": (503, 0.0)}, [("result", "ok"), ("bundle", "server"), ("bundle", "server")]),
    }[delivery]
    with _telemetry_receiver({**_SLOW_EARLY_BEATS, **accepted, **rules}) as (url, hits):
        baseline, files, _ = _heartbeat_lane(tmp_path / "off", clone, facts, url)
        posts = [(h.key, h.name) for h in hits]
        hits.clear()
        runs, actual, _ = _heartbeat_lane(tmp_path / "on", clone, enabled, url)
    assert runs == baseline and files == actual
    assert [(h.key, h.name) for h in hits if h.key != _HEARTBEAT.key] == posts
    assert sum(h.name in ("result.json", "bundle-1.tar.gz") for h in hits) <= 2 * qa_brief.HANDOVER_MAX_ATTEMPTS
    beats = [h.body for h in hits if h.key == _HEARTBEAT.key]
    assert len(beats) == 3
    final = parse_heartbeat(beats[-1], run_id=facts.run_id, lane=facts.lane, attempt=facts.attempt)
    assert final and [(a.target, a.outcome) for a in final.attempts][-len(tail):] == tail
    if delivery == "result fails":
        assert runs[-1][0] == 1 and "Hand-over incomplete: result.json" in runs[-1][1]
        assert not any(h.name == "bundle-1.tar.gz" for h in hits)


def test_heartbeat_budget_spans_a_helper_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _scale_heartbeat(monkeypatch)
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    facts = replace(TELEMETRY_FACTS, commit=sha, links=replace(TELEMETRY_FACTS.links, heartbeat=_HEARTBEAT))
    swarm = tmp_path / "swarm"
    _write_agent_files(swarm, facts=facts)
    paths = {"/tmp/swarm-42": swarm}
    with _telemetry_receiver({_HEARTBEAT.key: (204, 3.0)}) as (url, hits):
        paths |= {UPLOADS: url, TELEMETRY: url}
        brief = render_qa_brief(facts, "claude-cloud")
        for n, section in enumerate(("Exact commit", "Exact commit", *LANE_SECTIONS)):
            proc = run_brief_block(brief, section, clone, {**paths, WORKTREE: tmp_path / f"wt{n}"}, shell="sh")
            assert proc.returncode == 0, (section, proc.stderr)
        beats = [h.body for h in hits if h.key == _HEARTBEAT.key]
        retry = replace(facts, attempt=2)
        run_brief_block(render_qa_brief(retry, "claude-cloud"), "Exact commit", clone,
                        {**paths, WORKTREE: tmp_path / "retry"}, shell="sh")
    assert len(beats) == 3
    final = parse_heartbeat(beats[-1], run_id=facts.run_id, lane=facts.lane, attempt=1)
    assert final and [(a.target, a.outcome) for a in final.attempts][-2:] == [("result", "ok"), ("bundle", "ok")]
    left = float(next(swarm.glob(f"heartbeat-{facts.run_id}-1-1.wait")).read_text())
    assert -0.1 < left < 0.01, left
    fresh = [h.body for h in hits if h.key == _HEARTBEAT.key][3:]
    assert fresh and parse_heartbeat(fresh[0], run_id=facts.run_id, lane=facts.lane, attempt=2)


@pytest.mark.parametrize("extra", [0, 7])
def test_heartbeat_wire_bytes(tmp_path: Path, extra: int) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    scenarios = QA_FACTS.scenarios + tuple(replace(QA_FACTS.scenarios[0], id=f"s-{i+3}") for i in range(extra))
    lane = _with_checkpoints(replace(TELEMETRY_FACTS, scenarios=scenarios, commit=sha))
    links = lane.links
    expired = replace(links.verdict, fields={**links.verdict.fields, "x-amz-date": "20000101T000000Z"})
    facts = replace(lane, links=replace(links, heartbeat=_HEARTBEAT, verdict=expired))
    rules = {"s-2.json": (CUT_SHORT, 0), "verdict.json": (403, 0), "result.json": [(503, 0), (204, 0)]}
    uploader = 'case "$*" in *s-1.png*) echo curl-output-canary; echo diagnostic-canary >&2; exit 7 ;; esac'
    with _telemetry_receiver(rules) as (url, hits):
        runs, _, _ = _heartbeat_lane(tmp_path / "lane", clone, facts, url, uploader)
    assert all(code == 0 for code, _ in runs)
    bodies = [hit.body for hit in hits if hit.key == _HEARTBEAT.key]
    sensitive = [url, str(tmp_path), "/tmp/", "curl-output-canary", "diagnostic-canary"]
    for link in (_HEARTBEAT, *(s.link for s in links.startup), expired, links.result, links.bundle,
                 *(link for c in links.checkpoints for link in (c.image, c.note))):
        sensitive.extend((link.url, *link.fields.values()))
    assert bodies
    for body in bodies:
        assert len(body) <= HEARTBEAT_CAP
        assert not any(value.encode() in body for value in sensitive)
        beat = parse_heartbeat(body, run_id=facts.run_id, lane=facts.lane, attempt=facts.attempt)
        assert beat and len(beat.attempts) <= HEARTBEAT_ENTRIES
    expected = [
        ("checkout-start", "ok"), ("checkout", "ok"), ("checkpoint", "network"), ("checkpoint", "ok"),
        ("checkpoint", "ok"), ("checkpoint", "network"), *([("checkpoint", "ok")] * (extra * 2)),
        ("verdict", "expired"), ("result", "server"), ("result", "ok"), ("bundle", "ok"),
    ]
    assert [(a.target, a.outcome) for a in beat.attempts] == expected[-HEARTBEAT_ENTRIES:]


def test_http_heartbeat_link_is_refused() -> None:
    links = replace(QA_FACTS.links, heartbeat=replace(_HEARTBEAT, url="http://example.org"))
    with pytest.raises(BriefError, match="heartbeat"):
        render_qa_brief(replace(QA_FACTS, links=links), "claude-cloud")


LANE_ID = "63c871ffdde34a19bfc4d24822ac1b0f"
STORE_URL = "https://store.example/qa-bucket"
TELEMETRY_PREFIX = "qa/cleffy/qa-run-7/lane-1/telemetry/a2/"


class _PrefixStorage(FakeStorage):
    def sign_upload_prefix(self, prefix: str, max_bytes: int, expires_s: int) -> UploadLink:
        self.signed.append(("prefix", prefix, expires_s))
        return UploadLink(prefix, max_bytes, expires_s, url="https://store.example/bucket", fields={"policy": "p"})


def _telemetry_links(
    scenarios: tuple[Scenario, ...] = QA_FACTS.scenarios, *, run_id: str = QA_FACTS.run_id,
    lane: int = QA_FACTS.lane, **changes: object,
) -> LaneLinks:
    options = {"attempt": 2, "include_startup": True, "include_telemetry": True, **changes}
    return links_for_lane(
        run_id, lane, pack_ids(scenarios), 1800, storage=_s3_storage(endpoint="https://store.example"),
        repo=QA_FACTS.repo, scenario_ids=[s.id for s in scenarios], **options,
    )


COLLECTOR_FACTS = replace(QA_FACTS, links=_telemetry_links(), attempt=2, lane_id=LANE_ID)


def _telemetry_link(**changes: object) -> LaneFacts:
    links = COLLECTOR_FACTS.links
    return replace(COLLECTOR_FACTS, links=replace(links, telemetry=replace(links.telemetry, **changes)))


def test_telemetry_link_signs_one_run_lane_and_attempt_prefix() -> None:
    link = _telemetry_links().telemetry
    assert (link.key, link.max_bytes, link.expires_s) == (
        TELEMETRY_PREFIX, TELEMETRY_MAX_BYTES, 1800 + UPLOAD_LAUNCH_ALLOWANCE,
    )
    assert link.url == STORE_URL
    assert "key" not in link.fields
    policy = json.loads(base64.b64decode(link.fields["policy"]))
    assert policy["expiration"] == "2026-11-17T13:05:05Z"
    assert ["starts-with", "$key", TELEMETRY_PREFIX] in policy["conditions"]
    assert ["content-length-range", 0, TELEMETRY_MAX_BYTES] in policy["conditions"]
    assert TELEMETRY_MAX_BYTES == cloud_telemetry.BATCH_MAX_BYTES == cloud_telemetry_collector.BATCH_MAX_BYTES
    assert link.key == cloud_telemetry.telemetry_prefix(lane_prefix(QA_FACTS.repo, QA_FACTS.run_id, 1), 2)


def test_telemetry_policies_admit_only_their_own_run_lane_and_attempt() -> None:
    scopes = [("qa-run-7", 1, 2), ("qa-run-7", 2, 2), ("qa-run-7", 1, 1), ("qa-run-8", 1, 2)]
    batch_keys = {
        (run, lane, attempt): cloud_telemetry.batch_key(f"qa/cleffy/{run}/lane-{lane}/telemetry/a{attempt}/", 1, 1)
        for run, lane, attempt in scopes
    }
    with PolicyS3() as store:
        for (run, lane, attempt), own_key in batch_keys.items():
            link = _telemetry_links(run_id=run, lane=lane, attempt=attempt).telemetry
            assert link is not None
            root = lane_prefix(QA_FACTS.repo, run, lane)
            for key in [*batch_keys.values(), root + "result.json", root + f"live/heartbeat/attempt-{attempt}.txt"]:
                form = {**link.fields, "key": key}
                assert store.takes(form, b"{}") == (key == own_key)
            own = {**link.fields, "key": own_key}
            assert not store.takes(own, b"x" * (TELEMETRY_MAX_BYTES + 1))


def test_telemetry_and_heartbeat_links_are_requested_separately() -> None:
    def minted(**options: object) -> tuple[bool, bool]:
        links = _telemetry_links(**{"include_telemetry": False, **options})
        return links.heartbeat is not None, links.telemetry is not None

    assert minted() == (True, False)
    assert minted(attempt=None) == (False, False)
    assert minted(include_telemetry=True) == (True, True)
    assert minted(include_heartbeat=False, include_telemetry=True) == (False, True)


@pytest.mark.parametrize("options", [
    {"include_telemetry": True},
    {"include_heartbeat": True},
    {"include_telemetry": True, "attempt": 0},
    {"include_telemetry": True, "attempt": True},
    {"include_telemetry": 1, "attempt": 1},
    {"include_heartbeat": 1, "attempt": 1},
])
def test_bad_telemetry_link_requests_sign_nothing(options: dict[str, object]) -> None:
    storage = _PrefixStorage()
    with pytest.raises(ValueError):
        links_for_lane("run-1", 1, ["demo"], 600, storage=storage, repo="acme/widgets", **options)
    assert storage.signed == []


BAD_TELEMETRY = {
    "http link": _telemetry_link(url="http://store.example/qa-bucket"),
    "another repo": _telemetry_link(key=TELEMETRY_PREFIX.replace("cleffy", "other")),
    "another run": _telemetry_link(key=TELEMETRY_PREFIX.replace("qa-run-7", "qa-run-8")),
    "another lane": _telemetry_link(key=TELEMETRY_PREFIX.replace("lane-1", "lane-2")),
    "another attempt": _telemetry_link(key=TELEMETRY_PREFIX.replace("a2", "a1")),
    "whole lane": _telemetry_link(key="qa/cleffy/qa-run-7/lane-1/"),
    "pinned key": _telemetry_link(fields={**COLLECTOR_FACTS.links.telemetry.fields, "Key": "qa/other"}),
    "fields not a mapping": _telemetry_link(fields=[("policy", "p")]),
    "field not text": _telemetry_link(fields={"policy": 1}),
    "no byte cap": _telemetry_link(max_bytes=0),
    "bool byte cap": _telemetry_link(max_bytes=True),
    "byte cap over the batch cap": _telemetry_link(max_bytes=TELEMETRY_MAX_BYTES + 1),
    "no lane id": replace(COLLECTOR_FACTS, lane_id=None),
    "bad lane id": replace(COLLECTOR_FACTS, lane_id="lane 1; rm -rf /"),
    "counters flag not a bool": replace(COLLECTOR_FACTS, telemetry_counters_only=1),
    "lane on another attempt": replace(COLLECTOR_FACTS, attempt=3),
}


@pytest.mark.parametrize("case", sorted(BAD_TELEMETRY))
def test_unscoped_telemetry_is_refused_without_naming_the_link(case: str) -> None:
    with pytest.raises(BriefError) as refused:
        render_qa_brief(BAD_TELEMETRY[case], "claude-cloud")
    assert "store.example" not in str(refused.value)


def test_local_lane_takes_no_telemetry_link() -> None:
    render_qa_brief(replace(COLLECTOR_FACTS, links=replace(COLLECTOR_FACTS.links, telemetry=None)), "local-docker")
    with pytest.raises(BriefError, match="local-docker"):
        render_qa_brief(COLLECTOR_FACTS, "local-docker")


def test_telemetry_reprs_omit_the_signed_form() -> None:
    link = COLLECTOR_FACTS.links.telemetry
    assert {"policy", "x-amz-signature", "x-amz-credential", "x-amz-date", "x-amz-algorithm"} == link.fields.keys()
    for text in (repr(link), repr(COLLECTOR_FACTS.links), repr(COLLECTOR_FACTS)):
        assert TELEMETRY_PREFIX in text
        assert "https://store.example" not in text
        assert not [name for name, value in link.fields.items() if value in text]
        assert not re.search(r"x-amz-|'policy'", text)


@pytest.mark.parametrize("runner", RUNNERS)
def test_collector_brief_fits_the_launch_argument_cap(runner: str) -> None:
    scenarios = tuple(replace(QA_FACTS.scenarios[0], id=s_id(f"qa-{n}"), criterion=f"ac-{n}") for n in range(1, 13))
    links = _telemetry_links(scenarios, include_checks=True)
    assert links.startup and links.heartbeat and len(links.checkpoints) == 12
    lane = replace(QA_FACTS.lane_config, prerequisites=_MAX_PREREQUISITES)
    brief = render_qa_brief(replace(COLLECTOR_FACTS, scenarios=scenarios, links=links, lane_config=lane), runner)
    check_brief(brief)
    assert len(brief.encode()) < LAUNCH_ARGUMENT_CAP


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_lane_without_a_telemetry_link_keeps_its_snapshot(case: str, runner: str) -> None:
    facts = replace(QA_CASES[case], lane_id=LANE_ID, telemetry_counters_only=True)
    assert render_qa_brief(facts, runner).encode() == (QA_SNAPSHOTS / f"{case}.txt").read_bytes()


@pytest.fixture
def quick_collector(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> bytes:
    source = Path(cloud_telemetry_collector.__file__).read_text()
    for name, seconds in (("STOP_SECONDS", 2.0), ("FINAL_FLUSH_SECONDS", 1.0)):
        source, count = re.subn(rf"(?m)^{name} = .*$", f"{name} = {seconds}", source)
        assert count == 1
    quick = tmp_path / "quick" / "collector.py"
    quick.parent.mkdir()
    quick.write_text(source)
    monkeypatch.setattr(cloud_telemetry_collector, "__file__", str(quick))
    return source.encode()


@contextmanager
def _collector_home(tmp_path: Path) -> Iterator[Path]:
    home = tmp_path / "home"
    home.mkdir()
    try:
        yield home
    finally:
        for state in home.glob(".orch-telemetry/*/state"):
            (state / "stop").touch()


def _run_collector_lane(
    facts: LaneFacts, runner: str, tmp_path: Path, home: Path, urls: dict[str, str], *, shell: str = "sh",
    env: dict[str, str] = GIT_ENV,
) -> list[subprocess.CompletedProcess[str]]:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True)
    links = replace(facts.links, telemetry=replace(facts.links.telemetry, url=TELEMETRY))
    brief = render_qa_brief(replace(facts, commit=sha, links=links), runner)
    paths = {WORKTREE: tmp_path / "wt", "/tmp/swarm-42": tmp_path / "swarm", **urls}
    strict = shell == "bash"
    done = []
    for section in ("Exact commit", "Hand-over"):
        done.append(run_script(
            ("set -u\n" if strict else "") + brief_block(brief, section), clone, paths,
            env={**env, "HOME": str(home), "ORCH_TELEMETRY": ""}, shell=shell, errexit=strict, pipefail=strict,
        ))
        if section == "Exact commit":
            assert _git("rev-parse", "HEAD", cwd=tmp_path / "wt") == sha
            worker = tmp_path / "swarm" / "worker-1"
            worker.mkdir(parents=True, exist_ok=True)
            (worker / "result.json").write_text("{}\n")
    return done


def _assert_handed_over(
    runs: list[subprocess.CompletedProcess[str]], hits: list[_Hit], facts: LaneFacts,
) -> None:
    assert [run.returncode for run in runs] == [0, 0], [run.stderr for run in runs]
    assert runs[1].stdout.splitlines() == [
        "hand-over: result.json confirmed (204)", "hand-over: bundle confirmed (204)", "Hand-over complete",
    ]
    delivered = {hit.name: hit.body for hit in hits if hit.name in DELIVERY and hit.status == 204}
    assert list(delivered) == DELIVERY
    signature = facts.links.telemetry.fields["x-amz-signature"]
    assert not [run for run in runs if signature in run.stdout + run.stderr]
    with tarfile.open(fileobj=io.BytesIO(delivered[DELIVERY[1]])) as bundle:
        files = {member.name: bundle.extractfile(member).read() for member in bundle if member.isfile()}
    assert files == {"./result.json": b"{}\n"}


@pytest.mark.parametrize(("runner", "harness", "counters"), [
    ("claude-cloud", "claude", False), ("cursor-cloud", "cursor", True),
])
def test_collector_streams_the_lane_session_until_hand_over(
    runner: str, harness: str, counters: bool, tmp_path: Path, quick_collector: bytes,
) -> None:
    facts = replace(COLLECTOR_FACTS, telemetry_counters_only=counters)
    with _collector_home(tmp_path) as home, _telemetry_receiver() as (url, hits):
        transcript = home / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(tmp_path / "clone")) / "s.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({
            "type": "assistant", "timestamp": "2026-11-17T12:30:05Z",
            "message": {"id": "m1", "role": "assistant", "content": [{"type": "text", "text": "Opened the page."}]},
        }) + "\n")
        runs = _run_collector_lane(facts, runner, tmp_path, home, {TELEMETRY: url, STORE_URL: url})
        folder = home / ".orch-telemetry" / "qa-run-7-1-2"
        config = json.loads((folder / "config.json").read_text())
        assert (folder / "collector.py").read_bytes() == quick_collector
        assert (folder / "config.json").stat().st_mode & 0o077 == 0
        assert (tmp_path / "clone/.cursor/hooks.json").exists() is (harness == "cursor")

    _assert_handed_over(runs, hits, facts)
    assert config == {
        "url": url, "fields": facts.links.telemetry.fields, "prefix": TELEMETRY_PREFIX, "job_id": LANE_ID,
        "attempt": 2, "harness": harness, "max_bytes": TELEMETRY_MAX_BYTES, "counters_only": counters,
        "cwd": str(tmp_path / "clone"), "state_dir": str(folder / "state"),
    }
    names = [hit.name for hit in hits]
    batches = [cloud_telemetry.parse_batch(
        hit.key, hit.body, expected_job_id=LANE_ID, expected_attempt=2, expected_harness=harness,
        expected_prefix=TELEMETRY_PREFIX,
    )
        for hit in hits if hit.name == "batch.jsonl"]
    assert all(isinstance(batch, cloud_telemetry.ParsedBatch) for batch in batches), batches
    assert [batch.header.final for batch in batches][-1] is True
    assert max(i for i, name in enumerate(names) if name == "batch.jsonl") < names.index("result.json")
    if harness == "claude":
        assert "Opened the page." in json.dumps([event.event for batch in batches for event in batch.events])


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("printed", ["mismatch", "unverified"])
def test_collector_never_starts_in_a_refused_clone(
    printed: str, runner: str, tmp_path: Path, quick_collector: bytes,
) -> None:
    clone, sha = _clone_without_remotes(tmp_path, tag_pr=True, bind=None)
    if printed == "mismatch":
        _git("remote", "add", "origin", FORK, cwd=clone)

    def files() -> dict[str, bytes]:
        return {str(path.relative_to(clone)): path.read_bytes() for path in clone.rglob("*") if path.is_file()}

    before = files()
    brief = render_qa_brief(replace(COLLECTOR_FACTS, commit=sha), runner)
    with _collector_home(tmp_path) as home, _telemetry_receiver() as (url, hits):
        paths = {WORKTREE: tmp_path / "wt", "/tmp/swarm-42": tmp_path / "swarm", STORE_URL: url}
        env = {**GIT_ENV, "HOME": str(home), "ORCH_TELEMETRY": ""}
        checkout, handover = (
            run_script(brief_block(brief, section), clone, paths, env=env, shell="sh")
            for section in ("Exact commit", "Hand-over")
        )
        assert files() == before
        assert not list(home.iterdir())

    assert checkout.returncode != 0 and checkout.stdout == f"Repository check failed: {printed}\n"
    assert handover.returncode == 0 and _last_line(handover) == "Hand-over complete", handover.stderr
    assert "result.json" in [hit.name for hit in hits]
    assert "batch.jsonl" not in [hit.name for hit in hits]


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize("failure", ["http errors", "refused", "no python3", "broken python3", "broken stop"])
def test_failed_telemetry_never_fails_checkout_or_hand_over(
    failure: str, shell: str, tmp_path: Path, quick_collector: bytes,
) -> None:
    env = GIT_ENV
    if failure == "no python3":
        env = _without(tmp_path, GIT_ENV, "python3")
    elif failure.startswith("broken"):
        until_stop = f'case "$*" in *" stop "*) ;; *) exec {sys.executable} "$@" ;; esac\n'
        works = until_stop if failure == "broken stop" else ""
        tools = tmp_path / "bin"
        tools.mkdir()
        (tools / "python3").write_text(f"#!/bin/sh\n{works}echo broken >&2\nexit 1\n")
        (tools / "python3").chmod(0o755)
        env = {**GIT_ENV, "PATH": f"{tools}:{GIT_ENV['PATH']}"}
    rules = {".jsonl": [(403, 0.0), (500, 0.0)]}
    with _collector_home(tmp_path) as home, _telemetry_receiver(rules) as (url, hits), reserved_port() as closed:
        telemetry = f"http://127.0.0.1:{port_of(closed)}/refused" if failure == "refused" else url
        runs = _run_collector_lane(
            COLLECTOR_FACTS, "claude-cloud", tmp_path, home, {TELEMETRY: telemetry, STORE_URL: url}, shell=shell, env=env,
        )

    _assert_handed_over(runs, hits, COLLECTOR_FACTS)
    statuses = [hit.status for hit in hits if hit.name == "batch.jsonl"]
    assert statuses[:2] == ([403, 500] if failure == "http errors" else [])
