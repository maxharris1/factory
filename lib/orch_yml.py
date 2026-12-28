"""orch.yml schema (docs/SPEC.md section 7).

Required: poll_seconds (30 or 60, the GitHub poll interval) and
projects[].repo. Linear keeps its own LINEAR_POLL_SECONDS cadence whatever
poll_seconds is (lib/poll_source.py).
job_timeout is optional and measured in minutes. When the file and the
project both omit it, the timeout is 60 minutes. refused_harnesses
(optional) names harnesses whose jobs are refused, so health expects no
waiter for them. Unknown fields are refused so v1 stays closed. A
gitignored orch.local.yml beside the file is merged in before validation
(lib/config_overlay.py). The optional wait_brief section names the LLM
endpoint that summarizes wait briefs; absent means off. The optional
security_scan section names the LLM endpoint that scans diffs, and the
optional change_classifier section names the one the shadow change
classifier calls; absent or mode off means off for both.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlsplit

import yaml

from lib.config_overlay import TEMPLATE_KEY, apply_overlay, template_findings
from lib.dashboard_config import DashboardConfig, parse_dashboard
from lib.factory_md import QA_RUNNERS, HoldConfig, QaConfig, _typed
from lib.job_state import (
    DEFAULT_DRIVER_WAKE_MINUTES,
    DEFAULT_RELEASE_CLAIMED_MINUTES,
    DEFAULT_STALE_MINUTES,
    DEFAULT_UNREACHABLE_LOST_MINUTES,
    JobStateConfig,
)
from lib.ownership import NO_OWNER, OWNER_SLUG
from lib.load import Finding, is_strict_int, load_yaml
from lib.machines_yml import MachinesConfig
from lib.remote import RemoteError, plain_branch
from lib.schema import HARNESSES

# The seconds `orch poll` sleeps after each cycle. GitHub is read every
# cycle; a cycle's own work adds to it, so this is the gap between cycles,
# not a promise of pickup within that many seconds.
POLL_SECONDS_ALLOWED = (30, 60)
# The default and slowest allowed interval (dashboard poll health uses it).
POLL_SECONDS = 60
# Linear discovery, dirty-row and tracked reads run at most once per this
# many seconds, with the per-window budget sized for it, at any poll_seconds.
LINEAR_POLL_SECONDS = 60
DEFAULT_JOB_TIMEOUT_MINUTES = 60
DEFAULT_WEBHOOK_AUTH_ENV = "FACTORY_WEBHOOK_AUTH"
DEFAULT_LINEAR_WEBHOOK_PATH = "/linear-webhook"
DEFAULT_LINEAR_RECONCILE_SECONDS = 900
LINEAR_RECONCILE_MIN_SECONDS = 60
LINEAR_RECONCILE_MAX_SECONDS = 3600
DEFAULT_TUNNEL_ALERT_MINUTES = 30
WAIT_BRIEF_TIMEOUT_SECONDS = 10
WAIT_BRIEF_TIMEOUT_MIN = 1
WAIT_BRIEF_TIMEOUT_MAX = 30
LLM_BLOCK_TIMEOUT_SECONDS = 30
LLM_BLOCK_TIMEOUT_MIN = 1
LLM_BLOCK_TIMEOUT_MAX = 60

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ISSUE_REF = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]{0,9})$")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_LOGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*(?:\[bot\])?$")
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
_URL_PATH = re.compile(r"^(?:/[A-Za-z0-9._~-]+)+$")
# The listener's Funnel URL (#92): https, a DNS name, an optional port, a plain path.
_PUBLIC_URL = re.compile(
    r"^https://[A-Za-z0-9](?:[A-Za-z0-9-]{0,62})(?:\.[A-Za-z0-9-]{1,63})*"
    r"(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~-]+)+$"
)
_BIND = re.compile(r"^(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<v4>[0-9.]+)):(?P<port>[0-9]{1,5})$")
TRUST_KEYS = (
    "linear",
    "grok",
    "driver",
    "claude",
    "trusted_logins",
    "trusted_linear_users",
    "dashboard",
    "linear_webhook",
    "refused_harnesses",
    "approver_logins",
    "approver_linear_users",
    "approver_gh_config_dir",
    "github_app",
    "poller_reads_app",
    "wait_brief",
    "security_scan",
    "change_classifier",
    "factory_owner",
    "local_finish_line_cap",
)
# The one cap there is: this Factory stops at the handoff and never merges.
READY_FOR_REVIEW = "ready-for-review"
_TOP_KEYS = {*TRUST_KEYS, TEMPLATE_KEY, "poll_seconds", "job_timeout", "projects", "job_states", "qa"}
_QA_KEYS = {"max_cloud_lanes", "shares_usage_with"}


@dataclass(frozen=True)
class Editable:
    label: str
    allowed: range
    default: int | None = None


# Every field Mission Control may change (lib/orch_settings.py), and the only
# list of them: each is a number only the poller acts on, so its restart puts
# the change into effect. A field not here is refused.
EDITABLE: Mapping[str, Editable] = MappingProxyType({
    "poll_seconds": Editable("Seconds between polls", range(30, 61, 30)),
    "job_timeout": Editable("Job time limit, minutes", range(5, 1441), DEFAULT_JOB_TIMEOUT_MINUTES),
    "job_states.stale_minutes": Editable(
        "Minutes until a silent job is stale", range(1, 1441), DEFAULT_STALE_MINUTES),
    "job_states.release_claimed_minutes": Editable(
        "Minutes until an unstarted job is requeued", range(1, 1441), DEFAULT_RELEASE_CLAIMED_MINUTES),
    "job_states.unreachable_lost_minutes": Editable(
        "Minutes until jobs on an unreachable machine are lost", range(1, 1441),
        DEFAULT_UNREACHABLE_LOST_MINUTES),
    "job_states.driver_wake_minutes": Editable(
        "Minutes until the driver is woken again", range(1, 1441), DEFAULT_DRIVER_WAKE_MINUTES),
})
# The rest, sections whole: who is trusted, where code runs, keys and addresses.
# qa is here because the QA worker reads it, which this restart does not reach.
TERMINAL_ONLY = frozenset({*TRUST_KEYS, TEMPLATE_KEY, "projects", "qa"})
DEFAULT_MAX_CLOUD_LANES = 10
_GITHUB_APP_KEYS = {"enabled", "apps", "default_app"}
_APP_KEYS = {"bot_login", "app_id", "installations", "private_key_file"}
_MOVED_APP_KEYS = ("bot_login", "app_id", "installations", "private_key_file")
Driver = Literal["grok", "claude", "pull"]
APP_BOTS = ("grok-bot", "claude-bot", "codex-bot", "cursor-bot", "gemini-bot")
_USER_LOGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_BOT_LOGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*\[bot\]$")
_JOB_STATES_KEYS = {
    "stale_minutes", "release_claimed_minutes", "unreachable_lost_minutes", "driver_wake_minutes",
}
_LINEAR_WEBHOOK_KEYS = {
    "bind", "path", "secret_file", "reconcile_seconds", "public_url", "tunnel_alert_minutes",
}
_PROJECT_TRUST_KEYS = (
    "repo", "factory_ref", "linear_project_id", "linear_project_ids", "grok_bot",
    "ready_starts_review", "driver_inbox", "grok_webhook", "qa_storage", "devices",
    "shared_repo", "local_finish_line_cap",
)
_PROJECT_KEYS = {
    *_PROJECT_TRUST_KEYS,
    "job_timeout",
    "linear_ready_for_review",
    "linear_handoff_states",
    "linear_rework_states",
    "intake",
}
_QA_STORAGE_KEYS = {
    "bucket", "region", "endpoint", "access_key_env", "secret_key_env", "evidence_root",
    "evidence_budget_gib", "min_free_gib", "lifecycle_days", "evidence_url",
}
_QA_STORAGE_REQUIRED = ("bucket", "region", "access_key_env", "secret_key_env", "evidence_root")
_LINKABLE_URL = re.compile(r"^https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+$")
_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_REGION = re.compile(r"^[a-z0-9-]{1,32}$")
_INTAKE_TRUST_KEYS = (
    "label",
    "natural_label",
    "linear_state",
    "natural_linear_state",
    "trusted",
    "linear_assignees",
    "github_assignees",
    "base_branches",
)
_INTAKE_KEYS = {
    *_INTAKE_TRUST_KEYS,
    "priority_labels",
    "priority_from_linear",
    "critical_path_order",
    "capacity_share",
}
DEFAULT_INTAKE_LABEL = "factory:ready"
DEFAULT_NATURAL_INTAKE_LABEL = "factory:idea"
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._/ -]{0,49}$")
_LINEAR_STATE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._/-]{0,59}$")
_TRUSTED_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}(?:\[bot\])?$")
_LINEAR_USER_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass(frozen=True)
class Intake:
    """How a project's tickets enter the factory by themselves (issue #85).

    A GitHub project names the label (default factory:ready); a Linear
    project names the workflow state. trusted lists who may apply it (GitHub
    logins or Linear user ids); None means the keys of trusted_logins or
    trusted_linear_users. linear_assignees maps a Linear project id to the
    only assignees whose tickets the feeder takes from that project;
    github_assignees names them, lowercased, for a GitHub project.
    base_branches maps a Linear project id to the branch its tickets'
    PRs open on, review against and ship to, in place of factory_ref.
    capacity_share is the fraction of its builder's schedulable slots the
    project's tickets are fed into first (#1050).
    """

    label: str | None = None
    linear_state: str | None = None
    natural_label: str | None = None
    natural_linear_state: str | None = None
    trusted: frozenset[str] | None = None
    priority_labels: tuple[str, ...] = ()
    priority_from_linear: bool = False
    critical_path_order: bool = True
    capacity_share: float | None = None
    linear_assignees: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    github_assignees: frozenset[str] = frozenset()
    base_branches: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class DriverInbox:
    repo: str
    number: int


DEFAULT_LINEAR_HANDOFF_STATES = ("Ready for Review", "In Review")
DEFAULT_LINEAR_REOPEN_STATE = "In Progress"


@dataclass(frozen=True)
class QaStorage:
    bucket: str
    region: str
    endpoint: str | None
    access_key_env: str
    secret_key_env: str
    evidence_root: Path
    evidence_budget_gib: int | None = None
    min_free_gib: int | None = None
    lifecycle_days: int = 30
    evidence_url: str | None = None


@dataclass(frozen=True)
class Project:
    repo: str
    job_timeout: int | None = None
    factory_ref: str | None = None
    linear_project_ids: frozenset[str] = frozenset()
    grok_bot: str = "grok-bot"
    linear_ready_for_review: bool = False
    linear_handoff_states: tuple[str, ...] = DEFAULT_LINEAR_HANDOFF_STATES
    linear_rework_states: tuple[str, ...] = ()
    # A trusted ready from factory.md's builder starts review even with no
    # factory-queued build job (PRs built outside the queue). Default off.
    ready_starts_review: bool = False
    # Backlog feeder intake (issue #85). None: the feeder ignores the project.
    intake: Intake | None = None
    driver_inbox: DriverInbox | None = None
    grok_webhook: bool = True
    qa_storage: QaStorage | None = None
    devices: frozenset[str] | None = None
    # Other people's Factories work in this repo too: this one acts only on
    # tickets lib/ownership.py records as its own.
    shared_repo: bool = False
    # ready-for-review, set here or at the top level: whatever factory.md says,
    # this Factory never merges in the repo (lib/factory_md.py capped).
    local_finish_line_cap: str | None = None

    def base_for(self, linear_project_id: str | None) -> str | None:
        if self.intake is not None and linear_project_id in self.intake.base_branches:
            return self.intake.base_branches[linear_project_id]
        return self.factory_ref

    def linear_takers(self, linear_project_id: object) -> frozenset[str] | None:
        """Whose tickets this Factory takes from a Linear project, by Linear user id.

        None is everyone's. A shared repo never returns None: a project
        missing from linear_assignees is nobody's there."""
        mapped = self.intake.linear_assignees if self.intake is not None else {}
        if isinstance(linear_project_id, str) and linear_project_id in mapped:
            return mapped[linear_project_id]
        return frozenset() if self.shared_repo else None

    @property
    def github_takers(self) -> frozenset[str] | None:
        """Whose GitHub issues this Factory takes, by lowercased login; None is everyone's."""
        logins = self.intake.github_assignees if self.intake is not None else frozenset()
        return logins if logins or self.shared_repo else None


