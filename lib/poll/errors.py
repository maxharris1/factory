"""Poll source errors and the JSON shape guards that raise them."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from lib.dispatch.errors_text import kept_name, redacted_fragment
from lib.dispatch.types import AlreadyDeferred
from lib.dispatcher import RetryableStateError, scrub_detail
from lib.github_actions import GitHubAdapterError


CYCLE_ERROR_DETAILS = 5
HANG_STRIKES = 2


_HTTP_STATUS = re.compile(r"(?:\(|\b)HTTP\s+([0-9]{3})\)?")


class PollSourceError(RuntimeError):
    pass


class FactoryParseError(PollSourceError):
    """factory.md was fetched but does not validate."""


class FactoryVersionError(PollSourceError):
    """factory.md asks for a newer Factory than this one."""


class PollCycleError(PollSourceError):
    scrubbed_message: str | None = None

    @classmethod
    def of(cls, errors: list[tuple[str, str, str]]) -> PollCycleError:
        counts = Counter(repo for repo, _, _ in errors)
        sources = ", ".join(
            f"{kept_name(source)} x{count}" for source, count in sorted(counts.items())
        )
        details = [
            _cycle_error_detail(repo, ticket_id, reason)
            for repo, ticket_id, reason in errors[:CYCLE_ERROR_DETAILS]
        ]
        more = len(errors) - CYCLE_ERROR_DETAILS
        if more > 0:
            details.append(f"and {more} more")
        error = cls(
            f"poll cycle recorded {len(errors)} source error(s): "
            f"{sources}; " + "; ".join(details)
        )
        error.scrubbed_message = str(error)
        return error


class GhHttpError(PollSourceError):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class _BudgetSpent(PollSourceError):
    pass


class RetryablePollSourceError(PollSourceError, RetryableStateError):
    pass


class QuotaDeferred(RetryablePollSourceError):
    pass


class HangSkipped(RetryablePollSourceError, AlreadyDeferred):
    def __init__(self, service: str) -> None:
        super().__init__(
            f"{service} skipped for the rest of this cycle after {HANG_STRIKES} timed-out reads"
        )


def _json(text: str, source: str) -> object:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise PollSourceError(f"{source} returned malformed JSON") from exc


def _json_object(text: str, source: str) -> dict[str, Any]:
    return _object(_json(text, source), source)


def _object(value: object, source: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PollSourceError(f"{source} is not an object")
    return value


def _array(value: object, source: str) -> list[object]:
    if not isinstance(value, list):
        raise PollSourceError(f"{source} is not a list")
    return value


def _positive_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise PollSourceError(f"{field} is not a positive integer")
    return value


def _status_code(value: str) -> int | None:
    found = _HTTP_STATUS.search(value)
    return int(found.group(1)) if found is not None else None


def _cycle_error_detail(repo: str, ticket_id: str, reason: str) -> str:
    where = (
        kept_name(repo) if ticket_id == "-" else f"{kept_name(repo)} ticket {kept_name(ticket_id)}"
    )
    return f"{where} {redacted_fragment(reason)}".rstrip()


def _safe_reason(exc: Exception) -> str:
    """The poll_errors text for a source error. A PollSourceError's message
    is built here from safe parts; any other error keeps its kind and gets
    its message scrubbed."""
    if isinstance(exc, PollSourceError):
        return f"PollSourceError:{str(exc)}"
    text = exc.safe_detail if isinstance(exc, GitHubAdapterError) else str(exc)
    status = _status_code(text)
    kind = type(exc).__name__ if status is None else f"{type(exc).__name__}:HTTP-{status}"
    detail = scrub_detail(text)
    return f"{kind}: {detail}" if detail else kind


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
