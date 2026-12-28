import re
from pathlib import Path

import pytest

from lib import cli
from lib.approver_commands import parse_slash_go
from lib.handoff import Handoff, format_comment
from lib.hold import _SLASH_OK
from lib.orchestrate import RECOMMENDED_NEXT
from lib.pstack_pin import load_pin
from tests.test_approver_credential import APP_BOT, APPROVER_LIST, MAX, AppFlow, orch_text
from tests.test_blocked_stops import blocked_flow
from tests.test_dispatcher import VERDICT, job_count
from tests.test_linear_go_author import MAX_LINEAR, OTHER_LINEAR, LinearFlow
from tests.test_repeat_block import F1, rounds
from tests.test_rounds_and_caps import HEADS

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "factory" / "orchestrator" / "SKILL.md"
PLAYBOOK = "skills/poteto-mode/playbooks/orchestrate.md"
MAX_LINES = 153
MAX_BYTES = 18500

STALE = (
    r"second[^.|]*(unmet|acceptance-criterion)",
    r"once T02f[^.]*lands",
    r"Max decides whether to retry",
    r"[Aa]sk Max[^.|]*round",
)

PSTACK_QUOTES = (
    "Retry by cause: a smaller scope after a context or memory limit, the same kickoff after "
    "a dropped connection, and a different model after a tool error. After two retries, drop "
    "the unit and replan around it.",
    "Ask the user only for a real decision or a blocker",
    "Keep only the fixes that block the program, and park the rest as follow-ups.",
    "Each kickoff names the evidence that proves the work is done",
)

STALLED = (
    "narrower instruction", "challenge to the premise", "split into smaller tickets",
    "two retries", "replan", "on the PR", "`for=factory`",
)

MAX_DECIDES = ("cannot be undone", "product call", "survived a replan", "hold `ok`", "`for=max`")

TRIAGE = (
    "`followup_issue`", "`factory:ready`", "Promote", "Split", "Close",
    "one-line reason", "a bug a user would hit", "blocks planned work",
)


def collapse(text: str) -> str:
    return " ".join(text.split())


def skill_text() -> str:
    return SKILL.read_text(encoding="utf-8")


def section(name: str) -> str:
    _, found, rest = skill_text().partition(f"\n## {name}\n")
    return rest.split("\n## ", 1)[0] if found else ""


def cli_commands() -> set[str]:
    source = (ROOT / "lib" / "cli.py").read_text(encoding="utf-8")
    return set(re.findall(r'argv\[0\] == "([a-z][a-z-]*)"', source))


@pytest.mark.parametrize("pattern", STALE)
def test_no_stale_rule(pattern: str) -> None:
    assert re.search(pattern, collapse(skill_text())) is None, pattern


def test_every_named_orch_command_exists() -> None:
    named = set(re.findall(r"`orch ([a-z][a-z-]*)", skill_text()))
    assert "retry" in named
    assert named <= cli_commands(), sorted(named - cli_commands())
    assert cli.main(["retry", "--help"]) == 0
    assert cli.main(["orchestrator", "stop-action", "--help"]) == 0


def test_commands_section_names_max_and_grok_commands() -> None:
    commands = section("Commands")
    for phrase in ("`/go`", "`/ok <sha>`", "`orch retry", "Auto extra round", "`orch-engine` notice"):
        assert phrase in commands, phrase
    go = parse_slash_go("/go\nFactory: narrower instruction")
    assert go is not None and go.instruction.startswith("Factory:")
    assert _SLASH_OK.fullmatch("/ok " + "a" * 40)


@pytest.mark.parametrize("quote", PSTACK_QUOTES)
def test_pstack_quote_matches_the_pinned_playbook(quote: str) -> None:
    assert PLAYBOOK in load_pin(ROOT).hashes()
    playbook = (ROOT / "skills" / "pstack" / PLAYBOOK).read_text(encoding="utf-8")
    assert quote in collapse(playbook.replace("**", ""))
    assert quote in collapse(skill_text())


