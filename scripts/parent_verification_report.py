import argparse
import hashlib
import json
import math
import re
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.dispatch.types import Comment
from lib.evidence.criteria import ORCHESTRATOR, criteria_evidence, quoted_ticket
from lib.evidence.findings import blocking_ids, findings_evidence
from lib.evidence.receipt import EvidenceReceipt
from lib.feeder.template import parse_intake
from lib.followups import (
    _ALSO_GOAL,
    _FINDING_ID,
    _LEADING_TAG,
    _PARENT_GOAL,
    followup_findings,
    followup_marker,
    has_marker,
    slice_sections,
    split_dependencies,
    split_marker,
    split_marker_plans,
    split_parent,
    split_parts,
)
from lib.handoff import Handoff, HandoffError, matching_head, parse_comment
from lib.handoff_check import DeltaValidation, validate_handoff_delta
from lib.initiative_acceptance import intent_revision
from lib.initiative_findings import DeferredFinding, FindingSource, assess
from lib.initiative_requirements import (
    DesignAsset,
    Exclusion,
    Initiative,
    Outcome,
    ProofMethod,
    ScopeDecision,
    Slice,
)
from lib.intent_snapshot import IntentSnapshot, freeze
from lib.journeys import qa_tag
from lib.project_identity import ProjectIdentityError, normalize_repo, project_id
from lib.qa_trial_readiness import _PRIVATE_PATH, _UNGROUPED_HEX
from lib.redact import redact
from lib.split_coverage import check_coverage, claims_from_child

_EXPORT_FIELDS = {"provenance", "parent_number", "issues", "initiative", "artifacts", "followups", "combined_acceptance"}
_INITIATIVE_FIELDS = {
    "id", "version", "slices", "outcomes", "proof_methods",
    "exclusions", "design_assets", "suggestions", "removals",
}
_ARTIFACT_FIELDS = {"object_key", "content", "observed_at"}
_PROVENANCE = {"schema_version", "source_kind", "project_id", "repo", "exported_at"}
_FORBIDDEN = {
    "prompt", "raw_prompt", "system_prompt", "user_prompt", "messages", "transcript",
    "author", "login", "email", "user", "assignee", "assignees", "committer", "actor", "display_name",
}
_SECRET_FIELD = re.compile(
    r"(?:^|[-_])(?:token|secret|passw(?:or)?d|pwd|api[-_]?key|auth(?:orization)?|cookie|credentials?)$", re.I
)
_UTC = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", re.ASCII)
_INPUT_HASH = re.compile(r"(?<![\w+-])[0-9a-f]{40}(?:[0-9a-f]{24})?(?![\w+-])")
_RECEIPT_KEY_FIELD = re.compile(r'(?:^|(?<=[\s{,]))"(?:object|issue)_key"(?=\s*:\s*")')
_MIN_UTC = datetime.min.replace(tzinfo=UTC)
_ABSENCE_GAPS = {"absent-artifact", "missing-proof", "unresolved-receipt", "no-ready", "no-qa"}


class Refused(Exception):
    pass


def _unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise Refused("duplicate-field")
    return record


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise Refused("invalid-export")
    return number


