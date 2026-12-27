"""Self-deploy (#219): real git against a temporary bare origin, no network.

The box checkout is a clone of origin; upstream commits come from a second
clone. Install runs and webhook posts are fakes that record their calls.
"""

from __future__ import annotations

import ast
import fcntl
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from lib import (
    attention, config_home, config_move, config_overlay, device_sync, heal, pstack_pin, self_deploy, skill_preflight,
)
from lib.dashboard import collect_snapshot
from lib.load import load_yaml
from lib.device_pool import DevicePool, slots_in_use
from lib.machines_yml import Device, MachinesConfig
from lib.queue import JobRequest, SQLiteJobQueue
from lib.grok_delivery import WebhookResult
from lib.heal import Webhook, run_service
from tests.handoff_store import serve_job
from tests.pool_helpers import LOCAL_BOX_MACHINES
from tests.test_skills_reconcile import box_behind_new_pin

ROOT = Path(__file__).resolve().parent.parent

NOW = 1_800_000_000.0
SECRETS = {
    "FACTORY_WEBHOOK_URL": "https://hooks.example.test/secret-path",
    "FACTORY_WEBHOOK_AUTH": "Bearer secret-auth-value",
    "GH_TOKEN": "ghp_secrettoken",
}
WEBHOOK = Webhook()
MACHINES = "".join(f"line {n}\n" for n in range(1, 11))
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: Path, *args: str) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(cwd.parent), **GIT_ENV}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, text=True,
                          capture_output=True).stdout.strip()


def write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class Repo:
    def __init__(self, tmp_path: Path):
        self.origin = tmp_path / "origin.git"
        self.upstream = tmp_path / "upstream"
        self.box = tmp_path / "box"
        self.state = tmp_path / "state"
        subprocess.run(["git", "init", "--quiet", "--bare", "--initial-branch=main",
                        str(self.origin)], check=True)
        subprocess.run(["git", "clone", "--quiet", str(self.origin), str(self.upstream)],
                       check=True, capture_output=True)
        git(self.upstream, "checkout", "--quiet", "-B", "main")
        write(self.upstream, "machines.yml", MACHINES)
        write(self.upstream, "orch.yml", "linear: REPLACE\ntrusted: []\n")
        write(self.upstream, "deploy/install.sh", "#!/bin/sh\necho install\n")
        write(self.upstream, "lib/code.py", "VERSION = 1\n")
        self.commit("seed")
        subprocess.run(["git", "clone", "--quiet", str(self.origin), str(self.box)],
                       check=True, capture_output=True)

    def commit(self, message: str) -> str:
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "--quiet", "-m", message)
        git(self.upstream, "push", "--quiet", "origin", "main")
        return git(self.upstream, "rev-parse", "HEAD")

    def head(self) -> str:
        return git(self.box, "rev-parse", "HEAD")

    def snapshot(self) -> dict[str, bytes]:
        return {str(p.relative_to(self.box)): p.read_bytes()
                for p in sorted(self.box.rglob("*"))
                if p.is_file() and ".git" not in p.relative_to(self.box).parts}


class Runs:
    def __init__(self, code: int = 0):
        self.code = code
        self.calls: list[tuple[list[str], dict, Path]] = []

    def __call__(self, argv, env, log_path):
        self.calls.append((list(argv), dict(env), log_path))
        return self.code


class Posts:
    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, url, authorization, body, timeout):
        self.calls.append(json.loads(body))
        return WebhookResult(200, {})


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def run(repo: Repo, *, now: float = NOW, runs: Runs | None = None, posts: Posts | None = None,
        owner=lambda _path: True, db: Path | None = None):
    runs = runs if runs is not None else Runs()
    posts = posts if posts is not None else Posts()
    environ = {"PATH": os.environ["PATH"], "HOME": str(repo.box.parent), **GIT_ENV, **SECRETS}
    if db is not None:
        environ["ORCH_DB"] = str(db)
    outcome = self_deploy.deploy(repo.box, repo.state, device="box", environ=environ,
                                 webhook=WEBHOOK, now=now, install=runs, post=posts,
                                 owner=owner, clock=lambda: 0.0)
    return outcome, runs, posts


def log(repo: Repo) -> list[str]:
    path = repo.state / "self-heal.log"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


# --- up to date ----------------------------------------------------------------------------


def test_up_to_date_is_a_no_op_logged_once(repo: Repo) -> None:
    before = repo.head()
    first, runs, posts = run(repo)
    second, _, _ = run(repo, runs=runs, posts=posts)
    assert (first.kind, second.kind) == ("up-to-date", "up-to-date")
    assert repo.head() == before
    assert log(repo) == [f"2027-01-15T08:00:00Z self-deploy: up to date at {before[:12]}"]
    assert runs.calls == [] and posts.calls == []


# --- fast-forward --------------------------------------------------------------------------


def test_a_clean_checkout_fast_forwards_to_origin_main(repo: Repo) -> None:
    old = repo.head()
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    new = repo.commit("code")
    outcome, runs, posts = run(repo)
    assert outcome.kind == "deployed"
    assert repo.head() == new
    assert (repo.box / "lib/code.py").read_text() == "VERSION = 2\n"
    assert log(repo) == [f"2027-01-15T08:00:00Z self-deploy: deployed "
                         f"{old[:12]}..{new[:12]} kept=- merged=- 0.0s"]
    assert runs.calls == [] and posts.calls == []


def test_a_local_edit_upstream_did_not_touch_is_kept(repo: Repo) -> None:
    write(repo.box, "orch.yml", "linear: box-project-id\ntrusted: [max]\n")
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    new = repo.commit("code")
    outcome, _, _ = run(repo)
    assert outcome.kind == "deployed"
    assert repo.head() == new
    assert (repo.box / "orch.yml").read_text() == "linear: box-project-id\ntrusted: [max]\n"
    assert "kept=orch.yml merged=-" in log(repo)[-1]


def test_a_local_edit_is_reapplied_over_an_upstream_change(repo: Repo) -> None:
    write(repo.box, "machines.yml", MACHINES.replace("line 1\n", "line 1 slots: 4\n"))
    write(repo.upstream, "machines.yml", MACHINES.replace("line 9\n", "line 9 upstream\n"))
    new = repo.commit("machines")
    outcome, _, _ = run(repo)
    assert outcome.kind == "deployed"
    assert repo.head() == new
    assert (repo.box / "machines.yml").read_text() == (
        MACHINES.replace("line 1\n", "line 1 slots: 4\n").replace("line 9\n", "line 9 upstream\n"))
    diff = git(repo.box, "diff", "HEAD", "--", "machines.yml")
    assert "+line 1 slots: 4" in diff and "upstream" not in diff
    assert "kept=machines.yml merged=machines.yml" in log(repo)[-1]
    backups = list((repo.state / "self-deploy").iterdir())
    assert len(backups) == 1
    assert (backups[0] / "files/machines.yml").read_text().startswith("line 1 slots: 4\n")


