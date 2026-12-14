from __future__ import annotations

import argparse
import errno
import json
import os
import re
import shlex
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

import yaml

from lib.evidence.receipt import EvidenceReceipt, Status as ReceiptStatus, Verification, read_record
from lib.factory_md import FactoryConfig, load_factory_md, parse_factory_md
from lib.feeder_gates import PathPolicy, parse_gate_lines
from lib.initiative_acceptance import AcceptanceRun, Check, Verdict, accept
from lib.initiative_evidence import Proof, Rollup, rollup
from lib.initiative_graph import DEFAULT_SEARCH_BUDGET, GraphValidation, InitiativeGraph, ReadySet, Ticket
from lib.initiative_publish import (
    AuthorizationError,
    BatchPlan,
    DraftTicket,
    LinearTrackerClient,
    PublishAuthorization,
    PublishError,
    PublishHalted,
    PublishManifest,
    StoredTicket,
    TrackerClient,
    TrackerPermissionError,
    extract_program_key,
    plan_batch,
    program_key,
    stage_publish,
)
from lib.initiative_requirements import (
    DesignAsset,
    Exclusion,
    Initiative,
    Outcome,
    ProofMethod,
    ScopeDecision,
    Slice,
)
from lib.load import load_yaml
from lib.orch_yml import DEFAULT_INTAKE_LABEL
from lib.schema import TICKETS
from lib.split_coverage import CoverageReport, Deferral, check_coverage, claims_from_child

TrackerName = Literal["github", "linear"]

_RECEIPT_STATUSES = frozenset({"verified", "wrong-revision", "wrong-criterion", "expired", "absent", "digest-mismatch"})
_BUNDLE_KEYS = frozenset(
    {
        "initiative",
        "initiative_id",
        "repo",
        "drafts",
        "tickets",
        "policies",
        "configs",
        "intake_labels",
        "intake_states",
        "done",
        "in_flight",
        "blocked",
        "merged",
        "evidence",
        "acceptance",
        "deferrals",
    }
)
_INITIATIVE_KEYS = frozenset(
    {"id", "version", "slices", "outcomes", "proof_methods", "exclusions", "design_assets", "suggestions", "removals"}
)
_STORE_VERSION = 1
_PREFIX_CHARS = re.compile(r"[^A-Za-z0-9]+")


class InitiativeCliError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: {message}", file=sys.stderr)
        raise ValueError(message)


@dataclass(frozen=True)
class InitiativeBundle:
    initiative_id: str
    initiative: Initiative | None
    drafts: tuple[DraftTicket, ...]
    policies: dict[str, PathPolicy]
    configs: dict[str, FactoryConfig]
    intake_labels: dict[str, str] | None
    intake_states: dict[str, str] | None
    done: tuple[str, ...]
    in_flight: tuple[str, ...]
    blocked: tuple[str, ...]
    merged: tuple[str, ...]
    evidence: tuple[Proof, ...]
    checks: tuple[Check, ...]
    acceptance_head: str | None
    deferrals: tuple[Deferral, ...]


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _req_str(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InitiativeCliError(f"{where} must be a non-empty string")
    return value.strip()


def _opt_str(value: object, where: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InitiativeCliError(f"{where} must be a string")
    return value


def _str_tuple(value: object, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise InitiativeCliError(f"{where} must be a list of strings")
    return tuple(_req_str(item, f"{where}[{idx}]") for idx, item in enumerate(value))


def _load_structured(path: Path, label: str) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise InitiativeCliError(f"cannot read {label} {path}: {exc}") from exc
    try:
        return load_yaml(text)
    except yaml.YAMLError as exc:
        raise InitiativeCliError(f"{path}: invalid {label}: {exc}") from None


def _write_atomic(path: Path, payload: object) -> None:
    if path.is_dir():
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _validate_output_path(path: Path, label: str) -> str | None:
    if not path.name or path.name in (".", ".."):
        return f"{label} {path} must be a file path, not a directory"
    if path.is_dir():
        return f"{label} {path} is a directory; pass a file path"
    probe = path.parent
    while True:
        if probe.exists() or probe.is_symlink():
            if not probe.is_dir():
                return f"{label} {path} has non-directory parent {probe}"
            if not os.access(probe, os.W_OK | os.X_OK):
                return f"{label} parent directory {probe} is not writable"
            break
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    return None


def _save_manifest_or_recover(
    manifest_out: Path,
    manifest: PublishManifest,
) -> tuple[Path | None, str | None, str | None]:
    payload = manifest.to_dict()
    try:
        _write_atomic(manifest_out, payload)
        return manifest_out, None, None
    except OSError as exc:
        serialized = render_json(payload)
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="orch-initiative-manifest-",
                suffix=".json",
                delete=False,
            ) as handle:
                handle.write(serialized)
                recovery_path = Path(handle.name)
            return (
                recovery_path,
                f"failed to write manifest {manifest_out}: {exc}; saved recovery manifest to {recovery_path}",
                None,
            )
        except OSError as fallback_exc:
            return (
                None,
                f"failed to write manifest {manifest_out}: {exc} (recovery save failed: {fallback_exc})",
                serialized,
            )


def _format_resume_command(
    args: argparse.Namespace,
    *,
    resume_path: Path,
    actor: str,
    tracker: str,
) -> str:
    parts = ["orch", "initiative", "publish", "--spec", str(args.spec)]
    if args.evidence is not None:
        parts.extend(["--evidence", str(args.evidence)])
    if args.acceptance is not None:
        parts.extend(["--acceptance", str(args.acceptance)])
    if args.configs is not None:
        parts.extend(["--configs", str(args.configs)])
    for entry in args.factory or ():
        parts.extend(["--factory", entry])
    for item in args.done or ():
        parts.extend(["--done", item])
    for item in args.in_flight or ():
        parts.extend(["--in-flight", item])
    for item in args.blocked or ():
        parts.extend(["--blocked", item])
    for item in args.merged or ():
        parts.extend(["--merged", item])
    if args.search_budget != DEFAULT_SEARCH_BUDGET:
        parts.extend(["--search-budget", str(args.search_budget)])
    if args.store is not None:
        parts.extend(["--store", str(args.store)])
    parts.extend(["--resume", str(resume_path), "--authorize", "--actor", actor, "--tracker", tracker])
    if args.json:
        parts.append("--json")
    return shlex.join(parts)


def _same_manifest_progress(before: PublishManifest, after: PublishManifest) -> bool:
    if before.activated != after.activated or before.entries.keys() != after.entries.keys():
        return False
    return all(
        (
            before.entries[tid].external_id,
            before.entries[tid].dependencies,
            before.entries[tid].conflicts,
            before.entries[tid].readback_verified,
            before.entries[tid].activated,
        )
        == (
            after.entries[tid].external_id,
            after.entries[tid].dependencies,
            after.entries[tid].conflicts,
            after.entries[tid].readback_verified,
            after.entries[tid].activated,
        )
        for tid in before.entries
    )


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _split_ids(values: Sequence[str] | None) -> tuple[str, ...]:
    if not values:
        return ()
    out: list[str] = []
    for raw in values:
        for part in raw.split(","):
            token = part.strip()
            if not token:
                raise InitiativeCliError(f"empty identifier in {raw!r}")
            out.append(token)
    return tuple(dict.fromkeys(out))


def _merge_ids(base: tuple[str, ...], extra: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*base, *extra)))


def _parse_design_asset(raw: object, where: str) -> DesignAsset:
    if not isinstance(raw, Mapping):
        raise InitiativeCliError(f"{where} must be a mapping")
    return DesignAsset(
        id=_req_str(raw.get("id"), f"{where}.id"),
        path=_req_str(raw.get("path"), f"{where}.path"),
        version=_req_str(raw.get("version"), f"{where}.version"),
    )


def _parse_proof_method(raw: object, where: str) -> ProofMethod:
    if not isinstance(raw, Mapping):
        raise InitiativeCliError(f"{where} must be a mapping")
    return ProofMethod(
        id=_req_str(raw.get("id"), f"{where}.id"),
        method=_req_str(raw.get("method"), f"{where}.method"),
    )