def _entries(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key, child
            yield from _entries(child)
    elif isinstance(value, list):
        for child in value:
            yield "", child
            yield from _entries(child)


def _check_timestamp(value) -> datetime:
    if not isinstance(value, str) or not _UTC.fullmatch(value):
        raise Refused("invalid-timestamp")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise Refused("invalid-timestamp") from None


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _validate_export_shape(export):
    if not isinstance(export, dict) or export.keys() - _EXPORT_FIELDS:
        raise Refused("invalid-export")
    parent, issues, source = export.get("parent_number"), export.get("issues"), export.get("provenance")
    if not _positive_int(parent):
        raise Refused("invalid-export")
    if not isinstance(issues, list) or not all(isinstance(issue, dict) for issue in issues):
        raise Refused("invalid-export")
    if not isinstance(source, dict) or source.keys() != _PROVENANCE:
        raise Refused("invalid-export")
    if type(source["schema_version"]) is not int or source["schema_version"] != 1:
        raise Refused("schema-version")
    if source["source_kind"] not in ("synthetic-fixture", "redacted-tracker-export"):
        raise Refused("invalid-export")
    try:
        return project_id(source["project_id"]), normalize_repo(source["repo"])
    except ProjectIdentityError:
        raise Refused("invalid-export") from None


def _check_project(export, expected, repo):
    try:
        for key, value in _entries(export):
            if key == "project_id" and value != expected:
                raise Refused("project-mismatch")
            if key == "repo" and normalize_repo(value) != repo:
                raise Refused("project-mismatch")
    except ProjectIdentityError:
        raise Refused("project-mismatch") from None


def _unsafe(text: str) -> bool:
    return bool(_PRIVATE_PATH.search(text) or _UNGROUPED_HEX.search(text)) or redact(text) != text


def _check_input(export):
    for key, value in _entries(export):
        if key.casefold() in _FORBIDDEN:
            raise Refused("forbidden-field")
        if _SECRET_FIELD.search(key):
            raise Refused("unsafe-input")
        if _unsafe(_INPUT_HASH.sub("hash0000", key)):
            raise Refused("unsafe-input")
        if isinstance(value, str):
            text = _RECEIPT_KEY_FIELD.sub('"receipt_ref"', _INPUT_HASH.sub("hash0000", value))
            if _unsafe(text):
                raise Refused("unsafe-input")


def load_export(text: str, *, project: str | None = None) -> dict:
    try:
        export = json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_finite, parse_float=_finite)
        expected, repo = _validate_export_shape(export)
        for key, value in _entries(export):
            if key.endswith("_at"):
                _check_timestamp(value)
        if project is not None and project != expected:
            raise Refused("project-mismatch")
        _check_project(export, expected, repo)
        _check_input(export)
    except (ValueError, RecursionError):
        raise Refused("invalid-export") from None
    return export


def input_digest(export: dict) -> str:
    canonical = json.dumps(export, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).digest().hex(":", 8)


def apply_as_of(export: dict, as_of: str) -> tuple[dict, int]:
    cutoff = _check_timestamp(as_of)
    if cutoff > datetime.fromisoformat(export["provenance"]["exported_at"]):
        raise Refused("as-of-after-export")
    excluded = 0

    def later(record, key):
        return key in record and datetime.fromisoformat(record[key]) > cutoff

    def visit(value):
        nonlocal excluded
        if isinstance(value, list):
            kept = []
            for item in value:
                if isinstance(item, dict) and (later(item, "created_at") or later(item, "observed_at")):
                    excluded += 1
                else:
                    kept.append(visit(item))
            return kept
        if isinstance(value, dict):
            record = {key: visit(child) for key, child in value.items()}
            if later(value, "closed_at"):
                record.update(state="open", reason=None, closed_at=None)
                excluded += 1
            if later(value, "merged_at"):
                record["merged_at"] = None
                excluded += 1
            return record
        return value

    return visit(export), excluded


def _seq(value: object) -> list:
    if not isinstance(value, list):
        raise TypeError("expected list")
    return value


def _records(value: object, cls):
    items = _seq(value)
    if not all(isinstance(item, dict) for item in items):
        raise TypeError("expected objects")
    return tuple(cls(**item) for item in items)


def _parse_outcome(item: object) -> Outcome:
    if not isinstance(item, dict):
        raise TypeError("expected object")
    fields = dict(item)
    fields["proof_ids"] = tuple(_seq(fields["proof_ids"]))
    if "asset_ids" in fields:
        fields["asset_ids"] = tuple(_seq(fields["asset_ids"]))
    return Outcome(**fields)


def _parse_initiative(raw: object) -> Initiative | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.keys() - _INITIATIVE_FIELDS:
        raise Refused("invalid-export")
    try:
        suggestions = _seq(raw.get("suggestions", []))
        if not all(isinstance(item, str) for item in suggestions):
            raise TypeError("expected string suggestions")
        return Initiative(
            id=raw["id"],
            version=raw["version"],
            slices=_records(raw["slices"], Slice),
            outcomes=tuple(_parse_outcome(item) for item in _seq(raw["outcomes"])),
            proof_methods=_records(raw["proof_methods"], ProofMethod),
            exclusions=_records(raw.get("exclusions", []), Exclusion),
            design_assets=_records(raw.get("design_assets", []), DesignAsset),
            suggestions=tuple(suggestions),
            removals=_records(raw.get("removals", []), ScopeDecision),
        )
    except (KeyError, TypeError, ValueError):
        raise Refused("invalid-export") from None


