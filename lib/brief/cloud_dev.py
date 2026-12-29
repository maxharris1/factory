"""Cloud dev sandbox brief renderer (`plan`, `build`, `fix`).

Renders self-contained prompts for zero-credential cloud dev sandboxes:
- Enforces the smart app-boot policy from `lib/artifact_store.py:decide_app_boot`:
  - Backend/non-UI tickets skip app boot so cloud work stays fast and lean.
  - UI `plan` jobs boot the live app (`qa.lane`) to capture clarifying visuals
    UNLESS complete pre-approved visual assets / design references are already
    present without unresolved gaps.
  - UI `build` and `fix` jobs MUST boot the live app (`qa.lane`) to capture
    self-verification proof attached to a commit-linked review packet, and MUST
    report environment failures explicitly via `kind=stuck` instead of faking a
    visual pass (`degrade_contract="report-env-failure-explicitly"`).
- Reads ticket context from ALL canonical `jobs.detail` sources (`brief_text`,
  non-URL `brief`, and `evidence.criteria.text`) so standard `factory:ready`
  issues receive full criteria, `Touches:`, `qa:` criteria, and `### Design
  reference` sections.
- Provides scoped presigned S3 upload commands (`handoff.md`, `manifest.json`,
  `artifacts.tar.gz`, and `changes.bundle` for `build`/`fix`) without exposing
  any GitHub/Linear/S3 secrets or leaking presigned URLs in `repr`.
- Caps the final UTF-8 brief cleanly below `MAX_CLOUD_BRIEF_BYTES` (leaving
  headroom beneath `claude --cloud`'s 131,072-byte `execve` argv ceiling).
"""

from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from lib import cloud_telemetry_collector, telemetry
from lib.artifact_store import AppBootDecision, AppBootInput, decide_app_boot
from lib.brief.crm_evidence import isolated_evidence
from lib.factory_md import FactoryConfig, QaConfig, QaLane
from lib.feeder.template import parse_intake
from lib.feeder_gates import parse_gate_lines
from lib.qa_storage import UploadLink
from lib.queue import Job, plan_round as queue_plan_round

MAX_CLOUD_BRIEF_BYTES = 120_000
_TRUNCATION_MARKER = "\n\n[Ticket body truncated to fit cloud argv brief limit; inspect repository files directly.]\n"
_URL_RE = re.compile(r"^https?://\S+$")
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_COLLECTOR_EOF = "ORCH_COLLECTOR_EOF"
_COLLECTOR_STOP = (
    'python3 -I "$HOME/.orch-telemetry/collector.py" stop --config "$HOME/.orch-telemetry/config.json"'
    " >/dev/null 2>&1 || true"
)


@dataclass(frozen=True)
class CloudTelemetryForm:
    """The prefix-scoped POST form one attempt's collector uploads to; `link.key` is the prefix."""

    link: UploadLink
    job_id: str
    attempt: int
    harness: str


@dataclass(frozen=True)
class CloudUploadTargets:
    """Scoped presigned S3 POST forms for one cloud dev job."""

    handoff: UploadLink
    manifest: UploadLink
    artifacts: UploadLink
    bundle: UploadLink | None = None
    telemetry: CloudTelemetryForm | None = None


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


def _telemetry_start_section(targets: CloudUploadTargets) -> list[str]:
    form = targets.telemetry
    if form is None or not telemetry.enabled(os.environ):
        return []
    source = Path(cloud_telemetry_collector.__file__).read_text(encoding="utf-8")
    if _COLLECTOR_EOF in source or "```" in source:
        raise ValueError("the telemetry collector source would end its own heredoc or code block")
    config = {
        "url": form.link.url,
        "fields": form.link.fields,
        "prefix": form.link.key,
        "job_id": form.job_id,
        "attempt": form.attempt,
        "harness": form.harness,
        "counters_only": not telemetry.text_enabled(os.environ),
    }
    return [
        "## Step 1: start the telemetry collector",
        "Before anything else, run this block once, exactly as written, from the directory your session started in.",
        "It prints nothing, works outside the repository and cannot fail the job. Do not debug or retry it.",
        "```bash",
        '( umask 077 && d="$HOME/.orch-telemetry" && mkdir -p "$d" &&',
        f"cat > \"$d/collector.py\" <<'{_COLLECTOR_EOF}' &&",
        source.removesuffix("\n"),
        _COLLECTOR_EOF,
        "python3 -I - \"$d\" <<'ORCH_CONFIG_EOF' &&",
        "import json, os, sys",
        f"config = {config!a}",
        'config.update(cwd=os.getcwd(), state_dir=os.path.join(sys.argv[1], "state"))',
        'with open(os.path.join(sys.argv[1], "config.json"), "w") as out:',
        "    json.dump(config, out)",
        "ORCH_CONFIG_EOF",
        'python3 -I "$d/collector.py" start --config "$d/config.json" ) >/dev/null 2>&1 || true',
        "```",
        "",
    ]


