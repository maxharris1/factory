from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import random
import re
import secrets
import stat
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib import journey_assessment, journey_case, journey_challenge, journey_run
from lib.brief import journey_verifier
from lib.qa_trial_readiness import _GROUPED_SHA1, _GROUPED_SHA256, _UNGROUPED_HEX
from scripts import journey_verify
from scripts import parent_verification_report as report
from scripts.parent_verification_report import Refused

EXCHANGE_VERSION = 1
ASSIGNMENTS_KEY = "sealed/assignments.json"
TARGET_LABELS: tuple[str, str] = ("target-a", "target-b")
_RAW_SHA1 = re.compile(r"[0-9a-f]{40}")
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


def _blind_plan(
    plan: journey_challenge.Plan, rng: random.Random
) -> tuple[journey_challenge.Plan, dict[str, dict[str, str]]]:
    shuffled = list(plan.challenge.arms)
    rng.shuffle(shuffled)
    arm_map: dict[str, dict[str, str]] = {}
    blinded_arms: list[journey_challenge.Arm] = []
    opaque_refs: list[str] = []
    for index, arm in enumerate(shuffled, start=1):
        ref = f"arm-{index}"
        opaque_refs.append(ref)
        arm_map[ref] = {"id": arm.id, "role": arm.role}
        blinded_arms.append(replace(arm, id=ref))
    pins = plan.challenge.pins
    if any(re.search(rf"(?<!\w){re.escape(arm.id)}(?!\w)", pins.order, re.IGNORECASE) for arm in plan.challenge.arms):
        pins = replace(pins, order=f"{', then '.join(opaque_refs)}, resetting between arms")
    blinded_challenge = replace(plan.challenge, pins=pins, arms=tuple(blinded_arms))
    return replace(plan, challenge=blinded_challenge), arm_map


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
        "- Return envelope fields: `assignment_id`, `target`, `arm`, `attempt`, `report`, `artifacts`.",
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

    store = journey_verify.FileStore(out_dir)
    out = store.root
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
    lock_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("output-busy") from None
        if store._resolve(ASSIGNMENTS_KEY).exists():
            raise Refused("assignments-exist")
        for key, data in staged_tasks:
            store.put(key, data)
        store.put(ASSIGNMENTS_KEY, sealed_text.encode("utf-8"))
    finally:
        os.close(lock_fd)
    return summary


def _read_batch(args: argparse.Namespace) -> journey_verify.Batch:
    try:
        text = args.batch.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise Refused("unreadable") from None
    return journey_verify.load_batch(text, project=args.project, as_of=args.as_of, digest=args.digest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline independent journey verification operator exchange CLI.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    export_parser = subparsers.add_parser(
        "export", help="Export blind journey verification tasks and sealed operator assignments."
    )
    export_parser.add_argument("--batch", type=Path, required=True, help="frozen v1 journey batch JSON")
    export_parser.add_argument("--checkout", type=Path, required=True, help="trusted local git checkout")
    export_parser.add_argument("--out", metavar="DIR", required=True, help="private output directory")
    export_parser.add_argument("--verifier", metavar="ID", required=True, help="assigned independent verifier ID")
    export_parser.add_argument("--rehearsal", action="store_true", help="acknowledge offline rehearsal mode")
    export_parser.add_argument("--project", help="expected project ID")
    export_parser.add_argument("--as-of", help="inclusive UTC cutoff (defaults to exported_at)")
    export_parser.add_argument("--digest", help="expected colon-grouped input digest")
    export_parser.add_argument("--permitted", action="append", default=[], metavar="DEP", help="permitted dependency")
    export_parser.add_argument("--simulated", action="append", default=[], metavar="DEP", help="simulated dependency")
    export_parser.add_argument("--verify-skill", type=Path, metavar="PATH", help="verify skill file inside checkout")
    export_parser.add_argument(
        "--protocol-version", default=journey_verify.PROTOCOL_VERSION, help="verification protocol version"
    )
    args = parser.parse_args(argv)
    try:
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
        out = json.dumps(record, sort_keys=True, indent=2, allow_nan=False)
        report.check_output(out)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
