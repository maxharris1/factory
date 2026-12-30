from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import NoReturn

from lib.artifact_store import ArtifactRefused, scan_public_text

SCHEMA_NAME = "factory-contract-packet"
PACKET_ORIGIN = "synthetic"
MAX_SYNTHETIC_TEXT_LEN = 48
MAX_SCAN_LEN = 4096
PRIORITY_MIN = 1
PRIORITY_MAX = 5

_CONTRACT = re.compile(r"[a-z][a-z0-9-]{0,63}")
_SYNTHETIC_TEXT = re.compile(r"syn-[a-z]{2,16}(?:-[a-z]{2,16}){0,3}")
_HEX_RUN = re.compile(r"[0-9a-f]{16,}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_REVISION = re.compile(r"[0-9a-f]{40}")

_STATES = ("syn-open", "syn-triaged", "syn-active", "syn-blocked", "syn-closed")
_CATEGORIES = ("syn-defect", "syn-feature", "syn-chore", "syn-audit", "syn-incident")
_LABEL_BASES = ("syn-alpha", "syn-beta", "syn-gamma", "syn-delta", "syn-epsilon", "syn-zeta")
_LABEL_SUFFIXES = ("sample", "fixture", "probe", "case")


@dataclass(frozen=True)
class VersionSpec:
    top_level_fields: frozenset[str]
    example_fields: Mapping[str, type]


VERSIONS: Mapping[int, VersionSpec] = MappingProxyType({
    1: VersionSpec(
        top_level_fields=frozenset({"schema", "version", "contract", "origin", "example", "digest"}),
        example_fields=MappingProxyType({
            "state": str, "category": str, "label": str, "priority": int, "actionable": bool,
        }),
    ),
})


class PacketRefused(ValueError):
    """A refusal whose reason and field never repeat the refused input."""

    def __init__(self, reason: str, field: str | None = None) -> None:
        super().__init__(reason if field is None else f"{field}: {reason}")
        self.reason = reason
        self.field = field
        self.__suppress_context__ = True


@dataclass(frozen=True)
class PrivateEvidenceRecord:
    """Private counterpart of one public packet. Never serialize it into a packet."""

    source_repo: str = field(repr=False)
    source_revision: str = field(repr=False)
    consumer: str = field(repr=False)
    packet_digest: str = field(repr=False)
    evidence_sha256: str = field(repr=False)


def generate_synthetic_example(contract: str, *, seed: int = 0, version: int = 1) -> dict[str, object]:
    _version_spec(version)
    _check_contract(contract)
    if type(seed) is not int or seed < 0:
        raise PacketRefused("invalid seed", "seed")
    material: str | None = None
    try:
        material = f"v{version}:{contract}:{seed}"
    except ValueError:
        material = None
    if material is None:
        raise PacketRefused("invalid seed", "seed") from None
    digest = hashlib.sha256(material.encode("ascii")).digest()
    base = _LABEL_BASES[digest[2] % len(_LABEL_BASES)]
    suffix = _LABEL_SUFFIXES[digest[5] % len(_LABEL_SUFFIXES)]
    return {
        "state": _STATES[digest[0] % len(_STATES)],
        "category": _CATEGORIES[digest[1] % len(_CATEGORIES)],
        "label": f"{base}-{suffix}",
        "priority": PRIORITY_MIN + digest[3] % (PRIORITY_MAX - PRIORITY_MIN + 1),
        "actionable": bool(digest[4] & 1),
    }


def export_packet(example: Mapping[str, object], *, contract: str, version: int = 1, **extra: object) -> str:
    """Return the canonical JSON packet. Raises PacketRefused, including for any extra keyword."""
    spec = _version_spec(version)
    if extra:
        raise PacketRefused("unexpected field")
    if not isinstance(example, Mapping):
        raise PacketRefused("not an object", "example")
    payload: dict[str, object] = {
        "schema": SCHEMA_NAME,
        "version": version,
        "contract": contract,
        "origin": PACKET_ORIGIN,
        "example": dict(example),
    }
    _check_payload(payload, spec)
    return _canonical({**payload, "digest": _sha256(_canonical(payload))}).decode("ascii")


def verify_packet(text: str) -> dict[str, object]:
    """Return the packet once its allowlist, types and digest hold. Raises PacketRefused otherwise."""
    packet = _parse(text)
    spec = _version_spec(packet.get("version"))
    if packet.keys() != spec.top_level_fields:
        raise PacketRefused("fields differ from the version's allowlist")
    payload = {key: value for key, value in packet.items() if key != "digest"}
    _check_payload(payload, spec)
    digest = packet["digest"]
    if not _matches(_DIGEST, digest):
        raise PacketRefused("malformed", "digest")
    if not _same(str(digest), _sha256(_canonical(payload))):
        raise PacketRefused("tampered", "digest")
    return packet


def bind_private_record(
    packet_text: str, evidence: bytes, *, source_repo: str, source_revision: str, consumer: str,
) -> PrivateEvidenceRecord:
    """Bind private evidence to a verified packet, its source revision and its one intended consumer."""
    packet = verify_packet(packet_text)
    _check_provenance(evidence, source_revision, consumer)
    if not _is_text(source_repo):
        raise PacketRefused("missing", "source_repo")
    return PrivateEvidenceRecord(
        source_repo=source_repo,
        source_revision=source_revision,
        consumer=consumer,
        packet_digest=str(packet["digest"]),
        evidence_sha256=_sha256(evidence),
    )


def check_binding(
    record: PrivateEvidenceRecord, packet_text: str, evidence: bytes, *, source_revision: str, consumer: str,
) -> None:
    """Raise PacketRefused unless the record binds exactly this packet, evidence, revision and consumer."""
    if not isinstance(record, PrivateEvidenceRecord):
        raise PacketRefused("not a private evidence record")
    packet = verify_packet(packet_text)
    _check_provenance(evidence, source_revision, consumer)
    for name, bound, presented in (
        ("consumer", record.consumer, consumer),
        ("source_revision", record.source_revision, source_revision),
        ("digest", record.packet_digest, str(packet["digest"])),
        ("evidence", record.evidence_sha256, _sha256(evidence)),
    ):
        if not _same(bound, presented):
            raise PacketRefused("does not match the private record", name)


def _parse(text: str) -> dict[str, object]:
    if not isinstance(text, str):
        raise PacketRefused("not text")
    parse_failed = False
    packet: object = None
    try:
        packet = json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        parse_failed = True
    if parse_failed:
        raise PacketRefused("not strict JSON") from None
    if not isinstance(packet, dict):
        raise PacketRefused("not an object")
    return packet


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _refuse_constant(_name: str) -> NoReturn:
    raise ValueError("non-finite number")


def _version_spec(version: object) -> VersionSpec:
    if type(version) is not int or version not in VERSIONS:
        raise PacketRefused("unknown version", "version")
    return VERSIONS[version]


def _scan_public(value: str, field_name: str) -> None:
    if len(value) > MAX_SCAN_LEN:
        raise PacketRefused("too long", field_name)
    refused_reason: str | None = None
    try:
        scan_public_text(value, field_name=field_name)
    except ArtifactRefused as exc:
        refused_reason = exc.reason
    if refused_reason is not None:
        raise PacketRefused(refused_reason, field_name) from None


def _check_contract(value: object) -> None:
    if type(value) is not str:
        raise PacketRefused("wrong type", "contract")
    _scan_public(value, "contract")
    if not _CONTRACT.fullmatch(value) or _HEX_RUN.search(value):
        raise PacketRefused("invalid contract slug", "contract")


def _check_payload(payload: Mapping[str, object], spec: VersionSpec) -> None:
    if payload["schema"] != SCHEMA_NAME:
        raise PacketRefused("unknown schema", "schema")
    if payload["origin"] != PACKET_ORIGIN:
        raise PacketRefused("not synthetic", "origin")
    _check_contract(payload["contract"])
    example = payload["example"]
    if (
        not isinstance(example, dict)
        or any(type(key) is not str for key in example)
        or example.keys() != spec.example_fields.keys()
    ):
        raise PacketRefused("fields differ from the version's allowlist", "example")
    for name, expected in spec.example_fields.items():
        value = example[name]
        if type(value) is not expected:
            raise PacketRefused("wrong type", name)
        if isinstance(value, str):
            _scan_public(value, name)
            if len(value) > MAX_SYNTHETIC_TEXT_LEN or not _SYNTHETIC_TEXT.fullmatch(value) or _HEX_RUN.search(value):
                raise PacketRefused("not a synthetic value", name)
        elif name == "priority" and not PRIORITY_MIN <= value <= PRIORITY_MAX:
            raise PacketRefused("out of range", name)


def _check_provenance(evidence: object, source_revision: object, consumer: object) -> None:
    if not isinstance(evidence, bytes) or not evidence:
        raise PacketRefused("missing", "evidence")
    if not _matches(_REVISION, source_revision):
        raise PacketRefused("not a full commit id", "source_revision")
    if not _is_text(consumer):
        raise PacketRefused("missing", "consumer")


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _same(left: object, right: object) -> bool:
    if not (isinstance(left, str) and isinstance(right, str)):
        return False
    return hmac.compare_digest(left.encode("utf-8", "surrogatepass"), right.encode("utf-8", "surrogatepass"))


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()
