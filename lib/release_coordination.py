import hashlib
import hmac
import json
import re
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from typing import ClassVar, Literal, Protocol, cast, get_args

from lib.artifact_store import scan_public_text
from lib.contract_packet import PacketRefused, PrivateEvidenceRecord, check_binding
from lib.correction_gate import (
    CorrectionDecision, CorrectionDiff, CorrectionGateReason, CorrectionPairing, CorrectionRefused,
    PreparedCorrection, correction_blocker_waits,
)
from lib.factory_md import FactoryConfig
from lib.feeder.gates import assignee_allowed, gate_lines, github_intake_label, intake_trusted
from lib.feeder.runner import validate_linear_branch
from lib.feeder.template import IntakeIssue, IntakeTemplate, parse_intake
from lib.feeder_gates import GateLines, Ref, RefStatus, Tracker, Wait, blocker_waits
from lib.orch_yml import OrchConfig, Project
from lib.project_identity import InvalidRepoError, normalize_repo
from lib.verified_dependency import (
    ReasonCode as DependencyReasonCode, VerifiedDependencyEvidence, VerifiedDependencyPolicy,
    VerifiedDependencyResult, evaluate_blocker_waits, is_full_sha, is_sha256_digest,
)

CoordinationReasonCode = Literal[
    "pin-missing", "pin-unsatisfied", "pin-stale", "binding-refused", "source-mismatch",
]
COORDINATION_REASON_CODES = frozenset(get_args(CoordinationReasonCode))
SideStatus = Literal["ready", "waits"]
BlockerReasonCode = Literal[
    "blocker-open", "blocker-cycle", "blocker-closed", "blocker-missing", "blocker-unreadable",
]
NativeRuleReasonCode = Literal[
    "coordination-unauthorized", "tracker-mismatch", "repo-mismatch", "invalid-ticket-key", "intake-disabled",
    "untrusted-actor", "missing-intake-label", "wrong-linear-project", "disallowed-assignee", "missing-linear-id",
    "invalid-branch", "in-backlog",
]
PreviewReasonCode = (
    CoordinationReasonCode | DependencyReasonCode | BlockerReasonCode | NativeRuleReasonCode | CorrectionGateReason
)
PREVIEW_REASON_CODES = frozenset(code for codes in get_args(PreviewReasonCode) for code in get_args(codes))
IntakeAction = Literal["open_branch", "open_draft_pr", "post_brief", "post_go"]
IntakeReasonCode = Literal["preview-mismatch", "preview-waits", "changed-since-preview"]
LedgerState = Literal["intended", "acknowledged"]
NativeState = Literal["present", "absent", "unknown"]
ReconcileDecision = Literal[
    "allow_submit", "applied", "refused", "acknowledged", "suppress_duplicate", "suppress_ambiguous", "needs_operator",
]
_NOT_ATOMIC = "Each tracker is written separately; no cross-service write is atomic."
_TICKET_KEY = {"linear": re.compile(r"[A-Za-z][A-Za-z0-9]*-[1-9][0-9]*"), "github": re.compile(r"[1-9][0-9]*")}
_GATE_TICKET_KEY = {"github": re.compile(r"[1-9][0-9]*"), "linear": re.compile(r"[A-Za-z][A-Za-z0-9]{0,9}-[1-9][0-9]*")}
_STALE_PIN_CODES = frozenset({"stale-read", "stale-evidence", "moved-head", "moved-base"})


class CoordinationRefused(ValueError):
    """A refusal that carries only a fixed reason code, never a source detail."""

    def __init__(self, reason: CoordinationReasonCode) -> None:
        super().__init__(reason)
        self.reason = reason
        self.__suppress_context__ = True


@dataclass(frozen=True)
class TrustedSource:
    repo: str = field(repr=False)
    revision: str = field(repr=False)


def _normalized(repo: str) -> str | None:
    try:
        return normalize_repo(repo)
    except InvalidRepoError:
        return None