@dataclass(frozen=True)
class LinearConfig:
    api_key_env: str


@dataclass(frozen=True)
class GrokConfig:
    webhook_url_env: str
    webhook_key_env: str
    webhook_auth_env: str = DEFAULT_WEBHOOK_AUTH_ENV


@dataclass(frozen=True)
class WaitBriefConfig:
    endpoint: str
    api_key_env: str
    model: str
    timeout_seconds: int = WAIT_BRIEF_TIMEOUT_SECONDS


@dataclass(frozen=True)
class SecurityScanSettings:
    endpoint: str
    api_key_env: str
    model: str
    timeout_seconds: int = LLM_BLOCK_TIMEOUT_SECONDS


@dataclass(frozen=True)
class ChangeClassifierSettings:
    base_url: str
    api_key_env: str
    model: str
    timeout_seconds: int = LLM_BLOCK_TIMEOUT_SECONDS


@dataclass(frozen=True)
class ClaudeDriverConfig:
    fire_url_env: str
    fire_token_env: str


@dataclass(frozen=True)
class LinearWebhookConfig:
    """Inbound Linear webhook listener (issue #55). Absent means no webhook.

    secret_file names the signing-secret file; check-config never reads it.
    reconcile_seconds is how often the poller still runs the full discovery
    search and rereads every tracked ticket, so a missed webhook costs at
    most one interval. public_url is the Funnel URL of `path` that the
    listener's tunnel heartbeat GETs (issue #92); without it the tunnel
    shows down. A tunnel down longer than tunnel_alert_minutes is a
    needs-attention item in `orch health` (issue #581).
    """

    host: str
    port: int
    secret_file: Path
    path: str = DEFAULT_LINEAR_WEBHOOK_PATH
    reconcile_seconds: int = DEFAULT_LINEAR_RECONCILE_SECONDS
    public_url: str | None = None
    tunnel_alert_minutes: int = DEFAULT_TUNNEL_ALERT_MINUTES


@dataclass(frozen=True)
class GitHubApp:
    """One bot's GitHub App (#170). private_key_file is a path orch never
    opens."""

    bot: str
    bot_login: str
    app_id: int
    installations: Mapping[str, int]
    private_key_file: Path


@dataclass(frozen=True)
class GitHubApps:
    apps: Mapping[str, GitHubApp]
    enabled: bool = False
    default_app: str | None = None

    def app_for(self, bot: str) -> GitHubApp | None:
        """Return bot's dedicated App, else the configured default_app fallback."""
        if bot in self.apps:
            return self.apps[bot]
        if self.default_app is not None:
            return self.apps.get(self.default_app)
        return None


@dataclass(frozen=True)
class Approvals:
    """Who may give a capped-ticket go or a hold ok (#122), and which login
    is which bot's App (#170). logins alone decides on GitHub once it is set;
    with none set and app_trust off, a trusted_logins key may approve.
    gh_config_dir is Max's approver gh profile, a path only."""

    app_trust: bool = False
    logins: frozenset[str] = frozenset()
    gh_config_dir: Path | None = None
    app_logins: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    linear_users: frozenset[str] | None = None

    @property
    def listed(self) -> bool:
        """Whether logins, not trusted_logins, decides who may approve."""
        return self.app_trust or bool(self.logins)

    def may_approve(self, login: str) -> bool:
        return not login.startswith("linear:") and login.casefold() in self.logins

    def may_approve_or_trusted(self, login: str, trusted_logins: Iterable[str]) -> bool:
        """may_approve, or with no approver listed, a trusted_logins key."""
        if self.listed:
            return self.may_approve(login)
        return login.casefold() in {key.casefold() for key in trusted_logins}

    def hold_approvers(
        self, hold: HoldConfig, trusted_logins: Mapping[str, Collection[str]]
    ) -> tuple[str, ...]:
        """The logins that may clear hold here: those factory.md lists and this orch.yml
        trusts, in factory.md's order. The first one is who a held PR is addressed to.

        With no approver_logins, trusted_logins decides, and there a login from
        hold.approvers that carries a harness bot does not count: the shared file
        must not make a bot's login an approver on a host that never named it one."""
        carries = _harness_bots(trusted_logins)
        return tuple(
            login
            for login in hold.listed_approvers
            if self.may_approve_or_trusted(login, trusted_logins)
            and (
                self.listed
                or login.casefold() == hold.approver.casefold()
                or login.casefold() not in carries
            )
        )

    def may_approve_linear(self, author: str) -> bool:
        return author.startswith("linear:") and author in (self.linear_users or ())

    def app_bot(self, login: str) -> str | None:
        """The bot whose App posts as login, when the switch is on."""
        if not self.app_trust:
            return None
        return self.app_logins.get(login.casefold())


@dataclass(frozen=True)
class QaWorkerConfig:
    max_cloud_lanes: int = DEFAULT_MAX_CLOUD_LANES
    shares_usage_with: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class OrchConfig:
    poll_seconds: int
    projects: tuple[Project, ...]
    job_timeout: int | None = None
    linear: LinearConfig | None = None
    grok: GrokConfig | None = None
    driver: Driver = "grok"
    claude: ClaudeDriverConfig | None = None
    trusted_logins: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    trusted_linear_users: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    linear_webhook: LinearWebhookConfig | None = None
    job_states: JobStateConfig = field(default_factory=JobStateConfig)
    # Harnesses whose jobs the factory refuses (issue #107): health expects
    # no waiter for them.
    refused_harnesses: tuple[str, ...] = ()
    github_app: GitHubApps | None = None
    poller_reads_app: str | None = None
    approver_logins: frozenset[str] | None = None
    approver_linear_users: frozenset[str] | None = None
    approver_gh_config_dir: Path | None = None
    qa: QaWorkerConfig = field(default_factory=QaWorkerConfig)
    wait_brief: WaitBriefConfig | None = None
    security_scan: SecurityScanSettings | None = None
    security_scan_key_env: str | None = None
    change_classifier: ChangeClassifierSettings | None = None
    change_classifier_key_env: str | None = None
    factory_owner: str | None = None

    @property
    def issue_takers(self) -> dict[str, frozenset[str]]:
        """Shared repo (lowercased) -> the logins whose GitHub issues this Factory takes."""
        return {
            project.repo.lower(): project.github_takers
            for project in self.projects if project.shared_repo and project.github_takers
        }

    @property
    def secret_env_names(self) -> tuple[str, ...]:
        names: list[str] = []
        if self.linear is not None:
            names.append(self.linear.api_key_env)
        if self.grok is not None:
            names.extend(
                (
                    self.grok.webhook_url_env,
                    self.grok.webhook_key_env,
                    self.grok.webhook_auth_env,
                )
            )
        if self.claude is not None:
            names.extend((self.claude.fire_url_env, self.claude.fire_token_env))
        if self.wait_brief is not None:
            names.append(self.wait_brief.api_key_env)
        if self.security_scan_key_env is not None:
            names.append(self.security_scan_key_env)
        if self.change_classifier_key_env is not None:
            names.append(self.change_classifier_key_env)
        return tuple(dict.fromkeys(names))


def approvals(config: OrchConfig) -> Approvals:
    return _approvals(
        config.github_app,
        config.approver_logins,
        config.approver_gh_config_dir,
        config.approver_linear_users,
    )


def _approvals(
    github_app: GitHubApps | None,
    approver_logins: frozenset[str] | None,
    gh_config_dir: Path | None,
    approver_linear_users: frozenset[str] | None,
) -> Approvals:
    apps = github_app.apps.values() if github_app is not None else ()
    return Approvals(
        app_trust=github_app is not None and github_app.enabled,
        logins=frozenset(login.casefold() for login in approver_logins or ()),
        gh_config_dir=gh_config_dir,
        app_logins=MappingProxyType({app.bot_login.casefold(): app.bot for app in apps}),
        linear_users=approver_linear_users,
    )


