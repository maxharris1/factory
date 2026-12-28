"""factory.md schema (docs/SPEC.md section 6).

check-config enforces the YAML front matter. Review, Ship and Context
prose is not required to pass. github_issues and github_labels are
optional booleans; either one set true with tickets: linear is refused.
Model hints have no allow-list: an unrecognized name warns. The
family rule, also in the README, is fail closed:

- A claude harness is Anthropic. A codex harness is OpenAI. A gemini
  harness is Google. The harness decides the family. A hint that names
  another family is refused.
- A cursor harness takes its family only from the model hint.
  claude*, sonnet*, opus*, haiku*, and fable* are Anthropic. gpt*,
  codex*, and o<digit> (o3, o4-mini) are OpenAI. gemini* is Google.
  grok* is xAI. The family word must end the name or be followed by
  one of -._: or a digit, so haikus, magnum-opus, and groks resolve to
  nothing. opus-mt*, gpt-j* and gpt-neo* are other model lines and
  resolve to nothing.
- If either side's family cannot be resolved, the check refuses. A
  cursor side needs one of those hints.
- If both families resolve and they are the same, the check refuses.

review.rounds.low is at most 1 and review.rounds.high is at most 3
(SPEC section 8).

With GitHub tickets, mode: bootstrap defaults to 900 padded lines, 8 criteria
and a 1.2 padding factor. A focused first review blocks only on unmet core
criteria, broken core behavior, failing required checks and security or
data-isolation problems. Later rounds check fixes for blockers. From round
one, the poller parks polish and edge cases under follow_up.backlog_label
(default hardening-backlog). That label prevents intake and stale closure.
Switch to mode: hardening for the usual review policy and plan defaults
(400, 5, 1.6). Keep the same label. To release one issue, remove that label
and add the intake label (default factory:ready). Explicit plan fields
override either preset. Omitting mode preserves existing behavior.

review.followup_from_round is optional (issue #259): an integer of at
least 2. From that review round on, a variant of a rule an earlier round
already raised is a [follow-up] finding, not a blocker, and the poller
files a trusted verdict's [follow-up] findings as one new ticket. Absent,
the policy is off. Refused with tickets: linear, which has no filer.

review.auto_extra_rounds is optional (issue #263): a non-negative integer,
default 0. A trusted REVISE at the cap gets an extra round from the poller
itself while ticket_state.cap_extra is below it; after that the ticket
waits for a person as before.

plan.max_lines and plan.max_criteria are optional (issue #502): positive
integers, default 400 and 5. plan.padding_factor is optional (issue #3093):
a finite number of at least 1, default 1.6. A plan's Estimate is multiplied
by it exactly and rounded up before the comparison. 1.6 rounds up the p75
of actual over estimated lines in 33 merged Factory PRs; the plan on #3091
gives the sample and its limits. A plan
whose padded estimate is over max_lines, or a ticket with more builder
criteria, waits for Max instead of queuing the build.

split.max_depth and follow_up.max_depth are optional (issue #7781):
non-negative integers that limit how many automatic splits, or automatic
follow-up promotions, may chain from one original ticket. 0 disables
automatic splitting or automatic follow-up promotion. 1 is recommended for a
greenfield project. Absent, there is no limit. A bad value is an error under
check-config and a warning elsewhere that falls back to 1. Each limit counts
its own kind of step along the whole ancestry, so a split between two
follow-ups, or a follow-up between two splits, resets neither count. A cycle is
over both limits. An issue with several parents takes the highest count of each
kind on any one path. An oversized plan at split.max_depth waits for a decision
instead of splitting. With split.max_depth above 0, the dispatcher reads the
ticket's issue and its ancestors as needed before it splits an oversized plan,
until it finds split.max_depth splits. A failed read before that leaves the split
for a later poll.
Setting follow_up.max_depth, to 0 or more, turns on depth tracking: before a
follow-up is filed, the dispatcher reads the source issue and its ancestors as
needed and stores the source issue's depths. A failed read defers the filing and
the PR's done wake to a later poll. Absent, no issue is read for follow-up depth
and no depth is stored. A follow-up whose source issue is at the limit or
deeper is parked under follow_up.backlog_label in any mode, and the done wake
does not name it.

review.start_before_ci is optional (issue #262): a boolean, default false.
True queues the review as soon as a trusted ready lands while CI is still
running on that head. Ship still needs green CI on the approved head.

review.block_on is optional (issue #490): any-failure (the default) or
user-impact. user-impact gives the review brief pstack's blocking bar from
round 1, files [follow-up] findings from round 1, and limits a later round
to a check of the fix. Refused with tickets: linear, which has no filer.

review.stop_on is optional (issue #1110): rounds (the default) or
convergence. convergence lets a REVISE that cuts the open blocking findings
to a new low, or a first flat round, go on past the cap;
review.auto_extra_rounds is ignored under it, and setting it draws a warning.

rule_engine is optional (issue #1320): on or off, default off. on lets the
rule engine rule at the cap (issue #1308), and at the repeat and moved-head
sites once later parts read it. It is a trust key, so a PR that flips it is held.

review.verify_unavailable is optional (issue #596): a boolean, default
false. True says the review.verify skill may not be on the reviewed base
yet: the review brief tells the reviewer to list it as not run there
instead of returning BLOCKED for its missing result. The brief reads only
this key, never the Review prose.

review.break_glass is an optional boolean that defaults to false (issue #4600).
It permits a focused first review for confirmed incident and main fixes.
Changing this key requires trust approval.
The break-glass brief offers [follow-up] only when filing is active for
that round. Filing in round 1 requires bootstrap or review.block_on: user-impact.

hold is optional (issue #86): a mapping with label (default
factory:hold), approver (default max, a GitHub login) and paths (a list
of repo-relative globs, default none). It acts on ship: merge and ship:
handoff (issue #183); on ship: after:<approver> it is accepted with a
warning and never applied.
hold.approvers optionally lists more logins that may clear a hold. It needs
hold.approver. Each Factory accepts only those listed logins its own orch.yml
trusts (Approvals.hold_approvers); the others approve nothing there. A Factory
older than this key reads hold.approver alone and warns.

min_factory_version is optional: a quoted "N.N" or "N.N.N". A Factory older
than it (lib/version.py) stops working on the repo: it starts, ships and posts
nothing there and raises one factory-update-needed item. An unreadable value
does the same. A Factory older than this key only warns about it.

finish_line is optional (issue #130): ready-for-review stops at the
handoff; merge keeps watching the approved PR until it merges or closes.
Omitted, it follows ship: ship: merge gives merge, any other ship gives
ready-for-review. ship: merge with finish_line: ready-for-review is refused.

ci is optional (issue #615): a mapping with branches (a non-empty list of
branch names CI runs on for a pull request into that base) and
local_checks (a list of short check labels, default none). A head with no
check run and no commit status on a PR whose base is not in branches is
CI not-run: the CI gates do not wait, and the build, fix and review
briefs ask for the local_checks results instead, or name local_gate when
it is set. Absent, every base is treated as a CI base. base_branch itself
missing from branches (a typo) stays a CI base unless local_gate is set;
then its PRs merge once local_gate passes, without waiting for CI to report
and with required_checks ignored. check-config reports both. required_checks
(issue #1278) is a list of job-name globs, default none. When set, it is the whole PR CI gate on a CI base
(issue #1279). CI fails when a matching check run failed, clears when every
glob matched a successful run and no matching run is still going, and is
pending otherwise, a skipped or neutral match alone included. Other check
runs and commit statuses are ignored. With required_checks given, branches
may be omitted, and every base is a CI base. It is independent of
feeder.required_checks. force_rerun_paths (issue #1285) is a list of
repo-relative paths or globs, default .github/workflows/**, and [] turns
it off. A green head whose diff touches one of them stays pending until
a check run starts after its head commit's committer date (issue #1286).
So does a green from runs that started before the poller first saw a
glob newly added to required_checks, or saw required_checks switched back
to none, the all-checks gate. A commit status counts by when it was
posted. A ship or merge read also holds a green head that lacks the PR
base's newest commit touching these paths until the head contains that
commit (issue #1287). The factory asks for one
fresh run: a full rerun, or for a base change, the merge queue's update
from base. With force_rerun_paths given,
branches may be omitted, and every base is a CI base.
silence_grace_minutes is an integer from 1 to 60, default 10. After that
many minutes with no check run and no commit status, the poller closes
and reopens the pull once for that head. If no check run or status reports
within the same grace period after a confirmed reopen, the poller marks
the ticket stuck and wakes the orchestrator once for that pull and head.

shared_paths is optional (issue #261): a list of repo-relative paths or
globs, a trailing / naming a directory. A Touches: path that matches never
causes a feeder collision wait, and in a matching file a conflict hunk kept
as both sides still counts as a trivial update. Absent, it is empty.

human_reviewers is optional (issue #1198): a list of GitHub logins. On a
ship: handoff ticket handed off after an APPROVE, a CHANGES_REQUESTED PR
review from one of them, or from an approver, reopens the ticket as an
approver's go does. Absent, it is empty. It is a trust field.

capabilities is optional (issue #7728): what the host of a build or fix job
must be able to use. Its one key today, docker, takes paths (a non-empty list
like shared_paths) and max_age_seconds (an integer from 1 to 86400, default
1800). A build or fix whose Touches: paths or changed files match runs only
where the job's own bot user passed `docker info` within that age. The poller
measures every 10 minutes, or every 2 while a job is held. Absent, only a
ticket's own Requires: line adds a need. It is a trust field.

feeder is optional (issue #269): a mapping with max_holders_per_path (an
integer of at least 1, default 2) and exclusive_paths (a list like
shared_paths, default none). Up to max_holders_per_path tickets in flight
may hold one Touches: path; a path matching exclusive_paths keeps one
holder. A bad max_holders_per_path is an error under check-config and a
warning elsewhere that falls back to 1. required_checks (a list of job-name
globs such as "test (*)", default none) stops the feeder starting new
tickets while a matching check is red on the base branch (issue #1025).

qa is optional (issue #759): what the project's QA lane runs. The block
needs enabled, a boolean. Enabled, it also needs runners (one or two of
claude-cloud, cursor-cloud and local-docker, each with a
claude_cloud, cursor_cloud or local_docker block holding an environment and
an optional model), a profile, lane.boot and lane.base_url. The other keys
are optional. enabled: false still checks the values it holds. check-config
refuses a bad block; with strict=False its problems are warnings, qa is off
and nothing ships. Off is always FactoryConfig.qa None. qa.exploration is an optional
advisory read-only exploration policy (issue #5562) with enabled, journeys,
minutes (1 to 2) and actions (1 to 3), requiring qa.fixtures.load when
enabled. Unknown keys inside qa.exploration always count as exploration
problems, and with strict=False exploration problems warn and disable only
qa.exploration without turning qa off.

qa.lane.prerequisites (issue #7254) optionally lists executable names
under executables and repository-relative paths under boot_files. Both
lists default to empty and together allow up to 16 items and 512 characters.

qa.lane_profiles (issue #7341) optionally maps profile ids to bounded
journey subsets with a complete lane declaration sharing qa.lane.base_url's
origin. Profile ids and journey ids must match the journey-id grammar,
profile ids exclude reserved names (default, full, none and QA_PROFILES),
journeys cannot overlap across profiles, and key sets are closed without
echoing input values. Up to 8 profiles with up to 32 journeys each are
allowed, requiring a valid default qa.lane. With strict=False, profile
errors warn and disable only qa.lane_profiles while keeping qa.lane active.

qa.allocation selects the primary cloud runner per ticket (issue #5995).
It takes a revision (an integer of at least 1) and weights, one {runner,
weight} entry for each runner qa.runners names, each weight an integer from
0 to 100 with a positive total. Weights are stored in QA_RUNNERS order,
whatever order the YAML uses. It cannot be combined with shootout or with
local-docker. Without it qa.runners keeps its order and its first runner
stays primary.

qa.mix opts the project into the central QA mix (issue #6873). It takes
enabled, a boolean, and when enabled a revision (an integer of at least 1),
environments (exactly one token each for claude-cloud, cursor-cloud and
gemini-cloud, stored in QA_MIX_RUNNERS order) and an optional saved_version
(an integer of at least 1). Disabled, it parses to QaConfig.mix None. An
enabled mix cannot be combined with qa.allocation, shootout or local-docker.
Like qa.exploration, its unknown keys are always mix problems, and with
strict=False mix problems warn and disable only qa.mix.

Unknown fields are errors by default, as check-config reads them. The
poller, feeder and waiter read factory.md with strict=False (issue #288):
an unknown field is a warning there, so a just-merged factory.md naming a
field this code does not know yet still polls. A runner name this code does
not know is a warning there too while qa.runners names one it does.

A qa or hold block that strict=False has to drop, or an unknown key that
nearly matches a missing gate key, is named in FactoryConfig.gate_faults.
The project still polls and builds, and nothing ships until it is fixed.

parse_factory_context keeps the prose after the front block (Review, Ship,
Context) for the waiter's standard brief (#80): the brief appends it as an
additional-context section. Project-specific behavior lives there, not in
shared code. The front matter must still validate, and the prose is capped
at CONTEXT_LIMIT characters.
"""