def _check_metadata(issue: dict) -> None:
    pr = issue.get("pr")
    if pr is not None:
        if not isinstance(pr, dict) or pr.keys() - {"number", "merged_at"} or not _positive_int(pr.get("number")):
            raise Refused("invalid-export")
        if pr.get("merged_at") is not None and not isinstance(pr["merged_at"], str):
            raise Refused("invalid-export")
    slice_id = issue.get("slice_id")
    if slice_id is not None and (not isinstance(slice_id, str) or not slice_id.strip()):
        raise Refused("invalid-export")


def _index_issues(export: dict) -> tuple[dict[int, dict], dict[int, str]]:
    by_number: dict[int, dict] = {}
    bodies: dict[int, str] = {}
    for issue in export["issues"]:
        number = issue.get("number")
        if not _positive_int(number) or number in by_number:
            raise Refused("invalid-export")
        _check_metadata(issue)
        body = issue.get("body")
        if body is None:
            body = ""
        elif not isinstance(body, str):
            raise Refused("invalid-export")
        comments = issue.get("comments", [])
        if not isinstance(comments, list) or not all(isinstance(item, dict) for item in comments):
            raise Refused("invalid-export")
        for comment in comments:
            cid = comment.get("id")
            if cid is not None and type(cid) is not int and not isinstance(cid, str):
                raise Refused("invalid-export")
            cbody = comment.get("body")
            if cbody is not None and not isinstance(cbody, str):
                raise Refused("invalid-export")
            pr_number = comment.get("pr_number")
            if pr_number is not None and not _positive_int(pr_number):
                raise Refused("invalid-export")
            base = comment.get("base")
            if base is not None and (not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}", base)):
                raise Refused("invalid-export")
        by_number[number] = issue
        bodies[number] = body
    if export["parent_number"] not in by_number:
        raise Refused("invalid-export")
    return by_number, bodies


def _split_tree(parent_number: int, bodies: dict[int, str]) -> tuple[int, dict[int, int | None], dict[int, int]]:
    parent_of = {number: split_parent(body) for number, body in bodies.items()}
    chains: dict[int, list[int]] = {}
    for number in bodies:
        chain = [number]
        seen = {number}
        cur = number
        while (parent := parent_of[cur]) is not None:
            if parent in seen:
                raise Refused("invalid-export")
            if parent not in bodies:
                break
            seen.add(parent)
            chain.append(parent)
            cur = parent
        chains[number] = chain
    root = chains[parent_number][-1]
    depths = {number: len(chain) - 1 for number, chain in chains.items() if chain[-1] == root}
    return root, parent_of, depths


def _artifact_store(export: dict) -> dict[str, bytes]:
    records = export.get("artifacts", [])
    if not isinstance(records, list):
        raise Refused("invalid-export")
    store: dict[str, bytes] = {}
    for record in records:
        if not isinstance(record, dict) or record.keys() - _ARTIFACT_FIELDS:
            raise Refused("invalid-export")
        key, content = record.get("object_key"), record.get("content")
        if not isinstance(key, str) or not key.strip() or key in store or not isinstance(content, str):
            raise Refused("invalid-export")
        store[key] = content.encode()
    return store


def _comment_order(comment: dict) -> tuple:
    created = comment.get("created_at")
    cid = str(comment["id"])
    stamp = datetime.fromisoformat(created) if isinstance(created, str) else _MIN_UTC
    if cid.isascii() and cid.isdigit():
        return created is None, stamp, 0, int(cid)
    return created is None, stamp, 1, cid


def _comment_source(number: int, comment: dict, cid: str) -> str:
    pr = comment.get("pr_number")
    return f"pr#{pr}#comment-{cid}" if pr is not None else f"issue#{number}#comment-{cid}"


def _handoff_comments(issue: dict, kind: str) -> list[tuple[str, dict, Handoff]]:
    found = []
    for comment in issue.get("comments", []):
        cid = comment.get("id")
        if cid is None or (isinstance(cid, str) and not cid.strip()):
            continue
        try:
            handoff = parse_comment(comment.get("body") or "")
        except HandoffError:
            continue
        if handoff.as_dict().get("kind") == kind:
            found.append((str(cid), comment, handoff))
    found.sort(key=lambda item: _comment_order(item[1]))
    return found


