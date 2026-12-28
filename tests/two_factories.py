"""Several real Factories against one stand-in GitHub and one stand-in Linear.

    with world(tmp_path) as team:
        alice, bob = team.factory("alice"), team.factory("bob")
        team.ticket("APP-1", assignee="alice", moved_by="alice")
        team.cycle(alice, bob)          # one `orch poll --once` in each, in turn
        alice.work()                    # do the job alice's poll queued, as a waiter's harness would
        assert team.touched("APP-1") == {"alice"}

`team.settle()` does all of that until nothing is left to do.

Each Factory has its own HOME, XDG and state directories, orch.yml, machines.yml, database,
GitHub login and Linear user, and runs the real `orch` commands in processes of its own
(tests/standin_orch.py). Only the two API addresses differ from production. People act
through `team.standin` directly, so `team.standin.writes` holds what the Factories and their
bots wrote and nothing else. Leaving `world` fails the test if a Factory asked for something the
stand-in does not model, or if a poll cycle did not end cleanly.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from lib.handoff import format_header
from lib.orch_yml import Intake
from lib.queue import job_from_row
from tests.conftest import reap_home, sandbox_env
from tests.handoff_store import fitting_body, fitting_fields
from tests.standin_servers import Account, Issue, LinearIssue, StandIn, Write, running

REPO = "team/app"
PROJECT = str(uuid.uuid5(uuid.NAMESPACE_DNS, "project-app"))
TESTS = Path(__file__).resolve().parent
COMMAND_SECONDS = 40
CLAIM_SECONDS = 6  # `orch wait` blocks for as long as it may not give a job out
BOTS = {"claude": "claude-bot", "codex": "codex-bot"}
# What an inherited environment could send elsewhere, or answer in the stand-in's place.
_LEAKS = ("GH_", "GITHUB_", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "LINEAR_", "FACTORY_", "ORCH_")

FACTORY_MD = """\
---
base_branch: main
tickets: {tracker}
builder:
  harness: claude
reviewer:
  harness: codex
review:
  rounds:
    low: 1
    high: 3
  verify: none
ship: handoff
skills: []
---

## Context
Run the suite with `make test`.
"""

TICKET = """\
## Goal
The app says hello.

## Acceptance criteria
- `make test` passes.

Risk: low
Plan first: no
Depends on: none
Touches: hello.txt
"""


def linear_user(person: str) -> str:
    """A Linear user id, which is a UUID."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, person))