def _parse_initiative(raw: object, where: str) -> Initiative:
    if not isinstance(raw, Mapping):
        raise InitiativeCliError(f"{where} must be a mapping")
    if unknown := sorted(set(map(str, raw)) - _INITIATIVE_KEYS):
        raise InitiativeCliError(f"{where} has unknown keys: {', '.join(unknown)}")
    version = raw.get("version", 1)
    if not _is_int(version):
        raise InitiativeCliError(f"{where}.version must be a positive integer")

    def _list(key: str, *, required: bool = False) -> list[object]:
        if key not in raw or raw[key] is None:
            if required:
                raise InitiativeCliError(f"{where}.{key} is required")
            return []
        val = raw[key]
        if not isinstance(val, list):
            raise InitiativeCliError(f"{where}.{key} must be a list")
        return val

    slices = tuple(
        Slice(
            id=_req_str(m.get("id"), f"{where}.slices[{i}].id"),
            ticket=_req_str(m.get("ticket"), f"{where}.slices[{i}].ticket"),
        )
        for i, item in enumerate(_list("slices", required=True))
        for m in (_as_mapping(item, f"{where}.slices[{i}]"),)
    )
    proof_methods = tuple(
        _parse_proof_method(item, f"{where}.proof_methods[{i}]")
        for i, item in enumerate(_list("proof_methods", required=True))
    )
    design_assets = tuple(
        _parse_design_asset(item, f"{where}.design_assets[{i}]")
        for i, item in enumerate(_list("design_assets"))
    )
    exclusions = tuple(
        Exclusion(
            id=_req_str(m.get("id"), f"{where}.exclusions[{i}].id"),
            text=_req_str(m.get("text"), f"{where}.exclusions[{i}].text"),
            source=_req_str(m.get("source"), f"{where}.exclusions[{i}].source"),
        )
        for i, item in enumerate(_list("exclusions"))
        for m in (_as_mapping(item, f"{where}.exclusions[{i}]"),)
    )
    removals = tuple(
        ScopeDecision(
            outcome_id=_req_str(m.get("outcome_id"), f"{where}.removals[{i}].outcome_id"),
            reason=_req_str(m.get("reason"), f"{where}.removals[{i}].reason"),
            source=_req_str(m.get("source"), f"{where}.removals[{i}].source"),
        )
        for i, item in enumerate(_list("removals"))
        for m in (_as_mapping(item, f"{where}.removals[{i}]"),)
    )
    outcomes = tuple(
        Outcome(
            id=_req_str(m.get("id"), f"{where}.outcomes[{i}].id"),
            text=_req_str(m.get("text"), f"{where}.outcomes[{i}].text"),
            source=_req_str(m.get("source"), f"{where}.outcomes[{i}].source"),
            owner_id=_req_str(m.get("owner_id"), f"{where}.outcomes[{i}].owner_id"),
            proof_ids=_str_tuple(m.get("proof_ids"), f"{where}.outcomes[{i}].proof_ids"),
            asset_ids=_str_tuple(m.get("asset_ids"), f"{where}.outcomes[{i}].asset_ids"),
        )
        for i, item in enumerate(_list("outcomes", required=True))
        for m in (_as_mapping(item, f"{where}.outcomes[{i}]"),)
    )
    suggestions = _str_tuple(raw.get("suggestions"), f"{where}.suggestions")
    try:
        return Initiative(
            id=_req_str(raw.get("id"), f"{where}.id"),
            version=cast(int, version),
            slices=slices,
            outcomes=outcomes,
            proof_methods=proof_methods,
            exclusions=exclusions,
            design_assets=design_assets,
            suggestions=suggestions,
            removals=removals,
        )
    except ValueError as exc:
        raise InitiativeCliError(f"{where}: {exc}") from exc


