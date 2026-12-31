"""Live GitHub and Linear clients for the backlog feeder (lib/feeder.py, #85).

GitHub goes through the same `env -u GH_TOKEN ... gh api` seam as every other
GitHub call (lib/github_actions.py run_gh), with the token variables unset;
the client never reads, passes or logs a token. Linear goes through the
poller's own Linear request path (LivePollSource._linear_request), so the
feeder's Linear reads and comments share the poll's request and complexity
budget and its rate-limit backoff, and the API key is only read from the
configured environment variable at request time.

Reads:
* ahead_commits, open_pull_commits and pull_commits: for the
  stacked-branch hold (#205), a branch's commits past its base, the first 100
  commits of every open PR whose head is in the repo, and all of one PR's commits;
* github_intake: open issues carrying the label (`issues?labels=`), and for
  each the caller takes, who applied the label: the actor of the latest
  `labeled` event for that label (`issues/<n>/events`). That lookup is cached
  on the issue's updated_at, which GitHub bumps on every label change;
* linear_intake: issues in any of a repo's projects and in the workflow
  state (assigned to a listed user, for a project with linear_assignees;
  projects with the same list share one query), every page of them, and for
  each, who moved it there: the actor of the latest history entry whose
  toState is that state, or the creator when the issue was created in that
  state;
* linear_split_source and linear_team_scope: one issue and its plan comment
  (from Linear or the linked PR) as split snapshots, and the state and label ids an issue in one team can use;
* linear_split_children: every issue, archived ones included, whose description
  carries a source issue's split marker, each node as Linear returned it;
* linear_blocks: the id of every issue that blocks one issue;
* tree_paths: every file path at a commit, or under one folder of it
  (one recursive `git/trees` read of `<sha>` or `<sha>:<folder>`), and
  whether GitHub truncated it, to find the verify skill (#1029);
* dir_names: the file names, and the subfolder names with a trailing `/`,
  in one repo folder at a commit (`contents/`), for the feature map check
  and the truncated tree walk (#1029);
* closed_issues_since: issues closed at or after a time (`issues?state=closed&since=`);
* split_children: every issue whose body says `Split from #<parent>`, found
  by search (`search/issues`) or by the parent's timeline cross-references
  (`issues/<parent>/timeline`), which a lagging search index cannot omit;
  the timeline's copy wins. A search that returns fewer issues than its
  total_count, as past the 1,000-result ceiling, fails the read rather than
  returning a partial set;
* issue_record: one issue's state, close reason and body (`issues/<n>`);
* pull_landing: a stacked child's parent PR as open, closed or merged, and
  for a merged one its merge target and every head its branch held (the
  head at merge plus each force push's before commit, every timeline page);
  a timeline it cannot read in full raises StackHeadsUnknown.

Writes (each one exactly once per call; the feeder makes them idempotent):
the empty start commit (git data API: the base commit's tree, one parent),
the branch ref, the draft PR, the PR labels, PR comments, Linear comments,
`create_linear_issue` (returns the issue node) and `create_linear_blocks`
(returns the relation id); when Linear does not confirm the write or the write
gate refuses it, these two return LinearWriteUnconfirmed or LinearWriteRefused.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, TypeVar
from urllib.parse import quote

from lib.branch_stack import OpenPull
from lib.dispatch.constants import GITHUB_STATE_LABEL_PREFIX
from lib.dispatch.types import (
    ForeignTicketError,
    ParentClosed,
    ParentFacts,
    ParentMerged,
    ParentOpen,
    has_subsecond_precision,
)
from lib.dispatcher import Comment
from lib.feeder import IntakeIssue, IssueRecord
from lib.feeder_gates import Progress, Ref, RefStatus
from lib.followups import split_parent
from lib.github_actions import (
    GitHubAdapterError,
    GitHubReviewActions,
    _github_branch,
    _repo_path,
    _status,
)
from lib.linear_split import LinearIssueSnapshot, LinearPlanSnapshot, child_marker_prefix
from lib.outbound import mask
from lib.update_check import StackUnbounded

_SHA = re.compile(r"^[0-9a-f]{40}$")
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
# Every page of an issue's blocks relations is read (#157 review): a blocker
# past the first page still holds the ticket. Past the cap the read fails.
# The intake query reads the first 10 (it pages 50 issues at once); a further
# page is one request for that issue alone.
LINEAR_INTAKE_RELATIONS = 10
LINEAR_RELATIONS_PAGE = 50
LINEAR_RELATIONS_MAX_PAGES = 20
_RELATION_FIELDS = (
    "{ nodes { type issue { identifier state { type } } } pageInfo { hasNextPage endCursor } }"
)
LINEAR_RELATIONS_QUERY = (
    "query($issue: String!, $after: String) { issue(id: $issue) { id "
    f"inverseRelations(first: {LINEAR_RELATIONS_PAGE}, after: $after) {_RELATION_FIELDS} }} }}"
)
LINEAR_HISTORY_PAGE = 50
LINEAR_HISTORY_MAX_PAGES = 20
_HISTORY_FIELDS = "{ nodes { createdAt actor { id } toState { name } } pageInfo { hasNextPage endCursor } }"
LINEAR_HISTORY_QUERY = (
    "query($issue: String!, $after: String) { issue(id: $issue) { "
    f"id updatedAt history(first: {LINEAR_HISTORY_PAGE}, after: $after) {_HISTORY_FIELDS} }} }}"
)
# Linear's Issue field is branchName; it is read under the alias the poller
# uses (poll_source.py LINEAR_ISSUE_QUERY), so the node key is gitBranchName.
_LINEAR_INTAKE_SELECTION = (
    "{ nodes { id identifier title description url gitBranchName: branchName priority createdAt updatedAt "
    "project { id } assignee { id } creator { id } "
    "labels(first: 20) { nodes { name } } "
    f"history(first: 25) {_HISTORY_FIELDS} "
    f"inverseRelations(first: {LINEAR_INTAKE_RELATIONS}) {_RELATION_FIELDS} }} "
    "pageInfo { hasNextPage endCursor } }"
)
LINEAR_INTAKE_QUERY = (
    "query($projects: [ID!]!, $state: String!, $after: String) { issues(first: 50, after: $after, "
    "filter: { project: { id: { in: $projects } }, state: { name: { eq: $state } } }) "
    f"{_LINEAR_INTAKE_SELECTION} }}"
)
LINEAR_ASSIGNED_INTAKE_QUERY = (
    "query($projects: [ID!]!, $state: String!, $assignees: [ID!]!, $after: String) "
    "{ issues(first: 50, after: $after, "
    "filter: { project: { id: { in: $projects } }, state: { name: { eq: $state } }, "
    "assignee: { id: { in: $assignees } } }) "
    f"{_LINEAR_INTAKE_SELECTION} }}"
)
_LINEAR_SPLIT_ISSUE = (
    "issue(id: $issue) { "
    "id identifier title description url gitBranchName: branchName updatedAt "
    "project { id } team { id key } assignee { id } state { name type } "
    "labels(first: 50) { nodes { name } pageInfo { hasNextPage } } "
    f"inverseRelations(first: {LINEAR_RELATIONS_PAGE}) {_RELATION_FIELDS} }} "
)
LINEAR_SPLIT_ISSUE_QUERY = f"query($issue: String!) {{ {_LINEAR_SPLIT_ISSUE}}}"
LINEAR_SPLIT_SOURCE_QUERY = (
    f"query($issue: String!, $comment: String!) {{ {_LINEAR_SPLIT_ISSUE}"
    "comment(id: $comment) { id body createdAt editedAt url user { id } issue { id } } }"
)
# Linear types a team argument as String and a team filter as ID, so the same
# id is sent as two variables.
LINEAR_TEAM_SCOPE_QUERY = (
    "query($team: String!, $labelTeam: ID!) { team(id: $team) { "
    "id states(first: 100) { nodes { id name type } pageInfo { hasNextPage } } } "
    "issueLabels(first: 250, filter: { or: [{ team: { id: { eq: $labelTeam } } }, { team: { null: true } }] }) "
    "{ nodes { id name isGroup team { id } } pageInfo { hasNextPage } } }"
)
_LINEAR_CHILD_FIELDS = (
    "id identifier title description gitBranchName: branchName "
    "project { id } team { id } assignee { id }"
)
LINEAR_SPLIT_CHILDREN_PAGE = 50
LINEAR_SPLIT_CHILDREN_MAX_PAGES = 20
LINEAR_SPLIT_CHILDREN_QUERY = (
    "query($marker: String!, $after: String) { "
    f"issues(first: {LINEAR_SPLIT_CHILDREN_PAGE}, after: $after, includeArchived: true, "
    "filter: { description: { contains: $marker } }) "
    f"{{ nodes {{ {_LINEAR_CHILD_FIELDS} }} pageInfo {{ hasNextPage endCursor }} }} }}"
)
LINEAR_BLOCKS_QUERY = (
    "query($issue: String!, $after: String) { issue(id: $issue) { id "
    f"inverseRelations(first: {LINEAR_RELATIONS_PAGE}, after: $after) "
    "{ nodes { type issue { id } } pageInfo { hasNextPage endCursor } } } }"
)
_LINEAR_KEY = re.compile(r"[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}")
# One aliased read per blocker repo per poll (#156), cached like the poller's
# reads, so a long chain costs one GraphQL call per repo, not one per ticket.
REF_STATUS_CACHE = "60s"
REF_STATUS_CHUNK = 50
# An issue's linked PRs are paged until one is merged; past the cap the read fails.
LINKED_PULLS_PAGE = 100
LINKED_PULLS_MAX_PAGES = 20
_LINKED_PULLS = (
    f"closedByPullRequestsReferences(first: {LINKED_PULLS_PAGE}, includeClosedPrs: true"
    "{after}) { nodes { merged } pageInfo { hasNextPage endCursor } }"
)
REF_STATUS_FIELDS = (
    "__typename "
    "... on PullRequest { state merged labels(first: 30) { nodes { name } } } "
    "... on Issue { state stateReason " + _LINKED_PULLS.replace("{after}", "") + " }"
)
LINKED_PULLS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $after: String!) "
    "{ repository(owner: $owner, name: $name) { issue(number: $number) { "
    + _LINKED_PULLS.replace("{after}", ", after: $after") + " } } }"
)
OPEN_PULLS_MAX_PAGES = 20
OPEN_PULL_COMMITS_QUERY = (
    "query($owner: String!, $name: String!, $after: String) "
    "{ repository(owner: $owner, name: $name) { pullRequests(states: OPEN, first: 50, after: $after) "
    "{ nodes { number isCrossRepository baseRefName headRefName headRefOid commits(first: 100) { totalCount nodes { commit { oid } } } } "
    "pageInfo { hasNextPage endCursor } } } }"
)
OPEN_PULLS_TTL = 60.0
PULL_LANDING_MAX_PAGES = 20
PULL_LANDING_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!, $after: String) "
    "{ repository(owner: $owner, name: $name) { pullRequest(number: $number) { "
    "state baseRefName headRefOid "
    "timelineItems(itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT], first: 100, after: $after) "
    "{ filteredCount pageInfo { hasNextPage endCursor } "
    "nodes { ... on HeadRefForcePushedEvent { beforeCommit { oid } } } } } } }"
)
PULL_COMMITS_PAGE = 250
PULL_COMMITS_MAX_PAGES = 40
_ISSUE_UNFINISHED = {"NOT_PLANNED": "closed as not planned", "DUPLICATE": "closed as duplicate"}
# 40 pages of 50 for each group of projects read together: past that the whole
# read fails, rather than feed from a partial list that could hide an urgent
# ticket.
LINEAR_INTAKE_MAX_PAGES = 40
LINEAR_COMMENTS_QUERY = (
    "query($issue: String!) { issue(id: $issue) { comments(first: 100) "
    "{ nodes { id body createdAt user { id } } } } }"
)
LINEAR_COMMENT_MUTATION = (
    "mutation($issue: String!, $body: String!) { commentCreate(input: "
    "{ issueId: $issue, body: $body }) { success comment { id } } }"
)
LINEAR_ISSUE_CREATE_MUTATION = (
    "mutation($input: IssueCreateInput!) { issueCreate(input: $input) { "
    f"success issue {{ {_LINEAR_CHILD_FIELDS} }} }} }}"
)
# The write gate reads the ticket from a top-level issueId, so the blocker is not
# nested in an input variable.
LINEAR_ISSUE_RELATION_CREATE_MUTATION = (
    "mutation($issueId: String!, $relatedIssueId: String!) { issueRelationCreate(input: "
    "{ issueId: $issueId, relatedIssueId: $relatedIssueId, type: blocks }) { "
    "success issueRelation { id type issue { id } relatedIssue { id } } } }"
)


def _epoch(value: object) -> float:
    if not isinstance(value, str):
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def assignee_logins(item: Mapping[str, Any]) -> tuple[str, ...] | None:
    """A GitHub issue's assignees; None when the answer does not list them.
    An assignee without a readable login still counts, as ""."""
    listed = item.get("assignees")
    if not isinstance(listed, list):
        return None
    return tuple(_text(entry.get("login")) if isinstance(entry, dict) else "" for entry in listed)


def _issue_items(pages: Sequence[object]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in pages:
        if not isinstance(page, list):
            raise GitHubAdapterError("issue page is not a list")
        items.extend(
            item
            for item in page
            if isinstance(item, dict)
            and "pull_request" not in item
            and isinstance(item.get("number"), int)
            and not isinstance(item.get("number"), bool)
        )
    return items


def _issue_record(item: dict[str, Any]) -> IssueRecord:
    reason, user = item.get("state_reason"), item.get("user")
    author = user.get("login") if isinstance(user, dict) else None
    return IssueRecord(
        number=item["number"],
        state=_text(item.get("state")),
        reason=reason if isinstance(reason, str) else None,
        body=_text(item.get("body")),
        author=author if isinstance(author, str) else None,
        assignees=assignee_logins(item) or (),
    )


class StackHeadsUnknown(GitHubAdapterError, StackUnbounded):
    pass


def _branch_path(branch: str) -> str:
    if not _github_branch(branch):
        raise GitHubAdapterError("branch name is not safe")
    return quote(branch, safe="/")


# A page's ETag, how many items it listed and its closed issues.
_ClosedPage = tuple[str | None, tuple[int, tuple[IssueRecord, ...]]]


class GitHubIntakeClient(GitHubReviewActions):
    """The feeder's GitHub reads and writes, on the adapter's gh seam."""

    def __init__(
        self,
        *args: Any,
        list_pages: Callable[[str], list[object]] | None = None,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self.list_pages = list_pages
        self._closed_pages: dict[str, tuple[float, dict[str, _ClosedPage]]] = {}
        self._applied: dict[tuple[str, int, str, str], tuple[str | None, float | None]] = {}
        self.clock: Callable[[], float] = time.monotonic
        self._open_pull_pages: dict[
            tuple[str, str | None], tuple[float, dict[int, OpenPull], str | None]
        ] = {}
        self._compare_pages: dict[tuple[str, str, str, int], tuple[float, int, tuple[str, ...]]] = {}

    def github_intake(
        self, repo: str, label: str, takes: Callable[[IntakeIssue], bool] | None = None
    ) -> list[IntakeIssue]:
        """An issue `takes` refuses keeps applied_by None: its events are not read."""
        path = _repo_path(repo)
        found: list[IntakeIssue] = []
        endpoint = f"{path}/issues?state=open&labels={quote(label, safe='')}&per_page=100"
        for page in (self.list_pages or self._pages)(endpoint):
            if not isinstance(page, list):
                raise GitHubAdapterError("issue page is not a list")
            for item in page:
                if not isinstance(item, dict) or "pull_request" in item:
                    continue
                number = item.get("number")
                if not isinstance(number, int) or isinstance(number, bool) or number < 1:
                    continue
                labels = tuple(
                    str(entry.get("name"))
                    for entry in item.get("labels") or []
                    if isinstance(entry, dict) and isinstance(entry.get("name"), str)
                )
                if label not in labels:
                    continue
                issue = IntakeIssue(
                    repo=repo,
                    tracker="github",
                    key=str(number),
                    title=_text(item.get("title")),
                    body=_text(item.get("body")),
                    labels=labels,
                    created_at=_epoch(item.get("created_at")),
                    applied_by=None,
                    url=_text(item.get("html_url")) or None,
                    assignees=assignee_logins(item) or (),
                    author=(item.get("user") or {}).get("login"),
                )
                if takes is None or takes(issue):
                    applied_by, applied_at = self._applied_by(repo, number, label, _text(item.get("updated_at")))
                    issue = replace(issue, applied_by=applied_by, applied_at=applied_at)
                found.append(issue)
        return found

    def closed_issues_since(self, repo: str, since: float) -> tuple[IssueRecord, ...]:
        """The feeder's cursor moves only when an issue closes, so an idle repo asks
        for the same listing every poll: each page is read again only if it changed."""
        stamp = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def parse(document: object) -> tuple[int, tuple[IssueRecord, ...]]:
            items = _issue_items([document])
            records = (_issue_record(item) for item in items if _epoch(item.get("closed_at")) >= since)
            return len(document) if isinstance(document, list) else 0, tuple(records)

        held_since, held = self._closed_pages.get(repo.lower(), (since, {}))
        if held_since != since:
            held = {}
        read: dict[str, _ClosedPage] = {}
        while True:
            endpoint = f"{_repo_path(repo)}/issues?state=closed&since={stamp}&per_page=100&page={len(read) + 1}"
            read[endpoint] = self._read_unless_unchanged(endpoint, held.get(endpoint), parse)
            if read[endpoint][1][0] < 100:
                break
        self._closed_pages[repo.lower()] = since, read
        return tuple(record for _, (_, records) in read.values() for record in records)

    def split_children(self, repo: str, parent: int) -> tuple[IssueRecord, ...]:
        name = _repo_path(repo).removeprefix("repos/")
        query = quote(f'repo:{name} is:issue in:body "Split from #{parent}"', safe="")
        pages = self._pages(f"search/issues?q={query}&per_page=100")
        searches = [page for page in pages if isinstance(page, dict)]
        if len(searches) != len(pages):
            raise GitHubAdapterError("issue search page is not an object")
        if any(search.get("incomplete_results") for search in searches):
            raise GitHubAdapterError("issue search results are incomplete")
        totals = [search.get("total_count") for search in searches]
        if not all(type(total) is int for total in totals):
            raise GitHubAdapterError("issue search page has no total_count")
        found = [search.get("items") for search in searches]
        returned = sum(len(page) for page in found if isinstance(page, list))
        if returned < max(totals):
            raise GitHubAdapterError(
                f"issue search returned {returned} of {max(totals)} issues"
            )
        children = {
            child.number: child
            for child in map(_issue_record, _issue_items(found))
            if split_parent(child.body) == parent
        }
        children.update((child.number, child) for child in self._referencing_children(repo, parent))
        return tuple(sorted(children.values(), key=lambda child: child.number))

    def _referencing_children(self, repo: str, parent: int) -> list[IssueRecord]:
        path = _repo_path(repo)
        pages = self._pages(f"{path}/issues/{parent}/timeline?per_page=100")
        if not all(isinstance(page, list) for page in pages):
            raise GitHubAdapterError("issue timeline page is not a list")
        here = f"https://api.github.com/{path}".lower()
        sources = [
            event["source"]["issue"]
            for page in pages
            for event in page
            if isinstance(event, dict)
            and event.get("event") == "cross-referenced"
            and isinstance(event.get("source"), dict)
            and isinstance(event["source"].get("issue"), dict)
            and _text(event["source"]["issue"].get("repository_url")).lower() == here
        ]
        return [
            child
            for child in map(_issue_record, _issue_items([sources]))
            if split_parent(child.body) == parent
        ]

    def issue_record(self, repo: str, number: int) -> IssueRecord:
        items = _issue_items([[self._json(f"{_repo_path(repo)}/issues/{number}")]])
        if not items:
            raise GitHubAdapterError(f"{repo}#{number} is not an issue")
        return _issue_record(items[0])

    def open_labelled(self, repo: str, label: str) -> list[IssueRecord]:
        """The open issues carrying label, lowest number first."""
        endpoint = f"{_repo_path(repo)}/issues?state=open&labels={quote(label, safe='')}&per_page=100"
        return sorted(map(_issue_record, _issue_items(self._pages(endpoint, use_cache=False))), key=lambda i: i.number)

    def _applied_by(
        self, repo: str, number: int, label: str, updated_at: str
    ) -> tuple[str | None, float | None]:
        key = (repo.lower(), number, label, updated_at)
        if key in self._applied:
            return self._applied[key]
        applied: tuple[str | None, float | None] = (None, None)
        for page in self._pages(f"{_repo_path(repo)}/issues/{number}/events?per_page=100"):
            if not isinstance(page, list):
                raise GitHubAdapterError("issue events page is not a list")
            for event in page:
                if (
                    isinstance(event, dict)
                    and event.get("event") == "labeled"
                    and isinstance(event.get("label"), dict)
                    and event["label"].get("name") == label
                ):
                    login = (event.get("actor") or {}).get("login")
                    applied = (login if isinstance(login, str) else None, _epoch(event.get("created_at")))
        self._applied[key] = applied
        return applied

    def ref_statuses(self, refs: Collection[Ref]) -> dict[Ref, RefStatus]:
        """Whether each GitHub issue or PR is done: one cached GraphQL read
        per repo (chunks of 50). A number that does not exist is MISSING;
        any other error fails the read."""
        by_repo: dict[str, list[Ref]] = {}
        for ref in refs:
            if ref.tracker == "github" and ref.key.isdigit():
                by_repo.setdefault(ref.repo, []).append(ref)
        found: dict[Ref, RefStatus] = {}
        for repo, items in sorted(by_repo.items()):
            items.sort(key=Ref.sort_key)
            for start in range(0, len(items), REF_STATUS_CHUNK):
                found.update(self._ref_chunk(repo, items[start:start + REF_STATUS_CHUNK]))
        return found

    def _ref_chunk(self, repo: str, refs: list[Ref]) -> dict[Ref, RefStatus]:
        owner, _, name = _repo_path(repo).removeprefix("repos/").partition("/")
        fields = " ".join(
            f"r{index}: issueOrPullRequest(number: {int(ref.key)}) {{ {REF_STATUS_FIELDS} }}"
            for index, ref in enumerate(refs)
        )
        query = (
            "query($owner: String!, $name: String!) "
            f"{{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
        )
        document = self._json(
            "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}",
            cache_ttl=REF_STATUS_CACHE, partial_graphql=True,
        )
        if not isinstance(document, dict) or not isinstance(document.get("data"), dict):
            raise GitHubAdapterError("ref status read returned no data")
        missing_repo = False
        for error in document.get("errors") or []:
            path = error.get("path") if isinstance(error, dict) else None
            if not isinstance(error, dict) or error.get("type") != "NOT_FOUND" or not path:
                raise GitHubAdapterError("ref status read failed")
            if path == ["repository"]:
                missing_repo = True
        nodes = document["data"].get("repository")
        if nodes is None and missing_repo:
            return {ref: RefStatus(Progress.MISSING) for ref in refs}
        if not isinstance(nodes, dict):
            raise GitHubAdapterError("ref status read has no repository")
        found: dict[Ref, RefStatus] = {}
        for index, ref in enumerate(refs):
            node = nodes.get(f"r{index}")
            merged, cursor = _linked_page(node)
            if cursor is not None:
                merged = self._merged_after(owner, name, int(ref.key), cursor)
            found[ref] = _ref_status(node, merged)
        return found

    def _merged_after(self, owner: str, name: str, number: int, cursor: str) -> bool:
        """Whether a linked PR past cursor is merged, reading the remaining pages."""
        for _ in range(LINKED_PULLS_MAX_PAGES):
            document = self._json(
                "graphql", "-f", f"query={LINKED_PULLS_QUERY}", "-f", f"owner={owner}",
                "-f", f"name={name}", "-F", f"number={number}", "-f", f"after={cursor}",
                cache_ttl=REF_STATUS_CACHE,
            )
            data = document.get("data") if isinstance(document, dict) else None
            repository = data.get("repository") if isinstance(data, dict) else None
            issue = repository.get("issue") if isinstance(repository, dict) else None
            if not isinstance(issue, dict) or not isinstance(
                issue.get("closedByPullRequestsReferences"), dict
            ):
                raise GitHubAdapterError("linked pull request read returned no issue")
            merged, following = _linked_page(issue)
            if merged or following is None:
                return merged
            cursor = following
        raise GitHubAdapterError("linked pull requests exceed the page cap")

    def branch_sha(self, repo: str, branch: str) -> str | None:
        path = _branch_path(branch)
        try:
            ref = self._json(f"{_repo_path(repo)}/git/ref/heads/{path}")
        except GitHubAdapterError as exc:
            if _status(exc) == 404:
                return None
            raise
        sha = ((ref or {}).get("object") or {}).get("sha") if isinstance(ref, dict) else None
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise GitHubAdapterError(f"ref heads/{branch} has no commit sha")
        return sha

    def tree_paths(self, repo: str, sha: str, path: str = "") -> tuple[tuple[str, ...], bool]:
        if not _SHA.fullmatch(sha):
            raise GitHubAdapterError("tree read sha is not a full sha")
        tree_ish = f"{sha}:{quote(path)}" if path else sha
        tree = self._json(f"{_repo_path(repo)}/git/trees/{tree_ish}?recursive=1")
        entries = tree.get("tree") if isinstance(tree, dict) else None
        if not isinstance(entries, list) or not isinstance(tree.get("truncated"), bool):
            raise GitHubAdapterError(f"tree {sha} has no entries or truncation flag")
        paths = []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") not in ("blob", "tree", "commit"):
                raise GitHubAdapterError(f"tree {sha} has an invalid entry")
            name = entry.get("path")
            if not isinstance(name, str) or not name:
                raise GitHubAdapterError(f"tree {sha} has an entry without a path")
            if entry["type"] == "blob":
                paths.append(name)
        return tuple(paths), tree["truncated"]

    def dir_names(self, repo: str, path: str, sha: str) -> tuple[str, ...]:
        if not _SHA.fullmatch(sha):
            raise GitHubAdapterError("folder read sha is not a full sha")
        try:
            entries = self._json(f"{_repo_path(repo)}/contents/{quote(path)}?ref={sha}")
        except GitHubAdapterError as exc:
            if _status(exc) == 404:
                return ()
            raise
        if not isinstance(entries, list):
            raise GitHubAdapterError(f"{path} is not a folder")
        if len(entries) >= 1000:
            raise GitHubAdapterError(f"{path} reaches the GitHub contents directory limit")
        names = []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") not in ("file", "dir", "symlink", "submodule"):
                raise GitHubAdapterError(f"{path} has an invalid directory entry")
            name = entry.get("name")
            if not isinstance(name, str) or not name:
                raise GitHubAdapterError(f"{path} has an entry without a name")
            if entry["type"] in ("file", "dir"):
                names.append(name + ("/" if entry["type"] == "dir" else ""))
        return tuple(names)

    def create_start_commit(self, repo: str, base_sha: str, message: str) -> str:
        if not _SHA.fullmatch(base_sha):
            raise GitHubAdapterError("base sha is not a full sha")
        base = self._json(f"{_repo_path(repo)}/git/commits/{base_sha}")
        tree = ((base or {}).get("tree") or {}).get("sha") if isinstance(base, dict) else None
        if not isinstance(tree, str) or not _SHA.fullmatch(tree):
            raise GitHubAdapterError("base commit has no tree sha")
        made = self._json(
            "-X", "POST", f"{_repo_path(repo)}/git/commits",
            "-f", f"message={message}",
            "-f", f"tree={tree}",
            "-f", f"parents[]={base_sha}",
        )
        sha = made.get("sha") if isinstance(made, dict) else None
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise GitHubAdapterError("start commit was not confirmed")
        return sha

    def create_branch(self, repo: str, branch: str, sha: str) -> None:
        if not _BRANCH.fullmatch(branch) or not _SHA.fullmatch(sha):
            raise GitHubAdapterError("branch or sha is not safe")
        self._json(
            "-X", "POST", f"{_repo_path(repo)}/git/refs",
            "-f", f"ref=refs/heads/{branch}",
            "-f", f"sha={sha}",
        )

    def find_pull(self, repo: str, branch: str) -> int | None:
        """The open PR on branch (the oldest, if several), or None.

        A closed or merged PR on the same branch is never reused (#87 F1.6):
        the poller does not discover it, so its brief and go would go
        nowhere.
        """
        numbers = sorted(
            item["number"]
            for item in self._branch_pull_items(repo, branch)
            if item.get("state") == "open" and item.get("merged_at") is None
        )
        return numbers[0] if numbers else None

    def branch_pulls(self, repo: str, branch: str) -> tuple[int, ...]:
        return tuple(sorted(item["number"] for item in self._branch_pull_items(repo, branch)))

    def _branch_pull_items(self, repo: str, branch: str) -> list[dict]:
        owner = repo.split("/", 1)[0]
        endpoint = (
            f"{_repo_path(repo)}/pulls?state=all&per_page=100"
            f"&head={quote(owner, safe='')}:{quote(branch, safe='/')}"
        )
        pulls = self._json(endpoint)
        if not isinstance(pulls, list):
            raise GitHubAdapterError("pulls list is not a list")
        return [
            item
            for item in pulls
            if isinstance(item, dict)
            and isinstance(item.get("number"), int)
            and not isinstance(item.get("number"), bool)
            and ((item.get("head") or {}).get("ref") == branch)
        ]

    def ahead_commits(self, repo: str, base: str, tip: str) -> tuple[str, ...]:
        """The commits on tip that base lacks (#205). The compare read
        lists up to 250; a longer list fails rather than hide a commit."""
        compared = self._json(
            f"{_repo_path(repo)}/compare/{_branch_path(base)}...{_branch_path(tip)}"
        )
        commits = compared.get("commits") if isinstance(compared, dict) else None
        if not isinstance(commits, list):
            raise GitHubAdapterError("compare read has no commits")
        shas = tuple(
            item["sha"] for item in commits
            if isinstance(item, dict) and isinstance(item.get("sha"), str) and _SHA.fullmatch(item["sha"])
        )
        total = compared.get("total_commits")
        if not isinstance(total, int) or isinstance(total, bool) or total != len(shas):
            raise GitHubAdapterError(f"{tip} has {total} commits past {base}; read {len(shas)}")
        return shas

    def open_pull_commits(self, repo: str) -> dict[int, OpenPull]:
        found: dict[int, OpenPull] = {}
        after: str | None = None
        for _ in range(OPEN_PULLS_MAX_PAGES):
            pulls, after = self._open_pull_page(repo, after)
            found.update(pulls)
            if after is None:
                return found
        raise GitHubAdapterError("open pull requests exceed the page cap")

    def _open_pull_page(
        self, repo: str, after: str | None
    ) -> tuple[dict[int, OpenPull], str | None]:
        key, now = (repo.lower(), after), self.clock()
        held = self._open_pull_pages.get(key)
        if held is not None and now - held[0] < OPEN_PULLS_TTL:
            return held[1], held[2]
        owner, _, name = _repo_path(repo).removeprefix("repos/").partition("/")
        document = self._json(
            "graphql", "-f", f"query={OPEN_PULL_COMMITS_QUERY}",
            "-f", f"owner={owner}", "-f", f"name={name}",
            *(("-f", f"after={after}") if after is not None else ()),
        )
        listed = _graphql_repository(document).get("pullRequests")
        if not isinstance(listed, dict) or not isinstance(listed.get("nodes"), list):
            raise GitHubAdapterError("open pull request read returned no pull requests")
        # Only a branch of this repository can be part of a stack.
        pulls = dict(
            _open_pull(node) for node in listed["nodes"]
            if not (isinstance(node, dict) and node.get("isCrossRepository") is True)
        )
        page = listed.get("pageInfo")
        following = None
        if isinstance(page, dict) and page.get("hasNextPage") is True:
            following = page.get("endCursor")
            if not isinstance(following, str) or not following:
                raise GitHubAdapterError("open pull request page has no cursor")
        self._open_pull_pages = _unexpired(self._open_pull_pages, now)
        self._open_pull_pages[key] = (now, pulls, following)
        return pulls, following

    def pull_commits(self, repo: str, base: str, head: str) -> frozenset[str]:
        total, shas = self._compare_page(repo, base, head, 1)
        pages = max(1, -(-total // PULL_COMMITS_PAGE))
        if pages > PULL_COMMITS_MAX_PAGES:
            raise GitHubAdapterError(f"{head} has {total} commits past {base}; past the page cap")
        found = set(shas)
        for number in range(2, pages + 1):
            page_total, shas = self._compare_page(repo, base, head, number)
            if page_total != total:
                raise GitHubAdapterError(f"{head} compare total changed from {total} to {page_total}")
            found.update(shas)
        if len(found) != total:
            raise GitHubAdapterError(f"{head} has {total} commits past {base}; read {len(found)}")
        return frozenset(found)

    def _compare_page(self, repo: str, base: str, head: str, page: int) -> tuple[int, tuple[str, ...]]:
        key, now = (repo.lower(), base, head, page), self.clock()
        held = self._compare_pages.get(key)
        if held is not None and now - held[0] < OPEN_PULLS_TTL:
            return held[1], held[2]
        compared = self._json(
            f"{_repo_path(repo)}/compare/{_branch_path(base)}...{_branch_path(head)}"
            f"?per_page={PULL_COMMITS_PAGE}&page={page}"
        )
        commits = compared.get("commits") if isinstance(compared, dict) else None
        total = compared.get("total_commits") if isinstance(compared, dict) else None
        if not isinstance(commits, list) or not isinstance(total, int) or isinstance(total, bool):
            raise GitHubAdapterError("compare read has no commits")
        shas = tuple(item.get("sha") if isinstance(item, dict) else None for item in commits)
        if any(not isinstance(sha, str) or not _SHA.fullmatch(sha) for sha in shas):
            raise GitHubAdapterError("compare read has a commit without a sha")
        expected = max(0, min(PULL_COMMITS_PAGE, total - PULL_COMMITS_PAGE * (page - 1)))
        if len(shas) != expected:
            raise GitHubAdapterError(
                f"compare page {page} of {head} lists {len(shas)} commits; expected {expected}"
            )
        self._compare_pages = _unexpired(self._compare_pages, now)
        self._compare_pages[key] = (now, total, shas)
        return total, shas

    def pull_state(self, repo: str, number: int) -> str:
        """open, closed or merged: a recorded PR is rechecked before a feed resumes."""
        pull = self._json(f"{_repo_path(repo)}/pulls/{int(number)}")
        state = pull.get("state") if isinstance(pull, dict) else None
        if state not in ("open", "closed"):
            raise GitHubAdapterError("pull request state is not readable")
        if pull.get("merged") is True or pull.get("merged_at") is not None:
            return "merged"
        return str(state)

    def pull_base(self, repo: str, number: int) -> str:
        pull = self._json(f"{_repo_path(repo)}/pulls/{int(number)}")
        base = pull.get("base") if isinstance(pull, dict) else None
        ref = base.get("ref") if isinstance(base, dict) else None
        if not _github_branch(ref):
            raise GitHubAdapterError("pull request base branch is not readable")
        return ref

    def pull_landing(self, repo: str, number: int) -> ParentFacts:
        owner, _, name = _repo_path(repo).removeprefix("repos/").partition("/")
        befores: list[str] = []
        after: str | None = None
        total: int | None = None
        for _ in range(PULL_LANDING_MAX_PAGES):
            document = self._json(
                "graphql", "-f", f"query={PULL_LANDING_QUERY}",
                "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={int(number)}",
                *(("-f", f"after={after}") if after is not None else ()),
            )
            pull = _graphql_repository(document).get("pullRequest")
            if not isinstance(pull, dict):
                raise GitHubAdapterError(f"{repo}#{number} is not a pull request")
            state = pull.get("state")
            if state == "OPEN":
                return ParentOpen()
            if state == "CLOSED":
                return ParentClosed(int(number))
            into, head = pull.get("baseRefName"), pull.get("headRefOid")
            if state != "MERGED" or not _github_branch(into) or not _is_sha(head):
                raise GitHubAdapterError(f"PR #{number} state, base or head is not readable")
            remaining, page, after = _force_push_page(number, pull.get("timelineItems"))
            total = len(befores) + remaining if total is None else total
            if len(befores) + remaining != total:
                raise StackHeadsUnknown(f"PR #{number} force pushes changed while paging")
            befores.extend(page)
            if after is None:
                if len(befores) != total:
                    raise StackHeadsUnknown(
                        f"PR #{number} has {total} force pushes; read {len(befores)}"
                    )
                return ParentMerged(
                    into=into, head=head, heads=tuple(dict.fromkeys((head, *befores)))
                )
        raise StackHeadsUnknown(f"PR #{number} force pushes exceed the page cap")

    def open_draft_pull(self, repo: str, *, branch: str, base: str, title: str, body: str) -> int:
        made = self._json(
            "-X", "POST", f"{_repo_path(repo)}/pulls",
            "-f", f"title={title}",
            "-f", f"head={branch}",
            "-f", f"base={base}",
            "-f", f"body={body}",
            "-F", "draft=true",
        )
        number = made.get("number") if isinstance(made, dict) else None
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise GitHubAdapterError("draft pull request was not confirmed")
        return number

    def pull_body(self, repo: str, number: int) -> str:
        pull = self._json(f"{_repo_path(repo)}/pulls/{int(number)}")
        body = (pull.get("body") or "") if isinstance(pull, dict) else None
        if not isinstance(body, str):
            raise GitHubAdapterError("pull request body is not readable")
        return body

    def pull_owner_facts(self, repo: str, number: int) -> tuple[str, str]:
        """(author login, body)."""
        pull = self._json(f"{_repo_path(repo)}/pulls/{int(number)}")
        author = (pull.get("user") or {}).get("login") if isinstance(pull, dict) else None
        body = (pull.get("body") or "") if isinstance(pull, dict) else None
        if not isinstance(author, str) or not author or not isinstance(body, str):
            raise GitHubAdapterError("pull request author or body is not readable")
        return author, body

    def own_login(self) -> str:
        """The GitHub login this Factory posts with."""
        return self._login()

    def set_pull_body(self, repo: str, number: int, body: str) -> None:
        made = self._json(
            "-X", "PATCH", f"{_repo_path(repo)}/pulls/{int(number)}",
            "-f", f"body={body}",
        )
        if not isinstance(made, dict) or made.get("number") != int(number):
            raise GitHubAdapterError("pull request body update was not confirmed")

    def add_labels(self, repo: str, number: int, labels: Sequence[str]) -> None:
        args: list[str] = ["-X", "POST", f"{_repo_path(repo)}/issues/{int(number)}/labels"]
        for label in labels:
            args += ["-f", f"labels[]={label}"]
        self._call(*args)

    def comments(self, repo: str, number: int) -> list[Comment]:
        return list(self.list_comments(repo, str(int(number))))

    def post_comment(self, repo: str, number: int, body: str) -> str:
        made = self._json(
            "-X", "POST", f"{_repo_path(repo)}/issues/{int(number)}/comments",
            "-f", f"body={body}",
        )
        comment_id = made.get("id") if isinstance(made, dict) else None
        if not isinstance(comment_id, int) or isinstance(comment_id, bool):
            raise GitHubAdapterError("comment was not confirmed")
        return str(comment_id)


def _linear_blockers(relations: Sequence[object]) -> tuple[tuple[str, str | None], ...]:
    """(identifier, state type) of each issue whose `blocks` relation names this one."""
    found: list[tuple[str, str | None]] = []
    for relation in relations:
        if not isinstance(relation, dict) or relation.get("type") != "blocks":
            continue
        blocker = relation.get("issue") or {}
        identifier = blocker.get("identifier") if isinstance(blocker, dict) else None
        if not isinstance(identifier, str):
            continue
        state = (blocker.get("state") or {}).get("type")
        found.append((identifier, state if isinstance(state, str) else None))
    return tuple(found)


def _linear_object(node: Mapping[str, Any], key: str) -> dict[str, Any]:
    value = node.get(key)
    if not isinstance(value, dict):
        raise GitHubAdapterError(f"Linear {key} is not an object")
    return value


def _linear_string(node: Mapping[str, Any], key: str) -> str:
    value = node.get(key)
    if not isinstance(value, str) or not value:
        raise GitHubAdapterError(f"Linear {key} is not readable")
    return value


def _linear_is_null(node: Mapping[str, Any], key: str) -> bool:
    if key not in node:
        raise GitHubAdapterError(f"Linear {key} is missing")
    return node[key] is None


def _linear_optional_string(node: Mapping[str, Any], key: str) -> str | None:
    return None if _linear_is_null(node, key) else _linear_string(node, key)


def _linear_page(node: Mapping[str, Any], key: str) -> tuple[list[dict[str, Any]], bool]:
    """The connection's nodes, and whether it has a next page."""
    connection = _linear_object(node, key)
    nodes = connection.get("nodes")
    more = _linear_object(connection, "pageInfo").get("hasNextPage")
    if not isinstance(nodes, list) or not all(isinstance(entry, dict) for entry in nodes) or not isinstance(more, bool):
        raise GitHubAdapterError(f"Linear {key} is not readable")
    return nodes, more


def _linear_whole_page(node: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    nodes, more = _linear_page(node, key)
    if more:
        raise GitHubAdapterError(f"Linear {key} has over one page")
    return nodes


def _linear_blocker_keys(relations: Sequence[dict[str, Any]]) -> tuple[str, ...]:
    """Each blocking issue's key once; an unreadable type or key fails."""
    keys: dict[str, None] = {}
    for relation in relations:
        if _linear_string(relation, "type") != "blocks":
            continue
        key = _linear_string(_linear_object(relation, "issue"), "identifier")
        if not _LINEAR_KEY.fullmatch(key):
            raise GitHubAdapterError("Linear blocks relation is not readable")
        keys[key] = None
    return tuple(keys)


def _linear_blocker_ids(relations: Sequence[dict[str, Any]]) -> tuple[str, ...]:
    """Each blocking issue's id once; an unreadable type or id fails."""
    ids: dict[str, None] = {}
    for relation in relations:
        if _linear_string(relation, "type") != "blocks":
            continue
        blocker_id = _linear_string(_linear_object(relation, "issue"), "id")
        if not blocker_id.strip():
            raise GitHubAdapterError("Linear blocks relation is not readable")
        ids[blocker_id] = None
    return tuple(ids)


@dataclass(frozen=True)
class LinearTeamScope:
    """The workflow states and labels an issue in one team can use.

    Names match exactly. A missing or duplicate name raises GitHubAdapterError.
    """

    team_id: str
    states: tuple[tuple[str, str, str], ...]
    labels: tuple[tuple[str, str], ...]

    def state(self, name: str) -> tuple[str, str]:
        """The named workflow state's (id, type)."""
        found = [(state_id, kind) for known, state_id, kind in self.states if known == name]
        if len(found) != 1:
            raise GitHubAdapterError(f"Linear team has {len(found)} workflow states named {name!r}")
        return found[0]

    def label_ids(self, names: Sequence[str]) -> tuple[str, ...]:
        """The id of each named label, in the order given."""
        ids: list[str] = []
        for name in names:
            found = [label_id for known, label_id in self.labels if known == name]
            if len(found) != 1:
                raise GitHubAdapterError(f"Linear team has {len(found)} labels named {name!r}")
            ids.append(found[0])
        return tuple(ids)


@dataclass(frozen=True)
class LinearWriteUnconfirmed:
    """A Linear mutation whose effect on Linear is unknown; callers must not retry blindly."""

    operation: str
    reason: str


@dataclass(frozen=True)
class LinearWriteRefused:
    """A Linear mutation refused by the shared-repo write gate before anything was sent."""

    operation: str
    reason: str


_Held = TypeVar("_Held", bound=tuple)


def _unexpired(cache: dict[Any, _Held], now: float) -> dict[Any, _Held]:
    return {key: held for key, held in cache.items() if now - held[0] < OPEN_PULLS_TTL}


def _graphql_repository(document: object) -> dict[str, Any]:
    data = document.get("data") if isinstance(document, dict) else None
    repository = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(repository, dict) or document.get("errors"):
        raise GitHubAdapterError("GraphQL read returned no repository")
    return repository


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _force_push_page(number: int, items: object) -> tuple[int, tuple[str, ...], str | None]:
    nodes = items.get("nodes") if isinstance(items, dict) else None
    remaining = items.get("filteredCount") if isinstance(items, dict) else None
    page = items.get("pageInfo") if isinstance(items, dict) else None
    if not isinstance(nodes, list) or type(remaining) is not int or not isinstance(page, dict):
        raise StackHeadsUnknown(f"PR #{number} force pushes are not readable")
    commits = [node.get("beforeCommit") if isinstance(node, dict) else None for node in nodes]
    befores = tuple(commit.get("oid") if isinstance(commit, dict) else None for commit in commits)
    if not all(_is_sha(before) for before in befores):
        raise StackHeadsUnknown(f"PR #{number} has a force push with no before commit")
    if page.get("hasNextPage") is not True:
        return remaining, befores, None
    cursor = page.get("endCursor")
    if not isinstance(cursor, str) or not cursor:
        raise StackHeadsUnknown(f"PR #{number} force push page has no cursor")
    return remaining, befores, cursor


def _open_pull(node: object) -> tuple[int, OpenPull]:
    number = node.get("number") if isinstance(node, dict) else None
    if not isinstance(number, int) or isinstance(number, bool):
        raise GitHubAdapterError("open pull request has no number")
    base, head, branch = node.get("baseRefName"), node.get("headRefOid"), node.get("headRefName")
    if (
        not _github_branch(base) or not isinstance(branch, str)
        or not isinstance(head, str) or not _SHA.fullmatch(head)
    ):
        raise GitHubAdapterError(f"open PR #{number} base or head is not readable")
    commits = node.get("commits")
    nodes = commits.get("nodes") if isinstance(commits, dict) else None
    total = commits.get("totalCount") if isinstance(commits, dict) else None
    if not isinstance(nodes, list) or not isinstance(total, int) or isinstance(total, bool):
        raise GitHubAdapterError(f"open PR #{number} commits are not readable")
    shas = [
        item["commit"].get("oid")
        if isinstance(item, dict) and isinstance(item.get("commit"), dict) else None
        for item in nodes
    ]
    if any(not isinstance(sha, str) or not _SHA.fullmatch(sha) for sha in shas) or total < len(shas):
        raise GitHubAdapterError(f"open PR #{number} commits are not readable")
    return number, OpenPull(
        commits=frozenset(shas), complete=total == len(shas), base=base, head=head, branch=branch
    )


def _linked_page(node: object) -> tuple[bool, str | None]:
    """Whether this page of an issue's linked PRs has a merged one, and the
    cursor of the next page when none does and more remain."""
    linked = node.get("closedByPullRequestsReferences") if isinstance(node, dict) else None
    if not isinstance(linked, dict):
        return False, None
    pulls = linked.get("nodes") or []
    if any(isinstance(pull, dict) and pull.get("merged") is True for pull in pulls):
        return True, None
    page = linked.get("pageInfo") or {}
    if not isinstance(page, dict) or page.get("hasNextPage") is not True:
        return False, None
    cursor = page.get("endCursor")
    if not isinstance(cursor, str) or not cursor:
        raise GitHubAdapterError("linked pull request page has no cursor")
    return False, cursor


def _ref_status(node: object, linked_merged: bool) -> RefStatus:
    if node is None:
        return RefStatus(Progress.MISSING)
    if not isinstance(node, dict):
        raise GitHubAdapterError("ref status node is not an object")
    kind = node.get("__typename")
    state = node.get("state")
    if kind == "PullRequest":
        labels = node.get("labels")
        nodes = labels.get("nodes") if isinstance(labels, dict) else None
        abandoned = isinstance(nodes, list) and any(
            isinstance(label, dict) and label.get("name") == GITHUB_STATE_LABEL_PREFIX + "abandoned"
            for label in nodes
        )
        if node.get("merged") is True or state == "MERGED":
            return RefStatus(Progress.DONE, is_pull=True, abandoned=abandoned)
        if state == "CLOSED":
            return RefStatus(Progress.UNFINISHED, is_pull=True, detail="closed without merge", abandoned=abandoned)
        if state == "OPEN":
            return RefStatus(Progress.OPEN, is_pull=True, abandoned=abandoned)
    elif kind == "Issue":
        if linked_merged:
            return RefStatus(Progress.DONE)
        reason = node.get("stateReason")
        if state == "CLOSED" and reason in _ISSUE_UNFINISHED:
            return RefStatus(Progress.UNFINISHED, detail=_ISSUE_UNFINISHED[str(reason)])
        if state == "CLOSED":
            return RefStatus(Progress.DONE)
        if state == "OPEN":
            return RefStatus(Progress.OPEN)
    raise GitHubAdapterError("ref status is not readable")


@dataclass(frozen=True)
class _HistoryProgress:
    """One revision's latest move so far. A cursor means the result is not usable yet."""

    stamp: bytes
    cursor: str | None
    pages: int
    latest: datetime | None
    actor: str | None
    expires: float


_HISTORY_LIMIT = 2048
_HISTORY_TTL = 10 * 60


class LinearIntakeClient:
    """The feeder's Linear reads and writes, on the poller's Linear path."""

    def __init__(self, source: Any, repo_for_project: dict[str, str]):
        self.source = source
        self.repo_for_project = repo_for_project
        self._histories: OrderedDict[tuple[str, str, str], _HistoryProgress] = OrderedDict()

    def _request(self, query: str, variables: dict[str, object]) -> dict[str, Any]:
        document = self.source._linear_request({"query": query, "variables": variables})
        data = document.get("data")
        if not isinstance(data, dict):
            raise GitHubAdapterError("Linear returned no data")
        return data

    def _mutate(
        self, name: str, query: str, variables: dict[str, object],
    ) -> dict[str, Any] | LinearWriteUnconfirmed | LinearWriteRefused:
        try:
            document = self.source._linear_request({"query": query, "variables": variables})
        except ForeignTicketError as exc:
            return LinearWriteRefused(name, str(exc))
        except Exception as exc:
            return LinearWriteUnconfirmed(name, type(exc).__name__)
        if not isinstance(document, dict) or document.get("errors"):
            return LinearWriteUnconfirmed(name, f"Linear returned no {name} object")
        data = document.get("data")
        result = data.get(name) if isinstance(data, dict) else None
        if not isinstance(result, dict):
            return LinearWriteUnconfirmed(name, f"Linear returned no {name} object")
        return result

    def linear_intake(
        self,
        project_ids: frozenset[str],
        state: str,
        assignees: Mapping[str, frozenset[str]],
    ) -> list[IntakeIssue]:
        repos = {self.repo_for_project[project_id] for project_id in project_ids}
        if len(repos) != 1:
            raise GitHubAdapterError("Linear intake projects must belong to one repo")
        (repo,) = repos
        nodes: list[object] = []
        open_projects = sorted(project_id for project_id in project_ids if project_id not in assignees)
        if open_projects:
            nodes.extend(
                self._intake_nodes(LINEAR_INTAKE_QUERY, {"projects": open_projects, "state": state})
            )
        groups: dict[frozenset[str], list[str]] = {}
        for project_id in sorted(project_ids.intersection(assignees)):
            if allowed := assignees[project_id]:
                groups.setdefault(allowed, []).append(project_id)
        for allowed, projects in groups.items():
            nodes.extend(
                self._intake_nodes(
                    LINEAR_ASSIGNED_INTAKE_QUERY,
                    {"projects": projects, "state": state, "assignees": sorted(allowed)},
                )
            )
        found: list[IntakeIssue] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            identifier = node.get("identifier")
            issue_id = node.get("id")
            if not isinstance(identifier, str) or not isinstance(issue_id, str):
                continue
            actor = self._intake_actor(repo, state, issue_id, node)
            priority = node.get("priority")
            project = (node.get("project") or {}).get("id")
            assignee = (node.get("assignee") or {}).get("id")
            found.append(
                IntakeIssue(
                    repo=repo,
                    tracker="linear",
                    key=identifier,
                    title=_text(node.get("title")),
                    body=_text(node.get("description")),
                    labels=tuple(
                        str(entry.get("name"))
                        for entry in ((node.get("labels") or {}).get("nodes") or [])
                        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
                    ),
                    created_at=_epoch(node.get("createdAt")),
                    applied_by=actor if isinstance(actor, str) else None,
                    url=_text(node.get("url")) or None,
                    linear_id=issue_id,
                    branch=_text(node.get("gitBranchName")) or None,
                    priority=priority if isinstance(priority, int) else None,
                    blocked_by=_linear_blockers(self._relations(issue_id, node)),
                    linear_project=project if isinstance(project, str) else None,
                    assignee=assignee if isinstance(assignee, str) else None,
                )
            )
        return found

    def _intake_nodes(self, query: str, variables: dict[str, object]) -> list[object]:
        nodes: list[object] = []
        after: str | None = None
        for _ in range(LINEAR_INTAKE_MAX_PAGES):
            data = self._request(query, {**variables, "after": after})
            connection = data.get("issues") or {}
            if not isinstance(connection, dict):
                raise GitHubAdapterError("Linear issues is not an object")
            nodes.extend(connection.get("nodes") or [])
            page = connection.get("pageInfo") or {}
            if not isinstance(page, dict) or page.get("hasNextPage") is not True:
                return nodes
            cursor = page.get("endCursor")
            if not isinstance(cursor, str) or not cursor:
                raise GitHubAdapterError("Linear intake has a next page but no endCursor")
            after = cursor
        raise GitHubAdapterError(
            f"Linear intake has over {LINEAR_INTAKE_MAX_PAGES} pages; not fed"
        )

    def _intake_actor(
        self, repo: str, state: str, issue_id: str, node: dict[str, Any],
    ) -> str | None:
        """Resume history only after reading the current issue in this poll's listing.

        Never cache an intake item or its blockers. A failed next request leaves
        the last fully consumed page available, but the listing still fails.
        """
        connection = node.get("history")
        version = node.get("updatedAt")
        key = (repo, state, issue_id)
        saved = self._histories.pop(key, None)
        stamp = None
        if isinstance(version, str) and version.strip():
            identity = (version, node.get("identifier"), node.get("project"), node.get("assignee"),
                        node.get("creator"), connection)
            stamp = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).digest()

        def incomplete() -> None:
            self._histories.pop(key, None)
            if stamp is not None:
                raise GitHubAdapterError("Linear history is incomplete")

        expires = time.monotonic() + _HISTORY_TTL
        latest = actor = None
        pages = 0
        cursor = None
        if saved and stamp == saved.stamp and time.monotonic() < saved.expires:
            # A large queue may take more than one TTL to drain. Refresh only
            # after the current listing has reconfirmed the full identity.
            self._histories[key] = replace(saved, expires=expires)
            latest, actor, pages, cursor = saved.latest, saved.actor, saved.pages, saved.cursor
        while not pages or cursor is not None:
            if pages >= LINEAR_HISTORY_MAX_PAGES:
                self._histories.pop(key, None)
                raise GitHubAdapterError("Linear history exceeds the page limit")
            if cursor is not None:
                data = self._request(LINEAR_HISTORY_QUERY, {"issue": issue_id, "after": cursor})
                issue = data.get("issue")
                if (not isinstance(issue, dict) or issue.get("id") != issue_id
                        or issue.get("updatedAt") != version):
                    self._histories.pop(key, None)
                    raise GitHubAdapterError("Linear issue changed during history pagination")
                connection = issue.get("history")
            if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list):
                return incomplete()
            for entry in connection["nodes"]:
                if not isinstance(entry, dict):
                    return incomplete()
                if (entry.get("toState") or {}).get("name") == state:
                    try:
                        when = datetime.fromisoformat(_text(entry.get("createdAt")).replace("Z", "+00:00"))
                    except ValueError:
                        return incomplete()
                    if when.tzinfo is None:
                        return incomplete()
                    if latest is None or when >= latest:
                        latest = when
                        actor = (entry.get("actor") or {}).get("id")
            pages += 1
            page = connection.get("pageInfo", {})
            if not isinstance(page, dict) or (
                stamp is not None and not isinstance(page.get("hasNextPage"), bool)
            ):
                return incomplete()
            cursor = None
            if page.get("hasNextPage") is True:
                cursor = page.get("endCursor")
                if not isinstance(cursor, str) or not cursor:
                    return incomplete()
                if stamp is None:
                    raise GitHubAdapterError("Linear history pagination requires an issue revision")
            if stamp is not None and (cursor is not None or pages > 1):
                self._histories[key] = _HistoryProgress(
                    stamp, cursor, pages, latest, actor, expires,
                )
                if len(self._histories) > _HISTORY_LIMIT:
                    self._histories.popitem(last=False)
        return actor if latest is not None else (node.get("creator") or {}).get("id")

    def _relations(
        self, issue_id: str, node: dict[str, Any], *,
        strict: bool = False, query: str = LINEAR_RELATIONS_QUERY,
    ) -> list[Any]:
        """Every inverse relation of the issue: the page in node, then the rest through query.
        A strict read fails on a page that is malformed or another issue's."""
        connection = node.get("inverseRelations") or {}
        found: list[Any] = []
        for page_number in range(1, LINEAR_RELATIONS_MAX_PAGES + 1):
            if strict:
                if node.get("id") != issue_id:
                    raise GitHubAdapterError("Linear returned another issue's relations")
                _linear_page(node, "inverseRelations")
            if not isinstance(connection, dict):
                raise GitHubAdapterError("Linear relations is not an object")
            found.extend(connection.get("nodes") or [])
            page = connection.get("pageInfo") or {}
            if not isinstance(page, dict) or page.get("hasNextPage") is not True:
                return found
            cursor = page.get("endCursor")
            if not isinstance(cursor, str) or not cursor or (strict and not cursor.strip()):
                raise GitHubAdapterError("Linear relations have a next page but no endCursor")
            if page_number == LINEAR_RELATIONS_MAX_PAGES:
                break
            data = self._request(query, {"issue": issue_id, "after": cursor})
            node = _linear_object(data, "issue") if strict else data.get("issue") or {}
            connection = node.get("inverseRelations")
        raise GitHubAdapterError(
            f"Linear relations have over {LINEAR_RELATIONS_MAX_PAGES} pages; not fed"
        )

    def linear_split_source(
        self, issue_id: str, plan_comment_id: str, *, plan_pr: str | None = None,
    ) -> tuple[LinearIssueSnapshot, LinearPlanSnapshot]:
        """The issue from Linear, and its plan comment from Linear or, when given, from pull request plan_pr."""
        if plan_pr is None:
            data = self._request(LINEAR_SPLIT_SOURCE_QUERY, {"issue": issue_id, "comment": plan_comment_id})
            comment = _linear_object(data, "comment")
        else:
            data = self._request(LINEAR_SPLIT_ISSUE_QUERY, {"issue": issue_id})
            comment = None
        issue = _linear_object(data, "issue")
        if issue.get("id") != issue_id:
            raise GitHubAdapterError("Linear returned a different issue")
        if comment is not None and (
            comment.get("id") != plan_comment_id or _linear_object(comment, "issue").get("id") != issue_id
        ):
            raise GitHubAdapterError("Linear returned a different plan comment")
        team = _linear_object(issue, "team")
        team_key = _linear_string(team, "key")
        identifier = _linear_string(issue, "identifier")
        if not _LINEAR_KEY.fullmatch(identifier) or identifier.rpartition("-")[0] != team_key:
            raise GitHubAdapterError("Linear issue identifier does not match its team")
        project_id = _linear_string(_linear_object(issue, "project"), "id")
        repo = self.repo_for_project.get(project_id)
        if repo is None:
            raise GitHubAdapterError("Linear issue project belongs to no configured repo")
        assignee = None if _linear_is_null(issue, "assignee") else _linear_object(issue, "assignee")
        state = _linear_object(issue, "state")
        # The issue's own head branch, not the base its children target, so the
        # snapshot's target_branch stays unset.
        _linear_optional_string(issue, "gitBranchName")
        return (
            LinearIssueSnapshot(
                repo=repo,
                issue_id=issue_id,
                identifier=identifier,
                title=_linear_string(issue, "title"),
                description=_linear_optional_string(issue, "description") or "",
                updated_at=_linear_string(issue, "updatedAt"),
                project_id=project_id,
                team_id=_linear_string(team, "id"),
                team_key=team_key,
                assignee_id=None if assignee is None else _linear_string(assignee, "id"),
                labels=tuple(_linear_string(label, "name") for label in _linear_whole_page(issue, "labels")),
                state_name=_linear_string(state, "name"),
                state_type=_linear_string(state, "type"),
                url=_linear_string(issue, "url"),
                blocked_by=_linear_blocker_keys(self._relations(issue_id, issue, strict=True)),
            ),
            self._pull_plan(repo, plan_pr, plan_comment_id) if comment is None else LinearPlanSnapshot(
                comment_id=plan_comment_id,
                plan_text=_linear_string(comment, "body"),
                author=_linear_string(_linear_object(comment, "user"), "id"),
                created_at=_linear_string(comment, "createdAt"),
                edited_at=_linear_optional_string(comment, "editedAt"),
                plan_url=_linear_string(comment, "url"),
            ),
        )

    def _pull_plan(self, repo: str, number: str, comment_id: str) -> LinearPlanSnapshot:
        comments = self.source.github.list_comments(repo, number)
        comment = next((item for item in comments if item.id == comment_id), None)
        if comment is None:
            raise GitHubAdapterError(f"{repo}#{number} has no plan comment {comment_id}")

        def iso(at: float) -> str:
            return datetime.fromtimestamp(at, timezone.utc).isoformat()

        return LinearPlanSnapshot(
            comment_id=comment_id,
            plan_text=comment.body,
            author=comment.author,
            created_at=iso(comment.created_at),
            edited_at=None if comment.edited_at is None else iso(comment.edited_at),
            plan_url=comment.url or "",
        )

    def linear_team_scope(self, team_id: str) -> LinearTeamScope:
        """The team's workflow states, and its own and the workspace's labels."""
        data = self._request(LINEAR_TEAM_SCOPE_QUERY, {"team": team_id, "labelTeam": team_id})
        team = _linear_object(data, "team")
        if team.get("id") != team_id:
            raise GitHubAdapterError("Linear returned a different team")
        labels: list[tuple[str, str]] = []
        for label in _linear_whole_page(data, "issueLabels"):
            if not _linear_is_null(label, "team") and _linear_object(label, "team").get("id") != team_id:
                raise GitHubAdapterError("Linear returned a label from another team")
            is_group = label.get("isGroup")
            if not isinstance(is_group, bool):
                raise GitHubAdapterError("Linear label isGroup is not readable")
            if not is_group:
                labels.append((_linear_string(label, "name"), _linear_string(label, "id")))
        return LinearTeamScope(
            team_id=team_id,
            states=tuple(
                (_linear_string(state, "name"), _linear_string(state, "id"), _linear_string(state, "type"))
                for state in _linear_whole_page(team, "states")
            ),
            labels=tuple(labels),
        )

    def linear_split_children(self, source_issue_id: str) -> tuple[dict[str, Any], ...]:
        """Every issue whose description carries the source's split marker, each node verbatim."""
        marker = child_marker_prefix(source_issue_id)
        found: list[dict[str, Any]] = []
        after: str | None = None
        for _ in range(LINEAR_SPLIT_CHILDREN_MAX_PAGES):
            data = self._request(LINEAR_SPLIT_CHILDREN_QUERY, {"marker": marker, "after": after})
            nodes, more = _linear_page(data, "issues")
            found.extend(nodes)
            if not more:
                return tuple(found)
            after = _linear_string(data["issues"]["pageInfo"], "endCursor")
            if not after.strip():
                raise GitHubAdapterError("Linear split children have a next page but no endCursor")
        raise GitHubAdapterError(f"Linear split children have over {LINEAR_SPLIT_CHILDREN_MAX_PAGES} pages")

    def linear_blocks(self, issue_id: str) -> tuple[str, ...]:
        """The id of every issue whose blocks relation names this one."""
        if not isinstance(issue_id, str) or not issue_id.strip():
            raise GitHubAdapterError("Linear issue id is not readable")
        data = self._request(LINEAR_BLOCKS_QUERY, {"issue": issue_id, "after": None})
        issue = _linear_object(data, "issue")
        return _linear_blocker_ids(self._relations(issue_id, issue, strict=True, query=LINEAR_BLOCKS_QUERY))

    def linear_comments(self, issue_id: str) -> list[Comment]:
        data = self._request(LINEAR_COMMENTS_QUERY, {"issue": issue_id})
        nodes = (((data.get("issue") or {}).get("comments") or {}).get("nodes")) or []
        return [
            Comment(
                id=str(node.get("id")),
                author=_text((node.get("user") or {}).get("id")),
                body=_text(node.get("body")),
                created_at=_epoch(node.get("createdAt")),
                created_at_subsecond=has_subsecond_precision(node.get("createdAt")),
            )
            for node in nodes
            if isinstance(node, dict) and isinstance(node.get("id"), str)
        ]

    def post_linear_comment(self, issue_id: str, body: str) -> str:
        data = self._request(LINEAR_COMMENT_MUTATION, {"issue": issue_id, "body": mask(body)})
        made = data.get("commentCreate") or {}
        comment = made.get("comment") or {}
        if made.get("success") is not True or not isinstance(comment.get("id"), str):
            raise GitHubAdapterError("Linear comment was not confirmed")
        return str(comment["id"])

    def create_linear_issue(
        self,
        team_id: str,
        project_id: str,
        assignee_id: str | None,
        state_id: str,
        label_ids: Sequence[str],
        title: str,
        description: str,
    ) -> dict[str, Any] | LinearWriteUnconfirmed | LinearWriteRefused:
        """Create one Linear issue and return its verbatim node or an explicit write outcome."""
        result = self._mutate(
            "issueCreate",
            LINEAR_ISSUE_CREATE_MUTATION,
            {
                "input": {
                    "teamId": team_id,
                    "projectId": project_id,
                    "assigneeId": assignee_id,
                    "stateId": state_id,
                    "labelIds": list(label_ids),
                    "title": mask(title),
                    "description": mask(description),
                }
            },
        )
        if isinstance(result, (LinearWriteUnconfirmed, LinearWriteRefused)):
            return result
        issue = result.get("issue")
        if (
            result.get("success") is not True
            or not isinstance(issue, dict)
            or not isinstance(issue.get("id"), str)
            or not issue["id"].strip()
        ):
            return LinearWriteUnconfirmed("issueCreate", "Linear issue creation was not confirmed")
        return issue

    def create_linear_blocks(
        self, blocker_id: str, blocked_id: str,
    ) -> str | LinearWriteUnconfirmed | LinearWriteRefused:
        """Make one issue block another and return the relation id or an explicit write outcome."""
        if not isinstance(blocker_id, str) or not isinstance(blocked_id, str):
            raise TypeError("blocker_id and blocked_id must be strings")
        if not blocker_id.strip() or not blocked_id.strip() or blocker_id == blocked_id:
            raise ValueError("blocker_id and blocked_id must name two different issues")
        result = self._mutate(
            "issueRelationCreate",
            LINEAR_ISSUE_RELATION_CREATE_MUTATION,
            {"issueId": blocker_id, "relatedIssueId": blocked_id},
        )
        if isinstance(result, (LinearWriteUnconfirmed, LinearWriteRefused)):
            return result
        unconfirmed = LinearWriteUnconfirmed("issueRelationCreate", "Linear blocks relation was not confirmed")
        relation = result.get("issueRelation")
        if result.get("success") is not True or not isinstance(relation, dict):
            return unconfirmed
        relation_id = relation.get("id")
        if (
            not isinstance(relation_id, str)
            or not relation_id.strip()
            or relation.get("type") != "blocks"
            or relation.get("issue") != {"id": blocker_id}
            or relation.get("relatedIssue") != {"id": blocked_id}
        ):
            return unconfirmed
        return relation_id