from __future__ import annotations

import ipaddress
import math
import re
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from difflib import get_close_matches
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Literal

import yaml

from lib.load import Finding, is_strict_int, load_yaml, split_front_matter
from lib.schema import HARNESSES, TICKETS
from lib.version import KEY as MIN_VERSION_KEY
from lib.version import version_fault

EXAMPLE_PATHS = (
    "examples/aut0/factory.md",
    "examples/cleffy/factory.md",
    "examples/tracy/factory.md",
    "docs/factory.example.md",
)

ADVISORY_MODEL_PREFIXES = ("claude", "codex", "cursor", "fable", "gemini", "gpt", "grok")

_ANTHROPIC_WORD = re.compile(r"^(?:claude|sonnet|opus|haiku|fable)(?=$|[-._:0-9])")
_OPENAI_WORD = re.compile(r"^(?:gpt|codex)(?=$|[-._:0-9])")
_OPENAI_O_SERIES = re.compile(r"^o[0-9]+(?=$|[-._:])")
_GOOGLE_WORD = re.compile(r"^gemini(?=$|[-._:0-9])")
_XAI_WORD = re.compile(r"^grok(?=$|[-._:0-9])")
_FAMILY_PATTERNS = (
    (_ANTHROPIC_WORD, "anthropic"),
    (_OPENAI_WORD, "openai"),
    (_OPENAI_O_SERIES, "openai"),
    (_GOOGLE_WORD, "google"),
    (_XAI_WORD, "xai"),
)
_OTHER_MODEL_LINES = ("opus-mt", "gpt-j", "gpt-neo")
_SKILL = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_BRANCH = re.compile(r"^[A-Za-z0-9._/-]+$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
_APPROVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")
_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,38})$")
_LABEL = re.compile(r"^(?=.{1,50}$)[^\s,](?:[^,\x00-\x1f\x7f]*[^\s,])?$")
CHECK_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._/+-]{0,39}$")
_GLOB = re.compile(r"^[A-Za-z0-9._*?/@+=~-]+$")

DEFAULT_HOLD_LABEL = "factory:hold"
DEFAULT_HOLD_APPROVER = "max"
FINISH_LINES = ("ready-for-review", "merge")
BLOCK_ON = ("any-failure", "user-impact")
STOP_ON = ("rounds", "convergence")

# The most factory.md prose a brief carries (about four screens).
CONTEXT_LIMIT = 16_000

_TOP_KEYS = {
    "mode",
    "follow_up",
    "base_branch",
    "tickets",
    "builder",
    "reviewer",
    "review",
    "ship",
    "skills",
    "ci_runner",
    "github_issues",
    "github_labels",
    "hold",
    "finish_line",
    "shared_paths",
    "human_reviewers",
    "feeder",
    "plan",
    "split",
    "ci",
    "qa",
    "rule_engine",
    "routing",
    "capabilities",
    MIN_VERSION_KEY,
}
_CI_KEYS = {
    "branches",
    "local_checks",
    "required_checks",
    "force_rerun_paths",
    "local_gate",
    "silence_grace_minutes",
}
DEFAULT_CI_FORCE_RERUN_PATHS = (".github/workflows/**",)
DEFAULT_CI_SILENCE_GRACE_MINUTES = 10
_PLAN_KEYS = {"max_lines", "max_criteria", "padding_factor"}
DEFAULT_PLAN_MAX_LINES = 400
DEFAULT_PLAN_PADDING_FACTOR = 1.6
DEFAULT_PLAN_MAX_CRITERIA = 5
RECOMMENDED_MAX_DEPTH = 1
DEFAULT_BACKLOG_LABEL = "hardening-backlog"
_PLAN_PRESETS = {
    "bootstrap": (900, 8, 1.2),
    "hardening": (DEFAULT_PLAN_MAX_LINES, DEFAULT_PLAN_MAX_CRITERIA, DEFAULT_PLAN_PADDING_FACTOR),
}
_HOLD_KEYS = {"label", "approver", "approvers", "paths"}
TRUST_KEYS = ("hold", "ship", "finish_line", "builder", "reviewer", "ci", "qa", "rule_engine", "human_reviewers", "routing", "capabilities", MIN_VERSION_KEY)
_FEEDER_KEYS = {"max_holders_per_path", "exclusive_paths", "required_checks"}
HOST_CAPABILITIES = ("docker",)
DEFAULT_CAPABILITY_MAX_AGE_SECONDS = 1800
MAX_CAPABILITY_AGE_SECONDS = 86400
_CAPABILITY_KEYS = {"paths", "max_age_seconds"}
DEFAULT_MAX_HOLDERS_PER_PATH = 2
QA_RUNNERS = ("claude-cloud", "cursor-cloud", "local-docker")
QA_ALLOCATION_MAX_REVISION = 10**9
QA_MIX_RUNNERS = ("claude-cloud", "cursor-cloud", "gemini-cloud")
QA_GATES = ("report", "block")
QA_PROFILES = ("full-stack", "supabase", "none")
QA_VIDEO = ("multi-step", "always", "never")
QA_TRACE = ("on-failure", "always", "never")
QA_EXECUTABLE_MAX_LENGTH = 64
QA_BOOT_FILE_MAX_LENGTH = 160
QA_PREREQUISITE_MAX_ITEMS = 16
QA_PREREQUISITE_MAX_CHARS = 512
QA_LANE_PROFILE_MAX_COUNT = 8
QA_LANE_PROFILE_MAX_JOURNEYS = 32
_QA_PREREQUISITE_KEYS = {"executables", "boot_files"}
_QA_LANE_KEYS = {"boot", "doctor", "recover", "base_url", "prerequisites"}
_QA_LANE_PROFILE_KEYS = {"journeys", "lane"}
_QA_LANE_PROFILE_RESERVED_IDS = frozenset({"default", "full", "none", *QA_PROFILES})
_QA_LANE_IPV6_NETLOC = re.compile(r"^\[([0-9A-Fa-f:.]+)\](?::([0-9]*))?$")
_QA_LANE_HOST_LABEL = re.compile(r"^[A-Za-z0-9_-]+$")
_QA_LANE_NUMERIC_LABEL = re.compile(r"^[0-9]+$|^0[xX][0-9A-Fa-f]*$")
_QA_KEYS = {
    "enabled",
    "gate",
    "visual_hold",
    "runners",
    "shootout",
    "profile",
    "lanes",
    "paths",
    "full_rerun_lines",
    "setup",
    "lane",
    "lane_profiles",
    "fixtures",
    "outside",
    "secrets",
    "verify",
    "timeout_minutes",
    "evidence",
    "exploration",
    "allocation",
    "mix",
    *(name.replace("-", "_") for name in QA_RUNNERS),
}
_QA_ALLOCATION_KEYS = {"revision", "weights"}
_QA_WEIGHT_KEYS = {"runner", "weight"}
_QA_EXPLORATION_KEYS = {"enabled", "journeys", "minutes", "actions"}
_QA_MIX_KEYS = {"enabled", "revision", "environments", "saved_version"}
_JOURNEY_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_URL = re.compile(r"^https?://\S+$")
_NAME_RULE = "a name, not a value or URL"


@dataclass(frozen=True)
class HoldConfig:
    label: str = DEFAULT_HOLD_LABEL
    approver: str = DEFAULT_HOLD_APPROVER
    paths: tuple[str, ...] = ()
    approvers: tuple[str, ...] = ()

    @property
    def listed_approvers(self) -> tuple[str, ...]:
        """approver, then approvers, each login once. Who of them may approve here is
        Approvals.hold_approvers."""
        listed: dict[str, str] = {}
        for login in (self.approver, *self.approvers):
            listed.setdefault(login.casefold(), login)
        return tuple(listed.values())


@dataclass(frozen=True)
class CheckCommand:
    command: str
    timeout_seconds: int


PRE_READY_MAX_TIMEOUT = 900
LOCAL_GATE_MAX_TIMEOUT = 1800


@dataclass(frozen=True)
class QaRunner:
    name: str
    environment: str
    model: str | None = None


@dataclass(frozen=True)
class QaLanePrerequisites:
    executables: tuple[str, ...] = ()
    boot_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class QaLane:
    boot: str
    base_url: str
    doctor: tuple[str, ...] = ()
    recover: str | None = None
    prerequisites: QaLanePrerequisites = QaLanePrerequisites()


@dataclass(frozen=True)
class QaLaneProfile:
    id: str
    journeys: tuple[str, ...]
    lane: QaLane


@dataclass(frozen=True)
class QaEvidence:
    video: str = "multi-step"
    trace: str = "on-failure"


@dataclass(frozen=True)
class QaExploration:
    journeys: tuple[str, ...]
    minutes: int
    actions: int


@dataclass(frozen=True)
class QaAllocation:
    revision: int
    weights: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class QaMix:
    revision: int
    environments: tuple[tuple[str, str], ...]
    saved_version: int | None = None


@dataclass(frozen=True)
class QaConfig:
    runners: tuple[QaRunner, ...]
    lane: QaLane
    profile: str
    gate: str = "report"
    visual_hold: bool = True
    shootout: bool = False
    lanes: int = 1
    paths: tuple[str, ...] = ()
    full_rerun_lines: int = 400
    setup: str | None = None
    fixtures_load: str | None = None
    outside: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    verify: str | None = None
    timeout_minutes: int = 60
    evidence: QaEvidence = QaEvidence()
    exploration: QaExploration | None = None
    allocation: QaAllocation | None = None
    mix: QaMix | None = None
    lane_profiles: tuple[QaLaneProfile, ...] = ()


@dataclass(frozen=True)
class FactoryRouting:
    budget: str | None = None
    slots: Mapping[
        str, tuple[tuple[str, str | None, str | None], ...] | Literal["inherit"]
    ] = MappingProxyType({})


@dataclass(frozen=True)
class HostCapabilityRule:
    paths: tuple[str, ...]
    max_age_seconds: int = DEFAULT_CAPABILITY_MAX_AGE_SECONDS