def trusted_source(pin: VerifiedDependencyResult | None) -> TrustedSource:
    """Return the approved source of a satisfied, complete pin. Raises CoordinationRefused otherwise."""
    if not isinstance(pin, VerifiedDependencyResult):
        raise CoordinationRefused("pin-missing")
    if pin.satisfied is not True:
        raise CoordinationRefused("pin-stale" if pin.reason_code in _STALE_PIN_CODES else "pin-unsatisfied")
    policy = pin.verified_policy
    repo = None if policy is None else _normalized(policy.expected_pr_repo or "")
    if (
        policy is None or repo is None or pin.reason_code is not None
        or not is_full_sha(pin.source_sha) or pin.source_sha != policy.expected_source_sha
        or not is_sha256_digest(pin.artifact_digest)
    ):
        raise CoordinationRefused("pin-stale")
    return TrustedSource(repo, pin.source_sha)


def check_side_source(
    record: PrivateEvidenceRecord, packet_text: str, evidence: bytes, *,
    consumer: str, pin: VerifiedDependencyResult | None,
) -> TrustedSource:
    """Return the pin's source once the record binds the packet and names that same repository."""
    trusted = trusted_source(pin)
    refused = False
    try:
        check_binding(record, packet_text, evidence, source_revision=trusted.revision, consumer=consumer)
    except PacketRefused:
        refused = True
    if refused:
        raise CoordinationRefused("binding-refused")
    repo = _normalized(record.source_repo)
    if repo is None or not hmac.compare_digest(repo, trusted.repo):
        raise CoordinationRefused("source-mismatch")
    return trusted


@dataclass(frozen=True, repr=False)
class SideCorrection:
    pairing: CorrectionPairing
    policy: VerifiedDependencyPolicy | None = None
    dependency_evidence: VerifiedDependencyEvidence | None = None
    diff: CorrectionDiff | None = None


@dataclass(frozen=True, repr=False)
class ReleaseSide:
    consumer: Ref
    project: Project
    config: OrchConfig
    factory: FactoryConfig
    record: PrivateEvidenceRecord
    packet_text: str
    evidence: bytes
    receipt: IntakeIssue
    policy: VerifiedDependencyPolicy | None = None
    dependency_evidence: VerifiedDependencyEvidence | None = None
    correction: SideCorrection | None = None


@dataclass(frozen=True, repr=False)
class ReleasePair:
    linear: ReleaseSide
    github: ReleaseSide
    blocker: Ref
    authorized: bool = False
    corrections_enabled: bool = False

    def __post_init__(self) -> None:
        if (self.linear.consumer.tracker, self.github.consumer.tracker) != ("linear", "github"):
            raise ValueError("each side must name a consumer on its own tracker")


@dataclass(frozen=True)
class SidePreview:
    tracker: Tracker
    reasons: tuple[PreviewReasonCode, ...]
    fingerprint: str = field(repr=False)

    @property
    def status(self) -> SideStatus:
        return "waits" if self.reasons else "ready"


@dataclass(frozen=True)
class ReleasePreview:
    linear: SidePreview
    github: SidePreview
    fingerprint: str = field(repr=False)
    atomic: ClassVar[Literal[False]] = False


@dataclass(frozen=True)
class IntakeRequest:
    tracker: Tracker
    repo: str = field(repr=False)
    key: str = field(repr=False)
    action: IntakeAction
    branch: str = field(repr=False)
    body: str | None = field(repr=False)


class IntakePort(Protocol):
    def submit(self, request: IntakeRequest) -> None: ...


@dataclass(frozen=True)
class IntakeResult:
    tracker: Tracker
    action: IntakeAction
    reasons: tuple[IntakeReasonCode | PreviewReasonCode, ...]

    @property
    def status(self) -> Literal["applied", "refused"]:
        return "refused" if self.reasons else "applied"


class LedgerError(Exception):
    """The ledger could not be read, or a write to it may not have landed."""


@dataclass(frozen=True)
class LedgerEntry:
    key: str = field(repr=False)
    fingerprint: str = field(repr=False)
    state: LedgerState


class CoordinationLedger(Protocol):
    """Raises LedgerError when it cannot answer. The caller serializes submit_side calls for the same side."""

    def get(self, key: str) -> LedgerEntry | None: ...

    def put(self, entry: LedgerEntry) -> None: ...