class Factory:
    """One person's Factory: its files, its database and the process that runs its commands."""

    def __init__(self, team: World, instance: str, person: str, config: str):
        self.team, self.instance, self.person = team, instance, person
        self.home = team.root / instance
        self.home.mkdir()
        self.orch, self.machines, self.db = (
            self.home / name for name in ("orch.yml", "machines.yml", "state/orch.db"))
        self.db.parent.mkdir()
        self.orch.write_text(config, encoding="utf-8")
        self.machines.write_text(
            "devices:\n  - name: box\n    local: true\n    slot_max: 4\n"
            "    harnesses: {claude: claude-bot, codex: codex-bot}\n", encoding="utf-8",
        )
        self.account = Account(instance, person, linear_user(person))
        token, key = team.standin.add_account(self.account)
        inherited = {name: value for name, value in sandbox_env(self.home).items()
                     if not name.upper().startswith(_LEAKS)}
        self.environ = {
            **inherited,
            "PATH": f"{team.bin}{os.pathsep}{os.environ['PATH']}",
            "ORCH_STATE_DIR": str(self.home / ".local/state/factory"), "ORCH_DISK_ALERT_GIB": "1e9",
            "ORCH_GIT_URL_TEMPLATE": f"file://{team.standin.root}/{{repo}}.git",
            "ORCH_WORK_ROOT": str(self.home / "work"), "FACTORY_INSTALLATION_ID": f"installation-{instance}",
            "STANDIN_URL": team.standin.url, "STANDIN_GITHUB_TOKEN": token, "LINEAR_API_KEY": key,
        }
        self.output = ""  # of the last command
        self.poll_log = ""  # of every poll cycle
        self.failures: list[str] = []
        self._commands = 0
        self._ready = False
        self._process: subprocess.Popen[str] | None = None

    def start(self) -> None:
        self._process = subprocess.Popen(
            [sys.executable, str(TESTS / "standin_orch.py")], env=self.environ, cwd=self.home, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=(self.home / "launcher.log").open("w"),
        )

    def stop(self) -> None:
        if self._process is not None:
            self._process.kill()
            self._process.wait(10)
            for stream in (self._process.stdin, self._process.stdout):
                if stream is not None:
                    stream.close()
        reap_home(self.home)

    def _reply(self) -> dict[str, Any]:
        assert self._process is not None and self._process.stdout is not None
        ready, _, _ = select.select([self._process.stdout], [], [], COMMAND_SECONDS + 10)
        line = self._process.stdout.readline() if ready else ""
        if not line:
            log = (self.home / "launcher.log").read_text(encoding="utf-8")
            raise AssertionError(f"{self.instance}: no answer from its launcher\n{log}\n{self._last()}")
        return json.loads(line)

    def _last(self) -> str:
        out = self.home / f"command-{self._commands}.log"
        return out.read_text(encoding="utf-8") if out.exists() else ""

    def run(self, *argv: str, environ: Mapping[str, str] | None = None, seconds: float = COMMAND_SECONDS) -> int:
        """`orch <argv>` in a process of its own, killed after `seconds`; its output is in `self.output`."""
        assert self._process is not None and self._process.stdin is not None
        if not self._ready:
            assert self._reply() == {"ready": True}
            self._ready = True  # the launchers start side by side; this waits for one of them
            if not self.db.exists():
                self.ok("init-db", "--db", str(self.db), "--orch", str(self.orch))
        self._commands += 1
        out = self.home / f"command-{self._commands}.log"
        request = {"argv": list(argv), "out": str(out), "environ": dict(environ or {}), "seconds": seconds}
        self._process.stdin.write(json.dumps(request) + "\n")
        self._process.stdin.flush()
        code = self._reply()["code"]
        self.output = out.read_text(encoding="utf-8")
        return code

    def ok(self, *argv: str, environ: Mapping[str, str] | None = None) -> str:
        code = self.run(*argv, environ=environ)
        assert code == 0, f"{self.instance}: orch {' '.join(argv)} exited {code}\n{self.output}"
        return self.output

    def poll(self) -> None:
        """One whole poll cycle."""
        code = self.run("poll", "--once", "--db", str(self.db), "--orch", str(self.orch),
                        "--machines", str(self.machines))
        self.poll_log += self.output
        if code != 0:
            self.failures.append(f"{self.instance}: orch poll exited {code}\n{self.output}")

    def configure(self, **changes: Any) -> None:
        """Rewrite orch.yml, as its person would before the next poll."""
        self.orch.write_text(self.team.config(self.person, **changes), encoding="utf-8")

    def rows(self, query: str, *values: object) -> list[dict[str, Any]]:
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(query, values)]

    def jobs(self, ticket: str | None = None, *, state: str | None = None) -> list[dict[str, Any]]:
        """Its build, review and QA jobs; the orchestrator's wakes are not jobs a bot runs."""
        rows = self.rows("SELECT * FROM jobs WHERE recipient != 'grok' ORDER BY created_at, rowid")
        return [row for row in rows if ticket in (None, self.team.ticket_name(row["ticket_id"]))
                and state in (None, row["state"])]

    def told(self, ticket: str) -> list[str]:
        """What it raised with its own person about ticket: attention rows and orchestrator wakes."""
        flags = self.rows("SELECT ticket_id, reason || ' ' || coalesce(detail, '') AS text FROM needs_attention")
        wakes = self.rows("SELECT ticket_id, action || ' ' || coalesce(detail, '') AS text FROM jobs "
                          "WHERE recipient = 'grok'")
        return [row["text"] for row in (*flags, *wakes) if self.team.ticket_name(row["ticket_id"]) == ticket]

    # -- a bot's work -----------------------------------------------------------------

    def claim(self, harness: str = "claude") -> dict[str, Any]:
        """`orch wait <bot>`: the queued job, now running."""
        claimed = self.try_claim(harness)
        assert claimed is not None, f"{self.instance}: orch wait gave no job\n{self.output}"
        return claimed

    def try_claim(self, harness: str = "claude") -> dict[str, Any] | None:
        """As claim, but None when `orch wait` refuses, or still waits, with a job queued."""
        assert [job for job in self.jobs(state="queued") if job["recipient"] == harness], (
            f"{self.instance} has no queued {harness} job\n{self.poll_log}")
        code = self.run("wait", BOTS[harness], "--db", str(self.db), "--orch", str(self.orch),
                        "--machines", str(self.machines), seconds=CLAIM_SECONDS)
        return json.loads(self.output.splitlines()[-1]) if code == 0 else None

    def finish(self, claimed: Mapping[str, Any], **fields: str) -> None:
        """Do a claimed job as its bot: a build pushes a commit and gives the PR its title; then the
        handoff comment and `orch job done`."""
        (row,) = self.rows("SELECT * FROM jobs WHERE id = ?", claimed["id"])
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            job = job_from_row(connection.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone(),
                               connection)
        standin, repo = self.team.standin, str(row["repo"])
        ticket = self.team.ticket_name(row["ticket_id"])
        number = self.team.pull_of(ticket, by=self.person).number
        pull = standin.repos[repo.lower()].issues[number].pull
        assert pull is not None
        bot = str(claimed["bot"])
        fitting = fitting_fields(job, bot, pull.head_sha)
        if fitting["kind"] == "ready":
            standin.repos[repo.lower()].issues[number].title = (
                f"{ticket}: feat(app): say hello")
            fitting["head"] = standin.push(repo, pull.head, {"hello.txt": f"hello {row['id']}\n"}, "Say hello")
            standin.wrote(self.account, "bot", "push", f"#{number}", ticket, fitting["head"])
        fitting.update(fields)
        body = f"{format_header(fitting)}\n{fitting_body(fitting)}"
        if fitting["kind"] == "verdict":
            body += "\n- ac-1: met. Owner: review. `make test` passes.\n"
        if fitting["kind"] == "ready":
            body += "\n## Proof\n- ac-1 (review): `make test`\n  ```\n  1 passed\n  ```\n"
        comment = standin.comment(repo, number, body, by=self.person)
        standin.wrote(self.account, "bot", f"{fitting['kind']} comment", f"#{number}", ticket, body)
        self.ok("job", "done", bot, str(row["id"]), "--handoff", str(comment["id"]), "--db", str(self.db),
                "--orch", str(self.orch), environ={"ORCH_JOB_PROOF": str(claimed["proof"])})

    def work(self, harness: str = "claude") -> dict[str, Any]:
        claimed = self.claim(harness)
        self.finish(claimed)
        return claimed


