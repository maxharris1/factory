from __future__ import annotations

import argparse
import base64
import binascii
import errno
import fcntl
import hashlib
import json
import math
import os
import random
import re
import secrets
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import journey_assessment, journey_case, journey_challenge, journey_run
from lib.brief import journey_verifier
from lib.project_identity import ProjectIdentityError, ProjectIdentityRegistry, RepoBinding, project_id
from lib.qa_trial_readiness import _GROUPED_SHA1, _GROUPED_SHA256, _UNGROUPED_HEX
from scripts import journey_verify
from scripts import parent_verification_report as report
from scripts.parent_verification_report import Refused

EXCHANGE_VERSION = 1
EXCHANGE_LEDGER_KEY = "exchange.jsonl"
EXCHANGE_RESULTS_KEY = "results.json"
EXCHANGE_CATEGORY = "independent-project"
EXCHANGE_SCOPE = "project"
EXCHANGE_MODE = "offline-rehearsal"
_EXCHANGE_STARTED_FIELDS = frozenset({
    "version", "event", "project", "event_id", "assignment_id", "attempt", "protocol", "base", "head",
})
_EXCHANGE_FINISHED_FIELDS = _EXCHANGE_STARTED_FIELDS | frozenset({
    "category", "scope", "mode", "rehearsal", "verifier", "builder", "packet_sha256", "completed", "complete",
    "verdict", "attribution", "unavailable", "incomplete_reasons", "simulated", "receipts_verified", "obligations",
})
_EXCHANGE_OBLIGATION_FIELDS = frozenset({"obligation", "credited", "unverified"})
ASSIGNMENTS_KEY = "sealed/assignments.json"
TARGET_LABELS: tuple[str, str] = ("target-a", "target-b")
_PACKET_ENVELOPE_FIELDS: tuple[str, ...] = ("version", "assignment_id", "verifier", "report", "runs", "proofs")
ENVELOPE_KEYS = frozenset((*_PACKET_ENVELOPE_FIELDS, "packet_sha256"))
_REQUIRED_ENVELOPE_KEYS = frozenset({"version", "assignment_id", "verifier", "report"})
_SELF_REPORT_KEYS = frozenset({"verdict", "grade", "score", "credit", "credited"})
_SEALED_KEYS = frozenset({
    "version", "project", "repo", "batch_digest", "as_of", "as_of_excluded", "protocol_version", "assignments",
})
_ASSIGNMENT_STR_KEYS = frozenset({
    "assignment_id", "project", "repo", "parent", "journey", "event_id", "protocol",
    "intent_revision", "case_id", "verifier", "builder", "base", "head",
    "required_qa", "plan_digest", "view_digest", "packet_sha256",
})
_ASSIGNMENT_KEYS = _ASSIGNMENT_STR_KEYS | frozenset({"verify_skill_digest", "environment", "targets", "arms"})
_ENVIRONMENT_KEYS = frozenset({"permitted", "simulated", "fixtures"})
_TARGET_KEYS = frozenset({"role", "revision", "source_digest"})
_ARM_SPEC_KEYS = frozenset({"id", "role"})
_RUN_KEYS = frozenset({"target", "source_digest", "arm", "attempt", "before", "after", "steps"})
_STEP_KEYS = frozenset({"step", "kind", "observed", "failed", "proof"})
_PROOF_KEYS = frozenset({"sha256", "content_base64"})
_MAX_ATTEMPT = max(journey_run.ATTEMPTS_PER_ARM, journey_assessment.REPEATS)
_MAX_SNAPSHOT_DEPTH = 64
_RAW_SHA1 = re.compile(r"[0-9a-f]{40}")
_RAW_SHA256 = re.compile(r"[0-9a-f]{64}")
_MIN_SHA_HEX_LEAK = 7
_SHA_HEX_RUN = re.compile(rf"[0-9a-f]{{{_MIN_SHA_HEX_LEAK},}}")
_HEX_COLON = re.compile(r"(?<=[0-9a-f]):(?=[0-9a-f])")
_ARM_HEADER_ROLE = re.compile(r"^(- Arm `arm:arm-\d+`) \((?:control|adverse|contrast)\):$", re.MULTILINE)
_ARM_LINE = re.compile(r"\barms?\b", re.IGNORECASE)
_ARM_ROLE = re.compile(r"\b(?:control|adverse|contrast)\b", re.IGNORECASE)
_ARM_ROLE_WORDS = frozenset({"control", "adverse", "contrast"})
_CATALOG_ARM_IDS = frozenset(arm.id for challenge in journey_challenge.CATALOG for arm in challenge.arms)
_FORBIDDEN_PROVENANCE = re.compile(
    r"\b(?:provenance|claims|builder_answers|diff_commentary|review_verdicts|"
    r"prior_qa|expected_fault|required_qa|view_digest|plan_digest|source_digest|"
    r"verify_skill_digest|packet_sha256)\b|assignments\.json|sealed/",
    re.IGNORECASE,
)
_TARGET_REF = re.compile(r"\btarget-[a-z0-9]+\b", re.IGNORECASE)
_TARGET_ROLE = re.compile(r"\b(?:base|head)\b", re.IGNORECASE)


def _valid_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and not any(ch.isspace() for ch in value)
        and value.isprintable()
        and not report._unsafe(value)
    )


def _coerce_path(value: Path | str, reason: str) -> Path:
    if isinstance(value, str):
        if not value or not value.strip() or "\x00" in value:
            raise Refused(reason)
        return Path(value)
    if isinstance(value, Path):
        if not str(value) or "\x00" in str(value):
            raise Refused(reason)
        return value
    raise Refused(reason)


def _validate_checkout(checkout: Path | str) -> Path:
    raw = _coerce_path(checkout, "invalid-checkout")
    try:
        resolved = raw.expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        raise Refused("invalid-checkout") from None
    if not resolved.is_dir():
        raise Refused("invalid-checkout")
    return resolved


def _validate_exchange_out_dir(out_dir: Path | str, *, checkout: Path | str) -> Path:
    resolved = journey_verify.validate_out_dir(out_dir)
    expanded = journey_verify._coerce_path(out_dir).expanduser().absolute()
    lexical = Path(os.path.normpath(expanded))
    if any(candidate.is_symlink() for candidate in (expanded, *expanded.parents)):
        raise Refused("unsafe-output-dir")
    checkout_root = _validate_checkout(checkout)
    checkout_lexical = Path(os.path.normpath(_coerce_path(checkout, "invalid-checkout").expanduser().absolute()))
    for candidate in (expanded, lexical, resolved):
        for root in (checkout_root, checkout_lexical):
            if candidate.is_relative_to(root) or root.is_relative_to(candidate):
                raise Refused("unsafe-output-dir")
    return resolved


def _redact_observed(text: str) -> str:
    cleaned = _UNGROUPED_HEX.sub("[redacted-hex]", journey_run._mask_observation(text))
    return "[masked]" if report._unsafe(cleaned) else cleaned


