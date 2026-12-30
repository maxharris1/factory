"""gh argv, route and pull request helpers."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any

from lib.brief_comment import before_factory_md
from lib.dispatcher import Comment, ReviewActions
from lib.factory_md import FactoryConfig, no_ci_base
from lib.github_actions import GhResult, GitHubReviewActions, _is_read, _route
from lib.github_app_token import plain_bot, token_root_of
from lib.github_http import GitHubHttp, Tokens
from lib.handoff import HandoffError, parse_comment
from lib.orch_yml import OrchConfig
from lib.poll.errors import (
    PollSourceError,
    _array,
    _object,
    _optional_string,
    _positive_int,
    _status_code,
)


BRANCH_LOOKUPS_PER_REPO = 10


_NUMBERED_PART = re.compile(r"[^/ ]*[0-9][^/ ]*")
_BRANCH_TAIL = re.compile(r"([ /](?:heads|compare)/).+")
_REPO_ROUTE = re.compile(r"repos/([^/?]+/[^/?]+)")
_TICKET_ROUTE = re.compile(r"repos/[^/?]+/[^/?]+/(?:issues|pulls)/([0-9]+)")
_WHITESPACE = re.compile(r"\s*")


_GH_READ_SUBCOMMANDS = (("run", "view"),)
_REVIEW_ACTIONS = tuple(name for name in vars(ReviewActions) if not name.startswith("_"))


def poller_http(config: OrchConfig, environ: Mapping[str, str]) -> GitHubHttp:
    gh = GitHubReviewActions(cleared_variables=config.secret_env_names).gh
    bot = config.poller_reads_app
    app_dir = None if bot is None else token_root_of(environ) / plain_bot(bot)
    return GitHubHttp(Tokens(gh, app_dir), environ)


def _is_graphql_query(args: Sequence[str]) -> bool:
    if "graphql" not in args or "--input" in args:
        return False
    fields: list[str] = []
    for index, arg in enumerate(args):
        if arg in ("-f", "-F", "--field", "--raw-field"):
            fields.append(args[index + 1] if index + 1 < len(args) else "")
        elif arg.startswith(("--field=", "--raw-field=")):
            fields.append(arg.partition("=")[2])
        elif arg.startswith(("-f", "-F")):
            fields.append(arg[2:])
    documents = [value[len("query="):].lstrip() for value in fields if value.startswith("query=")]
    return len(documents) == 1 and documents[0].startswith(("query", "{"))


def _is_gh_read(args: Sequence[str]) -> bool:
    if tuple(args[:1]) == ("api",):
        return _is_read(args[1:]) or _is_graphql_query(args[1:])
    return tuple(args[:2]) in _GH_READ_SUBCOMMANDS


def _gh_source(argv: Sequence[str]) -> str:
    if "graphql" in argv:
        return "github-graphql"
    for index, part in enumerate(argv):
        match = _REPO_ROUTE.match(part)
        if match:
            return match.group(1).lower()
        if part == "--repo" and index + 1 < len(argv):
            return argv[index + 1].lower()
    return "github"


def _call_route(argv: Sequence[str]) -> str:
    if "api" in argv:
        route = _route(argv[argv.index("api") + 1 :])
        return _NUMBERED_PART.sub("<value>", _BRANCH_TAIL.sub(r"\1<value>", route))
    at = argv.index("gh") if "gh" in argv else -1
    return " ".join(["gh", *argv[at + 1 : at + 3]])


def _json_documents(text: str) -> Iterator[object]:
    decoder = json.JSONDecoder()
    index = _WHITESPACE.match(text).end()
    while index < len(text):
        document, index = decoder.raw_decode(text, index)
        yield document
        index = _WHITESPACE.match(text, index).end()


def _request_count(argv: Sequence[str], result: GhResult) -> int:
    if "--paginate" not in argv:
        return 1
    pages = 0
    try:
        for _ in _json_documents(result.stdout):
            pages += 1
    except json.JSONDecodeError:
        pass
    return max(1, pages + (result.returncode != 0))


def _gh_ticket(argv: Sequence[str]) -> str:
    source = _gh_source(argv)
    for part in argv:
        match = _TICKET_ROUTE.match(part)
        if match:
            return f"{source}#{match.group(1)}"
    return source


def _open_then_newest(pull: Mapping[str, Any]) -> tuple[bool, int]:
    return pull.get("state") == "open", _positive_int(pull.get("number"), "pull request number")


def _own_branch(pull: Mapping[str, Any], repo: str) -> str | None:
    """The pull request's branch when GitHub says its head is in repo. GitHub names no
    head repository once that is deleted, so an unnamed one is not taken for repo."""
    head = pull.get("head")
    head = head if isinstance(head, dict) else {}
    head_repo = head.get("repo")
    full_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
    if not isinstance(full_name, str) or full_name.lower() != repo.lower():
        return None
    return _optional_string(head.get("ref"))


def _included_response(text: str) -> tuple[int, dict[str, str], str]:
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("HTTP/"):
        return 200, {}, text
    raw_headers, separator, body = normalized.partition("\n\n")
    if not separator:
        raise PollSourceError("gh returned malformed response headers")
    lines = raw_headers.splitlines()
    status_match = re.match(r"^HTTP/\S+\s+([0-9]{3})\b", lines[0])
    if status_match is None:
        raise PollSourceError("gh returned malformed HTTP status")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if colon:
            headers[name.strip().lower()] = value.strip()
    return int(status_match.group(1)), headers, body


def _response_headers(result: GhResult) -> tuple[int | None, dict[str, str]]:
    status = _status_code(result.stderr)
    headers: dict[str, str] = dict(result.rate_headers or {})
    if result.stdout.startswith("HTTP/"):
        try:
            status, included_headers, _ = _included_response(result.stdout)
        except PollSourceError:
            pass
        else:
            headers.update(included_headers)
    return status, headers


def _open_title(pull: Mapping[str, Any]) -> str | None:
    """An open PR's title; None for a closed or merged one, which is left alone."""
    title = pull.get("title")
    return title if pull.get("state") == "open" and isinstance(title, str) else None


