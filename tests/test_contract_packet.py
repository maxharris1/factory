from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import logging
import os
import subprocess
import traceback
from pathlib import Path

import pytest

import lib.contract_packet as contract_packet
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


def _assert_no_sentinels(surface: str, sentinels: tuple[str, ...]) -> None:
    lowered = surface.lower()
    for sentinel in sentinels:
        assert sentinel not in surface
        assert sentinel.lower() not in lowered


def _assert_refused_without_sentinels(fn, sentinels: tuple[str, ...]) -> PacketRefused:
    with pytest.raises(PacketRefused) as exc_info:
        fn()
    exc = exc_info.value
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert exc.__suppress_context__ is True
    formatted = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    for surface in (
        str(exc),
        repr(exc),
        " ".join(str(arg) for arg in exc.args),
        exc.reason,
        exc.field or "",
        formatted,
    ):
        _assert_no_sentinels(surface, sentinels)
    return exc


def _assert_refused_in_recovery_without_sentinels(
    fn, lookup_key: str, sentinels: tuple[str, ...],
) -> PacketRefused:
    try:
        try:
            {}[lookup_key]
        except KeyError:
            fn()
    except PacketRefused as exc:
        assert exc.__cause__ is None
        assert exc.__suppress_context__ is True
        formatted = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        formatted_exc = traceback.format_exc()
        for surface in (
            str(exc),
            repr(exc),
            " ".join(str(arg) for arg in exc.args),
            exc.reason,
            exc.field or "",
            formatted,
            formatted_exc,
        ):
            _assert_no_sentinels(surface, sentinels)
        return exc
    raise AssertionError("expected PacketRefused")