def _git_commit_archive_digest(checkout: Path | str, rev: str) -> str:
    checkout_root = _validate_checkout(checkout)
    if not isinstance(rev, str) or _RAW_SHA1.fullmatch(rev) is None:
        raise Refused("unknown-revision")
    verify = subprocess.run(
        ["git", "-C", str(checkout_root), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if verify.returncode != 0 or verify.stdout.strip() != rev:
        raise Refused("unknown-revision")
    archive = subprocess.run(
        ["git", "-C", str(checkout_root), "archive", "--format=tar", rev],
        capture_output=True,
        check=False,
    )
    if archive.returncode != 0 or not archive.stdout:
        raise Refused("unknown-revision")
    return hashlib.sha256(archive.stdout).hexdigest()


def _verify_skill_digest(checkout: Path | str, verify_skill: Path | str | None) -> str | None:
    if verify_skill is None:
        return None
    raw = _coerce_path(verify_skill, "invalid-verify-skill")
    checkout_root = _validate_checkout(checkout)
    checkout_expanded = Path(checkout).expanduser().absolute()
    if raw.is_absolute():
        candidate = raw.expanduser()
        if candidate.is_relative_to(checkout_root):
            rel = candidate.relative_to(checkout_root)
        elif candidate.is_relative_to(checkout_expanded):
            rel = candidate.relative_to(checkout_expanded)
        else:
            raise Refused("invalid-verify-skill")
    else:
        rel = raw
        candidate = checkout_root / raw
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        raise Refused("invalid-verify-skill") from None
    if resolved == checkout_root or not resolved.is_relative_to(checkout_root):
        raise Refused("invalid-verify-skill")
    current = checkout_root
    for part in rel.parts:
        if part in ("", "."):
            continue
        current = current / part
        try:
            step = current.resolve(strict=True)
        except (OSError, RuntimeError):
            raise Refused("invalid-verify-skill") from None
        if not step.is_relative_to(checkout_root):
            raise Refused("invalid-verify-skill")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(resolved, flags)
    except OSError:
        raise Refused("invalid-verify-skill") from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise Refused("invalid-verify-skill")
        data = handle.read()
    return journey_verify._group_hex(hashlib.sha256(data).hexdigest())


@dataclass(frozen=True)
class VerifiedAssignment:
    assignment: dict[str, object]
    entry: journey_verify.Entry
    view: journey_case.VerifierView
    blinded_plan: journey_challenge.Plan
    targets: dict[str, dict[str, str]]


@dataclass(frozen=True)
class BoundStep:
    step: str
    kind: str
    observed: str
    failed: bool
    proof: str


@dataclass(frozen=True)
class BoundRun:
    target: str
    role: str
    revision: str
    source_digest: str
    arm_ref: str
    arm_id: str
    arm_role: str
    attempt: int
    before: Mapping[str, object]
    after: Mapping[str, object]
    steps: tuple[BoundStep, ...]


@dataclass(frozen=True)
class BoundSubmission:
    verified: VerifiedAssignment
    assignment_id: str
    project: str
    repo: str
    base: str
    head: str
    verifier: str
    report: journey_verifier.Report
    runs: tuple[BoundRun, ...]
    proofs: Mapping[str, bytes]
    proof_digests: Mapping[str, str]
    target_digests: Mapping[str, str]


@dataclass(frozen=True)
class ObligationCredit:
    obligation: str
    credited: bool
    unverified: Literal["simulated"] | None


@dataclass(frozen=True)
class ReplayOutcome:
    outcome: journey_verify.EntryOutcome
    credits: tuple[ObligationCredit, ...]
    simulated: tuple[str, ...]
    result: journey_run.RunResult
    rehearsal: Literal[True] = field(default=True, init=False)

    @property
    def verdict(self) -> str:
        return self.outcome.verdict


def _apply_arm_order(
    plan: journey_challenge.Plan, ordered_arms: Iterable[journey_challenge.Arm]
) -> tuple[journey_challenge.Plan, dict[str, dict[str, str]]]:
    arm_map: dict[str, dict[str, str]] = {}
    blinded_arms: list[journey_challenge.Arm] = []
    opaque_refs: list[str] = []
    for index, arm in enumerate(ordered_arms, start=1):
        ref = f"arm-{index}"
        opaque_refs.append(ref)
        arm_map[ref] = {"id": arm.id, "role": arm.role}
        blinded_arms.append(replace(arm, id=ref))
    pins = plan.challenge.pins
    if any(re.search(rf"(?<!\w){re.escape(arm.id)}(?!\w)", pins.order, re.IGNORECASE) for arm in plan.challenge.arms):
        pins = replace(pins, order=f"{', then '.join(opaque_refs)}, resetting between arms")
    blinded_challenge = replace(plan.challenge, pins=pins, arms=tuple(blinded_arms))
    return replace(plan, challenge=blinded_challenge), arm_map


def _blind_plan(
    plan: journey_challenge.Plan, rng: random.Random
) -> tuple[journey_challenge.Plan, dict[str, dict[str, str]]]:
    shuffled = list(plan.challenge.arms)
    rng.shuffle(shuffled)
    return _apply_arm_order(plan, shuffled)


def _render_task_packet(
    view: journey_case.VerifierView,
    blinded_plan: journey_challenge.Plan,
    *,
    assignment_id: str,
) -> str:
    try:
        rendered = journey_verifier.render(view, blinded_plan)
    except journey_verifier.PacketError:
        raise Refused("packet-too-large") from None
    rendered = _ARM_HEADER_ROLE.sub(r"\1:", rendered)
    appendix = "\n".join([
        "## Exchange protocol",
        f"- Assignment: `{assignment_id}`",
        f"- Targets: `{'`, `'.join(TARGET_LABELS)}` (run each opaque target independently in an isolated local session).",
        (
            f"- Run counts: {journey_run.ATTEMPTS_PER_ARM} attempts per arm; "
            f"repeat any suspected material harm {journey_assessment.REPEATS} times after reset."
        ),
        (
            f"- Return envelope fields: {', '.join(f'`{field}`' for field in _PACKET_ENVELOPE_FIELDS)} "
            f"(version {EXCHANGE_VERSION})."
        ),
    ])
    packet = f"{rendered.rstrip()}\n{appendix}\n"
    if len(packet) > journey_verifier.MAX_PACKET_CHARS:
        raise Refused("packet-too-large")
    return packet


def check_packet_leaks(
    packet: str,
    *,
    base: str | None = None,
    head: str | None = None,
    original_arm_ids: Iterable[str] = (),
) -> None:
    if not isinstance(packet, str):
        raise Refused("packet-leak")
    lowered = packet.lower()
    degrouped = _HEX_COLON.sub("", lowered)
    for sha in (base, head):
        if not sha:
            continue
        sha_lower = sha.lower()
        if sha_lower in lowered:
            raise Refused("packet-leak")
        raw_sha = sha_lower.replace(":", "")
        if raw_sha and raw_sha in degrouped:
            raise Refused("packet-leak")
        for run in _SHA_HEX_RUN.findall(raw_sha):
            for idx in range(len(run) - _MIN_SHA_HEX_LEAK + 1):
                if run[idx : idx + _MIN_SHA_HEX_LEAK] in degrouped:
                    raise Refused("packet-leak")
    if _UNGROUPED_HEX.search(packet) or _GROUPED_SHA1.search(lowered) or _GROUPED_SHA256.search(lowered):
        raise Refused("packet-leak")
    if _FORBIDDEN_PROVENANCE.search(packet):
        raise Refused("packet-leak")
    arm_ids = _CATALOG_ARM_IDS | {arm_id for arm_id in original_arm_ids if isinstance(arm_id, str) and arm_id}
    for arm_id in arm_ids | _ARM_ROLE_WORDS:
        if re.search(rf"(?<!\w)arm:{re.escape(arm_id)}(?!\w)", lowered):
            raise Refused("packet-leak")
        if arm_id.lower() not in _ARM_ROLE_WORDS:
            if re.search(rf"(?<!\w){re.escape(arm_id.lower())}(?!\w)", lowered):
                raise Refused("packet-leak")
    for line in packet.splitlines():
        if _ARM_LINE.search(line) and _ARM_ROLE.search(line):
            raise Refused("packet-leak")
        if _TARGET_REF.search(line) and _TARGET_ROLE.search(line):
            raise Refused("packet-leak")
    try:
        report.check_output(packet)
    except Refused:
        raise Refused("packet-leak") from None


def _validate_deps(deps: Iterable[str]) -> tuple[str, ...]:
    if isinstance(deps, (str, bytes)):
        raise Refused("invalid-environment")
    cleaned: list[str] = []
    for dep in deps:
        if not _valid_token(dep):
            raise Refused("invalid-environment")
        cleaned.append(dep)
    return tuple(sorted(set(cleaned)))


@contextmanager
def _locked_output(out: Path) -> Iterator[None]:
    try:
        lock_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise Refused("missing-assignments") from None
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("output-busy") from None
        yield
    finally:
        os.close(lock_fd)


def export_assignments(
    batch: journey_verify.Batch,
    *,
    checkout: Path | str,
    out_dir: Path | str,
    verifier: str,
    rehearsal: bool,
    permitted: Iterable[str] = (),
    simulated: Iterable[str] = (),
    verify_skill: Path | str | None = None,
    protocol_version: str = journey_verify.PROTOCOL_VERSION,
    rng: random.Random | None = None,
) -> dict:
    if rehearsal is not True:
        raise Refused("rehearsal-required")
    if batch.project == journey_verify.CONTROL_PROJECT:
        raise Refused("synthetic-control")
    if not _valid_token(verifier):
        raise Refused("invalid-verifier")
    permitted_deps = _validate_deps(permitted)
    simulated_deps = _validate_deps(simulated)
    if set(permitted_deps) & set(simulated_deps):
        raise Refused("invalid-environment")

    out = _validate_exchange_out_dir(out_dir, checkout=checkout)
    store = journey_verify.FileStore(out)
    checkout_root = _validate_checkout(checkout)
    verify_skill_digest = _verify_skill_digest(checkout_root, verify_skill)
    selection = journey_verify.select(batch, protocol_version=protocol_version)

    sealed_target = store._resolve(ASSIGNMENTS_KEY)
    if sealed_target.exists():
        raise Refused("assignments-exist")

    prng = secrets.SystemRandom() if rng is None else rng
    archive_cache: dict[str, str] = {}
    used_ids: set[str] = set()
    staged_tasks: list[tuple[str, bytes]] = []
    assignments: list[dict[str, object]] = []
    available_deps = set(permitted_deps) | set(simulated_deps)

    for entry in selection.entries:
        if entry.status != "eligible":
            continue
        candidate = entry.candidate
        case, plan = candidate.case, candidate.challenge
        if (
            case is None
            or plan is None
            or candidate.base is None
            or candidate.head is None
            or candidate.builder is None
            or entry.event_id is None
            or entry.protocol is None
        ):
            raise Refused("invalid-batch")
        if candidate.builder.casefold() == verifier.casefold():
            raise Refused("self-report")
        if set(case.dependencies) - available_deps:
            raise Refused("missing-dependency")

        for rev in (candidate.base, candidate.head):
            if rev not in archive_cache:
                archive_cache[rev] = journey_verify._group_hex(_git_commit_archive_digest(checkout_root, rev))

        environment = journey_case.Environment(
            permitted=permitted_deps,
            simulated=simulated_deps,
            fixtures=tuple(sorted(plan.challenge.fixtures)),
        )
        view, provenance = journey_case.blind(case, environment, journey_case.Claims())

        assignment_id = f"asg-{prng.getrandbits(96):024x}"
        while assignment_id in used_ids:
            assignment_id = f"asg-{prng.getrandbits(96):024x}"
        used_ids.add(assignment_id)

        blinded_plan, arm_map = _blind_plan(plan, prng)
        packet = _render_task_packet(view, blinded_plan, assignment_id=assignment_id)
        check_packet_leaks(
            packet,
            base=candidate.base,
            head=candidate.head,
            original_arm_ids=tuple(arm.id for arm in plan.challenge.arms),
        )
        packet_bytes = packet.encode("utf-8")
        grouped_base = journey_verify._group_hex(candidate.base)
        grouped_head = journey_verify._group_hex(candidate.head)
        target_entries = [
            {"role": "base", "revision": grouped_base, "source_digest": archive_cache[candidate.base]},
            {"role": "head", "revision": grouped_head, "source_digest": archive_cache[candidate.head]},
        ]
        prng.shuffle(target_entries)
        targets = dict(zip(TARGET_LABELS, target_entries, strict=True))

        staged_tasks.append((f"tasks/{assignment_id}.md", packet_bytes))
        assignments.append({
            "assignment_id": assignment_id,
            "project": candidate.project,
            "repo": candidate.repo,
            "parent": candidate.parent,
            "journey": candidate.journey,
            "event_id": entry.event_id,
            "protocol": entry.protocol,
            "intent_revision": candidate.intent_revision,
            "case_id": case.case_id,
            "verifier": verifier,
            "builder": candidate.builder,
            "base": grouped_base,
            "head": grouped_head,
            "required_qa": entry.required_qa,
            "plan_digest": journey_verify._group_hex(journey_verify._plan_digest(plan)),
            "view_digest": journey_verify._group_hex(provenance.view_digest),
            "packet_sha256": journey_verify._group_hex(hashlib.sha256(packet_bytes).hexdigest()),
            "verify_skill_digest": verify_skill_digest,
            "environment": {
                "permitted": list(view.environment.permitted),
                "simulated": list(view.environment.simulated),
                "fixtures": list(view.environment.fixtures),
            },
            "targets": targets,
            "arms": arm_map,
        })

    sealed_record = {
        "version": EXCHANGE_VERSION,
        "project": batch.project,
        "repo": batch.repo,
        "batch_digest": batch.input_digest,
        "as_of": batch.as_of,
        "as_of_excluded": batch.as_of_excluded,
        "protocol_version": selection.protocol_version,
        "assignments": assignments,
    }
    sealed_text = json.dumps(sealed_record, sort_keys=True, indent=2, allow_nan=False) + "\n"
    report.check_output(sealed_text)

    summary = {
        "version": EXCHANGE_VERSION,
        "provenance": {
            "source_kind": batch.source_kind,
            "project_id": batch.project,
            "repo": batch.repo,
            "exported_at": batch.exported_at,
            "as_of": batch.as_of,
            "as_of_excluded": batch.as_of_excluded,
            "input_digest": batch.input_digest,
            "mode": "offline-rehearsal",
            "rehearsal": True,
            "protocol_version": selection.protocol_version,
            "verifier": verifier,
            "verify_skill_digest": verify_skill_digest,
        },
        "counts": {
            **selection.counts,
            "exported": len(assignments),
        },
        "tasks_dir": "tasks",
        "tasks": [
            {
                "assignment_id": item["assignment_id"],
                "file": f"{item['assignment_id']}.md",
                "packet_sha256": item["packet_sha256"],
            }
            for item in assignments
        ],
        "sealed_record": ASSIGNMENTS_KEY,
    }
    report.check_output(json.dumps(summary, sort_keys=True, indent=2, allow_nan=False))

    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    with _locked_output(out):
        if store._resolve(ASSIGNMENTS_KEY).exists():
            raise Refused("assignments-exist")
        for key, data in staged_tasks:
            store.put(key, data)
        store.put(ASSIGNMENTS_KEY, sealed_text.encode("utf-8"))
    return summary


def _validate_str_map_table(value: object, expected_keys: frozenset[str]) -> dict[str, dict[str, str]]:
    if not isinstance(value, dict):
        raise Refused("invalid-assignments")
    for label, spec in value.items():
        if not isinstance(label, str) or not isinstance(spec, dict) or set(spec.keys()) != expected_keys:
            raise Refused("invalid-assignments")
        if not all(isinstance(spec[k], str) and spec[k] for k in expected_keys):
            raise Refused("invalid-assignments")
    return value


def _validate_assignment_shape(record: dict[str, object]) -> None:
    if set(record.keys()) != _ASSIGNMENT_KEYS:
        raise Refused("invalid-assignments")
    if any(not isinstance(record[k], str) or not record[k] for k in _ASSIGNMENT_STR_KEYS):
        raise Refused("invalid-assignments")
    if not _valid_token(record["verifier"]) or record["builder"] != record["builder"].strip():
        raise Refused("invalid-assignments")
    skill_digest = record["verify_skill_digest"]
    if skill_digest is not None and (not isinstance(skill_digest, str) or not skill_digest):
        raise Refused("invalid-assignments")
    env = record["environment"]
    if not isinstance(env, dict) or set(env.keys()) != _ENVIRONMENT_KEYS:
        raise Refused("invalid-assignments")
    if any(not isinstance(env[k], list) or not all(isinstance(item, str) for item in env[k]) for k in _ENVIRONMENT_KEYS):
        raise Refused("invalid-assignments")
    if any(not _valid_token(item) for k in ("permitted", "simulated") for item in env[k]):
        raise Refused("invalid-assignments")
    _validate_str_map_table(record["targets"], _TARGET_KEYS)
    _validate_str_map_table(record["arms"], _ARM_SPEC_KEYS)


def _load_sealed_assignments(store: journey_verify.FileStore) -> dict[str, object]:
    raw_bytes = store.fetch(ASSIGNMENTS_KEY)
    if raw_bytes is None:
        raise Refused("missing-assignments")
    try:
        sealed = json.loads(
            raw_bytes.decode("utf-8"),
            object_pairs_hook=report._unique_fields,
            parse_constant=report._finite,
            parse_float=report._finite,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Refused("invalid-assignments") from None
    if (
        not isinstance(sealed, dict)
        or set(sealed.keys()) != _SEALED_KEYS
        or type(sealed["version"]) is not int
        or sealed["version"] != EXCHANGE_VERSION
        or any(
            not isinstance(sealed[k], str) or not sealed[k]
            for k in ("project", "repo", "batch_digest", "as_of", "protocol_version")
        )
        or type(sealed["as_of_excluded"]) is not int
        or sealed["as_of_excluded"] < 0
        or not isinstance(sealed["assignments"], list)
    ):
        raise Refused("invalid-assignments")
    try:
        report._check_timestamp(sealed["as_of"])
    except Refused:
        raise Refused("invalid-assignments") from None
    seen_ids: set[str] = set()
    for row in sealed["assignments"]:
        if not isinstance(row, dict):
            raise Refused("invalid-assignments")
        row_id = row.get("assignment_id")
        if not isinstance(row_id, str) or not _valid_token(row_id) or row_id in seen_ids:
            raise Refused("invalid-assignments")
        seen_ids.add(row_id)
    return sealed


def _load_sealed_record(
    store: journey_verify.FileStore, assignment_id: str
) -> tuple[dict[str, object], dict[str, object]]:
    if not _valid_token(assignment_id):
        raise Refused("unknown-assignment")
    sealed = _load_sealed_assignments(store)
    matched = next((row for row in sealed["assignments"] if row["assignment_id"] == assignment_id), None)
    if matched is None:
        raise Refused("unknown-assignment")
    _validate_assignment_shape(matched)
    return sealed, matched


def _verify_sealed_header(
    sealed: Mapping[str, object],
    batch: journey_verify.Batch,
    selection: journey_verify.Selection,
) -> None:
    try:
        batch_cutoff = report._check_timestamp(batch.as_of)
    except Refused:
        raise Refused("invalid-batch") from None
    sealed_cutoff = report._check_timestamp(str(sealed["as_of"]))
    if (
        sealed["batch_digest"],
        sealed_cutoff,
        sealed["as_of_excluded"],
        sealed["protocol_version"],
        sealed["project"],
        sealed["repo"],
        len(sealed["assignments"]),
    ) != (
        batch.input_digest,
        batch_cutoff,
        batch.as_of_excluded,
        selection.protocol_version,
        batch.project,
        batch.repo,
        selection.counts["eligible"],
    ):
        raise Refused("changed-inputs")


def _reconstruct_blinded_plan(
    plan: journey_challenge.Plan, sealed_arms: dict[str, dict[str, str]]
) -> journey_challenge.Plan:
    expected_refs = [f"arm-{index}" for index in range(1, len(plan.challenge.arms) + 1)]
    if set(sealed_arms.keys()) != set(expected_refs):
        raise Refused("changed-inputs")
    arms_by_id = {arm.id: arm for arm in plan.challenge.arms}
    if len(arms_by_id) != len(plan.challenge.arms):
        raise Refused("changed-inputs")
    ordered_arms: list[journey_challenge.Arm] = []
    seen_arm_ids: set[str] = set()
    for ref in expected_refs:
        spec = sealed_arms[ref]
        arm = arms_by_id.get(spec["id"])
        if arm is None or arm.role != spec["role"] or arm.id in seen_arm_ids:
            raise Refused("changed-inputs")
        seen_arm_ids.add(arm.id)
        ordered_arms.append(arm)
    blinded_plan, _ = _apply_arm_order(plan, ordered_arms)
    return blinded_plan


def verify_assignment(
    batch: journey_verify.Batch,
    *,
    checkout: Path | str,
    out_dir: Path | str,
    assignment_id: str,
    rehearsal: bool,
    verify_skill: Path | str | None = None,
    protocol_version: str = journey_verify.PROTOCOL_VERSION,
) -> VerifiedAssignment:
    if rehearsal is not True:
        raise Refused("rehearsal-required")
    if batch.project == journey_verify.CONTROL_PROJECT:
        raise Refused("synthetic-control")

    store = journey_verify.FileStore(out_dir)
    sealed, record = _load_sealed_record(store, assignment_id)
    selection = journey_verify.select(batch, protocol_version=protocol_version)
    _verify_sealed_header(sealed, batch, selection)

    entry = next(
        (item for item in selection.entries if item.status == "eligible" and item.event_id == record["event_id"]),
        None,
    )
    if entry is None:
        raise Refused("changed-inputs")
    candidate = entry.candidate
    case, plan = candidate.case, candidate.challenge
    if (
        case is None or plan is None or candidate.base is None or candidate.head is None
        or candidate.builder is None or entry.event_id is None or entry.protocol is None
    ):
        raise Refused("invalid-batch")

    grouped_base = journey_verify._group_hex(candidate.base)
    grouped_head = journey_verify._group_hex(candidate.head)
    expected_fields = {
        "project": candidate.project,
        "repo": candidate.repo,
        "parent": candidate.parent,
        "journey": candidate.journey,
        "intent_revision": candidate.intent_revision,
        "case_id": case.case_id,
        "protocol": entry.protocol,
        "required_qa": entry.required_qa,
        "builder": candidate.builder,
        "base": grouped_base,
        "head": grouped_head,
        "plan_digest": journey_verify._group_hex(journey_verify._plan_digest(plan)),
    }
    if any(record[key] != value for key, value in expected_fields.items()):
        raise Refused("changed-inputs")

    if str(record["verifier"]).casefold() == candidate.builder.casefold():
        raise Refused("self-report")

    sealed_env = record["environment"]
    permitted_deps = tuple(sorted(set(sealed_env["permitted"])))
    simulated_deps = tuple(sorted(set(sealed_env["simulated"])))
    expected_fixtures = tuple(sorted(plan.challenge.fixtures))
    if (
        sealed_env["permitted"] != list(permitted_deps)
        or sealed_env["simulated"] != list(simulated_deps)
        or sealed_env["fixtures"] != list(expected_fixtures)
        or (set(permitted_deps) & set(simulated_deps))
    ):
        raise Refused("changed-inputs")
    try:
        view, provenance = journey_case.blind(
            case,
            journey_case.Environment(permitted=permitted_deps, simulated=simulated_deps, fixtures=expected_fixtures),
            journey_case.Claims(),
        )
    except journey_case.CaseError:
        raise Refused("changed-inputs") from None
    if record["view_digest"] != journey_verify._group_hex(provenance.view_digest):
        raise Refused("changed-inputs")

    blinded_plan = _reconstruct_blinded_plan(plan, record["arms"])

    packet_bytes = store.fetch(f"tasks/{assignment_id}.md")
    if packet_bytes is None:
        raise Refused("changed-inputs")
    if journey_verify._group_hex(hashlib.sha256(packet_bytes).hexdigest()) != record["packet_sha256"]:
        raise Refused("changed-inputs")
    if packet_bytes != _render_task_packet(view, blinded_plan, assignment_id=assignment_id).encode("utf-8"):
        raise Refused("changed-inputs")

    checkout_root = _validate_checkout(checkout)
    if _verify_skill_digest(checkout, verify_skill) != record["verify_skill_digest"]:
        raise Refused("changed-inputs")

    sealed_targets = record["targets"]
    if set(sealed_targets.keys()) != set(TARGET_LABELS) or {
        sealed_targets[label]["role"] for label in TARGET_LABELS
    } != {"base", "head"}:
        raise Refused("changed-inputs")
    expected_rev_by_role = {"base": (candidate.base, grouped_base), "head": (candidate.head, grouped_head)}
    archive_cache: dict[str, str] = {}
    verified_targets: dict[str, dict[str, str]] = {}
    for label in TARGET_LABELS:
        spec = sealed_targets[label]
        role = spec["role"]
        raw_rev, grouped_rev = expected_rev_by_role[role]
        if spec["revision"] != grouped_rev:
            raise Refused("changed-inputs")
        if raw_rev not in archive_cache:
            archive_cache[raw_rev] = journey_verify._group_hex(_git_commit_archive_digest(checkout_root, raw_rev))
        if spec["source_digest"] != archive_cache[raw_rev]:
            raise Refused("changed-inputs")
        verified_targets[label] = {"role": role, "revision": grouped_rev, "source_digest": archive_cache[raw_rev]}

    return VerifiedAssignment(
        assignment=record, entry=entry, view=view, blinded_plan=blinded_plan, targets=verified_targets,
    )


def _reject_self_report_keys(
    value: object,
    *,
    verified_deps: frozenset[str] = frozenset(),
    path: tuple[str | int, ...] = (),
) -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            is_verified_dep = path == ("report", "dependencies") and isinstance(key, str) and key in verified_deps
            if isinstance(key, str) and not is_verified_dep and key.casefold() in _SELF_REPORT_KEYS:
                raise Refused("self-report")
            _reject_self_report_keys(
                child,
                verified_deps=verified_deps,
                path=(*path, key) if isinstance(key, str) else (*path, ""),
            )
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_self_report_keys(item, verified_deps=verified_deps, path=(*path, index))


def _normalize_sha256(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    lowered = value.lower()
    if _RAW_SHA256.fullmatch(lowered):
        return journey_verify._group_hex(lowered)
    if _GROUPED_SHA256.fullmatch(lowered):
        return lowered
    return None


def _sibling_sealed_digests(
    store: journey_verify.FileStore,
    assignment_id: str,
    expected_packet_sha256: str,
) -> tuple[frozenset[str], frozenset[str]]:
    sealed, _ = _load_sealed_record(store, assignment_id)
    expected_packet = _normalize_sha256(expected_packet_sha256)
    packet_digests: set[str] = set()
    source_digests: set[str] = set()
    for row in sealed["assignments"]:
        if row["assignment_id"] == assignment_id:
            continue
        packet_digest = _normalize_sha256(row.get("packet_sha256"))
        if packet_digest is not None and packet_digest != expected_packet:
            packet_digests.add(packet_digest)
        targets = row.get("targets")
        if isinstance(targets, Mapping):
            for spec in targets.values():
                if isinstance(spec, Mapping):
                    source_digest = _normalize_sha256(spec.get("source_digest"))
                    if source_digest is not None:
                        source_digests.add(source_digest)
    return frozenset(packet_digests), frozenset(source_digests)


def _verify_envelope_header(
    verified: VerifiedAssignment,
    envelope: Mapping[str, object],
    *,
    sibling_packet_digests: frozenset[str] = frozenset(),
    swap_on_assignment_mismatch: bool = False,
    swap_on_case_mismatch: bool = False,
) -> journey_verifier.Report:
    if not isinstance(envelope, Mapping):
        raise Refused("invalid-envelope")
    verified_deps = frozenset((*verified.view.environment.permitted, *verified.view.environment.simulated))
    try:
        _reject_self_report_keys(envelope, verified_deps=verified_deps)
    except RecursionError:
        raise Refused("invalid-envelope") from None
    keys = set(envelope.keys())
    if not all(isinstance(k, str) for k in keys) or not (_REQUIRED_ENVELOPE_KEYS <= keys <= ENVELOPE_KEYS):
        raise Refused("invalid-envelope")
    if type(envelope["version"]) is not int or envelope["version"] != EXCHANGE_VERSION:
        raise Refused("invalid-envelope")

    verifier = envelope["verifier"]
    if isinstance(verifier, str) and verifier.casefold() == str(verified.assignment["builder"]).casefold():
        raise Refused("self-report")
    if not _valid_token(verifier):
        raise Refused("invalid-verifier")
    if verifier != verified.assignment["verifier"]:
        raise Refused("unassigned-verifier")

    assignment_id = envelope["assignment_id"]
    if not isinstance(assignment_id, str) or not assignment_id:
        raise Refused("invalid-envelope")
    if assignment_id != verified.assignment["assignment_id"]:
        raise Refused("swapped-submission" if swap_on_assignment_mismatch else "changed-inputs")

    if "packet_sha256" in envelope:
        normalized = _normalize_sha256(envelope["packet_sha256"])
        if normalized is None:
            raise Refused("changed-inputs")
        if normalized != verified.assignment["packet_sha256"]:
            if normalized in sibling_packet_digests:
                raise Refused("swapped-submission")
            raise Refused("changed-inputs")

    raw_report = envelope["report"]
    if not isinstance(raw_report, Mapping):
        raise Refused("invalid-report")
    if swap_on_case_mismatch:
        raw_case = raw_report.get("case")
        if isinstance(raw_case, str) and raw_case.strip() and raw_case != verified.view.case_ref:
            raise Refused("swapped-submission")
    try:
        return journey_verifier.read_report(verified.view, verified.blinded_plan, raw_report)
    except (journey_verifier.ReportError, TypeError):
        raise Refused("invalid-report") from None


def verify_report(verified: VerifiedAssignment, envelope: Mapping[str, object]) -> journey_verifier.Report:
    return _verify_envelope_header(verified, envelope)


def _valid_proof_ref(value: object) -> bool:
    return isinstance(value, str) and bool(value) and journey_verifier._PROOF_REF.fullmatch(value) is not None


def _freeze_mapping(value: Mapping[object, object], *, _depth: int = 0) -> Mapping[str, object]:
    if _depth > _MAX_SNAPSHOT_DEPTH:
        raise Refused("invalid-runs")
    frozen: dict[str, object] = {}
    for key, child in value.items():
        if not isinstance(key, str):
            raise Refused("invalid-runs")
        frozen[key] = _freeze_json_value(child, _depth=_depth + 1)
    return MappingProxyType(frozen)


def _freeze_json_value(value: object, *, _depth: int = 0) -> object:
    if _depth > _MAX_SNAPSHOT_DEPTH:
        raise Refused("invalid-runs")
    if value is None or type(value) is bool or type(value) is int or isinstance(value, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise Refused("invalid-runs")
        return value
    if isinstance(value, Mapping):
        return _freeze_mapping(value, _depth=_depth)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json_value(item, _depth=_depth + 1) for item in value)
    raise Refused("invalid-runs")


def _validate_state_snapshot(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise Refused("invalid-runs")
    if "persisted_count" in value:
        count = value["persisted_count"]
        if type(count) is not int or count < 0:
            raise Refused("invalid-runs")
    try:
        return _freeze_mapping(value)
    except RecursionError:
        raise Refused("invalid-runs") from None


def _validate_bound_step(raw_step: object) -> BoundStep:
    if not isinstance(raw_step, Mapping):
        raise Refused("invalid-runs")
    step_keys = set(raw_step.keys())
    if not all(isinstance(k, str) for k in step_keys) or (step_keys - _STEP_KEYS):
        raise Refused("invalid-runs")
    if "proof" not in raw_step:
        raise Refused("missing-source-bytes")
    if step_keys != _STEP_KEYS:
        raise Refused("invalid-runs")

    step_text, kind, raw_observed, failed, proof = (
        raw_step["step"], raw_step["kind"], raw_step["observed"], raw_step["failed"], raw_step["proof"],
    )
    if not isinstance(step_text, str) or not step_text:
        raise Refused("invalid-runs")
    if not isinstance(kind, str) or kind not in journey_run.SAFE_EFFECTS:
        raise Refused("invalid-runs")
    if (
        not isinstance(raw_observed, str)
        or len(raw_observed) > journey_verifier.MAX_TEXT_CHARS
        or not raw_observed.isprintable()
    ):
        raise Refused("invalid-runs")
    observed = raw_observed.strip()
    if not observed:
        raise Refused("invalid-runs")
    if type(failed) is not bool:
        raise Refused("invalid-runs")
    if proof is None:
        raise Refused("missing-source-bytes")
    if not isinstance(proof, str):
        raise Refused("invalid-runs")
    if not proof.strip():
        raise Refused("missing-source-bytes")
    if not _valid_proof_ref(proof):
        raise Refused("invalid-runs")
    return BoundStep(step=step_text, kind=kind, observed=observed, failed=failed, proof=proof)


def _validate_runs(
    verified: VerifiedAssignment,
    raw_runs: object,
    *,
    other_source_digests: Iterable[str] = (),
) -> tuple[BoundRun, ...]:
    if raw_runs is None:
        raise Refused("missing-source-bytes")
    if not isinstance(raw_runs, (list, tuple)) or isinstance(other_source_digests, (str, bytes)):
        raise Refused("invalid-runs")
    if not raw_runs:
        raise Refused("missing-source-bytes")

    other_digests = {
        norm for digest in other_source_digests if (norm := _normalize_sha256(digest)) is not None
    }
    sealed_arms = verified.assignment["arms"]
    plan_arms_by_ref = {arm.id: arm for arm in verified.blinded_plan.challenge.arms}
    raw_revisions = {"base": verified.entry.candidate.base, "head": verified.entry.candidate.head}

    bound_runs: list[BoundRun] = []
    seen_keys: set[tuple[str, str, int]] = set()
    seen_targets: set[str] = set()

    for raw_run in raw_runs:
        if not isinstance(raw_run, Mapping):
            raise Refused("invalid-runs")
        run_keys = set(raw_run.keys())
        if not all(isinstance(k, str) for k in run_keys) or (run_keys - _RUN_KEYS):
            raise Refused("invalid-runs")
        if "source_digest" not in raw_run:
            raise Refused("missing-source-bytes")
        if run_keys != _RUN_KEYS:
            raise Refused("invalid-runs")

        target = raw_run["target"]
        if not isinstance(target, str) or target not in TARGET_LABELS or target not in verified.targets:
            raise Refused("invalid-runs")

        raw_digest = raw_run["source_digest"]
        if raw_digest is None:
            raise Refused("missing-source-bytes")
        if not isinstance(raw_digest, str):
            raise Refused("invalid-runs")
        normalized_digest = _normalize_sha256(raw_digest)
        if normalized_digest is None:
            raise Refused("missing-source-bytes")

        target_spec = verified.targets[target]
        expected_digest = target_spec["source_digest"]
        if normalized_digest != expected_digest:
            other_target_digests = {
                spec["source_digest"] for label, spec in verified.targets.items() if label != target
            }
            if normalized_digest in other_target_digests or normalized_digest in other_digests:
                raise Refused("swapped-submission")
            raise Refused("missing-source-bytes")

        arm_ref = raw_run["arm"]
        if not isinstance(arm_ref, str) or arm_ref not in sealed_arms or arm_ref not in plan_arms_by_ref:
            raise Refused("invalid-runs")
        attempt = raw_run["attempt"]
        if type(attempt) is not int or attempt < 1 or attempt > _MAX_ATTEMPT:
            raise Refused("invalid-runs")
        run_key = (target, arm_ref, attempt)
        if run_key in seen_keys:
            raise Refused("invalid-runs")
        seen_keys.add(run_key)

        before = _validate_state_snapshot(raw_run["before"])
        after = _validate_state_snapshot(raw_run["after"])

        raw_steps = raw_run["steps"]
        if not isinstance(raw_steps, (list, tuple)) or not raw_steps:
            raise Refused("invalid-runs")
        bound_steps = tuple(_validate_bound_step(raw_step) for raw_step in raw_steps)

        own_steps = plan_arms_by_ref[arm_ref].steps
        other_arm_steps = [arm.steps for ref, arm in plan_arms_by_ref.items() if ref != arm_ref]
        other_unique_steps = {step for steps in other_arm_steps for step in steps} - set(own_steps)
        step_texts = tuple(step.step for step in bound_steps)
        if any(text in other_unique_steps for text in step_texts):
            raise Refused("swapped-submission")
        if len(step_texts) > len(own_steps) or step_texts != own_steps[: len(step_texts)]:
            if any(
                len(step_texts) <= len(other_steps) and step_texts == other_steps[: len(step_texts)]
                for other_steps in other_arm_steps
            ):
                raise Refused("swapped-submission")
            raise Refused("invalid-runs")

        role = target_spec["role"]
        raw_revision = raw_revisions.get(role)
        if not isinstance(raw_revision, str) or _RAW_SHA1.fullmatch(raw_revision) is None:
            raise Refused("changed-inputs")

        arm_spec = sealed_arms[arm_ref]
        bound_runs.append(
            BoundRun(
                target=target,
                role=role,
                revision=raw_revision,
                source_digest=expected_digest,
                arm_ref=arm_ref,
                arm_id=arm_spec["id"],
                arm_role=arm_spec["role"],
                attempt=attempt,
                before=before,
                after=after,
                steps=bound_steps,
            )
        )
        seen_targets.add(target)

    if seen_targets != set(TARGET_LABELS):
        raise Refused("missing-source-bytes")
    return tuple(bound_runs)


def _validate_proofs(
    raw_proofs: object,
    *,
    required_refs: Iterable[str],
) -> tuple[Mapping[str, bytes], Mapping[str, str]]:
    if isinstance(required_refs, (str, bytes)):
        raise Refused("invalid-proofs")
    required: set[str] = set()
    for ref in required_refs:
        if not _valid_proof_ref(ref):
            raise Refused("invalid-proofs")
        required.add(ref)

    if raw_proofs is None:
        raise Refused("missing-source-bytes")
    if not isinstance(raw_proofs, Mapping):
        raise Refused("invalid-proofs")
    if not raw_proofs:
        raise Refused("missing-source-bytes")

    bytes_map: dict[str, bytes] = {}
    digests_map: dict[str, str] = {}
    for ref, entry in raw_proofs.items():
        if not _valid_proof_ref(ref) or not isinstance(entry, Mapping):
            raise Refused("invalid-proofs")
        entry_keys = set(entry.keys())
        if not all(isinstance(k, str) for k in entry_keys) or (entry_keys - _PROOF_KEYS):
            raise Refused("invalid-proofs")
        if "content_base64" not in entry or "sha256" not in entry:
            raise Refused("missing-source-bytes")

        raw_b64, raw_sha = entry["content_base64"], entry["sha256"]
        if raw_b64 is None:
            raise Refused("missing-source-bytes")
        if not isinstance(raw_b64, str):
            raise Refused("invalid-proofs")
        if not raw_b64 or not raw_b64.isascii():
            raise Refused("missing-source-bytes")
        try:
            decoded = base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError):
            raise Refused("missing-source-bytes") from None
        if not decoded or base64.b64encode(decoded).decode("ascii") != raw_b64:
            raise Refused("missing-source-bytes")

        if raw_sha is None:
            raise Refused("missing-source-bytes")
        if not isinstance(raw_sha, str):
            raise Refused("invalid-proofs")
        claimed_digest = _normalize_sha256(raw_sha)
        actual_digest = journey_verify._group_hex(hashlib.sha256(decoded).hexdigest())
        if claimed_digest is None or claimed_digest != actual_digest:
            raise Refused("missing-source-bytes")

        bytes_map[ref] = decoded
        digests_map[ref] = actual_digest

    if not (required <= set(bytes_map)):
        raise Refused("missing-source-bytes")
    return MappingProxyType(bytes_map), MappingProxyType(digests_map)


def _is_control_envelope(envelope: Mapping[object, object]) -> bool:
    if envelope.get("project") == journey_verify.CONTROL_PROJECT:
        return True
    provenance = envelope.get("provenance")
    return isinstance(provenance, Mapping) and (
        provenance.get("project_id") == journey_verify.CONTROL_PROJECT
        or provenance.get("scope") == "control"
    )


def bind_submission(
    batch: journey_verify.Batch,
    *,
    checkout: Path | str,
    out_dir: Path | str,
    envelope: Mapping[str, object],
    rehearsal: bool,
    expected_assignment_id: str | None = None,
    verify_skill: Path | str | None = None,
    protocol_version: str = journey_verify.PROTOCOL_VERSION,
) -> BoundSubmission:
    if rehearsal is not True:
        raise Refused("rehearsal-required")
    if batch.project == journey_verify.CONTROL_PROJECT:
        raise Refused("synthetic-control")
    if not isinstance(envelope, Mapping):
        raise Refused("invalid-envelope")
    if _is_control_envelope(envelope):
        raise Refused("synthetic-control")

    raw_assignment_id = envelope.get("assignment_id")
    if expected_assignment_id is None:
        if not isinstance(raw_assignment_id, str) or not raw_assignment_id.strip():
            raise Refused("invalid-envelope")
        target_assignment_id = raw_assignment_id
    else:
        target_assignment_id = expected_assignment_id

    verified = verify_assignment(
        batch,
        checkout=checkout,
        out_dir=out_dir,
        assignment_id=target_assignment_id,
        rehearsal=rehearsal,
        verify_skill=verify_skill,
        protocol_version=protocol_version,
    )

    if not isinstance(raw_assignment_id, str) or not raw_assignment_id.strip():
        raise Refused("invalid-envelope")
    if raw_assignment_id != verified.assignment["assignment_id"]:
        raise Refused("swapped-submission")

    store = journey_verify.FileStore(out_dir)
    sibling_packet_digests, sibling_source_digests = _sibling_sealed_digests(
        store,
        str(verified.assignment["assignment_id"]),
        str(verified.assignment["packet_sha256"]),
    )
    parsed_report = _verify_envelope_header(
        verified,
        envelope,
        sibling_packet_digests=sibling_packet_digests,
        swap_on_assignment_mismatch=True,
        swap_on_case_mismatch=True,
    )
    runs = _validate_runs(
        verified,
        envelope.get("runs"),
        other_source_digests=sibling_source_digests,
    )
    required_refs = sorted({
        *(ref for obs in parsed_report.observations for ref in obs.proof),
        *(step.proof for run in runs for step in run.steps),
    })
    proofs, proof_digests = _validate_proofs(envelope.get("proofs"), required_refs=required_refs)
    target_digests = MappingProxyType({
        spec["role"]: spec["source_digest"] for spec in verified.targets.values()
    })
    return BoundSubmission(
        verified=verified,
        assignment_id=str(verified.assignment["assignment_id"]),
        project=str(verified.assignment["project"]),
        repo=str(verified.assignment["repo"]),
        base=str(verified.entry.candidate.base),
        head=str(verified.entry.candidate.head),
        verifier=str(verified.assignment["verifier"]),
        report=parsed_report,
        runs=runs,
        proofs=proofs,
        proof_digests=proof_digests,
        target_digests=target_digests,
    )


def bound_to_record(bound: BoundSubmission) -> dict[str, object]:
    assignment = bound.verified.assignment
    all_proof_refs = sorted({
        *bound.proofs,
        *(step.proof for run in bound.runs for step in run.steps),
    })
    proof_ids = {ref: f"proof-{index}" for index, ref in enumerate(all_proof_refs, start=1)}
    record: dict[str, object] = {
        "version": EXCHANGE_VERSION,
        "mode": "offline-rehearsal",
        "rehearsal": True,
        "assignment_id": bound.assignment_id,
        "project": bound.project,
        "repo": bound.repo,
        "parent": str(assignment["parent"]),
        "journey": str(assignment["journey"]),
        "event_id": str(assignment["event_id"]),
        "protocol": str(assignment["protocol"]),
        "case_id": str(assignment["case_id"]),
        "verifier": bound.verifier,
        "builder": str(assignment["builder"]),
        "base": journey_verify._group_hex(bound.base),
        "head": journey_verify._group_hex(bound.head),
        "packet_sha256": str(assignment["packet_sha256"]),
        "verify_skill_digest": assignment["verify_skill_digest"],
        "targets": {role: bound.target_digests[role] for role in sorted(bound.target_digests)},
        "report": {
            "case": bound.report.case,
            "observations": len(bound.report.observations),
            "missing": len(bound.report.missing),
            "advisory": len(bound.report.advisory),
            "dependencies": dict(sorted(bound.report.fidelity.items())),
        },
        "runs": [
            {
                "target": run.target,
                "role": run.role,
                "revision": journey_verify._group_hex(run.revision),
                "source_digest": run.source_digest,
                "arm_ref": run.arm_ref,
                "arm_id": run.arm_id,
                "arm_role": run.arm_role,
                "attempt": run.attempt,
                "steps": len(run.steps),
                "failed_steps": sum(1 for step in run.steps if step.failed),
                "proofs": [proof_ids[step.proof] for step in run.steps],
            }
            for run in bound.runs
        ],
        "proofs": {
            proof_ids[ref]: {
                "sha256": bound.proof_digests[ref],
                "bytes": len(bound.proofs[ref]),
            }
            for ref in sorted(bound.proofs)
        },
    }
    report.check_output(json.dumps(record, sort_keys=True, indent=2, allow_nan=False))
    return record


def _strip_proof(state: Mapping[str, object]) -> Mapping[str, object]:
    return MappingProxyType(
        {key: journey_run._freeze_value(value) for key, value in state.items() if key != "proof"}
    )


class _ReplaySession:
    def __init__(self, run: BoundRun, proofs: Mapping[str, bytes]) -> None:
        self._run = run
        self._proofs = proofs
        self._reads = 0
        self._step_index = 0

    def reset(self) -> None:
        return None

    def read_state(self) -> Mapping[str, object]:
        state = self._run.before if self._reads == 0 else self._run.after
        self._reads += 1
        return {key: value for key, value in state.items() if key != "proof"}

    def perform(self, step: str) -> journey_run.Effect:
        if self._step_index >= len(self._run.steps):
            raise journey_run.Unavailable("observation")
        bound_step = self._run.steps[self._step_index]
        self._step_index += 1
        if bound_step.step != step:
            raise journey_run.Unavailable("observation")
        artifact = self._proofs.get(bound_step.proof)
        if artifact is None:
            raise journey_run.Unavailable("observation")
        return journey_run.Effect(
            kind=bound_step.kind,
            observed=_redact_observed(bound_step.observed),
            artifact=artifact,
            failed=bound_step.failed,
        )

    def release(self) -> None:
        return None


class _ReplayAdapter:
    name = "replay"
    isolated = True

    def __init__(self, bound: BoundSubmission, plan: journey_challenge.Plan) -> None:
        self.effects = journey_run._allowed_effects(plan)
        self._base = bound.base
        self._head = bound.head
        self._proofs = bound.proofs
        self._arms_by_steps = {arm.steps: arm.id for arm in plan.challenge.arms}
        self._runs: dict[tuple[str, str, int], BoundRun] = {
            (run.role, run.arm_id, run.attempt): run for run in bound.runs
        }
        self._counts: dict[tuple[str, str], int] = {}

    def open(
        self,
        target: journey_run.Target,
        fixtures: frozenset[str],
        brief: journey_run.VerifierBrief,
    ) -> _ReplaySession:
        if target.revision == self._head:
            role = "head"
        elif target.revision == self._base:
            role = "base"
        else:
            raise journey_run.Unavailable("observation")
        arm_id = self._arms_by_steps.get(brief.arm.steps)
        if arm_id is None:
            raise journey_run.Unavailable("observation")
        key = (role, arm_id)
        attempt = self._counts.get(key, 0) + 1
        self._counts[key] = attempt
        run = self._runs.get((role, arm_id, attempt))
        if run is None or run.revision != target.revision:
            raise journey_run.Unavailable("observation")
        return _ReplaySession(run, self._proofs)


def _delivery_run_clean(
    plan: journey_challenge.Plan,
    result: journey_run.RunResult,
    outcome: journey_verify.EntryOutcome,
) -> bool:
    if outcome.verdict == "supported":
        return True
    assessment = result.assessment
    if (
        result.rejected
        or not result.complete
        or assessment is None
        or assessment.refused
        or not assessment.findings
        or result.first_failure is not None
    ):
        return False
    subject_attempts = [attempt for attempt in result.attempts if attempt.role == "subject"]
    if not subject_attempts or not all(attempt.status == "passed" for attempt in result.attempts):
        return False
    for attempt in subject_attempts:
        if (
            attempt.material_failure
            or attempt.persisted == "broken"
            or any(effect.failed for effect in attempt.effects)
            or not attempt.artifacts
            or any(
                artifact.status != "verified" or artifact.verification.status != "verified"
                for artifact in attempt.artifacts
            )
        ):
            return False
        if plan.challenge.writes and plan.transition.adds is not None:
            before_count = None if attempt.before is None else attempt.before.get("persisted_count")
            after_count = None if attempt.after is None else attempt.after.get("persisted_count")
            if (
                type(before_count) is not int
                or type(after_count) is not int
                or after_count != before_count + plan.transition.adds
            ):
                return False
    return all(finding.status == "simulated" for finding in assessment.findings)


def _audit_submitted_runs(
    bound: BoundSubmission,
    case: journey_case.JourneyCase,
    plan: journey_challenge.Plan,
    *,
    allowed: frozenset[str],
    run_env: journey_run.RunEnvironment,
    existing_attempts: tuple[journey_run.Attempt, ...] = (),
) -> tuple[journey_run.Attempt, ...]:
    arm_order = {arm.id: idx for idx, arm in enumerate(journey_run._ordered_arms(plan.challenge.arms))}
    ordered_runs = sorted(
        bound.runs,
        key=lambda run: (0 if run.role == "head" else 1, arm_order.get(run.arm_id, len(arm_order)), run.attempt),
    )
    recorded: set[tuple[str, str, int, str]] = {
        ("head" if attempt.role == "subject" else "base", attempt.arm, attempt.index, attempt.status)
        for attempt in existing_attempts
    }
    baseline: object = journey_run._UNSET
    for attempt in existing_attempts:
        if attempt.before is not None:
            baseline = journey_run._snapshot_state(attempt.before)
            break

    persisted: journey_run.PersistedStatus | None = (
        "unproven" if (plan.challenge.writes and plan.transition.adds is not None) else None
    )

    def make_attempt(
        run: BoundRun,
        status: journey_run.AttemptStatus,
        before: Mapping[str, object],
        *,
        steps: tuple[str, ...] = (),
        effects: tuple[journey_run.Effect, ...] = (),
    ) -> journey_run.Attempt:
        role: journey_run.AttemptRole = "subject" if run.role == "head" else "base"
        if role == "base":
            phase: journey_run.AttemptPhase = "base"
        elif run.attempt > 1:
            phase = "reproduction"
        else:
            phase = "control" if run.arm_role == "control" else "challenge"
        return journey_run.Attempt(
            arm=run.arm_id,
            role=role,
            phase=phase,
            index=run.attempt,
            steps=steps,
            effects=effects,
            elapsed_seconds=0.0,
            status=status,
            revision=run.revision,
            intent_revision=case.revision,
            environment=run_env,
            before=before,
            after=None,
            artifacts=(),
            unavailable=(),
            persisted=persisted,
            material_failure=False,
        )

    violations: list[journey_run.Attempt] = []
    for run in ordered_runs:
        before_frozen = _strip_proof(run.before)
        before_snapshot = journey_run._snapshot_state(before_frozen)
        if baseline is journey_run._UNSET:
            baseline = before_snapshot
        elif before_snapshot != baseline:
            key = (run.role, run.arm_id, run.attempt, "reset-unconfirmed")
            if key not in recorded:
                violations.append(make_attempt(run, "reset-unconfirmed", before_frozen))
                recorded.add(key)

        steps_done: list[str] = []
        effects_done: list[journey_run.Effect] = []
        for step in run.steps:
            steps_done.append(step.step)
            effects_done.append(journey_run.Effect(step.kind, _redact_observed(step.observed), failed=step.failed))
            if step.kind not in allowed:
                key = (run.role, run.arm_id, run.attempt, "unsafe-effect")
                if key not in recorded:
                    violations.append(
                        make_attempt(
                            run,
                            "unsafe-effect",
                            before_frozen,
                            steps=tuple(steps_done),
                            effects=tuple(effects_done),
                        )
                    )
                    recorded.add(key)
                break
    return tuple(violations)


def replay_submission(
    bound: BoundSubmission,
    *,
    out_dir: Path | str,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], int] = lambda: int(time.time()),
) -> ReplayOutcome:
    if bound.project == journey_verify.CONTROL_PROJECT:
        raise Refused("synthetic-control")
    entry = bound.verified.entry
    candidate = entry.candidate
    case, plan = candidate.case, candidate.challenge
    if (
        entry.status != "eligible"
        or case is None
        or plan is None
        or candidate.intent is None
        or candidate.base is None
        or candidate.head is None
        or candidate.builder is None
    ):
        raise Refused("invalid-batch")

    out = journey_verify.validate_out_dir(out_dir)

    sealed_env = bound.verified.view.environment
    case_deps = tuple(sorted(set(case.dependencies)))
    simulated = tuple(
        dep
        for dep in case_deps
        if dep in sealed_env.simulated or bound.report.fidelity.get(dep) == "simulated"
    )
    simulated_set = set(simulated)
    missing = tuple(
        dep
        for dep in case_deps
        if bound.report.fidelity.get(dep) not in ("real", "simulated")
        or (dep not in sealed_env.permitted and dep not in sealed_env.simulated)
    )
    missing_set = set(missing)
    permitted = tuple(dep for dep in case_deps if dep not in simulated_set and dep not in missing_set)
    fixtures = tuple(sorted(plan.challenge.fixtures))
    allowed = journey_run._allowed_effects(plan)
    run_env = journey_run.RunEnvironment(
        adapter=_ReplayAdapter.name,
        permitted=permitted,
        simulated=simulated,
        fixtures=fixtures,
    )

    if missing:
        violations = _audit_submitted_runs(
            bound,
            case,
            plan,
            allowed=allowed,
            run_env=run_env,
        )
        reasons = tuple(sorted({"missing-dependency", *(attempt.status for attempt in violations)}))
        outcome = journey_verify.EntryOutcome(
            verdict=f"unavailable({','.join(missing)})",
            completed=False,
            complete=False,
            unavailable=missing,
            incomplete_reasons=reasons,
        )
        rehearsed = bool(simulated_set) or not case.dependencies
        credits = tuple(
            ObligationCredit(
                obligation=obligation.id,
                credited=False,
                unverified=(
                    "simulated"
                    if (
                        (obligation.dependency in simulated_set)
                        if obligation.dependency is not None
                        else rehearsed
                    )
                    else None
                ),
            )
            for obligation in bound.verified.view.obligations
        )
        return ReplayOutcome(
            outcome=outcome,
            credits=credits,
            simulated=simulated,
            result=journey_run.RunResult(attempts=violations, complete=False),
        )

    store = journey_verify.FileStore(out / "artifacts")
    view, _ = journey_case.blind(
        case,
        journey_case.Environment(
            permitted=permitted,
            simulated=simulated,
            fixtures=fixtures,
        ),
        journey_case.Claims(),
    )

    projects = ProjectIdentityRegistry.from_bindings((RepoBinding(candidate.project, candidate.repo),))
    request = journey_run.RunRequest(
        case=case,
        view=view,
        plan=plan,
        subject=journey_case.Subject(candidate.repo, candidate.base, candidate.head),
        projects=projects,
        adapter=_ReplayAdapter.name,
        verifier=bound.verifier,
        author=candidate.builder,
        clock=clock,
        snapshot=candidate.intent,
        store=store,
        now=now,
    )
    registry = journey_run.Registry.from_adapters((_ReplayAdapter(bound, plan),))
    result = journey_run.run(request, registry)
    if not result.rejected:
        violations = _audit_submitted_runs(
            bound,
            case,
            plan,
            allowed=allowed,
            run_env=run_env,
            existing_attempts=result.attempts,
        )
        if violations:
            result = replace(result, attempts=(*result.attempts, *violations), complete=False)
    outcome = journey_verify._map_run_result(result)

    clean_delivery = _delivery_run_clean(plan, result, outcome)
    credits_list: list[ObligationCredit] = []
    for obligation in view.obligations:
        credited = clean_delivery and journey_case.credits(
            view,
            journey_case.Evidence(obligation.id, simulated=obligation.simulated, claim="delivered"),
        )
        credits_list.append(
            ObligationCredit(
                obligation=obligation.id,
                credited=credited,
                unverified="simulated" if (not credited and obligation.simulated) else None,
            )
        )
    return ReplayOutcome(
        outcome=outcome,
        credits=tuple(credits_list),
        simulated=simulated,
        result=result,
    )


def _validate_exchange_obligations(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list) or not value:
        raise Refused("invalid-ledger")
    entries: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping) or item.keys() != _EXCHANGE_OBLIGATION_FIELDS:
            raise Refused("invalid-ledger")
        obligation, credited, unverified = item["obligation"], item["credited"], item["unverified"]
        if not _valid_token(obligation) or obligation in seen:
            raise Refused("invalid-ledger")
        if type(credited) is not bool or unverified not in (None, "simulated") or (credited and unverified):
            raise Refused("invalid-ledger")
        seen.add(obligation)
        entries.append({"obligation": obligation, "credited": credited, "unverified": unverified})
    return entries


def _validate_exchange_ledger_record(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        raise Refused("invalid-ledger")
    record = dict(raw)
    if type(record.get("version")) is not int or record["version"] != EXCHANGE_VERSION:
        raise Refused("invalid-ledger")
    event = record.get("event")
    if event == "started":
        expected = _EXCHANGE_STARTED_FIELDS
    elif event == "finished":
        expected = _EXCHANGE_FINISHED_FIELDS
    else:
        raise Refused("invalid-ledger")
    if record.keys() != expected:
        raise Refused("invalid-ledger")

    project = record["project"]
    if not isinstance(project, str) or project == journey_verify.CONTROL_PROJECT:
        raise Refused("invalid-ledger")
    try:
        project_id(project)
    except ProjectIdentityError:
        raise Refused("invalid-ledger") from None
    event_id = record["event_id"]
    if not isinstance(event_id, str) or _GROUPED_SHA256.fullmatch(event_id) is None:
        raise Refused("invalid-ledger")
    if not _valid_token(record["assignment_id"]):
        raise Refused("invalid-ledger")
    attempt = record["attempt"]
    if type(attempt) is not int or attempt < 1:
        raise Refused("invalid-ledger")
    protocol = record["protocol"]
    if (
        not isinstance(protocol, str)
        or not protocol
        or any(ch.isspace() for ch in protocol)
        or not protocol.isprintable()
    ):
        raise Refused("invalid-ledger")
    for revision in (record["base"], record["head"]):
        if not isinstance(revision, str) or _GROUPED_SHA1.fullmatch(revision) is None:
            raise Refused("invalid-ledger")
    if event == "started":
        return record

    if (
        record["category"] != EXCHANGE_CATEGORY
        or record["scope"] != EXCHANGE_SCOPE
        or record["mode"] != EXCHANGE_MODE
        or record["rehearsal"] is not True
    ):
        raise Refused("invalid-ledger")
    verifier, builder = record["verifier"], record["builder"]
    if (
        not journey_verify._is_nonempty_stripped_str(verifier)
        or not journey_verify._is_nonempty_stripped_str(builder)
        or verifier.casefold() == builder.casefold()
    ):
        raise Refused("invalid-ledger")
    packet_sha256 = record["packet_sha256"]
    if not isinstance(packet_sha256, str) or _GROUPED_SHA256.fullmatch(packet_sha256) is None:
        raise Refused("invalid-ledger")
    completed, complete = record["completed"], record["complete"]
    if type(completed) is not bool or type(complete) is not bool or (completed and not complete):
        raise Refused("invalid-ledger")
    if not journey_verify._is_nonempty_stripped_str(record["verdict"]):
        raise Refused("invalid-ledger")
    attribution = record["attribution"]
    if attribution is not None and not journey_verify._is_nonempty_stripped_str(attribution):
        raise Refused("invalid-ledger")
    for list_field in ("unavailable", "incomplete_reasons", "simulated"):
        items = record[list_field]
        if not isinstance(items, list) or not all(journey_verify._is_nonempty_stripped_str(i) for i in items):
            raise Refused("invalid-ledger")
        record[list_field] = list(items)
    receipts_verified = record["receipts_verified"]
    if type(receipts_verified) is not int or receipts_verified < 0:
        raise Refused("invalid-ledger")
    record["obligations"] = _validate_exchange_obligations(record["obligations"])
    return record


LedgerKey = tuple[str, str]


@dataclass(frozen=True)
class ExchangeLedgerState:
    project: str | None
    finished: Mapping[LedgerKey, Mapping[str, object]]
    completed: Mapping[str, Mapping[str, object]]
    incomplete_attempts: Mapping[LedgerKey, tuple[int, ...]]
    next_attempts: Mapping[LedgerKey, int]
    records: int = 0
    bases: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.project is not None:
            project_id(self.project)
        finished = {key: _freeze_mapping(row) for key, row in self.finished.items()}
        completed = {eid: _freeze_mapping(row) for eid, row in self.completed.items()}
        incomplete = {key: tuple(attempts) for key, attempts in self.incomplete_attempts.items()}
        object.__setattr__(self, "finished", MappingProxyType(finished))
        object.__setattr__(self, "completed", MappingProxyType(completed))
        object.__setattr__(self, "incomplete_attempts", MappingProxyType(incomplete))
        object.__setattr__(self, "next_attempts", MappingProxyType(dict(self.next_attempts)))
        object.__setattr__(self, "bases", MappingProxyType(dict(self.bases)))


def _exchange_ledger_target(path: Path | str) -> Path:
    target = journey_verify._validate_ledger_path(path)
    given = journey_verify._coerce_path(path).expanduser().absolute()
    if any(ancestor.is_symlink() for ancestor in given.parents):
        raise Refused("unsafe-output-dir")
    return target


def append_exchange_ledger(path: Path | str, record: Mapping[str, object]) -> None:
    target = _exchange_ledger_target(path)
    line = journey_verify._canonical(_validate_exchange_ledger_record(record))
    report.check_output(line)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags, 0o600)
        try:
            handle = os.fdopen(fd, "ab")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write((line + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR):
            raise Refused("unsafe-output-dir") from None
        raise


def _exchange_ledger_records(path: Path | str) -> Iterable[dict[str, object]]:
    target = _exchange_ledger_target(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        handle = open(target, "rb", opener=lambda name, flags: os.open(name, flags | nofollow))
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR):
            raise Refused("unsafe-output-dir") from None
        raise
    with handle:
        for raw in handle:
            try:
                line = raw.decode("utf-8").removesuffix("\n")
                parsed = json.loads(
                    line,
                    object_pairs_hook=report._unique_fields,
                    parse_constant=report._finite,
                    parse_float=report._finite,
                )
            except (Refused, ValueError, RecursionError):
                raise Refused("invalid-ledger") from None
            record = _validate_exchange_ledger_record(parsed)
            report.check_output(line)
            if not raw.endswith(b"\n"):
                raise Refused("invalid-ledger")
            yield record


def load_exchange_ledger(path: Path | str, *, project: str | None = None) -> ExchangeLedgerState:
    if project is not None:
        try:
            project_id(project)
        except ProjectIdentityError:
            raise Refused("project-mismatch") from None
        if project == journey_verify.CONTROL_PROJECT:
            raise Refused("project-mismatch")

    finished: dict[LedgerKey, dict[str, object]] = {}
    completed: dict[str, dict[str, object]] = {}
    incomplete: dict[LedgerKey, list[int]] = {}
    next_attempts: dict[LedgerKey, int] = {}
    started: dict[LedgerKey, dict[str, object]] = {}
    bases: dict[str, str] = {}
    count = 0
    for count, record in enumerate(_exchange_ledger_records(path), start=1):
        if project is None:
            project = str(record["project"])
        elif project != record["project"]:
            raise Refused("project-mismatch")

        eid = str(record["event_id"])
        key = (eid, str(record["assignment_id"]))
        attempt = int(record["attempt"])
        if record["event"] == "started":
            if eid in completed or attempt != next_attempts.get(key, 1):
                raise Refused("invalid-ledger")
            if bases.setdefault(eid, str(record["base"])) != record["base"]:
                raise Refused("invalid-ledger")
            if key in started:
                incomplete.setdefault(key, []).append(int(started[key]["attempt"]))
            started[key] = record
            next_attempts[key] = attempt + 1
            continue

        start = started.pop(key, None)
        if start is None or any(start[k] != record[k] for k in ("attempt", "protocol", "base", "head")):
            raise Refused("invalid-ledger")
        finished[key] = record
        if record["completed"]:
            if eid in completed:
                raise Refused("invalid-ledger")
            completed[eid] = record
        else:
            incomplete.setdefault(key, []).append(attempt)

    for key, start in started.items():
        incomplete.setdefault(key, []).append(int(start["attempt"]))
    return ExchangeLedgerState(
        project=project if count else None,
        finished=finished,
        completed=completed,
        incomplete_attempts={key: tuple(attempts) for key, attempts in incomplete.items()},
        next_attempts=next_attempts,
        records=count,
        bases=bases,
    )


def _exchange_finished_row(started: dict, bound: BoundSubmission, replay: ReplayOutcome) -> dict:
    assignment = bound.verified.assignment
    outcome = replay.outcome
    return {
        **started,
        "event": "finished",
        "category": EXCHANGE_CATEGORY,
        "scope": EXCHANGE_SCOPE,
        "mode": EXCHANGE_MODE,
        "rehearsal": True,
        "verifier": bound.verifier,
        "builder": assignment["builder"],
        "packet_sha256": assignment["packet_sha256"],
        "completed": outcome.completed,
        "complete": outcome.complete,
        "verdict": outcome.verdict,
        "attribution": outcome.attribution,
        "unavailable": list(outcome.unavailable),
        "incomplete_reasons": list(outcome.incomplete_reasons),
        "simulated": list(replay.simulated),
        "receipts_verified": outcome.artifacts_verified,
        "obligations": [asdict(credit) for credit in replay.credits],
    }


def import_submission(
    batch: journey_verify.Batch,
    *,
    checkout: Path | str,
    out_dir: Path | str,
    envelope: Mapping[str, object],
    rehearsal: bool,
    expected_assignment_id: str | None = None,
    verify_skill: Path | str | None = None,
    protocol_version: str = journey_verify.PROTOCOL_VERSION,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], int] = lambda: int(time.time()),
) -> dict:
    if rehearsal is not True:
        raise Refused("rehearsal-required")
    if batch.project == journey_verify.CONTROL_PROJECT:
        raise Refused("synthetic-control")
    out = _validate_exchange_out_dir(out_dir, checkout=checkout)
    with _locked_output(out):
        bound = bind_submission(
            batch, checkout=checkout, out_dir=out, envelope=envelope, rehearsal=rehearsal,
            expected_assignment_id=expected_assignment_id, verify_skill=verify_skill,
            protocol_version=protocol_version,
        )
        submission = bound_to_record(bound)
        path = out / EXCHANGE_LEDGER_KEY
        ledger = load_exchange_ledger(path, project=bound.project)
        event_id = str(submission["event_id"])
        key = (event_id, bound.assignment_id)
        if ledger.bases.get(event_id) not in (None, submission["base"]):
            raise Refused("base-mismatch")

        previous = ledger.finished.get(key)
        if previous is not None:
            status = "already-imported"
            finished = {
                **previous,
                "unavailable": list(previous["unavailable"]),
                "incomplete_reasons": list(previous["incomplete_reasons"]),
                "simulated": list(previous["simulated"]),
                "obligations": [dict(item) for item in previous["obligations"]],
            }
        else:
            if event_id in ledger.completed:
                raise Refused("event-completed")
            started = {
                "version": EXCHANGE_VERSION,
                "event": "started",
                "project": bound.project,
                "event_id": event_id,
                "assignment_id": bound.assignment_id,
                "attempt": ledger.next_attempts.get(key, 1),
                "protocol": submission["protocol"],
                "base": submission["base"],
                "head": submission["head"],
            }
            append_exchange_ledger(path, started)
            replay = replay_submission(bound, out_dir=out, clock=clock, now=now)
            finished = _exchange_finished_row(started, bound, replay)
            append_exchange_ledger(path, finished)
            status = "imported"
        result = {"status": status, "submission": submission, "finished": finished}
        report.check_output(journey_verify._canonical(result))
        return result


