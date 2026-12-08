from __future__ import annotations

import re
from typing import NewType

from lib import handoff

FindingId = NewType("FindingId", str)
CommentId = NewType("CommentId", str)
Sha = NewType("Sha", str)
GitPath = NewType("GitPath", str)
TicketId = NewType("TicketId", str)
JobId = NewType("JobId", str)
RepoSlug = NewType("RepoSlug", str)
WorkflowState = NewType("WorkflowState", str)

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_COMMENT_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_TICKET_ID = re.compile(r"^(?:[1-9][0-9]*|[A-Za-z][A-Za-z0-9]*-[1-9][0-9]*)$")
_JOB_ID = re.compile(r"^[0-9a-f]{32}$")
_REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

__all__ = (
    "CommentId",
    "FindingId",
    "GitPath",
    "JobId",
    "RepoSlug",
    "Sha",
    "TicketId",
    "WorkflowState",
    "comment_id",
    "finding_id",
    "git_path",
    "job_id",
    "repo_slug",
    "sha",
    "ticket_id",
    "workflow_state",
)


def finding_id(text: str) -> FindingId:
    if handoff.FINDING_ID.fullmatch(text) is None:
        raise ValueError(f"bad finding id {text!r}")
    return FindingId(text)


def comment_id(text: str) -> CommentId:
    if _COMMENT_ID.fullmatch(text) is None:
        raise ValueError(f"bad comment id {text!r}")
    return CommentId(text)


def sha(text: str) -> Sha:
    if handoff.HEAD_SHA.fullmatch(text) is None:
        raise ValueError(f"bad sha {text!r}")
    return Sha(text)


def git_path(text: str) -> GitPath:
    if text == "" or text.startswith("/") or ".." in text.split("/") or _CONTROL.search(text):
        raise ValueError(f"bad git path {text!r}")
    return GitPath(text)


def ticket_id(text: str) -> TicketId:
    if _TICKET_ID.fullmatch(text) is None:
        raise ValueError(f"bad ticket id {text!r}")
    return TicketId(text)


def job_id(text: str) -> JobId:
    if _JOB_ID.fullmatch(text) is None:
        raise ValueError(f"bad job id {text!r}")
    return JobId(text)


def repo_slug(text: str) -> RepoSlug:
    if _REPO_SLUG.fullmatch(text) is None:
        raise ValueError(f"bad repo slug {text!r}")
    return RepoSlug(text)


def workflow_state(text: str) -> WorkflowState:
    if text not in handoff.STATES:
        raise ValueError(f"bad workflow state {text!r}")
    return WorkflowState(text)