def render_upload_instructions(
    targets: CloudUploadTargets,
    *,
    default_artifact_name: str = "plan-visual-context",
    default_artifact_type: str = "plan",
) -> str:
    """Render exact shell upload instructions for the sandbox handoff outputs."""
    lines = [
        "## Output handover (zero-credential S3 upload)",
        "Do NOT attempt to push directly to GitHub, call GitHub/Linear APIs, or read host credentials.",
        "Instead, write your outputs locally and upload them using the scoped presigned links below:",
        "",
        "1. Write your `orch:v1` handoff comment to `./cloud-out/handoff.md` (UTF-8 Markdown).",
        "2. Write `./cloud-out/manifest.json` describing any sanitized visual artifacts you captured:",
        "   ```json",
        f'   {{"artifact_name": "{default_artifact_name}", "artifact_type": "{default_artifact_type}", "summary": "...", "attachments": [{{"file": "screen.png", "alt": "Short descriptive alt text"}}]}}',
        "   ```",
        "   If you captured no media attachments, omit `attachments` or set it to `[]`.",
        "3. If you captured media files under `./cloud-out/artifacts/`, pack them cleanly as a flat gzip tarball:",
        "   ```bash",
        "   tar -czf ./cloud-out/artifacts.tar.gz -C ./cloud-out/artifacts .",
        "   ```",
    ]
    step = 4
    if targets.telemetry is not None and telemetry.enabled(os.environ):
        lines.extend(
            [
                "4. Stop the telemetry collector. It uploads its final batch within about 10 seconds:",
                "   ```bash",
                f"   {_COLLECTOR_STOP}",
                "   ```",
            ]
        )
        step = 5
    lines += [
        f"{step}. Upload each file with these exact commands:",
        "   ```bash",
        f"   {_curl_post_cmd(targets.handoff, './cloud-out/handoff.md')}",
        f"   {_curl_post_cmd(targets.manifest, './cloud-out/manifest.json')}",
        "   # Only when ./cloud-out/artifacts.tar.gz exists:",
        f"   {_curl_post_cmd(targets.artifacts, './cloud-out/artifacts.tar.gz')}",
    ]
    if targets.bundle is not None:
        lines.extend(
            [
                "   # Required code bundle for `kind=ready` (omit for `kind=questions` or `kind=stuck`):",
                f"   {_curl_post_cmd(targets.bundle, './cloud-out/changes.bundle')}",
            ]
        )
    lines.extend(
        [
            "   ```",
            f"{step + 1}. NEVER echo, log, or copy any presigned upload URL, SigV4 field, secret, Tailscale address, or host path into `handoff.md` or `manifest.json`.",
        ]
    )
    return "\n".join(lines)


