"""orch check-config, check-ticket, install-skills and doctor handlers."""

from __future__ import annotations

import argparse
import json
import re
import secrets
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from lib import config_home, doctor_live, proof, skill_probe
from lib.evidence.criteria import numbered
from lib.evidence.scenarios import from_plan
from lib.factory_md import (
    CONTEXT_LIMIT,
    EXAMPLE_PATHS,
    FactoryContext,
    ci_base_findings,
    load_factory_md,
    parse_factory_context,
)
from lib.feeder.template import (
    BODY_LIMIT,
    IntakeIssue,
    _brief,
    _go,
    _has_design_heading,
    parse_brief_design_refs,
    parse_intake,
)
from lib.feeder_gates import unfenced_lines
from lib.harnesses import all_drivers
from lib.journeys import FeatureMap, QaPlan, qa_plan, read_feature_map
from lib.load import Finding
from lib.machines_yml import load_machines_yml
from lib.orch_yml import (
    Project,
    bot_approver_findings,
    hold_approver_findings,
    linear_approver_findings,
    load_orch_yml,
    project_device_findings,
    qa_storage_findings,
    refused_harness_findings,
)
from lib.pstack_models import rules_text
from lib.pstack_pin import Mode, doctor, install_skills, remove_claude_extras, unstable_checkout
from lib.redact import redact
from lib.role_router import load_routing_yml
from lib.ticket_check import (
    BriefComparison,
    TicketFinding,
    TicketPreview,
    compare_brief_handoff,
    preview_ticket,
)
from lib.ticket_check_git import (
    GitCheckoutError,
    git_read_blob,
    git_tree_blobs,
    load_git_feature_map,
    resolve_local_checkout,
    resolve_trusted_revision,
)
from lib.commands.common import ROOT, _Parser, _machines_config