def test_a_settings_edit_between_the_merge_and_the_write_is_refused(repo: Repo, monkeypatch) -> None:
    write(repo.box, "machines.yml", MACHINES.replace("line 1\n", "line 1 slots: 4\n"))
    write(repo.upstream, "machines.yml", MACHINES.replace("line 9\n", "line 9 upstream\n"))
    repo.commit("machines")
    old, edited = repo.head(), MACHINES.replace("line 1\n", "line 1 slots: 5\n")
    real = config_move.settings_lock

    def held_by_an_editor_first(folder, *args):
        write(repo.box, "machines.yml", edited)
        return real(folder, *args)

    monkeypatch.setattr(config_move, "settings_lock", held_by_an_editor_first)
    outcome, _, _ = run(repo)
    assert (outcome.kind, outcome.detail) == ("refused", "a settings file was edited during the pass")
    assert repo.head() == old and (repo.box / "machines.yml").read_text() == edited


def test_a_held_settings_lock_refuses_the_pass_after_its_bound(repo: Repo, monkeypatch) -> None:
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    repo.commit("code")
    old = repo.head()
    monkeypatch.setattr(config_move, "LOCK_SECONDS", 0.2)
    with config_move.settings_lock(config_home.folder(repo.box)):
        outcome, _, _ = run(repo)
    assert outcome.kind == "refused" and "held by another settings change" in outcome.detail
    assert repo.head() == old
    assert run(repo)[0].kind == "deployed"


def test_overlay_files_are_untouched(repo: Repo) -> None:
    write(repo.box, "orch.local.yml", "linear:\n  project_id: box\n")
    write(repo.box, "machines.local.yml", "devices: []\n")
    write(repo.upstream, ".gitignore", "orch.local.yml\nmachines.local.yml\n")
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    new = repo.commit("code")
    assert run(repo)[0].kind == "deployed"
    assert repo.head() == new
    assert (repo.box / "orch.local.yml").read_text() == "linear:\n  project_id: box\n"
    assert (repo.box / "machines.local.yml").read_text() == "devices: []\n"


# --- install steps -------------------------------------------------------------------------


def test_a_deploy_change_reruns_install_update_without_secrets(repo: Repo) -> None:
    write(repo.upstream, "deploy/install.sh", "#!/bin/sh\necho install v2\n")
    repo.commit("deploy")
    outcome, runs, posts = run(repo)
    assert outcome.kind == "deployed"
    ((argv, env, log_path),) = runs.calls
    assert argv == [str(repo.box / "deploy/install.sh"), "--update"]
    assert "FACTORY_WEBHOOK_URL" not in env and "FACTORY_WEBHOOK_AUTH" not in env
    assert log_path == repo.state / "self-deploy-install.log"
    assert log(repo)[-1].endswith("self-deploy: install.sh --update exit=0 0.0s")
    assert posts.calls == []


def test_a_requirements_change_reruns_install(repo: Repo) -> None:
    write(repo.upstream, "requirements.txt", "pyyaml\n")
    repo.commit("deps")
    assert len(run(repo)[1].calls) == 1


def test_a_failing_install_is_logged_and_escalated_and_the_checkout_stays_new(
    repo: Repo,
) -> None:
    write(repo.upstream, "deploy/self-heal.sh", "#!/bin/sh\n")
    new = repo.commit("deploy")
    old = repo.head()
    outcome, _, posts = run(repo, runs=Runs(code=3))
    assert outcome == self_deploy.Outcome(
        self_deploy.INSTALL_FAILED, "deploy/install.sh --update exited 3", old, new)
    assert repo.head() == new
    assert [p["summary"] for p in posts.calls] == [
        "deploy @ box: deploy/install.sh --update exited 3"]


def test_a_skills_change_runs_install_skills_from_the_new_checkout(repo: Repo) -> None:
    write(repo.upstream, "skills/pstack/skills/new-skill/SKILL.md", "new\n")
    repo.commit("skill")
    outcome, runs, posts = run(repo)
    assert outcome.kind == "deployed"
    ((argv, env, log_path),) = runs.calls
    assert argv == [sys.executable, str(repo.box / "bin/orch"), "install-skills"]
    assert "FACTORY_WEBHOOK_URL" not in env and "FACTORY_WEBHOOK_AUTH" not in env
    assert log(repo)[-1].endswith("self-deploy: install-skills exit=0 0.0s")
    assert posts.calls == []


def test_a_failing_install_skills_is_escalated_once_and_the_checkout_stays_new(
    repo: Repo,
) -> None:
    write(repo.upstream, "skills/skills.lock", "commit: b\n")
    new = repo.commit("pin")
    old = repo.head()
    outcome, _, posts = run(repo, runs=Runs(code=3))
    assert outcome == self_deploy.Outcome(
        self_deploy.INSTALL_FAILED, "orch install-skills exited 3", old, new)
    assert repo.head() == new
    assert [p["summary"] for p in posts.calls] == ["deploy @ box: orch install-skills exited 3"]


# --- the box's own jobs (#297) -------------------------------------------------------------


def box_queue(tmp_path: Path) -> tuple[SQLiteJobQueue, DevicePool]:
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: NOW)
    config = MachinesConfig(devices=(Device(name="box", local=True, slot_max=2,
                                            harnesses={"codex": "codex-bot"}),))
    return queue, DevicePool(queue, config)