def _status_row(
    entry: journey_verify.Entry,
    row: dict[str, object],
    assignment: Mapping[str, object] | None,
    finished: Mapping[str, object] | None,
    incomplete_attempts: tuple[int, ...],
) -> None:
    row.update(
        category=EXCHANGE_CATEGORY, scope=EXCHANGE_SCOPE,
        assignment_id=None, verifier=None, builder=None, packet_sha256=None,
        attempt=None, prior_incomplete_attempts=[], completed=None, complete=None,
        verdict=None, attribution=None, unavailable=[], incomplete_reasons=[],
        simulated=[], receipts_verified=None, obligations=[],
    )
    if entry.status != "eligible" or assignment is None:
        return
    row.update(
        assignment_id=assignment["assignment_id"],
        verifier=assignment["verifier"],
        builder=assignment["builder"],
        packet_sha256=assignment["packet_sha256"],
    )
    if finished is None:
        row.update(
            status="pending", completed=False, complete=False, receipts_verified=0,
            prior_incomplete_attempts=list(incomplete_attempts),
        )
        return
    if any(
        finished[k] != assignment[k]
        for k in ("verifier", "builder", "packet_sha256", "protocol", "base", "head")
    ):
        raise Refused("invalid-ledger")
    attempt = int(finished["attempt"])
    row.update(
        status="returned",
        attempt=attempt,
        prior_incomplete_attempts=[a for a in incomplete_attempts if a < attempt],
        completed=finished["completed"],
        complete=finished["complete"],
        verdict=finished["verdict"],
        attribution=finished["attribution"],
        unavailable=list(finished["unavailable"]),
        incomplete_reasons=list(finished["incomplete_reasons"]),
        simulated=list(finished["simulated"]),
        receipts_verified=finished["receipts_verified"],
        obligations=[dict(item) for item in finished["obligations"]],
    )