def load_approvals(path: Path) -> tuple[Approvals | None, list[Finding]]:
    """The approval settings alone (#122), for a waiter whose orch.yml has
    an error elsewhere: that error must not turn the approver-profile guard
    off. None when the file or these settings do not load."""
    data, findings = _read(path)
    if data is None:
        return None, findings
    data = _without_placeholder_logins(data, False, findings)
    approver_logins = _approver_logins(data, findings)
    approver_linear_users = _approver_linear_users(data, findings)
    gh_config_dir = _absolute_path(
        data, "approver_gh_config_dir", "approver_gh_config_dir", findings
    )
    app = _github_app(data, findings)
    if findings:
        return None, findings
    return _approvals(app, approver_logins, gh_config_dir, approver_linear_users), findings


def linear_approver_findings(config: OrchConfig) -> list[Finding]:
    if config.approver_linear_users is not None or not any(
        project.linear_project_ids for project in config.projects
    ):
        return []
    return [
        Finding(
            "warning",
            "approver_linear_users is unset: no Linear go lifts a cap, and any trusted "
            "Linear user can retry a ticket or send a held PR back",
        )
    ]


def _harness_bots(trusted_logins: Mapping[str, Collection[str]]) -> dict[str, tuple[str, ...]]:
    bots = {f"{harness}-bot" for harness in HARNESSES}
    return {
        login.casefold(): tuple(sorted(bots.intersection(identities)))
        for login, identities in trusted_logins.items()
        if bots.intersection(identities)
    }


_HARNESS_APP_BOTS = frozenset({"claude-bot", "codex-bot", "cursor-bot", "gemini-bot"})
Severity = Literal["error", "warning"]


def _overlap_severity(config: OrchConfig, bots: Sequence[str]) -> Severity:
    if config.github_app is None or not config.github_app.enabled:
        return "warning"
    apps = set(config.github_app.apps)
    if any(bot in apps for bot in bots) or _HARNESS_APP_BOTS <= apps:
        return "error"
    return "warning"


def bot_approver_findings(config: OrchConfig) -> list[Finding]:
    carried = _harness_bots(config.trusted_logins)
    return [
        Finding(
            _overlap_severity(config, carried[login.casefold()]),
            f"login {login} carries harness bot {', '.join(carried[login.casefold()])} "
            "and is in approver_logins: that bot could lift its own cap",
        )
        for login in sorted(config.approver_logins or ())
        if login.casefold() in carried
    ]


def hold_approver_findings(config: OrchConfig, hold: HoldConfig | None) -> list[Finding]:
    """A hold nobody can clear here (#122): no listed approver is in approver_logins,
    or, with none set, is a trusted_logins key. A listed login this host does not
    trust, beside one it does, approves nothing here and is only a warning."""
    if hold is None:
        return []
    rule = approvals(config)
    allowed = {login.casefold() for login in rule.hold_approvers(hold, config.trusted_logins)}
    carried = _harness_bots(config.trusted_logins)
    findings: list[Finding] = []
    for login in hold.listed_approvers:
        key = "hold.approver" if login == hold.approver else "hold.approvers"
        bots = carried.get(login.casefold())
        trusted = rule.may_approve_or_trusted(login, config.trusted_logins)
        if bots and (trusted or key == "hold.approver"):
            findings.append(
                Finding(
                    _overlap_severity(config, bots),
                    f"{key} {login} carries harness bot {', '.join(bots)}: "
                    + (
                        "that bot could clear its own hold"
                        if not trusted or login.casefold() in allowed
                        else "it clears no hold here unless approver_logins names it"
                    ),
                )
            )
        elif allowed and not trusted:
            findings.append(
                Finding("warning", f"{key} {login} is not trusted to approve here and clears no hold here")
            )
    if allowed or (rule.listed and config.approver_logins is None):
        return findings
    names = (
        f"hold.approver {hold.approver} is not"
        if len(hold.listed_approvers) == 1
        else f"no login in hold.approver and hold.approvers ({', '.join(hold.listed_approvers)}) is"
    )
    where = "in approver_logins" if config.approver_logins is not None else "a trusted_logins key"
    if any(rule.may_approve_or_trusted(login, config.trusted_logins) for login in hold.listed_approvers):
        # Trusted, but its login also carries a bot.
        findings.append(Finding("error", "no listed login may clear a hold here; name one in approver_logins"))
    else:
        findings.append(Finding("error", f"{names} {where}"))
    return findings


def qa_storage_findings(
    config: OrchConfig,
    repo: str | None,
    qa: QaConfig | None,
    *,
    allow_placeholders: bool = False,
) -> list[Finding]:
    if qa is None:
        return []
    if repo is None:
        message = (
            "qa.enabled is true: pass --factory owner/name=PATH so check-config "
            "can find the project's qa_storage entry"
        )
    else:
        project = next(
            (item for item in config.projects if item.repo.lower() == repo.lower()), None
        )
        if project is not None and project.qa_storage is not None:
            return []
        message = (
            f"qa.enabled is true but {repo} has no qa_storage entry "
            "(set it under its project in orch.local.yml)"
        )
    if allow_placeholders:
        return [Finding("warning", f"accepted: {message}; qa_storage is host-local")]
    return [Finding("error", message)]


def refused_harness_findings(config: OrchConfig, factory: object) -> list[Finding]:
    """Refuse a factory.md whose builder or reviewer harness is in orch.yml refused_harnesses."""
    if not config.refused_harnesses:
        return []
    refused = set(config.refused_harnesses)
    findings: list[Finding] = []
    for role, attr in (("builder.harness", "builder_harness"), ("reviewer.harness", "reviewer_harness")):
        harness = getattr(factory, attr, None)
        if isinstance(harness, str) and harness in refused:
            findings.append(
                Finding(
                    "error",
                    f"{role} {harness!r} is listed in orch.yml refused_harnesses",
                )
            )
    return findings


def project_device_findings(config: OrchConfig, machines: MachinesConfig) -> list[Finding]:
    findings: list[Finding] = []
    for project in config.projects:
        for name in sorted(project.devices or ()):
            device = machines.device(name)
            if device is None:
                findings.append(
                    Finding(
                        "error",
                        f"projects[{project.repo}].devices names {name}, "
                        "which machines.yml does not list",
                    )
                )
            elif not device.enabled:
                findings.append(
                    Finding(
                        "warning",
                        f"projects[{project.repo}].devices names {name}, "
                        "which is disabled (enabled: false)",
                    )
                )
    return findings


def resolve_job_timeout(config: OrchConfig, repo: str) -> int:
    """Project override, then the file override, then 60 minutes."""
    wanted = repo.lower()
    project = next(
        (item for item in config.projects if item.repo.lower() == wanted),
        None,
    )
    if project is None:
        raise KeyError(repo)
    if project.job_timeout is not None:
        return project.job_timeout
    if config.job_timeout is not None:
        return config.job_timeout
    return DEFAULT_JOB_TIMEOUT_MINUTES


def trust_values(raw_yaml_text: str) -> dict[str, object] | None:
    """Return type-sensitive hold inputs, or None for unreadable YAML."""
    try:
        data = load_yaml(raw_yaml_text)
        return _trust_sections(data) if isinstance(data, dict) else None
    except (yaml.YAMLError, RecursionError):
        return None


def _known_mapping(value: object, keys: set[str]) -> bool:
    return isinstance(value, dict) and value.keys() <= keys


def _trust_sections(data: dict) -> dict[str, object]:
    projects = data.get("projects", [])
    qa = data.get("qa", {})
    if (
        data.keys() - _TOP_KEYS
        or not _known_mapping(qa, _QA_KEYS)
        or not _known_mapping(qa.get("shares_usage_with", {}), set(QA_RUNNERS))
        or not _known_mapping(data.get("job_states", {}), _JOB_STATES_KEYS)
        or not isinstance(projects, list)
    ):
        return {"unknown_schema": _typed(data)}
    values = {key: _typed(data[key]) for key in (*TRUST_KEYS, TEMPLATE_KEY) if key in data}
    entries = []
    for project in projects:
        if not _known_mapping(project, _PROJECT_KEYS):
            return {"unknown_schema": _typed(data)}
        intake = project.get("intake", {})
        storage = project.get("qa_storage", {})
        if not _known_mapping(intake, _INTAKE_KEYS) or not _known_mapping(storage, _QA_STORAGE_KEYS):
            return {"unknown_schema": _typed(data)}
        entry = {key: _typed(project[key]) for key in _PROJECT_TRUST_KEYS if key in project}
        if "intake" in project:
            entry["intake"] = {key: _typed(intake[key]) for key in _INTAKE_TRUST_KEYS if key in intake}
        entries.append(entry)
    values["projects"] = entries
    return values


def trust_changed(base_text: str | None, head_text: str | None) -> bool | None:
    if base_text is None or head_text is None:
        present = head_text if base_text is None else base_text
        return True if present is not None and trust_values(present) is not None else None
    base = trust_values(base_text)
    head = trust_values(head_text)
    if base is None or head is None:
        return None
    return "unknown_schema" in base or "unknown_schema" in head or base != head


def load_orch_yml(
    path: Path,
    *,
    allow_placeholders: bool = False,
    overlay: bool = True,
    allow_template: bool = False,
) -> tuple[OrchConfig | None, list[Finding]]:
    data, findings = _read(path, overlay=overlay, allow_template=allow_template)
    if data is None:
        return None, findings
    return _validate(data, allow_placeholders=allow_placeholders)


class ProjectPins:
    """A broken orch.yml keeps the last good pins, or None before any, so it never drops a pin (#1172)."""

    def __init__(self, path: Path):
        self.path = path
        self.last: dict[str, frozenset[str]] | None = None
        self._refused: frozenset[str] = frozenset()

    def __call__(self) -> dict[str, frozenset[str]] | None:
        if not self.path.exists():
            self._refused = frozenset()
            return {}
        config, findings = load_orch_yml(self.path, allow_placeholders=True)
        if config is not None and not any(item.severity == "error" for item in findings):
            self.last = {
                project.repo.lower(): project.devices
                for project in config.projects
                if project.devices is not None
            }
            self._refused = config.refused_harnesses
        return self.last

    def refused_harnesses(self) -> frozenset[str]:
        return self._refused