def test_deploy_events_only_record_successful_deploys(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(self_deploy, "own_repo", lambda checkout: "acme/factory")
    queue, _ = box_queue(tmp_path)
    old = repo.head()
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    new = repo.commit("code")

    assert run(repo, db=queue.path)[0].kind == self_deploy.DEPLOYED
    assert run(repo, db=queue.path, now=NOW + 1)[0].kind == self_deploy.UP_TO_DATE
    write(repo.upstream, "requirements.txt", "pyyaml\n")
    repo.commit("deps")
    failed, _, _ = run(repo, db=queue.path, now=NOW + 2, runs=Runs(code=3))
    assert failed.kind == self_deploy.INSTALL_FAILED
    write(repo.box, "lib/code.py", "local edit\n")
    assert run(repo, db=queue.path, now=NOW + 3)[0].kind == self_deploy.REFUSED

    with queue.connect() as connection:
        rows = connection.execute("SELECT repo, old_sha, new_sha, deployed_at FROM deploy_events")
        assert [tuple(row) for row in rows] == [("acme/factory", old, new, NOW)]


def test_deploy_events_skip_a_missing_database(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(self_deploy, "own_repo", lambda checkout: "acme/factory")
    db = tmp_path / "missing.db"
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    new = repo.commit("code")

    outcome, _, _ = run(repo, db=db)

    assert (outcome.kind, repo.head()) == (self_deploy.DEPLOYED, new)
    assert not db.exists()


def test_deploy_events_write_failure_does_not_fail_the_deploy(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(self_deploy, "own_repo", lambda checkout: "acme/factory")
    queue, _ = box_queue(tmp_path)
    with queue.connect() as connection:
        connection.execute(
            """CREATE TRIGGER reject_deploy BEFORE INSERT ON deploy_events
               BEGIN SELECT RAISE(ABORT, 'write failed'); END"""
        )
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    new = repo.commit("code")

    outcome, _, posts = run(repo, db=queue.path)

    assert (outcome.kind, repo.head()) == (self_deploy.DEPLOYED, new)
    assert box_rows(queue) == []
    assert posts.calls == []
    assert any("deploy_events write failed" in line for line in log(repo))


def enqueue(queue: SQLiteJobQueue, ticket: str) -> None:
    queue.enqueue(JobRequest(repo="o/r", ticket_id=ticket, action="review", recipient="codex",
                             source_comment_id=f"c{ticket}", timeout_seconds=60),
                  dedupe_key=ticket)


def box_rows(queue: SQLiteJobQueue) -> list[tuple[str, str]]:
    with queue.connect() as connection:
        return [(row.device, row.state) for row in device_sync.read(connection)]


def running_jobs(queue: SQLiteJobQueue) -> list[tuple[str, int]]:
    with queue.connect() as connection:
        states = [row[0] for row in connection.execute("SELECT state FROM jobs")]
        return [(state, slots_in_use(connection, None).get("box", 0)) for state in states]


def test_a_box_deploys_while_a_job_stays_running_past_the_bound(
    repo: Repo, tmp_path: Path
) -> None:
    queue, pool = box_queue(tmp_path)
    enqueue(queue, "1")
    assert pool.claim("codex") is not None

    for version, offset in enumerate(range(0, 601, 120), start=2):
        write(repo.upstream, "lib/code.py", f"VERSION = {version}\n")
        new = repo.commit(f"merge {version}")

        outcome, _, posts = run(repo, now=NOW + offset, db=queue.path)

        assert (outcome.kind, repo.head()) == ("deployed", new), offset
        assert running_jobs(queue) == [("running", 1)], offset
        assert box_rows(queue) == [], offset
        assert posts.calls == []


def test_a_claim_after_a_busy_deploy_starts_on_the_new_head(repo: Repo, tmp_path: Path) -> None:
    queue, pool = box_queue(tmp_path)
    enqueue(queue, "1")
    assert pool.claim("codex") is not None
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    new = repo.commit("code")
    git(repo.box, "fetch", "--quiet", "origin")
    lagging = skill_preflight.box_behind_origin("box", "codex-bot", str(repo.box))
    assert lagging is not None and lagging.startswith("preflight-lagging: box codex-bot")
    with queue.connect() as connection:
        device_sync.upsert(connection, device="box", bot="codex-bot", harness="codex",
                           checkout=str(repo.box), target=None, sha=None,
                           state=device_sync.LAGGING, detail=lagging, now=NOW)
        connection.commit()
    enqueue(queue, "2")
    assert pool.claim("codex") is None

    assert run(repo, db=queue.path)[0].kind == "deployed"

    assert repo.head() == new
    assert box_rows(queue) == []
    assert skill_preflight.box_behind_origin("box", "codex-bot", str(repo.box)) is None
    second = pool.claim("codex")
    assert second is not None and second[0].request.ticket_id == "2"
    assert running_jobs(queue) == [("running", 2), ("running", 2)]


def test_a_job_running_through_a_deploy_finishes_and_hands_off(
    repo: Repo, tmp_path: Path
) -> None:
    ignore = shutil.ignore_patterns("__pycache__")
    for name in ("bin", "lib"):
        shutil.rmtree(repo.upstream / name, ignore_errors=True)
        shutil.copytree(ROOT / name, repo.upstream / name, ignore=ignore)
    for name in (".gitignore", "orch.yml", "machines.yml"):
        shutil.copy2(ROOT / name, repo.upstream / name)
    repo.commit("factory code")
    git(repo.box, "pull", "--quiet", "--ff-only", "origin", "main")
    queue, pool = box_queue(tmp_path)
    enqueue(queue, "1")
    claimed = pool.claim("codex")
    assert claimed is not None
    job = claimed[0]
    serve_job(queue.path, job.id, "123")
    go = tmp_path / "go"
    running = tmp_path / "running"
    script = (
        "import pathlib, subprocess, sys, time\n"
        f"pathlib.Path({str(running)!r}).touch()\n"
        f"while not pathlib.Path({str(go)!r}).exists(): time.sleep(0.05)\n"
        f"subprocess.run([sys.executable, {str(repo.box / 'bin/orch')!r}, 'job', 'done', "
        f"'codex-bot', {job.id!r}, '--handoff', '123', '--db', {str(queue.path)!r}], "
        "check=True)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "ORCH_DB"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.Popen(
        [sys.executable, str(repo.box / "bin/orch"), "job", "run", "codex-bot", job.id,
         "--machines", str(LOCAL_BOX_MACHINES), "--db", str(queue.path), "--interval", "0.1", "--", sys.executable, "-c", script],
        env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 30
        while not running.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert running.exists(), "orch job run never started the job"
        handoff = repo.upstream / "lib/handoff.py"
        handoff.write_text(handoff.read_text(encoding="utf-8") + "\nDEPLOYED_WHILE_BUSY = True\n",
                           encoding="utf-8")
        new = repo.commit("change a module the job uses")

        outcome, _, _ = run(repo, db=queue.path)

        assert (outcome.kind, repo.head()) == ("deployed", new)
        assert proc.poll() is None
        assert "DEPLOYED_WHILE_BUSY" in (repo.box / "lib/handoff.py").read_text(encoding="utf-8")
        go.touch()
        _, stderr = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

    assert proc.returncode == 0, stderr
    assert "Traceback" not in stderr
    with queue.connect() as connection:
        row = connection.execute("SELECT state, handoff_comment_id FROM jobs WHERE id = ?",
                                 (job.id,)).fetchone()
    assert tuple(row) == ("done", "123")
    assert running_jobs(queue) == [("done", 0)]


def _function_imports(path: Path, names: set[str] | None = None) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if names is not None and node.name not in names:
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.ImportFrom) and (inner.module or "").startswith("lib"):
                found.append(f"{path.name}:{inner.lineno} from {inner.module}")
            if isinstance(inner, ast.Import):
                found += [f"{path.name}:{inner.lineno} import {alias.name}"
                          for alias in inner.names if alias.name.startswith("lib")]
    return found


def test_orch_job_run_loads_its_factory_code_before_the_checkout_can_move() -> None:
    assert _function_imports(ROOT / "lib/job_run.py") == []
    assert _function_imports(ROOT / "lib/cli.py", {"_job_run", "_job_run_command"}) == []
    assert _function_imports(ROOT / "lib/commands/job_run.py", {"_job_run", "_job_run_command"}) == []


def test_no_job_is_placed_on_the_box_while_its_checkout_moves(repo: Repo, tmp_path: Path) -> None:
    queue, pool = box_queue(tmp_path)
    enqueue(queue, "0")
    assert pool.claim("codex") is not None
    with queue.connect() as connection:
        device_sync.upsert(connection, device="box", bot="codex-bot", harness="codex",
                           checkout=str(repo.box), target=None, sha=None,
                           state=device_sync.LAGGING, detail="preflight-lagging", now=NOW)
        connection.commit()
    enqueue(queue, "1")
    write(repo.upstream, "deploy/install.sh", "#!/bin/sh\necho install v2\n")
    repo.commit("deploy")
    during: list[tuple[list[tuple[str, str]], object]] = []

    def install(argv, env, log_path):
        during.append((box_rows(queue), pool.claim("codex")))
        return 0

    outcome, _, _ = run(repo, runs=install, db=queue.path)

    assert outcome.kind == "deployed"
    assert during == [([("box", "deploying"), ("box", "lagging")], None)]
    assert box_rows(queue) == []
    assert pool.claim("codex") is not None


# --- conflicts and refusals ----------------------------------------------------------------


def test_a_conflicting_pull_leaves_the_checkout_unchanged_and_escalates_once(
    repo: Repo,
) -> None:
    write(repo.box, "orch.yml", "linear: box-project-id\ntrusted: []\n")
    old = repo.head()
    before = repo.snapshot()
    write(repo.upstream, "orch.yml", "linear: upstream-change\ntrusted: []\n")
    repo.commit("orch")
    posts = Posts()
    first, _, _ = run(repo, posts=posts)
    second, _, _ = run(repo, posts=posts, now=NOW + 120)
    assert (first.kind, second.kind) == ("conflict", "conflict")
    assert repo.head() == old
    assert repo.snapshot() == before
    assert git(repo.box, "status", "--porcelain") == "M orch.yml"
    assert len(posts.calls) == 1
    assert posts.calls[0]["summary"] == (
        "deploy @ box: local edits conflict with upstream: orch.yml")
    assert log(repo) == [
        "2027-01-15T08:00:00Z self-deploy: conflict: local edits conflict with upstream: orch.yml",
        "2027-01-15T08:00:00Z self-deploy: escalate deploy @ box "
        "(local edits conflict with upstream: orch.yml) escalated",
    ]
    assert not (repo.state / "self-deploy").exists()


def test_after_a_conflict_is_resolved_a_new_one_escalates_again(repo: Repo) -> None:
    write(repo.box, "orch.yml", "linear: box\ntrusted: []\n")
    write(repo.upstream, "orch.yml", "linear: up\ntrusted: []\n")
    repo.commit("orch")
    posts = Posts()
    run(repo, posts=posts)
    git(repo.box, "checkout", "--", "orch.yml")
    assert run(repo, posts=posts)[0].kind == "deployed"
    write(repo.box, "orch.yml", "linear: box2\ntrusted: []\n")
    write(repo.upstream, "orch.yml", "linear: up2\ntrusted: []\n")
    repo.commit("orch 2")
    assert run(repo, posts=posts)[0].kind == "conflict"
    assert len(posts.calls) == 2


def test_a_box_value_in_the_ignored_overlay_survives_an_upstream_comment_beside_it(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)
    write(repo.upstream, ".gitignore", "orch.local.yml\n")
    repo.commit("ignore the overlay")
    git(repo.box, "pull", "--quiet", "--ff-only", "origin", "main")
    write(repo.box, "orch.local.yml", "linear: box-project-id\n")
    write(repo.upstream, "orch.yml", "# the Linear project\nlinear: REPLACE\ntrusted: []\n")
    new = repo.commit("comment")

    outcome, _, posts = run(repo)

    assert (outcome.kind, repo.head()) == ("deployed", new)
    assert git(repo.box, "status", "--porcelain") == ""
    assert posts.calls == []
    base = load_yaml((repo.box / "orch.yml").read_text(encoding="utf-8"))
    assert config_overlay.apply_overlay(repo.box / "orch.yml", base) == (
        {"linear": "box-project-id", "trusted": []}, [])


def test_the_same_box_value_edited_into_tracked_orch_yml_conflicts(repo: Repo) -> None:
    write(repo.box, "orch.yml", "linear: box-project-id\ntrusted: []\n")
    write(repo.upstream, "orch.yml", "# the Linear project\nlinear: REPLACE\ntrusted: []\n")
    repo.commit("comment")

    assert run(repo)[0].kind == "conflict"


def held_rows(queue: SQLiteJobQueue) -> list[tuple[str, str, str, str | None, str | None]]:
    with queue.connect() as connection:
        return [(row.device, row.bot, row.state, row.sha, row.target)
                for row in device_sync.read(connection)]


def attention_rows(queue: SQLiteJobQueue) -> list[tuple[str, str, str, str]]:
    with queue.connect() as connection:
        attention.ensure_table(connection)
        return [tuple(row) for row in connection.execute(
            "SELECT repo, ticket_id, reason, detail FROM needs_attention")]


def test_a_conflict_holds_the_box_at_its_commit_and_flags_it_once_until_resolved(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(self_deploy, "own_repo", lambda checkout=self_deploy.ROOT: "acme/factory")
    queue, pool = box_queue(tmp_path)
    with queue.connect() as connection:
        device_sync.upsert(connection, device="box", bot="codex-bot", harness="codex",
                           checkout=str(repo.box), target=None, sha=None,
                           state=device_sync.LAGGING, detail="preflight-lagging", now=NOW)
        connection.commit()
    write(repo.box, "orch.yml", "linear: box\ntrusted: []\n")
    old = repo.head()
    write(repo.upstream, "orch.yml", "linear: up\ntrusted: []\n")
    new = repo.commit("orch")

    first = run(repo, db=queue.path)[0]
    second = run(repo, db=queue.path, now=NOW + 120)[0]

    assert (first.kind, second.kind) == ("conflict", "conflict")
    assert held_rows(queue) == [("box", "", "held", old, new)]
    detail = "local edits conflict with upstream: orch.yml"
    assert attention_rows(queue) == [("acme/factory", "self-deploy", "deploy-conflict", detail)]
    items = collect_snapshot(queue.path, tmp_path / "none.log", now=NOW)["attention"]["items"]
    assert [item["detail"] for item in items if item["kind"] == "needs-attention"] == [
        f"deploy-conflict: {detail}"]
    with queue.connect() as connection:
        held = device_sync.held(connection, "box")
    assert skill_preflight.box_behind_origin("box", "codex-bot", str(repo.box), held) is None
    enqueue(queue, "1")
    assert pool.claim("codex") is not None

    git(repo.box, "checkout", "--", "orch.yml")
    assert run(repo, db=queue.path, now=NOW + 240)[0].kind == "deployed"

    assert repo.head() == new
    assert held_rows(queue) == []
    assert attention_rows(queue) == []


@pytest.mark.parametrize("setup, reason", [
    (lambda r: write(r.box, "lib/code.py", "VERSION = 99\n"),
     "local edits outside the keep list: lib/code.py"),
    (lambda r: git(r.box, "checkout", "--quiet", "-b", "hotfix"), "not on main (on hotfix)"),
    (lambda r: git(r.box, "checkout", "--quiet", "--detach"), "not on main (detached HEAD)"),
    (lambda r: (write(r.box, "orch.yml", "x\n"), git(r.box, "add", "orch.yml")),
     "staged changes"),
])
def test_a_checkout_in_an_unexpected_shape_is_left_alone(repo: Repo, setup, reason) -> None:
    setup(repo)
    write(repo.upstream, "lib/other.py", "X = 1\n")
    repo.commit("other")
    old = repo.head()
    before = repo.snapshot()
    outcome, _, posts = run(repo)
    assert (outcome.kind, outcome.detail) == ("refused", reason)
    assert repo.head() == old and repo.snapshot() == before
    assert [p["summary"] for p in posts.calls] == [f"deploy @ box: {reason}"]


def test_local_commits_are_left_alone(repo: Repo) -> None:
    write(repo.box, "lib/local.py", "X = 1\n")
    git(repo.box, "add", "-A")
    git(repo.box, "commit", "--quiet", "-m", "local")
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    repo.commit("code")
    old = repo.head()
    outcome, _, posts = run(repo)
    assert outcome.kind == "refused"
    assert outcome.detail.startswith("local commits:")
    assert repo.head() == old
    assert len(posts.calls) == 1


def test_an_account_that_does_not_own_the_checkout_does_nothing(repo: Repo) -> None:
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    repo.commit("code")
    old = repo.head()
    outcome, _, _ = run(repo, owner=lambda _path: False)
    assert outcome.kind == "skipped"
    assert repo.head() == old
    assert not repo.state.exists()


def test_owns_checks_the_uid_and_write_access(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    assert self_deploy.owns(tmp_path) is True
    assert self_deploy.owns(tmp_path / "missing") is False


# --- fetch failure ---------------------------------------------------------------------------


def test_a_failed_fetch_logs_only_its_exit_code_and_escalates_after_30m(repo: Repo) -> None:
    git(repo.box, "remote", "set-url", "origin",
        "https://user:secret-in-url@127.0.0.1:1/nowhere.git")
    posts = Posts()
    first, _, _ = run(repo, posts=posts)
    run(repo, posts=posts, now=NOW + 600)
    assert first.kind == "fetch-failed"
    assert posts.calls == []
    run(repo, posts=posts, now=NOW + 31 * 60)
    run(repo, posts=posts, now=NOW + 33 * 60)
    assert len(posts.calls) == 1
    text = "\n".join(log(repo))
    assert "secret" not in text and "127.0.0.1" not in text and "https" not in text
    assert log(repo)[0].startswith("2027-01-15T08:00:00Z self-deploy: fetch-failed: "
                                   "fetch failed exit=")


def test_git_never_gets_the_webhook_secrets_or_a_github_token() -> None:
    env = self_deploy.git_env({"PATH": "/bin", **SECRETS, "GITHUB_TOKEN": "x"}, WEBHOOK)
    assert env == {"PATH": "/bin", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}


# --- rollback ---------------------------------------------------------------------------------


def test_a_failed_apply_rolls_back_to_the_old_head_and_local_edits(
        repo: Repo, monkeypatch) -> None:
    local = MACHINES.replace("line 1\n", "line 1 local\n")
    write(repo.box, "machines.yml", local)
    write(repo.box, "lib/untracked.py", "untracked local file\n")
    write(repo.upstream, "machines.yml", MACHINES.replace("line 9\n", "line 9 upstream\n"))
    write(repo.upstream, "lib/new.py", "upstream adds this\n")
    repo.commit("adds new.py")
    real = self_deploy.Git.out

    def merge_then_fail(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        if args[0] == "merge":
            raise self_deploy.GitError(args, 1)
        return result

    monkeypatch.setattr(self_deploy.Git, "out", merge_then_fail)
    old = repo.head()
    before = repo.snapshot()
    outcome, _, posts = run(repo)
    assert outcome.kind == "rolled-back"
    assert "restored the old HEAD and local edits" in outcome.detail
    assert repo.head() == old
    assert repo.snapshot() == before
    assert len(posts.calls) == 1


# --- filesystem shapes a rollback could not restore are refused before any change ----------


def tree(root: Path) -> dict[str, tuple[str, bytes | str]]:
    """Every path under root but .git, with its type and contents or link target."""
    out: dict[str, tuple[str, bytes | str]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if rel.parts[0] == ".git":
            continue
        if path.is_symlink():
            out[str(rel)] = ("link", os.readlink(path))
        elif path.is_dir():
            out[str(rel)] = ("dir", b"")
        else:
            out[str(rel)] = ("file", path.read_bytes())
    return out


def kept_file_is_a_directory(r: Repo) -> None:
    (r.box / "orch.yml").unlink()
    write(r.box, "orch.yml/local-settings.yml", "precious local data\n")


def kept_file_is_a_symlink(r: Repo) -> None:
    write(r.box.parent, "elsewhere/machines.yml", "live machines\n")
    (r.box / "machines.yml").unlink()
    (r.box / "machines.yml").symlink_to(r.box.parent / "elsewhere/machines.yml")


def kept_parent_is_a_symlink(r: Repo) -> None:
    write(r.box.parent, "deploy-live/install.sh", "#!/bin/sh\necho live\n")
    (r.box / "deploy/install.sh").unlink()
    (r.box / "deploy").rmdir()
    (r.box / "deploy").symlink_to(r.box.parent / "deploy-live")


@pytest.mark.parametrize("setup, reason", [
    (kept_file_is_a_directory, "unsupported file type at orch.yml"),
    (kept_file_is_a_symlink, "unsupported file type at machines.yml"),
    (kept_parent_is_a_symlink, "unsupported file type at deploy"),
])
@pytest.mark.parametrize("collides", [False, True])
def test_a_kept_path_that_is_not_a_plain_file_is_refused_untouched(
        repo: Repo, setup, reason, collides) -> None:
    setup(repo)
    if collides:
        write(repo.box, "lib/new.py", "untracked collision\n")
        write(repo.upstream, "lib/new.py", "upstream file\n")
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    repo.commit("upstream")
    old = repo.head()
    before = tree(repo.box)
    outside = tree(repo.box.parent / "elsewhere") if (repo.box.parent / "elsewhere").exists() else {}
    outcome, _, posts = run(repo)
    assert (outcome.kind, outcome.detail) == ("refused", reason)
    assert repo.head() == old
    assert tree(repo.box) == before
    if outside:
        assert tree(repo.box.parent / "elsewhere") == outside
    assert len(posts.calls) == 1


def untracked_file(r: Repo) -> str:
    write(r.box, "lib/new.py", "untracked local file\n")
    return "lib/new.py"


def ignored_file(r: Repo) -> str:
    write(r.box, ".git/info/exclude", "*.local\n")
    write(r.box, "notes.local", "ignored but precious\n")
    return "notes.local"


def untracked_directory(r: Repo) -> str:
    write(r.box, "tools/scratch.txt", "local scratch\n")
    return "tools"


def untracked_symlink(r: Repo) -> str:
    (r.box / "lib/new.py").symlink_to(r.box.parent / "nowhere")
    return "lib/new.py"


@pytest.mark.parametrize("setup, adds", [
    (untracked_file, "lib/new.py"),
    (ignored_file, "notes.local"),
    (untracked_directory, "tools"),
    (untracked_symlink, "lib/new.py"),
])
def test_a_local_path_in_the_way_of_an_upstream_addition_is_refused_untouched(
        repo: Repo, setup, adds) -> None:
    in_the_way = setup(repo)
    write(repo.upstream, adds, "upstream adds this\n")
    repo.commit("adds")
    old = repo.head()
    before = tree(repo.box)
    outcome, _, posts = run(repo)
    assert (outcome.kind, outcome.detail) == (
        "refused", f"local path in the way of upstream: {in_the_way}")
    assert repo.head() == old
    assert tree(repo.box) == before
    assert len(posts.calls) == 1


def ignored_in_directory(r: Repo) -> str:
    write(r.box, ".git/info/exclude", "*.local\n")
    write(r.box, "lib/data.local", "precious local data\n")
    return "lib/data.local"


def untracked_in_directory(r: Repo) -> str:
    write(r.box, "lib/scratch.py", "local scratch\n")
    return "lib/scratch.py"


def directory_becomes_file(r: Repo) -> None:
    (r.upstream / "lib/code.py").unlink()
    (r.upstream / "lib").rmdir()
    write(r.upstream, "lib", "upstream replaces directory with file\n")


def directory_becomes_symlink(r: Repo) -> None:
    (r.upstream / "lib/code.py").unlink()
    (r.upstream / "lib").rmdir()
    (r.upstream / "lib").symlink_to("elsewhere")


@pytest.mark.parametrize("local", [ignored_in_directory, untracked_in_directory])
@pytest.mark.parametrize("change", [directory_becomes_file, directory_becomes_symlink])
def test_a_directory_upstream_replaces_is_refused_while_it_holds_local_files(
        repo: Repo, local, change) -> None:
    in_the_way = local(repo)
    change(repo)
    repo.commit("replace a directory")
    old = repo.head()
    before = tree(repo.box)
    outcome, _, posts = run(repo)
    assert (outcome.kind, outcome.detail) == (
        "refused", f"local path in the way of upstream: {in_the_way}")
    assert repo.head() == old
    assert tree(repo.box) == before
    assert len(posts.calls) == 1


def test_a_directory_upstream_replaces_holding_only_tracked_files_deploys(repo: Repo) -> None:
    directory_becomes_file(repo)
    new = repo.commit("replace a directory")
    outcome, _, _ = run(repo)
    assert outcome.kind == "deployed"
    assert repo.head() == new


def kept_file_becomes_symlink(r: Repo) -> None:
    (r.upstream / "orch.yml").unlink()
    (r.upstream / "orch.yml").symlink_to("../shared-orch.yml")


def kept_parent_becomes_symlink(r: Repo) -> None:
    (r.upstream / "deploy/install.sh").unlink()
    (r.upstream / "deploy").rmdir()
    (r.upstream / "deploy").symlink_to("../shared-deploy")


@pytest.mark.parametrize("change, kept, at", [
    (kept_file_becomes_symlink, "orch.yml", "orch.yml"),
    (kept_parent_becomes_symlink, "deploy/install.sh", "deploy"),
])
@pytest.mark.parametrize("edit", ["mode", "content"])
def test_an_edited_kept_file_upstream_turns_into_a_non_file_is_refused_untouched(
        repo: Repo, change, kept, at, edit) -> None:
    shared = repo.box.parent / "shared-orch.yml"
    shared.write_text("precious shared local data\n")
    write(repo.box.parent, "shared-deploy/install.sh", "#!/bin/sh\necho shared\n")
    outside = {**tree(repo.box.parent / "shared-deploy"), "orch": shared.read_bytes()}
    if edit == "mode":
        (repo.box / kept).chmod(0o755)
    else:
        with open(repo.box / kept, "a", encoding="utf-8") as out:
            out.write("# local\n")
    change(repo)
    repo.commit("kept path becomes a symlink")
    old = repo.head()
    before = tree(repo.box)
    outcome, _, posts = run(repo)
    assert (outcome.kind, outcome.detail) == (
        "refused", f"upstream changes the file type at {at}, which has local edits")
    assert repo.head() == old
    assert tree(repo.box) == before
    assert {**tree(repo.box.parent / "shared-deploy"), "orch": shared.read_bytes()} == outside
    assert len(posts.calls) == 1


# --- local edits git diff does not report are refused before any change -------------------


def assume_unchanged(r: Repo, name: str) -> None:
    git(r.box, "update-index", "--assume-unchanged", name)


def skip_worktree(r: Repo, name: str) -> None:
    git(r.box, "update-index", "--skip-worktree", name)


def stale_fsmonitor(r: Repo, name: str) -> None:
    hook = r.box.parent / "fsmonitor-hook"
    hook.write_text("#!/bin/sh\nprintf 'token\\0'\n")
    hook.chmod(0o755)
    git(r.box, "config", "core.fsmonitor", str(hook))
    git(r.box, "update-index", "--fsmonitor")
    git(r.box, "status", "--porcelain")


@pytest.mark.parametrize("hide", [assume_unchanged, skip_worktree, stale_fsmonitor])
@pytest.mark.parametrize("name", ["machines.yml", "lib/code.py"])
def test_a_local_edit_git_diff_does_not_report_is_refused_untouched(
        repo: Repo, hide, name) -> None:
    original = (repo.box / name).read_text(encoding="utf-8")
    hide(repo, name)
    write(repo.box, name, original + "LOCAL\n")
    os.utime(repo.box / name, (NOW - 86400, NOW - 86400))
    assert git(repo.box, "diff", "--name-only", "HEAD") == ""
    write(repo.upstream, name, "UPSTREAM\n" + original)
    repo.commit("upstream change to the hidden file")
    old = repo.head()
    before = tree(repo.box)
    outcome, _, posts = run(repo)
    assert (outcome.kind, outcome.detail) == (
        "refused", f"local edits git diff does not report: {name}")
    assert repo.head() == old
    assert tree(repo.box) == before
    assert len(posts.calls) == 1


def test_an_index_flag_on_an_unedited_file_is_refused(repo: Repo) -> None:
    assume_unchanged(repo, "lib/code.py")
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    repo.commit("upstream")
    old = repo.head()
    outcome, _, _ = run(repo)
    assert (outcome.kind, outcome.detail) == (
        "refused", "local edits git diff does not report: lib/code.py")
    assert repo.head() == old


# --- orch heal deploy -------------------------------------------------------------------------


def test_orch_heal_deploy_runs_a_pass(repo: Repo, monkeypatch) -> None:
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    new = repo.commit("code")
    for name in SECRETS:
        monkeypatch.delenv(name, raising=False)
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    code = heal.main(["deploy", "--checkout", str(repo.box), "--state", str(repo.state),
                      "--device", "box"], clock=lambda: NOW)
    assert code == 0
    assert repo.head() == new


def test_orch_heal_deploy_dry_run_moves_nothing(repo: Repo) -> None:
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    repo.commit("code")
    old = repo.head()
    code = heal.main(["deploy", "--checkout", str(repo.box), "--state", str(repo.state),
                      "--device", "box", "--dry-run"], clock=lambda: NOW)
    assert code == 0
    assert repo.head() == old
    assert "would deploy" in log(repo)[-1]


def test_an_up_to_date_pass_keeps_each_waiters_own_box_row(repo: Repo, tmp_path: Path) -> None:
    queue, _ = box_queue(tmp_path)
    with queue.connect() as connection:
        for bot, state in (("", "deploying"), ("claude-bot", "refused"),
                           ("codex-bot", "lagging"), ("cursor-bot", "synced")):
            device_sync.upsert(connection, device="box", bot=bot, harness=bot[:-4], checkout="c",
                               target=None, sha=None, state=state, detail="", now=NOW)
        connection.commit()

    assert run(repo, db=queue.path)[0].kind == "up-to-date"

    with queue.connect() as connection:
        assert [(r.bot, r.state) for r in device_sync.read(connection)] == [
            ("claude-bot", "refused"), ("cursor-bot", "synced")]


@pytest.mark.parametrize("second_pass", ["same state", "other state", "other checkout",
                                         "linked db"])
def test_an_overlapping_deploy_pass_leaves_the_active_pass_and_its_placement_guard_alone(
    tmp_path: Path, box_behind_new_pin: tuple[Path, Path], second_pass: str
) -> None:
    upstream, box = box_behind_new_pin
    home = tmp_path / "home"
    assert pstack_pin.install_skills(box, home, "cloud") == []
    git(box, "pull", "-q", "--ff-only", "origin", "main")
    queue, pool = box_queue(tmp_path)
    temp = tmp_path / "elsewhere"
    temp.mkdir()
    environ = {"PATH": os.environ["PATH"], "HOME": str(home), "ORCH_DB": str(queue.path),
               "TMPDIR": str(temp)}
    kw = dict(device="box", environ=environ, webhook=Webhook(), now=NOW,
              owner=lambda _: True, homes=(home,))
    ready, resume = threading.Event(), threading.Event()
    installs: list[tuple[dict, int]] = []
    first: list[str] = []

    def slow_installer(argv, env, log_path):
        ready.set()
        assert resume.wait(30)
        with queue.connect() as connection:
            busy = slots_in_use(connection, pool.config)
        installs.append((busy, run_service(argv, env, log_path)))
        return installs[-1][1]

    thread = threading.Thread(target=lambda: first.append(
        self_deploy.deploy(box, tmp_path / "state", install=slow_installer, **kw).kind))
    thread.start()
    try:
        assert ready.wait(30)
        assert box_rows(queue) == [("box", "deploying")]

        if second_pass in ("other checkout", "linked db"):
            other = tmp_path / "other-box"
            git(tmp_path, "clone", "-q", "--branch", "main", str(tmp_path / "origin.git"),
                str(other))
            if second_pass == "linked db":
                alias = tmp_path / "alias.db"
                alias.symlink_to(queue.path)
                environ = {**environ, "ORCH_DB": str(alias)}
            second = self_deploy.deploy(other, tmp_path / "other-state",
                                        **{**kw, "environ": environ})
        else:
            state = "state" if second_pass == "same state" else "other-state"
            second = self_deploy.deploy(box, tmp_path / state, **kw)
        enqueue(queue, "1")

        assert pool.claim("codex") is None
        assert box_rows(queue) == [("box", "deploying")]
        assert (second.kind, second.detail) == ("skipped", "another deploy pass is running")
    finally:
        resume.set()
        thread.join(30)
    assert not thread.is_alive()
    assert first == ["up-to-date"]
    assert [(busy.get("box", 0), code) for busy, code in installs] == [(0, 0)]
    assert box_rows(queue) == []
    assert pool.claim("codex") is not None


def test_a_deploy_pass_finding_the_lock_held_skips_and_writes_nothing(repo: Repo) -> None:
    run(repo)
    state_file = repo.state / "self-deploy.state.json"
    before = state_file.read_bytes(), log(repo)
    write(repo.upstream, "lib/code.py", "VERSION = 2\n")
    repo.commit("code")
    old = repo.head()

    with open(repo.state / "self-deploy.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        outcome, runs, posts = run(repo)

    assert (outcome.kind, outcome.detail) == ("skipped", "another deploy pass is running")
    assert (state_file.read_bytes(), log(repo)) == before
    assert repo.head() == old
    assert runs.calls == [] and posts.calls == []


# --- upstream turns the settings files into templates ----------------------------------------

TEMPLATE = "template: true\npoll_seconds: 30\n"
BOX_MACHINES = ("devices:\n  - name: box\n    local: true\n    slot_max: 6\n"
                "    harnesses: {claude: claude-bot}\n")


@pytest.fixture
def settled(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> Repo:
    """A box whose checkout holds real settings, with an empty settings folder."""
    for name in ("ORCH_NO_LOCAL_OVERLAY", "ORCH_CONFIG", "ORCH_MACHINES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(repo.box.parent))
    write(repo.upstream, "machines.yml", BOX_MACHINES)
    repo.commit("machines")
    git(repo.box, "pull", "--quiet", "--ff-only", "origin", "main")
    return repo


def upstream_templates(repo: Repo) -> str:
    write(repo.upstream, "orch.yml", TEMPLATE)
    write(repo.upstream, "machines.yml", TEMPLATE)
    return repo.commit("templates")


def own(repo: Repo, name: str) -> Path:
    return repo.box.parent / ".config/factory" / name


@pytest.mark.parametrize("dirty", [False, True], ids=["clean", "dirty"])
def test_a_template_upstream_moves_the_boxs_settings_out_first(settled: Repo, dirty: bool) -> None:
    if dirty:
        write(settled.box, "machines.yml", BOX_MACHINES.replace("slot_max: 6", "slot_max: 1"))
    mine = {name: (settled.box / name).read_bytes() for name in ("orch.yml", "machines.yml")}
    new = upstream_templates(settled)

    outcome, _, posts = run(settled)

    assert (outcome.kind, settled.head(), posts.calls) == ("deployed", new, [])
    assert {name: own(settled, name).read_bytes() for name in mine} == mine
    assert (settled.box / "machines.yml").read_text(encoding="utf-8") == TEMPLATE
    assert git(settled.box, "status", "--porcelain") == ""
    backup = settled.state / "self-deploy"
    assert len(list(backup.glob("*/files/machines.yml"))) == int(dirty)


@pytest.mark.parametrize("dirty", [False, True], ids=["clean", "dirty"])
def test_a_template_upstream_leaves_settings_that_already_moved_alone(settled: Repo, dirty: bool) -> None:
    config_move.move(settled.box)
    own(settled, "machines.yml").write_text(BOX_MACHINES + "# newer\n", encoding="utf-8")
    if dirty:
        write(settled.box, "machines.yml", BOX_MACHINES + "# stale\n")
    new = upstream_templates(settled)

    assert run(settled)[0].kind == "deployed"

    assert settled.head() == new
    assert own(settled, "machines.yml").read_text(encoding="utf-8").endswith("# newer\n")
    assert git(settled.box, "status", "--porcelain") == ""


def test_a_dry_run_before_a_template_moves_nothing(settled: Repo) -> None:
    upstream_templates(settled)
    environ = {"PATH": os.environ["PATH"], "HOME": str(settled.box.parent), **GIT_ENV}
    outcome = self_deploy.deploy(settled.box, settled.state, device="box", environ=environ,
                                 webhook=WEBHOOK, now=NOW, install=Runs(), post=Posts(),
                                 owner=lambda _path: True, clock=lambda: 0.0, dry_run=True)
    assert outcome.kind == "would-deploy"
    assert not own(settled, "orch.yml").exists()


def held_with(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detail: str) -> SQLiteJobQueue:
    """One pass holds the box at its commit, changing no file, and says `detail`."""
    monkeypatch.setattr(self_deploy, "own_repo", lambda checkout=self_deploy.ROOT: "acme/factory")
    queue, _ = box_queue(tmp_path)
    old, before = repo.head(), repo.snapshot()
    new = upstream_templates(repo)
    outcome, runs, posts = run(repo, db=queue.path)
    assert outcome.kind == "conflict" and detail in outcome.detail
    assert repo.head() == old and repo.snapshot() == before
    assert runs.calls == [] and len(posts.calls) == 1
    assert held_rows(queue) == [("box", "", "held", old, new)]
    return queue


def test_a_failed_move_holds_the_box_at_its_commit_until_it_works(
    settled: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = own(settled, "orch.local.yml")
    blocker.parent.mkdir(parents=True)
    blocker.write_text("linear: somebody\n", encoding="utf-8")

    queue = held_with(settled, tmp_path, monkeypatch, "already there and differs")

    blocker.unlink()
    assert run(settled, db=queue.path, now=NOW + 120)[0].kind == "deployed"
    assert held_rows(queue) == []


def test_a_variable_naming_the_checkouts_file_holds_the_box(
    settled: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Moving would not help: every program would go on to read the template."""
    link = tmp_path / "link"
    link.symlink_to(settled.box)
    monkeypatch.setenv("ORCH_CONFIG", str(link / "orch.yml"))
    held_with(settled, tmp_path, monkeypatch, "orch.yml (named by ORCH_CONFIG)")


def test_a_rollback_after_the_move_restores_the_checkout_and_keeps_the_settings(
    settled: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(settled.box, "machines.yml", BOX_MACHINES + "# local\n")
    new = upstream_templates(settled)
    real = self_deploy.Git.out

    def merge_then_fail(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        if args[0] == "merge":
            raise self_deploy.GitError(args, 1)
        return result

    old, before = settled.head(), settled.snapshot()
    with monkeypatch.context() as patch:
        patch.setattr(self_deploy.Git, "out", merge_then_fail)
        assert run(settled)[0].kind == "rolled-back"
    assert settled.head() == old and settled.snapshot() == before
    assert own(settled, "machines.yml").read_text(encoding="utf-8").endswith("# local\n")

    assert run(settled, now=NOW + 120)[0].kind == "deployed"
    assert settled.head() == new
    assert own(settled, "machines.yml").read_text(encoding="utf-8").endswith("# local\n")


def test_a_conflict_elsewhere_moves_no_settings(settled: Repo) -> None:
    write(settled.box, "deploy/install.sh", "#!/bin/sh\necho box\n")
    write(settled.upstream, "deploy/install.sh", "#!/bin/sh\necho upstream\n")
    upstream_templates(settled)
    assert run(settled)[0].detail == "local edits conflict with upstream: deploy/install.sh"
    assert not own(settled, "orch.yml").exists()