@dataclass(frozen=True)
class FactoryConfig:
    base_branch: str
    tickets: str
    builder_harness: str
    reviewer_harness: str
    rounds_low: int
    rounds_high: int
    verify: str
    ship: str
    skills: tuple[str, ...]
    builder_model: str | None = None
    reviewer_model: str | None = None
    ci_runner: str | None = None
    github_issues: bool = False
    github_labels: bool = False
    hold: HoldConfig | None = None
    # None resolves from ship (default_finish_line), so a config built in
    # code gets the same default as one parsed from factory.md.
    finish_line: str | None = None
    shared_paths: tuple[str, ...] = ()
    # The repo's own ship. Set by capped(), never by factory.md: this Factory hands off instead.
    capped_from: str | None = field(default=None, compare=False)
    human_reviewers: tuple[str, ...] = ()
    followup_from_round: int | None = None
    auto_extra_rounds: int = 0
    start_before_ci: bool = False
    block_on: str = "any-failure"
    stop_on: str = "rounds"
    verify_unavailable: bool = False
    break_glass: bool = False
    max_holders_per_path: int = DEFAULT_MAX_HOLDERS_PER_PATH
    exclusive_paths: tuple[str, ...] = ()
    required_checks: tuple[str, ...] = ()
    pre_ready: CheckCommand | None = None
    plan_max_lines: int = DEFAULT_PLAN_MAX_LINES
    plan_max_criteria: int = DEFAULT_PLAN_MAX_CRITERIA
    plan_padding_factor: float = DEFAULT_PLAN_PADDING_FACTOR
    split_max_depth: int | None = None
    followup_max_depth: int | None = None
    ci_branches: tuple[str, ...] | None = None
    ci_local_checks: tuple[str, ...] = ()
    ci_required_checks: tuple[str, ...] = ()
    ci_force_rerun_paths: tuple[str, ...] = DEFAULT_CI_FORCE_RERUN_PATHS
    ci_local_gate: CheckCommand | None = None
    ci_silence_grace_minutes: int = DEFAULT_CI_SILENCE_GRACE_MINUTES
    qa: QaConfig | None = None
    # Why a gate factory.md asks for is not in force: nothing ships while set.
    gate_faults: tuple[str, ...] = ()
    rule_engine: str = "off"
    routing: FactoryRouting | None = None
    capabilities: Mapping[str, HostCapabilityRule] = MappingProxyType({})
    # factory.md's own base_branch. A ticket's config replaces base_branch with
    # its stack parent or Target branch and keeps this one.
    project_base: str | None = None
    mode: str | None = None
    follow_up_backlog_label: str = DEFAULT_BACKLOG_LABEL

    def __post_init__(self) -> None:
        if self.project_base is None:
            object.__setattr__(self, "project_base", self.base_branch)
        if self.finish_line is None:
            object.__setattr__(self, "finish_line", default_finish_line(self.ship))

    @property
    def configured_hold_applies(self) -> bool:
        return self.hold is not None and self.ship in ("merge", "handoff")

    @property
    def visual_hold_applies(self) -> bool:
        return self.qa is not None and self.qa.visual_hold and self.ship in ("merge", "handoff")

    @property
    def hold_applies(self) -> bool:
        return bool(self.gate_faults) or self.configured_hold_applies or self.visual_hold_applies

    @property
    def effective_hold(self) -> HoldConfig | None:
        if self.configured_hold_applies:
            return self.hold
        if self.visual_hold_applies:
            return HoldConfig(label=DEFAULT_HOLD_LABEL, approver=DEFAULT_HOLD_APPROVER, paths=())
        return None


def no_ci_base(factory: FactoryConfig, pr_base: str | None) -> str | None:
    if factory.ci_branches is None or pr_base is None or pr_base in factory.ci_branches:
        return None
    if pr_base == factory.project_base and factory.ci_local_gate is None:
        return None
    return pr_base


def ci_base_findings(factory: FactoryConfig) -> list[Finding]:
    """check-config only: at run time an unlisted base_branch is still a CI base."""
    base = factory.project_base
    if factory.ci_branches is None or base in factory.ci_branches:
        return []
    listed = ", ".join(factory.ci_branches)
    if factory.ci_local_gate is None:
        return [Finding(
            "error",
            f"ci.branches [{listed}] does not list base_branch {base}: its PRs wait for CI "
            "anyway; list it, or set ci.local_gate if CI never runs there",
        )]
    return [Finding(
        "warning",
        f"ci.branches [{listed}] does not list base_branch {base}: its PRs merge once "
        "ci.local_gate passes, without waiting for CI to report and with ci.required_checks ignored; "
        "list it if CI runs there",
    )]


def trust_front_matter_changed(base_text: str | None, head_text: str | None) -> bool:
    base = _trust_sections(base_text)
    head = _trust_sections(head_text)
    return base is None or head is None or base != head