def _has_label(value: object, prefix: str) -> bool:
    return any(
        isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and item["name"].startswith(prefix)
        for item in _array(value, "GitHub labels")
    )


def _changed_lines(pull: Mapping[str, Any]) -> int | None:
    sizes = (pull.get("additions"), pull.get("deletions"))
    return sum(sizes) if all(type(size) is int for size in sizes) else None


def _pull_facts(pull: Mapping[str, Any], *, fresh: bool) -> dict[str, Any]:
    merged = pull.get("merged") is True
    mergeable = pull.get("mergeable")
    closed = pull.get("state") == "closed" and not merged
    return {
        "merged": merged and fresh,
        "mergeable": mergeable if isinstance(mergeable, bool) else None,
        "mergeable_state": _optional_string(pull.get("mergeable_state")),
        "closed": closed,
        "closed_at": _iso_time(pull.get("closed_at")) if closed else None,
        "draft": pull["draft"] if isinstance(pull.get("draft"), bool) else None,
        "changed_lines": _changed_lines(pull),
        "changed_files_count": pull["changed_files"] if type(pull.get("changed_files")) is int else None,
        "pr_base": _pr_base(pull),
        "pr_base_sha": _pr_base_sha(pull),
        "pr_commits": pull["commits"] if type(pull.get("commits")) is int else None,
    }


def _required_checks_for(
    factory: FactoryConfig,
    pull: Mapping[str, Any],
    *,
    main_fix: bool = False,
) -> tuple[str, ...]:
    if no_ci_base(factory, _pr_base(pull)) is not None:
        return ()
    if not main_fix or not factory.required_checks:
        return factory.ci_required_checks
    return tuple(dict.fromkeys((*factory.ci_required_checks, *factory.required_checks)))


def _pr_base(pull: Mapping[str, Any]) -> str | None:
    base = pull.get("base")
    return _optional_string(base.get("ref")) if isinstance(base, Mapping) else None


def _pr_base_sha(pull: Mapping[str, Any]) -> str | None:
    base = pull.get("base")
    return _optional_string(base.get("sha")) if isinstance(base, Mapping) else None


def _iso_time(value: object) -> float | None:
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return parsed.timestamp() if parsed is not None and parsed.tzinfo is not None else None


def _github_brief(brief: Comment | None) -> dict[str, str | None]:
    if brief is None:
        return {"brief": None, "brief_text": None, "brief_url": None}
    return {
        "brief": brief.url or brief.body.strip(),
        "brief_text": before_factory_md(parse_comment(brief.body).body).strip(),
        "brief_url": brief.url,
    }


def _brief_body(brief: Comment | None) -> str | None:
    return None if brief is None else brief.body.strip()


def _pr_head(pull: Mapping[str, Any], repo: str, number: str) -> str:
    head = _object(pull.get("head"), "GitHub pull request head").get("sha")
    if not isinstance(head, str):
        raise PollSourceError(f"{repo}#{number} has no head")
    if re.fullmatch(r"[0-9a-f]{40}", head) is None:
        raise PollSourceError(f"{repo}#{number} head {head[:40]!r} is not a full SHA")
    return head


def _latest_head(comments: Sequence[Comment]) -> str | None:
    head: str | None = None
    for comment in comments:
        try:
            fields = parse_comment(comment.body).as_dict()
        except HandoffError:
            continue
        if "head" in fields:
            head = fields["head"]
    return head


def _has_ready(comments: Sequence[Comment]) -> bool:
    for comment in comments:
        try:
            fields = parse_comment(comment.body).as_dict()
        except HandoffError:
            continue
        if fields["kind"] == "ready":
            return True
    return False