def exchange_status(
    batch: journey_verify.Batch,
    *,
    checkout: Path | str,
    out_dir: Path | str,
    rehearsal: bool,
    verify_skill: Path | str | None = None,
    protocol_version: str = journey_verify.PROTOCOL_VERSION,
) -> dict:
    if rehearsal is not True:
        raise Refused("rehearsal-required")
    if batch.project == journey_verify.CONTROL_PROJECT:
        raise Refused("synthetic-control")
    out = _validate_exchange_out_dir(out_dir, checkout=checkout)
    with _locked_output(out):
        store = journey_verify.FileStore(out)
        sealed = _load_sealed_assignments(store)
        selection = journey_verify.select(batch, protocol_version=protocol_version)
        _verify_sealed_header(sealed, batch, selection)

        assignments_by_event: dict[str, dict[str, object]] = {}
        verifiers: set[str] = set()
        for row in sealed["assignments"]:
            verified = verify_assignment(
                batch, checkout=checkout, out_dir=out, assignment_id=str(row["assignment_id"]),
                rehearsal=rehearsal, verify_skill=verify_skill, protocol_version=protocol_version,
            )
            eid = str(verified.assignment["event_id"])
            if eid in assignments_by_event:
                raise Refused("changed-inputs")
            assignments_by_event[eid] = verified.assignment
            verifiers.add(str(verified.assignment["verifier"]))
        if len(verifiers) > 1:
            raise Refused("invalid-assignments")

        ledger = load_exchange_ledger(out / EXCHANGE_LEDGER_KEY, project=batch.project)
        base_record = journey_verify.selection_to_record(selection)
        returned = 0
        completed = 0
        for entry, row in zip(selection.entries, base_record["entries"], strict=True):
            if entry.status != "eligible":
                _status_row(entry, row, None, None, ())
                continue
            eid = str(entry.event_id)
            assignment = assignments_by_event.get(eid)
            if assignment is None:
                raise Refused("changed-inputs")
            if ledger.bases.get(eid) not in (None, assignment["base"]):
                raise Refused("base-mismatch")
            key = (eid, str(assignment["assignment_id"]))
            finished = ledger.finished.get(key)
            _status_row(entry, row, assignment, finished, ledger.incomplete_attempts.get(key, ()))
            if finished is not None:
                returned += 1
                completed += finished["completed"] is True

        exported = len(assignments_by_event)
        record = {
            "version": EXCHANGE_VERSION,
            "provenance": {
                **base_record["provenance"],
                "category": EXCHANGE_CATEGORY,
                "scope": EXCHANGE_SCOPE,
                "mode": EXCHANGE_MODE,
                "rehearsal": True,
                "verifier": next(iter(verifiers), None),
                "ledger": EXCHANGE_LEDGER_KEY,
                "sealed_record": ASSIGNMENTS_KEY,
            },
            "counts": {
                **base_record["counts"],
                "exported": exported,
                "returned": returned,
                "pending": exported - returned,
                "completed": completed,
                "incomplete": exported - completed,
            },
            "entries": base_record["entries"],
        }
        journey_verify._write_json_atomic(out / EXCHANGE_RESULTS_KEY, record)
        return record


