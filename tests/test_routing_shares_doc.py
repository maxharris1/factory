from pathlib import Path

import pytest

from lib import routing_settings
from lib.dashboard_pages.routing_editor import DIFFICULTY, FLAGS

ROOT = Path(__file__).resolve().parents[1]
DECISION = (ROOT / "docs/decisions/1833-routing-shares-editor.md").read_text()
GEMINI = (ROOT / "docs/decisions/1830-gemini-shares.md").read_text()
SPEC = (ROOT / "docs/SPEC.md").read_text()
SPEC_LINES = SPEC.splitlines()
ROUTING_BULLET = next(line for line in SPEC_LINES if line.startswith("- `routing` is optional"))
SETTINGS_PARAGRAPH = next(line for line in SPEC_LINES if line.startswith("- **Settings apply path"))
WORDS = (
    "Can a long-term fix to be to allow us to configure the model preference selection algorithm from the UI, "
    "ideally for each model type? We can select the allowed roles and percentage distribution across those roles, "
    "all adding up to a hundred."
)
AUDITED = (*routing_settings.REASONS, "changed", "not-approver", "no-routing-config", "no-orch-db", "routing-db")


def test_the_spec_routing_bullet_records_max_and_the_override_rules() -> None:
    assert f"Max at 7:30 PM ET on 2026-11-27: \"{WORDS}\"" in ROUTING_BULLET
    assert (
        "A saved override lives in `orch.db` (`routing_audit`), outside tracked `config/routing.yml`" in ROUTING_BULLET
    )
    assert "Reset to defaults returns to the tracked defaults in `config/routing.yml`." in ROUTING_BULLET
    assert "Only repos whose `factory.md` has a `routing:` block are affected." in ROUTING_BULLET
    assert "A `fix` follows the stored build route, not the shares." in ROUTING_BULLET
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
    assert '`sha256("<repo>#<ticket>:<role>")`' in DECISION
    assert "laid end to end from 0, and the harness whose range holds the value is drawn" in DECISION
    assert "rescaled to total 100%" in DECISION
    assert "`share / (1 - c)`" in DECISION
    assert "A review entry in the builder's family gets no range." in DECISION


def test_the_decision_file_says_what_a_toggle_does() -> None:
    assert "Turning a harness off removes it from that role's pool, so it is not a fallback either." in DECISION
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


@pytest.mark.parametrize("reason", AUDITED)
def test_the_decision_file_explains_each_refusal_reason(reason: str) -> None:
    assert any(line.startswith(f"- `{reason}`: ") for line in DECISION.splitlines())


def test_the_decision_file_says_what_a_routing_yml_change_does_under_an_override() -> None:
    assert "Shares are keyed by harness, so a model change in `config/routing.yml` carries through." in DECISION
    assert f"flags it `{FLAGS['unmentioned']}`" in DECISION
    assert f"flags it `{FLAGS['unlisted']}`" in DECISION


def test_the_decision_file_says_how_to_return_to_the_defaults() -> None:
    assert "## Returning to the defaults" in DECISION
    assert "Reset to defaults appends a `reset` entry" in DECISION
    assert "Nothing ever writes `config/routing.yml`." in DECISION


def test_the_gemini_decision_links_to_the_editor_decision() -> None:
    assert "](1833-routing-shares-editor.md)" in GEMINI


@pytest.mark.parametrize("doc", [ROUTING_BULLET, DECISION])
def test_the_docs_place_the_editor_beside_an_unchanged_role_routing_panel(doc: str) -> None:
    assert "net-new Routing shares panel on the System page, beside the read-only Role routing table" in doc
    assert "The Role routing panel is unchanged." in doc
    assert "A save applies at the next settings pass, with no restart." in doc
