from __future__ import annotations

import dataclasses
import hashlib
import json

import pytest

from lib.artifact_store import ArtifactRefused, scan_public_text
from lib.contract_packet import (
    VERSIONS,
    PacketRefused,
    PrivateEvidenceRecord,
    bind_private_record,
    check_binding,
    export_packet,
    generate_synthetic_example,
    verify_packet,
)

EXAMPLE = generate_synthetic_example("issue-state", seed=1)
OTHER_PRIORITY = 1 if EXAMPLE["priority"] != 1 else 2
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


def test_generated_examples_round_trip():
    examples = []
    for seed in range(32):
        example = generate_synthetic_example("issue-state", seed=seed)
        assert example == generate_synthetic_example("issue-state", seed=seed, version=1)
        assert all(example[key].startswith("syn-") for key in ("state", "category", "label"))
        assert 1 <= example["priority"] <= 5
        assert type(example["actionable"]) is bool
        text = export_packet(example, contract="issue-state")
        assert verify_packet(text)["example"] == example
        examples.append(example)
    assert examples[0] == generate_synthetic_example("issue-state")
    assert examples[0] != generate_synthetic_example("other-contract")
    assert any(example != examples[0] for example in examples)


@pytest.mark.parametrize("seed", [-1, True, 1.0, "1", None])
def test_generation_refuses_invalid_seed(seed):
    with pytest.raises(PacketRefused, match="^seed: invalid seed$"):
        generate_synthetic_example("issue-state", seed=seed)


@pytest.mark.parametrize("contract", [
    None, "Not A Slug", REVISION, "issue-" + REVISION, "a1" * 32, "node.ts.net", "x" * 65,
])
def test_contract_refused_at_every_boundary(contract):
    with pytest.raises(PacketRefused) as refused:
        generate_synthetic_example(contract)
    assert refused.value.field == "contract"
    assert str(contract) not in str(refused.value)
    with pytest.raises(PacketRefused) as exported:
        export_packet(EXAMPLE, contract=contract)
    with pytest.raises(PacketRefused) as verified:
        verify_packet(_resigned(contract=contract))
    assert str(exported.value) == str(verified.value) == str(refused.value)


def test_scan_public_text():
    scan_public_text("syn-open")
    for value in (None, "host%2Ets%2Enet"):
        with pytest.raises(ArtifactRefused) as refused:
            scan_public_text(value)
        assert "text" in refused.value.detail
        assert str(value) not in str(refused.value)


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
    text = _export(label="syn-new-vocabulary")
    packet = json.loads(text)

    assert packet["digest"] == _reproduce_digest(packet)
    assert verify_packet(text) == packet
    assert verify_packet(json.dumps(dict(reversed(packet.items())), indent=2)) == packet


def test_verify_refuses_tampering():
    packet = json.loads(_export())
    for tampered in (
        {**packet, "digest": "sha256:" + "0" * 64},
        {**packet, "contract": "other-contract"},
        {**packet, "example": {**packet["example"], "priority": OTHER_PRIORITY}},
    ):
        with pytest.raises(PacketRefused) as refused:
            verify_packet(json.dumps(tampered))
        assert (refused.value.reason, refused.value.field) == ("tampered", "digest")
    with pytest.raises(PacketRefused, match="^digest: malformed$"):
        verify_packet(json.dumps({**packet, "digest": LEAK}))


@pytest.mark.parametrize("version", [0, 2, "1", 1.0, True, None])
def test_verify_refuses_unknown_version(version):
    with pytest.raises(PacketRefused) as refused:
        verify_packet(_resigned(version=version))
    assert refused.value.field == "version"
    with pytest.raises(PacketRefused, match="^version: unknown version$"):
        generate_synthetic_example("issue-state", version=version)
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
    _export().encode(),
])
def test_verify_refuses_text_that_is_not_strict_json(text):
    with pytest.raises(PacketRefused) as refused:
        verify_packet(text)
    assert LEAK not in str(refused.value)


@pytest.mark.parametrize("replacement", ["NaN", "Infinity", "-Infinity", '3,"priority":1'])
def test_verify_refuses_nonfinite_numbers_and_duplicate_keys(replacement):
    text = _export(priority=1).replace('"priority":1', f'"priority":{replacement}')
    with pytest.raises(PacketRefused, match="^not strict JSON$"):
        verify_packet(text)