def test_sentinels_absent_from_public_output_errors_and_diagnostics(caplog, capsys):
    caplog.set_level(logging.DEBUG)

    upstream_key = "UPSTREAM-7891"
    upstream_ref = "private-org/private-repo#94821"
    private_repo = "private-org/private-evidence-repo"
    private_consumer = "private-consumer-tracker-7905"
    private_revision = "f9e8d7c6b5a493827160f9e8d7c6b5a493827160"
    standalone_hash = "7b4c9e1d2f6a8035" * 4
    private_line_a = "PRIVATE-BODY-SENTINEL-ALPHA-7905"
    private_line_b = "PRIVATE-BODY-SENTINEL-OMEGA-99182"
    private_bytes = (
        f"{private_line_a}\n{upstream_key}\n{upstream_ref}\n{private_line_b}\n"
    ).encode("utf-8")
    private_text = private_bytes.decode("utf-8")
    evidence_hex = hashlib.sha256(private_bytes).hexdigest()
    evidence_digest = f"sha256:{evidence_hex}"
    tailnet_sentinel = "sentinel-node-7905.tail9a8b7c.ts.net"
    host_path_sentinel = "/home/sentinel-user-7905/private-vault/evidence.bin"
    presigned_sentinel = "https://sentinel.example.invalid/blob?sig=sentinel7905"

    sentinels = (
        upstream_key,
        upstream_ref,
        private_repo,
        private_consumer,
        private_revision,
        evidence_hex,
        evidence_digest,
        evidence_hex[:16],
        standalone_hash,
        private_line_a,
        private_line_b,
        private_text,
        tailnet_sentinel,
        host_path_sentinel,
        presigned_sentinel,
    )

    example = generate_synthetic_example("issue-state", seed=7)
    packet_text = export_packet(example, contract="issue-state")
    verified = verify_packet(packet_text)
    record = bind_private_record(
        packet_text,
        private_bytes,
        source_repo=private_repo,
        source_revision=private_revision,
        consumer=private_consumer,
    )
    check_binding(
        record,
        packet_text,
        private_bytes,
        source_revision=private_revision,
        consumer=private_consumer,
    )

    assert repr(record) == "PrivateEvidenceRecord()"
    assert str(record) == "PrivateEvidenceRecord()"
    for surface in (packet_text, json.dumps(verified, sort_keys=True), repr(record), str(record)):
        _assert_no_sentinels(surface, sentinels)

    class AliasKey(str):
        def __hash__(self) -> int:
            return hash("label")

        def __eq__(self, other: object) -> bool:
            return other == "label"

    alias_example = dict(example)
    alias_example[AliasKey(upstream_key)] = alias_example.pop("label")

    refusal_calls = [
        lambda: generate_synthetic_example(upstream_key),
        lambda: generate_synthetic_example(upstream_ref),
        lambda: generate_synthetic_example(private_revision),
        lambda: generate_synthetic_example(standalone_hash),
        lambda: generate_synthetic_example(tailnet_sentinel),
        lambda: generate_synthetic_example(host_path_sentinel),
        lambda: generate_synthetic_example(presigned_sentinel),
        lambda: generate_synthetic_example([upstream_key]),
        lambda: generate_synthetic_example("issue-state", seed=upstream_key),
        lambda: generate_synthetic_example("issue-state", version=upstream_key),
        lambda: export_packet(example, contract=upstream_key),
        lambda: export_packet(example, contract=standalone_hash),
        lambda: export_packet(example, contract=tailnet_sentinel),
        lambda: export_packet(example, contract=host_path_sentinel),
        lambda: export_packet(example, contract=presigned_sentinel),
        lambda: export_packet(example, contract="issue-state", version=upstream_key),
        lambda: export_packet([private_line_a], contract="issue-state"),
        lambda: export_packet({**example, upstream_key: "syn-open"}, contract="issue-state"),
        lambda: export_packet({**example, standalone_hash: "syn-open"}, contract="issue-state"),
        lambda: export_packet(alias_example, contract="issue-state"),
        lambda: export_packet({**example, "state": upstream_key}, contract="issue-state"),
        lambda: export_packet({**example, "category": upstream_ref}, contract="issue-state"),
        lambda: export_packet({**example, "label": evidence_hex}, contract="issue-state"),
        lambda: export_packet({**example, "label": private_text}, contract="issue-state"),
        lambda: export_packet({**example, "priority": upstream_key}, contract="issue-state"),
        lambda: export_packet({**example, "actionable": private_line_b}, contract="issue-state"),
        lambda: export_packet(example, contract="issue-state", digest=evidence_digest),
        lambda: export_packet(example, contract="issue-state", origin=upstream_key),
        lambda: export_packet(example, **{"contract": "issue-state", upstream_key: private_text}),
        lambda: verify_packet(f"not-json {upstream_key} {standalone_hash} {private_line_a}"),
        lambda: verify_packet(private_bytes),
        lambda: verify_packet(f'{{"{upstream_key}": "{private_line_a}", "{upstream_key}": "{standalone_hash}"}}'),
        lambda: verify_packet(_resigned(**{upstream_key: private_text})),
        lambda: verify_packet(_resigned(schema=upstream_key)),
        lambda: verify_packet(_resigned(origin=private_line_a)),
        lambda: verify_packet(_resigned(contract=tailnet_sentinel)),
        lambda: verify_packet(_resigned(contract=host_path_sentinel)),
        lambda: verify_packet(_resigned(contract=presigned_sentinel)),
        lambda: verify_packet(json.dumps({**verified, "digest": evidence_digest})),
        lambda: verify_packet(json.dumps({**verified, "digest": upstream_key})),
        lambda: verify_packet(_resigned(example=[private_line_b])),
        lambda: verify_packet(_resigned(example={**example, upstream_key: private_line_a})),
        lambda: verify_packet(_resigned(example={**example, "label": tailnet_sentinel})),
        lambda: verify_packet(_resigned(example={**example, "label": host_path_sentinel})),
        lambda: verify_packet(_resigned(example={**example, "label": presigned_sentinel})),
        lambda: verify_packet(_resigned(example={**example, "state": upstream_ref})),
        lambda: bind_private_record(
            f"bad-{upstream_key}",
            private_bytes,
            source_repo=private_repo,
            source_revision=private_revision,
            consumer=private_consumer,
        ),
        lambda: bind_private_record(
            packet_text,
            private_text,
            source_repo=private_repo,
            source_revision=private_revision,
            consumer=private_consumer,
        ),
        lambda: bind_private_record(
            packet_text,
            private_bytes,
            source_repo=" ",
            source_revision=private_revision,
            consumer=private_consumer,
        ),
        lambda: bind_private_record(
            packet_text,
            private_bytes,
            source_repo=private_repo,
            source_revision=upstream_key,
            consumer=private_consumer,
        ),
        lambda: bind_private_record(
            packet_text,
            private_bytes,
            source_repo=private_repo,
            source_revision=private_revision,
            consumer="",
        ),
        lambda: check_binding(
            upstream_key,
            packet_text,
            private_bytes,
            source_revision=private_revision,
            consumer=private_consumer,
        ),
        lambda: check_binding(
            record,
            f"bad-{private_line_a}",
            private_bytes,
            source_revision=private_revision,
            consumer=private_consumer,
        ),
        lambda: check_binding(
            record,
            packet_text,
            private_bytes,
            source_revision=private_revision,
            consumer=upstream_key,
        ),
        lambda: check_binding(
            record,
            packet_text,
            private_bytes,
            source_revision=REVISION,
            consumer=private_consumer,
        ),
        lambda: check_binding(
            record,
            packet_text,
            private_bytes + b"-extra",
            source_revision=private_revision,
            consumer=private_consumer,
        ),
        lambda: check_binding(
            record,
            _export(priority=OTHER_PRIORITY),
            private_bytes,
            source_revision=private_revision,
            consumer=private_consumer,
        ),
    ]
    for call in refusal_calls:
        _assert_refused_without_sentinels(call, sentinels)
        _assert_refused_in_recovery_without_sentinels(call, upstream_key, sentinels)

    for call, expected in (
        (lambda: verify_packet("null"), ("not an object", None)),
        (lambda: verify_packet("{"), ("not strict JSON", None)),
        (lambda: verify_packet(f'{{"contract": "{upstream_key}", "broken": '), ("not strict JSON", None)),
        (lambda: generate_synthetic_example(tailnet_sentinel), ("private-tailnet-url-detected", "contract")),
        (lambda: generate_synthetic_example("issue-state", seed=10**5000), ("invalid seed", "seed")),
        (
            lambda: export_packet({**example, "label": tailnet_sentinel}, contract="issue-state"),
            ("private-tailnet-url-detected", "label"),
        ),
        (
            lambda: export_packet({**example, "label": host_path_sentinel}, contract="issue-state"),
            ("private-host-path-detected", "label"),
        ),
        (
            lambda: export_packet({**example, "label": presigned_sentinel}, contract="issue-state"),
            ("presigned-url-detected", "label"),
        ),
    ):
        exc = _assert_refused_without_sentinels(call, sentinels)
        assert (exc.reason, exc.field) == expected
        recovery_exc = _assert_refused_in_recovery_without_sentinels(call, upstream_key, sentinels)
        assert (recovery_exc.reason, recovery_exc.field) == expected

    try:
        {}[upstream_key]
    except KeyError:
        assert verify_packet(packet_text) == verified
        assert generate_synthetic_example("issue-state", seed=7) == example

    for bad_record, expected_field in (
        (
            PrivateEvidenceRecord(private_repo, private_revision, None, verified["digest"], evidence_digest),
            "consumer",
        ),
        (
            PrivateEvidenceRecord(private_repo, 123, private_consumer, verified["digest"], evidence_digest),
            "source_revision",
        ),
        (
            PrivateEvidenceRecord(private_repo, private_revision, private_consumer, b"bad", evidence_digest),
            "digest",
        ),
        (
            PrivateEvidenceRecord(private_repo, private_revision, private_consumer, verified["digest"], None),
            "evidence",
        ),
    ):
        exc = _assert_refused_without_sentinels(
            lambda r=bad_record: check_binding(
                r,
                packet_text,
                private_bytes,
                source_revision=private_revision,
                consumer=private_consumer,
            ),
            sentinels,
        )
        assert (exc.reason, exc.field) == ("does not match the private record", expected_field)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert caplog.records == []
    assert caplog.text == ""


