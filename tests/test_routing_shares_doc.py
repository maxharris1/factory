from pathlib import Path

import pytest

from lib import routing_settings
from lib.dashboard_pages.routing_editor import DIFFICULTY, FLAGS
from tests.spec_docs import spec_text

ROOT = Path(__file__).resolve().parents[1]
DECISION = (ROOT / "docs/decisions/1833-routing-shares-editor.md").read_text()
GEMINI = (ROOT / "docs/decisions/1830-gemini-shares.md").read_text()
SPEC = spec_text()
SPEC_LINES = SPEC.splitlines()
ROUTING_BULLET = next(line for line in SPEC_LINES if line.startswith("- `routing` is optional"))
SETTINGS_PARAGRAPH = next(line for line in SPEC_LINES if line.startswith("- **Settings apply path"))
WORDS = (
    "Can a long-term fix to be to allow us to configure the model preference selection algorithm from the UI, "
    "ideally for each model type? We can select the allowed roles and percentage distribution across those roles, "
    "all adding up to a hundred."
)
IN_ROUTING_AUDIT = (*routing_settings.REASONS, "changed", "not-approver")
SETTINGS_AUDIT_ONLY = ("no-routing-config", "no-orch-db", "routing-db", "bad-keys", "bad-op")


def _section(doc: str, heading: str) -> str:
    start = doc.index(f"\n{heading}\n") + len(heading) + 2
    rest = doc[start:]
    ends = [i for i in (rest.find("\n## "), rest.find("\n### ")) if i >= 0]
    return rest[: min(ends)] if ends else rest


def test_the_spec_routing_bullet_records_max_and_the_override_rules() -> None:
    assert f"Max at 7:30 PM ET on 2026-11-27: \"{WORDS}\"" in ROUTING_BULLET
    assert (
        "A saved override lives in `orch.db` (`routing_audit`), outside tracked `config/routing.yml`" in ROUTING_BULLET
    )
    assert "Reset to defaults returns to the tracked defaults in `config/routing.yml`." in ROUTING_BULLET
    assert "Only repos whose `factory.md` has a `routing:` block are affected." in ROUTING_BULLET
    assert "A re-build follows the stored build route, and a ticket's first fix draws from the tracked `shares.gemini.fix`, which an override does not change" in ROUTING_BULLET
    assert "Decision `docs/decisions/1833-routing-shares-editor.md`." in ROUTING_BULLET


def test_the_spec_settings_paragraph_names_the_routing_target() -> None:
    assert 'A body with `target: "routing"`' in SETTINGS_PARAGRAPH
    assert "reads no `machines.yml` and restarts nothing" in SETTINGS_PARAGRAPH


def test_the_decision_file_heads_with_the_decision_words_when_and_source() -> None:
    assert DECISION.startswith("# #1833: Routing shares editor\n")
    assert "- **Decision:** " in DECISION
    assert f"- **Max's words:** \"{WORDS}\"" in DECISION
    assert "- **When:** 2026-11-27, 7:30 PM ET, by Max." in DECISION
    assert "- **Source:** https://github.com/maxharris1/factory/issues/1833" in DECISION


def test_the_decision_file_states_the_draw_rule_for_several_harnesses() -> None:
    draw = _section(DECISION, "## How the draw works with several harnesses")
    assert '`sha256("<repo>#<ticket>:<role>")`' in draw
    assert "laid end to end from 0, and the harness whose range holds the value is drawn" in draw
    assert "the remaining build shares are rescaled to total 100% when they total more than 0" in draw
    assert "A review entry in the builder's family gets a chance of 0." in draw
    assert "`min(1, share / (1 - c))`" in draw
    assert "If the capped review chances total more than 1, each is divided by that total." in draw
    assert "`share / (1 - c)`, where" not in draw


def test_the_decision_file_says_c_is_zero_without_a_made_build_draw() -> None:
    draw = _section(DECISION, "## How the draw works with several harnesses")
    assert "`c` is 0 for every family when the ticket has no build draw or a guard skipped the drawn builder" in draw
    assert "each review chance is then its share, capped at 1" in draw


def test_the_decision_file_says_shares_are_targets_not_frequencies() -> None:
    draw = _section(DECISION, "## How the draw works with several harnesses")
    assert "Saved and tracked shares are targets, not the frequencies the factory reaches." in draw


def test_the_decision_file_qualifies_the_build_rescaling() -> None:
    draw = _section(DECISION, "## How the draw works with several harnesses")
    drift = _section(DECISION, "## When `config/routing.yml` changes under a saved override")
    for section in (draw, drift):
        assert "rescaled to total 100% when they total more than 0" in section
        assert "rescaled to total 100%." not in section
    assert "every remaining build chance is 0, nobody wins the draw and the ticket takes the build list order" in drift
    assert "If no build entry remains, every harness in the build pool is off" in drift
    assert "the ticket is queued `stuck` with `no eligible candidate for role 'build'`" in drift


def test_the_decision_file_says_a_draw_nobody_wins_records_the_last_entrys_skip_reason() -> None:
    draw = _section(DECISION, "## How the draw works with several harnesses")
    drift = _section(DECISION, "## When `config/routing.yml` changes under a saved override")
    assert (
        "A value past every range takes the list order, and `routing.sample` records the last entry as not "
        "picked, with a `skipped_reason` only when a guard or the cross-family rule supplies one for that entry."
        in draw
    )
    assert (
        "`routing.sample` records the last remaining entry with its share and chance of 0, not picked, and with "
        "a `skipped_reason` only when a guard supplies one for that entry, such as `usage-held`, even though the "
        "ticket builds on another harness." in drift
    )
    assert "not picked and with no `skipped_reason`" not in DECISION