@pytest.mark.parametrize(("example", "options"), [
    ({**EXAMPLE, LEAK: LEAK}, {}),
    ({"state": EXAMPLE["state"]}, {}),
    ({**EXAMPLE, "priority": True}, {}),
    ({**EXAMPLE, "label": [LEAK]}, {}),
    ([LEAK], {}),
    ({**EXAMPLE, "label": {LEAK: LEAK}}, {}),
    (EXAMPLE, {"digest": LEAK}),
    (EXAMPLE, {"origin": LEAK}),
    (EXAMPLE, {LEAK: LEAK}),
])
def test_export_refuses_input_outside_the_allowlist(example, options):
    with pytest.raises(PacketRefused) as refused:
        export_packet(example, **{"contract": "issue-state", **options})
    assert LEAK not in str(refused.value)


def test_export_refuses_key_that_serializes_as_a_different_name():
    class LabelAlias(str):
        def __hash__(self):
            return hash("label")

        def __eq__(self, other):
            return other == "label"

    example = EXAMPLE.copy()
    example[LabelAlias(LEAK)] = example.pop("label")
    with pytest.raises(PacketRefused) as refused:
        export_packet(example, contract="issue-state")
    assert LEAK not in str(refused.value)


@pytest.mark.parametrize(("changes", "error"), [
    ({"state": "open"}, "state: not a synthetic value"),
    ({"category": "owner/repo#123"}, "category: not a synthetic value"),
    ({"category": "TEAM-123"}, "category: not a synthetic value"),
    ({"state": REVISION}, "state: not a synthetic value"),
    ({"label": "a1" * 32}, "label: not a synthetic value"),
    ({"label": "syn-" + "a" * 16}, "label: not a synthetic value"),
    ({"label": "syn-sk-" + "z" * 10 + "-" + "z" * 10}, "label: secret-detected"),
    ({"label": "user@example.org"}, "label: not a synthetic value"),
    ({"label": "192.0.2.1"}, "label: not a synthetic value"),
    ({"label": "2001:db8::1"}, "label: not a synthetic value"),
    ({"label": "node.ts.net"}, "label: private-tailnet-url-detected"),
    ({"label": "100.64.0.1"}, "label: private-tailnet-url-detected"),
    ({"label": "/home/user/repo/file"}, "label: private-host-path-detected"),
    ({"label": "https://example.org"}, "label: not a synthetic value"),
    ({"label": "www.example.org"}, "label: not a synthetic value"),
    ({"label": "mailto:user@example.org"}, "label: not a synthetic value"),
    ({"label": "https://example.org/?sig=fixture"}, "label: presigned-url-detected"),
    ({"label": "Issue was updated"}, "label: not a synthetic value"),
    ({"label": "syn-open\nprovider text"}, "label: not a synthetic value"),
    ({"label": "syn-caf\u00e9"}, "label: not a synthetic value"),
    ({"label": "syn-probe-123"}, "label: not a synthetic value"),
    ({"label": "syn-a"}, "label: not a synthetic value"),
    ({"label": "syn-xx-xx-xx-xx-xx"}, "label: not a synthetic value"),
    ({"label": "syn-" + "z" * 17}, "label: not a synthetic value"),
    ({"label": "syn-" + "z" * 16 + "-" + "y" * 16 + "-" + "x" * 11}, "label: not a synthetic value"),
    ({"label": "z" * 4097}, "label: too long"),
    ({"priority": 0}, "priority: out of range"),
    ({"priority": 6}, "priority: out of range"),
    ({"actionable": 1}, "actionable: wrong type"),
])
def test_export_refuses(changes, error):
    with pytest.raises(PacketRefused) as refused:
        _export(**changes)
    assert str(refused.value) == error
    with pytest.raises(PacketRefused) as refused:
        verify_packet(_resigned(example={**EXAMPLE, **changes}))
    assert str(refused.value) == error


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
        ({"packet_text": _export(priority=OTHER_PRIORITY)}, "digest"),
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