def _read(path: Path, *, overlay: bool = True, allow_template: bool = False) -> tuple[dict | None, list[Finding]]:
    if not path.is_file():
        return None, [Finding("error", "file not found")]
    text = path.read_text(encoding="utf-8")
    try:
        data = load_yaml(text)
    except yaml.YAMLError as exc:
        text = " ".join(line.strip() for line in str(exc).splitlines() if line.strip())
        return None, [Finding("error", f"invalid YAML: {text or 'invalid YAML'}")]
    if not isinstance(data, dict):
        return None, [Finding("error", "orch.yml must be a mapping")]
    findings = template_findings(path, data, allowed=allow_template)
    if findings:
        return None, findings
    if overlay:
        data, findings = apply_overlay(path, data)
        if data is None:
            return None, findings
    return data, []


def _validate(
    data: dict,
    *,
    allow_placeholders: bool,
) -> tuple[OrchConfig | None, list[Finding]]:
    findings: list[Finding] = []
    for key in sorted(data, key=lambda item: str(item)):
        if key not in _TOP_KEYS:
            findings.append(Finding("error", f"unknown field {str(key)!r}"))

    data = _without_placeholder_logins(data, allow_placeholders, findings)
    poll_seconds = _poll_seconds(data, findings)
    job_timeout = _timeout(data.get("job_timeout", None), "job_timeout", "job_timeout" in data, findings)
    projects = _projects(
        data,
        findings,
        allow_placeholders=allow_placeholders,
    )
    linear = _linear(data, findings)
    grok = _grok(data, findings)
    wait_brief = _wait_brief(data, findings)
    security_scan, security_scan_key_env = _security_scan(data, findings)
    change_classifier, change_classifier_key_env = _change_classifier(data, findings)
    driver = _driver(data, findings)
    claude = _claude(data, findings)
    if driver == "claude" and data.get("claude") is None:
        findings.append(Finding("error", "driver: claude requires a claude block"))
    trusted_logins = _trusted_logins(data, findings)
    trusted_linear_users = _trusted_linear_users(data, findings)
    dashboard = parse_dashboard(data.get("dashboard"), findings)
    linear_webhook = _linear_webhook(data, findings)
    job_states = _job_states(data, findings)
    refused_harnesses = _refused_harnesses(data, findings)
    approver_logins = _approver_logins(data, findings)
    approver_linear_users = _approver_linear_users(data, findings)
    for author in sorted(approver_linear_users or ()):
        if author not in trusted_linear_users:
            findings.append(
                Finding(
                    "error",
                    f"approver_linear_users {author.removeprefix('linear:')} "
                    "is not a trusted_linear_users key",
                )
            )
    approver_gh_config_dir = _absolute_path(
        data, "approver_gh_config_dir", "approver_gh_config_dir", findings
    )
    github_app = _github_app(data, findings)
    poller_reads_app = _poller_reads_app(data, github_app, findings)
    qa = _qa(data, findings)
    cap = _finish_line_cap(data, "", findings)
    if cap is not None and projects is not None:
        projects = tuple(replace(project, local_finish_line_cap=cap) for project in projects)
    factory_owner = _factory_owner(data, projects, findings)
    if github_app is not None and github_app.enabled:
        _app_switch(github_app, approver_logins, trusted_logins, projects, findings)
    if (
        "linear_webhook" in data
        and projects is not None
        and not any(project.linear_project_ids for project in projects)
    ):
        findings.append(
            Finding(
                "error",
                "linear_webhook requires a project with linear_project_id",
            )
        )
    if (
        projects is not None
        and any(project.linear_project_ids for project in projects)
        and linear is None
        and "linear" not in data
    ):
        findings.append(
            Finding("error", "linear.api_key_env is required for Linear projects")
        )

    if any(item.severity == "error" for item in findings):
        return None, findings
    assert poll_seconds is not None
    assert projects is not None
    return (
        OrchConfig(
            poll_seconds=poll_seconds,
            projects=projects,
            job_timeout=job_timeout,
            linear=linear,
            grok=grok,
            driver=driver,
            claude=claude,
            trusted_logins=MappingProxyType(trusted_logins),
            trusted_linear_users=MappingProxyType(trusted_linear_users),
            dashboard=dashboard or DashboardConfig(),
            linear_webhook=linear_webhook,
            job_states=job_states or JobStateConfig(),
            refused_harnesses=refused_harnesses,
            github_app=github_app,
            poller_reads_app=poller_reads_app,
            approver_logins=approver_logins,
            approver_linear_users=approver_linear_users,
            approver_gh_config_dir=approver_gh_config_dir,
            qa=qa,
            wait_brief=wait_brief,
            security_scan=security_scan,
            security_scan_key_env=security_scan_key_env,
            change_classifier=change_classifier,
            change_classifier_key_env=change_classifier_key_env,
            factory_owner=factory_owner,
        ),
        findings,
    )


def _refused_harnesses(data: dict, findings: list[Finding]) -> tuple[str, ...]:
    value = data.get("refused_harnesses")
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        findings.append(Finding("error", "refused_harnesses must be a list of harness names"))
        return ()
    for item in value:
        if item not in HARNESSES:
            findings.append(
                Finding(
                    "error",
                    f"refused_harnesses has unknown harness {item!r}; "
                    f"expected one of {', '.join(HARNESSES)}",
                )
            )
    if len(set(value)) != len(value):
        findings.append(Finding("error", "refused_harnesses lists a harness twice"))
    return tuple(value)


def _poll_seconds(data: dict, findings: list[Finding]) -> int | None:
    if "poll_seconds" not in data:
        findings.append(Finding("error", "missing required field 'poll_seconds'"))
        return None
    value = data["poll_seconds"]
    if not is_strict_int(value) or value not in POLL_SECONDS_ALLOWED:
        allowed = " or ".join(str(item) for item in POLL_SECONDS_ALLOWED)
        findings.append(Finding("error", f"poll_seconds must be {allowed}"))
        return None
    return int(value)


def _timeout(
    value: object,
    field: str,
    present: bool,
    findings: list[Finding],
) -> int | None:
    if not present:
        return None
    if not is_strict_int(value) or value < 1:
        findings.append(
            Finding("error", f"{field} must be a positive integer (minutes)")
        )
        return None
    return int(value)


def _projects(
    data: dict,
    findings: list[Finding],
    *,
    allow_placeholders: bool,
) -> tuple[Project, ...] | None:
    if "projects" not in data:
        findings.append(Finding("error", "missing required field 'projects'"))
        return None
    value = data["projects"]
    if not isinstance(value, list) or not value:
        findings.append(Finding("error", "projects must list at least one repo"))
        return None
    projects: list[Project] = []
    seen: set[str] = set()
    seen_linear: set[str] = set()
    ok = True
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            findings.append(Finding("error", f"projects[{index}] must be a mapping"))
            ok = False
            continue
        for key in sorted(item, key=lambda entry: str(entry)):
            if key not in _PROJECT_KEYS:
                findings.append(
                    Finding("error", f"unknown field 'projects[{index}].{key}'")
                )
                ok = False
        repo = item.get("repo")
        if not isinstance(repo, str) or _REPO.fullmatch(repo) is None:
            findings.append(Finding("error", f"projects[{index}].repo must be owner/name"))
            ok = False
            continue
        if "REPLACE_WITH_" in repo:
            if not allow_placeholders:
                findings.append(Finding("error", f"projects[{index}].repo must be a real repo"))
                ok = False
                continue
            findings.append(Finding("warning", f"accepted placeholder projects[{index}].repo"))
        identity = repo.lower()
        if identity in seen:
            findings.append(Finding("error", f"duplicate project {repo!r}"))
            ok = False
        seen.add(identity)
        timeout = _timeout(
            item.get("job_timeout"),
            f"projects[{index}].job_timeout",
            "job_timeout" in item,
            findings,
        )
        if "job_timeout" in item and timeout is None:
            ok = False
            continue
        factory_ref = item.get("factory_ref")
        if factory_ref is not None and (
            not isinstance(factory_ref, str)
            or not factory_ref.strip()
            or len(factory_ref) > 255
        ):
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].factory_ref must be a branch or ref",
                )
            )
            ok = False
            continue
        linear_project_ids = _linear_project_ids(
            item, index, seen_linear, allow_placeholders, findings
        )
        if linear_project_ids is None:
            ok = False
            continue
        grok_bot = item.get("grok_bot", "grok-bot")
        if not isinstance(grok_bot, str) or _TOKEN.fullmatch(grok_bot) is None:
            findings.append(
                Finding("error", f"projects[{index}].grok_bot must be a bot name")
            )
            ok = False
            continue
        linear_ready = item.get("linear_ready_for_review", False)
        if not isinstance(linear_ready, bool):
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].linear_ready_for_review must be true or false",
                )
            )
            ok = False
            continue
        if linear_ready and not linear_project_ids:
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].linear_ready_for_review requires linear_project_id",
                )
            )
            ok = False
            continue
        handoff_states = item.get("linear_handoff_states", list(DEFAULT_LINEAR_HANDOFF_STATES))
        if not (
            isinstance(handoff_states, list)
            and handoff_states
            and all(isinstance(name, str) and name.strip() for name in handoff_states)
        ):
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].linear_handoff_states must be a list of Linear state names",
                )
            )
            ok = False
            continue
        if "linear_handoff_states" in item and not linear_project_ids:
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].linear_handoff_states requires linear_project_id",
                )
            )
            ok = False
            continue
        rework_states = item.get("linear_rework_states", [])
        if not (
            isinstance(rework_states, list)
            and all(isinstance(name, str) and name.strip() for name in rework_states)
        ):
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].linear_rework_states must be a list of Linear state names",
                )
            )
            ok = False
            continue
        if "linear_rework_states" in item and not linear_project_ids:
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].linear_rework_states requires linear_project_id",
                )
            )
            ok = False
            continue
        overlap = sorted(set(rework_states) & set(handoff_states))
        if overlap:
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].linear_rework_states names a handoff state: "
                    + ", ".join(overlap),
                )
            )
            ok = False
            continue
        ready_starts_review = item.get("ready_starts_review", False)
        if not isinstance(ready_starts_review, bool):
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].ready_starts_review must be true or false",
                )
            )
            ok = False
            continue
        intake = None
        if "intake" in item:
            intake = _intake(item["intake"], index, linear_project_ids, findings)
            if intake is None:
                ok = False
                continue
        driver_inbox = None
        if "driver_inbox" in item:
            value = item["driver_inbox"]
            match = _ISSUE_REF.fullmatch(value) if isinstance(value, str) else None
            if match is None:
                findings.append(
                    Finding(
                        "error",
                        f"projects[{index}].driver_inbox must be owner/name#<issue number>",
                    )
                )
                ok = False
                continue
            driver_inbox = DriverInbox(match.group(1), int(match.group(2)))
        grok_webhook = item.get("grok_webhook", True)
        if not isinstance(grok_webhook, bool):
            findings.append(
                Finding("error", f"projects[{index}].grok_webhook must be true or false")
            )
            ok = False
            continue
        if not grok_webhook and driver_inbox is None:
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].grok_webhook: false requires driver_inbox,"
                    " or its wakes go nowhere",
                )
            )
            ok = False
            continue
        shared_repo = item.get("shared_repo", False)
        if not isinstance(shared_repo, bool):
            findings.append(
                Finding("error", f"projects[{index}].shared_repo must be true or false")
            )
            ok = False
            continue
        problems = len(findings)
        cap = _finish_line_cap(item, f"projects[{index}].", findings)
        if len(findings) > problems:
            ok = False
            continue
        qa_storage = None
        if "qa_storage" in item:
            qa_storage = _qa_storage(item["qa_storage"], f"projects[{index}].qa_storage", findings)
            if qa_storage is None:
                ok = False
                continue
        devices = None
        if "devices" in item:
            names = item["devices"]
            if not (
                isinstance(names, list)
                and names
                and all(isinstance(name, str) and name.strip() for name in names)
            ):
                findings.append(
                    Finding(
                        "error",
                        f"projects[{index}].devices must be a non-empty list of device names",
                    )
                )
                ok = False
                continue
            devices = frozenset(names)
        projects.append(
            Project(
                repo=repo,
                job_timeout=timeout,
                factory_ref=factory_ref,
                linear_project_ids=linear_project_ids,
                grok_bot=grok_bot,
                linear_ready_for_review=linear_ready,
                linear_handoff_states=tuple(handoff_states),
                linear_rework_states=tuple(rework_states),
                ready_starts_review=ready_starts_review,
                intake=intake,
                driver_inbox=driver_inbox,
                grok_webhook=grok_webhook,
                qa_storage=qa_storage,
                devices=devices,
                shared_repo=shared_repo,
                local_finish_line_cap=cap,
            )
        )
    if not ok:
        return None
    shared = {project.repo.lower() for project in projects if project.shared_repo}
    for index, project in enumerate(projects):
        if (missing := _missing_assignees(project)) is not None:
            findings.append(
                Finding("error", f"projects[{index}] has shared_repo: true; set {missing}")
            )
            ok = False
        inbox = project.driver_inbox
        if inbox is not None and inbox.repo.lower() not in seen:
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].driver_inbox repo {inbox.repo} is not a configured project",
                )
            )
            ok = False
        if inbox is not None and (project.shared_repo or inbox.repo.lower() in shared):
            findings.append(
                Finding(
                    "error",
                    f"projects[{index}].driver_inbox cannot be used with shared_repo: true;"
                    " every Factory of that repo would write to the same issue",
                )
            )
            ok = False
    shares = [p.intake.capacity_share for p in projects if p.intake and p.intake.capacity_share]
    if sum(shares) > 1:
        findings.append(Finding("error", f"intake capacity_share values sum to {sum(shares):g}, more than 1"))
        ok = False
    if not ok:
        return None
    return tuple(projects)