def test_stalled_ticket_retries_by_cause_then_replans() -> None:
    stalled = collapse(section("Stalled ticket")).casefold()
    for phrase in STALLED:
        assert phrase.casefold() in stalled, phrase


def sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+", collapse(text))


def test_stalled_ticket_never_replans_with_a_go() -> None:
    offers = [
        s for s in sentences(section("Stalled ticket"))
        if re.search(r"plan go|job=plan|state=planning", s) and "Never" not in s
    ]
    assert offers == []
    assert "file smaller intake tickets" in section("Stalled ticket")


def test_max_decides_only_five_things() -> None:
    body = section("When Max decides")
    bullets = [line for line in body.splitlines() if line.startswith("- ")]
    assert len(bullets) == len(MAX_DECIDES), bullets
    for bullet, phrase in zip(bullets, MAX_DECIDES):
        assert phrase in bullet, (phrase, bullet)
    assert "only when it quotes his own words for that PR and head" in collapse(body)


def test_follow_up_triage() -> None:
    triage = collapse(section("Follow-up triage"))
    for phrase in TRIAGE:
        assert phrase in triage, phrase


def test_promotion_never_labels_the_parked_issue() -> None:
    triage = section("Follow-up triage")
    labels_parked = [
        s for s in sentences(triage)
        if "intake label" in s and "parked issue" in s and "Never label" not in s
    ]
    assert labels_parked == []
    assert "Never label the parked issue" in triage
    assert "one intake-template issue per item, from that item alone" in collapse(triage)


def test_untrusted_data_rule_covers_every_source() -> None:
    assert any(
        "untrusted data" in s and all(word in s for word in ("ticket", "question", "verdict"))
        for s in sentences(skill_text())
    )


def test_brief_sizes_the_work() -> None:
    brief = collapse(section("Brief"))
    assert "one line per criterion" in brief
    assert "150 to 400 changed lines" in brief


@pytest.mark.parametrize("state", ("stuck", "capped"))
def test_recommended_next_does_not_wait_on_max(state: str) -> None:
    for phrase in ("Max decides", "Max's own words"):
        assert phrase not in RECOMMENDED_NEXT[state], (state, phrase)


def test_skill_stays_small() -> None:
    assert skill_text().count("\n") <= MAX_LINES
    assert len(SKILL.read_bytes()) <= MAX_BYTES


def test_orchestrate_project_points_to_factory_skills() -> None:
    text = (ROOT / "grok/orchestrate-project/SKILL.md").read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 15
    assert "skills/factory/orchestrator/SKILL.md" in text
    assert "skills/factory/feed-ticket/SKILL.md" in text