def _intent_snapshot(number: int, issue: dict, body: str) -> IntentSnapshot:
    brief = None
    for cid, comment, handoff in reversed(_handoff_comments(issue, "brief")):
        fields = handoff.as_dict()
        if fields.get("from") == ORCHESTRATOR and fields.get("role") == "orchestrator":
            brief = Comment(cid, "", comment["body"], 0.0)
            break
    evidence = criteria_evidence(
        issue_key=f"#{number}",
        issue_url=None,
        brief=brief,
        issue_body=body,
        pr_body=None,
        ready_starts_review=False,
        limit=sys.maxsize,
        whole=True,
    )
    source_body = quoted_ticket(parse_comment(brief.body).body) if evidence.source == "brief" else body
    return freeze(evidence, exclusions=parse_intake(source_body, ()).out_of_scope)


def _plan_gaps(fields: dict[str, str]) -> list[str]:
    if fields["ac"] == "met":
        return []
    return [f"unmet:{fields['unsat']}"] if "unsat" in fields else ["ac-unmet"]


def _group_hex(value: str) -> str:
    rem = len(value) % 16
    chunks = [value[:rem]] if rem else []
    chunks += [value[idx:idx + 16] for idx in range(rem, len(value), 16)]
    return ":".join(chunks)


def _ready_evidence(gaps: list[str]) -> str:
    if not gaps:
        return "verified"
    if all(gap in _ABSENCE_GAPS or gap.startswith("missing-receipt:") for gap in gaps):
        return "missing"
    return "failed"


def _issue_key_mismatch(validation: DeltaValidation) -> bool:
    return any(diag.field.endswith(".issue_key") for diag in validation.diagnostics)


def _validate_ready(number: int, body: str, snapshot: IntentSnapshot, **kwargs) -> DeltaValidation:
    validation = validate_handoff_delta(body, snapshot=snapshot, **kwargs)
    if not _issue_key_mismatch(validation):
        return validation
    slice_keyed = validate_handoff_delta(body, snapshot=replace(snapshot, issue_key=str(number)), **kwargs)
    return validation if _issue_key_mismatch(slice_keyed) else slice_keyed


def _ready_steps(
    number: int,
    readies: list[tuple[str, dict, Handoff]],
    snapshot: IntentSnapshot,
    store: dict[str, bytes],
    now: int,
) -> list[dict]:
    known: dict[tuple[str, str], EvidenceReceipt] = {}
    steps: list[dict] = []
    for idx, (cid, comment, handoff) in enumerate(readies):
        fields = handoff.as_dict()
        validation = _validate_ready(
            number, handoff.body, snapshot, head=fields["head"], fetch=store.get, now=now,
            known_receipts=tuple(known.values()),
        )
        for check in validation.verified_receipts:
            if check.receipt is not None:
                known[(check.receipt.object_key, check.receipt.requirement_id)] = check.receipt
        revisions = {"intent": snapshot.revision, "head": _group_hex(fields["head"])}
        source = _comment_source(number, comment, cid)
        if idx < len(readies) - 1:
            steps.append(_step("ready", number, source, revisions, fields.get("role"), [], evidence="n/a"))
            continue
        verified_ids = {check.requirement.id for check in validation.verified_receipts if check.requirement is not None}
        missing = {
            f"missing-receipt:{req.id}"
            for req in snapshot.requirements
            if req.owner == "review" and qa_tag(req.outcome) is None and req.id not in verified_ids
        }
        gaps = sorted({diag.code for diag in validation.diagnostics} | missing)
        steps.append(_step("ready", number, source, revisions, fields.get("role"), gaps, evidence=_ready_evidence(gaps)))
    return steps