def _missing_assignees(project: Project) -> str | None:
    """The assignee setting a shared repo still needs, or None."""
    if not project.shared_repo:
        return None
    if project.linear_project_ids:
        unmapped = sorted(item for item in project.linear_project_ids if not project.linear_takers(item))
        return f"intake.linear_assignees for {', '.join(unmapped)}" if unmapped else None
    if not project.github_takers:
        return "intake.github_assignees"
    return None


def _linear_project_ids(
    item: dict,
    index: int,
    seen_linear: set[str],
    allow_placeholders: bool,
    findings: list[Finding],
) -> frozenset[str] | None:
    where = f"projects[{index}]"
    if "linear_project_id" in item and "linear_project_ids" in item:
        findings.append(
            Finding("error", f"{where} sets both linear_project_id and linear_project_ids")
        )
        return None
    if "linear_project_ids" in item:
        key = "linear_project_ids"
        raw = item[key]
        if not isinstance(raw, list) or not raw:
            findings.append(
                Finding("error", f"{where}.{key} must be a non-empty list of project ids")
            )
            return None
    else:
        key = "linear_project_id"
        single = item.get(key)
        raw = [] if single is None else [single]
    ids: set[str] = set()
    for value in raw:
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 200
            or (value.startswith("REPLACE_WITH_") and not allow_placeholders)
        ):
            findings.append(Finding("error", f"{where}.{key} must be a project id"))
            return None
        if value.startswith("REPLACE_WITH_"):
            findings.append(Finding("warning", f"accepted placeholder {where}.{key}"))
        if value in ids:
            findings.append(Finding("error", f"{where}.{key} names {value!r} twice"))
            return None
        ids.add(value)
    ok = True
    for value in sorted(ids):
        if value in seen_linear:
            findings.append(Finding("error", f"duplicate Linear project {value!r}"))
            ok = False
    seen_linear.update(ids)
    return frozenset(ids) if ok else None


def _intake(
    value: object,
    index: int,
    linear_project_ids: frozenset[str],
    findings: list[Finding],
) -> Intake | None:
    where = f"projects[{index}].intake"
    linear = bool(linear_project_ids)
    if value is None:
        value = {}
    if not isinstance(value, dict):
        findings.append(Finding("error", f"{where} must be a mapping"))
        return None
    ok = True
    for key in sorted(value, key=str):
        if key not in _INTAKE_KEYS:
            findings.append(Finding("error", f"unknown field '{where}.{key}'"))
            ok = False
    label = value.get("label")
    state = value.get("linear_state")
    natural_label: str | None = None
    natural_state: str | None = None
    if linear:
        if "label" in value:
            findings.append(
                Finding("error", f"{where}.label is for GitHub projects; a Linear project names linear_state")
            )
            ok = False
        if "natural_label" in value:
            findings.append(
                Finding(
                    "error",
                    f"{where}.natural_label is for GitHub projects; a Linear project names natural_linear_state",
                )
            )
            ok = False
        if not isinstance(state, str) or _LINEAR_STATE.fullmatch(state) is None:
            findings.append(
                Finding("error", f"{where}.linear_state must name the Linear workflow state")
            )
            ok = False
        if "natural_linear_state" in value:
            raw_natural_state = value["natural_linear_state"]
            if not isinstance(raw_natural_state, str) or _LINEAR_STATE.fullmatch(raw_natural_state) is None:
                findings.append(
                    Finding(
                        "error",
                        f"{where}.natural_linear_state must name a Linear workflow state",
                    )
                )
                ok = False
            elif isinstance(state, str) and raw_natural_state.casefold() == state.casefold():
                findings.append(
                    Finding(
                        "error",
                        f"{where}.natural_linear_state must differ from {where}.linear_state",
                    )
                )
                ok = False
            else:
                natural_state = raw_natural_state
    else:
        if "linear_state" in value:
            findings.append(Finding("error", f"{where}.linear_state needs linear_project_id"))
            ok = False
        if "natural_linear_state" in value:
            findings.append(
                Finding("error", f"{where}.natural_linear_state needs linear_project_id")
            )
            ok = False
        if label is None:
            label = DEFAULT_INTAKE_LABEL
        if not isinstance(label, str) or _LABEL.fullmatch(label) is None:
            findings.append(Finding("error", f"{where}.label must be a GitHub label name"))
            ok = False
        if "natural_label" in value:
            raw_natural_label = value["natural_label"]
            if raw_natural_label is None:
                raw_natural_label = DEFAULT_NATURAL_INTAKE_LABEL
            if not isinstance(raw_natural_label, str) or _LABEL.fullmatch(raw_natural_label) is None:
                findings.append(
                    Finding("error", f"{where}.natural_label must be a GitHub label name")
                )
                ok = False
            elif isinstance(label, str) and raw_natural_label.casefold() == label.casefold():
                findings.append(
                    Finding("error", f"{where}.natural_label must differ from {where}.label")
                )
                ok = False
            else:
                natural_label = raw_natural_label
    trusted: frozenset[str] | None = None
    if "trusted" in value:
        raw = value["trusted"]
        if not isinstance(raw, list) or not raw or not all(
            isinstance(entry, str) and _TRUSTED_ID.fullmatch(entry) for entry in raw
        ):
            findings.append(
                Finding("error", f"{where}.trusted must be a list of logins or Linear user ids")
            )
            ok = False
        else:
            trusted = frozenset(raw)
    priority_labels: tuple[str, ...] = ()
    if "priority_labels" in value:
        raw = value["priority_labels"]
        if not isinstance(raw, list) or not all(
            isinstance(entry, str) and _LABEL.fullmatch(entry) for entry in raw
        ):
            findings.append(Finding("error", f"{where}.priority_labels must be a list of label names"))
            ok = False
        else:
            seen: set[str] = set()
            for entry in raw:
                if entry.lower() in seen:
                    findings.append(Finding("error", f"{where}.priority_labels names {entry.lower()} twice"))
                    ok = False
                seen.add(entry.lower())
            priority_labels = tuple(raw)
    from_linear = value.get("priority_from_linear", False)
    critical_path = value.get("critical_path_order", True)
    for key, setting in (("priority_from_linear", from_linear), ("critical_path_order", critical_path)):
        if not isinstance(setting, bool):
            findings.append(Finding("error", f"{where}.{key} must be true or false"))
            ok = False
    if from_linear is True and not linear:
        findings.append(Finding("error", f"{where}.priority_from_linear requires linear_project_id"))
        ok = False
    share = value.get("capacity_share")
    if share is not None and (
        isinstance(share, bool) or not isinstance(share, (int, float)) or not 0 <= share <= 1
    ):
        findings.append(Finding("error", f"{where}.capacity_share must be a number from 0 to 1"))
        ok = False
    assignees: Mapping[str, frozenset[str]] = MappingProxyType({})
    if "linear_assignees" in value:
        parsed = _linear_assignees(value["linear_assignees"], where, linear_project_ids, findings)
        if parsed is None:
            ok = False
        else:
            assignees = parsed
    github_assignees: frozenset[str] = frozenset()
    if "github_assignees" in value:
        raw = value["github_assignees"]
        if linear:
            findings.append(
                Finding(
                    "error",
                    f"{where}.github_assignees is for GitHub projects; a Linear project names linear_assignees",
                )
            )
            ok = False
        elif not isinstance(raw, list) or not raw or not all(
            isinstance(entry, str) and _USER_LOGIN.fullmatch(entry) and not entry.startswith("REPLACE_WITH_")
            for entry in raw
        ):
            findings.append(
                Finding("error", f"{where}.github_assignees must be a non-empty list of GitHub logins")
            )
            ok = False
        else:
            github_assignees = frozenset(entry.lower() for entry in raw)
    base_branches: Mapping[str, str] = MappingProxyType({})
    if "base_branches" in value:
        branches = _base_branches(value["base_branches"], where, linear_project_ids, findings)
        if branches is None:
            ok = False
        else:
            base_branches = branches
    if not ok:
        return None
    return Intake(
        label=None if linear else label,
        linear_state=state if linear else None,
        natural_label=None if linear else natural_label,
        natural_linear_state=natural_state if linear else None,
        trusted=trusted,
        priority_labels=priority_labels,
        priority_from_linear=from_linear,
        critical_path_order=critical_path,
        capacity_share=None if share is None else float(share),
        linear_assignees=assignees,
        github_assignees=github_assignees,
        base_branches=base_branches,
    )


