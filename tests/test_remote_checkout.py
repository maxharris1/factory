"""#94: a remote placement gets its job checkout on the placed device.

`orch job run --worktree` (and so the #82 waiter, which always passes it)
makes the job's checkout on whatever device the pool placed it: a git
worktree on the box, as before, or a clone at the job's head in
`<workdir_root>/jobs/<job-id>` on a remote device, made through the
device's ssh alias. The harness then runs there under `bash -lc`, so the
bot's login PATH (gh, claude, codex) is loaded, with the brief on stdin and
ORCH_JOB_BRIEF / ORCH_JOB_WORKTREE naming the remote paths.

Before anything starts, one ssh call checks under `bash -lc` that git, gh
and the harness binary exist. A missing one, an unreachable device or a
failed clone fails fast with a one-line reason, releases the slot and
requeues the job: no round, no attempt, never `running` with no slot.

Every test uses tests/fake_ssh.py first on PATH: no real ssh, no network
(the "remote" origin is a file:// repository in tmp_path).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import remote
from lib.device_pool import CHECKOUT_BACKOFF_SECONDS, DevicePool
from lib.queue import JobRequest, SQLiteJobQueue
from tests.test_remote_start import Ssh, config_of, machines_file

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "bin" / "orch"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
BRIEF = "# Factory job brief: review\n\nReview PR #7 at its head.\n"

# The harness the bot's config names. It is found only through the bot's
# login PATH (~/.bash_profile), never the bare ssh PATH, and it records what
# it saw: where it ran, the checkout's HEAD and branch, its stdin, and the
# job environment.
HARNESS = """#!{python}
import json, os, subprocess, sys
if sys.argv[1:] == ["--version"]:
    print("fake-harness 1.0.0")
    sys.exit(0)
def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()
keys = ("ORCH_JOB_ID", "ORCH_JOB_BOT", "ORCH_JOB_DEVICE", "ORCH_JOB_WORKDIR",
        "ORCH_JOB_WORKTREE", "ORCH_JOB_BRIEF", "ORCH_DB", "PATH")
brief = os.environ.get("ORCH_JOB_BRIEF")
json.dump({{
    "cwd": os.getcwd(),
    "head": git("rev-parse", "HEAD"),
    "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
    "status": git("status", "--porcelain", "--untracked-files=all"),
    "stdin": sys.stdin.read(),
    "brief_file": open(brief).read() if brief else None,
    "argv": sys.argv[1:],
    **{{key: os.environ.get(key) for key in keys}},
}}, open({report!r}, "w"))
sys.exit(int(os.environ.get("HARNESS_EXIT", "0")))
"""


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV},
        text=True, capture_output=True, check=True,
    ).stdout.strip()


class Device:
    """The fake remote device: its origin, its bot's HOME and login PATH."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        login_tools: tuple[str, ...] = ("git", "gh", "harness"),
        venv_lacks: tuple[str, ...] | None = (),
        python3_lacks: tuple[str, ...] | None = None,
    ):
        self.tmp = tmp_path
        self.ssh = Ssh(tmp_path)
        self.report = tmp_path / "harness.json"
        # origin: owner/repo with main and a PR branch "feature" one commit ahead
        remotes = tmp_path / "origin"
        bare = remotes / "owner" / "repo.git"
        bare.parent.mkdir(parents=True)
        git("init", "--bare", "-q", "-b", "main", str(bare))
        seed = tmp_path / "seed"
        git("clone", "-q", str(bare), str(seed))
        (seed / "README").write_text("one\n", encoding="utf-8")
        git("add", ".", cwd=seed)
        git("commit", "-q", "-m", "one", cwd=seed)
        git("push", "-q", "origin", "HEAD:main", cwd=seed)
        self.main = git("rev-parse", "HEAD", cwd=seed)
        git("checkout", "-q", "-b", "feature", cwd=seed)
        (seed / "change").write_text("two\n", encoding="utf-8")
        git("add", ".", cwd=seed)
        git("commit", "-q", "-m", "two", cwd=seed)
        git("push", "-q", "origin", "feature", cwd=seed)
        self.feature = git("rev-parse", "HEAD", cwd=seed)
        self.template = f"file://{remotes}/{{repo}}.git"
        # the bot's login PATH holds exactly login_tools (plus the basics)
        self.bin = tmp_path / "remote-bin"
        self.bin.mkdir()
        for name in ("sh", "cat", "mkdir", "printf", "env", "id", "uname", "grep", "touch", "mv", "awk"):
            found = _which(name)
            if found:
                (self.bin / name).symlink_to(found)
        if "git" in login_tools:
            (self.bin / "git").symlink_to(_which("git"))
        if "gh" in login_tools:
            stub = self.bin / "gh"
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)
        if "harness" in login_tools:
            harness = self.bin / "fakeharness"
            harness.write_text(
                HARNESS.format(python=sys.executable, report=str(self.report)), encoding="utf-8"
            )
            harness.chmod(0o755)
        self.home = tmp_path / "remote-home"
        self.home.mkdir()
        self.venv_python = self.home / ".local/share/factory/venv/bin/python"
        if venv_lacks is not None:
            python_lacking(self.venv_python, venv_lacks)
        if python3_lacks is not None:
            python_lacking(self.bin / "python3", python3_lacks)
        # /etc/profile may reset PATH; the bot's profile then sets its own.
        (self.home / ".bash_profile").write_text(f'PATH="{self.bin}"\nexport PATH\n', encoding="utf-8")

    def env(self) -> dict[str, str]:
        return {
            **self.ssh.env(),
            **GIT_ENV,
            # a bare (non-login) ssh PATH: sh and bash, but neither the
            # harness nor this bot's gh
            "FAKE_SSH_PATH": "/usr/bin:/bin",
            "FAKE_SSH_HOME": str(self.home),
        }

    def job_dir(self, bot: str, job_id: str) -> Path:
        return self.tmp / "remote" / bot / "work" / "jobs" / job_id

    def seen(self) -> dict:
        return json.loads(self.report.read_text(encoding="utf-8"))


def python_lacking(path: Path, modules: tuple[str, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    shadow = path.parent / f"{path.name}-shadow"
    shadow.mkdir()
    for module in modules:
        (shadow / f"{module}.py").write_text(f"raise ImportError('no {module}')\n", encoding="utf-8")
    path.write_text(f'#!/bin/sh\nPYTHONPATH="{shadow}" exec "{sys.executable}" "$@"\n', encoding="utf-8")
    path.chmod(0o755)


def _which(name: str) -> str | None:
    import shutil

    for directory in ("/usr/bin", "/bin", "/usr/local/bin"):
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(name)


def remote_job(
    tmp_path: Path,
    recipient: str = "codex",
    *,
    head: str | None,
    detail: dict | None = None,
    box: bool = False,
) -> tuple[Path, SQLiteJobQueue, DevicePool, str]:
    machines = machines_file(tmp_path, box_enabled=box, pc=not box)
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=time.time)
    job_id = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="7",
            action="review",
            recipient=recipient,
            source_comment_id="go-7",
            timeout_seconds=3600,
            head=head,
            detail=json.dumps(detail or {"round": "1/3", "risk": "high"}),
        ),
        dedupe_key="7",
    ).id
    pool = DevicePool(queue, config_of(machines))
    claimed = pool.claim(recipient)
    assert claimed is not None and claimed[1].device == ("box" if box else "pc")
    return machines, queue, pool, job_id