def _verdict_steps(
    number: int,
    verdicts: list[tuple[str, dict, Handoff]],
    snapshot: IntentSnapshot,
    latest_ready_head: str | None,
) -> list[dict]:
    reviewers: set[str] = set()
    bases: dict[int, str] = {}
    counted: dict[int, Comment] = {}
    max_round = 0
    for order, (cid, comment, handoff) in enumerate(verdicts):
        fields = handoff.as_dict()
        if fields.get("role") != "reviewer" or "from" not in fields or "round" not in fields:
            continue
        sender = fields["from"]
        reviewers.add(sender)
        round_number = int(fields["round"].split("/", 1)[0])
        max_round = max(max_round, round_number)
        if comment.get("base") is not None:
            bases[round_number] = comment["base"]
        counted[order] = Comment(cid, sender, comment["body"], created_at=float(order), url=str(order))

    review = findings_evidence(
        comments=list(counted.values()),
        trusted_logins={"github": {sender: frozenset({sender}) for sender in reviewers}},
        reviewers=reviewers, current_round=max_round + 1, bases=bases,
    )
    steps = []
    for order, (cid, comment, handoff) in enumerate(verdicts):
        fields = handoff.as_dict()
        revisions = {"intent": snapshot.revision}
        if "head" in fields:
            revisions["head"] = _group_hex(fields["head"])
        final = review.verdict_url == str(order)
        base = comment.get("base") or (review.reviewed_base if final else None)
        if base:
            revisions["base"] = _group_hex(base)
        gaps: set[str] = set()
        evidence = "n/a"
        if order not in counted:
            gaps = {"verdict-uncounted", *blocking_ids(handoff.body)}
            evidence = "failed"
        elif final:
            gaps = {finding.id for finding in review.findings} | blocking_ids(handoff.body)
            if fields["verdict"] == "APPROVE":
                if latest_ready_head and matching_head(review.reviewed_head or "", latest_ready_head) is None:
                    gaps.add("stale-verdict")
            elif not gaps:
                gaps.add(f"verdict-{fields['verdict'].lower()}")
            evidence = "failed" if gaps else "verified"
        source = _comment_source(number, comment, cid)
        steps.append(_step("verdict", number, source, revisions, fields.get("role"), sorted(gaps), evidence))
    return steps


def _requires_qa(snapshot: IntentSnapshot) -> bool:
    return any(req.owner == "qa" or qa_tag(req.outcome) is not None for req in snapshot.requirements)


def _qa_steps(
    number: int,
    qas: list[tuple[str, dict, Handoff]],
    snapshot: IntentSnapshot,
    latest_ready_head: str | None,
    requires_qa: bool,
    is_split_parent: bool,
) -> list[dict]:
    if not qas:
        if requires_qa and not is_split_parent:
            return [_step("qa", number, f"issue#{number}", {"intent": snapshot.revision}, "qa", ["no-qa"])]
        return []
    steps: list[dict] = []
    for idx, (cid, comment, handoff) in enumerate(qas):
        fields = handoff.as_dict()
        revisions = {"intent": snapshot.revision, "head": _group_hex(fields["head"])}
        source = _comment_source(number, comment, cid)
        if idx < len(qas) - 1:
            steps.append(_step("qa", number, source, revisions, "qa", [], evidence="n/a"))
            continue
        gaps: set[str] = set()
        if fields["result"] != "PASS":
            gaps.add(f"qa-{fields['result'].lower()}")
        if "cause" in fields:
            gaps.add(f"qa-cause:{fields['cause']}")
        if latest_ready_head and matching_head(fields["head"], latest_ready_head) is None:
            gaps.add("stale-qa")
        steps.append(_step("qa", number, source, revisions, "qa", sorted(gaps), "failed" if gaps else "verified"))
    return steps


def _bound_followups(
    export: dict, initiative: Initiative | None, verdict_prs: dict[str, tuple[int, int | None]],
) -> set[tuple[str, str]]:
    provenance = export["provenance"]
    defaults = {"project_id": provenance["project_id"]}
    if initiative:
        defaults.update(initiative_id=initiative.id, intent_revision=intent_revision(initiative))
    seen = set()
    candidates = []
    try:
        for record in _seq(export.get("followups", [])):
            if not isinstance(record, dict):
                raise Refused("invalid-export")
            fields = defaults | record
            fields.pop("created_at", None)
            fields.pop("observed_at", None)
            cid = fields.pop("verdict_comment_id")
            if _positive_int(cid):
                cid = str(cid)
            if not isinstance(cid, str):
                raise Refused("invalid-export")
            issue_number, verdict_pr = verdict_prs.get(cid, (None, None))
            source = FindingSource(
                repo=fields.pop("repo", provenance["repo"]),
                pr=fields.pop("pr", verdict_pr or issue_number),
                verdict_comment_id=cid,
                finding_id=fields.pop("finding_id"),
            )
            if not all(isinstance(value, str) for value in fields.values()):
                raise Refused("invalid-export")
            finding = DeferredFinding(source, **fields)
            key = cid, source.finding_id
            if key in seen:
                raise Refused("invalid-export")
            seen.add(key)
            if verdict_pr is not None and source.pr != verdict_pr:
                continue
            if initiative and finding.initiative_id == initiative.id:
                candidates.append(finding)
    except (KeyError, TypeError, ValueError):
        raise Refused("invalid-export") from None
    if not initiative:
        return set()
    return {
        (result.finding.source.verdict_comment_id, result.finding.source.finding_id)
        for result in assess(initiative, provenance["project_id"], candidates, exposures=())
        if not result.missing
    }