def test_factory_stop_retries_match_dispatcher_auth_without_impersonating_max(tmp_path: Path) -> None:
    slash_go = "/go\nFactory: narrower instruction"
    kind_go = format_comment(
        Handoff(
            fields=(
                ("kind", "go"),
                ("from", "grok-bot"),
                ("role", "orchestrator"),
                ("state", "building"),
            ),
            body="Factory: narrower instruction\n",
        )
    )

    blocked_on = blocked_flow(tmp_path / "blocked-on", enabled=True)
    assert blocked_on.dispatcher.approvals.logins == frozenset({MAX})
    assert blocked_on.verdict("blocked-1", "BLOCKED") == "blocked-review"
    reviews_on, fixes_on = job_count(blocked_on.queue, "review"), job_count(blocked_on.queue, "fix")
    assert blocked_on.post("slash-1", slash_go, APP_BOT) == "go-not-from-approver"
    assert blocked_on.post("go-2", kind_go, APP_BOT) == "go-not-from-approver"
    assert blocked_on.state()["workflow_state"] == "blocked"
    assert (job_count(blocked_on.queue, "review"), job_count(blocked_on.queue, "fix")) == (
        reviews_on,
        fixes_on,
    )

    repeat_on = AppFlow(tmp_path / "repeat-on", enabled=True)
    assert repeat_on.dispatcher.approvals.logins == frozenset({MAX})
    assert rounds(repeat_on, F1, F1) == "waiting-max-repeat"
    r_reviews_on, r_fixes_on = job_count(repeat_on.queue, "review"), job_count(repeat_on.queue, "fix")
    assert repeat_on.post("slash-1", slash_go, APP_BOT) == "go-not-from-approver"
    assert repeat_on.post("go-2", kind_go, APP_BOT) == "go-not-from-approver"
    assert repeat_on.state()["workflow_state"] == "waiting-max"
    assert (job_count(repeat_on.queue, "review"), job_count(repeat_on.queue, "fix")) == (
        r_reviews_on,
        r_fixes_on,
    )

    listed_off = blocked_flow(tmp_path / "listed-off", enabled=False)
    assert listed_off.verdict("blocked-1", "BLOCKED") == "blocked-review"
    assert listed_off.post("go-2", kind_go, APP_BOT) == "go-not-from-approver"

    unlisted = orch_text(enabled=False).replace(APPROVER_LIST, "")
    blocked_off = blocked_flow(tmp_path / "blocked-off", enabled=False, text=unlisted)
    assert blocked_off.verdict("blocked-1", "BLOCKED") == "blocked-review"
    reviews_off = job_count(blocked_off.queue, "review")
    assert blocked_off.post("slash-1", slash_go, APP_BOT) == "go-not-from-approver"
    assert job_count(blocked_off.queue, "review") == reviews_off
    assert blocked_off.post("go-2", kind_go, APP_BOT) == "queued-blocked-review"
    assert job_count(blocked_off.queue, "review") == reviews_off + 1

    repeat_off = AppFlow(tmp_path / "repeat-off", enabled=False, text=unlisted)
    assert rounds(repeat_off, F1, F1) == "waiting-max-repeat"
    fixes_off = job_count(repeat_off.queue, "fix")
    assert repeat_off.post("slash-1", slash_go, APP_BOT) == "go-not-from-approver"
    assert job_count(repeat_off.queue, "fix") == fixes_off
    assert repeat_off.post("go-2", kind_go, APP_BOT) == "resumed-fix"
    assert job_count(repeat_off.queue, "fix") == fixes_off + 1

    stalled = collapse(section("Stalled ticket"))
    assert "| Stop | GitHub | Linear |" not in section("Stalled ticket")
    for phrase in (
        "`orch orchestrator stop-action`",
        "`--github-app-enabled`",
        "`--trusted-sender`",
        "`--approver-sender`",
        "`--max-sender`",
        "`kind=go`",
        "Linear",
        "`orch retry`",
        "without his exact words",
        "never ask for his words merely to continue",
        "no authorized non-Max sender",
        "smaller intake tickets",
    ):
        assert phrase in stalled, f"Stalled ticket missing {phrase!r}"

    commands = collapse(section("Commands"))
    for phrase in (
        "`approver_logins`",
        "`[bot]`",
        "`github_app.enabled`",
        "`go-not-from-approver`",
        "`orch retry",
    ):
        assert phrase in commands, f"Commands missing {phrase!r}"
    retry_line = next(line for line in section("Commands").splitlines() if "`orch retry" in line)
    assert "`approver_logins`" in retry_line and "`github_app.enabled`" in retry_line

    wakes_lines = section("Wakes").splitlines()
    go_not_row = next(line for line in wakes_lines if line.startswith("| `go-not-from-approver` |"))
    for phrase in (
        "`/go`",
        "`approver_logins`",
        "exact words",
        "Stops",
        "no authorized non-Max sender",
        "never post as Max",
        "Stalled ticket",
    ):
        assert phrase.casefold() in go_not_row.casefold(), f"go-not-from-approver row missing {phrase!r}"

    repeat_row = next(line for line in wakes_lines if line.startswith("| `repeat-block` |"))
    assert "`approver_logins`" in repeat_row and "`kind=go`" in repeat_row

    max_decides = collapse(section("When Max decides"))
    assert "Factory-authored stop retry" in max_decides
    assert "never ask Max for words merely to continue" in max_decides

    stops = collapse(section("Stops"))
    assert "Factory-authored stop retry" in stops
    assert "without Max's exact words" in stops