def extract_ticket_context(
    detail: dict[str, object], repo: str
) -> tuple[str, tuple[str, ...], bool]:
    """Extract canonical ticket text, `Touches:` paths, and structured QA criteria flag."""
    sources: list[str] = []
    brief_text = detail.get("brief_text")
    if isinstance(brief_text, str) and brief_text.strip():
        sources.append(brief_text)
    raw_brief = detail.get("brief")
    if (
        isinstance(raw_brief, str)
        and raw_brief.strip()
        and _URL_RE.fullmatch(raw_brief.strip()) is None
        and raw_brief not in sources
    ):
        sources.append(raw_brief)

    evidence = detail.get("evidence")
    criteria_block = evidence.get("criteria") if isinstance(evidence, dict) else None
    criteria_text = criteria_block.get("text") if isinstance(criteria_block, dict) else None
    if isinstance(criteria_text, str) and criteria_text.strip() and criteria_text not in sources:
        sources.append(criteria_text)

    touches: list[str] = []
    has_qa_criteria = False
    if isinstance(criteria_block, dict):
        raw_qa = criteria_block.get("qa_criteria")
        if isinstance(raw_qa, list) and any(isinstance(item, str) and item.strip() for item in raw_qa):
            has_qa_criteria = True

    for text in sources:
        for path in parse_gate_lines(text, repo).touches:
            if path not in touches:
                touches.append(path)
        if not has_qa_criteria and parse_intake(text, ()).qa_criteria:
            has_qa_criteria = True

    combined = "\n\n".join(sources)
    return combined, tuple(touches), has_qa_criteria


def _md_cmd(cmd: str) -> str:
    """Format a shell command safely in Markdown (handling backticks or newlines)."""
    if "\n" in cmd or "\r" in cmd:
        fence = "```"
        while fence in cmd:
            fence += "`"
        return f"\n  {fence}bash\n  " + "\n  ".join(cmd.splitlines()) + f"\n  {fence}"
    ticks = "`"
    while ticks in cmd:
        ticks += "`"
    padded = f" {cmd} " if cmd.startswith("`") or cmd.endswith("`") else cmd
    return f"{ticks}{padded}{ticks}"


def _env_boot_steps(qa: QaConfig | None, lane: QaLane | None) -> list[str]:
    """Render environment stages in Factory's canonical order: setup -> boot -> doctor -> fixtures."""
    steps: list[str] = []
    if qa is not None and qa.setup:
        steps.append(f"- Run environment setup: {_md_cmd(qa.setup)}")
    boot_cmd = lane.boot if lane is not None else "<no boot command configured>"
    base_url = lane.base_url if lane is not None else "<no base_url configured>"
    steps.append(
        f"- Start the live app in the background (target URL `{base_url}`; redirect logs so it does not block subsequent checks): {_md_cmd(boot_cmd)}"
    )
    if lane is not None and lane.doctor:
        for cmd in lane.doctor:
            steps.append(f"- Wait for health check to pass: {_md_cmd(cmd)}")
    if qa is not None and qa.fixtures_load:
        steps.append(f"- After the server is healthy, load/reset synthetic fixtures: {_md_cmd(qa.fixtures_load)}")
    return steps