def _followup_source(by_number: dict[int, dict], cid: str, verdict: dict) -> str | None:
    marker = followup_marker(cid)
    for number, issue in sorted(by_number.items()):
        if has_marker(issue.get("body"), marker):
            return f"issue#{number}"
        for comment in issue.get("comments", []):
            comment_id = comment.get("id")
            if comment is verdict or comment_id is None or not str(comment_id).strip():
                continue
            if has_marker(comment.get("body"), marker):
                return _comment_source(number, comment, str(comment_id))
    return None


def _followup_gaps(items: tuple[str, ...], cid: str, bound: set[tuple[str, str]]) -> set[str]:
    gaps = set()
    for item in items:
        match = _FINDING_ID.match(_LEADING_TAG.sub("", item, count=1).lstrip())
        if not match:
            gaps.add("followup-unbound")
            continue
        finding_id = match.group(1).lower()
        if (cid, finding_id) not in bound:
            gaps.add(f"followup-unbound:{finding_id}")
    return gaps


def _match_part(body: str, plan_id: str, part_count: int) -> int | None:
    lines = {line.strip() for line in body.splitlines()}
    matched = [idx for idx in range(1, part_count + 1) if split_marker(plan_id, idx) in lines]
    return matched[0] if len(matched) == 1 else None


def _coverage_gaps(initiative: Initiative | None, ordered: list[int], root: int, bodies: dict[int, str]) -> list[str]:
    if initiative is None:
        return ["no-initiative"]
    slices_by_ticket: dict[str, list[Slice]] = {}
    for item in initiative.slices:
        slices_by_ticket.setdefault(item.ticket, []).append(item)
    claims = [
        claim
        for number in ordered
        if number != root
        for item in slices_by_ticket.get(str(number), ())
        for claim in claims_from_child(item.id, bodies[number])
    ]
    coverage = check_coverage(initiative, claims)
    return sorted(
        [f"missing:{oid}" for oid in coverage.missing]
        + [f"unassigned:{oid}" for oid in coverage.unassigned]
        + [f"unknown:{uid}" for uid in coverage.unknown]
        + [f"downgraded:{oid}" for oid, _ in coverage.downgraded]
        + [f"invalid-deferral:{oid}" for oid in coverage.invalid_deferrals]
    )


def _step(
    stage: str,
    issue: int,
    source: str,
    revisions: dict[str, str],
    role: str | None,
    gaps: list[str],
    evidence: str | None = None,
) -> dict:
    return {
        "stage": stage,
        "issue": issue,
        "source": source,
        "revisions": revisions,
        "role": role,
        "evidence": evidence or ("verified" if not gaps else "missing"),
        "gaps": gaps,
    }


def _valid_promise_source(
    number: int,
    source: int,
    label: str,
    root: int,
    parent_of: dict[int, int | None],
    parent_goals: dict[int, str],
    goals: dict[int, tuple[str, ...]],
) -> bool:
    if source == root:
        return True
    root_goal = goals[root]
    if not root_goal or label not in ("Goal", f"Goal{_ALSO_GOAL}"):
        return False
    cur = parent_of[number]
    found = False
    while cur is not None and cur != root:
        if cur == source:
            found = True
        if found and (parent_goals[cur] or goals[cur] != root_goal):
            return False
        cur = parent_of[cur]
    return found


