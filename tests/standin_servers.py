"""One stand-in GitHub and one stand-in Linear that several real Factory processes
share (tests/two_factories.py).

Git facts come from real bare repositories, so refs, commits, compares and file lists
agree with each other and with a clone. Every request is made as the account its token
names, and every write is kept in `writes` with the installation that sent it. A
request the stand-in does not model is answered 500 and kept in `unsupported`: a
silent empty answer would hide the behaviour under test.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import itertools
import json
import os
import re
import subprocess
import threading
import time
import traceback
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from tests.standin_graphql import QueryError, Unsupported, connection, execute

API = "https://api.github.com"
WEB = "https://github.com"
STATES = (  # a Linear team's workflow: name, type, position
    ("Backlog", "backlog", 0.0),
    ("Todo", "unstarted", 1.0),
    ("In Progress", "started", 2.0),
    ("Ready for Review", "started", 3.0),
    ("In Review", "started", 4.0),
    ("Done", "completed", 5.0),
    ("Canceled", "canceled", 6.0),
)
_ISSUE_BRANCH = re.compile(r"factory/(?:[^/]+/)?issue-([0-9]+)")


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Account:
    """What a token stands for: one installation posting as one person."""

    instance: str
    login: str
    linear_user: str


@dataclass(frozen=True)
class Write:
    instance: str
    system: str  # github or linear, or bot for what a job's harness did
    action: str  # "POST issues/comments", "issueUpdate"
    subject: str  # "#12", "branch alice/app-1", "APP-1"
    ticket: str | None  # the ticket the subject belongs to: "APP-1" or "#1"
    detail: str

    def __str__(self) -> str:
        return f"{self.instance:<12} {self.system:<6} {self.action:<28} {self.subject:<22} {self.detail[:90]}"


@dataclass
class Issue:
    """A GitHub issue, or a PR when `pull` is set."""

    number: int
    title: str
    body: str
    author: str
    created: float
    updated: float
    labels: list[str] = field(default_factory=list)
    assignees: list[str] = field(default_factory=list)
    state: str = "open"
    state_reason: str | None = None
    closed: float | None = None
    comments: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    pull: Pull | None = None


@dataclass
class Pull:
    head: str
    base: str
    draft: bool
    head_sha: str
    base_sha: str
    merged: bool = False


@dataclass
class LinearIssue:
    id: str
    identifier: str
    title: str
    description: str
    project: str
    branch: str
    creator: str
    assignee: str | None
    state: str
    created: float
    updated: float
    history: list[dict[str, Any]] = field(default_factory=list)
    comments: list[dict[str, Any]] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)


def _stamp(at: float, *, millis: bool = False) -> str:
    when = datetime.fromtimestamp(at, timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%S") + (f".{when.microsecond // 1000:03d}Z" if millis else "Z")


def _user(login: str) -> dict[str, Any]:
    return {"login": login, "type": "User"}


class Repo:
    def __init__(self, name: str, root: Path, files: Mapping[str, str]):
        self.name = name
        self.path = root / f"{name}.git"
        self.issues: dict[int, Issue] = {}
        self.numbers = itertools.count(1)
        self.checks: dict[str, list[dict[str, Any]]] = {}
        self.heads: dict[str, str] = {}
        self._facts: dict[tuple[str, ...], str] = {}
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.path)], check=True)
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        self.commit("main", files, "Start")

    def git(self, *args: str, stdin: str | None = None, **env: str) -> str:
        done = subprocess.run(
            ["git", "--git-dir", str(self.path), *args], input=stdin, capture_output=True, text=True, timeout=30,
            env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", **env},
        )
        if done.returncode:
            raise HttpError(404, f"git {args[0]}: {done.stderr.strip()[:200]}")
        return done.stdout.strip()

    def fact(self, *args: str) -> str:
        """A git read of full shas only, whose answer cannot change."""
        if args not in self._facts:
            self._facts[args] = self.git(*args)
        return self._facts[args]

    def tip(self, branch: str) -> str | None:
        return self.heads.get(branch)

    def commit(self, branch: str, files: Mapping[str, str], message: str, start: str = "main") -> str:
        """Push one commit that writes files to branch, made from start when it is new."""
        parent = self.tip(branch) or self.tip(start)
        index = str(self.path / f"index-{time.monotonic_ns()}")
        if parent:
            self.git("read-tree", parent, GIT_INDEX_FILE=index)
        for path, text in files.items():
            blob = self.git("hash-object", "-w", "--stdin", stdin=text)
            self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", GIT_INDEX_FILE=index)
        tree = self.git("write-tree", GIT_INDEX_FILE=index)
        Path(index).unlink(missing_ok=True)
        sha = self.git("commit-tree", tree, *(("-p", parent) if parent else ()), "-m", message)
        self.move(branch, sha)
        return sha

    def move(self, branch: str, sha: str) -> None:
        self.git("update-ref", f"refs/heads/{branch}", sha)
        self.heads[branch] = sha
        for issue in self.issues.values():
            if issue.pull and issue.pull.head == branch and issue.state == "open":
                issue.pull.head_sha, issue.updated = sha, time.time()

    def pulls_on(self, branch: str) -> list[Issue]:
        return [issue for issue in self.issues.values() if issue.pull and issue.pull.head == branch]


class StandIn:
    """The two services' shared state and the HTTP server in front of it."""

    def __init__(self, root: Path):
        self.root = root
        self.lock = threading.RLock()
        self.accounts: dict[str, Account] = {}  # by GitHub token and by Linear key
        self.repos: dict[str, Repo] = {}
        self.linear: dict[str, LinearIssue] = {}  # by identifier
        self.writes: list[Write] = []
        self.unsupported: list[str] = []
        self.requests: list[tuple[str, str]] = []
        self._ids = itertools.count(1001)
        self._meeting: tuple[str, threading.Barrier] | None = None
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        server.daemon_threads = True
        self._server = server
        self.url = f"http://127.0.0.1:{server.server_port}"
        self._thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)

    # -- setup and people's own actions, which are not in `writes` ----------------

    def add_account(self, account: Account) -> tuple[str, str]:
        token, key = f"gho_{account.instance}", f"lin_api_{account.instance}"
        self.accounts[token] = self.accounts[key] = account
        return token, key

    def add_repo(self, name: str, files: Mapping[str, str]) -> Repo:
        self.repos[name.lower()] = Repo(name, self.root, files)
        return self.repos[name.lower()]

    def linear_issue(
        self, identifier: str, *, project: str, by: str, assignee: str | None, title: str, description: str,
        state: str = "Todo",
    ) -> LinearIssue:
        with self.lock:
            now = time.time()
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
            issue = LinearIssue(
                id=str(uuid.uuid5(uuid.NAMESPACE_DNS, identifier)), identifier=identifier, title=title, description=description,
                project=project, branch=f"{identifier.lower()}-{slug}", creator=by, assignee=assignee,
                state="Todo", created=now, updated=now,
            )
            self.linear[identifier] = issue
            if state != "Todo":
                self.move_linear(identifier, state, by=by)
            return issue

    def move_linear(self, identifier: str, state: str, *, by: str) -> None:
        with self.lock:
            issue = self.linear[identifier]
            issue.history.append({"createdAt": _stamp(time.time(), millis=True), "actor": {"id": by},
                                  "fromState": {"name": issue.state}, "toState": {"name": state}})
            issue.state, issue.updated = state, time.time()

    def assign_linear(self, identifier: str, user: str | None) -> None:
        with self.lock:
            self.linear[identifier].assignee = user
            self.linear[identifier].updated = time.time()

    def comment_linear(self, identifier: str, body: str, *, by: str) -> dict[str, Any]:
        with self.lock:
            issue, now, number = self.linear[identifier], time.time(), next(self._ids)
            comment = {"id": f"linear-comment-{number}", "body": body, "editedAt": None,
                       "createdAt": _stamp(now, millis=True), "updatedAt": _stamp(now, millis=True),
                       "url": f"https://linear.app/team/issue/{identifier}#comment-{number}", "user": {"id": by}}
            issue.comments.append(comment)
            issue.updated = now
            return comment

    def open_issue(
        self, repo: str, *, by: str, title: str, body: str, labels: tuple[str, ...] = (),
        assignees: tuple[str, ...] = (),
    ) -> Issue:
        with self.lock:
            home, now = self.repos[repo.lower()], time.time()
            issue = Issue(next(home.numbers), title, body, by, now, now, assignees=list(assignees))
            home.issues[issue.number] = issue
            self._label(issue, labels, by)
            return issue

    def open_pull(self, repo: str, *, by: str, branch: str, title: str, body: str, draft: bool = False,
                  base: str = "main") -> Issue:
        with self.lock:
            home = self.repos[repo.lower()]
            head, base_sha = home.tip(branch), home.tip(base)
            if head is None or base_sha is None:
                raise HttpError(422, "Validation Failed: head or base is not a branch")
            if any(pull.state == "open" for pull in home.pulls_on(branch)):
                raise HttpError(422, f"Validation Failed: A pull request already exists for {branch}.")
            if not self._between(home, base_sha, head):
                raise HttpError(422, f"Validation Failed: No commits between {base} and {branch}")
            issue = self.open_issue(repo, by=by, title=title, body=body)
            issue.pull = Pull(branch, base, draft, head, base_sha)
            return issue

    def push(self, repo: str, branch: str, files: Mapping[str, str], message: str, *, start: str = "main") -> str:
        """A push with a green `test` run on the new head."""
        with self.lock:
            home = self.repos[repo.lower()]
            sha = home.commit(branch, files, message, start)
            now, run, suite, job = time.time(), next(self._ids), next(self._ids), next(self._ids)
            home.checks[sha] = [{
                "id": job, "name": "test", "head_sha": sha, "status": "completed", "conclusion": "success",
                "started_at": _stamp(now), "completed_at": _stamp(now),
                "details_url": f"{WEB}/{home.name}/actions/runs/{run}/job/{job}",
                "check_suite": {"id": suite}, "app": {"id": 15368, "slug": "github-actions"},
                "output": {"title": None, "summary": None, "annotations_count": 0},
                "branch": branch, "run": run,
            }]
            return sha

    def comment(self, repo: str, number: int, body: str, *, by: str) -> dict[str, Any]:
        with self.lock:
            issue, now, comment_id = self._issue(self.repos[repo.lower()], number), time.time(), next(self._ids)
            comment = {
                "id": comment_id, "user": _user(by), "body": body, "created_at": _stamp(now),
                "updated_at": _stamp(now), "author_association": "MEMBER",
                "html_url": f"{WEB}/{repo}/issues/{number}#issuecomment-{comment_id}",
                "issue_url": f"{API}/repos/{repo}/issues/{number}",
            }
            issue.comments.append(comment)
            issue.updated = now
            return comment

    def meet(self, request: str, seconds: float = 8.0) -> None:
        """Hold the first request that matches until a second one does too, or for `seconds`: two
        Factories have then both read the state from before either one's write."""
        self._meeting = (request, threading.Barrier(2, timeout=seconds))

    # -- the write log ------------------------------------------------------------

    def wrote(self, account: Account, system: str, action: str, subject: str, ticket: str | None, detail: str) -> None:
        self.writes.append(
            Write(account.instance, system, action, subject, ticket, " ".join(detail.split()))
        )

    def ticket_of_branch(self, branch: str) -> str | None:
        for issue in self.linear.values():
            if issue.branch == branch:
                return issue.identifier
        match = _ISSUE_BRANCH.fullmatch(branch)
        return f"#{match.group(1)}" if match else None

    def _ticket_of(self, issue: Issue) -> str | None:
        return self.ticket_of_branch(issue.pull.head) if issue.pull else f"#{issue.number}"

    # -- HTTP ---------------------------------------------------------------------

    def answer(
        self, method: str, target: str, token: str, body: bytes
    ) -> tuple[int, Any, dict[str, str]]:
        parts = urlsplit(target)
        path, query = parts.path.strip("/"), dict(parse_qsl(parts.query))
        payload = json.loads(body) if body else {}
        if self._meeting is not None and re.fullmatch(self._meeting[0], f"{method} {path}"):
            with contextlib.suppress(threading.BrokenBarrierError):
                self._meeting[1].wait()
        with self.lock:
            if path == "standin/unsupported":
                self.unsupported.append(payload["what"])
                return 200, {}, {}
            account = self.accounts.get(token)
            if account is None:
                return 401, {"message": "Bad credentials"}, {}
            self.requests.append((account.instance, f"{method} {path}"))
            try:
                if path == "linear/graphql":
                    return 200, self._linear_graphql(account, payload), {}
                if path == "graphql":
                    return 200, self._github_graphql(account, payload), {}
                value = self._rest(account, method, path, query, payload)
                return self._paged(path, query, value)
            except HttpError as error:
                return error.status, {"message": str(error)}, {}
            except Unsupported as error:
                self.unsupported.append(f"{method} {path}: {error}")
            except Exception:
                self.unsupported.append(f"{method} {path}: {traceback.format_exc()}")
            return 500, {"message": self.unsupported[-1]}, {}

    def _paged(self, path: str, query: dict[str, str], value: Any) -> tuple[int, Any, dict[str, str]]:
        """GitHub's `per_page` and `page`, for a list or an object holding one."""
        key = next((k for k in ("check_runs", "statuses", "workflow_runs", "jobs", "items")
                    if isinstance(value, dict) and k in value), None)
        rows = value if isinstance(value, list) else value[key] if key else None
        if rows is None:
            return 200 if value is not None else 204, value, {}
        size, page = int(query.get("per_page", 30)), int(query.get("page", 1))
        shown = rows[(page - 1) * size:page * size]
        headers = {}
        if page * size < len(rows):
            following = "&".join(f"{k}={v}" for k, v in {**query, "page": str(page + 1)}.items())
            headers["Link"] = f'<{API}/{path}?{following}>; rel="next"'
        return 200, shown if key is None else {**value, key: shown}, headers

    # -- GitHub REST --------------------------------------------------------------

    def _rest(self, account: Account, method: str, path: str, query: dict[str, str], data: dict[str, Any]) -> Any:
        if (method, path) == ("GET", "user"):
            return _user(account.login)
        if (method, path) == ("GET", "rate_limit"):
            return {"resources": {"core": {"limit": 5000, "remaining": 4900, "used": 100,
                                           "reset": int(time.time()) + 3600}}}
        if (method, path) == ("GET", "search/issues"):
            return self._search(query["q"])
        match = re.fullmatch(r"repos/([^/]+/[^/]+)/(.+)", path)
        repo = self.repos.get(match.group(1).lower()) if match else None
        if match is None or repo is None:
            raise HttpError(404, "Not Found")
        for (verb, pattern), handle in _ROUTES.items():
            if verb == method and (found := re.fullmatch(pattern, match.group(2))):
                return handle(self, account, repo, query, data, *map(unquote, found.groups()))
        raise Unsupported("no such route")

    def _search(self, text: str) -> dict[str, Any]:
        match = re.fullmatch(r'repo:(\S+) is:issue in:body "([^"]+)"', text)
        if match is None:
            raise Unsupported(f"search {text!r}")
        repo = self.repos[match.group(1).lower()]
        items = [self._issue_json(repo, issue) for issue in repo.issues.values()
                 if issue.pull is None and match.group(2) in issue.body]
        return {"total_count": len(items), "incomplete_results": False, "items": items}

    def _issue(self, repo: Repo, number: int | str, *, pull: bool = False) -> Issue:
        issue = repo.issues.get(int(number))
        if issue is None or (pull and issue.pull is None):
            raise HttpError(404, "Not Found")
        return issue

    def _issue_json(self, repo: Repo, issue: Issue) -> dict[str, Any]:
        kind = "pull" if issue.pull else "issues"
        shown = {
            "number": issue.number, "title": issue.title, "body": issue.body or None, "state": issue.state,
            "state_reason": issue.state_reason, "user": _user(issue.author), "author_association": "MEMBER",
            "labels": [{"name": name} for name in issue.labels], "comments": len(issue.comments),
            "assignees": [_user(login) for login in issue.assignees],
            "assignee": _user(issue.assignees[0]) if issue.assignees else None,
            "created_at": _stamp(issue.created), "updated_at": _stamp(issue.updated),
            "closed_at": _stamp(issue.closed) if issue.closed else None,
            "html_url": f"{WEB}/{repo.name}/{kind}/{issue.number}", "repository_url": f"{API}/repos/{repo.name}",
        }
        if issue.pull:
            shown["pull_request"] = {"url": f"{API}/repos/{repo.name}/pulls/{issue.number}"}
        return shown

    def _pull_json(self, repo: Repo, issue: Issue) -> dict[str, Any]:
        assert issue.pull is not None
        pull = issue.pull
        files = self._files(repo, issue)
        shown = self._issue_json(repo, issue)
        del shown["pull_request"]
        home = {"full_name": repo.name}
        return shown | {
            "node_id": f"PR_{repo.name}/{issue.number}".replace("-", "_"), "draft": pull.draft,
            "merged": pull.merged, "merged_at": None,
            "head": {"ref": pull.head, "sha": pull.head_sha, "repo": home,
                     "label": f"{repo.name.partition('/')[0]}:{pull.head}"},
            "base": {"ref": pull.base, "sha": pull.base_sha, "repo": home},
            "mergeable": True, "mergeable_state": "draft" if pull.draft else "clean",
            "additions": sum(row["additions"] for row in files),
            "deletions": sum(row["deletions"] for row in files), "changed_files": len(files),
            "commits": len(self._between(repo, pull.base_sha, pull.head_sha)),
        }

    @staticmethod
    def _between(repo: Repo, base: str, head: str) -> list[str]:
        return repo.fact("rev-list", "--reverse", f"{base}..{head}").split()

    @staticmethod
    def _files(repo: Repo, issue: Issue) -> list[dict[str, Any]]:
        assert issue.pull is not None
        rows = repo.fact("diff", "--numstat", "--no-renames", f"{issue.pull.base_sha}...{issue.pull.head_sha}")
        found = []
        for row in rows.splitlines():
            added, deleted, name = row.split("\t")
            found.append({"filename": name, "status": "modified", "additions": int(added),
                          "deletions": int(deleted), "sha": hashlib.sha1(name.encode()).hexdigest()})
        return found

    def _event(self, issue: Issue, kind: str, actor: str, **more: Any) -> None:
        now = time.time()
        issue.updated = now
        issue.events.append({"id": next(self._ids), "event": kind, "actor": _user(actor),
                             "created_at": _stamp(now), **more})

    def _label(self, issue: Issue, names: Any, actor: str) -> None:
        for name in names:
            if name not in issue.labels:
                issue.labels.append(name)
                self._event(issue, "labeled", actor, label={"name": name})

    def _get_issues(self, _account: Account, repo: Repo, query: dict[str, str], _data: Any) -> Any:
        known = {"state", "labels", "since", "per_page", "page", "sort", "direction"}
        if set(query) - known:
            raise Unsupported(f"issue list filter {sorted(set(query) - known)}")
        wanted = set(filter(None, query.get("labels", "").split(",")))
        state, since = query.get("state", "open"), query.get("since", "")
        return [
            self._issue_json(repo, issue) for issue in sorted(repo.issues.values(), key=lambda i: -i.number)
            if state in ("all", issue.state) and wanted <= set(issue.labels) and _stamp(issue.updated) >= since
        ]

    def _post_issue(self, account: Account, repo: Repo, _query: Any, data: dict[str, Any]) -> Any:
        issue = self.open_issue(repo.name, by=account.login, title=data["title"], body=data.get("body", ""),
                                labels=tuple(data.get("labels", ())), assignees=tuple(data.get("assignees", ())))
        self.wrote(account, "github", "POST issues", f"#{issue.number}", f"#{issue.number}", issue.title)
        return self._issue_json(repo, issue)

    def _get_issue(self, _account: Account, repo: Repo, _query: Any, _data: Any, number: str) -> Any:
        return self._issue_json(repo, self._issue(repo, number))

    def _patch_issue(self, account: Account, repo: Repo, _query: Any, data: dict[str, Any], number: str) -> Any:
        issue = self._issue(repo, number)
        self._edit(account, repo, issue, data, {"state", "state_reason", "body", "title"}, "PATCH issues")
        return self._issue_json(repo, issue)

    def _patch_pull(self, account: Account, repo: Repo, _query: Any, data: dict[str, Any], number: str) -> Any:
        issue = self._issue(repo, number, pull=True)
        assert issue.pull is not None
        if "base" in data:
            issue.pull.base = data["base"]
            issue.pull.base_sha = repo.tip(data["base"]) or ""
            self._event(issue, "base_ref_changed", account.login)
        self._edit(account, repo, issue, data, {"state", "body", "title", "base"}, "PATCH pulls")
        return self._pull_json(repo, issue)

    def _edit(
        self, account: Account, _repo: Repo, issue: Issue, data: dict[str, Any], known: set[str], action: str
    ) -> None:
        if not data or set(data) - known:
            raise Unsupported(f"{action} with {sorted(data)}")
        issue.title, issue.body = data.get("title", issue.title), data.get("body", issue.body)
        issue.state_reason = data.get("state_reason", issue.state_reason)
        if data.get("state", issue.state) != issue.state:
            issue.state = data["state"]
            issue.closed = time.time() if issue.state == "closed" else None
            self._event(issue, "closed" if issue.state == "closed" else "reopened", account.login)
        issue.updated = time.time()
        shown = ", ".join(f"{key}={value}" for key, value in data.items())
        self.wrote(account, "github", action, f"#{issue.number}", self._ticket_of(issue), shown)

    def _get_labels(self, _account: Account, repo: Repo, _query: Any, _data: Any, number: str) -> Any:
        return [{"name": name} for name in self._issue(repo, number).labels]

    def _post_labels(self, account: Account, repo: Repo, _query: Any, data: dict[str, Any], number: str) -> Any:
        issue = self._issue(repo, number)
        self._label(issue, data["labels"], account.login)
        self.wrote(account, "github", "POST labels", f"#{number}", self._ticket_of(issue), ", ".join(data["labels"]))
        return [{"name": name} for name in issue.labels]

    def _delete_label(self, account: Account, repo: Repo, _query: Any, _data: Any, number: str, name: str) -> Any:
        issue = self._issue(repo, number)
        if name not in issue.labels:
            raise HttpError(404, "Label does not exist")
        issue.labels.remove(name)
        self._event(issue, "unlabeled", account.login, label={"name": name})
        self.wrote(account, "github", "DELETE labels", f"#{number}", self._ticket_of(issue), name)
        return [{"name": left} for left in issue.labels]

    def _get_comments(self, _account: Account, repo: Repo, _query: Any, _data: Any, number: str) -> Any:
        return self._issue(repo, number).comments

    def _post_comment(self, account: Account, repo: Repo, _query: Any, data: dict[str, Any], number: str) -> Any:
        issue = self._issue(repo, number)
        comment = self.comment(repo.name, int(number), data["body"], by=account.login)
        self.wrote(account, "github", "POST comments", f"#{number}", self._ticket_of(issue), data["body"])
        return comment

    def _find_comment(self, _account: Account, repo: Repo, _query: Any, _data: Any, comment_id: str) -> Any:
        for issue in repo.issues.values():
            for comment in issue.comments:
                if comment["id"] == int(comment_id):
                    return comment
        raise HttpError(404, "Not Found")

    def _get_events(self, _account: Account, repo: Repo, _query: Any, _data: Any, number: str) -> Any:
        return self._issue(repo, number).events

    def _get_timeline(self, _account: Account, repo: Repo, _query: Any, _data: Any, number: str) -> Any:
        return self._issue(repo, number).events

    def _get_pulls(self, _account: Account, repo: Repo, query: dict[str, str], _data: Any) -> Any:
        if set(query) - {"state", "head", "per_page", "page"}:
            raise Unsupported(f"pull list filter {sorted(query)}")
        state = query.get("state", "open")
        head = query.get("head", "").partition(":")[2]
        return [
            self._pull_json(repo, issue) for issue in sorted(repo.issues.values(), key=lambda i: -i.number)
            if issue.pull and state in ("all", issue.state) and head in ("", issue.pull.head)
        ]

    def _post_pull(self, account: Account, repo: Repo, _query: Any, data: dict[str, Any]) -> Any:
        issue = self.open_pull(repo.name, by=account.login, branch=data["head"], base=data["base"],
                               title=data["title"], body=data.get("body", ""), draft=data.get("draft", False))
        self.wrote(account, "github", "POST pulls", f"#{issue.number}", self._ticket_of(issue),
                   f"{data['head']}: {data['title']}")
        return self._pull_json(repo, issue)

    def _get_pull(self, _account: Account, repo: Repo, _query: Any, _data: Any, number: str) -> Any:
        return self._pull_json(repo, self._issue(repo, number, pull=True))

    def _get_files(self, _account: Account, repo: Repo, _query: Any, _data: Any, number: str) -> Any:
        return self._files(repo, self._issue(repo, number, pull=True))

    def _get_reviews(self, _account: Account, repo: Repo, _query: Any, _data: Any, number: str) -> Any:
        self._issue(repo, number, pull=True)
        return []

    def _get_ref(self, _account: Account, repo: Repo, _query: Any, _data: Any, branch: str) -> Any:
        sha = repo.tip(branch)
        if sha is None:
            raise HttpError(404, "Not Found")
        return {"ref": f"refs/heads/{branch}", "object": {"type": "commit", "sha": sha}}

    def _post_ref(self, account: Account, repo: Repo, _query: Any, data: dict[str, Any]) -> Any:
        branch = data["ref"].removeprefix("refs/heads/")
        if repo.tip(branch) is not None:
            raise HttpError(422, "Reference already exists")
        repo.move(branch, data["sha"])
        self.wrote(account, "github", "POST git/refs", f"branch {branch}", self.ticket_of_branch(branch), data["sha"])
        return self._get_ref(account, repo, {}, {}, branch)

    def _get_git_commit(self, _account: Account, repo: Repo, _query: Any, _data: Any, sha: str) -> Any:
        return {"sha": sha, "tree": {"sha": repo.fact("rev-parse", f"{sha}^{{tree}}")}}

    def _post_git_commit(self, account: Account, repo: Repo, _query: Any, data: dict[str, Any]) -> Any:
        parents = [part for parent in data["parents"] for part in ("-p", parent)]
        sha = repo.git("commit-tree", data["tree"], *parents, "-m", data["message"], GIT_AUTHOR_NAME=account.login)
        # Nobody sees a commit no ref points to, so it is a write on no ticket.
        self.wrote(account, "github", "POST git/commits", f"commit {sha[:7]}", None, data["message"])
        return {"sha": sha}

    def _resolve(self, repo: Repo, ref: str) -> str:
        if re.fullmatch(r"[0-9a-f]{40}", ref):
            return ref
        sha = repo.tip(ref)
        if sha is None:
            raise HttpError(404, "Not Found")
        return sha

    def _commit_json(self, repo: Repo, sha: str) -> dict[str, Any]:
        date, message = repo.fact("show", "-s", "--format=%cI%n%B", sha).split("\n", 1)
        who = {"name": "t", "date": _stamp(datetime.fromisoformat(date).timestamp())}
        return {"sha": sha, "commit": {"message": message, "author": who, "committer": who}}

    def _get_commit(self, _account: Account, repo: Repo, _query: Any, _data: Any, ref: str) -> Any:
        return self._commit_json(repo, self._resolve(repo, ref))

    def _get_commits(self, _account: Account, repo: Repo, query: dict[str, str], _data: Any) -> Any:
        if set(query) - {"sha", "path", "per_page", "page"}:
            raise Unsupported(f"commit list filter {sorted(query)}")
        path = ("--", query["path"]) if query.get("path") else ()
        shas = repo.fact("rev-list", self._resolve(repo, query.get("sha", "main")), *path).split()
        return [self._commit_json(repo, sha) for sha in shas]

    def _get_compare(self, _account: Account, repo: Repo, _query: Any, _data: Any, base: str, head: str) -> Any:
        left, right = self._resolve(repo, base), self._resolve(repo, head)
        ahead, behind = self._between(repo, left, right), self._between(repo, right, left)
        status = "diverged" if ahead and behind else "ahead" if ahead else "behind" if behind else "identical"
        return {"status": status, "ahead_by": len(ahead), "behind_by": len(behind), "total_commits": len(ahead),
                "base_commit": {"sha": left}, "merge_base_commit": {"sha": repo.fact("merge-base", left, right)},
                "commits": [self._commit_json(repo, sha) for sha in ahead]}

    def _get_contents(self, _account: Account, repo: Repo, query: dict[str, str], _data: Any, path: str) -> Any:
        sha = self._resolve(repo, query.get("ref", "main"))
        listed = repo.fact("ls-tree", sha, path)
        if not listed:
            raise HttpError(404, "Not Found")
        if listed.split()[1] == "tree":
            rows = repo.fact("ls-tree", f"{sha}:{path}").splitlines()
            return [{"type": "dir" if row.split()[1] == "tree" else "file", "name": row.split("\t")[1]} for row in rows]
        blob = listed.split()[2]
        text = (repo.fact("cat-file", "blob", blob) + "\n").encode()
        return {"type": "file", "name": path.rsplit("/", 1)[-1], "path": path, "sha": blob, "encoding": "base64",
                "size": len(text), "content": base64.encodebytes(text).decode()}

    def _get_tree(self, _account: Account, repo: Repo, _query: Any, _data: Any, tree: str) -> Any:
        rows = [row.split("\t") for row in repo.fact("ls-tree", "-r", "-t", tree).splitlines()]
        return {"sha": tree, "truncated": False,
                "tree": [{"type": facts.split()[1], "path": path} for facts, path in rows]}

    def _get_check_runs(self, _account: Account, repo: Repo, _query: Any, _data: Any, ref: str) -> Any:
        runs = repo.checks.get(self._resolve(repo, ref), [])
        return {"total_count": len(runs), "check_runs": runs}

    def _get_status(self, _account: Account, repo: Repo, _query: Any, _data: Any, ref: str) -> Any:
        return {"sha": self._resolve(repo, ref), "state": "pending", "total_count": 0, "statuses": []}

    def _run_json(self, repo: Repo, check: dict[str, Any]) -> dict[str, Any]:
        return {"id": check["run"], "check_suite_id": check["check_suite"]["id"], "event": "pull_request",
                "head_sha": check["head_sha"], "head_branch": check["branch"], "run_number": check["run"],
                "run_attempt": 1, "path": ".github/workflows/test.yml", "workflow_id": 7, "name": "test",
                "status": "completed", "conclusion": check["conclusion"], "created_at": check["started_at"],
                "head_repository": {"full_name": repo.name}, "pull_requests": []}

    def _get_runs(self, _account: Account, repo: Repo, query: dict[str, str], _data: Any) -> Any:
        if set(query) - {"head_sha", "branch", "event", "status", "per_page", "page"}:
            raise Unsupported(f"workflow run filter {sorted(query)}")
        runs = [self._run_json(repo, check) for checks in repo.checks.values() for check in checks]
        runs = [run for run in runs if query.get("head_sha") in (None, run["head_sha"])
                and query.get("branch") in (None, run["head_branch"]) and query.get("event") in (None, run["event"])]
        return {"total_count": len(runs), "workflow_runs": runs}

    def _get_run(self, _account: Account, repo: Repo, _query: Any, _data: Any, run_id: str) -> Any:
        for checks in repo.checks.values():
            for check in checks:
                if check["run"] == int(run_id):
                    return self._run_json(repo, check)
        raise HttpError(404, "Not Found")

    def _get_jobs(self, _account: Account, repo: Repo, _query: Any, _data: Any, run_id: str) -> Any:
        jobs = [{**check, "run_id": check["run"], "workflow_name": "test", "labels": ["ubuntu-latest"],
                 "created_at": check["started_at"], "html_url": check["details_url"], "steps": [],
                 "run_attempt": 1, "runner_name": None}
                for checks in repo.checks.values() for check in checks if check["run"] == int(run_id)]
        return {"total_count": len(jobs), "jobs": jobs}

    # -- GitHub GraphQL -----------------------------------------------------------

    def _github_graphql(self, account: Account, payload: dict[str, Any]) -> Any:
        def repository(owner: str, name: str) -> dict[str, Any]:
            repo = self.repos.get(f"{owner}/{name}".lower())
            if repo is None:
                raise QueryError(f"Could not resolve to a Repository with the name '{owner}/{name}'.")
            return self._repository(repo)

        def mark_ready(input: dict[str, Any]) -> dict[str, Any]:
            for repo in self.repos.values():
                for issue in repo.issues.values():
                    if issue.pull and self._pull_json(repo, issue)["node_id"] == input["pullRequestId"]:
                        issue.pull.draft = False
                        self._event(issue, "ready_for_review", account.login)
                        self.wrote(account, "github", "markPullRequestReady", f"#{issue.number}",
                                   self._ticket_of(issue), "")
                        return {"pullRequest": self._pull_node(repo, issue)}
            raise QueryError("Could not resolve to a node")

        return execute(
            payload["query"], payload.get("variables") or {},
            {"__typename": "Query", "repository": repository, "viewer": {"login": account.login}},
            {"__typename": "Mutation", "markPullRequestReadyForReview": mark_ready},
        )

    def _repository(self, repo: Repo) -> dict[str, Any]:
        def numbered(kind: str) -> Callable[..., dict[str, Any]]:
            def find(number: int) -> dict[str, Any]:
                issue = repo.issues.get(number)
                if issue is None or (kind != "any" and (kind == "pull") != (issue.pull is not None)):
                    raise QueryError(f"Could not resolve to a node with the number of {number}.")
                return self._pull_node(repo, issue) if issue.pull else self._issue_node(repo, issue)

            return find

        def pulls(states: Any = None, headRefName: str | None = None, **page: Any) -> dict[str, Any]:
            wanted = {states} if isinstance(states, str) else set(states or ("OPEN", "CLOSED", "MERGED"))
            found = [node for issue in repo.issues.values() if issue.pull
                     and (node := self._pull_node(repo, issue))["state"] in wanted
                     and headRefName in (None, node["headRefName"])]
            return connection(found)(**page)

        return {"__typename": "Repository", "nameWithOwner": repo.name, "pullRequest": numbered("pull"),
                "issue": numbered("issue"), "issueOrPullRequest": numbered("any"), "pullRequests": pulls}

    def _issue_node(self, repo: Repo, issue: Issue) -> dict[str, Any]:
        return {
            "__typename": "Issue", "number": issue.number, "title": issue.title, "body": issue.body,
            "state": issue.state.upper(), "stateReason": (issue.state_reason or "").upper() or None,
            "url": f"{WEB}/{repo.name}/issues/{issue.number}", "author": {"login": issue.author},
            "updatedAt": _stamp(issue.updated),
            "labels": connection([{"name": name} for name in issue.labels]),
            "assignees": connection([{"login": login} for login in issue.assignees]),
            "closedByPullRequestsReferences":
                lambda includeClosedPrs=False, **page: connection([])(**page),
        }

    def _pull_node(self, repo: Repo, issue: Issue) -> dict[str, Any]:
        pull, shown = issue.pull, self._pull_json(repo, issue)
        assert pull is not None
        return self._issue_node(repo, issue) | {
            "__typename": "PullRequest", "id": shown["node_id"], "url": shown["html_url"],
            "state": "MERGED" if pull.merged else issue.state.upper(), "merged": pull.merged, "isDraft": pull.draft,
            "headRefName": pull.head, "headRefOid": pull.head_sha, "baseRefName": pull.base,
            "headRepository": {"__typename": "Repository", "nameWithOwner": repo.name},
            "baseRefOid": pull.base_sha, "isCrossRepository": False, "mergeable": "MERGEABLE",
            "mergeStateStatus": "DRAFT" if pull.draft else "CLEAN", "additions": shown["additions"],
            "deletions": shown["deletions"], "changedFiles": shown["changed_files"], "closedAt": shown["closed_at"],
            "comments": connection([{"databaseId": item["id"], "updatedAt": item["updated_at"], "body": item["body"],
                                     "author": {"login": item["user"]["login"]}} for item in issue.comments]),
            "reviews": {"totalCount": 0},
            "commits": connection([{"commit": self._commit_node(repo, sha)}
                                   for sha in self._between(repo, pull.base_sha, pull.head_sha)]),
            "timelineItems": lambda itemTypes, **page: connection([])(**page) | {"filteredCount": 0},
        }

    def _commit_node(self, repo: Repo, sha: str) -> dict[str, Any]:
        checks = [{
            "__typename": "CheckRun", "databaseId": check["id"], "name": check["name"],
            "status": check["status"].upper(), "conclusion": check["conclusion"].upper(),
            "startedAt": check["started_at"], "completedAt": check["completed_at"], "detailsUrl": check["details_url"],
            "title": None, "summary": None, "annotations": {"totalCount": 0},
            "checkSuite": {"databaseId": check["check_suite"]["id"], "app": {"databaseId": check["app"]["id"]}},
        } for check in repo.checks.get(sha, [])]
        return {"__typename": "Commit", "oid": sha,
                "statusCheckRollup": {"contexts": connection(checks)} if checks else None}

    # -- Linear GraphQL -----------------------------------------------------------

    def _linear_graphql(self, account: Account, payload: dict[str, Any]) -> Any:
        def issue(id: str) -> dict[str, Any]:
            return self._linear_node(self._linear_issue(id))

        def issues(filter: dict[str, Any] | None = None, orderBy: str = "createdAt", **page: Any) -> dict[str, Any]:
            del orderBy
            found = sorted(self.linear.values(), key=lambda item: -item.created)
            return connection([
                self._linear_node(item) for item in found if _matches(self._linear_facts(item), filter or {})
            ])(**page)

        def search(term: str, includeComments: bool = False, filter: dict[str, Any] | None = None,
                   **page: Any) -> dict[str, Any]:
            words = term.lower().split()

            def said(item: LinearIssue) -> str:
                texts = [item.title, item.description, *(c["body"] for c in item.comments if includeComments)]
                return " ".join(texts).lower()

            return connection([
                self._linear_node(item) for item in self.linear.values()
                if all(word in said(item) for word in words) and _matches(self._linear_facts(item), filter or {})
            ])(**page)

        def comment_create(input: dict[str, Any]) -> dict[str, Any]:
            if set(input) != {"issueId", "body"}:
                raise Unsupported(f"commentCreate with {sorted(input)}")
            item = self._linear_issue(input["issueId"])
            comment = self.comment_linear(item.identifier, input["body"], by=account.linear_user)
            self.wrote(account, "linear", "commentCreate", item.identifier, item.identifier, input["body"])
            return {"success": True, "comment": comment}

        def issue_update(id: str, input: dict[str, Any]) -> dict[str, Any]:
            if set(input) != {"stateId"}:
                raise Unsupported(f"issueUpdate with {sorted(input)}")
            item = self._linear_issue(id)
            state = next(name for name, _, _ in STATES if _state_id(name) == input["stateId"])
            before = item.state
            self.move_linear(item.identifier, state, by=account.linear_user)
            self.wrote(account, "linear", "issueUpdate", item.identifier, item.identifier, f"{before} -> {state}")
            return {"success": True, "issue": self._linear_node(item)}

        return execute(
            payload["query"], payload.get("variables") or {},
            {"__typename": "Query", "issue": issue, "issues": issues, "searchIssues": search,
             "viewer": {"id": account.linear_user, "name": account.login}},
            {"__typename": "Mutation", "commentCreate": comment_create, "issueUpdate": issue_update},
        )

    def _linear_issue(self, key: str) -> LinearIssue:
        for item in self.linear.values():
            if key in (item.id, item.identifier):
                return item
        raise QueryError("Entity not found: Issue", "INVALID_INPUT")

    def _linear_facts(self, item: LinearIssue) -> dict[str, Any]:
        team, _, number = item.identifier.partition("-")
        return {
            "id": item.id, "project": {"id": item.project}, "team": {"key": team}, "number": int(number),
            "state": {"name": item.state, "type": _state_node(item.state)["type"]},
            "assignee": {"id": item.assignee} if item.assignee else None,
            "updatedAt": _stamp(item.updated, millis=True), "createdAt": _stamp(item.created, millis=True),
        }

    def _linear_node(self, item: LinearIssue) -> dict[str, Any]:
        closed = _state_node(item.state)["type"]
        return self._linear_facts(item) | {
            "__typename": "Issue", "identifier": item.identifier, "title": item.title,
            "description": item.description, "url": f"https://linear.app/team/issue/{item.identifier}",
            "parent": None, "branchName": item.branch, "priority": 0, "creator": {"id": item.creator},
            "state": _state_node(item.state),
            "team": {"id": "team-1", "key": item.identifier.partition("-")[0],
                     "states": connection([_state_node(name) for name, _, _ in STATES])},
            "completedAt": _stamp(item.updated, millis=True) if closed == "completed" else None,
            "canceledAt": _stamp(item.updated, millis=True) if closed == "canceled" else None,
            "comments": connection(item.comments),
            "labels": connection([{"name": name} for name in item.labels]),
            "history": connection(item.history[::-1]), "inverseRelations": connection([]),
        }


