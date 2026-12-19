#!/usr/bin/env python3
"""Offline readiness preview for one ticket head before another ready post (#6941).

Usage (read-only; reads one redacted JSON file and writes only to stdout):

    python3 scripts/ready_review_preview.py preview.json

It composes the ready registration timeline (lib/eval_ready_registration.py)
with the builder evidence check (lib/ready_evidence_check.py) and prints the
gaps, the next supported action and repeat-review metrics as JSON. It never
posts, dispatches or retries. Unsupported input exits 2 with one diagnostic
line on stderr. See docs/architecture/ready-review-preview.md.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import eval_ready_registration as timeline  # noqa: E402
from lib import intent_snapshot  # noqa: E402
from lib.ready_evidence_check import ReadyEvidence, RequiredReceipt, check  # noqa: E402
from lib.redact import redact  # noqa: E402

VERSION = 1
FIELDS = ("version", "repo", "ticket", "head", "now", "events", "intent", "declared", "manifest", "stored")
RECEIPT_FIELDS = ("id", "requirement_id", "kind", "use", "surface")
EVENT_TEXT = ("id", "kind", "repo", "ticket", "head", "ready", "outcome", "job", "phase", "verdict")
REVIEW_ESTABLISHED = frozenset({"queued-review", "answered-review"})
DIGEST = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
SHA256 = re.compile(r"[0-9a-f]{64}")


class PreviewInputError(ValueError):
    pass


def _mapping(value: object, what: str) -> Mapping:
    if not isinstance(value, Mapping):
        raise PreviewInputError(f"{what} must be an object")
    return value


def _list(value: object, what: str) -> list:
    if not isinstance(value, list):
        raise PreviewInputError(f"{what} must be a list")
    return value


def _strings(value: object):
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


def _declared(items: list) -> tuple[RequiredReceipt, ...]:
    declared = []
    for position, item in enumerate(items, start=1):
        item = _mapping(item, f"declared[{position}]")
        if sorted(item) != sorted(RECEIPT_FIELDS):
            raise PreviewInputError(f"declared[{position}] needs exactly the fields {', '.join(RECEIPT_FIELDS)}")
        if not all(isinstance(item[name], str) and item[name] for name in RECEIPT_FIELDS):
            raise PreviewInputError(f"declared[{position}] fields must be non-empty strings")
        if (item["kind"], item["use"], item["surface"]) not in {
            (kind, use, surface)
            for kind in ("screenshot", "test-result")
            for use in ("proof", "illustrative")
            for surface in ("visual", "backend")
        }:
            raise PreviewInputError(f"declared[{position}] has an unsupported kind, use or surface")
        declared.append(RequiredReceipt(**item))
    return tuple(declared)


def _event(position: int, event: object) -> Mapping:
    event = _mapping(event, f"events[{position}]")
    for name in EVENT_TEXT:
        if name in event and not (isinstance(event[name], str) and event[name]):
            raise PreviewInputError(f"events[{position}].{name} must be a non-empty string")
    if "at" in event and (type(event["at"]) not in (int, float)):
        raise PreviewInputError(f"events[{position}].at must be seconds")
    if "inputs" in event:
        inputs = _mapping(event["inputs"], f"events[{position}].inputs")
        if not all(value is None or isinstance(value, str) for value in inputs.values()):
            raise PreviewInputError(f"events[{position}].inputs values must be strings or null")
    return event


def _unresolved(events: list[Mapping], repo: str, ticket: str, head: str) -> list[str]:
    readies = {event["id"] for event in events if event["kind"] == "ready" and event["repo"].lower() == repo}
    return [
        event["id"]
        for event in events
        if event["kind"] in ("dispatch", "registration")
        and (event["repo"].lower(), event["ticket"], event["head"]) == (repo, ticket, head)
        and event["ready"] not in readies
    ]


def _registration(revision: timeline.Revision | None, events: list[Mapping], repo: str, unresolved: list[str]) -> dict:
    reviews = revision.reviews if revision is not None else ()
    readies = {ready.id for ready in revision.readies} if revision is not None else set()
    dispatched = sorted(
        (event for event in events
         if event["kind"] == "dispatch" and event["repo"].lower() == repo and event["ready"] in readies
         and event["outcome"] in REVIEW_ESTABLISHED),
        key=lambda event: (event["at"], timeline._id_order(event["id"])),
    )
    record = {
        "unresolved_links": unresolved,
        "pending_readies": [ready.id for ready in revision.readies if ready.outcome == "pending"] if readies else [],
        "review_dispatches": [{"ready": event["ready"], "outcome": event["outcome"]} for event in dispatched],
        "verdicts": [review.verdict for review in reviews if review.verdict is not None],
        "reviews_in_progress": [review.job for review in reviews if review.verdict is None],
    }
    if revision is None or not revision.readies:
        return {"status": "no-ready", "ready": None, "dispatch_outcomes": [], **record}
    latest = revision.readies[-1]
    outcomes = [
        event["outcome"]
        for event in events
        if event["kind"] == "dispatch" and event["repo"].lower() == repo and event["ready"] == latest.id
    ]
    return {"status": latest.outcome, "ready": latest.id, "dispatch_outcomes": outcomes, **record}


def _gaps(registration: dict, evidence: ReadyEvidence) -> list[dict]:
    gaps = [{"gap": "registration-pending", "ready": ready} for ready in registration["pending_readies"]]
    if registration["status"] == "rejected":
        gaps.append({"gap": "ready-rejected", "ready": registration["ready"],
                     "outcomes": [o for o in registration["dispatch_outcomes"] if o.startswith("rejected-")]})
    if registration["unresolved_links"]:
        gaps.append({"gap": "ready-unresolved", "links": registration["unresolved_links"]})
    gaps += [{"gap": "evidence-missing", "receipt": receipt} for receipt in evidence.missing]
    gaps += [{"gap": "evidence-unknown", "receipt": receipt} for receipt in evidence.unknown]
    return gaps


def _review_activity(registration: dict) -> str | None:
    if registration["verdicts"]:
        return (f"a review of this head returned {registration['verdicts'][-1]}; "
                "another ready at this head would be a candidate repeat review.")
    if registration["reviews_in_progress"]:
        return (f"review {', '.join(registration['reviews_in_progress'])} of this head is in progress; "
                "another ready at this head would repeat it.")
    return None


def _guidance(registration: dict, evidence: ReadyEvidence) -> dict:
    status, ready = registration["status"], registration["ready"]
    activity = _review_activity(registration)
    if status == "pending":
        return {"action": "await-registration", "post_ready": False, "next": (
            f"Ready {ready} is ready-awaiting-registration; the dispatcher rechecks it on its own. "
            "Another ready post at this head adds nothing."
            + (" Close the evidence gaps meanwhile." if evidence.missing or evidence.unknown else "")
        )}
    dispatched = registration["review_dispatches"]
    if status == "registered" and activity is None and not dispatched:
        outcomes = registration["dispatch_outcomes"]
        return {"action": "await-dispatch", "post_ready": False, "next": (
            f"Ready {ready} registered, but the dispatcher outcomes ({', '.join(outcomes) or 'none recorded'}) "
            "do not establish a review of this head. Follow that outcome; another ready at this head adds nothing."
        )}
    if status == "rejected":
        outcomes = [o for o in registration["dispatch_outcomes"] if o.startswith("rejected-")]
        return {"action": "resolve-rejection", "post_ready": False, "next": (
            f"Ready {ready} was handled as {', '.join(outcomes)} and will not be reconsidered, even if edited. "
            "Resolve that cause first; only then is a new ready post supported."
        )}
    if activity is not None:
        return {"action": "await-review", "post_ready": False, "next": activity[0].upper() + activity[1:]}
    if dispatched and dispatched[-1]["outcome"] == "answered-review":
        return {"action": "read-verdict", "post_ready": False, "next": (
            f"Ready {dispatched[-1]['ready']} was handled as answered-review: an existing verdict on this head "
            "already answers it and no review was queued. Address that verdict; another ready at this head adds nothing."
        )}
    if dispatched:
        return {"action": "await-review", "post_ready": False, "next": (
            f"Ready {dispatched[-1]['ready']} registered and the dispatcher queued its review; "
            "another ready at this head would repeat it."
        )}
    if registration["pending_readies"]:
        return {"action": "await-registration", "post_ready": False, "next": (
            f"Ready {', '.join(registration['pending_readies'])} at this head is still ready-awaiting-registration; "
            "the dispatcher rechecks it on its own, so no new ready post is proposed."
        )}
    if registration["unresolved_links"]:
        return {"action": "confirm-ready", "post_ready": False, "next": (
            f"Dispatch or registration records {', '.join(registration['unresolved_links'])} name a ready "
            "missing from the input; confirm that ready before any new post is proposed."
        )}
    if evidence.missing:
        return {"action": "attach-evidence", "post_ready": False, "next": (
            "Attach the missing builder evidence for this head: " + ", ".join(evidence.missing) + "."
        )}
    if evidence.unknown:
        return {"action": "confirm-evidence", "post_ready": False, "next": (
            "Evidence availability is unknown for " + ", ".join(evidence.unknown) + "; "
            "completeness cannot be confirmed offline, so no ready post is proposed."
        )}
    if status == "late-registration":
        return {"action": "post-ready", "post_ready": True, "next": (
            f"Ready {ready} was rejected before it registered; it is registered now, so post a new ready."
        )}
    return {"action": "post-ready", "post_ready": True, "next": "This head has no ready post yet; post one."}


def _metrics(revisions: tuple[timeline.Revision, ...], head: str, evidence: ReadyEvidence) -> dict:
    heads = []
    for revision in revisions:
        if not revision.readies and revision.head != head:
            continue
        missing = timeline.summary((revision,))["missing_telemetry"]
        heads.append({
            "head": revision.head,
            "candidate_repeat_reviews": sum(r.classification == "candidate-duplicate" for r in revision.reviews),
            "unknowns": sum(missing.values()) + (len(evidence.unknown) if revision.head == head else 0),
        })
    if head not in {item["head"] for item in heads}:
        heads.append({"head": head, "candidate_repeat_reviews": 0, "unknowns": len(evidence.unknown)})
    repeats = sum(item["candidate_repeat_reviews"] for item in heads)
    unknowns = sum(item["unknowns"] for item in heads)
    return {
        "eligible_heads": len(heads),
        "candidate_repeat_reviews": repeats,
        "unknowns": unknowns,
        "candidate_repeat_reviews_per_head": repeats / len(heads),
        "unknowns_per_head": unknowns / len(heads),
        "per_head": heads,
    }


def preview(data: object) -> dict:
    data = _mapping(data, "input")
    if type(data.get("version")) is not int or data["version"] != VERSION:
        raise PreviewInputError(f"unsupported preview version {data.get('version')!r}; this reader knows {VERSION}")
    if absent := [name for name in FIELDS if name not in data]:
        raise PreviewInputError("missing fields: " + ", ".join(absent))
    if extra := sorted(set(data) - set(FIELDS)):
        raise PreviewInputError("unsupported fields: " + ", ".join(extra))
    for name in ("repo", "ticket"):
        if not (isinstance(data[name], str) and data[name] and data[name] == data[name].strip()):
            raise PreviewInputError(f"{name} must be a non-empty string without surrounding spaces")
    if not (isinstance(data["head"], str) and timeline._FULL_HEAD.fullmatch(data["head"])):
        raise PreviewInputError("head must be a full hex revision")
    repo, ticket, head = data["repo"].lower(), data["ticket"], data["head"]
    if type(data["now"]) is not int:
        raise PreviewInputError("now must be Unix seconds")
    events = [_event(position, event) for position, event in enumerate(_list(data["events"], "events"), start=1)]
    stored = data["stored"] if data["stored"] is None else dict(_mapping(data["stored"], "stored"))
    if stored is not None and not all(isinstance(value, str) and SHA256.fullmatch(value) for value in stored.values()):
        raise PreviewInputError("stored values must be sha256 digests")
    try:
        revisions = tuple(
            revision for revision in timeline.build(events) if (revision.repo, revision.ticket) == (repo, ticket)
        )
        snapshot = intent_snapshot.read_record(_mapping(data["intent"], "intent"))
        evidence = check(
            _declared(_list(data["declared"], "declared")),
            _list(data["manifest"], "manifest"),
            snapshot=snapshot,
            head=head,
            stored=stored,
            now=data["now"],
        )
        current = next((revision for revision in revisions if revision.head == head), None)
        registration = _registration(current, events, repo, _unresolved(events, repo, ticket, head))
    except KeyError as error:
        raise PreviewInputError(f"a record is missing the field {error.args[0]!r}") from None
    except (TypeError, ValueError) as error:
        raise PreviewInputError(str(error)) from None
    return {
        "repo": repo,
        "ticket": ticket,
        "head": head,
        "registration": registration,
        "evidence": {**asdict(evidence), "complete": evidence.complete},
        "gaps": _gaps(registration, evidence),
        "guidance": _guidance(registration, evidence),
        "metrics": _metrics(revisions, head, evidence),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline readiness preview before another ready post.")
    parser.add_argument("input", type=Path, help="redacted preview JSON")
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.input.read_text(encoding="utf-8"))
        if any(not DIGEST.fullmatch(text) and redact(text) != text for text in _strings(data)):
            raise PreviewInputError("input is not redacted")
        result = preview(data)
    except (OSError, json.JSONDecodeError, PreviewInputError) as error:
        print(f"ready_review_preview: unsupported input: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