class NativeReader(Protocol):
    """Reads the tracker itself. "absent" must be definite: it permits a resubmit."""

    def read(self, request: IntakeRequest) -> NativeState: ...


@dataclass(frozen=True)
class Reconciliation:
    tracker: Tracker
    action: IntakeAction
    decision: ReconcileDecision
    reasons: tuple[IntakeReasonCode | PreviewReasonCode, ...]

    @property
    def operator_required(self) -> bool:
        return self.decision in ("suppress_ambiguous", "needs_operator")


def side_consumer_id(ref: Ref) -> str:
    """The consumer a side's private record must name, so a record never binds the other side."""
    return f"{ref.tracker}:{_normalized(ref.repo) or ref.repo.lower()}:{ref.key}"


def preview_release(pair: ReleasePair, *, statuses: Mapping[Ref, RefStatus], now: float) -> ReleasePreview:
    """Evaluate both sides without I/O. Each side is judged on its own inputs, checking paired corrections against each other."""
    linear = _preview_side(
        pair.linear, pair.blocker, pair.authorized, statuses, now, pair.corrections_enabled, peer=pair.github,
    )
    github = _preview_side(
        pair.github, pair.blocker, pair.authorized, statuses, now, pair.corrections_enabled, peer=pair.linear,
    )
    return ReleasePreview(linear, github, _pair_fingerprint(pair, pair.authorized, linear, github))


def intake_side(
    fresh: ReleasePair, tracker: Tracker, action: IntakeAction, *,
    preview: ReleasePreview, statuses: Mapping[Ref, RefStatus], now: float, port: IntakePort,
) -> IntakeResult:
    """Submit one action for one side if it still matches the authorized preview. Call again for each action."""
    side, peer = _named_sides(fresh, tracker, action)
    shown: SidePreview = getattr(preview, tracker)
    current = _preview_side(
        side, fresh.blocker, fresh.authorized, statuses, now, fresh.corrections_enabled, peer=peer,
    )

    reasons: list[IntakeReasonCode | PreviewReasonCode] = []
    if preview.fingerprint != _pair_fingerprint(fresh, True, preview.linear, preview.github):
        reasons.append("preview-mismatch")
    if shown.status == "waits":
        reasons.append("preview-waits")
    if shown.fingerprint != current.fingerprint:
        reasons.append("changed-since-preview")
    reasons.extend(current.reasons)
    if not reasons:
        port.submit(_intake_request(side, action))
    return IntakeResult(tracker, action, tuple(reasons))


def reconcile_side(
    fresh: ReleasePair, tracker: Tracker, action: IntakeAction, *,
    statuses: Mapping[Ref, RefStatus], now: float, ledger: CoordinationLedger, native: NativeReader,
) -> Reconciliation:
    """Decide one side's action from that side's ledger entries and native state. Never submits.

    Any recorded action whose fingerprint differs from the side's current one holds all of the side's actions.
    `allow_submit` means only that no earlier attempt bars the action. `reasons` are the side's current waits.
    """
    side, peer = _named_sides(fresh, tracker, action)
    current = _preview_side(
        side, fresh.blocker, fresh.authorized, statuses, now, fresh.corrections_enabled, peer=peer,
    )
    try:
        decision = _reconcile(side, action, current.fingerprint, ledger, native)
    except LedgerError:
        decision = "suppress_ambiguous"
    return Reconciliation(tracker, action, decision, current.reasons)


def submit_side(
    fresh: ReleasePair, tracker: Tracker, action: IntakeAction, *,
    preview: ReleasePreview, statuses: Mapping[Ref, RefStatus], now: float,
    port: IntakePort, ledger: CoordinationLedger, native: NativeReader,
) -> Reconciliation:
    """Run intake_side unless the side has drifted or an earlier attempt at this action was posted or is uncertain."""
    before = reconcile_side(fresh, tracker, action, statuses=statuses, now=now, ledger=ledger, native=native)
    if before.decision != "allow_submit":
        return before
    shown: SidePreview = getattr(preview, tracker)
    key = _ledger_key(getattr(fresh, tracker), action)
    ledgered = _LedgeredPort(port, ledger, LedgerEntry(key, shown.fingerprint, "intended"))
    result = intake_side(fresh, tracker, action, preview=preview, statuses=statuses, now=now, port=ledgered)
    return Reconciliation(tracker, action, ledgered.decision, result.reasons)


