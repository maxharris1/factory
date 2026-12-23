"""Cloud dev sandbox brief renderer (`plan`, with shared scaffold for `build`/`fix`).

Renders self-contained prompts for zero-credential cloud dev sandboxes:
- Enforces the smart app-boot policy from `lib/artifact_store.py:decide_app_boot`:
  - Backend/non-UI tickets skip app boot so cloud work stays fast and lean.
  - UI `plan` jobs boot the live app (`qa.lane`) to capture clarifying visuals
    UNLESS complete pre-approved visual assets / design references are already
    present without unresolved gaps.
- Provides scoped presigned S3 upload commands (`handoff.md`, `manifest.json`,
  `artifacts.tar.gz`, and optional `changes.bundle`) without exposing any
  GitHub/Linear/S3 secrets or leaking presigned URLs in `repr`.
- Caps the final UTF-8 brief cleanly below `MAX_CLOUD_BRIEF_BYTES` (leaving
  headroom beneath `claude --cloud`'s 131,072-byte `execve` argv ceiling).
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass, field

from lib.artifact_store import AppBootDecision, AppBootInput, decide_app_boot
from lib.factory_md import FactoryConfig, QaLane
from lib.feeder_gates import parse_gate_lines
from lib.qa_storage import UploadLink
from lib.queue import Job

MAX_CLOUD_BRIEF_BYTES = 120_000
_TRUNCATION_MARKER = "\n\n[Ticket body truncated to fit cloud argv brief limit; inspect repository files directly.]\n"


@dataclass(frozen=True)
class CloudUploadTargets:
    """Scoped presigned S3 POST forms for one cloud dev job."""

    handoff: UploadLink
    manifest: UploadLink
    artifacts: UploadLink
    bundle: UploadLink | None = None


@dataclass(frozen=True)
class CloudBrief:
    """Rendered cloud sandbox prompt (redacts presigned URLs from repr)."""

    text: str = field(repr=False)
    boot_decision: AppBootDecision
    truncated: bool = False


def _curl_post_cmd(link: UploadLink, local_path: str) -> str:
    parts = ["curl", "-fsS", "-X", "POST"]
    for key, value in link.fields.items():
        parts.extend(["-F", f"{key}={value}"])
    parts.extend(["-F", f"file=@{local_path}", link.url])
    return " ".join(shlex.quote(part) for part in parts)


def render_upload_instructions(targets: CloudUploadTargets) -> str:
    """Render exact shell upload instructions for the sandbox handoff outputs."""
    lines = [
        "## Output handover (zero-credential S3 upload)",
        "Do NOT attempt to push directly to GitHub, call GitHub/Linear APIs, or read host credentials.",
        "Instead, write your outputs locally and upload them using the scoped presigned links below:",
        "",
        "1. Write your `orch:v1` handoff comment to `./cloud-out/handoff.md` (UTF-8 Markdown).",
        "2. Write `./cloud-out/manifest.json` describing any sanitized visual artifacts you captured:",
        "   ```json",
        '   {"artifact_name": "plan-visual-context", "artifact_type": "plan", "summary": "...", "attachments": [{"file": "screen.png", "alt": "Short descriptive alt text"}]}',
        "   ```",
        "   If you captured no media attachments, omit `attachments` or set it to `[]`.",
        "3. If you captured media files under `./cloud-out/artifacts/`, pack them cleanly as a flat gzip tarball:",
        "   ```bash",
        "   tar -czf ./cloud-out/artifacts.tar.gz -C ./cloud-out/artifacts .",
        "   ```",
        "4. Upload each file with these exact commands:",
        "   ```bash",
        f"   {_curl_post_cmd(targets.handoff, './cloud-out/handoff.md')}",
        f"   {_curl_post_cmd(targets.manifest, './cloud-out/manifest.json')}",
        "   # Only when ./cloud-out/artifacts.tar.gz exists:",
        f"   {_curl_post_cmd(targets.artifacts, './cloud-out/artifacts.tar.gz')}",
    ]
    if targets.bundle is not None:
        lines.extend(
            [
                "   # Required code bundle for build/fix:",
                f"   {_curl_post_cmd(targets.bundle, './cloud-out/changes.bundle')}",
            ]
        )
    lines.extend(
        [
            "   ```",
            "5. NEVER echo, log, or copy any presigned upload URL, secret, Tailscale address, or host path into `handoff.md` or `manifest.json`.",
        ]
    )
    return "\n".join(lines)


def _extract_touches(repo: str, brief_text: str) -> tuple[str, ...]:
    if not brief_text:
        return ()
    return tuple(sorted(parse_gate_lines(brief_text, repo).touches))


def _app_boot_section(
    decision: AppBootDecision,
    lane: QaLane | None,
    *,
    visibility: str,
) -> str:
    if decision.requirement == "skip":
        if decision.reason == "preapproved-assets-present":
            return "\n".join(
                [
                    "## Live App Inspection: SKIP (pre-approved visual assets supplied)",
                    "Complete pre-approved design references are already attached to this ticket without unresolved visual gaps.",
                    "Do NOT boot the live app or spend time capturing redundant screenshots.",
                    "Reference the supplied design assets directly when mapping acceptance criteria.",
                ]
            )
        if decision.reason == "repo-has-no-app-env":
            return "\n".join(
                [
                    "## Live App Inspection: SKIP (no app lane configured)",
                    "This repository has no live app boot lane configured. Plan from repository code and tests.",
                ]
            )
        return "\n".join(
            [
                "## Live App Inspection: SKIP (non-UI ticket)",
                "This ticket does not touch UI paths or visual criteria. Do NOT boot the live app; keep planning fast and focused on code and tests.",
            ]
        )

    boot_cmd = lane.boot if lane is not None else "<no boot command configured>"
    base_url = lane.base_url if lane is not None else "<no base_url configured>"
    vis_rule = (
        "This repository is PUBLIC. Every screenshot, caption, and plan summary MUST use strictly synthetic fixture data with zero secrets, real emails/customer data, Tailscale URLs, or host filesystem paths."
        if visibility == "public"
        else "Keep every screenshot and caption clean of secrets, credentials, and host filesystem paths."
    )
    return "\n".join(
        [
            "## Live App Inspection: REQUIRED (UI clarification packet)",
            f"Boot the live app using `{boot_cmd}` (target URL `{base_url}`).",
            "Inspect the current UI screens relevant to this ticket before finalizing your plan:",
            "- Capture concise clarifying screenshots (`.png` or `.webp`) under `./cloud-out/artifacts/` highlighting current layout, state, or visual ambiguities the builder must address.",
            "- List each screenshot in `./cloud-out/manifest.json` with clean descriptive `alt` text (no `#`, brackets, or parentheses).",
            f"- {vis_rule}",
            "- If the app environment fails to boot, record the exact startup error cleanly in your plan under `## Environment status` instead of guessing UI behavior.",
        ]
    )


def _fit_brief(prefix: str, body: str, suffix: str) -> tuple[str, bool]:
    full = f"{prefix}{body}{suffix}"
    if len(full.encode("utf-8")) <= MAX_CLOUD_BRIEF_BYTES:
        return full, False
    overhead = len(prefix.encode("utf-8")) + len(suffix.encode("utf-8")) + len(_TRUNCATION_MARKER.encode("utf-8"))
    budget = MAX_CLOUD_BRIEF_BYTES - overhead
    if budget < 0:
        raise ValueError(
            f"cloud brief fixed sections ({overhead} bytes) exceed MAX_CLOUD_BRIEF_BYTES ({MAX_CLOUD_BRIEF_BYTES})"
        )
    clipped = body.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
    return f"{prefix}{clipped}{_TRUNCATION_MARKER}{suffix}", True


def render_cloud_plan_brief(
    job: Job,
    factory: FactoryConfig,
    targets: CloudUploadTargets,
    *,
    visibility: str = "public",
    design_refs: tuple[str, ...] = (),
    unresolved_design_gaps: int = 0,
    explicit_live_inspection: bool = False,
) -> CloudBrief:
    """Render a zero-credential Cloud Planner brief with smart app-boot policy."""
    detail = json.loads(job.request.detail) if job.request.detail else {}
    if not isinstance(detail, dict):
        detail = {}
    brief_text = str(detail.get("brief_text") or "")
    plan_mode = str(detail.get("plan_mode") or "full")
    plan_round = detail.get("plan_round") or 1
    bot_name = f"{job.request.recipient}-bot"
    qa_paths = () if factory.qa is None else tuple(factory.qa.paths)
    lane = None if factory.qa is None else factory.qa.lane

    touched = _extract_touches(job.request.repo, brief_text)
    has_qa_criteria = "qa:" in brief_text.lower() or "qa(" in brief_text.lower()
    boot_decision = decide_app_boot(
        AppBootInput(
            role="plan",
            touched_paths=touched,
            qa_paths=qa_paths,
            has_qa_criteria=has_qa_criteria,
            has_app_env=lane is not None,
            brief_body=brief_text,
            design_refs=design_refs,
            unresolved_design_gaps=unresolved_design_gaps,
            explicit_live_inspection=explicit_live_inspection,
        )
    )

    prefix = "\n".join(
        [
            f"# Cloud Plan Job: {job.request.repo}#{job.request.ticket_id}",
            "",
            f"- Action: `plan` (mode: `{plan_mode}`, round: `{plan_round}/2`)",
            f"- Base branch: `{factory.base_branch}`",
            f"- Bot identity: `{bot_name}`",
            f"- App boot decision: `{boot_decision.requirement}` (`{boot_decision.reason}`)",
            "",
            _app_boot_section(boot_decision, lane, visibility=visibility),
            "",
            "## Plan & Handoff Contract",
            "1. Map every `ac-<n>` criterion to concrete files, edits, and named proofs (tests, commands, or observations).",
            "2. Include `Estimate: <n>` on its own line in the plan body before any `## Proposed split`.",
            f"3. Size cap: above {factory.plan_max_lines} padded lines or {factory.plan_max_criteria} criteria, include `## Proposed split`.",
            "4. Format `./cloud-out/handoff.md` starting with the exact `orch:v1` header on line 1:",
            "   ```markdown",
            f"   <!-- orch:v1 kind=plan from={bot_name} role=builder round={plan_round}/2 ac=met -->",
            "   ```",
            "   (Use `ac=unmet unsat=<ac-n>` only if a criterion cannot be mapped, or `kind=questions` if blocked on an ambiguous product decision.)",
            "5. The plan lives in `./cloud-out/handoff.md` (and optional visual context in `./cloud-out/manifest.json` + `./cloud-out/artifacts.tar.gz`), NOT in repository files.",
            "",
            "## Ticket Brief",
            "",
        ]
    )
    suffix = "\n\n" + render_upload_instructions(targets) + "\n"
    text, truncated = _fit_brief(prefix, brief_text or "(no brief text recorded; inspect repository context)", suffix)
    return CloudBrief(text=text, boot_decision=boot_decision, truncated=truncated)