def _check_config(argv: list[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    orch_path = config_home.orch_yml(args.orch, root=ROOT)
    if args.factory:
        factory_paths = args.factory
    else:
        factory_paths = [(None, ROOT / relative) for relative in EXAMPLE_PATHS]

    orch_config, orch_findings = load_orch_yml(
        orch_path,
        allow_placeholders=args.allow_placeholders,
        allow_template=args.allow_placeholders,
    )
    if orch_config is not None:
        orch_findings = (
            orch_findings
            + linear_approver_findings(orch_config)
            + bot_approver_findings(orch_config)
        )
    failed = _report(orch_path, orch_findings)
    machines_path = args.machines
    if machines_path is None and args.orch is None:
        machines_path = config_home.machines_yml(root=ROOT)
    machines_config = None
    if machines_path is not None:
        machines_config, machines_findings = load_machines_yml(
            machines_path, allow_template=args.allow_placeholders)
        failed = _report(machines_path, machines_findings) or failed
    if orch_config is not None and machines_config is not None:
        failed = _report(orch_path, project_device_findings(orch_config, machines_config)) or failed
    routing_path = args.routing
    if routing_path is None and (ROOT / "config" / "routing.yml").is_file():
        routing_path = ROOT / "config" / "routing.yml"
    if routing_path is not None:
        _routing_cfg, routing_findings = load_routing_yml(routing_path)
        failed = _report(routing_path, routing_findings) or failed
    for repo, path in factory_paths:
        factory, findings = load_factory_md(path)
        if factory is not None:
            findings = findings + ci_base_findings(factory)
        if orch_config is not None and factory is not None:
            findings = (
                findings
                + hold_approver_findings(orch_config, factory.hold)
                + qa_storage_findings(
                    orch_config, repo, factory.qa, allow_placeholders=args.allow_placeholders
                )
                + refused_harness_findings(orch_config, factory)
            )
        failed = _report(path, findings) or failed
    from lib.config_overlay import describe, digest, uncommitted_edits

    for path in (orch_path, machines_path):
        if path is None:
            continue
        warning = uncommitted_edits(path)
        if warning is not None:
            _report(path, [warning])
        line = describe(path)
        if line is not None:
            print(line)
        effective = digest(path) if args.digest else None
        if effective is not None:
            print(f"effective {path.name} sha256={effective}")
    if failed:
        return 1
    print("ok")
    return 0


def _report(path: Path, findings: list[Finding]) -> bool:
    failed = False
    for finding in findings:
        print(finding.format(str(path)), file=sys.stderr)
        if finding.severity == "error":
            failed = True
    return failed


def _parser() -> _Parser:
    parser = _Parser(prog="orch check-config", add_help=True)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--factory", type=_factory_arg, action="append")
    parser.add_argument("--routing", type=Path)
    parser.add_argument("--allow-placeholders", action="store_true")
    parser.add_argument("--digest", action="store_true")
    return parser


_FACTORY_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_TICKET_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+$")
_GIT_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$")


class _TicketCheckError(Exception):
    pass


def _check_ticket(argv: list[str]) -> int:
    parser = _ticket_check_parser()
    try:
        args = parser.parse_args(argv)
    except ValueError:
        return 2

    repo = args.repo.strip()
    if not _valid_ticket_repo(repo):
        return _ticket_check_error(f"repo {args.repo!r} must be owner/name")
    draft_arg = args.draft.strip()
    if not draft_arg:
        return _ticket_check_error("--draft must not be empty")
    if args.factory is not None and args.checkout is not None:
        return _ticket_check_error("--factory cannot be combined with --checkout")

    try:
        body = _read_draft_body(draft_arg)
        existing_brief = (
            _read_existing_brief(args.existing_brief) if args.existing_brief is not None else None
        )
        settings = _load_ticket_project_settings(
            repo=repo,
            orch_arg=args.orch,
            factory_arg=args.factory,
            checkout_arg=args.checkout,
            features_dir_arg=args.features_dir,
        )
    except (_TicketCheckError, GitCheckoutError) as exc:
        return _ticket_check_error(str(exc))

    factory = settings.context.config
    preview = preview_ticket(
        body,
        repo=settings.repo,
        title=args.title,
        labels=args.labels,
        factory=factory,
        feature_map=settings.feature_map,
    )
    if (
        preview.journeys
        and settings.feature_map is None
        and factory.qa is not None
        and factory.qa.verify is not None
    ):
        reason = settings.missing_verify_reason or (
            f"Features requires a feature map for qa.verify '{factory.qa.verify}'; "
            "pass --features-dir or --checkout"
        )
        return _ticket_check_error(reason)

    comparison = compare_brief_handoff(existing_brief, body) if existing_brief is not None else None
    if comparison is not None:
        warnings = [
            TicketFinding(
                severity="warning",
                code="brief-pass-test-drift",
                field="Acceptance criteria",
                message=(
                    f"{change.criterion} ({change.scenario_id}) keeps its QA tag, so the existing "
                    "brief keeps its frozen pass test instead of the amended draft expectation"
                ),
                value=change.criterion,
            )
            for change in comparison.pass_test_changes
        ]
        warnings.extend(
            TicketFinding("warning", f"brief-{edit.kind}", "Acceptance criteria", edit.criterion, edit.criterion)
            for edit in comparison.tag_changes
        )
        warnings.extend(
            TicketFinding("warning", f"brief-comparison-{comparison.status}", "Acceptance criteria", problem)
            for problem in comparison.problems
        )
        preview = replace(
            preview,
            criteria=tuple(replace(item, text="[omitted]") for item in preview.criteria),
            warnings=(*preview.warnings, *warnings),
        )

    handoffs = (
        _handoff_preview(body, preview, settings, title=args.title, labels=tuple(args.labels), comparison=comparison)
        if args.handoffs
        else None
    )
    keep = (settings.base_sha,) if settings.base_sha else ()
    scrub_output = args.handoffs or comparison is not None
    if args.as_json:
        payload = preview.to_dict()
        if args.handoffs:
            payload["handoffs"] = handoffs
        if comparison is not None:
            payload["brief_comparison"] = comparison.to_dict()
        if scrub_output:
            payload = _scrub_values(payload, keep)
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        text = _format_ticket_preview(preview)
        if args.handoffs:
            text += "\n" + _format_handoffs(handoffs)
        if comparison is not None:
            text += "\n" + _format_brief_comparison(comparison)
        if scrub_output:
            text = _scrub(text, keep)
        print(text)
    return 0 if preview.ok else 1


def _ticket_check_parser() -> _Parser:
    parser = _Parser(prog="orch check-ticket", add_help=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--draft", required=True)
    parser.add_argument("--title", default=None)
    parser.add_argument("--label", action="append", default=[], dest="labels")
    parser.add_argument("--orch", type=Path, default=None)
    parser.add_argument("--factory", type=Path, default=None)
    parser.add_argument("--checkout", type=Path, default=None)
    parser.add_argument("--features-dir", type=Path, default=None)
    parser.add_argument("--existing-brief", default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--handoffs", action="store_true")
    return parser


def _ticket_check_error(message: str) -> int:
    detail = " ".join(message.split()) or "unknown error"
    print(f"orch check-ticket: {detail}", file=sys.stderr)
    return 2


def _valid_ticket_repo(repo: str) -> bool:
    if not _TICKET_REPO.fullmatch(repo):
        return False
    owner, _, name = repo.partition("/")
    return owner not in (".", "..") and name not in (".", "..")


def _valid_git_ref(ref: str) -> bool:
    return (
        bool(_GIT_REF.fullmatch(ref))
        and ".." not in ref
        and "@{" not in ref
        and "//" not in ref
        and not ref.endswith("/")
    )


def _read_draft_body(draft_arg: str) -> str:
    try:
        if draft_arg != "-":
            path = Path(draft_arg)
            if not path.is_file():
                raise _TicketCheckError(f"draft file not found: {path}")
            return path.read_bytes().decode("utf-8")
        stream = sys.stdin
        if stream is None:
            raise _TicketCheckError("stdin is not available")
        raw_buffer = getattr(stream, "buffer", None)
        if raw_buffer is not None:
            return raw_buffer.read().decode("utf-8")
        body = stream.read()
        if isinstance(body, (bytes, bytearray)):
            return body.decode("utf-8")
        body.encode("utf-8")
        return body
    except _TicketCheckError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise _TicketCheckError(f"cannot read draft: {exc or type(exc).__name__}") from exc


def _read_existing_brief(arg: str) -> str:
    if not arg.strip() or arg.strip() == "-":
        raise _TicketCheckError("existing brief requires a file path")
    path = Path(arg)
    try:
        if not path.is_file():
            raise _TicketCheckError(f"existing brief file not found: {path}")
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise _TicketCheckError(f"cannot read existing brief {path}: {exc or type(exc).__name__}") from exc


@dataclass(frozen=True)
class _TicketSettings:
    repo: str
    context: FactoryContext
    feature_map: FeatureMap | None
    missing_verify_reason: str | None = None
    base_sha: str | None = None
    has_path: Callable[[str], bool] | None = None


def _load_ticket_project_settings(
    *,
    repo: str,
    orch_arg: Path | None,
    factory_arg: Path | None,
    checkout_arg: Path | None,
    features_dir_arg: Path | None,
) -> _TicketSettings:
    orch_path = config_home.orch_yml(orch_arg, root=ROOT)
    project: Project | None = None
    if orch_arg is not None or factory_arg is None:
        project = _find_orch_project(orch_path, repo, required=True)
    elif orch_path.is_file():
        project = _find_orch_project(orch_path, repo, required=False)

    canonical_repo = project.repo if project is not None else repo

    if factory_arg is not None:
        context = _load_factory_file(factory_arg)
        factory = context.config
        if project is not None and project.factory_ref is not None and factory.base_branch != project.factory_ref:
            raise _TicketCheckError(
                f"{canonical_repo} factory.md base_branch is {factory.base_branch}, "
                f"not configured factory_ref {project.factory_ref}"
            )
        verify = factory.qa.verify if factory.qa is not None and factory.qa.verify is not None else ""
        feature_map = (
            _load_features_dir(features_dir_arg, verify) if features_dir_arg is not None else None
        )
        return _TicketSettings(canonical_repo, context, feature_map)

    if project is None:
        raise _TicketCheckError(f"{canonical_repo} is not in {orch_path}")
    if project.factory_ref is None:
        raise _TicketCheckError(f"{canonical_repo} has no projects[].factory_ref in {orch_path}")
    if not _valid_git_ref(project.factory_ref):
        raise _TicketCheckError(f"{canonical_repo} has invalid factory_ref {project.factory_ref!r}")

    checkout = resolve_local_checkout(canonical_repo, checkout_arg, fallback_root=ROOT)
    revision = resolve_trusted_revision(checkout, project.factory_ref)
    blobs = git_tree_blobs(checkout, revision)
    factory_blob = blobs.get("factory.md")
    if factory_blob is None:
        raise _TicketCheckError(
            f"{canonical_repo} has no factory.md at trusted ref {project.factory_ref} ({revision[:12]})"
        )
    factory_text = git_read_blob(checkout, factory_blob, label="factory.md")
    context = _parse_factory_text(factory_text, source=f"{canonical_repo}@{project.factory_ref}:factory.md")
    factory = context.config
    if factory.base_branch != project.factory_ref:
        raise _TicketCheckError(
            f"{canonical_repo} factory.md base_branch is {factory.base_branch}, "
            f"not configured factory_ref {project.factory_ref}"
        )

    def _in_tree(path: str) -> bool:
        prefix = path.rstrip("/") + "/"
        return path in blobs or any(name.startswith(prefix) for name in blobs)

    trusted = _TicketSettings(canonical_repo, context, None, base_sha=revision, has_path=_in_tree)
    if features_dir_arg is not None:
        verify = factory.qa.verify if factory.qa is not None and factory.qa.verify is not None else ""
        return replace(trusted, feature_map=_load_features_dir(features_dir_arg, verify))

    if factory.qa is None or factory.qa.verify is None:
        return trusted

    verify = factory.qa.verify
    feature_map = load_git_feature_map(checkout, blobs, verify)
    if feature_map is None:
        return replace(
            trusted,
            missing_verify_reason=f"verify skill {verify} not found at {project.factory_ref} ({revision[:12]})",
        )
    return replace(trusted, feature_map=feature_map)


def _find_orch_project(orch_path: Path, repo: str, *, required: bool) -> Project | None:
    config, findings = load_orch_yml(orch_path, allow_placeholders=True)
    errors = [item.message for item in findings if item.severity == "error"]
    if config is None or errors:
        if not required:
            return None
        raise _TicketCheckError(f"{orch_path}: {errors[0] if errors else 'invalid orch.yml'}")
    project = next((item for item in config.projects if item.repo.lower() == repo.lower()), None)
    if project is None and required:
        raise _TicketCheckError(f"{repo} is not in {orch_path}")
    return project


def _load_factory_file(path: Path) -> FactoryContext:
    if not path.is_file():
        raise _TicketCheckError(f"factory.md not found: {path}")
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise _TicketCheckError(f"cannot read {path}: {exc or type(exc).__name__}") from exc
    return _parse_factory_text(text, source=str(path))


def _parse_factory_text(text: str, *, source: str) -> FactoryContext:
    context, findings = parse_factory_context(text, strict=False)
    errors = [item.message for item in findings if item.severity == "error"]
    if context is None or errors:
        raise _TicketCheckError(f"{source}: {errors[0] if errors else 'invalid factory.md'}")
    return context


def _load_features_dir(features_dir: Path, verify: str) -> FeatureMap:
    if not features_dir.is_dir():
        raise _TicketCheckError(f"features directory not found: {features_dir}")
    files: dict[str, Path] = {}
    try:
        for entry in sorted(features_dir.iterdir(), key=lambda item: item.name):
            if entry.is_file():
                files[f"features/{entry.name}"] = entry
    except OSError as exc:
        raise _TicketCheckError(f"cannot read features directory {features_dir}: {exc}") from exc

    def _read(path: str) -> str:
        target = files[path]
        try:
            return target.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            raise _TicketCheckError(f"cannot read feature file {target}: {exc}") from exc

    return read_feature_map(verify, "", [entry.name for entry in files.values()], _read)


def _format_ticket_preview(preview: TicketPreview) -> str:
    def _yes_no(value: bool) -> str:
        return "yes" if value else "no"

    def _join(items: Sequence[str]) -> str:
        return ", ".join(items) if items else "none"

    risk_text = (
        "none"
        if preview.risk is None
        else (f"{preview.risk} (source: {preview.risk_source})" if preview.risk_source else preview.risk)
    )
    plan_first_text = "none" if preview.plan_first is None else _yes_no(preview.plan_first)
    title_length_text = (
        f"none/{preview.title_limit}"
        if preview.title_length is None
        else f"{preview.title_length}/{preview.title_limit}"
    )
    journeys_text = _join([f"new:{item.id}" if item.new else item.id for item in preview.journeys])

    lines = [
        f"status: {'ok' if preview.ok else 'failed'}",
        f"intake_accepted: {_yes_no(preview.intake_accepted)}",
        f"repo: {preview.repo}",
        f"title: {preview.title if preview.title is not None else 'none'}",
        f"risk: {risk_text}",
        f"plan_first: {plan_first_text}",
        f"plan_mode: {preview.plan_mode}",
        f"start_state: {preview.start_state}",
        f"ticket_type: {preview.ticket_type or 'none'}",
        f"effective_type: {preview.effective_type}",
        f"main_fix: {_yes_no(preview.main_fix)}",
        f"target_branch: {preview.target_branch or 'none'}",
        f"depends_on: {preview.depends_on or 'none'}",
        f"paths: {_join(preview.paths)}",
        f"dependencies: {_join([ref.label(preview.repo) for ref in preview.dependencies])}",
        f"conflicts: {_join([ref.label(preview.repo) for ref in preview.conflicts])}",
        f"journeys: {journeys_text}",
        f"design_refs: {_join(preview.design_refs)}",
        f"body_length: {preview.body_length}/{preview.body_limit}",
        f"title_length: {title_length_text}",
        f"clipped: {_yes_no(preview.clipped)}",
    ]

    if preview.criteria:
        lines.append(f"criteria ({len(preview.criteria)}):")
        for criterion in preview.criteria:
            if criterion.owner == "qa":
                owner = f"qa: {', '.join(criterion.journeys)}" if criterion.journeys else "qa"
            else:
                owner = criterion.owner
            prefix = f"{criterion.id} [{owner}]" if criterion.id else f"[{owner}]"
            lines.append(f"  - {prefix}: {criterion.text}")
    else:
        lines.append("criteria (0): none")

    for heading, items in (
        ("assumed_environment", preview.assumed_environment),
        ("out_of_scope", preview.out_of_scope),
    ):
        if items:
            lines.append(f"{heading} ({len(items)}):")
            for item in items:
                lines.append(f"  - {item}")
        else:
            lines.append(f"{heading} (0): none")

    for heading, findings in (("warnings", preview.warnings), ("defects", preview.defects)):
        if findings:
            lines.append(f"{heading} ({len(findings)}):")
            for finding in findings:
                lines.append(f"  - [{finding.code}] ({finding.field}) {finding.message}")
        else:
            lines.append(f"{heading} (0): none")

    return "\n".join(lines)


_DRAFT_KEY = "draft"
_PLACEHOLDER_SHA = "0" * 40
_WEB_URL = re.compile(r"(?i)\bhttps?://[^\s'\"<>`]+")
_URL_TAIL = ".,;:!?)]}"
_OPENER = {")": "(", "]": "[", "}": "{"}


def _scrub_values(value: object, keep: tuple[str, ...]) -> object:
    if isinstance(value, str):
        return _scrub(value, keep)
    if isinstance(value, dict):
        return {key: _scrub_values(item, keep) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_values(item, keep) for item in value]
    return value


def _scrub(text: str, keep: tuple[str, ...] = ()) -> str:
    """Redact credentials, and strip userinfo and query from web URLs, where signatures ride.

    Each `keep` value is trusted (the QA base commit) and passes through as is.
    """
    for index, value in enumerate(keep):
        text = text.replace(value, f"\u27e6keep{index}\u27e7")
    out: list[str] = []
    at = 0
    for match in _WEB_URL.finditer(text):
        url = match.group()
        while url and url[-1] in _URL_TAIL and (
            url[-1] not in _OPENER or url.count(url[-1]) > url.count(_OPENER[url[-1]])
        ):
            url = url[:-1]
        out += [redact(text[at:match.start()]), _bare_url(url)]
        at = match.start() + len(url)
    out.append(redact(text[at:]))
    scrubbed = "".join(out)
    for index, value in enumerate(keep):
        scrubbed = scrubbed.replace(f"\u27e6keep{index}\u27e7", value)
    return scrubbed


def _bare_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return redact(url)
    host = redact(parts.netloc.rpartition("@")[2])
    query = "?[redacted]" if parts.query else ""
    fragment = ""
    if parts.fragment:
        signed = parts.query or "=" in parts.fragment or "?" in parts.fragment
        fragment = "#[redacted]" if signed else f"#{redact(parts.fragment)}"
    return f"{parts.scheme}://{host}{redact(parts.path)}{query}{fragment}"


def _handoff_preview(
    body: str,
    preview: TicketPreview,
    settings: _TicketSettings,
    *,
    title: str | None,
    labels: tuple[str, ...],
    comparison: BriefComparison | None,
) -> dict[str, object] | None:
    """The brief and go the feeder would post, and what the dispatcher and QA read back; None if intake refuses."""
    if not preview.intake_accepted:
        return None
    context = settings.context
    config = context.config
    template = parse_intake(body, labels)
    issue = IntakeIssue(
        repo=settings.repo,
        tracker="github",
        key=_DRAFT_KEY,
        title=title or "(untitled draft)",
        body=body,
        labels=labels,
        created_at=0.0,
        applied_by=None,
    )
    risk = preview.risk or "low"
    base = preview.target_branch or config.base_branch
    verify = config.qa.verify if config.qa is not None else None
    base_sha = settings.base_sha if base == config.base_branch else None
    qa = None
    if template.journeys and verify:
        criteria = ((criterion.id, criterion.text) for criterion in numbered(body))
        qa = qa_plan(verify, base_sha or _PLACEHOLDER_SHA, template.journeys, criteria)
    brief = _brief(
        issue,
        context,
        number=0,
        branch=f"factory/issue-{_DRAFT_KEY}",
        base=base,
        risk=risk,
        state=preview.start_state,
        visible=False,
        template=template,
        qa=qa,
        plan_mode=preview.plan_mode,
        touches=preview.paths,
    )
    go = _go(issue, state=preview.start_state, risk=risk, number=0, visible=False)

    plan = QaPlan.parse(brief)
    live = from_plan(plan) if plan is not None else None
    regression = set(live.regression) if live is not None else set()
    changed = {change.criterion for change in comparison.pass_test_changes} if comparison else None
    lanes = [
        {
            "id": scenario.id,
            "criterion": scenario.criterion,
            "lane": "regression" if scenario.id in regression else "new",
            "pass_test": scenario.passes if changed is None or scenario.criterion in changed else "[omitted]",
        }
        for scenario in (live.scenarios if live is not None else ())
    ]

    refs = parse_brief_design_refs(brief)
    design_refs = [{"ref": ref, "status": _design_ref_status(ref, settings.has_path)} for ref in refs]

    clipped = []
    if len(body.strip()) > BODY_LIMIT:
        clipped.append(f"brief: ticket body cut at {BODY_LIMIT} characters")
    if context.truncated:
        clipped.append(f"brief: factory.md prose cut at {CONTEXT_LIMIT} characters")

    return {
        "base": base,
        "qa_base": None if qa is None else base_sha,
        "feeder_sections": [
            line[4:].strip() for line in unfenced_lines(brief) if line.startswith("### ")
        ],
        "review_owners": proof.to_detail(proof.required(brief, body)),
        "lane_pass_tests": lanes,
        "design_refs": design_refs,
        "design_section_without_ref": not refs and _has_design_heading(body),
        "clipped": clipped,
        "brief": brief if comparison is None else "[omitted]",
        "go": go,
    }


def _design_ref_status(ref: str, has_path: Callable[[str], bool] | None) -> str:
    if ref.startswith("https://"):
        return "url"
    if has_path is None:
        return "unchecked"
    return "found" if has_path(ref) else "missing"


def _format_handoffs(handoffs: dict[str, object] | None) -> str:
    if handoffs is None:
        return "handoffs: none (the feeder refuses this draft at intake, so it posts no brief)"

    def _block(heading: str, items: Sequence[str], empty: str = "none") -> list[str]:
        if not items:
            return [f"{heading} (0): {empty}"]
        return [f"{heading} ({len(items)}):", *(f"  - {item}" for item in items)]

    owners = [
        f"{item['id']} [{item['kind']}: {', '.join(item['journeys'])}]"
        if item["kind"] == "qa" and item["journeys"]
        else f"{item['id']} [{item['kind']}]"
        for item in handoffs["review_owners"]
    ]
    lanes = [
        f"{item['id']} ({item['criterion']}) [{item['lane']}]: {item['pass_test']}"
        for item in handoffs["lane_pass_tests"]
    ]
    refs = [f"{item['ref']}: {item['status']}" for item in handoffs["design_refs"]]
    lines = [
        "handoffs: rendered",
        f"feeder_sections: {', '.join(handoffs['feeder_sections'])}",
        *_block("review_owners", owners),
        f"qa_base: {handoffs['qa_base'] or 'none'}",
        *_block("lane_pass_tests", lanes),
        *_block(
            "design_refs",
            refs,
            "none (the ticket has a Design section but no Design ref line)"
            if handoffs["design_section_without_ref"]
            else "none",
        ),
        *_block("handoff_clipped", handoffs["clipped"]),
        "brief:",
        *(f"  {line}" if line else "" for line in str(handoffs["brief"]).splitlines()),
        "go:",
        *(f"  {line}" if line else "" for line in str(handoffs["go"]).splitlines()),
    ]
    return "\n".join(lines)


def _format_brief_comparison(comparison: BriefComparison) -> str:
    def heading(name: str, items: Sequence[object]) -> str:
        return f"{name} ({len(items)}):" if items else f"{name} (0): none"

    lines = [f"brief_comparison: {comparison.status}"]
    if comparison.parent_labels:
        lines.append(heading("parent_labels", comparison.parent_labels))
        lines.extend(f"  - {child} is parent {parent}" for child, parent in comparison.parent_labels)
    lines.append(heading("tag_changes", comparison.tag_changes))
    for edit in comparison.tag_changes:
        lines.append(
            f"  - {edit.criterion} {edit.kind} frozen=[{', '.join(edit.frozen_journeys)}] "
            f"proposed=[{', '.join(edit.proposed_journeys)}]"
        )
    lines.append(heading("problems", comparison.problems))
    lines.extend(f"  - {problem}" for problem in comparison.problems)
    lines.append(heading("pass_test_changes", comparison.pass_test_changes))
    for change in comparison.pass_test_changes:
        scope = f"{change.lane}: {', '.join(change.journeys)}" if change.journeys else change.lane
        lines.extend(
            [
                f"  - {change.scenario_id} ({change.criterion}) [{scope}] {change.kind}",
                f"    frozen_pass_test: {change.frozen_pass_test}",
                f"    proposed_pass_test: {change.proposed_pass_test}",
            ]
        )
    return "\n".join(lines)


def _factory_arg(value: str) -> tuple[str | None, Path]:
    repo, sep, rest = value.partition("=")
    if sep and _FACTORY_REPO.fullmatch(repo):
        return repo, Path(rest)
    return None, Path(value)


def _install_skills(argv: list[str]) -> int:
    parser = _Parser(prog="orch install-skills", add_help=True)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--cloud", action="store_true")
    parser.add_argument("--allow-unstable-checkout", action="store_true")
    parser.add_argument("--remove-claude-extras", action="store_true")
    args = parser.parse_args(argv)
    try:
        anchor, mode = _anchor("install-skills", args.home, args.project, args.cloud)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.remove_claude_extras:
        if mode != "local":
            print("orch install-skills: --remove-claude-extras is for a local install", file=sys.stderr)
            return 2
        errors = remove_claude_extras(anchor, rules_text(ROOT))
    else:
        unstable = unstable_checkout(ROOT) if mode == "local" and not args.allow_unstable_checkout else None
        if unstable:
            print(f"orch install-skills: {unstable}", file=sys.stderr)
            return 1
        errors = install_skills(ROOT, anchor, mode, rules=rules_text(ROOT) if mode == "local" else None)
    if errors:
        for message in errors:
            print(message, file=sys.stderr)
        return 1
    print("ok")
    return 0


def _doctor(argv: list[str]) -> int:
    parser = _Parser(prog="orch doctor", add_help=True)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--cloud", action="store_true")
    parser.add_argument("--responses", type=Path)
    parser.add_argument("--print-canary", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--harness", action="append", choices=[d.name for d in all_drivers()])
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--work", type=Path)
    args = parser.parse_args(argv)
    if args.print_canary and args.responses is not None:
        print("orch doctor: --print-canary does not take --responses", file=sys.stderr)
        return 2
    live_only = [flag for flag in ("machines", "orch", "harness", "timeout", "work")
                 if getattr(args, flag) is not None]
    if args.live and (args.print_canary or args.responses is not None or args.cloud):
        print("orch doctor: --live does not take --responses, --print-canary or --cloud",
              file=sys.stderr)
        return 2
    if live_only and not args.live:
        print(f"orch doctor: --{live_only[0]} needs --live", file=sys.stderr)
        return 2
    try:
        anchor, mode = _anchor("doctor", args.home, args.project, args.cloud)
        live = _live_canary(args) if args.live else None
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    code, prompt, errors = doctor(
        ROOT,
        anchor,
        mode,
        args.responses,
        print_canary=args.print_canary,
        live=live,
    )
    if prompt and not args.live:
        print(prompt, end="")
    for message in errors:
        print(message, file=sys.stderr)
    if code == 0 and not args.print_canary:
        print("ok")
    return code


def _live_canary(args: argparse.Namespace) -> Callable[[str], list[str]]:
    machines = _machines_config(args.machines, required=True)
    orch_path = config_home.orch_yml(args.orch, root=ROOT)
    config, findings = load_orch_yml(orch_path, allow_placeholders=True)
    errors = [item.message for item in findings if item.severity == "error"]
    if config is None or errors:
        raise ValueError(f"{orch_path}: {errors[0] if errors else 'not loaded'}")
    run_id = f"doctor-{secrets.token_hex(4)}"
    work = args.work if args.work is not None else Path(tempfile.gettempdir()) / "orch-doctor"
    return lambda token: doctor_live.live_canary(
        machines, config.refused_harnesses, token, harnesses=args.harness,
        timeout=args.timeout if args.timeout is not None else skill_probe.DEFAULT_TIMEOUT,
        work=work, run_id=run_id,
    )


def _anchor(
    command: str,
    home: Path | None,
    project: Path | None,
    cloud: bool,
) -> tuple[Path, Mode]:
    if cloud and home is not None:
        raise ValueError(f"orch {command}: --home is the local install; use --project with --cloud")
    if not cloud and project is not None:
        raise ValueError(f"orch {command}: --project is the cloud install; pass --cloud")
    if cloud:
        anchor = project if project is not None else Path.cwd()
        mode: Mode = "cloud"
        return anchor, mode
    anchor = home if home is not None else Path.home()
    mode = "local"
    return anchor, mode