def _read_batch(args: argparse.Namespace) -> journey_verify.Batch:
    try:
        text = args.batch.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise Refused("unreadable") from None
    return journey_verify.load_batch(text, project=args.project, as_of=args.as_of, digest=args.digest)


def _read_envelope(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise Refused("unreadable") from None
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=report._unique_fields,
            parse_constant=report._finite,
            parse_float=report._finite,
        )
    except (Refused, ValueError, RecursionError):
        raise Refused("invalid-envelope") from None
    if not isinstance(parsed, dict):
        raise Refused("invalid-envelope")
    return parsed


def _add_common_exchange_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--batch", type=Path, required=True, help="frozen v1 journey batch JSON")
    subparser.add_argument("--checkout", type=Path, required=True, help="trusted local git checkout")
    subparser.add_argument("--out", metavar="DIR", required=True, help="private output directory")
    subparser.add_argument("--rehearsal", action="store_true", help="acknowledge offline rehearsal mode")
    subparser.add_argument("--project", help="expected project ID")
    subparser.add_argument("--as-of", help="inclusive UTC cutoff (defaults to exported_at)")
    subparser.add_argument("--digest", help="expected colon-grouped input digest")
    subparser.add_argument("--verify-skill", type=Path, metavar="PATH", help="verify skill file inside checkout")
    subparser.add_argument(
        "--protocol-version", default=journey_verify.PROTOCOL_VERSION, help="verification protocol version"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline independent journey verification operator exchange CLI.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    export_parser = subparsers.add_parser(
        "export", help="Export blind journey verification tasks and sealed operator assignments."
    )
    _add_common_exchange_args(export_parser)
    export_parser.add_argument("--verifier", metavar="ID", required=True, help="assigned independent verifier ID")
    export_parser.add_argument("--permitted", action="append", default=[], metavar="DEP", help="permitted dependency")
    export_parser.add_argument("--simulated", action="append", default=[], metavar="DEP", help="simulated dependency")

    import_parser = subparsers.add_parser(
        "import", help="Bind a verifier submission and record its offline replay once."
    )
    _add_common_exchange_args(import_parser)
    import_parser.add_argument(
        "--return", dest="return_file", type=Path, required=True, help="returned verifier submission JSON"
    )
    import_parser.add_argument("--assignment", metavar="ID", help="expected assignment ID")

    status_parser = subparsers.add_parser(
        "status", help="Summarize exported and returned assignments and write results.json."
    )
    _add_common_exchange_args(status_parser)

    args = parser.parse_args(argv)
    try:
        if not args.rehearsal:
            raise Refused("rehearsal-required")
        if args.command == "export":
            record = export_assignments(
                _read_batch(args),
                checkout=args.checkout,
                out_dir=args.out,
                verifier=args.verifier,
                rehearsal=args.rehearsal,
                permitted=args.permitted,
                simulated=args.simulated,
                verify_skill=args.verify_skill,
                protocol_version=args.protocol_version,
            )
        elif args.command == "import":
            record = import_submission(
                _read_batch(args),
                checkout=args.checkout,
                out_dir=args.out,
                envelope=_read_envelope(args.return_file),
                rehearsal=args.rehearsal,
                expected_assignment_id=args.assignment,
                verify_skill=args.verify_skill,
                protocol_version=args.protocol_version,
            )
        else:
            record = exchange_status(
                _read_batch(args),
                checkout=args.checkout,
                out_dir=args.out,
                rehearsal=args.rehearsal,
                verify_skill=args.verify_skill,
                protocol_version=args.protocol_version,
            )
        out = json.dumps(record, sort_keys=True, indent=2, allow_nan=False)
        report.check_output(out)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