class _LedgeredPort:
    def __init__(self, port: IntakePort, ledger: CoordinationLedger, intent: LedgerEntry) -> None:
        self._port, self._ledger, self._intent = port, ledger, intent
        self.decision: ReconcileDecision = "refused"

    def submit(self, request: IntakeRequest) -> None:
        self.decision = "suppress_ambiguous"
        with suppress(Exception):
            self._ledger.put(self._intent)
            self._port.submit(request)
            self._ledger.put(replace(self._intent, state="acknowledged"))
            self.decision = "applied"


def _reconcile(
    side: ReleaseSide, action: IntakeAction, fingerprint: str, ledger: CoordinationLedger, native: NativeReader,
) -> ReconcileDecision:
    entries = {name: ledger.get(_ledger_key(side, name)) for name in get_args(IntakeAction)}
    if any(entry is not None and entry.fingerprint != fingerprint for entry in entries.values()):
        return "needs_operator"
    entry = entries[action]
    if entry is None:
        return "allow_submit"
    if entry.state == "acknowledged":
        return "suppress_duplicate"
    try:
        state = native.read(_intake_request(side, action))
    except Exception:
        return "suppress_ambiguous"
    if state == "present":
        ledger.put(replace(entry, state="acknowledged"))
        return "acknowledged"
    return "allow_submit" if state == "absent" else "suppress_ambiguous"


def _ledger_key(side: ReleaseSide, action: IntakeAction) -> str:
    return f"{side_consumer_id(side.consumer)}:{action}"


def _named_sides(pair: ReleasePair, tracker: Tracker, action: IntakeAction) -> tuple[ReleaseSide, ReleaseSide]:
    if tracker not in get_args(Tracker) or action not in get_args(IntakeAction):
        raise ValueError("intake names a tracker or action outside its vocabulary")
    return (pair.linear, pair.github) if tracker == "linear" else (pair.github, pair.linear)


def render_preview(preview: ReleasePreview) -> str:
    """Public text: tracker names, statuses and closed reason codes only."""
    lines = ["Coordinated release preview"]
    for side in (preview.linear, preview.github):
        if side.tracker not in get_args(Tracker) or not PREVIEW_REASON_CODES.issuperset(side.reasons):
            raise ValueError("preview holds a value outside the public vocabulary")
        lines.append(f"- {side.tracker}: {side.status}" + (f" ({', '.join(side.reasons)})" if side.reasons else ""))
    text = "\n".join((*lines, _NOT_ATOMIC, ""))
    scan_public_text(text, field_name="release preview")
    return text


def _intake_request(side: ReleaseSide, action: IntakeAction) -> IntakeRequest:
    consumer = side.consumer
    ticket = f"#{consumer.key}" if consumer.tracker == "github" else consumer.key
    bodies: dict[IntakeAction, str] = {
        "open_draft_pr": f"Fixes {ticket}\n",
        "post_brief": f"Brief: {ticket} is ready for work.\n",
        "post_go": f"Go: start work on {ticket}.\n",
    }
    body = bodies.get(action)
    if body is not None:
        scan_public_text(body, field_name="intake body")
    return IntakeRequest(consumer.tracker, consumer.repo, consumer.key, action, _head_branch(side), body)


def _correction_ref(correction: object) -> Ref | None:
    if isinstance(correction, SideCorrection) and isinstance(correction.pairing, CorrectionPairing):
        prepared = correction.pairing.prepared
        if isinstance(prepared, PreparedCorrection) and isinstance(prepared.correction, Ref):
            return prepared.correction
    return None


def _canon_gate_ref(ref: object) -> Ref | None:
    if not isinstance(ref, Ref) or not isinstance(ref.key, str) or ref.tracker not in _GATE_TICKET_KEY:
        return None
    if _GATE_TICKET_KEY[ref.tracker].fullmatch(ref.key) is None:
        return None
    repo = _normalized(ref.repo)
    return None if repo is None else Ref(ref.tracker, repo, ref.key.upper())