def _linear_assignees(
    value: object,
    where: str,
    linear_project_ids: frozenset[str],
    findings: list[Finding],
) -> Mapping[str, frozenset[str]] | None:
    if not linear_project_ids:
        findings.append(Finding("error", f"{where}.linear_assignees needs linear_project_id"))
        return None
    if not isinstance(value, dict) or not value:
        findings.append(Finding("error", f"{where}.linear_assignees must be a non-empty mapping"))
        return None
    result: dict[str, frozenset[str]] = {}
    ok = True
    for project_id, users in value.items():
        if project_id not in linear_project_ids:
            findings.append(
                Finding("error", f"{where}.linear_assignees names a project this entry does not watch")
            )
            ok = False
        elif not isinstance(users, list) or not users or not all(
            isinstance(user, str) and _LINEAR_USER_ID.fullmatch(user) for user in users
        ):
            findings.append(
                Finding(
                    "error",
                    f"{where}.linear_assignees.{project_id} must be a non-empty list of Linear user ids",
                )
            )
            ok = False
        else:
            result[project_id] = frozenset(users)
    return MappingProxyType(result) if ok else None


def _base_branches(
    value: object,
    where: str,
    linear_project_ids: frozenset[str],
    findings: list[Finding],
) -> Mapping[str, str] | None:
    if not linear_project_ids:
        findings.append(Finding("error", f"{where}.base_branches needs linear_project_id"))
        return None
    if not isinstance(value, dict) or not value:
        findings.append(Finding("error", f"{where}.base_branches must be a non-empty mapping"))
        return None
    result: dict[str, str] = {}
    ok = True
    for project_id, branch in value.items():
        if project_id not in linear_project_ids:
            findings.append(
                Finding("error", f"{where}.base_branches names a project this entry does not watch")
            )
            ok = False
        elif not _plain_branch(branch):
            findings.append(
                Finding("error", f"{where}.base_branches must map each project to a plain branch name")
            )
            ok = False
        else:
            result[project_id] = branch
    return MappingProxyType(result) if ok else None


def _plain_branch(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return bool(plain_branch(value))
    except RemoteError:
        return False


def _linear(data: dict, findings: list[Finding]) -> LinearConfig | None:
    value = data.get("linear")
    if value is None:
        return None
    if not isinstance(value, dict):
        findings.append(Finding("error", "linear must be a mapping"))
        return None
    _unknown_keys(value, {"api_key_env"}, "linear", findings)
    name = _env_name(value.get("api_key_env"), "linear.api_key_env", findings)
    return LinearConfig(name) if name is not None else None


def parse_bind(value: object) -> tuple[str, int] | None:
    """`127.0.0.1:8787` or `[::1]:8787`: an IP literal and a port 1-65535."""
    if not isinstance(value, str):
        return None
    match = _BIND.fullmatch(value)
    if match is None:
        return None
    host = match.group("v6") or match.group("v4")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if (address.version == 6) != (match.group("v6") is not None):
        return None
    port = int(match.group("port"))
    if not 1 <= port <= 65535:
        return None
    return str(address), port


def _linear_webhook(
    data: dict,
    findings: list[Finding],
) -> LinearWebhookConfig | None:
    if "linear_webhook" not in data:
        return None
    value = data["linear_webhook"]
    if not isinstance(value, dict):
        findings.append(Finding("error", "linear_webhook must be a mapping"))
        return None
    start = len(findings)
    _unknown_keys(value, _LINEAR_WEBHOOK_KEYS, "linear_webhook", findings)
    bind = parse_bind(value.get("bind"))
    if bind is None:
        findings.append(
            Finding("error", "linear_webhook.bind must be host:port")
        )
    secret = value.get("secret_file")
    secret_file: Path | None = None
    if isinstance(secret, str) and secret.strip():
        candidate = Path(secret).expanduser()
        if candidate.is_absolute():
            secret_file = candidate
    if secret_file is None:
        findings.append(
            Finding("error", "linear_webhook.secret_file must be an absolute path")
        )
    path = value.get("path", DEFAULT_LINEAR_WEBHOOK_PATH)
    if not isinstance(path, str) or _URL_PATH.fullmatch(path) is None:
        findings.append(
            Finding("error", "linear_webhook.path must be an absolute URL path")
        )
    reconcile = value.get("reconcile_seconds", DEFAULT_LINEAR_RECONCILE_SECONDS)
    if (
        not is_strict_int(reconcile)
        or not LINEAR_RECONCILE_MIN_SECONDS
        <= reconcile
        <= LINEAR_RECONCILE_MAX_SECONDS
    ):
        findings.append(
            Finding(
                "error",
                "linear_webhook.reconcile_seconds must be an integer "
                f"from {LINEAR_RECONCILE_MIN_SECONDS} to "
                f"{LINEAR_RECONCILE_MAX_SECONDS}",
            )
        )
    alert = value.get("tunnel_alert_minutes", DEFAULT_TUNNEL_ALERT_MINUTES)
    if not is_strict_int(alert) or alert < 1:
        findings.append(
            Finding("error", "linear_webhook.tunnel_alert_minutes must be a positive integer")
        )
    public_url = value.get("public_url")
    if public_url is not None and not _public_url_ok(public_url, path):
        findings.append(
            Finding(
                "error",
                "linear_webhook.public_url must be an https URL whose path is "
                "linear_webhook.path",
            )
        )
    if len(findings) > start or bind is None or secret_file is None:
        return None
    return LinearWebhookConfig(
        host=bind[0],
        port=bind[1],
        secret_file=secret_file,
        path=str(path),
        reconcile_seconds=int(reconcile),
        public_url=public_url,
        tunnel_alert_minutes=int(alert),
    )


def _public_url_ok(url: object, path: object) -> bool:
    if not isinstance(url, str) or _PUBLIC_URL.fullmatch(url) is None or not _https_url(url):
        return False
    return urlsplit(url).path == path


def _qa(data: dict, findings: list[Finding]) -> QaWorkerConfig:
    if "qa" not in data:
        return QaWorkerConfig()
    value = data["qa"]
    if not isinstance(value, dict):
        findings.append(Finding("error", "qa must be a mapping"))
        return QaWorkerConfig()
    _unknown_keys(value, _QA_KEYS, "qa", findings)
    lanes = value.get("max_cloud_lanes", DEFAULT_MAX_CLOUD_LANES)
    if not is_strict_int(lanes) or lanes < 1:
        findings.append(Finding("error", "qa.max_cloud_lanes must be an integer of at least 1"))
        return QaWorkerConfig()
    shares = value.get("shares_usage_with", {})
    if not isinstance(shares, dict):
        findings.append(Finding("error", "qa.shares_usage_with must be a mapping"))
        return QaWorkerConfig()
    for runner, recipient in shares.items():
        if runner not in QA_RUNNERS:
            findings.append(
                Finding(
                    "error",
                    f"qa.shares_usage_with has unknown runner {runner!r}; expected one of {', '.join(QA_RUNNERS)}",
                )
            )
        elif recipient not in HARNESSES:
            findings.append(
                Finding(
                    "error",
                    f"qa.shares_usage_with.{runner} has unknown harness {recipient!r}; "
                    f"expected one of {', '.join(HARNESSES)}",
                )
            )
    return QaWorkerConfig(max_cloud_lanes=int(lanes), shares_usage_with=MappingProxyType(dict(shares)))


def _job_states(data: dict, findings: list[Finding]) -> JobStateConfig | None:
    """job_states (#75): when a running job counts as stale, how long a
    claimed job that was never started waits before the poller requeues it,
    and how long a device stays unreachable before its running jobs are lost.
    Whole minutes, at least 1; the stale threshold must stay above `orch job
    run`'s heartbeat (15 seconds by default, an override at most 30)."""
    if "job_states" not in data:
        return None
    value = data["job_states"]
    if not isinstance(value, dict):
        findings.append(Finding("error", "job_states must be a mapping"))
        return None
    start = len(findings)
    _unknown_keys(value, _JOB_STATES_KEYS, "job_states", findings)
    minutes: dict[str, int] = {}
    for key, default in (
        ("stale_minutes", DEFAULT_STALE_MINUTES),
        ("release_claimed_minutes", DEFAULT_RELEASE_CLAIMED_MINUTES),
        ("unreachable_lost_minutes", DEFAULT_UNREACHABLE_LOST_MINUTES),
        ("driver_wake_minutes", DEFAULT_DRIVER_WAKE_MINUTES),
    ):
        item = value.get(key, default)
        if not is_strict_int(item) or item < 1:
            findings.append(
                Finding("error", f"job_states.{key} must be a positive integer (minutes)")
            )
            continue
        minutes[key] = int(item)
    if len(findings) > start:
        return None
    return JobStateConfig(
        stale_seconds=minutes["stale_minutes"] * 60.0,
        release_claimed_seconds=minutes["release_claimed_minutes"] * 60.0,
        unreachable_lost_seconds=minutes["unreachable_lost_minutes"] * 60.0,
        driver_wake_seconds=minutes["driver_wake_minutes"] * 60.0,
    )


def _finish_line_cap(data: dict, prefix: str, findings: list[Finding]) -> str | None:
    """local_finish_line_cap at the top level or on a project. Either one caps the project."""
    if "local_finish_line_cap" not in data:
        return None
    if data["local_finish_line_cap"] != READY_FOR_REVIEW:
        findings.append(Finding("error", f"{prefix}local_finish_line_cap must be {READY_FOR_REVIEW}"))
        return None
    return READY_FOR_REVIEW


def _factory_owner(
    data: dict, projects: tuple[Project, ...] | None, findings: list[Finding]
) -> str | None:
    """The slug that marks this Factory's tickets and PRs in a shared repo."""
    value = data.get("factory_owner")
    if "factory_owner" in data and (
        not isinstance(value, str) or OWNER_SLUG.fullmatch(value) is None or value == NO_OWNER
    ):
        findings.append(
            Finding(
                "error",
                "factory_owner must be 1 to 31 lowercase letters, digits or dashes,"
                f" and not {NO_OWNER!r}",
            )
        )
        return None
    if value is None:
        for project in projects or ():
            if project.shared_repo:
                findings.append(
                    Finding("error", f"{project.repo} has shared_repo: true; set factory_owner")
                )
    return value


def _approver_logins(data: dict, findings: list[Finding]) -> frozenset[str] | None:
    """GitHub user logins whose approvals count: once set, nobody else's do.
    An app's [bot] login can never approve."""
    if "approver_logins" not in data:
        return None
    value = data["approver_logins"]
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and _USER_LOGIN.fullmatch(item) for item in value)
    ):
        findings.append(
            Finding("error", "approver_logins must list GitHub user logins (no [bot] logins)")
        )
        return None
    return frozenset(value)


