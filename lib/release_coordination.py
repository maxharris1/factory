import hmac
from dataclasses import dataclass, field
from typing import Literal, get_args

from lib.contract_packet import PacketRefused, PrivateEvidenceRecord, check_binding
from lib.project_identity import InvalidRepoError, normalize_repo
from lib.verified_dependency import VerifiedDependencyResult, is_full_sha, is_sha256_digest

CoordinationReasonCode = Literal[
    "pin-missing", "pin-unsatisfied", "pin-stale", "binding-refused", "source-mismatch",
]
COORDINATION_REASON_CODES = frozenset(get_args(CoordinationReasonCode))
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