def _valid_files(files: object) -> bool:
    return (
        type(files) is tuple and bool(files)
        and all(
            type(item) is tuple and len(item) == 2 and isinstance(item[0], str) and bool(item[0].strip())
            and is_sha256_digest(item[1])
            for item in files
        )
        and len({path for path, _ in files}) == len(files)
    )


def _peer_pairing(peer: ReleaseSide | None, own_consumer: Ref) -> CorrectionPairing | None:
    if peer is None or not isinstance(peer.correction, SideCorrection):
        return None
    pairing = peer.correction.pairing
    if not isinstance(pairing, CorrectionPairing):
        return None
    peer_consumer = _canon_gate_ref(peer.consumer)
    pairing_consumer = _canon_gate_ref(pairing.consumer)
    if peer_consumer is None or pairing_consumer != peer_consumer or pairing_consumer == _canon_gate_ref(own_consumer):
        return None
    prepared = pairing.prepared
    if not isinstance(prepared, PreparedCorrection):
        return None
    source, correction = _canon_gate_ref(prepared.source), _canon_gate_ref(prepared.correction)
    if (
        source is None or correction is None or source.repo != correction.repo
        or not isinstance(prepared.branch, str) or not prepared.branch.strip()
        or type(pairing.correction_pr) is not int or pairing.correction_pr < 1
        or not _valid_files(prepared.files) or not _valid_files(pairing.correction_files)
        or not all(map(is_full_sha, (prepared.source_head_sha, prepared.base_sha, pairing.correction_head_sha)))
        or not all(map(is_sha256_digest, (prepared.source_artifact_digest, pairing.correction_artifact_digest)))
    ):
        return None
    return pairing


def _eval_correction(
    side: ReleaseSide, blocker: Ref, correction_ref: Ref | None, lines: GateLines,
    statuses: Mapping[Ref, RefStatus], now: float, enabled: bool, peer: ReleaseSide | None = None,
) -> tuple[dict[Ref, Wait], Mapping[tuple[Ref, Ref], VerifiedDependencyResult], CorrectionDecision]:
    correction = side.correction
    if enabled is not True:
        return blocker_waits({side.consumer: lines}, statuses), {}, CorrectionDecision(
            side.consumer, ("correction-disabled",),
        )
    if not isinstance(correction, SideCorrection) or not isinstance(correction.pairing, CorrectionPairing):
        return blocker_waits({side.consumer: lines}, statuses), {}, CorrectionDecision(
            side.consumer, ("correction-unpaired",),
        )
    key_a = (side.consumer, blocker)
    key_b = None if correction_ref is None else (side.consumer, correction_ref)
    policies = {} if side.policy is None else {key_a: side.policy}
    evidence = {} if side.dependency_evidence is None else {key_a: side.dependency_evidence}
    if key_b is not None and key_b != key_a:
        if correction.policy is not None:
            policies[key_b] = correction.policy
        if correction.dependency_evidence is not None:
            evidence[key_b] = correction.dependency_evidence
    diffs = {} if correction_ref is None or correction.diff is None else {correction_ref: correction.diff}
    peer_pairing = _peer_pairing(peer, side.consumer)
    pairings = (correction.pairing,) if peer_pairing is None else (correction.pairing, peer_pairing)
    try:
        waits, kept, decisions = correction_blocker_waits(
            {side.consumer: lines}, statuses, policies, evidence, pairings,
            now=now, correction_diffs=diffs, enabled=True,
        )
        decision = decisions.get(side.consumer) or CorrectionDecision(side.consumer, ("correction-unpaired",))
        return waits, kept, decision
    except CorrectionRefused as refused:
        return blocker_waits({side.consumer: lines}, statuses), {}, CorrectionDecision(
            side.consumer, (refused.reason,),
        )


