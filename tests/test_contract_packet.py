from __future__ import annotations

import dataclasses
import hashlib
import json

import pytest

from lib.contract_packet import (
    VERSIONS,
    PacketRefused,
    PrivateEvidenceRecord,
    bind_private_record,
    check_binding,
    export_packet,
    verify_packet,
)

EXAMPLE = {"state": "open", "category": "defect", "label": "sample", "priority": 2, "actionable": True}
EVIDENCE = b"private-evidence-body"
REVISION = "a1" * 20
SOURCE_REPO = "private-owner/private-source"
CONSUMER = "consumer-tracker"
LEAK = "private-sentinel"


def _export(**changes: object) -> str:
    return export_packet({**EXAMPLE, **changes}, contract="issue-state")


def _reproduce_digest(packet: dict[str, object]) -> str:
    unsigned = {key: value for key, value in packet.items() if key != "digest"}
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _resigned(**changes: object) -> str:
    packet = {**json.loads(_export()), **changes}
    return json.dumps({**packet, "digest": _reproduce_digest(packet)})


def _bind(packet: str) -> PrivateEvidenceRecord:
    return bind_private_record(
        packet, EVIDENCE, source_repo=SOURCE_REPO, source_revision=REVISION, consumer=CONSUMER,
    )


def test_export_emits_exactly_the_v1_allowlist():
    packet = json.loads(_export())

    assert set(packet) == {"schema", "version", "contract", "origin", "example", "digest"}
    assert set(packet) == VERSIONS[1].top_level_fields
    assert set(packet["example"]) == set(VERSIONS[1].example_fields)
    assert packet["example"] == EXAMPLE
    assert packet["schema"] == "factory-contract-packet"
    assert packet["version"] == 1
    assert packet["contract"] == "issue-state"
    assert packet["origin"] == "synthetic"
    assert packet["digest"].startswith("sha256:")


def test_consumer_reproduces_digest_independently():
    text = _export(label="caf\u00e9")
    packet = json.loads(text)

    assert packet["digest"] == _reproduce_digest(packet)
    assert verify_packet(text) == packet
    assert verify_packet(json.dumps(dict(reversed(packet.items())), indent=2)) == packet
    for tampered in (
        {**packet, "digest": "sha256:" + "0" * 64},
        {**packet, "contract": "other-contract"},
        {**packet, "example": {**packet["example"], "priority": 3}},
    ):
        with pytest.raises(PacketRefused) as refused:
            verify_packet(json.dumps(tampered))
        assert (refused.value.reason, refused.value.field) == ("tampered", "digest")


@pytest.mark.parametrize("version", [0, 2, "1", 1.0, True, None])
def test_verify_refuses_unknown_version(version):
    with pytest.raises(PacketRefused) as refused:
        verify_packet(_resigned(version=version))
    assert refused.value.field == "version"
    with pytest.raises(PacketRefused) as refused:
        export_packet(EXAMPLE, contract="issue-state", version=version)
    assert refused.value.field == "version"


@pytest.mark.parametrize("changes", [
    {LEAK: LEAK},
    {"schema": LEAK},
    {"origin": LEAK},
    {"contract": LEAK.upper()},
    {"contract": "issue-state\n"},
    {"example": [LEAK]},
    {"example": {**EXAMPLE, LEAK: LEAK}},
    {"example": {"state": LEAK}},
    {"example": {**EXAMPLE, "priority": True}},
    {"example": {**EXAMPLE, "label": {LEAK: LEAK}}},
])
def test_verify_refuses_correctly_signed_packet_outside_the_allowlist(changes):
    with pytest.raises(PacketRefused) as refused:
        verify_packet(_resigned(**changes))
    assert LEAK not in str(refused.value).lower()


@pytest.mark.parametrize("text", [
    LEAK,
    f'["{LEAK}"]',
    "[" * 200_000,
    '{"version":' + "9" * 5000 + "}",
    _export().replace('"priority":2', '"priority":NaN'),
    _export().replace('"priority":2', '"priority":3,"priority":2'),
    _export().encode(),
])
def test_verify_refuses_text_that_is_not_strict_json(text):
    with pytest.raises(PacketRefused) as refused:
        verify_packet(text)
    assert LEAK not in str(refused.value)


@pytest.mark.parametrize(("example", "options"), [
    ({**EXAMPLE, LEAK: LEAK}, {}),
    ({"state": "open"}, {}),
    ({**EXAMPLE, "priority": True}, {}),
    ({**EXAMPLE, "label": [LEAK]}, {}),
    ([LEAK], {}),
    (EXAMPLE, {"contract": "Not A Slug"}),
    (EXAMPLE, {"digest": LEAK}),
    (EXAMPLE, {"origin": LEAK}),
    (EXAMPLE, {LEAK: LEAK}),
])
def test_export_refuses_input_outside_the_allowlist(example, options):
    with pytest.raises(PacketRefused) as refused:
        export_packet(example, **{"contract": "issue-state", **options})
    assert LEAK not in str(refused.value)


def test_private_record_binds_revision_and_consumer():
    packet = _export()
    record = _bind(packet)
    expected = {"packet_text": packet, "evidence": EVIDENCE, "source_revision": REVISION, "consumer": CONSUMER}

    assert record.source_repo == SOURCE_REPO
    assert record.source_revision == REVISION
    assert record.consumer == CONSUMER
    assert record.packet_digest == json.loads(packet)["digest"]
    assert record.evidence_sha256 == "sha256:" + hashlib.sha256(EVIDENCE).hexdigest()
    with pytest.raises(dataclasses.FrozenInstanceError):
        record.consumer = "other-tracker"
    check_binding(record, **expected)
    for changes, field in (
        ({"consumer": "other-tracker"}, "consumer"),
        ({"consumer": "autre-caf\u00e9"}, "consumer"),
        ({"source_revision": "b2" * 20}, "source_revision"),
        ({"evidence": b"other-evidence"}, "evidence"),
        ({"packet_text": _export(priority=3)}, "digest"),
    ):
        with pytest.raises(PacketRefused) as refused:
            check_binding(record, **{**expected, **changes})
        assert refused.value.field == field


@pytest.mark.parametrize(("changes", "field"), [
    ({"evidence": b""}, "evidence"),
    ({"evidence": "text"}, "evidence"),
    ({"source_repo": " "}, "source_repo"),
    ({"consumer": ""}, "consumer"),
    ({"consumer": None}, "consumer"),
    ({"source_revision": "main"}, "source_revision"),
    ({"source_revision": REVISION + "\n"}, "source_revision"),
])
def test_binding_refuses_incomplete_private_provenance(changes, field):
    arguments = {
        "evidence": EVIDENCE, "source_repo": SOURCE_REPO, "source_revision": REVISION, "consumer": CONSUMER,
    }
    with pytest.raises(PacketRefused) as refused:
        bind_private_record(_export(), **{**arguments, **changes})
    assert refused.value.field == field


def test_private_record_absent_from_public_packet():
    packet = _export()
    record = _bind(packet)

    for private in (
        SOURCE_REPO, REVISION, CONSUMER, EVIDENCE.decode(), record.evidence_sha256.removeprefix("sha256:"),
    ):
        assert private not in packet
        assert private not in repr(record)
    assert not {field.name for field in dataclasses.fields(record)} & set(json.loads(packet))