def run_job(
    tmp_path: Path,
    device: Device,
    machines: Path,
    job_id: str,
    *command: str,
    bot: str = "codex-bot",
    brief: bool = True,
    template: str | None = None,
    extra_env: dict[str, str] | None = None,
    extra_args: tuple[str, ...] = (),
) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("ORCH_DB", "ORCH_JOB_BRIEF")}
    env.update(device.env())
    env.update(extra_env or {})
    box_brief = tmp_path / "state" / "brief.md"
    box_brief.parent.mkdir(exist_ok=True)
    box_brief.write_text(BRIEF, encoding="utf-8")
    if brief:
        env["ORCH_JOB_BRIEF"] = str(box_brief)
    with open(box_brief, "rb") as stdin:
        proc = subprocess.run(
            [
                sys.executable, str(ORCH), "job", "run", bot, job_id,
                "--db", str(tmp_path / "orch.db"), "--machines", str(machines),
                "--worktree", "--git-url-template", template or device.template,
                *extra_args, "--", *(command or ("fakeharness",)),
            ],
            stdin=stdin,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
    return proc.returncode, proc.stderr


def row(queue: SQLiteJobQueue, job_id: str) -> dict:
    with queue.connect() as connection:
        return dict(connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())


def scripts(device: Device) -> list[str]:
    return [call["script"] or "" for call in device.ssh.calls()]


def starts(device: Device) -> list[str]:
    return [item for item in scripts(device) if item.startswith(f"exec env {remote.TAG_ENV}=")]


# --- a remote placement gets a checkout and runs there ----------------------


def test_remote_worktree_checks_out_the_job_head_and_runs_the_harness_there(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(
        tmp_path, head=device.feature, detail={"gitBranchName": "feature", "base_branch": "main"}
    )
    code, err = run_job(tmp_path, device, machines, job_id)

    assert code == 0, err
    workdir = device.job_dir("codex-bot", job_id)
    seen = device.seen()
    assert seen["cwd"] == str(workdir)
    assert seen["head"] == device.feature  # the job's head ...
    assert seen["branch"] == "feature"  # ... on the job's branch
    assert seen["status"] == ""  # orch's own files never show as changes
    assert seen["ORCH_JOB_WORKTREE"] == seen["ORCH_JOB_WORKDIR"] == str(workdir)
    assert (seen["ORCH_JOB_ID"], seen["ORCH_JOB_BOT"], seen["ORCH_JOB_DEVICE"]) == (
        job_id, "codex-bot", "pc",
    )
    assert seen["ORCH_DB"] is None  # the box database never reaches the device
    # the brief reaches the remote harness on stdin, as on the box, and
    # ORCH_JOB_BRIEF names a copy on the device
    assert seen["stdin"] == BRIEF
    assert seen["ORCH_JOB_BRIEF"] == remote.brief_path(
        remote.RemoteTarget("pc", "a", "codex-bot", str(tmp_path / "remote/codex-bot/work"), job_id)
    )
    assert seen["brief_file"] == BRIEF
    assert not seen["ORCH_JOB_BRIEF"].startswith(str(workdir) + "/")  # beside, not in, the checkout
    # found only through the bot's login PATH: the harness ran under bash -lc
    assert seen["PATH"] == str(device.bin)
    calls = device.ssh.calls()
    assert all(
        (call["user"], call["alias"]) == ("codex-bot", "fakepc-codex-bot") for call in calls
    )
    kinds = scripts(device)
    assert "bash -lc" in kinds[0] and "command -v" in kinds[0]  # preflight first
    assert "bash -lc" in kinds[1] and "git" in kinds[1]  # then the checkout
    assert len(starts(device)) == 1 and "bash -lc" in starts(device)[0]
    assert pool.placement(job_id) is None  # released once the worker was gone
    assert row(queue, job_id)["state"] == "running"  # job run never finishes a job


def test_remote_worktree_with_no_head_checks_out_the_base_branch(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head=None, detail={"base_branch": "main"})
    code, err = run_job(tmp_path, device, machines, job_id, brief=False)

    assert code == 0, err
    seen = device.seen()
    assert seen["head"] == device.main
    assert seen["ORCH_JOB_BRIEF"] is None  # no brief on the box: none named remotely
    assert seen["stdin"] == BRIEF  # stdin is still forwarded as is


def test_remote_head_not_on_the_named_branch_is_checked_out_detached(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(
        tmp_path, head=device.main, detail={"gitBranchName": "feature"}
    )
    code, err = run_job(tmp_path, device, machines, job_id)

    assert code == 0, err
    seen = device.seen()
    assert seen["head"] == device.main
    assert seen["branch"] == "HEAD"  # the branch has moved on: never reset it to head


def test_remote_rerun_reuses_the_existing_checkout(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    workdir = device.job_dir("codex-bot", job_id)
    code, err = run_job(tmp_path, device, machines, job_id)
    assert code == 0, err
    (workdir / "work-in-progress").write_text("kept\n", encoding="utf-8")
    assert pool.claim("codex") is None  # still running; take its slot again by hand
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO device_slots (job_id, device, harness, os_user, placed_at) "
            "VALUES (?, 'pc', 'codex', 'codex-bot', ?)",
            (job_id, time.time()),
        )
        connection.commit()

    code, err = run_job(tmp_path, device, machines, job_id)

    assert code == 0, err
    assert "reused" in err
    assert (workdir / "work-in-progress").read_text(encoding="utf-8") == "kept\n"


def test_harness_exit_status_is_passed_through(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    code, err = run_job(tmp_path, device, machines, job_id, extra_env={})
    assert code == 0, err
    # the harness's own failure is the harness's: no requeue, slot released
    device.report.unlink()
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO device_slots (job_id, device, harness, os_user, placed_at) "
            "VALUES (?, 'pc', 'codex', 'codex-bot', ?)",
            (job_id, time.time()),
        )
        connection.commit()
    code, err = run_job(
        tmp_path, device, machines, job_id, "env", "HARNESS_EXIT=3", "fakeharness"
    )
    assert code == 3, err
    assert row(queue, job_id)["state"] == "running"
    assert pool.placement(job_id) is None


# --- preflight and clone failures requeue, never charging a round ------------


def assert_requeued(
    queue: SQLiteJobQueue, pool: DevicePool, job_id: str, before: dict, code: int, err: str
) -> None:
    assert code == 75, err  # EX_TEMPFAIL: requeued, try again
    after = row(queue, job_id)
    assert after["state"] == "queued"  # never left running with no slot
    assert pool.placement(job_id) is None  # the slot is free
    assert after["attempt"] == before["attempt"] == 1  # no attempt charged
    assert after["detail"] == before["detail"]  # no round charged
    assert after["generation"] == before["generation"]
    assert after["finished_at"] is None and after["handoff_comment_id"] is None
    assert after["failure_handled"] == 0
    assert after["last_activity_at"] >= before["last_activity_at"]  # queue clock restarted
    reason = [line for line in err.splitlines() if "requeued" in line]
    assert len(reason) == 1, err  # one clear line


@pytest.mark.parametrize(
    ("tools", "missing"),
    [
        (("git", "harness"), "gh"),
        (("git", "gh"), "fakeharness"),
        (("gh", "harness"), "git"),
        ((), "git gh fakeharness"),
    ],
    ids=["gh", "harness", "git", "all"],
)
def test_a_missing_tool_fails_fast_and_requeues_without_a_round(
    tmp_path: Path, tools: tuple[str, ...], missing: str
) -> None:
    device = Device(tmp_path, login_tools=tools)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    before = row(queue, job_id)

    code, err = run_job(tmp_path, device, machines, job_id)

    assert_requeued(queue, pool, job_id, before, code, err)
    assert f"missing under bash -lc on pc: {missing}" in err
    assert len(device.ssh.calls()) == 1  # the preflight only: no clone, no start
    assert starts(device) == []
    assert not device.report.exists()
    assert not device.job_dir("codex-bot", job_id).exists()


def test_a_failed_clone_fails_fast_and_requeues_without_a_round(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    before = row(queue, job_id)

    code, err = run_job(
        tmp_path, device, machines, job_id, template=f"file://{tmp_path}/missing/{{repo}}.git"
    )

    assert_requeued(queue, pool, job_id, before, code, err)
    assert "checkout failed on pc: git fetch failed" in err
    assert starts(device) == []
    assert not device.report.exists()


def test_a_head_the_origin_does_not_have_fails_fast_and_requeues(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head="f" * 40)
    before = row(queue, job_id)

    code, err = run_job(tmp_path, device, machines, job_id)

    assert_requeued(queue, pool, job_id, before, code, err)
    assert f"cannot fetch {'f' * 40}" in err
    assert starts(device) == []


def test_an_unreachable_device_fails_fast_and_requeues(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    device.ssh.offline("fakepc-codex-bot").touch()
    before = row(queue, job_id)

    code, err = run_job(tmp_path, device, machines, job_id)

    assert_requeued(queue, pool, job_id, before, code, err)
    assert "pc is unreachable over ssh" in err
    assert starts(device) == []


def test_requeued_job_can_be_claimed_again(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    code, err = run_job(
        tmp_path, device, machines, job_id, template=f"file://{tmp_path}/missing/{{repo}}.git"
    )
    assert code == 75, err
    assert pool.claim("codex") is None  # the only device is backed off first
    queue.clock = lambda: time.time() + CHECKOUT_BACKOFF_SECONDS[0]
    claimed = pool.claim("codex")
    assert claimed is not None and claimed[0].id == job_id


def test_preflight_raises_preflight_error_for_remote_failures_only() -> None:
    target = remote.RemoteTarget("pc", "fakepc-codex-bot", "codex-bot", "/tmp/work", "job1")

    class StubTransport:
        def __init__(self, result: remote.Called) -> None:
            self.result = result

        def run(self, argv, *, timeout: float) -> int:
            return self.result.code

        def call(self, argv, *, timeout: float, input: bytes | None = None) -> remote.Called:
            return self.result

    for called, expected in (
        (remote.Called(3, "", "orch-preflight: missing codex\n"), "missing under bash -lc on pc: codex"),
        (remote.Called(127, "", ""), "bash not found on pc"),
        (remote.Called(2, "", ""), "preflight on pc exited 2"),
    ):
        with pytest.raises(remote.PreflightError) as raised:
            remote.preflight(StubTransport(called), target, "codex")
        assert isinstance(raised.value, remote.CheckoutError)
        assert str(raised.value) == expected

    with pytest.raises(remote.CheckoutError) as raised:
        remote.preflight(StubTransport(remote.Called(remote.SSH_UNREACHABLE, "", "")), target, "codex")
    assert not isinstance(raised.value, remote.PreflightError)


@pytest.mark.parametrize(
    ("code", "stderr", "kind"),
    [
        (255, "", "UnreachableError"),
        (3, "fatal: unable to access 'https://h/r/': Could not resolve host: h\n", "RepoNetworkError"),
        (3, "ssh: Could not resolve hostname h: Name or service not known\n"
            "fatal: Could not read from remote repository.\n", "RepoNetworkError"),
        (3, "ssh: connect to host h port 22: Connection refused\n", "RepoNetworkError"),
        (3, "fatal: unable to access 'https://h/r/': Failed to connect to h port 443 after 0 ms: "
            "Couldn't connect to server\n", "RepoNetworkError"),
        (3, "ssh: connect to host h port 22: Connection timed out\n", "RepoNetworkError"),
        (3, "fatal: unable to access 'https://h/r/': Recv failure: Connection reset by peer\n", "RepoNetworkError"),
        (3, "fatal: unable to access 'https://h/r/': The requested URL returned error: 503\n", "RepoNetworkError"),
        (3, "error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502\n", "RepoNetworkError"),
        (3, "ssh: connect to host h port 22: Network is unreachable\n", "RepoNetworkError"),
        (3, "ssh: connect to host h port 22: No route to host\n", "RepoNetworkError"),
        (3, "ssh: connect to host h port 22: Operation timed out\n", "RepoNetworkError"),
        (3, "remote: HTTP 503\n", "RepoNetworkError"),
        (3, "agent.sh: connection refused\n"  # a login profile's line, not git's
            "fatal: Authentication failed for 'https://h/r/'\n", "CheckoutError"),
        (3, "agent.sh: connection refused\ngit@h: Permission denied (publickey).\n"
            "fatal: Could not read from remote repository.\n", "CheckoutError"),
        (3, "fatal: repository 'https://h/r/' not found\n", "NotFoundError"),
        (3, "ERROR: Repository not found.\nfatal: Could not read from remote repository.\n", "NotFoundError"),
        (3, "fatal: remote error: upload-pack: not our ref 0123\n", "NotFoundError"),
        (3, "fatal: couldn't find remote ref main\n", "NotFoundError"),
        (3, "ssh: connect to host h port 22: Connection refused\nfatal: repository 'https://h/r/' not found\n",
         "NotFoundError"),
        (3, "fatal: Authentication failed for 'https://h/r/'\n", "CheckoutError"),
        (3, "fatal: unable to access 'https://h/r/': The requested URL returned error: 403\n", "CheckoutError"),
        (3, "fatal: something new\n", "CheckoutError"),
        (3, "", "CheckoutError"),
        (3, "fatal: Could not resolve host: h\n"  # the mirror's fetch, then another failure
            "orch-checkout: git checkout failed\n", "CheckoutError"),
        (124, "orch-checkout: timed out after 900 seconds\n", "RepoNetworkError"),
        (3, "fatal: unable to access 'https://h/r/': gnutls_handshake() failed: Error in the pull function.\n",
         "RepoNetworkError"),
        (3, "fatal: unable to access 'https://h/r/': OpenSSL SSL_connect: SSL_ERROR_SYSCALL in connection to h:443\n",
         "RepoNetworkError"),
        (3, "fatal: unable to access 'https://h/r/': SSL connection timeout\n", "RepoNetworkError"),
        (3, "fatal: unable to access 'https://h/r/': Empty reply from server\n", "RepoNetworkError"),
        (3, "error: RPC failed; curl 56 Recv failure\nfatal: early EOF\n", "RepoNetworkError"),
        (3, "error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly\n", "RepoNetworkError"),
        (3, "fatal: unable to access 'https://h/r/': The requested URL returned error: 429\n", "RepoNetworkError"),
        (3, "kex_exchange_identification: Connection closed by remote host\n", "RepoNetworkError"),
        (3, "kex_exchange_identification: read: Connection reset by peer\n", "RepoNetworkError"),
        (3, "fatal: unable to access 'https://h/r/': SSL certificate problem: self-signed certificate\n",
         "CheckoutError"),
    ],
)
def test_a_failed_checkout_says_whose_fault_it_is(code: int, stderr: str, kind: str) -> None:
    target = remote.RemoteTarget("pc", "fakepc-codex-bot", "codex-bot", "/tmp/work", "job1")
    if code == 3 and "orch-checkout" not in stderr:
        stderr += "orch-checkout: git fetch failed\n"
    transport = SimpleNamespace(call=lambda *_args, **_kwargs: remote.Called(code, "", stderr))
    with pytest.raises(remote.CheckoutError) as raised:
        remote.checkout(
            transport, target, url="https://h/r", head=None, base_branch=None, branch=None, brief=None
        )
    assert type(raised.value).__name__ == kind


def test_missing_binary_records_per_harness_backoff_and_fails_over_without_affecting_other_harnesses(
    tmp_path: Path,
) -> None:
    device = Device(tmp_path, login_tools=("git", "gh"))
    machines = machines_file(tmp_path, box_enabled=True, pc=True)
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=time.time)
    job_id = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="7",
            action="review",
            recipient="codex",
            source_comment_id="go-7",
            timeout_seconds=3600,
            head=device.feature,
            detail=json.dumps({"round": "1/3", "risk": "high"}),
        ),
        dedupe_key="7",
    ).id
    pool = DevicePool(queue, config_of(machines))
    claimed = pool.claim("codex")
    assert claimed is not None and claimed[1].device == "pc"
    before = row(queue, job_id)

    code, err = run_job(tmp_path, device, machines, job_id)

    assert_requeued(queue, pool, job_id, before, code, err)
    assert "missing under bash -lc on pc: fakeharness" in err
    with queue.connect() as connection:
        rows = connection.execute(
            "SELECT device, harness, until, reason FROM device_backoff"
        ).fetchall()
    assert len(rows) == 1
    assert (str(rows[0][0]), str(rows[0][1])) == ("pc", "codex")
    assert float(rows[0][2]) > time.time()
    assert str(rows[0][3]) == "missing under bash -lc on pc: fakeharness"

    failover = pool.claim("codex")
    assert failover is not None and failover[0].id == job_id and failover[1].device == "box"

    claude_id = queue.enqueue(
        JobRequest(
            repo="owner/repo",
            ticket_id="8",
            action="build",
            recipient="claude",
            source_comment_id="go-8",
            timeout_seconds=3600,
            head=device.feature,
            detail=json.dumps({"round": "1/3", "risk": "high"}),
        ),
        dedupe_key="8",
    ).id
    claude_claim = pool.claim("claude")
    assert claude_claim is not None and claude_claim[0].id == claude_id and claude_claim[1].device == "pc"


def test_missing_binary_keeps_job_queued_when_every_device_is_backed_off(tmp_path: Path) -> None:
    device = Device(tmp_path, login_tools=("git", "gh"))
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    before = row(queue, job_id)

    code, err = run_job(tmp_path, device, machines, job_id)

    assert_requeued(queue, pool, job_id, before, code, err)
    assert pool.claim("codex") is None
    assert row(queue, job_id)["state"] == "queued"

    with queue.connect() as connection:
        until = float(
            connection.execute(
                "SELECT until FROM device_backoff WHERE device = 'pc' AND harness = 'codex'"
            ).fetchone()[0]
        )
    later_queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: until + 1.0)
    later_pool = DevicePool(later_queue, config_of(machines))
    recovered = later_pool.claim("codex")
    assert recovered is not None and recovered[0].id == job_id and recovered[1].device == "pc"


@pytest.mark.parametrize(
    ("tools", "template", "reason"),
    [
        (("git", "harness"), None, "missing under bash -lc on pc: gh"),
        (("git", "gh", "harness"), "file://{tmp}/missing/{{repo}}.git", "git fetch failed"),
        (("git", "gh", "harness"), "https://user:secret@example.invalid/{{repo}}.git", "credentials"),
    ],
    ids=["preflight", "clone", "url"],
)
def test_a_failed_start_after_taking_over_a_dead_runners_slot_still_requeues(
    tmp_path: Path, tools: tuple[str, ...], template: str | None, reason: str
) -> None:
    device = Device(tmp_path, login_tools=tools)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    # a runner that died after recording its remote start, before spawning ssh
    pool.attach_runner(job_id, owner="codex", pid=99999999, start=None, alive=lambda *_: False)
    pool.attach_worker(job_id, owner="codex", remote=True)
    before = row(queue, job_id)

    code, err = run_job(
        tmp_path, device, machines, job_id,
        template=template.format(tmp=tmp_path) if template else None,
    )

    assert_requeued(queue, pool, job_id, before, code, err)
    assert reason in err
    assert starts(device) == []
    assert not device.report.exists()


def test_a_credential_carrying_url_template_is_refused_and_requeued(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    before = row(queue, job_id)
    code, err = run_job(
        tmp_path, device, machines, job_id, template="https://user:secret@example.invalid/{repo}.git"
    )
    assert_requeued(queue, pool, job_id, before, code, err)
    assert "secret" not in err
    assert device.ssh.calls() == []  # refused on the box: the URL never reached ssh


# --- preflight checks the factory python imports bin/orch's modules ----------


def preflight_on(device: Device, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in device.env().items():
        monkeypatch.setenv(name, value)
    target = remote.RemoteTarget("pc", "fakepc-codex-bot", "codex-bot", str(device.tmp / "work"), "job1")
    remote.preflight(remote.SshTransport(), target, "fakeharness")


def test_preflight_passes_on_the_venv_python_when_path_python3_lacks_the_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = Device(tmp_path, python3_lacks=("yaml", "markdown_it"))
    preflight_on(device, monkeypatch)


@pytest.mark.parametrize(
    "lacks", [("yaml",), ("markdown_it",), ("yaml", "markdown_it")], ids=["yaml", "markdown_it", "both"]
)
def test_preflight_fails_naming_each_module_the_venv_python_lacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lacks: tuple[str, ...]
) -> None:
    device = Device(tmp_path, venv_lacks=lacks, python3_lacks=())
    with pytest.raises(remote.CheckoutError) as raised:
        preflight_on(device, monkeypatch)
    assert str(raised.value) == (
        f"missing under bash -lc on pc: python modules {', '.join(lacks)} for {device.venv_python}"
    )


def test_preflight_falls_back_to_path_python3_and_fails_when_it_lacks_a_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = Device(tmp_path, venv_lacks=None, python3_lacks=("markdown_it",))
    with pytest.raises(remote.CheckoutError) as raised:
        preflight_on(device, monkeypatch)
    assert str(raised.value) == (
        f"missing under bash -lc on pc: python modules markdown_it for {device.bin / 'python3'}"
    )


def test_preflight_fails_when_no_python_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    device = Device(tmp_path, venv_lacks=None, login_tools=("git", "harness"))
    with pytest.raises(remote.CheckoutError) as raised:
        preflight_on(device, monkeypatch)
    assert str(raised.value) == "missing under bash -lc on pc: gh python3"


def test_a_venv_python_lacking_a_module_requeues_the_job_before_any_clone(tmp_path: Path) -> None:
    device = Device(tmp_path, venv_lacks=("yaml",))
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    before = row(queue, job_id)

    code, err = run_job(tmp_path, device, machines, job_id)

    assert_requeued(queue, pool, job_id, before, code, err)
    assert f"missing under bash -lc on pc: python modules yaml for {device.venv_python}" in err
    assert len(device.ssh.calls()) == 1
    assert starts(device) == []


# --- the remote command is orch's, never the harness's ------------------------


def test_scripts_quote_every_job_value_and_name_no_key() -> None:
    target = remote.RemoteTarget("pc", "pc-wsl-codex-bot", "codex-bot", "/home/codex-bot/w", "job1")
    preflight = remote.preflight_script("codex; touch /tmp/pwned")
    assert preflight.startswith("exec bash -lc ")
    assert "'codex; touch /tmp/pwned'" in preflight
    script = remote.checkout_script(
        target,
        url="https://github.com/owner/repo.git",
        head="a" * 40,
        base_branch="main",
        branch="feature/x",
        brief=True,
    )
    assert script.startswith("exec bash -lc ")
    assert "/home/codex-bot/w/jobs/job1" in script
    for bad in ("main; rm -rf /", "-x", "a..b", "x.lock", "feature/"):
        with pytest.raises(remote.RemoteError):
            remote.checkout_script(
                target, url="https://github.com/o/r.git", head=None, base_branch=bad,
                branch=None, brief=False,
            )
    with pytest.raises(remote.RemoteError):
        remote.checkout_script(
            target, url="https://github.com/o/r.git", head="not-a-sha", base_branch=None,
            branch=None, brief=False,
        )
    for item in (preflight, script):
        assert ".ssh" not in item and "IdentityFile" not in item


def test_without_worktree_a_remote_job_still_runs_under_a_login_shell(tmp_path: Path) -> None:
    """No --worktree: no preflight and no checkout, but the login PATH loads."""
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature)
    env = {k: v for k, v in os.environ.items() if k != "ORCH_DB"}
    env.update(device.env())
    proc = subprocess.run(
        [
            sys.executable, str(ORCH), "job", "run", "codex-bot", job_id,
            "--db", str(tmp_path / "orch.db"), "--machines", str(machines),
            "--", "fakeharness",
        ],
        stdin=subprocess.DEVNULL, env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert device.seen()["PATH"] == str(device.bin)
    assert device.seen()["ORCH_JOB_WORKTREE"] is None
    # the launch, its polls (#128) and the gone check: no preflight or checkout
    assert len(starts(device)) == 1
    assert not [
        item for item in scripts(device)
        if item.startswith("exec bash -lc") and not item.endswith(" orch-containers")
    ]


# --- the box is unchanged ----------------------------------------------------


def test_box_worktree_is_unchanged_and_makes_no_ssh_call(tmp_path: Path) -> None:
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature, box=True)
    report = tmp_path / "box.json"
    script = (
        "import json, os, subprocess, sys; "
        "json.dump({'cwd': os.getcwd(), 'wt': os.environ.get('ORCH_JOB_WORKTREE'), "
        "'brief': os.environ.get('ORCH_JOB_BRIEF'), 'stdin': sys.stdin.read(), "
        "'head': subprocess.run(['git', 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()}, "
        f"open({str(report)!r}, 'w'))"
    )
    work = tmp_path / "box-work"
    code, err = run_job(
        tmp_path, device, machines, job_id, sys.executable, "-c", script,
        extra_args=("--work-root", str(work)),
    )

    assert code == 0, err
    seen = json.loads(report.read_text(encoding="utf-8"))
    assert seen["cwd"] == seen["wt"] == str(work / "jobs" / job_id)
    assert seen["head"] == device.feature
    assert seen["brief"] == str(tmp_path / "state" / "brief.md")  # the box path, as before
    assert seen["stdin"] == BRIEF
    assert device.ssh.calls() == []
    assert pool.placement(job_id) is None
    assert f"removed job worktree {work / 'jobs' / job_id}" in err


def test_box_worktree_failure_is_still_exit_1_and_requeued_as_unstarted(tmp_path: Path) -> None:
    """#91: a box setup failure starts no harness, so it is an unstarted requeue."""
    device = Device(tmp_path)
    machines, queue, pool, job_id = remote_job(tmp_path, head=device.feature, box=True)
    code, err = run_job(
        tmp_path, device, machines, job_id, "true",
        template=f"file://{tmp_path}/missing/{{repo}}.git",
        extra_args=("--work-root", str(tmp_path / "box-work")),
    )
    assert code == 1, err
    assert "git fetch failed" in err
    assert row(queue, job_id)["state"] == "queued"
    assert pool.placement(job_id) is None
    assert device.ssh.calls() == []


def _checkout(tmp_path: Path, origin: Path, job_dir: Path) -> str:
    target = remote.RemoteTarget("pc", "a", "codex-bot", str(job_dir.parent.parent), job_dir.name)
    script = remote.checkout_script(
        target, url=f"file://{origin}", head=None, base_branch="main", branch=None, brief=False
    )
    env = {**os.environ, **GIT_ENV, "HOME": str(tmp_path)}
    done = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize("made_by", ["new", "older orch"])
def test_run_records_survive_git_clean_in_new_and_reused_checkouts(tmp_path: Path, made_by: str) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    git("init", "-q", "-b", "main", cwd=origin)
    (origin / "README").write_text("one\n", encoding="utf-8")
    git("add", ".", cwd=origin)
    git("commit", "-q", "-m", "one", cwd=origin)
    job_dir = tmp_path / "w" / "jobs" / "job1"
    assert "new" in _checkout(tmp_path, origin, job_dir)
    if made_by == "older orch":
        (job_dir / ".git/info/exclude").write_text(
            "/.orch-worker.pid\n/.orch-worker-*.pid\n", encoding="utf-8"
        )
        assert "reused" in _checkout(tmp_path, origin, job_dir)
        assert "reused" in _checkout(tmp_path, origin, job_dir)
    tag = "0" * 32
    records = [
        remote.PID_FILE, remote.start_record(tag), remote.tree_record(tag), f"{remote.tree_record(tag)}.lock",
        remote.scope_record(tag), f".orch-worker-{tag}.members.pid",
    ]
    for name in records:
        (job_dir / name).write_text("x\n", encoding="utf-8")

    assert git("status", "--porcelain", "--untracked-files=all", cwd=job_dir) == ""
    git("clean", "-fd", cwd=job_dir)
    assert [name for name in records if not (job_dir / name).exists()] == []
    excludes = (job_dir / ".git/info/exclude").read_text(encoding="utf-8").splitlines()
    assert len(excludes) == len(set(excludes))


# --- #2323: the per-repo mirror the checkout borrows from ---------------------

FLOCK_SHIM = """#!{python}
import fcntl, sys, time
args = sys.argv[1:]
wait = float(args[1]) if args[:1] == ["-w"] else 1e9
deadline = time.monotonic() + wait
while True:
    try:
        fcntl.flock(int(args[-1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit(1)
        time.sleep(0.05)
"""


class Mirrored:
    """An origin, a device root and the job checkouts made from them."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.origin = tmp_path / "origin"
        self.origin.mkdir()
        git("init", "-q", "-b", "main", cwd=self.origin)
        self.commit("README", "one\n")
        git("branch", "gone", cwd=self.origin)
        self.root = tmp_path / "w"
        self.mirror = self.root / "clones" / "owner" / "repo.git"
        self.path = os.environ["PATH"]
        if _which("flock") is None:
            shim = tmp_path / "shim"
            shim.mkdir()
            (shim / "flock").write_text(FLOCK_SHIM.format(python=sys.executable), encoding="utf-8")
            (shim / "flock").chmod(0o755)
            self.path = f"{shim}{os.pathsep}{self.path}"

    def commit(self, name: str, text: str) -> str:
        (self.origin / name).write_text(text, encoding="utf-8")
        git("add", ".", cwd=self.origin)
        git("commit", "-q", "-m", name, cwd=self.origin)
        return git("rev-parse", "HEAD", cwd=self.origin)

    def script(self, job_id: str, *, wait: int = 30, head: str | None = None) -> str:
        target = remote.RemoteTarget("pc", "a", "codex-bot", str(self.root), job_id)
        return remote.checkout_script(
            target, url=f"file://{self.origin}", head=head, base_branch="main", branch=None,
            brief=False, repo="owner/repo", mirror_wait=wait,
        )

    def start(
        self, job_id: str, *, path: str | None = None, wait: int = 30, head: str | None = None,
    ) -> subprocess.Popen:
        env = {**os.environ, **GIT_ENV, "HOME": str(self.tmp), "PATH": path or self.path}
        return subprocess.Popen(
            ["sh", "-c", self.script(job_id, wait=wait, head=head)], env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def checkout(self, job_id: str, **options) -> str:
        proc = self.start(job_id, **options)
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
        return out.strip()

    def job(self, job_id: str) -> Path:
        return self.root / "jobs" / job_id

    def alternates(self, job_id: str) -> str | None:
        found = self.job(job_id) / ".git" / "objects" / "info" / "alternates"
        return found.read_text(encoding="utf-8") if found.exists() else None

    def damage(self, rev: str, how: str) -> None:
        name = git("rev-parse", rev, cwd=self.mirror)
        loose = self.mirror / "objects" / name[:2] / name[2:]
        loose.chmod(0o644)
        if how == "missing":
            loose.unlink()
        elif how == "garbage":
            loose.write_bytes(b"corrupt")
        else:
            loose.write_bytes(zlib.compress(b"blob 6\x00other\n"))

    def own_objects(self, job_id: str) -> dict[str, str]:
        lines = git("count-objects", "-v", cwd=self.job(job_id)).splitlines()
        return dict(line.split(": ", 1) for line in lines)


def test_a_new_checkout_borrows_the_mirrors_objects_and_copies_none(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    head = git("rev-parse", "main", cwd=m.origin)

    assert m.checkout("job1") == f"orch-checkout: ok {head} new mirror"

    assert git("rev-parse", "--is-bare-repository", cwd=m.mirror) == "true"
    assert git("rev-parse", "refs/remotes/origin/main", cwd=m.mirror) == head
    assert m.alternates("job1") == f"{m.mirror}/objects\n"
    assert m.own_objects("job1")["count"] == "0"
    assert m.own_objects("job1")["in-pack"] == "0"
    assert git("rev-parse", "HEAD", cwd=m.job("job1")) == head
    assert git("status", "--porcelain", "--untracked-files=all", cwd=m.job("job1")) == ""
    assert (m.job("job1") / "README").read_text(encoding="utf-8") == "one\n"
    assert not m.mirror.with_name("repo.git.new").exists()


def test_the_next_checkout_fetches_the_mirror_with_prune(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    m.checkout("job1")
    assert git("rev-parse", "refs/remotes/origin/gone", cwd=m.mirror)
    newer = m.commit("CHANGE", "two\n")
    git("branch", "-D", "gone", cwd=m.origin)

    assert m.checkout("job2") == f"orch-checkout: ok {newer} new mirror"

    assert git("rev-parse", "refs/remotes/origin/main", cwd=m.mirror) == newer
    assert "refs/remotes/origin/gone" not in git("for-each-ref", cwd=m.mirror)
    assert m.own_objects("job2")["count"] == "0"
    assert git("config", "gc.auto", cwd=m.mirror) == "0"
    assert git("config", "gc.pruneExpire", cwd=m.mirror) == "never"


def test_concurrent_checkouts_share_one_mirror_under_its_lock(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    head = git("rev-parse", "main", cwd=m.origin)
    procs = {f"job{i}": m.start(f"job{i}") for i in range(4)}
    for job_id, proc in procs.items():
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
        assert out.strip() == f"orch-checkout: ok {head} new mirror", job_id
        assert m.own_objects(job_id)["count"] == "0"
        assert git("rev-parse", "HEAD", cwd=m.job(job_id)) == head
    git("fsck", cwd=m.mirror)
    assert sorted(p.name for p in m.mirror.parent.iterdir()) == ["repo.git", "repo.git.lock"]


def test_a_held_mirror_lock_times_out_to_the_plain_clone_and_the_mirror_is_untouched(
    tmp_path: Path,
) -> None:
    import fcntl

    m = Mirrored(tmp_path)
    m.checkout("job1")
    newer = m.commit("CHANGE", "two\n")
    with open(f"{m.mirror}.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        started = time.monotonic()
        assert m.checkout("job2", wait=1) == f"orch-checkout: ok {newer} new clone"
        assert time.monotonic() - started < 30
        assert git("rev-parse", "refs/remotes/origin/main", cwd=m.mirror) != newer
    assert m.alternates("job2") is None
    assert git("rev-parse", "HEAD", cwd=m.job("job2")) == newer


def test_with_no_flock_the_checkout_is_the_plain_clone(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    bare = tmp_path / "no-flock-bin"
    bare.mkdir()
    for name in ("sh", "bash", "git", "cat", "mkdir", "grep", "touch", "mv", "rm", "ls"):
        found = _which(name)
        if found:
            (bare / name).symlink_to(found)
    head = git("rev-parse", "main", cwd=m.origin)

    assert m.checkout("job1", path=str(bare)) == f"orch-checkout: ok {head} new clone"

    assert not m.mirror.exists()
    assert m.alternates("job1") is None


def test_a_mirror_that_cannot_be_made_falls_back_to_the_plain_clone(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    m.root.mkdir()
    (m.root / "clones").write_text("not a folder\n", encoding="utf-8")
    head = git("rev-parse", "main", cwd=m.origin)

    assert m.checkout("job1") == f"orch-checkout: ok {head} new clone"

    assert m.alternates("job1") is None
    assert (m.root / "clones").read_text(encoding="utf-8") == "not a folder\n"


def test_a_corrupt_mirror_falls_back_to_the_plain_clone_and_is_left_alone(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    m.mirror.mkdir(parents=True)
    (m.mirror / "HEAD").write_text("garbage\n", encoding="utf-8")
    head = git("rev-parse", "main", cwd=m.origin)

    assert m.checkout("job1") == f"orch-checkout: ok {head} new clone"

    assert m.alternates("job1") is None
    assert (m.mirror / "HEAD").read_text(encoding="utf-8") == "garbage\n"
    assert git("rev-parse", "HEAD", cwd=m.job("job1")) == head


def assert_whole_plain_checkout(m: Mirrored, job_id: str, head: str) -> None:
    assert m.alternates(job_id) is None
    assert git("rev-parse", "HEAD", cwd=m.job(job_id)) == head
    git("fsck", "--full", cwd=m.job(job_id))
    git("rev-list", "--objects", "--verify-objects", "--all", "--reflog", "--indexed-objects", cwd=m.job(job_id))


@pytest.mark.parametrize("how", ["missing", "garbage", "wrong hash"])
@pytest.mark.parametrize("which", ["older README", "export-ignored file"])
def test_a_mirror_with_any_unreadable_object_falls_back_to_the_plain_clone(
    tmp_path: Path, which: str, how: str,
) -> None:
    m = Mirrored(tmp_path)
    m.commit(".gitattributes", "z-last export-ignore\n")
    m.commit("z-last", "last\n")
    m.commit("README", "two\n")
    m.checkout("job1")
    m.damage("origin/main~1:README" if which == "older README" else "origin/main:z-last", how)
    head = git("rev-parse", "main", cwd=m.origin)

    assert m.checkout("job2") == f"orch-checkout: ok {head} new clone"

    assert_whole_plain_checkout(m, "job2", head)
    assert git("show", "HEAD~1:README", cwd=m.job("job2")) == "one"
    assert (m.job("job2") / "z-last").read_text(encoding="utf-8") == "last\n"
    assert git("status", "--porcelain", "--untracked-files=all", cwd=m.job("job2")) == ""


GIT_FAILING_BORROWED_CHECKOUT = """#!/bin/sh
{git} "$@"; rc=$?
if [ "$1" = checkout ] && [ -e .git/objects/info/alternates ]; then exit 1; fi
exit $rc
"""


def test_a_failed_checkout_with_alternates_falls_back_to_the_plain_clone(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    (m.origin / "docs").mkdir()
    m.commit("docs/guide", "read me\n")
    m.checkout("job1")
    shim = tmp_path / "git-shim"
    shim.mkdir()
    (shim / "git").write_text(GIT_FAILING_BORROWED_CHECKOUT.format(git=_which("git")), encoding="utf-8")
    (shim / "git").chmod(0o755)
    m.job("job2").mkdir(parents=True)
    (m.job("job2") / "notes").write_text("mine\n", encoding="utf-8")
    (m.job("job2") / remote.PID_FILE).write_text("1\n", encoding="utf-8")
    head = git("rev-parse", "main", cwd=m.origin)

    assert m.checkout("job2", path=f"{shim}{os.pathsep}{m.path}") == f"orch-checkout: ok {head} new clone"

    assert_whole_plain_checkout(m, "job2", head)
    assert (m.job("job2") / "README").read_text(encoding="utf-8") == "one\n"
    assert (m.job("job2") / "notes").read_text(encoding="utf-8") == "mine\n"
    assert (m.job("job2") / remote.PID_FILE).read_text(encoding="utf-8") == "1\n"
    assert git("status", "--porcelain", "--untracked-files=all", cwd=m.job("job2")) == "?? notes"


def test_a_rerun_whose_mirror_turned_unreadable_keeps_its_git_and_stops_borrowing(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    head = git("rev-parse", "main", cwd=m.origin)
    assert m.checkout("job1") == f"orch-checkout: ok {head} new mirror"
    (m.job("job1") / ".git" / "marker").write_text("kept\n", encoding="utf-8")
    m.damage("origin/main:README", "garbage")

    assert m.checkout("job1") == f"orch-checkout: ok {head} reused"

    assert (m.job("job1") / ".git" / "marker").read_text(encoding="utf-8") == "kept\n"
    assert_whole_plain_checkout(m, "job1", head)
    assert git("status", "--porcelain", "--untracked-files=all", cwd=m.job("job1")) == ""


def test_a_rerun_that_cannot_reach_origin_keeps_borrowing_until_a_later_rerun_repairs_it(
    tmp_path: Path,
) -> None:
    m = Mirrored(tmp_path)
    m.checkout("job1")
    (m.job("job1") / "mine").write_text("local\n", encoding="utf-8")
    git("add", "mine", cwd=m.job("job1"))
    git("commit", "-q", "-m", "mine", cwd=m.job("job1"))
    local = git("rev-parse", "HEAD", cwd=m.job("job1"))
    m.damage("origin/main:README", "garbage")
    away = tmp_path / "origin-away"
    m.origin.rename(away)

    proc = m.start("job1")
    out, err = proc.communicate(timeout=60)

    assert proc.returncode == 3, out
    assert f"orch-checkout: cannot read {local} without the mirror" in err
    assert m.alternates("job1") == f"{m.mirror}/objects\n"
    away.rename(m.origin)

    assert m.checkout("job1") == f"orch-checkout: ok {local} reused"

    assert_whole_plain_checkout(m, "job1", local)
    assert (m.job("job1") / "README").read_text(encoding="utf-8") == "one\n"
    assert not (m.job("job1") / ".git" / "orch-alternates").exists()
    assert not (m.job("job1") / ".git" / "orch-refetch").exists()


def test_a_rerun_refetches_its_head_when_only_a_pull_ref_still_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_auto_maintenance: None,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "gc.autoPackLimit")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "1")
    m = Mirrored(tmp_path)
    git("checkout", "-q", "-b", "feature", cwd=m.origin)
    feature = m.commit("feature-file", "feature\n")
    git("update-ref", "refs/pull/1/head", feature, cwd=m.origin)
    git("checkout", "-q", "main", cwd=m.origin)
    assert m.checkout("job1", head=feature) == f"orch-checkout: ok {feature} new mirror"
    git("branch", "-D", "feature", cwd=m.origin)
    m.checkout("job2")
    assert "refs/remotes/origin/feature" not in git("for-each-ref", cwd=m.mirror)
    m.damage(f"{feature}:feature-file", "garbage")

    assert m.checkout("job1", head=feature) == f"orch-checkout: ok {feature} reused"

    assert_whole_plain_checkout(m, "job1", feature)
    assert (m.job("job1") / "feature-file").read_text(encoding="utf-8") == "feature\n"


def _visited_feature_then_mirror_lost_it(m: Mirrored, visit: tuple[str, ...]) -> tuple[str, str]:
    main = git("rev-parse", "main", cwd=m.origin)
    git("checkout", "-q", "-b", "feature", cwd=m.origin)
    feature = m.commit("feature-file", "feature\n")
    git("update-ref", "refs/pull/1/head", feature, cwd=m.origin)
    git("checkout", "-q", "main", cwd=m.origin)
    assert m.checkout("job1", head=main) == f"orch-checkout: ok {main} new mirror"
    git(*visit, cwd=m.job("job1"))
    git("checkout", "-q", "--detach", main, cwd=m.job("job1"))
    git("branch", "-D", "feature", cwd=m.origin)
    m.checkout("job2")
    m.damage("origin/main:README", "garbage")
    return main, feature


@pytest.mark.parametrize("eager_maintenance", [False, True])
def test_a_rerun_refetches_what_its_reflog_still_needs_before_it_stops_borrowing(
    tmp_path: Path, eager_maintenance: bool, git_auto_maintenance: None,
) -> None:
    m = Mirrored(tmp_path)
    main, feature = _visited_feature_then_mirror_lost_it(m, ("checkout", "-q", "--detach", "origin/feature"))
    if eager_maintenance:
        git("config", "gc.autoPackLimit", "1", cwd=m.job("job1"))
        git("config", "gc.autoDetach", "false", cwd=m.job("job1"))
        git("config", "gc.reflogExpire", "all", cwd=m.job("job1"))
        git("config", "maintenance.strategy", "gc", cwd=m.job("job1"))

    assert m.checkout("job1", head=main) == f"orch-checkout: ok {main} reused"

    assert_whole_plain_checkout(m, "job1", main)
    git("checkout", "-q", "-", cwd=m.job("job1"))
    assert git("rev-parse", "HEAD", cwd=m.job("job1")) == feature


def test_a_rerun_refetches_its_local_branches_before_it_stops_borrowing(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    main, feature = _visited_feature_then_mirror_lost_it(
        m, ("checkout", "-q", "-b", "saved-feature", "origin/feature"),
    )

    assert m.checkout("job1", head=main) == f"orch-checkout: ok {main} reused"

    assert_whole_plain_checkout(m, "job1", main)
    assert git("rev-parse", "saved-feature", cwd=m.job("job1")) == feature
    assert git("show", "saved-feature:feature-file", cwd=m.job("job1")) == "feature"


def test_a_partial_git_left_borrowing_an_unreadable_mirror_stops_borrowing(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    head = git("rev-parse", "main", cwd=m.origin)
    m.checkout("job1")
    m.damage("origin/main:README", "missing")
    m.job("partial").mkdir(parents=True)
    git("init", "-q", cwd=m.job("partial"))
    (m.job("partial") / ".git" / "objects" / "info" / "alternates").write_text(
        f"{m.mirror}/objects\n", encoding="utf-8"
    )
    git("fetch", "-q", f"file://{m.origin}", "main:refs/remotes/origin/main", cwd=m.job("partial"))
    (m.job("partial") / ".git" / "marker").write_text("kept\n", encoding="utf-8")

    assert m.checkout("partial") == f"orch-checkout: ok {head} new clone"

    assert (m.job("partial") / ".git" / "marker").read_text(encoding="utf-8") == "kept\n"
    assert_whole_plain_checkout(m, "partial", head)
    assert (m.job("partial") / "README").read_text(encoding="utf-8") == "one\n"


def test_an_existing_clone_at_the_mirror_path_is_borrowed_and_kept_from_gc(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    m.mirror.parent.mkdir(parents=True)
    git("init", "--bare", "-q", str(m.mirror))
    git("remote", "add", "origin", "file:///elsewhere", cwd=m.mirror)
    head = git("rev-parse", "main", cwd=m.origin)

    assert m.checkout("job1") == f"orch-checkout: ok {head} new mirror"

    assert git("remote", "get-url", "origin", cwd=m.mirror) == f"file://{m.origin}"
    assert git("config", "gc.auto", cwd=m.mirror) == "0"
    assert git("config", "gc.pruneExpire", cwd=m.mirror) == "never"
    assert m.own_objects("job1")["count"] == "0"


def test_a_file_in_the_way_is_kept_and_fails_the_checkout_as_the_plain_clone_does(
    tmp_path: Path,
) -> None:
    m = Mirrored(tmp_path)
    m.job("job1").mkdir(parents=True)
    (m.job("job1") / "README").write_text("mine\n", encoding="utf-8")

    proc = m.start("job1")
    out, err = proc.communicate(timeout=60)

    assert proc.returncode == 3, out
    assert "orch-checkout: git checkout failed" in err
    assert (m.job("job1") / "README").read_text(encoding="utf-8") == "mine\n"


def test_a_reruns_existing_git_is_never_wiped(tmp_path: Path) -> None:
    m = Mirrored(tmp_path)
    head = git("rev-parse", "main", cwd=m.origin)
    m.job("partial").mkdir(parents=True)
    git("init", "-q", cwd=m.job("partial"))
    (m.job("partial") / ".git" / "marker").write_text("kept\n", encoding="utf-8")

    assert m.checkout("partial") == f"orch-checkout: ok {head} new clone"
    assert (m.job("partial") / ".git" / "marker").read_text(encoding="utf-8") == "kept\n"
    assert m.alternates("partial") is None

    assert m.checkout("job1") == f"orch-checkout: ok {head} new mirror"
    (m.job("job1") / ".git" / "marker").write_text("kept\n", encoding="utf-8")
    assert m.checkout("job1") == f"orch-checkout: ok {head} reused"
    assert (m.job("job1") / ".git" / "marker").read_text(encoding="utf-8") == "kept\n"
    assert m.alternates("job1") == f"{m.mirror}/objects\n"


def test_the_mirror_path_is_only_a_plain_owner_and_name() -> None:
    target = remote.RemoteTarget("pc", "a", "codex-bot", "/home/codex-bot/w/", "job1")
    assert remote.mirror_dir(target, "owner/repo") == "/home/codex-bot/w/clones/owner/repo.git"
    for bad in (None, "", "repo", "o/r/x", "../r", "o/..", "o/.hidden", "-o/r", "o/r;rm"):
        assert remote.mirror_dir(target, bad) == ""