def _preview_side(
    side: ReleaseSide, blocker: Ref, authorized: bool, statuses: Mapping[Ref, RefStatus], now: float,
    corrections_enabled: bool = False, peer: ReleaseSide | None = None,
) -> SidePreview:
    key = (side.consumer, blocker)
    correction_ref = _correction_ref(side.correction)
    paired_refs = (blocker, correction_ref) if correction_ref is not None else (blocker,)
    lines = gate_lines(side.receipt)
    # A Linear relation names its blocker by identifier alone, so gate_lines files it under the consumer's repo.
    linear_keys = {ref.key for ref in paired_refs if ref.tracker == "linear"}
    others = {ref for ref in lines.blocked_by if not (ref.tracker == "linear" and ref.key in linear_keys)}
    lines = replace(lines, blocked_by=frozenset({*others, *paired_refs}))

    reasons: list[PreviewReasonCode] = [] if authorized is True else ["coordination-unauthorized"]
    if side.correction is None:
        waits, pins = evaluate_blocker_waits(
            {side.consumer: lines}, statuses,
            {} if side.policy is None else {key: side.policy},
            {} if side.dependency_evidence is None else {key: side.dependency_evidence},
            now=now,
        )
        pin = pins.get(key)
        checked_pins: tuple[VerifiedDependencyResult | None, ...] = (pin,)
        correction_state = None
    else:
        waits, kept, decision = _eval_correction(
            side, blocker, correction_ref, lines, statuses, now, corrections_enabled, peer=peer,
        )
        reasons.extend(decision.reasons)
        pin_a = kept.get(key)
        pin = None if correction_ref is None else kept.get((side.consumer, correction_ref))
        checked_pins = (pin_a, pin)
        correction_state = (pin_a, pin, decision)

    if wait := waits.get(side.consumer):
        if wait.attention is not None:
            reasons.append(cast(BlockerReasonCode, wait.attention))
        if wait.open_blockers:
            reasons.append("blocker-open")
        if any(statuses.get(ref) is None for ref in lines.blocked_by):
            reasons.append("blocker-unreadable")
    for kept_pin in checked_pins:
        if kept_pin is not None and kept_pin.reason_code is not None:
            reasons.append(kept_pin.reason_code)
    try:
        check_side_source(
            side.record, side.packet_text, side.evidence, consumer=side_consumer_id(side.consumer), pin=pin,
        )
    except CoordinationRefused as refused:
        reasons.append(refused.reason)
    reasons.extend(_native_rule_reasons(side))
    return SidePreview(side.consumer.tracker, tuple(reasons), _side_fingerprint(side, pin, correction_state))


def _native_rule_reasons(side: ReleaseSide) -> Iterator[NativeRuleReasonCode]:
    consumer, project, receipt = side.consumer, side.project, side.receipt
    on_linear = consumer.tracker == "linear"
    if receipt.tracker != consumer.tracker:
        yield "tracker-mismatch"
    repo = _normalized(consumer.repo)
    if repo is None or not repo == _normalized(project.repo) == _normalized(receipt.repo):
        yield "repo-mismatch"
    if receipt.key != consumer.key or not _TICKET_KEY[consumer.tracker].fullmatch(consumer.key):
        yield "invalid-ticket-key"

    if bool(project.linear_project_ids) != on_linear:
        yield "intake-disabled"
        return
    if receipt.applied_by not in intake_trusted(side.config, project):
        yield "untrusted-actor"
    if on_linear:
        if project.intake is None or project.intake.linear_state is None:
            yield "intake-disabled"
        if receipt.linear_project not in project.linear_project_ids:
            yield "wrong-linear-project"
        if not (receipt.linear_id or "").strip():
            yield "missing-linear-id"
        branch_ok = validate_linear_branch(receipt.branch, issue_key=receipt.key) is None
    else:
        label = github_intake_label(project, side.factory.tickets)
        if label is None:
            yield "intake-disabled"
        elif label.lower() not in {name.lower() for name in receipt.labels}:
            yield "missing-intake-label"
        backlog = side.factory.follow_up_backlog_label.casefold()
        if side.factory.mode is not None and backlog in {name.casefold() for name in receipt.labels}:
            yield "in-backlog"
        branch_ok = receipt.branch in (None, _github_branch(side))
    if not assignee_allowed(project, receipt):
        yield "disallowed-assignee"
    bad_target = any(defect.code == "bad-target-branch" for defect in _template(side).defects)
    if not branch_ok or bad_target:
        yield "invalid-branch"