def replay(export: dict, *, now: int | None = None) -> dict:
    if now is None:
        now = int(datetime.fromisoformat(export["provenance"]["exported_at"]).timestamp())
    initiative = _parse_initiative(export.get("initiative"))
    init_rev = None if initiative is None else bytes.fromhex(initiative.intent_digest).hex(":", 8)
    by_number, bodies = _index_issues(export)
    store = _artifact_store(export)
    parent_number = export["parent_number"]
    root, parent_of, depths = _split_tree(parent_number, bodies)

    tree_issues = list(depths)
    intakes = {number: parse_intake(bodies[number], ()) for number in tree_issues}
    snapshots = {number: _intent_snapshot(number, by_number[number], bodies[number]) for number in tree_issues}
    intent_revs = {number: snapshot.revision for number, snapshot in snapshots.items()}
    plans_by_issue = {number: _handoff_comments(by_number[number], "plan") for number in tree_issues}
    verdicts_by_issue = {number: _handoff_comments(issue, "verdict") for number, issue in by_number.items()}
    verdict_prs = {
        cid: (number, comment.get("pr_number") or (by_number[number].get("pr") or {}).get("number"))
        for number, verdicts in verdicts_by_issue.items()
        for cid, comment, _ in verdicts
    }
    bound = _bound_followups(export, initiative, verdict_prs)
    split_parents = {parent_of[number] for number in tree_issues if number != root}
    plan_lookup = {
        number: {cid: (comment, plan) for cid, comment, plan in plans}
        for number, plans in plans_by_issue.items()
    }
    parts_by_plan: dict[tuple[int, str], tuple] = {}
    deps_by_plan: dict[tuple[int, str], tuple[tuple[int, ...], ...]] = {}
    plan_for: dict[int, tuple[str, dict, Handoff] | None] = {}
    part_for: dict[int, int | None] = {root: None}
    siblings_by_part: dict[tuple[int, str], dict[int, list[int]]] = {}

    for number in tree_issues:
        if number == root:
            continue
        parent = parent_of[number]
        matched = sorted(pid for pid in split_marker_plans(bodies[number]) if pid in plan_lookup[parent])
        if not matched:
            plan_for[number] = None
            part_for[number] = None
            continue
        plan_id = matched[0]
        plan_comment, plan = plan_lookup[parent][plan_id]
        plan_for[number] = (plan_id, plan_comment, plan)
        key = (parent, plan_id)
        if key not in parts_by_plan:
            parts = split_parts(plan.body)
            parts_by_plan[key] = parts
            deps_by_plan[key] = split_dependencies(parts)
        part_number = _match_part(bodies[number], plan_id, len(parts_by_plan[key]))
        part_for[number] = part_number
        if part_number is not None:
            siblings_by_part.setdefault(key, {}).setdefault(part_number, []).append(number)

    ordered = sorted(tree_issues, key=lambda n: (depths[n], part_for[n] is None, part_for[n] or 0, n))
    root_split_gaps = _coverage_gaps(initiative, ordered, root, bodies)
    goals = {number: intakes[number].goal for number in tree_issues}
    root_goal = goals[root]
    parent_goals = {
        number: dict(slice_sections(bodies[number], ("Parent goal",))).get("Parent goal", "")
        for number in tree_issues
    }

    steps: list[dict] = []
    for number in ordered:
        intake_gaps = sorted({defect.code for defect in intakes[number].defects})
        steps.append(_step("intake", number, f"issue#{number}", {"intent": intent_revs[number]}, "ticket", intake_gaps))

        split_revs = {"intent": intent_revs[number]}
        if init_rev is not None:
            split_revs["initiative"] = init_rev
        if number == root:
            steps.append(_step("split", number, f"issue#{root}", split_revs, None, root_split_gaps))
        else:
            parent = parent_of[number]
            matched_plan = plan_for[number]
            gaps: list[str] = []
            if matched_plan is None:
                source, role = f"issue#{number}", None
                gaps.append("split-plan-missing")
            else:
                plan_id, plan_comment, plan = matched_plan
                source = _comment_source(parent, plan_comment, plan_id)
                role = plan.as_dict().get("role")
                part_number = part_for[number]
                if part_number is None:
                    gaps.append("split-part-missing")
                else:
                    key = (parent, plan_id)
                    expected_refs = deps_by_plan[key][part_number - 1]
                    siblings = siblings_by_part.get(key, {})
                    if all(len(siblings.get(ref, ())) == 1 for ref in expected_refs):
                        expected_depends = ", ".join(f"#{siblings[ref][0]}" for ref in expected_refs) or "none"
                        if intakes[number].depends_on != expected_depends:
                            gaps.append("split-order")
                    else:
                        gaps.append("split-order")

            parent_goal = parent_goals[number]
            carried = _PARENT_GOAL.fullmatch(parent_goal) if parent_goal else None
            if carried is not None:
                if not _valid_promise_source(
                    number, int(carried.group("source")), carried.group("label"), root, parent_of, parent_goals, goals
                ):
                    gaps.append("promise-source-mismatch")
            elif not (not parent_goal and root_goal and goals[number] == root_goal):
                gaps.append("promise-dropped")

            steps.append(_step("split", number, source, split_revs, role, sorted(set(gaps))))

        for cid, comment, plan in plans_by_issue[number]:
            fields = plan.as_dict()
            plan_revs = {"intent": intent_revs[number]}
            source = _comment_source(number, comment, cid)
            steps.append(_step("plan", number, source, plan_revs, fields.get("role"), _plan_gaps(fields)))

        readies = _handoff_comments(by_number[number], "ready")
        verdicts = verdicts_by_issue[number]
        intent = {"intent": intent_revs[number]}
        if not readies and number not in split_parents:
            steps.append(_step("ready", number, f"issue#{number}", intent, None, ["no-ready"]))
        latest_head = readies[-1][2].as_dict()["head"] if readies else None
        ready_steps = _ready_steps(number, readies, snapshots[number], store, now)
        verdict_steps = _verdict_steps(number, verdicts, snapshots[number], latest_head)
        timeline = [*zip(readies, ready_steps, strict=True), *zip(verdicts, verdict_steps, strict=True)]
        timeline.sort(key=lambda item: _comment_order(item[0][1]))
        for (cid, comment, handoff), step in timeline:
            steps.append(step)
            if step["stage"] != "verdict" or "verdict-uncounted" in step["gaps"]:
                continue
            items = followup_findings(handoff.body)
            if not items:
                continue
            source = _followup_source(by_number, cid, comment)
            missing = _followup_gaps(items, cid, bound)
            if source is None:
                missing.add("followup-unfiled")
            steps.append(_step("followup", number, source or step["source"], split_revs, step["role"], sorted(missing)))
        if not verdicts and number not in split_parents:
            steps.append(_step("verdict", number, f"issue#{number}", intent, None, ["no-verdict"]))
        steps.extend(
            _qa_steps(
                number,
                _handoff_comments(by_number[number], "qa"),
                snapshots[number],
                latest_head,
                _requires_qa(snapshots[number]),
                number in split_parents,
            )
        )

    first_gap = next((idx for idx, step in enumerate(steps) if step["gaps"]), None)
    return {"parent": parent_number, "promise": f"issue#{root}", "steps": steps, "first_gap": first_gap}