def _as_mapping(value: object, where: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise InitiativeCliError(f"{where} must be a mapping")
    return value


def _parse_receipt(raw: object, where: str) -> EvidenceReceipt:
    if not isinstance(raw, Mapping):
        raise InitiativeCliError(f"{where} must be a mapping")
    try:
        if "version" in raw:
            return read_record(raw)
        return EvidenceReceipt(**dict(raw))
    except (TypeError, ValueError) as exc:
        raise InitiativeCliError(f"{where}: {exc}") from exc


def _parse_verification(raw: object, where: str) -> Verification:
    if not isinstance(raw, Mapping):
        raise InitiativeCliError(f"{where} must be a mapping")
    status = raw.get("status")
    if not isinstance(status, str) or status not in _RECEIPT_STATUSES:
        raise InitiativeCliError(f"{where}.status must be one of {sorted(_RECEIPT_STATUSES)}: {status!r}")
    receipt_raw = raw.get("receipt")
    receipt = None if receipt_raw is None else _parse_receipt(receipt_raw, f"{where}.receipt")
    return Verification(cast(ReceiptStatus, status), receipt=receipt)


def _parse_evidence_list(raw: object, where: str) -> tuple[Proof, ...]:
    if raw is None:
        return ()
    if isinstance(raw, Mapping):
        if "evidence" not in raw:
            raise InitiativeCliError(f"{where} mapping must contain an 'evidence' list")
        raw = raw["evidence"]
    if not isinstance(raw, list):
        raise InitiativeCliError(f"{where} must be a list")
    out: list[Proof] = []
    for idx, item in enumerate(raw):
        loc = f"{where}[{idx}]"
        if not isinstance(item, Mapping):
            raise InitiativeCliError(f"{loc} must be a mapping")
        passed = item.get("passed")
        if not isinstance(passed, bool):
            raise InitiativeCliError(f"{loc}.passed must be a boolean")
        assets_raw = item.get("assets", [])
        if not isinstance(assets_raw, list):
            raise InitiativeCliError(f"{loc}.assets must be a list")
        out.append(
            Proof(
                outcome_id=_req_str(item.get("outcome_id"), f"{loc}.outcome_id"),
                slice_id=_req_str(item.get("slice_id"), f"{loc}.slice_id"),
                proof=_parse_proof_method(item.get("proof"), f"{loc}.proof"),
                assets=tuple(_parse_design_asset(a, f"{loc}.assets[{j}]") for j, a in enumerate(assets_raw)),
                verification=_parse_verification(item.get("verification"), f"{loc}.verification"),
                passed=passed,
            )
        )
    return tuple(out)


def _parse_acceptance(raw: object, where: str) -> tuple[str | None, tuple[Check, ...]]:
    if raw is None:
        return None, ()
    if not isinstance(raw, Mapping):
        raise InitiativeCliError(f"{where} must be a mapping")
    head = raw.get("head")
    if head is not None and not isinstance(head, str):
        raise InitiativeCliError(f"{where}.head must be a 40-character SHA string")
    checks_raw = raw.get("checks", [])
    if not isinstance(checks_raw, list):
        raise InitiativeCliError(f"{where}.checks must be a list")
    checks: list[Check] = []
    for idx, item in enumerate(checks_raw):
        loc = f"{where}.checks[{idx}]"
        if not isinstance(item, Mapping):
            raise InitiativeCliError(f"{loc} must be a mapping")
        passed = item.get("passed")
        if not isinstance(passed, bool):
            raise InitiativeCliError(f"{loc}.passed must be a boolean")
        assets_raw = item.get("assets", [])
        if not isinstance(assets_raw, list):
            raise InitiativeCliError(f"{loc}.assets must be a list")
        checks.append(
            Check(
                outcome_id=_req_str(item.get("outcome_id"), f"{loc}.outcome_id"),
                proof=_parse_proof_method(item.get("proof"), f"{loc}.proof"),
                assets=tuple(_parse_design_asset(a, f"{loc}.assets[{j}]") for j, a in enumerate(assets_raw)),
                head=_req_str(item.get("head"), f"{loc}.head"),
                verification=_parse_verification(item.get("verification"), f"{loc}.verification"),
                passed=passed,
            )
        )
    return head, tuple(checks)


def _parse_config_entry(repo: str, raw: object, *, base_dir: Path, where: str) -> FactoryConfig:
    if isinstance(raw, str):
        path = Path(raw)
        if not path.is_absolute():
            path = base_dir / path
        config, findings = load_factory_md(path)
        errors = [item.message for item in findings if item.severity == "error"]
        if config is None or errors:
            raise InitiativeCliError(f"{where} ({path}): {errors[0] if errors else 'invalid factory.md'}")
        return config
    if isinstance(raw, Mapping):
        front_matter = yaml.safe_dump(dict(raw), sort_keys=False)
        config, findings = parse_factory_md(f"---\n{front_matter}---\n", strict=True)
        errors = [item.message for item in findings if item.severity == "error"]
        if config is None or errors:
            raise InitiativeCliError(f"{where} ({repo}): {errors[0] if errors else 'invalid factory config'}")
        return config
    raise InitiativeCliError(f"{where} ({repo}) must be a factory config mapping or path")


def _parse_configs(raw: object, *, base_dir: Path, where: str) -> dict[str, FactoryConfig]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise InitiativeCliError(f"{where} must be a mapping of repo -> factory config")
    out: dict[str, FactoryConfig] = {}
    for repo, entry in raw.items():
        key = _req_str(repo, f"{where} key").lower()
        out[key] = _parse_config_entry(key, entry, base_dir=base_dir, where=f"{where}[{key}]")
    return out


def _parse_policies(raw: object, where: str) -> dict[str, PathPolicy]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise InitiativeCliError(f"{where} must be a mapping of repo -> path policy")
    out: dict[str, PathPolicy] = {}
    for repo, entry in raw.items():
        key = _req_str(repo, f"{where} key").lower()
        if not isinstance(entry, Mapping):
            raise InitiativeCliError(f"{where}[{key}] must be a mapping")
        max_holders = entry.get("max_holders", 1)
        if not _is_int(max_holders) or cast(int, max_holders) < 1:
            raise InitiativeCliError(f"{where}[{key}].max_holders must be a positive integer")
        out[key] = PathPolicy(
            shared=_str_tuple(entry.get("shared"), f"{where}[{key}].shared"),
            exclusive=_str_tuple(entry.get("exclusive"), f"{where}[{key}].exclusive"),
            max_holders=cast(int, max_holders),
        )
    return out


def _parse_str_map(raw: object, where: str) -> dict[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise InitiativeCliError(f"{where} must be a mapping")
    return {_req_str(k, f"{where} key").lower(): _req_str(v, f"{where}[{k}]") for k, v in raw.items()}


def _parse_drafts(raw: object, *, default_repo: str, where: str) -> tuple[DraftTicket, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise InitiativeCliError(f"{where} must be a list")
    drafts: list[DraftTicket] = []
    for idx, item in enumerate(raw):
        loc = f"{where}[{idx}]"
        if not isinstance(item, Mapping):
            raise InitiativeCliError(f"{loc} must be a mapping")
        priority = item.get("priority")
        if priority is not None and (isinstance(priority, bool) or not isinstance(priority, (int, str))):
            raise InitiativeCliError(f"{loc}.priority must be an integer, string or null")
        risk = item.get("risk", "low")
        if risk not in ("low", "high"):
            raise InitiativeCliError(f"{loc}.risk must be 'low' or 'high': {risk!r}")
        try:
            ticket = Ticket(
                id=_req_str(item.get("id"), f"{loc}.id"),
                repo=_req_str(item.get("repo", default_repo), f"{loc}.repo"),
                depends_on=_str_tuple(item.get("depends_on"), f"{loc}.depends_on"),
                touches=_str_tuple(item.get("touches"), f"{loc}.touches"),
                conflicts_with=_str_tuple(item.get("conflicts_with"), f"{loc}.conflicts_with"),
                priority=priority,
            )
            drafts.append(
                DraftTicket(
                    ticket=ticket,
                    risk=cast(Literal["low", "high"], risk),
                    title=_opt_str(item.get("title"), f"{loc}.title"),
                    body=_opt_str(item.get("body"), f"{loc}.body"),
                    labels=_str_tuple(item.get("labels"), f"{loc}.labels"),
                )
            )
        except ValueError as exc:
            raise InitiativeCliError(f"{loc}: {exc}") from exc
    return tuple(drafts)


def _parse_deferrals(raw: object, where: str) -> tuple[Deferral, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise InitiativeCliError(f"{where} must be a list")
    out: list[Deferral] = []
    for idx, item in enumerate(raw):
        loc = f"{where}[{idx}]"
        if not isinstance(item, Mapping):
            raise InitiativeCliError(f"{loc} must be a mapping")
        out.append(
            Deferral(
                outcome_id=_req_str(item.get("outcome_id"), f"{loc}.outcome_id"),
                decision=_req_str(item.get("decision"), f"{loc}.decision"),
                destination=_req_str(item.get("destination"), f"{loc}.destination"),
            )
        )
    return tuple(out)


def _parse_factory_flag(entry: str) -> tuple[str, Path]:
    if "=" not in entry:
        raise InitiativeCliError(f"--factory expects OWNER/NAME=PATH, got {entry!r}")
    repo, raw_path = entry.split("=", 1)
    repo = repo.strip().lower()
    if "/" not in repo or not raw_path.strip():
        raise InitiativeCliError(f"--factory expects OWNER/NAME=PATH, got {entry!r}")
    return repo, Path(raw_path.strip())


def load_bundle(
    spec_path: Path,
    *,
    evidence_path: Path | None = None,
    acceptance_path: Path | None = None,
    configs_path: Path | None = None,
    factory_flags: Sequence[str] = (),
    done: Sequence[str] = (),
    in_flight: Sequence[str] = (),
    blocked: Sequence[str] = (),
    merged: Sequence[str] = (),
) -> InitiativeBundle:
    raw = _load_structured(spec_path, "initiative spec")
    if not isinstance(raw, Mapping):
        raise InitiativeCliError(f"{spec_path}: initiative spec must be a mapping")

    if "outcomes" in raw and "slices" in raw and "initiative" not in raw:
        initiative = _parse_initiative(raw, str(spec_path))
        bundle_map: Mapping[str, object] = {}
    else:
        if unknown := sorted(set(map(str, raw)) - _BUNDLE_KEYS):
            raise InitiativeCliError(f"{spec_path}: unknown keys {', '.join(unknown)}")
        if "drafts" in raw and "tickets" in raw:
            raise InitiativeCliError(f"{spec_path}: specify either 'drafts' or 'tickets', not both")
        initiative = (
            _parse_initiative(raw["initiative"], f"{spec_path}:initiative") if raw.get("initiative") is not None else None
        )
        bundle_map = raw

    explicit_id = bundle_map.get("initiative_id")
    if explicit_id is not None:
        explicit_id = _req_str(explicit_id, f"{spec_path}:initiative_id")
    if initiative is not None and explicit_id is not None and explicit_id != initiative.id:
        raise InitiativeCliError(
            f"{spec_path}: initiative_id {explicit_id!r} disagrees with initiative.id {initiative.id!r}"
        )
    initiative_id = initiative.id if initiative is not None else (explicit_id or spec_path.stem)

    default_repo = _req_str(bundle_map.get("repo", "default"), f"{spec_path}:repo")
    raw_drafts = bundle_map.get("drafts") if "drafts" in bundle_map else bundle_map.get("tickets")
    drafts = _parse_drafts(raw_drafts, default_repo=default_repo, where=f"{spec_path}:drafts")
    policies = _parse_policies(bundle_map.get("policies"), f"{spec_path}:policies")
    configs = _parse_configs(bundle_map.get("configs"), base_dir=spec_path.parent, where=f"{spec_path}:configs")

    if configs_path is not None:
        extra_raw = _load_structured(configs_path, "configs")
        configs.update(_parse_configs(extra_raw, base_dir=configs_path.parent, where=str(configs_path)))
    for flag in factory_flags:
        repo, path = _parse_factory_flag(flag)
        configs[repo] = _parse_config_entry(repo, str(path), base_dir=Path.cwd(), where="--factory")

    intake_labels = _parse_str_map(bundle_map.get("intake_labels"), f"{spec_path}:intake_labels")
    intake_states = _parse_str_map(bundle_map.get("intake_states"), f"{spec_path}:intake_states")

    bundle_done = _merge_ids(_str_tuple(bundle_map.get("done"), f"{spec_path}:done"), _split_ids(done))
    bundle_in_flight = _merge_ids(
        _str_tuple(bundle_map.get("in_flight"), f"{spec_path}:in_flight"), _split_ids(in_flight)
    )
    bundle_blocked = _merge_ids(_str_tuple(bundle_map.get("blocked"), f"{spec_path}:blocked"), _split_ids(blocked))
    bundle_merged = _merge_ids(_str_tuple(bundle_map.get("merged"), f"{spec_path}:merged"), _split_ids(merged))

    if evidence_path is not None:
        ev_raw = _load_structured(evidence_path, "evidence")
        evidence = _parse_evidence_list(ev_raw, str(evidence_path))
    else:
        evidence = _parse_evidence_list(bundle_map.get("evidence"), f"{spec_path}:evidence")

    if acceptance_path is not None:
        acc_raw = _load_structured(acceptance_path, "acceptance")
        acceptance_head, checks = _parse_acceptance(acc_raw, str(acceptance_path))
    else:
        acceptance_head, checks = _parse_acceptance(bundle_map.get("acceptance"), f"{spec_path}:acceptance")

    deferrals = _parse_deferrals(bundle_map.get("deferrals"), f"{spec_path}:deferrals")

    return InitiativeBundle(
        initiative_id=initiative_id,
        initiative=initiative,
        drafts=drafts,
        policies=policies,
        configs=configs,
        intake_labels=intake_labels,
        intake_states=intake_states,
        done=bundle_done,
        in_flight=bundle_in_flight,
        blocked=bundle_blocked,
        merged=bundle_merged,
        evidence=evidence,
        checks=checks,
        acceptance_head=acceptance_head,
        deferrals=deferrals,
    )


class _BaseFileTrackerStore:
    tracker: TrackerName

    def __init__(self, path: Path, *, require_existing: bool = False) -> None:
        self._path = path
        self._require_existing = require_existing
        self._state = self._load()

    def _default_state(self) -> dict[str, Any]:
        return {
            "version": _STORE_VERSION,
            "tracker": self.tracker,
            "next_id": 1,
            "prefix_by_repo": {},
            "denied_repos": [],
            "tickets": [],
        }

    def _load(self) -> dict[str, Any]:
        if not self._path.exists():
            if self._require_existing:
                raise PublishError(f"tracker store {self._path} does not exist")
            return self._default_state()
        raw = _load_structured(self._path, "tracker store")
        if not isinstance(raw, Mapping):
            raise PublishError(f"tracker store {self._path} must be a JSON object")
        if raw.get("version") != _STORE_VERSION:
            raise PublishError(f"tracker store {self._path} version must be {_STORE_VERSION}")
        if raw.get("tracker") != self.tracker:
            raise PublishError(
                f"tracker store {self._path} is for {raw.get('tracker')!r}, not {self.tracker!r}"
            )
        next_id = raw.get("next_id", 1)
        if not _is_int(next_id) or cast(int, next_id) < 1:
            raise PublishError(f"tracker store {self._path} next_id must be a positive integer")
        prefixes = raw.get("prefix_by_repo") or {}
        if not isinstance(prefixes, Mapping):
            raise PublishError(f"tracker store {self._path} prefix_by_repo must be a mapping")
        denied = raw.get("denied_repos") or []
        if not isinstance(denied, list):
            raise PublishError(f"tracker store {self._path} denied_repos must be a list")
        tickets = raw.get("tickets") or []
        if not isinstance(tickets, list) or not all(isinstance(t, Mapping) for t in tickets):
            raise PublishError(f"tracker store {self._path} tickets must be a list of objects")
        state = self._default_state()
        state["next_id"] = cast(int, next_id)
        state["prefix_by_repo"] = {str(k): str(v) for k, v in prefixes.items()}
        state["denied_repos"] = [str(r).strip().lower() for r in denied]
        state["tickets"] = [dict(t) for t in tickets]
        return state

    def _save(self) -> None:
        _write_atomic(self._path, self._state)

    def _to_stored(self, raw: Mapping[str, Any]) -> StoredTicket:
        return StoredTicket(
            repo=str(raw["repo"]),
            external_id=str(raw["external_id"]),
            title=str(raw["title"]),
            body=str(raw["body"]),
            labels=tuple(str(label) for label in raw.get("labels", ())),
            state=str(raw.get("state", "open")),
            active=bool(raw.get("active", False)),
            linear_blocked_by=tuple((str(k), None if st is None else str(st)) for k, st in raw.get("linear_blocked_by", ())),
        )

    def _record_dict(self, ticket: StoredTicket) -> dict[str, Any]:
        return {
            "repo": ticket.repo,
            "external_id": ticket.external_id,
            "title": ticket.title,
            "body": ticket.body,
            "labels": list(ticket.labels),
            "state": ticket.state,
            "active": ticket.active,
            "linear_blocked_by": [[k, st] for k, st in ticket.linear_blocked_by],
        }

    def _find_index(self, repo: str, external_id: str) -> int:
        norm = repo.strip().lower()
        for idx, raw in enumerate(self._state["tickets"]):
            if str(raw["repo"]).strip().lower() == norm and str(raw["external_id"]) == external_id:
                return idx
        raise PublishError(f"ticket {norm}#{external_id} not found in tracker store {self._path}")

    def check_permissions(self, repo: str) -> None:
        norm = repo.strip().lower()
        if norm in self._state["denied_repos"]:
            raise TrackerPermissionError(f"missing write permission for repo {norm}")

    def find_by_program_key(self, repo: str, program_key: str) -> Sequence[StoredTicket]:
        norm = repo.strip().lower()
        matches: list[StoredTicket] = []
        for raw in self._state["tickets"]:
            if str(raw["repo"]).strip().lower() != norm:
                continue
            ticket = self._to_stored(raw)
            try:
                key = extract_program_key(ticket.body)
            except PublishError:
                continue
            if key == program_key:
                matches.append(ticket)
        return tuple(matches)

    def update_ticket(self, repo: str, external_id: str, *, body: str) -> StoredTicket:
        self.check_permissions(repo)
        idx = self._find_index(repo, external_id)
        updated = replace(self._to_stored(self._state["tickets"][idx]), body=body)
        self._state["tickets"][idx] = self._record_dict(updated)
        self._save()
        return updated

    def read_ticket(self, repo: str, external_id: str) -> StoredTicket:
        idx = self._find_index(repo, external_id)
        return self._to_stored(self._state["tickets"][idx])


class GitHubFileTrackerStore(_BaseFileTrackerStore):
    tracker: TrackerName = "github"

    def create_ticket(
        self, repo: str, *, title: str, body: str, labels: Sequence[str] = (), program_key: str
    ) -> StoredTicket:
        self.check_permissions(repo)
        next_id = int(self._state["next_id"])
        self._state["next_id"] = next_id + 1
        created = StoredTicket(
            repo=repo,
            external_id=str(next_id),
            title=title,
            body=body,
            labels=tuple(labels),
            state="open",
            active=False,
        )
        self._state["tickets"].append(self._record_dict(created))
        self._save()
        return created

    def activate_ticket(self, repo: str, external_id: str, *, label: str) -> StoredTicket:
        self.check_permissions(repo)
        idx = self._find_index(repo, external_id)
        current = self._to_stored(self._state["tickets"][idx])
        labels = current.labels
        if not any(existing.casefold() == label.casefold() for existing in labels):
            labels = (*labels, label)
        updated = replace(current, labels=labels, active=True)
        self._state["tickets"][idx] = self._record_dict(updated)
        self._save()
        return updated


class LinearFileTrackerStore(_BaseFileTrackerStore):
    tracker: TrackerName = "linear"

    def _prefix_for(self, repo: str) -> str:
        norm = repo.strip().lower()
        prefixes = self._state["prefix_by_repo"]
        if norm in prefixes:
            return str(prefixes[norm])
        tail = norm.rsplit("/", 1)[-1]
        cleaned = _PREFIX_CHARS.sub("", tail).upper()
        prefix = (cleaned[:4] if cleaned and cleaned[0].isalpha() else "INIT")
        prefixes[norm] = prefix
        return prefix

    def create_ticket(
        self, repo: str, *, title: str, body: str, labels: Sequence[str] = (), program_key: str
    ) -> StoredTicket:
        self.check_permissions(repo)
        next_id = int(self._state["next_id"])
        self._state["next_id"] = next_id + 1
        external_id = f"{self._prefix_for(repo)}-{next_id}"
        created = StoredTicket(
            repo=repo,
            external_id=external_id,
            title=title,
            body=body,
            labels=tuple(labels),
            state="Backlog",
            active=False,
        )
        self._state["tickets"].append(self._record_dict(created))
        self._save()
        return created

    def add_linear_blocker(self, repo: str, external_id: str, *, blocker_id: str) -> StoredTicket:
        self.check_permissions(repo)
        idx = self._find_index(repo, external_id)
        current = self._to_stored(self._state["tickets"][idx])
        blockers = list(current.linear_blocked_by)
        if not any(existing == blocker_id for existing, _ in blockers):
            blockers.append((blocker_id, "unstarted"))
        updated = replace(current, linear_blocked_by=tuple(blockers))
        self._state["tickets"][idx] = self._record_dict(updated)
        self._save()
        return updated

    def activate_ticket(self, repo: str, external_id: str, *, state: str) -> StoredTicket:
        self.check_permissions(repo)
        idx = self._find_index(repo, external_id)
        current = self._to_stored(self._state["tickets"][idx])
        updated = replace(current, state=state, active=True)
        self._state["tickets"][idx] = self._record_dict(updated)
        self._save()
        return updated


def _effective_policies(bundle: InitiativeBundle) -> dict[str, PathPolicy]:
    policies = dict(bundle.policies)
    for repo, cfg in bundle.configs.items():
        policies[repo] = PathPolicy(
            shared=cfg.shared_paths,
            exclusive=cfg.exclusive_paths,
            max_holders=cfg.max_holders_per_path,
        )
    return policies


def _receipt_summary(item: Proof) -> dict[str, Any]:
    receipt = item.verification.receipt
    return {
        "slice_id": item.slice_id,
        "verification_status": item.verification.status,
        "passed": item.passed,
        "proof_id": item.proof.id,
        "proof_method": item.proof.method,
        "assets": [{"id": a.id, "path": a.path, "version": a.version} for a in item.assets],
        "issue_key": receipt.issue_key if receipt else None,
        "object_key": receipt.object_key if receipt else None,
        "kind": receipt.kind if receipt else None,
        "environment": receipt.environment if receipt else None,
        "tested_head": receipt.tested_head if receipt else None,
    }


def _evidence_section(
    initiative: Initiative,
    evidence: Sequence[Proof],
    *,
    merged: Sequence[str],
    checks: Sequence[Check] = (),
    acceptance_head: str | None = None,
) -> dict[str, Any]:
    try:
        report: Rollup = rollup(initiative, evidence, merged=merged)
    except ValueError as exc:
        raise InitiativeCliError(f"evidence rollup failed: {exc}") from exc

    outcomes = {o.id: o for o in initiative.outcomes}
    tickets = {s.id: s.ticket for s in initiative.slices}
    by_obligation: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in evidence:
        by_obligation.setdefault((item.outcome_id, item.proof.id), []).append(_receipt_summary(item))

    unmet_claims: list[dict[str, Any]] = []
    proof_sources: list[dict[str, Any]] = []
    for finding in report.findings:
        ob = finding.obligation
        outcome = outcomes[ob.outcome_id]
        receipts = by_obligation.get((ob.outcome_id, ob.proof.id), [])
        assets = [{"id": a.id, "path": a.path, "version": a.version} for a in ob.assets]
        source_entry = {
            "outcome_id": ob.outcome_id,
            "outcome_text": outcome.text,
            "owner_id": ob.owner_id,
            "owner_ticket": tickets[ob.owner_id],
            "status": finding.status,
            "requirement_source": outcome.source,
            "proof_id": ob.proof.id,
            "proof_method": ob.proof.method,
            "design_assets": assets,
            "receipts": receipts,
        }
        proof_sources.append(source_entry)
        if finding.status != "satisfied":
            unmet_claims.append(source_entry)

    merged_set = set(merged)
    merged_slices = [s.id for s in initiative.slices if s.id in merged_set]
    section: dict[str, Any] = {
        "initiative_id": initiative.id,
        "version": initiative.version,
        "intent_revision": initiative.intent_digest[:16],
        "complete": report.complete,
        "total_obligations": len(report.findings),
        "unmet_count": len(report.gaps),
        "merged_slices": merged_slices,
        "unmerged_slices": list(report.unmerged),
        "unmet_claims": unmet_claims,
        "proof_sources": proof_sources,
        "deferred_outcomes": [
            {"outcome_id": d.outcome_id, "reason": d.reason, "source": d.source} for d in report.deferred
        ],
    }

    if acceptance_head is not None or checks:
        if acceptance_head is None:
            raise InitiativeCliError("integrated acceptance checks require --head or acceptance.head")
        try:
            runs = accept(initiative, evidence, checks, head=acceptance_head, merged=merged)
        except ValueError as exc:
            raise InitiativeCliError(f"integrated acceptance failed: {exc}") from exc
        latest: AcceptanceRun = runs[-1]
        section["integrated_acceptance"] = {
            "head": latest.head,
            "passed": latest.passed,
            "verdicts": [_verdict_dict(v) for v in latest.verdicts],
        }
    return section


def _verdict_dict(verdict: Verdict) -> dict[str, Any]:
    rem = verdict.remediation
    return {
        "outcome_id": verdict.obligation.outcome_id,
        "proof_id": verdict.obligation.proof.id,
        "owner_id": verdict.obligation.owner_id,
        "status": verdict.status,
        "slice_status": verdict.slice_status,
        "checked_head": verdict.checked_head,
        "remediation": None
        if rem is None
        else {
            "behavior": rem.behavior,
            "source": rem.source,
            "owner_id": rem.owner_id,
            "evidence_needed": rem.evidence_needed,
            "assets": [{"id": a.id, "path": a.path, "version": a.version} for a in rem.assets],
        },
    }


def _validate_program_keys(bundle: InitiativeBundle) -> list[str]:
    problems: list[str] = []
    try:
        program_key(bundle.initiative_id, "ticket")
    except ValueError as exc:
        problems.append(str(exc))
    for draft in bundle.drafts:
        tid = draft.ticket.id
        try:
            program_key("initiative", tid)
        except ValueError as exc:
            problems.append(f"{tid}: {exc}")
    return problems


def _dry_run_draft_preflight(bundle: InitiativeBundle) -> list[str]:
    if not bundle.configs:
        return []
    problems: list[str] = []
    missing_repos = sorted({d.ticket.repo for d in bundle.drafts if d.ticket.repo not in bundle.configs})
    if missing_repos:
        problems.append(f"missing factory config for repos: {', '.join(missing_repos)}")
        return problems
    trackers = {bundle.configs[d.ticket.repo].tickets for d in bundle.drafts}
    if len(trackers) > 1:
        problems.append(f"initiative spans multiple trackers: {', '.join(sorted(trackers))}")
        return problems
    if not trackers:
        return problems
    (tracker,) = trackers
    for draft in bundle.drafts:
        tid = draft.ticket.id
        if not draft.title.strip() or not draft.body.strip():
            problems.append(f"{tid}: draft needs a non-empty title and body")
            continue
        if tracker == "github":
            intake = (bundle.intake_labels or {}).get(draft.ticket.repo, DEFAULT_INTAKE_LABEL)
            if any(label.casefold() == intake.casefold() for label in draft.labels):
                problems.append(f"{tid}: draft labels carry intake label {intake}; staged activation adds it")
        try:
            embedded = extract_program_key(draft.body)
        except PublishError as exc:
            problems.append(f"{tid}: {exc}")
            continue
        try:
            expected: str | None = program_key(bundle.initiative_id, tid)
        except ValueError:
            expected = None
        if expected is not None and embedded not in (None, expected):
            problems.append(f"{tid}: body carries program key {embedded}, expected {expected}")
        gates = parse_gate_lines(draft.body, draft.ticket.repo)
        if gates.touches and gates.touches != frozenset(draft.ticket.touches):
            problems.append(
                f"{tid}: Touches line names {', '.join(sorted(gates.touches))}, "
                f"graph has {', '.join(draft.ticket.touches)}"
            )
    return problems


def build_plan_report(bundle: InitiativeBundle, *, search_budget: int = DEFAULT_SEARCH_BUDGET) -> dict[str, Any]:
    if not _is_int(search_budget) or search_budget < 0:
        raise InitiativeCliError("search_budget must be a non-negative integer")
    policies = _effective_policies(bundle)
    try:
        graph = InitiativeGraph(tuple(d.ticket for d in bundle.drafts), policies=policies)
    except ValueError as exc:
        raise InitiativeCliError(f"invalid ticket graph: {exc}") from exc

    validation: GraphValidation = graph.validate()
    direct_deps = {
        t.id: list(t.depends_on)
        for t in sorted(graph.tickets, key=lambda item: item.id)
        if t.depends_on
    }
    temporary_conflicts = [
        {"tickets": list(item.tickets), "reason": item.reason} for item in validation.unordered_collisions
    ]
    validation_errors: list[dict[str, Any]] = []
    for edge in validation.unknown_ids:
        validation_errors.append(
            {
                "kind": "unknown-id",
                "detail": f"{edge.ticket_id} {edge.edge_kind} {edge.target_id}",
                "action": f"add ticket {edge.target_id} or remove the {edge.edge_kind} reference on {edge.ticket_id}",
            }
        )
    for edge in validation.self_edges:
        validation_errors.append(
            {
                "kind": "self-edge",
                "detail": f"{edge.ticket_id} {edge.edge_kind} {edge.target_id}",
                "action": f"remove the self-reference on {edge.ticket_id}",
            }
        )
    for cycle in validation.cycles:
        validation_errors.append(
            {
                "kind": "cycle",
                "detail": " -> ".join(cycle),
                "action": f"break the dependency cycle ({' -> '.join(cycle)})",
            }
        )

    redundant_edges = [
        {
            "ticket_id": item.ticket_id,
            "edge_kind": item.edge_kind,
            "target_id": item.target_id,
            "via": list(item.via),
        }
        for item in validation.redundant_edges
    ]

    ready_layers: list[list[str]] | None = None
    longest_chain: list[str] | None = None
    if validation.is_valid:
        ready_layers = [list(layer) for layer in graph.ready_layers()]
        longest_chain = list(graph.longest_dependency_chain())

    preflight_errors: list[str] = _validate_program_keys(bundle)
    ready: ReadySet | None = None
    try:
        ready = graph.ready_set(
            done=bundle.done,
            in_flight=bundle.in_flight,
            blocked=bundle.blocked,
            search_budget=search_budget,
        )
    except ValueError as exc:
        preflight_errors.append(str(exc))

    batch_plan: BatchPlan | None = None
    if bundle.configs and bundle.drafts and validation.is_valid:
        draft_errors = _dry_run_draft_preflight(bundle)
        preflight_errors.extend(draft_errors)
        if ready is not None and not draft_errors:
            (tracker,) = {bundle.configs[d.ticket.repo].tickets for d in bundle.drafts}
            try:
                batch_plan = plan_batch(
                    bundle.initiative_id,
                    bundle.drafts,
                    bundle.configs,
                    authorization=PublishAuthorization(
                        actor="dry-run", initiative_id=bundle.initiative_id, tracker=tracker
                    ),
                    done=bundle.done,
                    in_flight=bundle.in_flight,
                    blocked=bundle.blocked,
                    search_budget=search_budget,
                )
            except (PublishError, ValueError) as exc:
                preflight_errors.append(str(exc))

    evidence_data = (
        _evidence_section(
            bundle.initiative,
            bundle.evidence,
            merged=bundle.merged,
            checks=bundle.checks,
            acceptance_head=bundle.acceptance_head,
        )
        if bundle.initiative is not None
        else None
    )

    split_coverage: dict[str, Any] | None = None
    if bundle.initiative is not None and bundle.drafts:
        claims = [c for d in bundle.drafts if d.body for c in claims_from_child(d.ticket.id, d.body)]
        if claims or bundle.deferrals:
            cov: CoverageReport = check_coverage(bundle.initiative, claims, bundle.deferrals)
            split_coverage = {
                "ok": cov.ok,
                "missing": list(cov.missing),
                "downgraded": [{"outcome_id": oid, "proof_ids": list(pids)} for oid, pids in cov.downgraded],
                "unassigned": list(cov.unassigned),
                "unknown": list(cov.unknown),
                "invalid_deferrals": list(cov.invalid_deferrals),
                "deferred": list(cov.deferred),
            }

    protected_review = (
        {tid: list(reasons) for tid, reasons in sorted(batch_plan.protected_review.items())}
        if batch_plan is not None
        else {}
    )
    optimality = (
        batch_plan.optimality
        if batch_plan is not None
        else (None if ready is None else ("proven-widest" if ready.optimal else "feasible"))
    )

    return {
        "mode": "dry-run",
        "tracker_writes": 0,
        "ok": validation.is_valid and not preflight_errors,
        "initiative_id": bundle.initiative_id,
        "direct_dependencies": direct_deps,
        "temporary_conflicts": temporary_conflicts,
        "validation_errors": validation_errors,
        "redundant_edges": redundant_edges,
        "preflight_errors": preflight_errors,
        "longest_dependency_chain": longest_chain,
        "ready_layers": ready_layers,
        "eligible": list(ready.eligible) if ready is not None else [],
        "widest_ready_set": list(batch_plan.batch if batch_plan is not None else (ready.widest if ready else ())),
        "widest_alternatives": [
            list(alt)
            for alt in (batch_plan.alternatives if batch_plan is not None else (ready.widest_alternatives if ready else ()))
        ],
        "optimality": optimality,
        "held": {tid: wait.reason for tid, wait in sorted((ready.held if ready else {}).items())},
        "blocked": {tid: wait.reason for tid, wait in sorted((ready.blocked if ready else {}).items())},
        "protected_review": protected_review,
        "unmet_claims": evidence_data["unmet_claims"] if evidence_data is not None else [],
        "proof_sources": evidence_data["proof_sources"] if evidence_data is not None else [],
        "evidence": evidence_data,
        "split_coverage": split_coverage,
    }


def _render_evidence_lines(evidence_data: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    status_word = "complete" if evidence_data["complete"] else "incomplete"
    lines.append(
        f"Status: {status_word} ({evidence_data['unmet_count']} unmet of {evidence_data['total_obligations']} obligations)"
    )
    merged = evidence_data["merged_slices"]
    unmerged = evidence_data["unmerged_slices"]
    lines.append(f"Merged slices: {', '.join(merged) if merged else '(none)'}")
    lines.append(f"Unmerged slices: {', '.join(unmerged) if unmerged else '(none)'}")

    lines.append("Unmet claims:")
    unmet = evidence_data["unmet_claims"]
    if unmet:
        for item in unmet:
            lines.append(
                f"  {item['outcome_id']} [{item['status']}] "
                f"(owner: {item['owner_id']}/{item['owner_ticket']}): {item['outcome_text']}"
            )
            lines.append(f"    source: {item['requirement_source']}")
            lines.append(f"    proof: {item['proof_id']} - {item['proof_method']}")
            if item["design_assets"]:
                pins = ", ".join(f"{a['id']} ({a['path']}@{a['version']})" for a in item["design_assets"])
                lines.append(f"    assets: {pins}")
            if item["receipts"]:
                obs = "; ".join(_format_receipt_line(r) for r in item["receipts"])
                lines.append(f"    evidence: {obs}")
    else:
        lines.append("  (none)")

    lines.append("Proof sources:")
    sources = evidence_data["proof_sources"]
    if sources:
        for item in sources:
            parts = [f"source={item['requirement_source']}", f"method={item['proof_method']}"]
            if item["design_assets"]:
                pins = ", ".join(f"{a['path']}@{a['version']}" for a in item["design_assets"])
                parts.append(f"assets={pins}")
            if item["receipts"]:
                recs = ", ".join(_format_receipt_line(r) for r in item["receipts"])
                parts.append(f"receipts={recs}")
            lines.append(f"  {item['outcome_id']} / {item['proof_id']} [{item['status']}]: {'; '.join(parts)}")
    else:
        lines.append("  (none)")

    if evidence_data["deferred_outcomes"]:
        lines.append("Deferred outcomes:")
        for item in evidence_data["deferred_outcomes"]:
            lines.append(f"  {item['outcome_id']}: {item['reason']} (source: {item['source']})")

    if "integrated_acceptance" in evidence_data:
        acc = evidence_data["integrated_acceptance"]
        acc_label = "passed" if acc["passed"] else "failed"
        lines.append(f"Integrated acceptance ({acc['head'][:12]}): {acc_label}")
        for v in acc["verdicts"]:
            lines.append(
                f"  {v['outcome_id']} / {v['proof_id']}: integrated={v['status']} slice={v['slice_status']}"
            )
            if v["remediation"] is not None:
                rem = v["remediation"]
                lines.append(
                    f"    remediation (owner: {rem['owner_id']}, source: {rem['source']}): {rem['evidence_needed']}"
                )
    return lines


def _format_receipt_line(rec: Mapping[str, Any]) -> str:
    key = rec["object_key"] or "(no artifact)"
    issue = rec["issue_key"] or rec["slice_id"]
    outcome = "passed" if rec["passed"] else "failed"
    return f"{issue}:{key} ({rec['verification_status']}, {outcome})"


def render_plan_text(
    report: Mapping[str, Any],
    *,
    include_initiative: bool = True,
    mode_line: str | None = "Mode: dry-run (no tracker writes)",
) -> str:
    lines: list[str] = []
    if include_initiative:
        lines.append(f"Initiative: {report['initiative_id']}")
    if mode_line is not None:
        lines.append(mode_line)
    lines.append("Direct dependencies:")
    deps = report["direct_dependencies"]
    if deps:
        for tid, targets in sorted(deps.items()):
            lines.append(f"  {tid} -> {', '.join(targets)}")
    else:
        lines.append("  (none)")

    lines.append("Temporary conflicts:")
    conflicts = report["temporary_conflicts"]
    if conflicts:
        for item in conflicts:
            lines.append(f"  {item['tickets'][0]} <-> {item['tickets'][1]} ({item['reason']})")
    else:
        lines.append("  (none)")

    if report["validation_errors"]:
        lines.append("Validation errors:")
        for err in report["validation_errors"]:
            lines.append(f"  {err['kind']}: {err['detail']} (action: {err['action']})")
    if report["redundant_edges"]:
        lines.append("Redundant edges:")
        for item in report["redundant_edges"]:
            lines.append(
                f"  {item['ticket_id']} {item['edge_kind']} {item['target_id']} (via {' -> '.join(item['via'])})"
            )
    if report["preflight_errors"]:
        lines.append("Preflight errors:")
        for msg in report["preflight_errors"]:
            lines.append(f"  {msg}")

    chain = report["longest_dependency_chain"]
    if chain is None:
        lines.append("Longest dependency chain: unavailable (graph has structural errors)")
    elif chain:
        lines.append(f"Longest dependency chain ({len(chain)}): {' -> '.join(chain)}")
    else:
        lines.append("Longest dependency chain (0): (none)")

    layers = report["ready_layers"]
    lines.append("Ready layers:")
    if layers is None:
        lines.append("  unavailable (graph has structural errors)")
    elif layers:
        for idx, layer in enumerate(layers):
            lines.append(f"  Layer {idx}: {', '.join(layer)}")
    else:
        lines.append("  (none)")

    eligible = report["eligible"]
    lines.append(f"Eligible: {', '.join(eligible) if eligible else '(none)'}")
    widest = report["widest_ready_set"]
    opt = report["optimality"] or "unknown"
    lines.append(f"Widest safe ready set ({opt}): {', '.join(widest) if widest else '(none)'}")

    if report["held"]:
        lines.append("Held by in-flight conflicts:")
        for tid, reason in sorted(report["held"].items()):
            lines.append(f"  {tid}: {reason}")
    if report["blocked"]:
        lines.append("Blocked by dependencies:")
        for tid, reason in sorted(report["blocked"].items()):
            lines.append(f"  {tid}: {reason}")
    if report["protected_review"]:
        lines.append("Protected review:")
        for tid, reasons in sorted(report["protected_review"].items()):
            lines.append(f"  {tid}: {', '.join(reasons)}")

    if report["evidence"] is not None:
        lines.extend(_render_evidence_lines(report["evidence"]))
    else:
        lines.append("Unmet claims:")
        lines.append("  (no initiative specification provided)")
        lines.append("Proof sources:")
        lines.append("  (no initiative specification provided)")

    if report["split_coverage"] is not None:
        cov = report["split_coverage"]
        lines.append(f"Split coverage: {'ok' if cov['ok'] else 'gaps detected'}")
        if cov["missing"]:
            lines.append(f"  missing: {', '.join(cov['missing'])}")
        if cov["downgraded"]:
            items = ", ".join(f"{d['outcome_id']}({','.join(d['proof_ids'])})" for d in cov["downgraded"])
            lines.append(f"  downgraded: {items}")
        if cov["unassigned"]:
            lines.append(f"  unassigned: {', '.join(cov['unassigned'])}")
    return "\n".join(lines) + "\n"


def render_status_text(data: Mapping[str, Any]) -> str:
    lines = [
        f"Initiative: {data['initiative_id']} (v{data['version']}, intent {data['intent_revision']})",
        *_render_evidence_lines(data),
    ]
    return "\n".join(lines) + "\n"


def render_publish_text(
    manifest: PublishManifest,
    *,
    actor: str,
    manifest_path: Path | None,
) -> str:
    lines = [
        f"Initiative: {manifest.initiative_id}",
        f"Tracker: {manifest.tracker}",
        f"Authorized by: {actor}",
        f"Status: {'halted' if manifest.halted else 'published'}",
        f"Planned batch ({manifest.plan.optimality}): {', '.join(manifest.plan.batch) if manifest.plan.batch else '(none)'}",
        f"Activated: {', '.join(manifest.activated) if manifest.activated else '(none)'}",
        "Staged tickets:",
    ]
    if manifest.entries:
        for tid, entry in sorted(manifest.entries.items()):
            ext = entry.external_id or "pending"
            flags = []
            if entry.readback_verified:
                flags.append("verified")
            if entry.activated:
                flags.append("activated")
            if entry.protected_reasons:
                flags.append(f"protected: {', '.join(entry.protected_reasons)}")
            suffix = f" [{'; '.join(flags)}]" if flags else ""
            lines.append(f"  {tid} -> {entry.repo}#{ext}{suffix}")
    else:
        lines.append("  (none)")
    if manifest.halt_reason:
        lines.append(f"Halt reason: {manifest.halt_reason}")
    if manifest_path is not None:
        lines.append(f"Manifest: {manifest_path}")
    return "\n".join(lines) + "\n"


def render_json(payload: object) -> str:
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def _emit_publish_failure(
    *,
    error: str,
    action: str,
    plan_report: Mapping[str, Any],
    as_json: bool,
    manifest: PublishManifest | None = None,
    manifest_path: Path | None = None,
    actor: str | None = None,
    inline_manifest_json: str | None = None,
) -> int:
    print(f"orch initiative publish: {error}", file=sys.stderr)
    print(f"orch initiative publish: next step: {action}", file=sys.stderr)
    if as_json:
        plan_copy = dict(plan_report)
        plan_copy["mode"] = "publish"
        plan_copy["tracker_writes"] = (
            sum(1 for entry in manifest.entries.values() if entry.external_id is not None)
            if manifest is not None
            else 0
        )
        payload: dict[str, Any] = {
            "ok": False,
            "status": ("halted" if manifest.halted else "published") if manifest is not None else "failed",
            "error": error,
            "action": action,
            "plan": plan_copy,
        }
        if manifest is not None:
            payload["manifest"] = manifest.to_dict()
        if manifest_path is not None:
            payload["manifest_path"] = str(manifest_path)
        print(render_json(payload), end="")
    elif manifest is not None:
        print(
            render_publish_text(
                manifest,
                actor=actor or "(unknown)",
                manifest_path=manifest_path,
            ),
            end="",
        )
        if inline_manifest_json is not None:
            print("Recoverable manifest JSON:")
            print(inline_manifest_json, end="")
        print()
        print(render_plan_text(plan_report, include_initiative=False, mode_line=None), end="")
    else:
        print(
            render_plan_text(plan_report, mode_line="Mode: publish (failed before tracker writes)"),
            end="",
        )
    return 1


def _handle_plan(args: argparse.Namespace) -> int:
    bundle = load_bundle(
        args.spec,
        evidence_path=args.evidence,
        acceptance_path=args.acceptance,
        configs_path=args.configs,
        factory_flags=args.factory or (),
        done=args.done or (),
        in_flight=args.in_flight or (),
        blocked=args.blocked or (),
        merged=args.merged or (),
    )
    report = build_plan_report(bundle, search_budget=args.search_budget)
    print(render_json(report) if args.json else render_plan_text(report), end="")
    if not report["ok"]:
        problems = [
            f"{e['kind']}: {e['detail']} ({e['action']})" for e in report["validation_errors"]
        ] + list(report["preflight_errors"])
        print(f"orch initiative plan: failed checks: {'; '.join(problems)}", file=sys.stderr)
        return 1
    return 0


def _handle_status(args: argparse.Namespace) -> int:
    bundle = load_bundle(
        args.spec,
        evidence_path=args.evidence,
        acceptance_path=args.acceptance,
        merged=args.merged or (),
    )
    if bundle.initiative is None:
        raise InitiativeCliError(f"{args.spec}: no 'initiative' specification found for status check")
    head = args.head if args.head is not None else bundle.acceptance_head
    data = _evidence_section(
        bundle.initiative,
        bundle.evidence,
        merged=bundle.merged,
        checks=bundle.checks,
        acceptance_head=head,
    )
    print(render_json(data) if args.json else render_status_text(data), end="")
    if args.strict:
        acc_failed = "integrated_acceptance" in data and not data["integrated_acceptance"]["passed"]
        if not data["complete"] or acc_failed:
            print(
                f"orch initiative status: {data['unmet_count']} unmet claim(s) remain",
                file=sys.stderr,
            )
            return 1
    return 0


def _handle_publish(
    args: argparse.Namespace,
    *,
    client: TrackerClient | LinearTrackerClient | None = None,
) -> int:
    bundle = load_bundle(
        args.spec,
        evidence_path=args.evidence,
        acceptance_path=args.acceptance,
        configs_path=args.configs,
        factory_flags=args.factory or (),
        done=args.done or (),
        in_flight=args.in_flight or (),
        blocked=args.blocked or (),
        merged=args.merged or (),
    )
    plan_report = build_plan_report(bundle, search_budget=args.search_budget)

    if args.dry_run:
        print(render_json(plan_report) if args.json else render_plan_text(plan_report), end="")
        if not plan_report["ok"]:
            problems = [
                f"{e['kind']}: {e['detail']} ({e['action']})" for e in plan_report["validation_errors"]
            ] + list(plan_report["preflight_errors"])
            print(f"orch initiative publish --dry-run: failed checks: {'; '.join(problems)}", file=sys.stderr)
            return 1
        return 0

    manifest_out: Path | None = args.manifest if args.manifest is not None else args.resume
    inputs = [
        p
        for p in (args.spec, args.evidence, args.acceptance, args.configs)
        if p is not None
    ]
    for flag in args.factory or ():
        _, path = _parse_factory_flag(flag)
        inputs.append(path)
    manifest_label = "--manifest" if args.manifest is not None else "--resume"
    for out_label, out_path in ((manifest_label, manifest_out), ("--store", args.store)):
        if out_path is not None and any(_same_file(out_path, inp) for inp in inputs):
            raise InitiativeCliError(f"{out_label} {out_path} cannot be the same file as an input")
    if manifest_out is not None and args.store is not None and _same_file(manifest_out, args.store):
        raise InitiativeCliError("--manifest and --store cannot be the same file")

    if not args.authorize or not args.actor or not args.tracker:
        return _emit_publish_failure(
            error="explicit publication authorization required",
            action="pass --authorize --actor <name> --tracker <github|linear>, or use --dry-run to preview",
            plan_report=plan_report,
            as_json=args.json,
        )

    if not bundle.drafts:
        return _emit_publish_failure(
            error=f"initiative {bundle.initiative_id} has no draft tickets to publish",
            action="add 'drafts' to the spec before publishing",
            plan_report=plan_report,
            as_json=args.json,
        )

    if not plan_report["ok"]:
        problems = [
            f"{e['kind']}: {e['detail']} ({e['action']})" for e in plan_report["validation_errors"]
        ] + list(plan_report["preflight_errors"])
        return _emit_publish_failure(
            error="; ".join(problems),
            action="fix the graph or preflight defects reported above and re-run `orch initiative plan`",
            plan_report=plan_report,
            as_json=args.json,
        )

    resume_manifest: PublishManifest | None = None
    if args.resume is not None:
        try:
            raw_manifest = _load_structured(args.resume, "resume manifest")
            resume_manifest = PublishManifest.from_dict(raw_manifest)
        except (InitiativeCliError, PublishError) as exc:
            return _emit_publish_failure(
                error=f"invalid resume manifest {args.resume}: {exc}",
                action="inspect or repair the manifest before resuming; no tracker writes were made",
                plan_report=plan_report,
                as_json=args.json,
            )

    try:
        auth = PublishAuthorization(
            actor=args.actor.strip(),
            initiative_id=bundle.initiative_id,
            tracker=cast(TrackerName, args.tracker),
        )
    except ValueError as exc:
        return _emit_publish_failure(
            error=str(exc),
            action="provide a non-empty --actor and --tracker (github or linear)",
            plan_report=plan_report,
            as_json=args.json,
        )

    for out_label, out_path in ((manifest_label, manifest_out), ("--store", args.store)):
        if out_path is not None and (path_err := _validate_output_path(out_path, out_label)) is not None:
            return _emit_publish_failure(
                error=path_err,
                action=f"pass a writable file path to {out_label} before publishing",
                plan_report=plan_report,
                as_json=args.json,
            )

    tracker_client: TrackerClient | LinearTrackerClient
    if client is not None:
        tracker_client = client
    elif args.store is not None:
        staged_resume = (
            [entry for entry in resume_manifest.entries.values() if entry.external_id is not None]
            if resume_manifest is not None
            else []
        )
        try:
            tracker_client = (
                LinearFileTrackerStore(args.store, require_existing=bool(staged_resume))
                if args.tracker == "linear"
                else GitHubFileTrackerStore(args.store, require_existing=bool(staged_resume))
            )
        except (InitiativeCliError, PublishError) as exc:
            missing_resume_store = bool(staged_resume) and not args.store.exists()
            error = str(exc)
            if missing_resume_store:
                refs = ", ".join(
                    f"{entry.ticket_id} ({entry.repo}#{entry.external_id})"
                    for entry in sorted(staged_resume, key=lambda item: item.ticket_id)
                )
                error = f"{error}; resume manifest {args.resume} references staged tickets: {refs}"
            action = (
                f"restore tracker store {args.store} or pass the --store path containing those staged tickets before retrying"
                if missing_resume_store
                else "use a tracker store matching --tracker or specify a fresh --store path"
            )
            return _emit_publish_failure(
                error=error,
                action=action,
                plan_report=plan_report,
                as_json=args.json,
            )
    else:
        return _emit_publish_failure(
            error="no tracker store provided (live production rollout is out of scope)",
            action="pass --store PATH for staged local publication or --dry-run to preview without writes",
            plan_report=plan_report,
            as_json=args.json,
        )

    try:
        manifest = stage_publish(
            bundle.initiative_id,
            bundle.drafts,
            bundle.configs,
            tracker_client,
            authorization=auth,
            intake_labels=bundle.intake_labels,
            intake_states=bundle.intake_states,
            done=bundle.done,
            in_flight=bundle.in_flight,
            blocked=bundle.blocked,
            search_budget=args.search_budget,
            resume_manifest=resume_manifest,
        )
    except PublishHalted as exc:
        saved_manifest_path: Path | None = None
        save_error: str | None = None
        inline_manifest_json: str | None = None
        if manifest_out is not None:
            if (
                resume_manifest is not None
                and args.resume is not None
                and _same_file(manifest_out, args.resume)
                and _same_manifest_progress(resume_manifest, exc.manifest)
            ):
                saved_manifest_path = manifest_out
            else:
                saved_manifest_path, save_error, inline_manifest_json = _save_manifest_or_recover(
                    manifest_out, exc.manifest
                )
        if saved_manifest_path is not None:
            retry_cmd = _format_resume_command(
                args, resume_path=saved_manifest_path, actor=auth.actor, tracker=auth.tracker
            )
            resume_hint = f"resolve the failure and resume safely with `{retry_cmd}`"
        elif inline_manifest_json is not None:
            resume_hint = (
                "save the manifest JSON printed below to a writable file, resolve the failure, "
                "and pass it to --resume"
            )
        else:
            resume_hint = (
                "resolve the failure and re-run with --manifest PATH so halted state is saved for --resume"
            )
        return _emit_publish_failure(
            error=str(exc) if save_error is None else f"{exc}; {save_error}",
            action=resume_hint,
            plan_report=plan_report,
            as_json=args.json,
            manifest=exc.manifest,
            manifest_path=saved_manifest_path,
            actor=auth.actor,
            inline_manifest_json=inline_manifest_json,
        )
    except (AuthorizationError, PublishError, ValueError) as exc:
        action = (
            "restore the original planning flags (--blocked, --search-budget) or inspect the resume manifest before retrying"
            if args.resume is not None
            else "fix the check above and re-run `orch initiative plan` before publishing"
        )
        return _emit_publish_failure(
            error=str(exc),
            action=action,
            plan_report=plan_report,
            as_json=args.json,
        )

    if manifest_out is not None:
        saved_manifest_path, save_error, inline_manifest_json = _save_manifest_or_recover(manifest_out, manifest)
        if save_error is not None:
            if saved_manifest_path is not None:
                retry_cmd = _format_resume_command(
                    args, resume_path=saved_manifest_path, actor=auth.actor, tracker=auth.tracker
                )
                action = (
                    f"tracker state was already written; inspect or copy {saved_manifest_path}, "
                    f"or resume safely with `{retry_cmd}`"
                )
            else:
                action = (
                    "tracker state was already written; save the manifest JSON printed below "
                    "to a writable file before retrying with --resume"
                )
            return _emit_publish_failure(
                error=save_error,
                action=action,
                plan_report=plan_report,
                as_json=args.json,
                manifest=manifest,
                manifest_path=saved_manifest_path,
                actor=auth.actor,
                inline_manifest_json=inline_manifest_json,
            )

    if args.json:
        payload: dict[str, Any] = {
            "ok": True,
            "actor": auth.actor,
            "manifest": manifest.to_dict(),
            "manifest_path": str(manifest_out) if manifest_out is not None else None,
        }
        print(render_json(payload), end="")
    else:
        print(render_publish_text(manifest, actor=auth.actor, manifest_path=manifest_out), end="")
    return 0


def _add_shared_graph_args(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--spec", type=Path, required=True)
    cmd.add_argument("--evidence", type=Path)
    cmd.add_argument("--acceptance", type=Path)
    cmd.add_argument("--configs", type=Path)
    cmd.add_argument("--factory", action="append", metavar="OWNER/NAME=PATH")
    cmd.add_argument("--done", action="append", metavar="ID")
    cmd.add_argument("--in-flight", action="append", metavar="ID")
    cmd.add_argument("--blocked", action="append", metavar="ID")
    cmd.add_argument("--merged", action="append", metavar="ID")
    cmd.add_argument("--search-budget", type=int, default=DEFAULT_SEARCH_BUDGET)
    cmd.add_argument("--json", action="store_true")


def initiative_command(
    argv: list[str],
    *,
    client: TrackerClient | LinearTrackerClient | None = None,
) -> int:
    parser = _Parser(prog="orch initiative", add_help=True, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    plan_cmd = commands.add_parser("plan", allow_abbrev=False)
    _add_shared_graph_args(plan_cmd)

    pub_cmd = commands.add_parser("publish", allow_abbrev=False)
    _add_shared_graph_args(pub_cmd)
    pub_cmd.add_argument("--manifest", type=Path)
    pub_cmd.add_argument("--resume", type=Path)
    pub_cmd.add_argument("--store", type=Path)
    pub_cmd.add_argument("--authorize", action="store_true")
    pub_cmd.add_argument("--actor")
    pub_cmd.add_argument("--tracker", choices=TICKETS)
    pub_cmd.add_argument("--dry-run", action="store_true")

    status_cmd = commands.add_parser("status", allow_abbrev=False)
    status_cmd.add_argument("--spec", type=Path, required=True)
    status_cmd.add_argument("--evidence", type=Path)
    status_cmd.add_argument("--acceptance", type=Path)
    status_cmd.add_argument("--merged", action="append", metavar="ID")
    status_cmd.add_argument("--head")
    status_cmd.add_argument("--strict", action="store_true")
    status_cmd.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            return _handle_plan(args)
        if args.command == "publish":
            return _handle_publish(args, client=client)
        return _handle_status(args)
    except (InitiativeCliError, OSError, ValueError) as exc:
        print(f"orch initiative {args.command}: {exc}", file=sys.stderr)
        return 1