def _trust_sections(text: str | None) -> dict[str, object] | None:
    if text is None:
        return None
    try:
        raw, _body = split_front_matter(text)
        data = load_yaml(raw)
    except (ValueError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    sections = {key: _typed(data.get(key)) for key in TRUST_KEYS}
    review = data.get("review")
    if isinstance(review, dict) and "break_glass" in review:
        sections["review.break_glass"] = _typed(review["break_glass"])
    return sections


def _typed(value: object) -> object:
    if isinstance(value, dict):
        return {_typed(key): _typed(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_typed(item) for item in value]
    return (type(value), value)


def min_version_fault(text: str) -> str | None:
    """Why this Factory may not work on a repo with this factory.md, else None.

    It reads min_factory_version alone, so a newer file this version cannot parse
    otherwise still says that it needs a newer one. Text whose front block is not
    YAML raises ValueError: it says nothing about versions."""
    try:
        data = load_yaml(split_front_matter(text)[0])
    except yaml.YAMLError as exc:
        raise ValueError(_yaml_message(exc)) from exc
    if not isinstance(data, dict):
        raise ValueError("front matter must be a mapping")
    return version_fault(data[MIN_VERSION_KEY]) if MIN_VERSION_KEY in data else None


def padding_text(factor: float) -> str:
    return repr(float(factor))


def padded_estimate(estimate: int, factor: float) -> int:
    return math.ceil(estimate * Fraction(padding_text(factor)))


def effective_estimate(estimate: int, deletions: int | None) -> int:
    """The estimate with its pure deletions weighed at a tenth (issue #4253)."""
    if deletions is None or deletions <= 0 or deletions > estimate:
        return estimate
    return max(1, estimate - deletions + math.ceil(deletions * Fraction(1, 10)))


def capped(config: FactoryConfig, cap: str | None) -> FactoryConfig:
    """The config this Factory works by: with orch.yml's local_finish_line_cap it stops
    at the handoff, for every ship value that would end in a merge. It never loosens."""
    if cap is None:
        return config
    return replace(config, ship="handoff", finish_line="ready-for-review", capped_from=config.capped_from or config.ship)


def default_finish_line(ship: str) -> str:
    return "merge" if ship == "merge" else "ready-for-review"


@dataclass(frozen=True)
class FactoryContext:
    """A valid factory.md: its config and the prose after the front block."""

    config: FactoryConfig
    body: str
    truncated: bool = False


def parse_factory_context(
    text: str, *, strict: bool = True
) -> tuple[FactoryContext | None, list[Finding]]:
    config, findings = parse_factory_md(text, strict=strict)
    if config is None:
        return None, findings
    _raw, body = split_front_matter(text)
    body = body.strip()
    truncated = len(body) > CONTEXT_LIMIT
    if truncated:
        body = body[:CONTEXT_LIMIT].rstrip() + (
            f"\n\n[factory.md prose cut to its first {CONTEXT_LIMIT} characters]"
        )
    return FactoryContext(config=config, body=body, truncated=truncated), findings


def load_factory_md(path: Path) -> tuple[FactoryConfig | None, list[Finding]]:
    if not path.is_file():
        return None, [Finding("error", "file not found")]
    return parse_factory_md(path.read_text(encoding="utf-8"))


def parse_factory_md(
    text: str, *, strict: bool = True
) -> tuple[FactoryConfig | None, list[Finding]]:
    try:
        raw, _body = split_front_matter(text)
        data = load_yaml(raw)
    except (ValueError, yaml.YAMLError) as exc:
        return None, [Finding("error", _yaml_message(exc))]
    if not isinstance(data, dict):
        return None, [Finding("error", "front matter must be a mapping")]
    return _validate(data, strict)


def _validate(data: dict, strict: bool) -> tuple[FactoryConfig | None, list[Finding]]:
    findings: list[Finding] = []
    unknown = "error" if strict else "warning"
    findings.extend(_unknown(data, _TOP_KEYS, "", unknown))

    mode = _choice(data, "mode", tuple(_PLAN_PRESETS), findings) if "mode" in data else None
    backlog_label = _backlog_label(data, findings)
    base_branch = _branch(data, findings)
    tickets = _choice(data, "tickets", TICKETS, findings)
    builder_harness, builder_model = _actor(data, "builder", findings, unknown)
    reviewer_harness, reviewer_model = _actor(data, "reviewer", findings, unknown)
    (
        rounds_low,
        rounds_high,
        verify,
        followup_from_round,
        auto_extra_rounds,
        start_before_ci,
        pre_ready,
        block_on,
        stop_on,
        verify_unavailable,
        break_glass,
    ) = _review(
        data, findings, unknown
    )
    ship = _ship(data, findings)
    skills = _skills(data, findings)
    ci_runner = _optional_token(data, "ci_runner", findings)
    github_issues = _optional_bool(data, "github_issues", findings)
    github_labels = _optional_bool(data, "github_labels", findings)
    hold_findings: list[Finding] = []
    hold = _hold(data, hold_findings, unknown)
    hold_errors = [item.message for item in hold_findings if item.severity == "error"]
    if not strict:
        hold_findings = [Finding("warning", item.message) for item in hold_findings]
    findings.extend(hold_findings)
    finish_line = _finish_line(data, ship, findings)
    shared_paths = _path_list(data.get("shared_paths"), "shared_paths", findings)
    human_reviewers = _human_reviewers(data.get("human_reviewers"), findings)
    max_holders_per_path, exclusive_paths, required_checks = _feeder(data, findings, unknown)
    plan_max_lines, plan_max_criteria, plan_padding_factor = _plan(data, mode, findings, unknown)
    split_max_depth = _max_depth(data, "split", {"max_depth"}, findings, unknown)
    followup_max_depth = _max_depth(
        data, "follow_up", {"backlog_label", "max_depth"}, findings, unknown
    )
    (
        ci_branches,
        ci_local_checks,
        ci_required_checks,
        ci_force_rerun_paths,
        ci_local_gate,
        ci_silence_grace_minutes,
    ) = _ci(data, findings, unknown)
    qa, qa_findings = _qa(data, strict)
    findings.extend(qa_findings)
    rule_engine = _rule_engine(data, findings, unknown)
    routing = _routing(data, findings, unknown)
    capabilities = _capabilities(data, findings, unknown)
    too_old = version_fault(data[MIN_VERSION_KEY]) if MIN_VERSION_KEY in data else None
    if too_old is not None:
        findings.append(Finding(unknown, too_old))

    if builder_harness is not None and reviewer_harness is not None:
        findings.extend(
            family_findings(
                builder_harness,
                builder_model,
                reviewer_harness,
                reviewer_model,
            )
        )
    if tickets == "linear" and github_issues is True:
        findings.append(
            Finding("error", "tickets is linear and github_issues is true")
        )
    if tickets == "linear" and github_labels is True:
        findings.append(
            Finding("error", "tickets is linear and github_labels is true")
        )
    if tickets == "linear" and followup_from_round is not None:
        findings.append(
            Finding(
                "error", "tickets is linear and review.followup_from_round is set"
            )
        )
    if tickets == "linear" and mode == "bootstrap":
        findings.append(Finding("error", "tickets is linear and mode is bootstrap"))
    if tickets == "linear" and block_on == "user-impact":
        findings.append(
            Finding("error", "tickets is linear and review.block_on is user-impact")
        )

    if hold is not None and ship is not None and ship.startswith("after:"):
        findings.append(
            Finding("warning", "hold has no effect on ship: after:<approver>")
        )

    if any(item.severity == "error" for item in findings):
        return None, findings
    assert base_branch is not None
    assert tickets is not None
    assert builder_harness is not None
    assert reviewer_harness is not None
    assert rounds_low is not None
    assert rounds_high is not None
    assert verify is not None
    assert ship is not None
    assert skills is not None
    assert github_issues is not None
    assert github_labels is not None
    config = FactoryConfig(
        mode=mode,
        follow_up_backlog_label=backlog_label,
        base_branch=base_branch,
        tickets=tickets,
        builder_harness=builder_harness,
        reviewer_harness=reviewer_harness,
        rounds_low=rounds_low,
        rounds_high=rounds_high,
        verify=verify,
        ship=ship,
        skills=skills,
        builder_model=builder_model,
        reviewer_model=reviewer_model,
        ci_runner=ci_runner,
        github_issues=github_issues,
        github_labels=github_labels,
        hold=hold,
        finish_line=finish_line,
        shared_paths=shared_paths,
        human_reviewers=human_reviewers,
        followup_from_round=followup_from_round,
        auto_extra_rounds=auto_extra_rounds,
        start_before_ci=start_before_ci,
        pre_ready=pre_ready,
        block_on=block_on,
        stop_on=stop_on,
        verify_unavailable=verify_unavailable,
        break_glass=break_glass,
        max_holders_per_path=max_holders_per_path,
        exclusive_paths=exclusive_paths,
        required_checks=required_checks,
        plan_max_lines=plan_max_lines,
        plan_padding_factor=plan_padding_factor,
        plan_max_criteria=plan_max_criteria,
        split_max_depth=split_max_depth,
        followup_max_depth=followup_max_depth,
        ci_branches=ci_branches,
        ci_local_checks=ci_local_checks,
        ci_required_checks=ci_required_checks,
        ci_force_rerun_paths=ci_force_rerun_paths,
        ci_local_gate=ci_local_gate,
        ci_silence_grace_minutes=ci_silence_grace_minutes,
        qa=qa,
        gate_faults=() if strict else _gate_faults(
            data, qa, qa_findings, [*hold_errors, *([too_old] if too_old else [])]
        ),
        rule_engine=rule_engine,
        routing=routing,
        capabilities=capabilities,
    )
    return config, findings


def _unknown(data: dict, allowed: set[str], prefix: str, severity: str) -> list[Finding]:
    findings: list[Finding] = []
    for key in sorted(data, key=lambda item: str(item)):
        if key not in allowed:
            dotted = f"{prefix}.{key}" if prefix else str(key)
            findings.append(Finding(severity, f"unknown field {dotted!r}"))
    return findings


def _unknown_silent(data: dict, allowed: set[str], field: str, severity: str) -> list[Finding]:
    count = sum(1 for key in data if key not in allowed)
    if not count:
        return []
    noun = "field" if count == 1 else "fields"
    return [Finding(severity, f"{field} has {count} unknown {noun}")]


def _branch(data: dict, findings: list[Finding]) -> str | None:
    if "base_branch" not in data:
        findings.append(Finding("error", "missing required field 'base_branch'"))
        return None
    value = data["base_branch"]
    if not isinstance(value, str) or _BRANCH.fullmatch(value) is None:
        findings.append(Finding("error", "base_branch must be a branch name"))
        return None
    return value


def _choice(
    data: dict,
    key: str,
    allowed: tuple[str, ...],
    findings: list[Finding],
) -> str | None:
    if key not in data:
        findings.append(Finding("error", f"missing required field '{key}'"))
        return None
    value = data[key]
    if value not in allowed:
        joined = " or ".join(allowed)
        findings.append(Finding("error", f"{key} must be {joined}"))
        return None
    return str(value)


def _actor(
    data: dict,
    key: str,
    findings: list[Finding],
    unknown: str,
) -> tuple[str | None, str | None]:
    if key not in data:
        findings.append(Finding("error", f"missing required field '{key}.harness'"))
        return None, None
    value = data[key]
    if not isinstance(value, dict):
        findings.append(Finding("error", f"{key} must be a mapping"))
        return None, None
    findings.extend(_unknown(value, {"harness", "model"}, key, unknown))
    harness: str | None = None
    if "harness" not in value:
        findings.append(Finding("error", f"missing required field '{key}.harness'"))
    elif value["harness"] not in HARNESSES:
        findings.append(
            Finding("error", f"{key}.harness must be claude, codex, cursor or gemini")
        )
    else:
        harness = str(value["harness"])
    model: str | None = None
    if "model" in value:
        model = _model(value["model"], f"{key}.model", findings)
    return harness, model


def _review(
    data: dict,
    findings: list[Finding],
    unknown: str,
) -> tuple[int | None, int | None, str | None, int | None, int, bool, CheckCommand | None, str, str, bool, bool]:
    if "review" not in data:
        findings.append(Finding("error", "missing required field 'review.rounds.low'"))
        findings.append(Finding("error", "missing required field 'review.rounds.high'"))
        findings.append(Finding("error", "missing required field 'review.verify'"))
        return None, None, None, None, 0, False, None, "any-failure", "rounds", False, False
    review = data["review"]
    if not isinstance(review, dict):
        findings.append(Finding("error", "review must be a mapping"))
        return None, None, None, None, 0, False, None, "any-failure", "rounds", False, False
    findings.extend(
        _unknown(
            review,
            {
                "rounds",
                "verify",
                "followup_from_round",
                "auto_extra_rounds",
                "start_before_ci",
                "pre_ready",
                "block_on",
                "stop_on",
                "verify_unavailable",
                "break_glass",
            },
            "review",
            unknown,
        )
    )
    low: int | None = None
    high: int | None = None
    if "rounds" not in review:
        findings.append(Finding("error", "missing required field 'review.rounds.low'"))
        findings.append(Finding("error", "missing required field 'review.rounds.high'"))
    elif not isinstance(review["rounds"], dict):
        findings.append(Finding("error", "review.rounds must be a mapping"))
    else:
        rounds = review["rounds"]
        findings.extend(_unknown(rounds, {"low", "high"}, "review.rounds", unknown))
        low = _round(rounds, "low", findings)
        high = _round(rounds, "high", findings)
    verify: str | None = None
    if "verify" not in review:
        findings.append(Finding("error", "missing required field 'review.verify'"))
    else:
        raw = review["verify"]
        if raw == "none" or (isinstance(raw, str) and _SKILL.fullmatch(raw)):
            verify = str(raw)
        else:
            findings.append(
                Finding("error", "review.verify must be a skill name or none")
            )
    return (
        low,
        high,
        verify,
        _followup_from_round(review, findings, unknown),
        _auto_extra_rounds(review, findings, unknown),
        _review_bool(review, "start_before_ci", findings, unknown),
        _command_spec(review, "pre_ready", "review.", PRE_READY_MAX_TIMEOUT, findings, unknown),
        _block_on(review, findings, unknown),
        _stop_on(review, findings, unknown),
        _review_bool(review, "verify_unavailable", findings, unknown),
        _review_bool(review, "break_glass", findings, unknown),
    )


def _command_spec(
    section: dict, key: str, prefix: str, cap: int, findings: list[Finding], unknown: str
) -> CheckCommand | None:
    if key not in section:
        return None
    name = f"{prefix}{key}"
    value = section[key]
    if not isinstance(value, dict):
        findings.append(Finding("error", f"{name} must be a mapping"))
        return None
    findings.extend(_unknown(value, {"command", "timeout_seconds"}, name, unknown))
    command = value.get("command")
    timeout = value.get("timeout_seconds")
    ok = True
    if not isinstance(command, str) or not command.strip():
        findings.append(Finding("error", f"{name}.command must be a non-empty string"))
        ok = False
    if not is_strict_int(timeout) or not 1 <= timeout <= cap:
        findings.append(
            Finding("error", f"{name}.timeout_seconds must be an integer from 1 to {cap}")
        )
        ok = False
    return CheckCommand(command, int(timeout)) if ok else None


def _block_on(review: dict, findings: list[Finding], unknown: str) -> str:
    value = review.get("block_on", "any-failure")
    if not isinstance(value, str) or value not in BLOCK_ON:
        findings.append(Finding(unknown, "review.block_on must be any-failure or user-impact"))
        return "any-failure"
    return value


def _stop_on(review: dict, findings: list[Finding], unknown: str) -> str:
    value = review.get("stop_on", "rounds")
    if not isinstance(value, str) or value not in STOP_ON:
        findings.append(Finding(unknown, "review.stop_on must be rounds or convergence"))
        return "rounds"
    if value == "convergence" and "auto_extra_rounds" in review:
        findings.append(
            Finding(
                "warning",
                "review.auto_extra_rounds is ignored under review.stop_on: convergence; remove it",
            )
        )
    return value


def _rule_engine(data: dict, findings: list[Finding], unknown: str) -> str:
    value = data.get("rule_engine", "off")
    # YAML 1.1 loads bare on/off as booleans, and True == 1, so test the type.
    if type(value) is bool:
        return "on" if value else "off"
    if value not in ("on", "off"):
        findings.append(Finding(unknown, "rule_engine must be on or off"))
        return "off"
    return value


def _routing(data: dict, findings: list[Finding], unknown: str) -> FactoryRouting | None:
    if "routing" not in data:
        return None
    value = data["routing"]
    if value is None or value == "inherit":
        return None
    if not isinstance(value, dict):
        findings.append(Finding("error", "routing must be 'inherit' or a mapping"))
        return None
    from lib.role_router import BUDGETS, _validate_slots_map

    findings.extend(_unknown(value, {"budget", "slots"}, "routing", unknown))
    budget = value.get("budget")
    if budget is not None and (not isinstance(budget, str) or budget not in BUDGETS):
        findings.append(
            Finding("error", f"routing.budget must be one of {', '.join(BUDGETS)}")
        )
        budget = None
    slot_findings: list[Finding] = []
    parsed_slots = _validate_slots_map(value.get("slots"), "routing.slots", slot_findings)
    findings.extend(slot_findings)
    if any(item.severity == "error" for item in slot_findings):
        return None
    encoded: dict[str, tuple[tuple[str, str | None, str | None], ...] | Literal["inherit"]] = {}
    for role, entry in parsed_slots.items():
        if entry == "inherit":
            encoded[role] = "inherit"
        else:
            encoded[role] = tuple((c.harness, c.model, c.effort) for c in entry)
    return FactoryRouting(budget=budget, slots=MappingProxyType(encoded))


def _review_bool(review: dict, key: str, findings: list[Finding], unknown: str) -> bool:
    value = review.get(key, False)
    if not isinstance(value, bool):
        findings.append(Finding(unknown, f"review.{key} must be true or false"))
        return False
    return value


def _followup_from_round(
    review: dict, findings: list[Finding], unknown: str
) -> int | None:
    if "followup_from_round" not in review:
        return None
    value = review["followup_from_round"]
    if not is_strict_int(value) or value < 2:
        findings.append(
            Finding(unknown, "review.followup_from_round must be an integer of at least 2")
        )
        return None
    return int(value)


def _auto_extra_rounds(review: dict, findings: list[Finding], unknown: str) -> int:
    value = review.get("auto_extra_rounds", 0)
    if not is_strict_int(value) or value < 0:
        findings.append(
            Finding(unknown, "review.auto_extra_rounds must be a non-negative integer")
        )
        return 0
    return int(value)


def _round(rounds: dict, name: str, findings: list[Finding]) -> int | None:
    field = f"review.rounds.{name}"
    if name not in rounds:
        findings.append(Finding("error", f"missing required field '{field}'"))
        return None
    value = rounds[name]
    if not is_strict_int(value) or value < 1:
        findings.append(Finding("error", f"{field} must be a positive integer"))
        return None
    ceiling = 1 if name == "low" else 3
    if value > ceiling:
        findings.append(Finding("error", f"{field} must be at most {ceiling}"))
        return None
    return int(value)


def family_findings(
    builder_harness: str,
    builder_model: str | None,
    reviewer_harness: str,
    reviewer_model: str | None,
) -> list[Finding]:
    findings: list[Finding] = []
    builder_family, builder_hint_family = resolved_family(builder_harness, builder_model)
    reviewer_family, reviewer_hint_family = resolved_family(
        reviewer_harness, reviewer_model
    )
    findings.extend(
        _contradiction("builder", builder_harness, builder_model, builder_hint_family, builder_family)
    )
    findings.extend(
        _contradiction(
            "reviewer",
            reviewer_harness,
            reviewer_model,
            reviewer_hint_family,
            reviewer_family,
        )
    )
    if builder_family is None or reviewer_family is None:
        if builder_family is None:
            findings.append(Finding("error", _unresolved("builder")))
        if reviewer_family is None:
            findings.append(Finding("error", _unresolved("reviewer")))
        return findings
    if builder_family == reviewer_family:
        findings.append(
            Finding(
                "error",
                "same-family reviewer: "
                f"builder family {builder_family!r} and "
                f"reviewer family {reviewer_family!r}",
            )
        )
    return findings


def _unresolved(side: str) -> str:
    return (
        f"same-family reviewer: {side} family not established: "
        "give a claude*/sonnet*/opus*/haiku*/gpt*/codex*/o<n>/gemini*/grok* model hint"
    )


def _contradiction(
    side: str,
    harness: str,
    model: str | None,
    hint_family: str | None,
    harness_family: str | None,
) -> list[Finding]:
    if (
        harness_family is None
        or hint_family is None
        or model is None
        or hint_family == harness_family
    ):
        return []
    return [
        Finding(
            "error",
            f"{side} model hint {model!r} contradicts {harness} harness",
        )
    ]


def resolved_family(harness: str, model: str | None) -> tuple[str | None, str | None]:
    """Return (family, hint family).

    For claude and codex the harness family is authoritative. The hint
    family is returned so a contradicting hint can be refused. Cursor
    has no harness family; its family is the hint family.
    """
    hint_family = _family_name(model) if model is not None else None
    if harness == "claude":
        return "anthropic", hint_family
    if harness == "codex":
        return "openai", hint_family
    if harness == "gemini":
        return "google", hint_family
    if harness == "cursor":
        return hint_family, hint_family
    return None, hint_family


def _family_name(name: str) -> str | None:
    lowered = name.lower()
    if lowered.startswith(_OTHER_MODEL_LINES):
        return None
    for pattern, family in _FAMILY_PATTERNS:
        if pattern.match(lowered) is not None:
            return family
    return None


def _ship(data: dict, findings: list[Finding]) -> str | None:
    if "ship" not in data:
        findings.append(Finding("error", "missing required field 'ship'"))
        return None
    value = data["ship"]
    if value in ("merge", "handoff"):
        return str(value)
    if isinstance(value, str) and value.startswith("after:"):
        approver = value[len("after:") :]
        if _APPROVER.fullmatch(approver):
            return value
    findings.append(
        Finding("error", "ship must be merge, handoff, or after:<approver>")
    )
    return None


def _finish_line(
    data: dict, ship: str | None, findings: list[Finding]
) -> str | None:
    if "finish_line" not in data:
        return None if ship is None else default_finish_line(ship)
    value = data["finish_line"]
    if value not in FINISH_LINES:
        findings.append(
            Finding("error", "finish_line must be ready-for-review or merge")
        )
        return None
    if ship == "merge" and value == "ready-for-review":
        findings.append(
            Finding(
                "error",
                "ship: merge merges on APPROVE; finish_line: ready-for-review "
                "contradicts it",
            )
        )
        return None
    return str(value)


def _hold(data: dict, findings: list[Finding], unknown: str) -> HoldConfig | None:
    if "hold" not in data:
        return None
    value = data["hold"]
    if value is None:
        value = {}
    if not isinstance(value, dict):
        findings.append(Finding("error", "hold must be a mapping"))
        return None
    start = len(findings)
    findings.extend(_unknown(value, _HOLD_KEYS, "hold", unknown))
    label = value.get("label", DEFAULT_HOLD_LABEL)
    if not isinstance(label, str) or _LABEL.fullmatch(label) is None:
        findings.append(Finding("error", "hold.label must be a GitHub label name"))
    approver = value.get("approver", DEFAULT_HOLD_APPROVER)
    if not isinstance(approver, str) or _LOGIN.fullmatch(approver) is None:
        findings.append(Finding("error", "hold.approver must be a GitHub login"))
    raw_approvers = value.get("approvers", [])
    approvers: list[str] = []
    if not isinstance(raw_approvers, list):
        findings.append(Finding("error", "hold.approvers must be a list of GitHub logins"))
    else:
        for index, item in enumerate(raw_approvers):
            if not isinstance(item, str) or _LOGIN.fullmatch(item) is None:
                findings.append(Finding("error", f"hold.approvers[{index}] must be a GitHub login"))
            else:
                approvers.append(item)
    if "approvers" in value and "approver" not in value:
        findings.append(Finding("error", "hold.approvers needs hold.approver"))
    raw_paths = value.get("paths", [])
    paths: list[str] = []
    if not isinstance(raw_paths, list):
        findings.append(Finding("error", "hold.paths must be a list"))
    else:
        for index, item in enumerate(raw_paths):
            if not is_repo_glob(item):
                findings.append(
                    Finding(
                        "error",
                        f"hold.paths[{index}] must be a repo-relative glob",
                    )
                )
            else:
                paths.append(item)
    if any(item.severity == "error" for item in findings[start:]):
        return None
    return HoldConfig(label=label, approver=approver, paths=tuple(paths), approvers=tuple(approvers))


def _feeder(
    data: dict, findings: list[Finding], unknown: str
) -> tuple[int, tuple[str, ...], tuple[str, ...]]:
    value = data.get("feeder")
    if value is None:
        value = {}
    if not isinstance(value, dict):
        findings.append(Finding("error", "feeder must be a mapping"))
        return 1, (), ()
    findings.extend(_unknown(value, _FEEDER_KEYS, "feeder", unknown))
    limit = value.get("max_holders_per_path", DEFAULT_MAX_HOLDERS_PER_PATH)
    if not is_strict_int(limit) or limit < 1:
        findings.append(
            Finding(unknown, "feeder.max_holders_per_path must be an integer of at least 1")
        )
        limit = 1
    exclusive = _path_list(value.get("exclusive_paths"), "feeder.exclusive_paths", findings)
    required = _glob_names(value.get("required_checks", []), "feeder.required_checks", findings)
    return int(limit), exclusive, required


def _capabilities(
    data: dict, findings: list[Finding], unknown: str
) -> Mapping[str, HostCapabilityRule]:
    value = data.get("capabilities", {})
    if not isinstance(value, dict):
        findings.append(Finding("error", "capabilities must be a mapping"))
        return MappingProxyType({})
    findings.extend(_unknown(value, set(HOST_CAPABILITIES), "capabilities", unknown))
    rules: dict[str, HostCapabilityRule] = {}
    for name in HOST_CAPABILITIES:
        if name not in value:
            continue
        field, rule = f"capabilities.{name}", value[name]
        if not isinstance(rule, dict):
            findings.append(Finding("error", f"{field} must be a mapping"))
            continue
        findings.extend(_unknown(rule, _CAPABILITY_KEYS, field, unknown))
        if not rule.get("paths"):
            findings.append(Finding("error", f"{field}.paths must list at least one path"))
        paths = _path_list(rule.get("paths"), f"{field}.paths", findings)
        max_age = rule.get("max_age_seconds", DEFAULT_CAPABILITY_MAX_AGE_SECONDS)
        if not is_strict_int(max_age) or not 1 <= max_age <= MAX_CAPABILITY_AGE_SECONDS:
            findings.append(Finding(
                "error", f"{field}.max_age_seconds must be an integer from 1 to {MAX_CAPABILITY_AGE_SECONDS}"
            ))
            continue
        rules[name] = HostCapabilityRule(paths, int(max_age))
    return MappingProxyType(rules)


def _glob_names(value: object, field: str, findings: list[Finding]) -> tuple[str, ...]:
    if not isinstance(value, list):
        findings.append(Finding("error", f"{field} must be a list"))
        return ()
    names: list[str] = []
    for index, item in enumerate(value):
        if isinstance(item, str) and item.strip():
            names.append(item)
        else:
            findings.append(Finding("error", f"{field}[{index}] must be a non-empty job name glob"))
    return tuple(names)


def _backlog_label(data: dict, findings: list[Finding]) -> str:
    value = data.get("follow_up", {})
    if not isinstance(value, dict):  # _max_depth reports the block's shape
        return DEFAULT_BACKLOG_LABEL
    label = value.get("backlog_label", DEFAULT_BACKLOG_LABEL)
    if not isinstance(label, str) or not _LABEL.fullmatch(label):
        findings.append(Finding("error", "follow_up.backlog_label must be a non-empty GitHub label"))
        return DEFAULT_BACKLOG_LABEL
    if label.casefold() == "factory:ready":
        findings.append(Finding("error", "follow_up.backlog_label must differ from factory:ready"))
    return label


def _plan(
    data: dict, mode: str | None, findings: list[Finding], unknown: str
) -> tuple[int, int, float]:
    lines, criteria, padding = _PLAN_PRESETS[mode or "hardening"]
    value = data.get("plan", {})
    if not isinstance(value, dict):
        findings.append(Finding("error", "plan must be a mapping"))
        return lines, criteria, padding
    findings.extend(_unknown(value, _PLAN_KEYS, "plan", unknown))
    return (
        _positive(value, "max_lines", lines, findings, unknown),
        _positive(value, "max_criteria", criteria, findings, unknown),
        _padding_factor(value, padding, findings, unknown),
    )


def _max_depth(
    data: dict, block: str, keys: set[str], findings: list[Finding], unknown: str
) -> int | None:
    value = data.get(block, {})
    if not isinstance(value, dict):
        findings.append(Finding("error", f"{block} must be a mapping"))
        return RECOMMENDED_MAX_DEPTH
    findings.extend(_unknown(value, keys, block, unknown))
    if "max_depth" not in value:
        return None
    limit = value["max_depth"]
    if not is_strict_int(limit) or limit < 0:
        findings.append(Finding(unknown, f"{block}.max_depth must be a non-negative integer"))
        return RECOMMENDED_MAX_DEPTH
    return int(limit)


def _ci(
    data: dict, findings: list[Finding], unknown: str
) -> tuple[
    tuple[str, ...] | None,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    CheckCommand | None,
    int,
]:
    if "ci" not in data:
        return None, (), (), DEFAULT_CI_FORCE_RERUN_PATHS, None, DEFAULT_CI_SILENCE_GRACE_MINUTES
    value = data["ci"]
    if not isinstance(value, dict):
        findings.append(Finding("error", "ci must be a mapping"))
        return None, (), (), DEFAULT_CI_FORCE_RERUN_PATHS, None, DEFAULT_CI_SILENCE_GRACE_MINUTES
    findings.extend(_unknown(value, _CI_KEYS, "ci", unknown))
    branches = _ci_branches(value, findings)
    checks = value.get("local_checks", [])
    if not isinstance(checks, list):
        findings.append(Finding("error", "ci.local_checks must be a list"))
        checks = []
    for index, item in enumerate(checks):
        if not isinstance(item, str) or CHECK_LABEL.fullmatch(item) is None:
            findings.append(Finding("error", f"ci.local_checks[{index}] must be a short label"))
    required = _glob_names(value.get("required_checks", []), "ci.required_checks", findings)
    rerun = value.get("force_rerun_paths", list(DEFAULT_CI_FORCE_RERUN_PATHS))
    if rerun is None:
        findings.append(Finding("error", "ci.force_rerun_paths must be a list"))
    rerun_paths = _path_list(rerun, "ci.force_rerun_paths", findings)
    gate = _command_spec(value, "local_gate", "ci.", LOCAL_GATE_MAX_TIMEOUT, findings, unknown)
    return (
        branches,
        tuple(str(item) for item in checks),
        required,
        rerun_paths,
        gate,
        _silence_grace_minutes(value, findings),
    )


def _silence_grace_minutes(value: dict, findings: list[Finding]) -> int:
    if "silence_grace_minutes" not in value:
        return DEFAULT_CI_SILENCE_GRACE_MINUTES
    grace = value["silence_grace_minutes"]
    if not is_strict_int(grace) or grace < 1 or grace > 60:
        findings.append(
            Finding("error", "ci.silence_grace_minutes must be an integer from 1 to 60")
        )
        return DEFAULT_CI_SILENCE_GRACE_MINUTES
    return int(grace)


def _ci_branches(value: dict, findings: list[Finding]) -> tuple[str, ...] | None:
    if "branches" not in value and ("required_checks" in value or "force_rerun_paths" in value):
        return None
    branches = value.get("branches")
    if not isinstance(branches, list) or not branches:
        findings.append(Finding("error", "ci.branches must be a non-empty list"))
        return ()
    for index, item in enumerate(branches):
        if not isinstance(item, str) or _BRANCH.fullmatch(item) is None:
            findings.append(Finding("error", f"ci.branches[{index}] must be a branch name"))
    return tuple(str(item) for item in branches)


def _gate_faults(
    data: dict, qa: QaConfig | None, qa_findings: list[Finding], errors: list[str]
) -> tuple[str, ...]:
    faults = list(errors)
    block = data.get("qa")
    turned_off = isinstance(block, dict) and block.get("enabled") is False
    if "qa" in data and qa is None and not turned_off:
        faults += [item.message for item in qa_findings]
    for prefix, value, allowed, gates in (
        ("", data, _TOP_KEYS, ("hold", "qa", MIN_VERSION_KEY)),
        ("hold.", data.get("hold"), _HOLD_KEYS, tuple(sorted(_HOLD_KEYS))),
        ("qa.", None if turned_off else block, _QA_KEYS, ("gate",)),
    ):
        if not isinstance(value, dict):
            continue
        absent = [key for key in gates if key not in value]
        for key in sorted(value.keys() - allowed, key=str):
            for near in get_close_matches(str(key).lower(), absent, n=1, cutoff=0.7):
                faults.append(f"unknown field '{prefix}{key}', did you mean '{prefix}{near}'?")
    return tuple(faults)


def _qa(data: dict, strict: bool) -> tuple[QaConfig | None, list[Finding]]:
    if "qa" not in data:
        return None, []
    unknown = "error" if strict else "warning"
    problems: list[Finding] = []
    exploration_problems: list[Finding] = []
    mix_problems: list[Finding] = []
    lane_profiles_problems: list[Finding] = []
    qa = _qa_config(
        data["qa"],
        problems,
        unknown,
        exploration_problems,
        mix_problems,
        lane_profiles_problems,
    )
    if strict:
        all_problems = [*problems, *exploration_problems, *mix_problems, *lane_profiles_problems]
        if any(item.severity == "error" for item in all_problems):
            return None, all_problems
        return qa, all_problems
    off_warnings = [
        *_off_warnings("qa.exploration", exploration_problems),
        *_off_warnings("qa.mix", mix_problems),
        *_off_warnings("qa.lane_profiles", lane_profiles_problems),
    ]
    if not any(item.severity == "error" for item in problems):
        return qa, [*problems, *off_warnings]
    warnings = [Finding("warning", item.message) for item in problems]
    return None, [*warnings, *off_warnings, Finding("warning", "qa is off: its block is invalid")]


def _off_warnings(field: str, findings: list[Finding]) -> list[Finding]:
    if not findings:
        return []
    warnings = [Finding("warning", item.message) for item in findings]
    return [*warnings, Finding("warning", f"{field} is off: {findings[0].message}")]


def _qa_exploration(
    value: object, fixtures_load: str | None
) -> tuple[QaExploration | None, list[Finding]]:
    if not isinstance(value, dict):
        return None, [Finding("error", "qa.exploration must be a mapping")]
    findings = _unknown(value, _QA_EXPLORATION_KEYS, "qa.exploration", "error")
    enabled = value.get("enabled")
    if "enabled" not in value:
        findings.append(Finding("error", "missing required field 'qa.exploration.enabled'"))
    elif not isinstance(enabled, bool):
        findings.append(Finding("error", "qa.exploration.enabled must be true or false"))
    required = enabled is True

    journeys: tuple[str, ...] = ()
    if required or "journeys" in value:
        raw_journeys = value.get("journeys")
        if (
            not isinstance(raw_journeys, list)
            or not raw_journeys
            or not all(
                isinstance(item, str) and _JOURNEY_ID.fullmatch(item) is not None
                for item in raw_journeys
            )
        ):
            findings.append(
                Finding("error", "qa.exploration.journeys must be a non-empty list of journey ids")
            )
        else:
            journeys = tuple(raw_journeys)

    minutes = _qa_exploration_int(value, "minutes", 1, 2, required, findings)
    actions = _qa_exploration_int(value, "actions", 1, 3, required, findings)

    if required and fixtures_load is None:
        findings.append(Finding("error", "qa.exploration needs qa.fixtures.load"))

    if not required or any(item.severity == "error" for item in findings):
        return None, findings
    return QaExploration(journeys=journeys, minutes=minutes, actions=actions), findings


def _qa_exploration_int(
    value: dict, key: str, low: int, high: int, required: bool, findings: list[Finding]
) -> int:
    field = f"qa.exploration.{key}"
    raw = value.get(key)
    if raw is None:
        if required or key in value:
            findings.append(Finding("error", f"{field} must be an integer from {low} to {high}"))
        return 0
    return _qa_int(raw, field, low, high, 0, findings)


def _qa_config(
    value: object,
    problems: list[Finding],
    unknown: str,
    exploration_problems: list[Finding],
    mix_problems: list[Finding],
    lane_profiles_problems: list[Finding],
) -> QaConfig | None:
    if not isinstance(value, dict):
        problems.append(Finding("error", "qa must be a mapping"))
        return None
    problems.extend(_unknown(value, _QA_KEYS, "qa", unknown))
    enabled = value.get("enabled")
    if "enabled" not in value:
        problems.append(Finding("error", "missing required field 'qa.enabled'"))
    elif not isinstance(enabled, bool):
        problems.append(Finding("error", "qa.enabled must be true or false"))
    required = enabled is True
    if "gate" in value and value["gate"] is None:
        problems.append(Finding("error", f"qa.gate must be {_either(QA_GATES)}"))
    gate = _qa_choice(value.get("gate"), "qa.gate", QA_GATES, problems) or "report"
    visual_hold = value.get("visual_hold", True)
    if not isinstance(visual_hold, bool):
        problems.append(Finding("error", "qa.visual_hold must be true or false"))
        visual_hold = True
    runners = _qa_runners(value, required, problems, unknown)
    shootout = value.get("shootout", False)
    if not isinstance(shootout, bool):
        problems.append(Finding("error", "qa.shootout must be true or false"))
    elif shootout and len(runners) != 2:
        problems.append(Finding("error", "qa.shootout needs two runners"))
    elif shootout and gate != "report":
        problems.append(Finding("error", "qa.shootout needs gate: report"))
    allocation = None
    if "allocation" in value:
        allocation = _qa_allocation(value, shootout, problems, unknown)
    mix: QaMix | None = None
    if "mix" in value:
        mix, mix_findings = _qa_mix(value, shootout)
        mix_problems.extend(mix_findings)
    if required and value.get("profile") is None:
        problems.append(Finding("error", "missing required field 'qa.profile'"))
    profile = _qa_choice(value.get("profile"), "qa.profile", QA_PROFILES, problems)
    lane_start = len(problems)
    lane = _qa_lane(value.get("lane"), required, problems, unknown)
    valid_default_lane = (
        lane if not any(item.severity == "error" for item in problems[lane_start:]) else None
    )
    lane_profiles: tuple[QaLaneProfile, ...] = ()
    if "lane_profiles" in value:
        lane_profiles = _qa_lane_profiles(
            value["lane_profiles"], valid_default_lane, lane_profiles_problems
        )
    fixtures = _qa_mapping(value.get("fixtures"), "qa.fixtures", {"load"}, problems, unknown)
    evidence = _qa_mapping(value.get("evidence"), "qa.evidence", {"video", "trace"}, problems, unknown)
    verify = value.get("verify")
    if verify is not None and (not isinstance(verify, str) or _SKILL.fullmatch(verify) is None):
        problems.append(Finding("error", "qa.verify must be a skill name"))
    lanes = _qa_int(value.get("lanes"), "qa.lanes", 1, 3, 1, problems)
    paths = _path_list(value.get("paths"), "qa.paths", problems)
    full_rerun_lines = _qa_int(
        value.get("full_rerun_lines"), "qa.full_rerun_lines", 1, None, 400, problems
    )
    timeout_minutes = _qa_int(
        value.get("timeout_minutes"), "qa.timeout_minutes", 5, 120, 60, problems
    )
    setup = _qa_text(value.get("setup"), "qa.setup", problems)
    fixtures_load = _qa_text(fixtures.get("load"), "qa.fixtures.load", problems)
    exploration: QaExploration | None = None
    if "exploration" in value:
        exploration, exp_findings = _qa_exploration(value["exploration"], fixtures_load)
        exploration_problems.extend(exp_findings)
    outside = _qa_list(value.get("outside"), "qa.outside", _is_env_name, _NAME_RULE, problems)
    secrets = _qa_list(value.get("secrets"), "qa.secrets", _is_env_name, _NAME_RULE, problems)
    video = _qa_choice(evidence.get("video"), "qa.evidence.video", QA_VIDEO, problems)
    trace = _qa_choice(evidence.get("trace"), "qa.evidence.trace", QA_TRACE, problems)
    if not required or any(item.severity == "error" for item in problems):
        return None
    assert lane is not None
    assert profile is not None
    return QaConfig(
        runners=runners,
        lane=lane,
        profile=profile,
        gate=gate,
        visual_hold=visual_hold,
        shootout=shootout,
        lanes=lanes,
        paths=paths,
        full_rerun_lines=full_rerun_lines,
        setup=setup,
        fixtures_load=fixtures_load,
        outside=outside,
        secrets=secrets,
        verify=verify,
        timeout_minutes=timeout_minutes,
        evidence=QaEvidence(video=video or "multi-step", trace=trace or "on-failure"),
        exploration=exploration,
        allocation=allocation,
        mix=mix,
        lane_profiles=lane_profiles,
    )


def _qa_allocation(
    qa: dict, shootout: object, problems: list[Finding], unknown: str
) -> QaAllocation | None:
    value = qa["allocation"]
    if not isinstance(value, dict):
        problems.append(Finding("error", "qa.allocation must be a mapping"))
        return None
    start = len(problems)
    problems.extend(_unknown(value, _QA_ALLOCATION_KEYS, "qa.allocation", unknown))
    raw_runners = qa.get("runners")
    listed = [name for name in raw_runners if name in QA_RUNNERS] if isinstance(raw_runners, list) else []
    if shootout is True:
        problems.append(Finding("error", "qa.allocation cannot be combined with qa.shootout"))
    if "local-docker" in listed:
        problems.append(Finding("error", "qa.allocation cannot be combined with local-docker"))
    revision = value.get("revision")
    if revision is None:
        problems.append(Finding("error", "missing required field 'qa.allocation.revision'"))
    else:
        revision = _qa_int(revision, "qa.allocation.revision", 1, QA_ALLOCATION_MAX_REVISION, 0, problems)
    weights = _qa_weights(value, listed, problems, unknown)
    if any(item.severity == "error" for item in problems[start:]):
        return None
    return QaAllocation(revision=revision, weights=weights)


def _qa_mix(qa: dict, shootout: object) -> tuple[QaMix | None, list[Finding]]:
    value = qa["mix"]
    if not isinstance(value, dict):
        return None, [Finding("error", "qa.mix must be a mapping")]
    findings = _unknown(value, _QA_MIX_KEYS, "qa.mix", "error")
    enabled = value.get("enabled")
    if "enabled" not in value:
        findings.append(Finding("error", "missing required field 'qa.mix.enabled'"))
    elif not isinstance(enabled, bool):
        findings.append(Finding("error", "qa.mix.enabled must be true or false"))
    required = enabled is True
    if required:
        raw_runners = qa.get("runners")
        if "allocation" in qa:
            findings.append(Finding("error", "qa.mix cannot be combined with qa.allocation"))
        if shootout is True:
            findings.append(Finding("error", "qa.mix cannot be combined with qa.shootout"))
        if isinstance(raw_runners, list) and "local-docker" in raw_runners:
            findings.append(Finding("error", "qa.mix cannot be combined with local-docker"))
    revision = value.get("revision")
    if required and revision is None:
        findings.append(Finding("error", "missing required field 'qa.mix.revision'"))
    revision = _qa_int(revision, "qa.mix.revision", 1, QA_ALLOCATION_MAX_REVISION, 0, findings)
    environments = _qa_mix_environments(value, required, findings)
    saved_version = value.get("saved_version")
    if "saved_version" in value and saved_version is None:
        findings.append(Finding("error", "qa.mix.saved_version must be a positive integer"))
    elif saved_version is not None:
        saved_version = _qa_int(saved_version, "qa.mix.saved_version", 1, None, 0, findings)
    if not required or any(item.severity == "error" for item in findings):
        return None, findings
    return QaMix(revision=revision, environments=environments, saved_version=saved_version), findings


def _qa_mix_environments(
    mix: dict, required: bool, findings: list[Finding]
) -> tuple[tuple[str, str], ...]:
    if "environments" not in mix:
        if required:
            findings.append(Finding("error", "missing required field 'qa.mix.environments'"))
        return ()
    raw = mix["environments"]
    if not isinstance(raw, dict):
        findings.append(Finding("error", "qa.mix.environments must be a mapping"))
        return ()
    findings.extend(_unknown(raw, set(QA_MIX_RUNNERS), "qa.mix.environments", "error"))
    environments: list[tuple[str, str]] = []
    for name in QA_MIX_RUNNERS:
        field = f"qa.mix.environments.{name}"
        environment = raw.get(name)
        if name not in raw:
            findings.append(Finding("error", f"missing required field '{field}'"))
        elif not isinstance(environment, str) or _MODEL.fullmatch(environment) is None:
            findings.append(Finding("error", f"{field} must be a token"))
        else:
            environments.append((name, environment))
    return tuple(environments)


def _qa_weights(
    allocation: dict, listed: list[str], problems: list[Finding], unknown: str
) -> tuple[tuple[str, int], ...]:
    if "weights" not in allocation:
        problems.append(Finding("error", "missing required field 'qa.allocation.weights'"))
        return ()
    raw = allocation["weights"]
    if not isinstance(raw, list) or not raw:
        problems.append(Finding("error", "qa.allocation.weights must be a non-empty list"))
        return ()
    start = len(problems)
    named: set[str] = set()
    weights: dict[str, int] = {}
    for index, entry in enumerate(raw):
        field = f"qa.allocation.weights[{index}]"
        if not isinstance(entry, dict):
            problems.append(Finding("error", f"{field} must be a mapping"))
            continue
        problems.extend(_unknown(entry, _QA_WEIGHT_KEYS, field, unknown))
        for key in sorted(_QA_WEIGHT_KEYS - entry.keys()):
            problems.append(Finding("error", f"missing required field '{field}.{key}'"))
        runner, weight = entry.get("runner"), entry.get("weight")
        if "runner" in entry and runner not in QA_RUNNERS:
            problems.append(Finding("error", f"{field}.runner must be {_either(QA_RUNNERS)}"))
            runner = None
        elif runner in named:
            problems.append(Finding("error", f"qa.allocation.weights names {runner} twice"))
        elif runner is not None:
            named.add(runner)
            if runner not in listed:
                problems.append(Finding("error", f"{field}.runner {runner} is not in qa.runners"))
        if "weight" in entry and (not is_strict_int(weight) or not 0 <= weight <= 100):
            problems.append(Finding("error", f"{field}.weight must be an integer from 0 to 100"))
        elif runner in named and runner in listed and "weight" in entry:
            weights[runner] = int(weight)
    for name in listed:
        if name not in named:
            problems.append(Finding("error", f"qa.allocation.weights has no entry for {name}"))
    if any(item.severity == "error" for item in problems[start:]):
        return ()
    if sum(weights.values()) <= 0:
        problems.append(Finding("error", "qa.allocation.weights must sum to more than 0"))
    return tuple((name, weights[name]) for name in QA_RUNNERS if name in weights)


def _qa_runners(
    qa: dict, required: bool, problems: list[Finding], unknown: str = "error"
) -> tuple[QaRunner, ...]:
    raw = qa.get("runners")
    names: list[str] = []
    if raw is None:
        if required:
            problems.append(Finding("error", "missing required field 'qa.runners'"))
    elif not isinstance(raw, list) or not 1 <= len(raw) <= 2:
        problems.append(Finding("error", "qa.runners must be a list of one or two runners"))
    else:
        for index, name in enumerate(raw):
            if name not in QA_RUNNERS:
                severity = unknown if any(known in raw for known in QA_RUNNERS) else "error"
                problems.append(
                    Finding(severity, f"qa.runners[{index}] must be {_either(QA_RUNNERS)}")
                )
            elif name in names:
                problems.append(Finding("error", f"qa.runners names {name} twice"))
            else:
                names.append(name)
    runners: dict[str, QaRunner] = {}
    for name in QA_RUNNERS:
        key = name.replace("-", "_")
        field = f"qa.{key}"
        if key in qa and name not in names:
            problems.append(Finding("error", f"{field} is set but qa.runners does not name {name}"))
            continue
        if name not in names:
            continue
        block = _qa_mapping(qa.get(key), field, {"environment", "model"}, problems, unknown)
        environment = block.get("environment")
        model = _model(block["model"], f"{field}.model", problems) if "model" in block else None
        if environment is None:
            problems.append(Finding("error", f"missing required field '{field}.environment'"))
        elif not isinstance(environment, str) or _MODEL.fullmatch(environment) is None:
            problems.append(Finding("error", f"{field}.environment must be a token"))
        else:
            runners[name] = QaRunner(name, environment, model)
    return tuple(runners[name] for name in names if name in runners)


def valid_qa_executable(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= QA_EXECUTABLE_MAX_LENGTH
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", value) is not None
    )


def valid_qa_boot_file(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= QA_BOOT_FILE_MAX_LENGTH
        and not value.startswith("-")
        and re.fullmatch(r"[A-Za-z0-9._/-]+", value) is not None
        and all(part not in ("", ".", "..") for part in value.split("/"))
    )


def validate_qa_prerequisites(value: object, *, field: str = "qa.lane.prerequisites") -> list[str]:
    if not isinstance(value, QaLanePrerequisites):
        return [f"{field} must be a QaLanePrerequisites instance"]
    if not isinstance(value.executables, tuple) or not isinstance(value.boot_files, tuple):
        return [f"{field}.executables and {field}.boot_files must be tuples"]
    if len(value.executables) + len(value.boot_files) > QA_PREREQUISITE_MAX_ITEMS:
        return [f"{field} allows at most {QA_PREREQUISITE_MAX_ITEMS} items in total"]
    errors = []
    chars = 0
    for key, items, valid, rule, limit in (
        ("executables", value.executables, valid_qa_executable, "an executable name", QA_EXECUTABLE_MAX_LENGTH),
        ("boot_files", value.boot_files, valid_qa_boot_file, "a repo-relative file path", QA_BOOT_FILE_MAX_LENGTH),
    ):
        seen: set[str] = set()
        for index, item in enumerate(items):
            if not valid(item):
                errors.append(f"{field}.{key}[{index}] must be {rule} of at most {limit} characters")
            elif item in seen:
                errors.append(f"{field}.{key}[{index}] is a duplicate")
            else:
                seen.add(item)
                chars += len(item)
    if chars > QA_PREREQUISITE_MAX_CHARS:
        errors.append(f"{field} allows at most {QA_PREREQUISITE_MAX_CHARS} characters in total")
    return errors


def _qa_lane_port(raw_port: str | None, default: int) -> int | None:
    if not raw_port:
        return default
    if not raw_port.isascii() or not raw_port.isdigit():
        return None
    stripped = raw_port.lstrip("0")
    if not stripped or len(stripped) > 5:
        return None
    port = int(stripped)
    return port if port <= 65535 else None


def _format_ipv6_host(addr: ipaddress.IPv6Address) -> str:
    ip_int = int(addr)
    pieces = [f"{(ip_int >> shift) & 0xFFFF:x}" for shift in range(112, -1, -16)]
    best_start = best_len = cur_start = cur_len = 0
    for idx, piece in enumerate(pieces):
        if piece == "0":
            if cur_len == 0:
                cur_start = idx
            cur_len += 1
            if cur_len > best_len:
                best_start, best_len = cur_start, cur_len
        else:
            cur_len = 0
    if best_len > 1:
        end = best_start + best_len
        pieces[best_start:end] = [""]
        if best_start == 0:
            pieces.insert(0, "")
        if end == 8:
            pieces.append("")
    return ":".join(pieces)


def qa_lane_origin(url: object) -> tuple[str, str, int] | None:
    if (
        type(url) is not str
        or not url
        or any(ord(ch) <= 0x20 or 0x7F <= ord(ch) <= 0x9F or ch.isspace() for ch in url)
    ):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if not parts.scheme.isascii() or not parts.netloc or not parts.netloc.isascii():
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    default_port = 80 if scheme == "http" else 443
    netloc = parts.netloc
    if netloc.startswith("["):
        match = _QA_LANE_IPV6_NETLOC.fullmatch(netloc)
        if match is None:
            return None
        try:
            host = _format_ipv6_host(ipaddress.IPv6Address(match.group(1)))
        except ValueError:
            return None
        port = _qa_lane_port(match.group(2), default_port)
        return (scheme, host, port) if port is not None else None
    raw_host, sep, raw_port = netloc.partition(":")
    if not raw_host or ":" in raw_port:
        return None
    port = _qa_lane_port(raw_port if sep else None, default_port)
    if port is None:
        return None
    core = raw_host[:-1] if raw_host.endswith(".") else raw_host
    labels = core.split(".")
    if any(not label for label in labels):
        return None
    if _QA_LANE_NUMERIC_LABEL.fullmatch(labels[-1]) is not None:
        if raw_host.endswith("."):
            return None
        try:
            host = str(ipaddress.IPv4Address(raw_host))
        except ValueError:
            return None
        return scheme, host, port
    if not all(_QA_LANE_HOST_LABEL.fullmatch(label) is not None for label in labels):
        return None
    return scheme, raw_host.lower(), port


def validate_qa_lane_profiles(
    profiles: object,
    default_lane: QaLane | None,
    *,
    field: str = "qa.lane_profiles",
) -> list[str]:
    if not isinstance(profiles, tuple):
        return [f"{field} must be a tuple of QaLaneProfile instances"]
    if not profiles:
        return []
    if len(profiles) > QA_LANE_PROFILE_MAX_COUNT:
        return [f"{field} allows at most {QA_LANE_PROFILE_MAX_COUNT} profiles"]
    default_origin = qa_lane_origin(default_lane.base_url) if isinstance(default_lane, QaLane) else None
    errors: list[str] = []
    if (
        not isinstance(default_lane, QaLane)
        or not _is_filled(default_lane.boot)
        or default_origin is None
        or validate_qa_prerequisites(default_lane.prerequisites)
    ):
        errors.append(f"{field} requires a valid default qa.lane")
    seen_ids: set[str] = set()
    assigned_journeys: set[str] = set()
    for index, profile in enumerate(profiles):
        entry_field = f"{field}[{index}]"
        if not isinstance(profile, QaLaneProfile):
            errors.append(f"{entry_field} must be a QaLaneProfile instance")
            continue
        if not isinstance(profile.id, str) or _JOURNEY_ID.fullmatch(profile.id) is None:
            errors.append(f"{entry_field} id must be a valid profile id")
        elif profile.id in _QA_LANE_PROFILE_RESERVED_IDS:
            errors.append(f"{entry_field} id is reserved")
        elif profile.id in seen_ids:
            errors.append(f"{entry_field} id is a duplicate")
        else:
            seen_ids.add(profile.id)
        if not isinstance(profile.journeys, tuple) or not profile.journeys:
            errors.append(f"{entry_field}.journeys must be a non-empty tuple of journey ids")
        elif len(profile.journeys) > QA_LANE_PROFILE_MAX_JOURNEYS:
            errors.append(
                f"{entry_field}.journeys allows at most {QA_LANE_PROFILE_MAX_JOURNEYS} journeys"
            )
        else:
            profile_journeys: set[str] = set()
            for j_index, journey in enumerate(profile.journeys):
                if not isinstance(journey, str) or _JOURNEY_ID.fullmatch(journey) is None:
                    errors.append(f"{entry_field}.journeys[{j_index}] must be a journey id")
                elif journey in profile_journeys:
                    errors.append(f"{entry_field}.journeys[{j_index}] is a duplicate")
                elif journey in assigned_journeys:
                    errors.append(f"{entry_field}.journeys[{j_index}] overlaps another profile")
                else:
                    profile_journeys.add(journey)
                    assigned_journeys.add(journey)
        lane = profile.lane
        lane_field = f"{entry_field}.lane"
        if not isinstance(lane, QaLane):
            errors.append(f"{lane_field} must be a QaLane instance")
        else:
            if not _is_filled(lane.boot):
                errors.append(f"{lane_field}.boot must be a non-empty string")
            if lane.recover is not None and not _is_filled(lane.recover):
                errors.append(f"{lane_field}.recover must be a non-empty string")
            if not isinstance(lane.doctor, tuple):
                errors.append(f"{lane_field}.doctor must be a tuple")
            else:
                for d_index, cmd in enumerate(lane.doctor):
                    if not _is_filled(cmd):
                        errors.append(f"{lane_field}.doctor[{d_index}] must be a non-empty string")
            errors.extend(
                validate_qa_prerequisites(lane.prerequisites, field=f"{lane_field}.prerequisites")
            )
            profile_origin = qa_lane_origin(lane.base_url)
            if profile_origin is None:
                errors.append(
                    f"{lane_field}.base_url must be an http:// or https:// URL with an ASCII host or IP literal and no userinfo"
                )
            elif default_origin is not None and profile_origin != default_origin:
                errors.append(f"{lane_field}.base_url must match qa.lane.base_url origin")
    return errors


def _qa_lane_profiles(
    value: object, default_lane: QaLane | None, problems: list[Finding]
) -> tuple[QaLaneProfile, ...]:
    field = "qa.lane_profiles"
    if not isinstance(value, dict) or not value:
        problems.append(Finding("error", f"{field} must be a non-empty mapping"))
        return ()
    if len(value) > QA_LANE_PROFILE_MAX_COUNT:
        problems.append(Finding("error", f"{field} allows at most {QA_LANE_PROFILE_MAX_COUNT} profiles"))
        return ()
    start = len(problems)
    built: list[QaLaneProfile] = []
    for index, (raw_id, raw_entry) in enumerate(value.items()):
        entry_field = f"{field}[{index}]"
        if not isinstance(raw_entry, dict):
            problems.append(Finding("error", f"{entry_field} must be a mapping"))
            continue
        problems.extend(_unknown_silent(raw_entry, _QA_LANE_PROFILE_KEYS, entry_field, "error"))
        journeys: tuple[str, ...] | None = None
        if "journeys" not in raw_entry:
            problems.append(Finding("error", f"missing required field '{entry_field}.journeys'"))
        else:
            raw_journeys = raw_entry["journeys"]
            if not isinstance(raw_journeys, list) or not raw_journeys:
                problems.append(Finding("error", f"{entry_field}.journeys must be a non-empty list"))
            elif len(raw_journeys) > QA_LANE_PROFILE_MAX_JOURNEYS:
                problems.append(
                    Finding(
                        "error",
                        f"{entry_field}.journeys allows at most {QA_LANE_PROFILE_MAX_JOURNEYS} journeys",
                    )
                )
            else:
                journeys = tuple(raw_journeys)
        lane: QaLane | None = None
        if "lane" not in raw_entry:
            problems.append(Finding("error", f"missing required field '{entry_field}.lane'"))
        elif not isinstance(raw_entry["lane"], dict):
            problems.append(Finding("error", f"{entry_field}.lane must be a mapping"))
        else:
            lane = _qa_lane(
                raw_entry["lane"],
                True,
                problems,
                "error",
                field=f"{entry_field}.lane",
                echo=False,
            )
        if journeys is not None and lane is not None:
            built.append(QaLaneProfile(id=raw_id, journeys=journeys, lane=lane))
    if len(built) == len(value):
        seen_messages = {item.message for item in problems[start:]}
        for message in validate_qa_lane_profiles(tuple(built), default_lane, field=field):
            if message not in seen_messages:
                problems.append(Finding("error", message))
                seen_messages.add(message)
    elif not isinstance(default_lane, QaLane) or qa_lane_origin(default_lane.base_url) is None:
        problems.append(Finding("error", f"{field} requires a valid default qa.lane"))
    if any(item.severity == "error" for item in problems[start:]):
        return ()
    return tuple(
        QaLaneProfile(id=profile.id, journeys=tuple(sorted(profile.journeys)), lane=profile.lane)
        for profile in sorted(built, key=lambda item: item.id)
    )


def _qa_lane_prerequisites(
    lane: dict,
    problems: list[Finding],
    unknown: str,
    *,
    field: str = "qa.lane.prerequisites",
    echo: bool = True,
) -> QaLanePrerequisites:
    raw = lane.get("prerequisites", {})
    if not isinstance(raw, dict):
        problems.append(Finding("error", f"{field} must be a mapping"))
        return QaLanePrerequisites()
    if not echo:
        problems.extend(_unknown_silent(raw, _QA_PREREQUISITE_KEYS, field, unknown))
    elif len(raw) <= QA_PREREQUISITE_MAX_ITEMS and all(
        isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_]{1,64}", key) for key in raw
    ):
        problems.extend(_unknown(raw, _QA_PREREQUISITE_KEYS, field, unknown))
    else:
        problems.append(Finding(unknown, f"unknown field in {field}"))
    values = {}
    for key in sorted(_QA_PREREQUISITE_KEYS):
        items = raw.get(key, [])
        if not isinstance(items, list):
            problems.append(Finding("error", f"{field}.{key} must be a list"))
        elif len(items) > QA_PREREQUISITE_MAX_ITEMS:
            problems.append(Finding("error", f"{field}.{key} allows at most {QA_PREREQUISITE_MAX_ITEMS} items"))
        else:
            values[key] = tuple(items)
    prerequisites = QaLanePrerequisites(**values)
    problems.extend(Finding("error", message) for message in validate_qa_prerequisites(prerequisites, field=field))
    return prerequisites


def _qa_lane(
    value: object,
    required: bool,
    problems: list[Finding],
    unknown: str = "error",
    *,
    field: str = "qa.lane",
    echo: bool = True,
) -> QaLane | None:
    lane = _qa_mapping(value, field, _QA_LANE_KEYS, problems, unknown, echo=echo)
    prerequisites = _qa_lane_prerequisites(
        lane, problems, unknown, field=f"{field}.prerequisites", echo=echo
    )
    boot = _qa_text(lane.get("boot"), f"{field}.boot", problems)
    recover = _qa_text(lane.get("recover"), f"{field}.recover", problems)
    doctor = _qa_list(lane.get("doctor"), f"{field}.doctor", _is_filled, "a non-empty string", problems)
    base_url = lane.get("base_url")
    if base_url is not None and (not isinstance(base_url, str) or _URL.fullmatch(base_url) is None):
        problems.append(Finding("error", f"{field}.base_url must be an http:// or https:// URL"))
    for key in ("boot", "base_url"):
        if required and lane.get(key) is None:
            problems.append(Finding("error", f"missing required field '{field}.{key}'"))
    if boot is None or not isinstance(base_url, str):
        return None
    return QaLane(boot=boot, base_url=base_url, doctor=doctor, recover=recover, prerequisites=prerequisites)


def _qa_mapping(
    value: object,
    field: str,
    keys: set[str],
    problems: list[Finding],
    unknown: str = "error",
    *,
    echo: bool = True,
) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append(Finding("error", f"{field} must be a mapping"))
        return {}
    if echo:
        problems.extend(_unknown(value, keys, field, unknown))
    else:
        problems.extend(_unknown_silent(value, keys, field, unknown))
    return value


def _qa_choice(
    value: object, field: str, allowed: tuple[str, ...], problems: list[Finding]
) -> str | None:
    if value is None:
        return None
    if value not in allowed:
        problems.append(Finding("error", f"{field} must be {_either(allowed)}"))
        return None
    return str(value)


def _either(allowed: tuple[str, ...]) -> str:
    return ", ".join(allowed[:-1]) + " or " + allowed[-1]


def _qa_int(
    value: object,
    field: str,
    low: int,
    high: int | None,
    default: int,
    problems: list[Finding],
) -> int:
    if value is None:
        return default
    if not is_strict_int(value) or value < low or (high is not None and value > high):
        rule = "a positive integer" if high is None else f"an integer from {low} to {high}"
        problems.append(Finding("error", f"{field} must be {rule}"))
        return default
    return int(value)


def _qa_text(value: object, field: str, problems: list[Finding]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        problems.append(Finding("error", f"{field} must be a non-empty string"))
        return None
    return value


def _qa_list(
    value: object, field: str, valid: Callable[[object], bool], rule: str, problems: list[Finding]
) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        problems.append(Finding("error", f"{field} must be a list"))
        return ()
    for index, item in enumerate(value):
        if not valid(item):
            problems.append(Finding("error", f"{field}[{index}] must be {rule}"))
    return tuple(value)


def _is_filled(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_env_name(value: object) -> bool:
    return (
        _is_filled(value)
        and "=" not in value
        and "://" not in value
        and not any(char.isspace() for char in value)
    )


def _positive(
    plan: dict, key: str, default: int, findings: list[Finding], severity: str
) -> int:
    value = plan.get(key, default)
    if not is_strict_int(value) or value < 1:
        findings.append(Finding(severity, f"plan.{key} must be a positive integer"))
        return default
    return int(value)


def _padding_factor(plan: dict, default: float, findings: list[Finding], severity: str) -> float:
    value = plan.get("padding_factor", default)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            factor = float(value)
        except OverflowError:
            factor = math.inf
        if math.isfinite(factor) and factor >= 1:
            return factor
    findings.append(Finding(severity, "plan.padding_factor must be a finite number of at least 1"))
    return default


def _path_list(value: object, name: str, findings: list[Finding]) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        findings.append(Finding("error", f"{name} must be a list"))
        return ()
    paths: list[str] = []
    for index, item in enumerate(value):
        if isinstance(item, str) and is_repo_glob(item.removesuffix("/")):
            paths.append(item)
        else:
            findings.append(
                Finding(
                    "error",
                    f"{name}[{index}] must be a repo-relative path or glob",
                )
            )
    return tuple(paths)


def _human_reviewers(value: object, findings: list[Finding]) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        findings.append(Finding("error", "human_reviewers must be a list"))
        return ()
    logins: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str) or _LOGIN.fullmatch(item) is None:
            findings.append(Finding("error", f"human_reviewers[{index}] must be a GitHub login"))
        elif item.casefold() in seen:
            findings.append(Finding("error", f"human_reviewers[{index}] is listed twice"))
        else:
            seen.add(item.casefold())
            logins.append(item)
    return tuple(logins)


def is_repo_glob(value: object) -> bool:
    return (
        isinstance(value, str)
        and _GLOB.fullmatch(value) is not None
        and not value.startswith("/")
        and ".." not in value.split("/")
        and "" not in value.split("/")
    )


def _skills(data: dict, findings: list[Finding]) -> tuple[str, ...] | None:
    if "skills" not in data:
        findings.append(Finding("error", "missing required field 'skills'"))
        return None
    value = data["skills"]
    if not isinstance(value, list):
        findings.append(Finding("error", "skills must be a list"))
        return None
    names: list[str] = []
    ok = True
    for index, item in enumerate(value):
        if not isinstance(item, str) or _SKILL.fullmatch(item) is None:
            findings.append(Finding("error", f"skills[{index}] must be a skill name"))
            ok = False
        else:
            names.append(item)
    if not ok:
        return None
    return tuple(names)


def _optional_token(data: dict, key: str, findings: list[Finding]) -> str | None:
    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, str) or _MODEL.fullmatch(value) is None:
        findings.append(Finding("error", f"{key} must be a token"))
        return None
    return value


def _optional_bool(data: dict, key: str, findings: list[Finding]) -> bool | None:
    if key not in data:
        return False
    value = data[key]
    if not isinstance(value, bool):
        findings.append(Finding("error", f"{key} must be a boolean"))
        return None
    return value


def _model(value: object, field: str, findings: list[Finding]) -> str | None:
    if not isinstance(value, str) or _MODEL.fullmatch(value) is None:
        findings.append(Finding("error", f"{field} must be a model name"))
        return None
    known_family = _family_name(value) is not None
    known_prefix = any(value.lower().startswith(prefix) for prefix in ADVISORY_MODEL_PREFIXES)
    if not known_family and not known_prefix:
        findings.append(Finding("warning", f"unknown model name {value!r} ({field})"))
    return value


def _yaml_message(exc: Exception) -> str:
    if isinstance(exc, ValueError):
        return str(exc)
    text = " ".join(line.strip() for line in str(exc).splitlines() if line.strip())
    return f"invalid YAML: {text or exc.__class__.__name__}"