def test_the_decision_file_says_a_review_share_is_capped_by_the_builds_outside_its_family() -> None:
    draw = _section(DECISION, "## How the draw works with several harnesses")
    assert "its long-run review share is at most the fraction of builds outside its family" in draw
    assert "80% Claude builds and 80% Claude reviews is valid, but Claude reviews at most about 20%" in draw
    assert "Claude draws 0.9 and Codex 0.1" in draw
    assert "When every review entry is in the builder's family, none is excluded" in draw
    assert "`skipped_reason: same-family`" in draw


def test_the_decision_file_says_which_guards_apply_to_which_harnesses() -> None:
    draw = _section(DECISION, "## How the draw works with several harnesses")
    assert "`refused`, `signed-out` and `usage-held` apply to every drawn harness." in draw
    assert (
        "`low-headroom` and `builds-in-flight` apply only to a harness with a `shares.<harness>` block in "
        "`config/routing.yml`" in draw
    )
    assert "a drawn Claude or Codex is never skipped for low headroom or builds in flight" in draw


def test_the_decision_file_names_the_save_and_reset_bodies_apart() -> None:
    where = _section(DECISION, "## Where it lives")
    assert '`{target: "routing", op: "save", expect, value}`' in where
    assert '`{target: "routing", op: "reset", expect}` with no `value`' in where
    assert "{target: \"routing\", op, expect, value}" not in where


def test_the_decision_file_says_named_routes_and_factory_md_slots_take_no_draw_and_ignore_toggles() -> None:
    scope = _section(DECISION, "## Which tickets the shares reach")
    toggle = _section(DECISION, "## What a toggle does")
    assert "A `go` that names `builder=` or `reviewer=` reads no override and takes no draw for either side." in scope
    assert "A side a `factory.md` slot overrides keeps that slot's pool and takes no draw." in scope
    assert "only a side whose pool comes from `config/routing.yml`" in scope
    assert "never removes a harness from a `factory.md` slot's pool or from a `go` that names it" in toggle


def test_the_decision_file_says_what_a_toggle_does() -> None:
    assert (
        "Turning a harness off removes it from that role's `config/routing.yml` pool, so it is not a fallback there "
        "either." in DECISION
    )
    assert "`empty-pool`" in DECISION


@pytest.mark.parametrize(
    ("difficulty", "effect"),
    [
        ("hard", "`share * weight / 1.25`"),
        ("any", "splits what the leaning harnesses leave"),
        ("easy", "`share * (2.5 - weight) / 1.25`"),
    ],
)
def test_the_decision_file_says_what_each_difficulty_does(difficulty: str, effect: str) -> None:
    label = f"- `{difficulty}` (`{DIFFICULTY[difficulty]}`)"
    line = next(line for line in DECISION.splitlines() if line.startswith(label))
    assert effect in line


@pytest.mark.parametrize("reason", IN_ROUTING_AUDIT)
def test_the_decision_file_lists_each_routing_audit_refusal_under_routing_audit(reason: str) -> None:
    listed = _section(DECISION, "### Recorded in `routing_audit` and Recent changes")
    assert any(line.startswith(f"- `{reason}`: ") for line in listed.splitlines())


@pytest.mark.parametrize("reason", SETTINGS_AUDIT_ONLY)
def test_the_decision_file_lists_each_applier_outcome_under_settings_audit_only(reason: str) -> None:
    listed = _section(DECISION, "### Recorded only in `settings-audit.jsonl`")
    assert any(line.startswith(f"- `{reason}`: ") for line in listed.splitlines())


def test_the_decision_file_never_promises_a_routing_audit_entry_for_every_refusal() -> None:
    assert "Every save, reset and refusal adds one entry." not in DECISION
    assert "Every save or reset that reaches `lib/routing_settings.py` adds one entry" in DECISION
    only = _section(DECISION, "### Recorded only in `settings-audit.jsonl`")
    assert "add no `routing_audit` entry and never show in Recent changes" in only
    assert "A missing `orch.db` is never created." in only


def test_the_decision_file_says_what_a_routing_yml_change_does_under_an_override() -> None:
    drift = _section(DECISION, "## When `config/routing.yml` changes under a saved override")
    assert "Shares are keyed by harness, so a model change in `config/routing.yml` carries through." in drift
    assert f"flags it `{FLAGS['unmentioned']}` only when the override names no setting for that harness" in drift
    assert "A harness the override names, with no share for the newly listed role, is off with no flag." in drift
    assert "A builder that leaves the build pool drops out of the build draw" in drift
    assert "A reviewer that leaves the review pool keeps its review share and its range in the draw" in drift
    assert "the other review chances are not rescaled" in drift
    assert drift.count(f"flags it `{FLAGS['unlisted']}`") == 2
    assert "the others are rescaled, and the panel" not in drift


def test_the_decision_file_says_how_to_return_to_the_defaults() -> None:
    reset = _section(DECISION, "## Returning to the defaults")
    assert "Reset to defaults appends a `reset` entry" in reset
    assert "the tracked shares of the current `config/routing.yml`" in reset
    assert "every harness listed for a role is on again and the drift flags clear" in reset
    assert "Nothing ever writes `config/routing.yml`" in reset
    assert "Nothing ever writes `config/routing.yml`." in DECISION


def test_the_gemini_decision_links_to_the_editor_decision() -> None:
    assert "](1833-routing-shares-editor.md)" in GEMINI


@pytest.mark.parametrize("doc", [ROUTING_BULLET, DECISION])
def test_the_docs_place_the_editor_beside_an_unchanged_role_routing_panel(doc: str) -> None:
    assert "net-new Routing shares panel on the System page, beside the read-only Role routing table" in doc
    assert "The Role routing panel is unchanged." in doc
    assert "A save applies at the next settings pass, with no restart." in doc