def _approver_linear_users(data: dict, findings: list[Finding]) -> frozenset[str] | None:
    if "approver_linear_users" not in data:
        return None
    value = data["approver_linear_users"]
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item.strip() for item in value)
    ):
        findings.append(
            Finding("error", "approver_linear_users must list stable Linear user ids")
        )
        return None
    return frozenset(f"linear:{item}" for item in value)


def _absolute_path(
    data: Mapping[str, object],
    key: str,
    where: str,
    findings: list[Finding],
) -> Path | None:
    """An absolute path, never opened. No ~: it would expand to whichever
    user reads the file."""
    if key not in data:
        return None
    value = data[key]
    if isinstance(value, str) and Path(value).is_absolute():
        return Path(value)
    findings.append(Finding("error", f"{where} must be an absolute path"))
    return None


def _github_app(data: dict, findings: list[Finding]) -> GitHubApps | None:
    if "github_app" not in data:
        return None
    value = data["github_app"]
    if not isinstance(value, dict):
        findings.append(Finding("error", "github_app must be a mapping"))
        return None
    start = len(findings)
    for key in _MOVED_APP_KEYS:
        if key in value:
            findings.append(
                Finding("error", f"github_app.{key} moved to github_app.apps.<bot>.{key} (#170)")
            )
    _unknown_keys(
        {key: item for key, item in value.items() if key not in _MOVED_APP_KEYS},
        _GITHUB_APP_KEYS,
        "github_app",
        findings,
    )
    enabled = value.get("enabled", False)
    if not isinstance(enabled, bool):
        findings.append(Finding("error", "github_app.enabled must be true or false"))
    entries = value.get("apps")
    if not isinstance(entries, dict) or not entries:
        findings.append(
            Finding("error", f"github_app.apps must map bots ({', '.join(APP_BOTS)}) to their Apps")
        )
        return None
    apps: dict[str, GitHubApp] = {}
    for bot in sorted(entries, key=lambda item: str(item)):
        if bot not in APP_BOTS:
            findings.append(Finding("error", f"unknown field 'github_app.apps.{bot}'"))
            continue
        app = _one_app(bot, entries[bot], findings)
        if app is not None:
            apps[bot] = app
    for field_name in ("bot_login", "app_id"):
        seen: dict[object, str] = {}
        for bot, app in apps.items():
            key = getattr(app, field_name)
            key = key.casefold() if isinstance(key, str) else key
            if key in seen:
                findings.append(
                    Finding(
                        "error",
                        f"github_app.apps.{seen[key]} and github_app.apps.{bot} "
                        f"share {field_name}; each bot needs its own App",
                    )
                )
            seen.setdefault(key, bot)
    default_app = value.get("default_app")
    if "default_app" in value:
        if not isinstance(default_app, str) or default_app not in apps:
            findings.append(
                Finding(
                    "error",
                    "github_app.default_app must name a bot configured under github_app.apps",
                )
            )
    if len(findings) > start:
        return None
    return GitHubApps(apps=MappingProxyType(apps), enabled=enabled, default_app=default_app)


def _poller_reads_app(
    data: dict, github_app: GitHubApps | None, findings: list[Finding]
) -> str | None:
    if "poller_reads_app" not in data:
        return None
    bot = data["poller_reads_app"]
    if not isinstance(bot, str):
        findings.append(Finding("error", "poller_reads_app must be a bot name"))
        return None
    if bot not in APP_BOTS:
        findings.append(
            Finding("error", f"poller_reads_app {bot} is not a bot ({', '.join(APP_BOTS)})")
        )
        return None
    github_app_failed = "github_app" in data and github_app is None
    if github_app_failed:
        return None
    if github_app is None or bot not in github_app.apps:
        findings.append(Finding("error", f"poller_reads_app {bot} has no github_app.apps.{bot}"))
        return None
    return bot


def _one_app(bot: str, value: object, findings: list[Finding]) -> GitHubApp | None:
    where = f"github_app.apps.{bot}"
    if not isinstance(value, dict):
        findings.append(Finding("error", f"{where} must be a mapping"))
        return None
    start = len(findings)
    _unknown_keys(value, _APP_KEYS, where, findings)
    bot_login = value.get("bot_login")
    if bot_login is None:
        findings.append(Finding("error", f"{where}.bot_login is required"))
    elif not isinstance(bot_login, str) or _BOT_LOGIN.fullmatch(bot_login) is None:
        findings.append(Finding("error", f"{where}.bot_login must be an app login, <name>[bot]"))
    app_id = value.get("app_id")
    if not is_strict_int(app_id) or app_id < 1:
        findings.append(Finding("error", f"{where}.app_id must be a positive integer"))
    installations = value.get("installations")
    if installations is None or installations == {}:
        findings.append(Finding("error", f"{where}.installations is required"))
    elif not isinstance(installations, dict) or not all(
        isinstance(account, str)
        and _USER_LOGIN.fullmatch(account)
        and is_strict_int(number)
        and number >= 1
        for account, number in installations.items()
    ):
        findings.append(
            Finding(
                "error",
                f"{where}.installations must map an account login to a positive installation id",
            )
        )
    if "private_key_file" not in value:
        findings.append(Finding("error", f"{where}.private_key_file must be an absolute path"))
    private_key_file = _absolute_path(
        value, "private_key_file", f"{where}.private_key_file", findings
    )
    if len(findings) > start:
        return None
    assert private_key_file is not None
    return GitHubApp(
        bot=bot,
        bot_login=bot_login,
        app_id=int(app_id),
        installations=MappingProxyType(dict(installations)),
        private_key_file=private_key_file,
    )


def _app_switch(
    github_app: GitHubApps,
    approver_logins: frozenset[str] | None,
    trusted_logins: Mapping[str, frozenset[str]],
    projects: tuple[Project, ...] | None,
    findings: list[Finding],
) -> None:
    owners = sorted(
        {project.repo.split("/", 1)[0].casefold() for project in projects or ()}
    )
    for bot, app in github_app.apps.items():
        where = f"github_app.apps.{bot}"
        spellings = {
            login: bots
            for login, bots in trusted_logins.items()
            if login.casefold() == app.bot_login.casefold()
        }
        if not spellings:
            findings.append(Finding("error", f"{where}.bot_login must be a trusted_logins key"))
        for login, bots in spellings.items():
            if bots != frozenset({bot}):
                findings.append(
                    Finding(
                        "error",
                        f"trusted_logins {login} must be [{bot}] alone "
                        f"while github_app.enabled is true",
                    )
                )
        installed = {account.casefold() for account in app.installations}
        for owner in owners:
            if owner not in installed:
                findings.append(
                    Finding("error", f"{where}.installations has no installation for {owner}")
                )
    if approver_logins is None:
        findings.append(Finding("error", "github_app.enabled requires approver_logins"))


def _grok(data: dict, findings: list[Finding]) -> GrokConfig | None:
    value = data.get("grok")
    if value is None:
        return None
    if not isinstance(value, dict):
        findings.append(Finding("error", "grok must be a mapping"))
        return None
    _unknown_keys(
        value,
        {"webhook_url_env", "webhook_key_env", "webhook_auth_env"},
        "grok",
        findings,
    )
    url_name = _env_name(
        value.get("webhook_url_env"),
        "grok.webhook_url_env",
        findings,
    )
    key_name = _env_name(
        value.get("webhook_key_env"),
        "grok.webhook_key_env",
        findings,
    )
    auth_name = _env_name(
        value.get("webhook_auth_env", DEFAULT_WEBHOOK_AUTH_ENV),
        "grok.webhook_auth_env",
        findings,
    )
    if url_name is None or key_name is None or auth_name is None:
        return None
    return GrokConfig(url_name, key_name, auth_name)


def _wait_brief(data: dict, findings: list[Finding]) -> WaitBriefConfig | None:
    value = data.get("wait_brief")
    if value is None:
        return None
    if not isinstance(value, dict):
        findings.append(Finding("error", "wait_brief must be a mapping"))
        return None
    before = len(findings)
    _unknown_keys(
        value,
        {"endpoint", "api_key_env", "model", "timeout_seconds"},
        "wait_brief",
        findings,
    )
    endpoint = value.get("endpoint")
    if not _https_url(endpoint):
        findings.append(Finding("error", "wait_brief.endpoint must be an https URL"))
    api_key_env = _env_name(value.get("api_key_env"), "wait_brief.api_key_env", findings)
    model = value.get("model")
    if not isinstance(model, str) or _MODEL.fullmatch(model) is None:
        findings.append(Finding("error", "wait_brief.model must be a model name"))
    timeout = value.get("timeout_seconds", WAIT_BRIEF_TIMEOUT_SECONDS)
    if not is_strict_int(timeout) or not WAIT_BRIEF_TIMEOUT_MIN <= timeout <= WAIT_BRIEF_TIMEOUT_MAX:
        findings.append(
            Finding(
                "error",
                f"wait_brief.timeout_seconds must be an integer from {WAIT_BRIEF_TIMEOUT_MIN} to {WAIT_BRIEF_TIMEOUT_MAX}",
            )
        )
    if len(findings) > before or api_key_env is None:
        return None
    return WaitBriefConfig(endpoint, api_key_env, model, timeout)