def _state_id(name: str) -> str:
    return "state-" + name.lower().replace(" ", "-")


def _state_node(name: str) -> dict[str, Any]:
    _, kind, position = next(state for state in STATES if state[0] == name)
    return {"id": _state_id(name), "name": name, "type": kind, "position": position}


_COMPARE: dict[str, Callable[[Any, Any], bool]] = {
    "eq": lambda have, want: have == want,
    "neq": lambda have, want: have != want,
    "in": lambda have, want: have in want,
    "nin": lambda have, want: have not in want,
    "gte": lambda have, want: datetime.fromisoformat(have) >= datetime.fromisoformat(want),
    "null": lambda have, want: (have is None) == want,
}


def _matches(facts: Any, wanted: Mapping[str, Any]) -> bool:
    """Linear's issue filter. A related object that is missing matches only `null: true`."""
    for key, want in wanted.items():
        if key in _COMPARE:
            if not _COMPARE[key](facts, want):
                return False
        elif key == "or":
            if not any(_matches(facts, branch) for branch in want):
                return False
        elif facts is None:
            return False
        elif not isinstance(facts, Mapping) or key not in facts:
            raise Unsupported(f"Linear filter on {key}")
        elif not _matches(facts[key], want):
            return False
    return True


_ROUTES: dict[tuple[str, str], Callable[..., Any]] = {
    ("GET", r"issues"): StandIn._get_issues,
    ("POST", r"issues"): StandIn._post_issue,
    ("GET", r"issues/(\d+)"): StandIn._get_issue,
    ("PATCH", r"issues/(\d+)"): StandIn._patch_issue,
    ("GET", r"issues/(\d+)/labels"): StandIn._get_labels,
    ("POST", r"issues/(\d+)/labels"): StandIn._post_labels,
    ("DELETE", r"issues/(\d+)/labels/([^/]+)"): StandIn._delete_label,
    ("GET", r"issues/(\d+)/comments"): StandIn._get_comments,
    ("POST", r"issues/(\d+)/comments"): StandIn._post_comment,
    ("GET", r"issues/comments/(\d+)"): StandIn._find_comment,
    ("GET", r"issues/(\d+)/events"): StandIn._get_events,
    ("GET", r"issues/(\d+)/timeline"): StandIn._get_timeline,
    ("GET", r"pulls"): StandIn._get_pulls,
    ("POST", r"pulls"): StandIn._post_pull,
    ("GET", r"pulls/(\d+)"): StandIn._get_pull,
    ("PATCH", r"pulls/(\d+)"): StandIn._patch_pull,
    ("GET", r"pulls/(\d+)/files"): StandIn._get_files,
    ("GET", r"pulls/(\d+)/reviews"): StandIn._get_reviews,
    ("GET", r"git/ref/heads/(.+)"): StandIn._get_ref,
    ("POST", r"git/refs"): StandIn._post_ref,
    ("GET", r"git/commits/([0-9a-f]{40})"): StandIn._get_git_commit,
    ("POST", r"git/commits"): StandIn._post_git_commit,
    ("GET", r"git/trees/(.+)"): StandIn._get_tree,
    ("GET", r"commits"): StandIn._get_commits,
    ("GET", r"commits/([^/]+)/check-runs"): StandIn._get_check_runs,
    ("GET", r"commits/([^/]+)/status"): StandIn._get_status,
    ("GET", r"commits/([^/]+)"): StandIn._get_commit,
    ("GET", r"compare/(.+)\.\.\.(.+)"): StandIn._get_compare,
    ("GET", r"contents/(.+)"): StandIn._get_contents,
    ("GET", r"actions/runs"): StandIn._get_runs,
    ("GET", r"actions/runs/(\d+)"): StandIn._get_run,
    ("GET", r"actions/runs/(\d+)/jobs"): StandIn._get_jobs,
}


def _handler(standin: StandIn) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def _serve(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            token = (self.headers.get("Authorization") or "").removeprefix("token ").removeprefix("Bearer ")
            status, value, headers = standin.answer(self.command, self.path, token, body)
            text = b"" if value is None else json.dumps(value).encode()
            etag = f'"{hashlib.sha1(text).hexdigest()}"'
            if self.command == "GET" and self.headers.get("If-None-Match") == etag:
                status, text = 304, b""
            self.send_response(status)
            sent = {"Content-Type": "application/json; charset=utf-8", "Content-Length": str(len(text)), "ETag": etag,
                    "X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "4900", "X-RateLimit-Used": "100",
                    "X-RateLimit-Reset": str(int(time.time()) + 3600), "X-RateLimit-Resource": "core", **headers}
            for name, value in sent.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(text)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _serve

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Handler


@contextlib.contextmanager
def running(root: Path) -> Iterator[StandIn]:
    standin = StandIn(root)
    try:
        yield standin
    finally:
        standin.close()