def test_module_has_no_publish_path(monkeypatch):
    source = Path(contract_packet.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    allowed_imports = {"hashlib", "hmac", "json", "re"}
    allowed_from_imports = {
        "__future__": {"annotations"},
        "collections.abc": {"Mapping"},
        "dataclasses": {"dataclass", "field"},
        "types": {"MappingProxyType"},
        "typing": {"NoReturn"},
        "lib.artifact_store": {"ArtifactRefused", "scan_public_text"},
    }
    forbidden_call_names = {"open", "print", "exec", "eval", "__import__", "compile"}
    forbidden_attr_calls = {
        "publish", "upload", "send", "post", "put", "urlopen", "request", "write_text", "write_bytes", "Popen", "run",
    }

    seen_artifact_store_imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name in allowed_imports, f"unexpected import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative imports are disallowed"
            assert node.module in allowed_from_imports, f"unexpected import-from module: {node.module}"
            imported = {alias.name for alias in node.names}
            assert "*" not in imported
            assert imported <= allowed_from_imports[node.module], (
                f"unexpected symbols from {node.module}: {imported - allowed_from_imports[node.module]}"
            )
            if node.module == "lib.artifact_store":
                seen_artifact_store_imports |= imported
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_call_names, f"forbidden call: {node.func.id}"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attr_calls, f"forbidden call: .{node.func.attr}"

    assert seen_artifact_store_imports == {"ArtifactRefused", "scan_public_text"}

    forbidden_public_tokens = ("publish", "upload", "send", "post", "http", "socket", "subprocess", "store", "write")
    for name in vars(contract_packet):
        if name.startswith("_"):
            continue
        assert not any(token in name.lower() for token in forbidden_public_tokens), f"unexpected public symbol: {name}"

    def _forbid(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("subprocess or shell execution must not occur")

    monkeypatch.setattr(subprocess, "run", _forbid)
    monkeypatch.setattr(os, "popen", _forbid)

    example = generate_synthetic_example("issue-state", seed=3)
    packet_text = export_packet(example, contract="issue-state")
    verify_packet(packet_text)
    record = bind_private_record(
        packet_text, EVIDENCE, source_repo=SOURCE_REPO, source_revision=REVISION, consumer=CONSUMER,
    )
    check_binding(record, packet_text, EVIDENCE, source_revision=REVISION, consumer=CONSUMER)
    with pytest.raises(PacketRefused):
        verify_packet("not-json")
    with pytest.raises(PacketRefused):
        export_packet({**example, "label": "node.ts.net"}, contract="issue-state")
    with pytest.raises(PacketRefused):
        check_binding(record, packet_text, EVIDENCE, source_revision=REVISION, consumer="other-consumer")