def _security_scan(
    data: dict, findings: list[Finding]
) -> tuple[SecurityScanSettings | None, str | None]:
    fields, key_env = _llm_block(data, "security_scan", "endpoint", "report", findings)
    return (None if fields is None else SecurityScanSettings(*fields)), key_env


def _change_classifier(
    data: dict, findings: list[Finding]
) -> tuple[ChangeClassifierSettings | None, str | None]:
    fields, key_env = _llm_block(data, "change_classifier", "base_url", "shadow", findings)
    return (None if fields is None else ChangeClassifierSettings(*fields)), key_env


def _llm_block(
    data: dict, name: str, url_key: str, live_mode: str, findings: list[Finding]
) -> tuple[tuple[str, str, str, int] | None, str | None]:
    value = data.get(name)
    if value is None:
        return None, None
    if not isinstance(value, dict):
        findings.append(Finding("error", f"{name} must be a mapping"))
        return None, None
    before = len(findings)
    _unknown_keys(value, {"mode", url_key, "api_key_env", "model", "timeout_seconds"}, name, findings)
    # YAML 1.1 loads a bare `off` as False.
    mode = value.get("mode", "off")
    if mode is False:
        mode = "off"
    if mode not in ("off", live_mode):
        findings.append(Finding("error", f"{name}.mode must be off or {live_mode}"))
    required = mode == live_mode
    url = value.get(url_key)
    if (required or url_key in value) and not _https_url(url):
        findings.append(Finding("error", f"{name}.{url_key} must be an https URL"))
    api_key_env = value.get("api_key_env")
    if required or "api_key_env" in value:
        api_key_env = _env_name(api_key_env, f"{name}.api_key_env", findings)
    model = value.get("model")
    if (required or "model" in value) and (
        not isinstance(model, str) or _MODEL.fullmatch(model) is None
    ):
        findings.append(Finding("error", f"{name}.model must be a model name"))
    timeout = value.get("timeout_seconds", LLM_BLOCK_TIMEOUT_SECONDS)
    if not is_strict_int(timeout) or not LLM_BLOCK_TIMEOUT_MIN <= timeout <= LLM_BLOCK_TIMEOUT_MAX:
        findings.append(
            Finding(
                "error",
                f"{name}.timeout_seconds must be an integer from {LLM_BLOCK_TIMEOUT_MIN} to {LLM_BLOCK_TIMEOUT_MAX}",
            )
        )
    if len(findings) > before:
        return None, None
    if not required:
        return None, api_key_env
    return (url, api_key_env, model, timeout), api_key_env


def _driver(data: dict, findings: list[Finding]) -> Driver:
    value = data.get("driver", "grok")
    if value in ("grok", "claude", "pull"):
        return value
    findings.append(Finding("error", "driver must be grok, claude or pull"))
    return "grok"


def _claude(data: dict, findings: list[Finding]) -> ClaudeDriverConfig | None:
    value = data.get("claude")
    if value is None:
        return None
    if not isinstance(value, dict):
        findings.append(Finding("error", "claude must be a mapping"))
        return None
    _unknown_keys(value, {"fire_url_env", "fire_token_env"}, "claude", findings)
    url_name = _env_name(value.get("fire_url_env"), "claude.fire_url_env", findings)
    token_name = _env_name(
        value.get("fire_token_env"), "claude.fire_token_env", findings
    )
    if url_name is None or token_name is None:
        return None
    return ClaudeDriverConfig(url_name, token_name)


def _without_placeholder_logins(
    data: dict, allow_placeholders: bool, findings: list[Finding]
) -> dict:
    """`data` without the logins a starter file leaves to fill in. They are
    an error unless placeholders are allowed: GitHub could give such a name to
    someone, who would then be trusted here."""
    data = dict(data)
    for key in ("trusted_logins", "approver_logins"):
        value = data.get(key)
        if not isinstance(value, (dict, list)):
            continue
        kept = [item for item in value if not (isinstance(item, str) and item.startswith("REPLACE_WITH_"))]
        if len(kept) == len(value):
            continue
        findings.append(Finding("warning", f"accepted placeholder in {key}") if allow_placeholders
                        else Finding("error", f"{key} still has a REPLACE_WITH_ value"))
        if not kept:
            del data[key]
        else:
            data[key] = {item: value[item] for item in kept} if isinstance(value, dict) else kept
    return data


def _trusted_logins(
    data: dict,
    findings: list[Finding],
) -> dict[str, frozenset[str]]:
    value = data.get("trusted_logins")
    if value is None:
        return {}
    if not isinstance(value, dict) or not value:
        findings.append(Finding("error", "trusted_logins must be a non-empty mapping"))
        return {}
    result: dict[str, frozenset[str]] = {}
    for login, identities in value.items():
        if (
            not isinstance(login, str)
            or _LOGIN.fullmatch(login) is None
            or not isinstance(identities, list)
            or not identities
            or any(
                not isinstance(identity, str)
                or _TOKEN.fullmatch(identity) is None
                for identity in identities
            )
        ):
            findings.append(
                Finding(
                    "error",
                    "trusted_logins entries must map login to a non-empty bot list",
                )
            )
            continue
        result[login] = frozenset(identities)
    return result


def _trusted_linear_users(
    data: dict,
    findings: list[Finding],
) -> dict[str, frozenset[str]]:
    value = data.get("trusted_linear_users")
    if value is None:
        return {}
    if not isinstance(value, dict) or not value:
        findings.append(
            Finding("error", "trusted_linear_users must be a non-empty mapping")
        )
        return {}
    result: dict[str, frozenset[str]] = {}
    for user_id, identities in value.items():
        if (
            not isinstance(user_id, str)
            or not user_id.strip()
            or not isinstance(identities, list)
            or not identities
            or any(
                not isinstance(identity, str)
                or _TOKEN.fullmatch(identity) is None
                for identity in identities
            )
        ):
            findings.append(
                Finding(
                    "error",
                    "trusted_linear_users entries must map stable user id "
                    "to a non-empty bot list",
                )
            )
            continue
        result[f"linear:{user_id}"] = frozenset(identities)
    return result


def _qa_storage(value: object, where: str, findings: list[Finding]) -> QaStorage | None:
    if not isinstance(value, dict):
        findings.append(Finding("error", f"{where} must be a mapping"))
        return None
    before = len(findings)
    _unknown_keys(value, _QA_STORAGE_KEYS, where, findings)
    for key in _QA_STORAGE_REQUIRED:
        if key not in value:
            findings.append(Finding("error", f"missing required field '{where}.{key}'"))
    if len(findings) > before:
        return None
    bucket = value["bucket"]
    if not isinstance(bucket, str) or _BUCKET.fullmatch(bucket) is None:
        findings.append(Finding("error", "qa_storage.bucket must be an S3 bucket name"))
    region = value["region"]
    if not isinstance(region, str) or _REGION.fullmatch(region) is None:
        findings.append(Finding("error", "qa_storage.region must be a region name"))
    endpoint = value.get("endpoint")
    if endpoint is not None and not _https_url(endpoint):
        findings.append(Finding("error", "qa_storage.endpoint must be an https URL"))
    access = _env_name(value["access_key_env"], "qa_storage.access_key_env", findings)
    secret = _env_name(value["secret_key_env"], "qa_storage.secret_key_env", findings)
    root = _absolute_path(value, "evidence_root", "qa_storage.evidence_root", findings)
    for key in ("evidence_budget_gib", "min_free_gib"):
        gib = value.get(key)
        if gib is not None and (type(gib) is not int or gib < 1):
            findings.append(Finding("error", f"qa_storage.{key} must be a positive integer (GiB)"))
    days = value.get("lifecycle_days", 30)
    if type(days) is not int or days < 1:
        findings.append(Finding("error", "qa_storage.lifecycle_days must be a positive integer (days)"))
    evidence_url = None
    if "evidence_url" not in value:
        findings.append(
            Finding(
                "warning",
                f"{where}.evidence_url is unset: set it to the https origin that serves /qa/runs/<run_id> "
                "before QA evidence links ship",
            )
        )
    elif (evidence_url := _evidence_base(value["evidence_url"])) is None:
        findings.append(Finding("error", "qa_storage.evidence_url must be an https URL"))
    if any(item.severity == "error" for item in findings[before:]) or access is None or secret is None or root is None:
        return None
    return QaStorage(
        bucket, region, endpoint, access, secret, root, value.get("evidence_budget_gib"), value.get("min_free_gib"),
        days, evidence_url,
    )


def _evidence_base(value: object) -> str | None:
    if not _https_url(value):
        return None
    parts = urlsplit(str(value))
    origin = f"https://{parts.netloc.lower()}{parts.path.rstrip('/')}"
    return origin if _LINKABLE_URL.fullmatch(origin) else None


def _https_url(value: object) -> bool:
    if not isinstance(value, str) or any(c.isspace() or not c.isprintable() for c in value):
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    # urllib percent-decodes the authority before http.client parses its port,
    # so an escape there would bypass every rule below.
    return (
        parts.scheme == "https"
        and "%" not in parts.netloc
        and port != 0
        and bool(parts.hostname)
        and not parts.username
        and not parts.password
        and not parts.query
        and not parts.fragment
    )


def _env_name(
    value: object,
    field: str,
    findings: list[Finding],
) -> str | None:
    if not isinstance(value, str) or _ENV_NAME.fullmatch(value) is None:
        findings.append(Finding("error", f"{field} must be an environment variable name"))
        return None
    return value


def _unknown_keys(
    value: dict,
    allowed: set[str],
    prefix: str,
    findings: list[Finding],
) -> None:
    for key in sorted(value, key=lambda item: str(item)):
        if key not in allowed:
            findings.append(Finding("error", f"unknown field '{prefix}.{key}'"))
