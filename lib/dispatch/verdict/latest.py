from __future__ import annotations

from lib.dispatch.helpers import _comment_order, _is_evidence_check_approve
from lib.dispatch.types import Comment, TrackedTicket
from lib.handoff import HandoffError, parse_comment


class LatestVerdictMixin:
    def _latest_review_verdict(
        self,
        ticket: TrackedTicket,
    ) -> tuple[Comment, dict[str, str]] | None:
        latest: tuple[Comment, dict[str, str]] | None = None
        for item in sorted(ticket.comments, key=_comment_order):
            try:
                fields = parse_comment(item.body).as_dict()
            except HandoffError:
                continue
            if fields["kind"] != "verdict":
                continue
            if _is_evidence_check_approve(fields):
                continue
            if fields.get("check") == "qa-evidence" and (
                ticket.factory.qa is None or ticket.factory.qa.gate != "block"
            ):
                continue
            if not self._counted_verdict(ticket, item, fields):
                continue
            latest = (item, fields)
        return latest