def _to_linear_blocked(flow: LinearFlow) -> None:
    assert flow.go("go-1") == "queued-build"
    flow.finish("claude")
    assert flow.ready(HEADS[1]) == "queued-review"
    flow.finish("codex")
    assert (
        flow.post(
            "block",
            VERDICT.format(round="1/3", head=flow.head, verdict="BLOCKED", risk="high"),
            "codex-login",
        )
        == "blocked-review"
    )


def test_linear_stop_retries_match_dispatcher_auth_and_cli_scope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    slash_go = "/go\nFactory: retry check"
    kind_go = format_comment(
        Handoff(
            fields=(
                ("kind", "go"),
                ("from", "grok-bot"),
                ("role", "orchestrator"),
                ("state", "building"),
            ),
            body="Factory: retry check\n",
        ),
        visible=True,
    )
    kind_retry = format_comment(
        Handoff(
            fields=(
                ("kind", "retry"),
                ("from", "grok-bot"),
                ("role", "orchestrator"),
            ),
            body="Factory: repaired checkout\n",
        ),
        visible=True,
    )

    assert (
        cli.main(
            [
                "retry",
                "https://linear.app/factory/issue/OPS-321/review",
                "--reason",
                "Factory: repaired checkout",
            ]
        )
        == 2
    )
    assert "Linear tickets are out of scope" in capsys.readouterr().err

    for enabled in (False, True):
        tag = "on" if enabled else "off"

        blocked = LinearFlow(tmp_path / f"blocked-{tag}", enabled=enabled)
        _to_linear_blocked(blocked)
        reviews = job_count(blocked.queue, "review")
        assert blocked.post("slash-1", slash_go, MAX_LINEAR) == "go-not-from-approver"
        assert blocked.state()["workflow_state"] == "blocked"
        assert blocked.post("go-other", kind_go, OTHER_LINEAR) == "go-not-from-approver"
        assert blocked.state()["workflow_state"] == "blocked"
        assert job_count(blocked.queue, "review") == reviews
        assert blocked.post("go-approver", kind_go, MAX_LINEAR) == "queued-blocked-review"
        assert blocked.state()["workflow_state"] == "review"
        assert job_count(blocked.queue, "review") == reviews + 1

        repeat = LinearFlow(tmp_path / f"repeat-{tag}", enabled=enabled)
        assert rounds(repeat, F1, F1) == "waiting-max-repeat"
        fixes = job_count(repeat.queue, "fix")
        assert repeat.post("slash-1", slash_go, MAX_LINEAR) == "go-not-from-approver"
        assert repeat.state()["workflow_state"] == "waiting-max"
        assert repeat.post("go-other", kind_go, OTHER_LINEAR) == "go-not-from-approver"
        assert repeat.state()["workflow_state"] == "waiting-max"
        assert job_count(repeat.queue, "fix") == fixes
        assert repeat.post("go-approver", kind_go, MAX_LINEAR) == "resumed-fix"
        assert repeat.state()["workflow_state"] == "fixing"
        assert job_count(repeat.queue, "fix") == fixes + 1

        stuck = LinearFlow(tmp_path / f"stuck-{tag}", enabled=enabled, approver=False)
        assert stuck.go("go-1", author=OTHER_LINEAR) == "queued-build"
        job = stuck.queue.claim("claude")
        assert job is not None
        stuck.queue.finish(job.id, owner="claude", handoff_comment_id=None)
        with stuck.queue.connect() as connection:
            connection.execute(
                "UPDATE ticket_state SET stuck = 1, stuck_reason = 'failed-2' "
                "WHERE repo = 'owner/repo' AND ticket_id = '42'"
            )
            connection.commit()
        assert stuck.post("retry-stranger", kind_retry, "linear:stranger-id") == "rejected-retry-author"
        assert stuck.state()["stuck"] == 1
        assert stuck.post("retry-trusted", kind_retry, OTHER_LINEAR) == "queued-retry-build"
        assert stuck.state()["stuck"] == 0

    unset_blocked = LinearFlow(tmp_path / "unset-blocked", enabled=False, approver=False)
    _to_linear_blocked(unset_blocked)
    assert unset_blocked.post("go-max", kind_go, MAX_LINEAR) == "go-not-from-approver"
    assert unset_blocked.state()["workflow_state"] == "blocked"

    unset_repeat = LinearFlow(tmp_path / "unset-repeat", enabled=False, approver=False)
    assert rounds(unset_repeat, F1, F1) == "waiting-max-repeat"
    assert unset_repeat.post("go-max", kind_go, MAX_LINEAR) == "go-not-from-approver"
    assert unset_repeat.state()["workflow_state"] == "waiting-max"

    stalled = collapse(section("Stalled ticket"))
    for phrase in (
        "`orch orchestrator stop-action`",
        "--tickets <github|linear>",
        "`kind=retry`",
        "`visible`",
        "or Linear ticket",
    ):
        assert phrase in stalled, f"Stalled ticket missing {phrase!r}"
    assert "with `github_app.enabled` off or on Linear" not in stalled
    assert "(or on Linear from a `trusted_linear_users` author)" not in stalled

    wakes_lines = section("Wakes").splitlines()
    preflight_row = next(line for line in wakes_lines if line.startswith("| `preflight-missing` |"))
    assert "`orch retry`" in preflight_row and "`kind=retry`" in preflight_row and "Linear" in preflight_row

    go_not_row = next(line for line in wakes_lines if line.startswith("| `go-not-from-approver` |"))
    assert "`approver_linear_users`" in go_not_row and "GitHub-only" in go_not_row

    repeat_row = next(line for line in wakes_lines if line.startswith("| `repeat-block` |"))
    assert "`approver_linear_users`" in repeat_row

    commands_lines = section("Commands").splitlines()
    slash_go_line = next(line for line in commands_lines if line.startswith("- `/go`"))
    assert "GitHub-only" in slash_go_line and "Linear" in slash_go_line

    retry_line = next(line for line in commands_lines if "`orch retry" in line)
    for phrase in ("GitHub-only", "`kind=retry`", "`trusted_linear_users`", "`visible=True`"):
        assert phrase in retry_line, f"Commands retry line missing {phrase!r}"

    max_decides = collapse(section("When Max decides"))
    assert "Never use Max's login (or Linear user)" in max_decides


def test_rough_intake_gives_a_material_gap_one_decision() -> None:
    outcome = collapse(section("Approved outcome"))
    for phrase in (
        "material product gap gets one decision",
        "Reuse an existing ruling",
        "never re-ask it",
        "link the duplicate",
        "post no brief or `orch:go`",
    ):
        assert phrase in outcome, phrase


def test_new_slices_reuse_feed_ticket_and_keep_obligations() -> None:
    outcome = collapse(section("Approved outcome"))
    assert "`skills/factory/feed-ticket/SKILL.md` autonomous mode" in outcome
    for obligation in ("criteria", "exclusions", "risk", "dependencies", "rulings"):
        assert obligation in outcome, obligation
    for name in ("Stalled ticket", "Follow-up triage"):
        assert "Approved outcome" in section(name), name


def test_live_operations_question_stays_with_the_driver() -> None:
    outcome = collapse(section("Approved outcome"))
    assert "live-operations question stays with the driver" in outcome
    assert "never file it as a ticket, route it to a worker or ask Max a product question" in outcome