class World:
    """The shared stand-ins and the Factories that use them."""

    def __init__(self, root: Path, standin: StandIn):
        self.root, self.standin = root, standin
        self.factories: list[Factory] = []
        self.bin = Path(tempfile.mkdtemp(prefix="standin-gh-", dir="/tmp"))  # basetemp may be noexec
        gh = self.bin / "gh"
        gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" -SE "{TESTS / "standin_gh.py"}" "$@"\n', encoding="utf-8")
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        self.tracker = "linear"

    def repo(self, tracker: str = "linear") -> None:
        self.tracker = tracker
        self.standin.add_repo(REPO, {"factory.md": FACTORY_MD.format(tracker=tracker), "hello.txt": "\n",
                                     "Makefile": "test:\n\ttrue\n"})

    def factory(
        self, person: str, *, instance: str | None = None, shared: bool = True,
        assignees: tuple[str, ...] | None = None, trusts: tuple[str, ...] = ("alice", "bob"),
        database: Path | None = None,
    ) -> Factory:
        """person's Factory, building tickets of `assignees` (their own by default), on a copy of
        `database` or a new one. `instance` names a second installation of the same person's."""
        found = Factory(self, instance or person, person,
                        self.config(person, shared=shared, assignees=assignees, trusts=trusts))
        self.factories.append(found)
        if database is not None:
            with contextlib.closing(sqlite3.connect(database)) as source, contextlib.closing(
                sqlite3.connect(found.db)
            ) as copy:
                source.backup(copy)
        found.start()
        return found

    def config(self, person: str, *, shared: bool = True, assignees: tuple[str, ...] | None = None,
               trusts: tuple[str, ...] = ("alice", "bob")) -> str:
        """orch.yml. Without `shared` it names no owner and lists no assignees on a GitHub repo."""
        assignees = assignees or (person,)
        trusted = "\n".join(f"  {name}: [grok-bot, claude-bot, codex-bot]" for name in trusts)
        text = f"poll_seconds: 60\ndriver: pull\ntrusted_logins:\n{trusted}\n"
        if shared:
            text += f"factory_owner: {person}\n"
        project = f"- repo: {REPO}\n  factory_ref: main\n" + ("  shared_repo: true\n" if shared else "")
        if self.tracker == "linear":
            users = "\n".join(f"  {linear_user(name)}: [grok-bot]" for name in trusts)
            text += f"linear:\n  api_key_env: LINEAR_API_KEY\ntrusted_linear_users:\n{users}\n"
            allowed = ", ".join(map(linear_user, assignees))
            project += (f"  linear_project_id: {PROJECT}\n  linear_ready_for_review: true\n  intake:\n"
                        f"    linear_state: In Progress\n    linear_assignees: {{{PROJECT}: [{allowed}]}}\n")
        else:
            project += "  intake:\n    label: factory:ready\n"
            if shared and "github_assignees" in Intake.__dataclass_fields__:
                project += f"    github_assignees: [{', '.join(assignees)}]\n"
        return text + "projects:\n" + textwrap.indent(project, "  ")

    # -- what people do ---------------------------------------------------------------

    def ticket(self, identifier: str, *, assignee: str, by: str | None = None, body: str = TICKET,
               state: str = "In Progress") -> LinearIssue:
        """A Linear ticket somebody moved to the state that Factories build from."""
        return self.standin.linear_issue(
            identifier, project=PROJECT, by=linear_user(by or assignee), assignee=linear_user(assignee),
            title=f"Say hello {identifier}", description=body, state=state,
        )

    def github_ticket(self, *, assignee: str, by: str | None = None) -> str:
        """A GitHub issue with the intake label; its name here is '#<number>'."""
        issue = self.standin.open_issue(REPO, by=by or assignee, title="Say hello", body=TICKET,
                                        labels=("factory:ready",), assignees=(assignee,))
        return f"#{issue.number}"

    # -- what happened ----------------------------------------------------------------

    def cycle(self, *factories: Factory, times: int = 1) -> None:
        for _ in range(times):
            for factory in factories or tuple(self.factories):
                factory.poll()

    def settle(self, *factories: Factory, times: int = 3) -> None:
        """Poll each Factory, then let its bots do every job it queued; three times take a ticket
        from its intake state to the handoff."""
        for _ in range(times):
            for factory in factories or tuple(self.factories):
                factory.poll()
                for job in factory.jobs(state="queued"):
                    factory.work(job["recipient"])

    def at_once(self, *factories: Factory) -> None:
        """One poll cycle of each, at the same time."""
        threads = [threading.Thread(target=factory.poll) for factory in factories]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def ticket_name(self, ticket_id: str) -> str:
        """The ticket a database's ticket_id names: a GitHub project uses the PR's number."""
        if not ticket_id.isdigit():
            return ticket_id
        issue = self.standin.repos[REPO].issues.get(int(ticket_id))
        named = self.standin.ticket_of_branch(issue.pull.head) if issue and issue.pull else None
        return named or f"#{ticket_id}"

    def pulls(self, ticket: str) -> list[Issue]:
        return [issue for issue in self.standin.repos[REPO].issues.values()
                if issue.pull and self.standin.ticket_of_branch(issue.pull.head) == ticket]

    def pull_of(self, ticket: str, *, by: str | None = None) -> Issue:
        found = [pull for pull in self.pulls(ticket) if pull.state == "open"]
        if len(found) > 1:
            found = [pull for pull in found if pull.author == by]
        assert len(found) == 1, f"{ticket} has open PRs {[(pull.number, pull.author) for pull in self.pulls(ticket)]}"
        return found[0]

    def wrote(self, ticket: str | None = None, *, by: Factory | None = None, since: int = 0) -> list[Write]:
        return [write for write in self.standin.writes[since:]
                if ticket in (None, write.ticket) and by in (None, *(f for f in self.factories
                                                                     if f.instance == write.instance))]

    def touched(self, ticket: str, *, since: int = 0) -> set[str]:
        """The instances that wrote to the ticket, its branch or its PR."""
        return {write.instance for write in self.wrote(ticket, since=since)}

    def report(self) -> str:
        """Every write, then each Factory's jobs: what a failed test needs to say who did what."""
        lines = [str(write) for write in self.standin.writes]
        lines += [f"NOT MODELLED {what}" for what in self.standin.unsupported]
        for factory in self.factories:
            for job in factory.jobs() if factory.db.exists() else ():
                lines.append(f"{factory.instance:<12} job    {job['action']:<28} "
                             f"{self.ticket_name(job['ticket_id']):<22} {job['state']}")
        return "\n".join(lines)


@contextlib.contextmanager
def world(root: Path, *, tracker: str = "linear") -> Iterator[World]:
    with running(root / "servers") as standin:
        team = World(root, standin)
        team.repo(tracker)
        try:
            yield team
        finally:
            print(team.report())
            for factory in team.factories:
                factory.stop()
            shutil.rmtree(team.bin, ignore_errors=True)
        assert not standin.unsupported, "the stand-in does not model:\n" + "\n".join(standin.unsupported)
        failures = [failure for factory in team.factories for failure in factory.failures]
        assert not failures, "\n".join(failures)