def _app_boot_section(
    decision: AppBootDecision,
    lane: QaLane | None,
    *,
    qa: QaConfig | None = None,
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

    vis_rule = (
        "This repository is PUBLIC. Every screenshot, caption, and plan summary MUST use strictly synthetic fixture data with zero secrets, real emails/customer data, Tailscale URLs, or host filesystem paths."
        if visibility == "public"
        else "Keep every screenshot and caption clean of secrets, credentials, and host filesystem paths."
    )
    return "\n".join(
        [
            "## Live App Inspection: REQUIRED (UI clarification packet)",
            *_env_boot_steps(qa, lane),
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


def expected_plan_round(detail: dict[str, object], raw_detail: str | None) -> int:
    raw_round = detail.get("plan_round")
    if isinstance(raw_round, int) and not isinstance(raw_round, bool) and raw_round in (1, 2):
        return raw_round
    return queue_plan_round(raw_detail)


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
    ticket_body, touched, has_qa_criteria = extract_ticket_context(detail, job.request.repo)
    plan_mode = str(detail.get("plan_mode") or "full")
    plan_round = expected_plan_round(detail, job.request.detail)
    bot_name = f"{job.request.recipient}-bot"
    qa_paths = () if factory.qa is None else tuple(factory.qa.paths)
    lane = None if factory.qa is None else factory.qa.lane

    boot_decision = decide_app_boot(
        AppBootInput(
            role="plan",
            touched_paths=touched,
            qa_paths=qa_paths,
            has_qa_criteria=has_qa_criteria,
            has_app_env=lane is not None,
            brief_body=ticket_body,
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
            *_telemetry_start_section(targets),
            _app_boot_section(boot_decision, lane, qa=factory.qa, visibility=visibility),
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
    text, truncated = _fit_brief(
        prefix,
        ticket_body or "(no brief text recorded; inspect repository context)",
        suffix,
    )
    return CloudBrief(text=text, boot_decision=boot_decision, truncated=truncated)


def _build_app_boot_section(
    role: str,
    decision: AppBootDecision,
    lane: QaLane | None,
    *,
    qa: QaConfig | None = None,
    bot_name: str,
    visibility: str,
) -> str:
    if decision.requirement == "skip":
        if decision.reason == "repo-has-no-app-env":
            return "\n".join(
                [
                    "## Live App Self-Verification: SKIP (no app lane configured)",
                    "This repository has no live app boot lane configured. Verify your changes with targeted unit/integration tests.",
                ]
            )
        return "\n".join(
            [
                "## Live App Self-Verification: SKIP (non-UI ticket)",
                "This ticket does not touch UI paths or visual criteria. Do NOT boot the live app; verify with fast, targeted tests for the changed files.",
            ]
        )

    vis_rule = (
        "This repository is PUBLIC. Every screenshot, caption, and summary MUST use strictly synthetic fixture data with zero secrets, real emails/customer data, Tailscale URLs, or host filesystem paths."
        if visibility == "public"
        else "Keep every screenshot and caption clean of secrets, credentials, and host filesystem paths."
    )
    return "\n".join(
        [
            f"## Live App Self-Verification: REQUIRED (UI {role} review packet)",
            "You MUST boot the live app and visually verify your changes before marking `kind=ready`:",
            *_env_boot_steps(qa, lane),
            "- Exercise every changed UI state/flow and capture proof screenshots (`.png` or `.webp`) under `./cloud-out/artifacts/`.",
            "- Write `./cloud-out/manifest.json` with `artifact_name: \"self-verify\"`, `artifact_type: \"generic\"`, a concise `summary` of what you verified, and every captured screenshot listed in `attachments` with clean descriptive `alt` text.",
            "- The host attaches this packet as a commit-linked PR Artifact pinned to your exact pushed commit SHA.",
            f"- {vis_rule}",
            "- **Degraded-environment contract (`report-env-failure-explicitly`):** NEVER fake or skip UI self-verification when the app environment fails to boot. If startup or health-check fails, do NOT upload `changes.bundle` or claim `kind=ready`; instead write `./cloud-out/handoff.md` starting with:",
            "  ```markdown",
            f"  <!-- orch:v1 kind=stuck from={bot_name} role=builder -->",
            "  ```",
            "  and include the exact boot command and sanitized failure output under `## Environment failure`.",
        ]
    )


def resolve_base_ref(job: Job, factory: FactoryConfig) -> str:
    """Resolve the single canonical starting ref shared by runner checkout and bundle instructions."""
    candidate: str | None = None
    if isinstance(job.request.head, str) and job.request.head.strip():
        candidate = job.request.head.strip()
    elif job.request.detail:
        detail = json.loads(job.request.detail)
        if isinstance(detail, dict):
            start_head = detail.get("start_head")
            if isinstance(start_head, str) and start_head.strip():
                candidate = start_head.strip()
    if candidate is not None:
        return candidate.lower() if _SHA40_RE.fullmatch(candidate) else candidate
    return factory.base_branch


def _bundle_instructions(target_branch: str, base_ref: str, *, base_branch: str | None = None) -> str:
    if base_ref.startswith("-"):
        raise ValueError(f"invalid starting base_ref: {base_ref!r}")
    if _SHA40_RE.fullmatch(base_ref):
        sha = base_ref.lower()
        checkout_lines = [
            f"  git cat-file -e '{sha}^{{commit}}' 2>/dev/null || git fetch --no-tags origin {sha}",
            f"  git checkout -B {shlex.quote(target_branch)} {sha}",
            '  BASE_SHA="$(git rev-parse HEAD)"',
        ]
    elif base_branch is not None and base_ref != base_branch:
        qtarget = shlex.quote(target_branch)
        remote_ref = base_ref[len("origin/"):] if base_ref.startswith("origin/") else base_ref
        qfetch = shlex.quote(f"+{remote_ref}:refs/remotes/origin/{remote_ref}")
        qremote = shlex.quote(f"refs/remotes/origin/{remote_ref}")
        qref = shlex.quote(base_ref)
        checkout_lines = [
            f"  git fetch --no-tags origin {qfetch} 2>/dev/null || true",
            f"  git checkout -B {qtarget} {qremote} -- 2>/dev/null || git checkout -B {qtarget} {qref} --",
            '  BASE_SHA="$(git rev-parse HEAD)"',
        ]
    else:
        checkout_lines = [
            '  BASE_SHA="$(git rev-parse HEAD)"',
            f"  git checkout -B {shlex.quote(target_branch)}",
        ]
    return "\n".join(
        [
            "## Code Handover (zero-credential git bundle)",
            f"- Target branch: `{target_branch}`",
            f"- Starting base ref: `{base_ref}` (do NOT amend, rebase away, merge, or rewrite existing base commits; your final `HEAD` MUST be a strictly linear fast-forward descendant of `{base_ref}`).",
            "- Before making your first commit, switch to the target branch at the exact starting commit and record `BASE_SHA` so it never advances with your commits:",
            "  ```bash",
            *checkout_lines,
            "  ```",
            "- Never commit secrets, tokens, `.env` files, submodule gitlinks, or credentials — the host scans every introduced blob, diff, and commit message before pushing.",
            "- When ready to hand off, create `./cloud-out/changes.bundle` from `${BASE_SHA}..HEAD` and record your exact 40-char `HEAD` SHA:",
            "  ```bash",
            "  mkdir -p ./cloud-out",
            '  HEAD_SHA="$(git rev-parse HEAD)"',
            '  git bundle create ./cloud-out/changes.bundle "${BASE_SHA}..HEAD"',
            "  ```",
            "- Put the exact 40-char `$HEAD_SHA` in line 1 of `./cloud-out/handoff.md` (`head=<40-char-sha>`).",
            "- Do NOT run `git push` or `gh` inside the sandbox; upload `changes.bundle` via the scoped S3 command below and the host verifies and pushes it cleanly.",
        ]
    )


def _build_body_context(detail: dict[str, object], ticket_body: str, *, action: str) -> str:
    parts: list[str] = []
    if ticket_body.strip():
        parts.append(ticket_body.strip())
    if action == "build":
        plan_text = detail.get("plan_text")
        if isinstance(plan_text, str) and plan_text.strip():
            parts.append("## Approved Plan\n\n" + plan_text.strip())
        answers = detail.get("answers")
        if isinstance(answers, list) and answers:
            rendered = "\n".join(f"- {a}" for a in answers if isinstance(a, str) and a.strip())
            if rendered:
                parts.append("## Operator Answers\n\n" + rendered)
    else:
        instruction = detail.get("instruction")
        if isinstance(instruction, str) and instruction.strip():
            parts.append("## Fix Instruction\n\n" + instruction.strip())
        qa_findings = detail.get("qa_findings")
        if qa_findings:
            parts.append("## QA Findings\n\n```json\n" + json.dumps(qa_findings, indent=2, default=str) + "\n```")
        evidence = detail.get("evidence")
        if isinstance(evidence, dict):
            findings = evidence.get("findings") or evidence.get("ci")
            if findings:
                parts.append(
                    "## Review / CI Findings\n\n```json\n"
                    + json.dumps(findings, indent=2, default=str)
                    + "\n```"
                )
    return "\n\n".join(parts) or "(no brief text recorded; inspect repository context)"


def _render_cloud_code_brief(
    job: Job,
    factory: FactoryConfig,
    targets: CloudUploadTargets,
    *,
    action: str,
    visibility: str = "public",
) -> CloudBrief:
    detail = json.loads(job.request.detail) if job.request.detail else {}
    if not isinstance(detail, dict):
        detail = {}
    ticket_body, touched, has_qa_criteria = extract_ticket_context(detail, job.request.repo)
    if detail.get("qa_findings"):
        has_qa_criteria = True
    bot_name = f"{job.request.recipient}-bot"
    qa_paths = () if factory.qa is None else tuple(factory.qa.paths)
    lane = None if factory.qa is None else factory.qa.lane
    base_ref = resolve_base_ref(job, factory)
    raw_branch = detail.get("gitBranchName")
    if isinstance(raw_branch, str) and raw_branch.strip():
        target_branch = raw_branch.strip()
    else:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(job.request.ticket_id).strip().lstrip("#")).strip(".-")
        target_branch = f"factory/issue-{slug.lower() or 'work'}"
    pr_num = detail.get("pr_number")
    pr_line = f"- Pull request: `#{pr_num}`" if pr_num else "- Pull request: none yet (host opens PR after verifying your bundle)"

    boot_decision = decide_app_boot(
        AppBootInput(
            role="build" if action == "build" else "fix",
            touched_paths=touched,
            qa_paths=qa_paths,
            has_qa_criteria=has_qa_criteria,
            has_app_env=lane is not None,
            brief_body=ticket_body,
        )
    )

    heading = "Cloud Build Job" if action == "build" else "Cloud Fix Job"
    contract_extra = (
        "1. Implement every `ac-<n>` acceptance criterion following the approved plan and repository conventions."
        if action == "build"
        else "1. Address every blocking review finding, CI failure, or QA defect cited below without introducing regressions."
    )
    prefix = "\n".join(
        [
            f"# {heading}: {job.request.repo}#{job.request.ticket_id}",
            "",
            f"- Action: `{action}`",
            f"- Base branch: `{factory.base_branch}` (starting ref: `{base_ref}`)",
            *isolated_evidence(job.request.repo, pr_num, "builder"),
            pr_line,
            f"- Bot identity: `{bot_name}`",
            f"- App boot decision: `{boot_decision.requirement}` (`{boot_decision.reason}`, degrade: `{boot_decision.degrade_contract}`)",
            "",
            *_telemetry_start_section(targets),
            _build_app_boot_section(action, boot_decision, lane, qa=factory.qa, bot_name=bot_name, visibility=visibility),
            "",
            _bundle_instructions(target_branch, base_ref, base_branch=factory.base_branch),
            "",
            "## Handoff Contract",
            contract_extra,
            "2. Run targeted tests for the files you touched and include exact commands and observed outputs under `## Proof` in `./cloud-out/handoff.md`.",
            "3. Format `./cloud-out/handoff.md` starting with the exact `orch:v1` header on line 1:",
            "   ```markdown",
            f"   <!-- orch:v1 kind=ready from={bot_name} role=builder head=<40-char-HEAD-SHA> -->",
            "   ```",
            f"   - If blocked on an ambiguous product decision, emit `<!-- orch:v1 kind=questions from={bot_name} role=builder -->` (omit `changes.bundle`).",
            f"   - If blocked on a broken app/build environment, emit `<!-- orch:v1 kind=stuck from={bot_name} role=builder -->` (omit `changes.bundle`).",
            "",
            "## Ticket & Task Context",
            "",
        ]
    )
    suffix = (
        "\n\n"
        + render_upload_instructions(
            targets,
            default_artifact_name="self-verify",
            default_artifact_type="generic",
        )
        + "\n"
    )
    body = _build_body_context(detail, ticket_body, action=action)
    text, truncated = _fit_brief(prefix, body, suffix)
    return CloudBrief(text=text, boot_decision=boot_decision, truncated=truncated)


def render_cloud_build_brief(
    job: Job,
    factory: FactoryConfig,
    targets: CloudUploadTargets,
    *,
    visibility: str = "public",
) -> CloudBrief:
    """Render a zero-credential Cloud Builder brief with required UI self-verification."""
    return _render_cloud_code_brief(job, factory, targets, action="build", visibility=visibility)


def render_cloud_fix_brief(
    job: Job,
    factory: FactoryConfig,
    targets: CloudUploadTargets,
    *,
    visibility: str = "public",
) -> CloudBrief:
    """Render a zero-credential Cloud Fixer brief with required UI self-verification."""
    return _render_cloud_code_brief(job, factory, targets, action="fix", visibility=visibility)