def build_report(export: dict, as_of: str | None = None) -> dict:
    if as_of is None:
        as_of = export["provenance"]["exported_at"]
    digest = input_digest(export)
    filtered, excluded = apply_as_of(export, as_of)
    provenance = {
        **filtered["provenance"],
        "as_of": as_of,
        "as_of_excluded": excluded,
        "input_digest": digest,
        "mode": "offline-read-only",
    }
    now = int(datetime.fromisoformat(as_of).timestamp())
    return {"provenance": provenance, "trace": replay(filtered, now=now)}


def check_output(text: str) -> None:
    if _unsafe(text):
        raise Refused("unsafe-output")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a frozen parent verification export offline.")
    parser.add_argument("--export", type=Path, required=True, help="redacted v1 project export JSON")
    parser.add_argument("--project", required=True, help="expected project ID")
    parser.add_argument("--as-of", help="inclusive UTC cutoff (defaults to exported_at)")
    parser.add_argument("--digest", help="expected colon-grouped input digest")
    args = parser.parse_args(argv)
    try:
        try:
            text = args.export.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise Refused("unreadable") from None
        export = load_export(text, project=args.project)
        result = build_report(export, as_of=args.as_of)
        if args.digest is not None and args.digest != result["provenance"]["input_digest"]:
            raise Refused("digest-mismatch")
        out = json.dumps(result, sort_keys=True, indent=2, allow_nan=False)
        check_output(out)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