def _github_branch(side: ReleaseSide) -> str:
    owner = f"{side.config.factory_owner}/" if side.project.shared_repo else ""
    return f"factory/{owner}issue-{side.consumer.key}"


def _head_branch(side: ReleaseSide) -> str:
    return side.receipt.branch or _github_branch(side)


def _template(side: ReleaseSide) -> IntakeTemplate:
    return parse_intake(side.receipt.body, side.receipt.labels, head=_head_branch(side))


def _base_branch(side: ReleaseSide) -> str:
    project_base = side.project.base_for(side.receipt.linear_project) or side.factory.base_branch
    return _template(side).target_branch or project_base


def _as_bound(value: object) -> object:
    return asdict(value) if is_dataclass(value) and not isinstance(value, type) else None


def _evidence_digest(evidence: VerifiedDependencyEvidence | None) -> str | None:
    if not is_dataclass(evidence) or isinstance(evidence, type):
        return None

    def strip(snapshot: object) -> object:
        if not isinstance(snapshot, Mapping):
            return snapshot
        return {key: value for key, value in snapshot.items() if key not in ("read", "updated_at")}

    def normalize(value: object) -> object:
        if isinstance(value, frozenset):
            return sorted(value)
        if isinstance(value, bytes):
            return hashlib.sha256(value).hexdigest()
        return str(value)

    payload = {name: strip(snapshot) for name, snapshot in asdict(evidence).items()}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=normalize).encode()).hexdigest()


def _side_fingerprint(
    side: ReleaseSide,
    pin: VerifiedDependencyResult | None,
    correction_state: (
        tuple[VerifiedDependencyResult | None, VerifiedDependencyResult | None, CorrectionDecision] | None
    ) = None,
) -> str:
    project, intake, factory = side.project, side.project.intake, side.factory
    linear = side.consumer.tracker == "linear"
    takers = project.linear_takers(side.receipt.linear_project) if linear else project.github_takers
    bound: dict[str, object] = {
        "consumer": asdict(side.consumer),
        "record": asdict(side.record),
        "packet": hashlib.sha256(side.packet_text.encode("utf-8", "surrogatepass")).hexdigest(),
        "evidence": hashlib.sha256(side.evidence).hexdigest(),
        "policy": None if side.policy is None else asdict(side.policy),
        "pin": None if pin is None else asdict(pin),
        "receipt": asdict(side.receipt),
        "project": [project.repo, project.shared_repo, side.config.factory_owner, factory.tickets],
        "base": _base_branch(side),
        "native_rules": [
            sorted(project.linear_project_ids), sorted(intake_trusted(side.config, project)),
            None if intake is None else [intake.label, intake.linear_state],
            None if takers is None else sorted(takers),
            [factory.mode, factory.follow_up_backlog_label],
        ],
    }
    if side.correction is not None and correction_state is not None:
        pin_a, pin_b, decision = correction_state
        correction = side.correction if isinstance(side.correction, SideCorrection) else None
        bound["correction"] = {
            "pairing": None if correction is None else _as_bound(correction.pairing),
            "policy": None if correction is None else _as_bound(correction.policy),
            "source_evidence": _evidence_digest(side.dependency_evidence),
            "correction_evidence": None if correction is None else _evidence_digest(correction.dependency_evidence),
            "pins": [_as_bound(pin_a), _as_bound(pin_b)],
            "diff": None if correction is None else _as_bound(correction.diff),
            "reasons": list(decision.reasons),
            "selected": _as_bound(decision.selected),
        }
    return _digest(bound)


def _pair_fingerprint(pair: ReleasePair, authorized: bool, linear: SidePreview, github: SidePreview) -> str:
    bound: dict[str, object] = {
        "blocker": asdict(pair.blocker), "authorized": authorized,
        "consumers": [side_consumer_id(pair.linear.consumer), side_consumer_id(pair.github.consumer)],
        "linear": linear.fingerprint, "github": github.fingerprint,
    }
    if pair.linear.correction is not None or pair.github.correction is not None:
        bound["corrections_enabled"] = pair.corrections_enabled is True
    return _digest(bound)


def _digest(bound: Mapping[str, object]) -> str:
    return hashlib.sha256(json.dumps(bound, sort_keys=True).encode()).hexdigest()
