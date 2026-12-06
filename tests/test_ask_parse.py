import importlib.util
from pathlib import Path
from typing import get_args

import pytest

from lib.dispatch.constants import _QUESTIONS_HEADING
from lib.dispatch.helpers import _comment_link
from lib.dispatch.questions import _offers
from lib.dispatch.types import Comment
from lib.dispatch.verdict.repeat import STOP_OPTIONS, Stop, StopExchange, _quote, stop_question
from lib.evidence.findings import blocking_ids
from lib.handoff import parse_comment
from lib.markdown_items import list_item_leads
from lib.orchestrate import ClassifiedQuestion, questions_comment
from tests.test_evidence_findings import R2, ROUND_1, ROUND_2

SERVER_PATH = Path(__file__).resolve().parents[1] / "deploy" / "factory-dashboard-http.py"
spec = importlib.util.spec_from_file_location("factory_dashboard_http_ask", SERVER_PATH)
assert spec is not None and spec.loader is not None
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

AGENT_BODY = """<!-- orch:v1 kind=questions from=claude-bot role=builder -->
The ticket leaves one call open.

- [product] Should the cap apply per session or per approver?
  - Per session: each browser gets its own 30 reads.
  - Per approver: one budget across browsers.
  Default: Per session
- [observable] Does the server already log the query string?
- Is the 60 second cache long enough?
  1. Yes
  2. No, use 300 seconds
"""

WRITTEN = questions_comment(
    "Add a read cap.\n- keep the cache as it is",
    [
        ClassifiedQuestion("Which colour should the widget be?", "product"),
        ClassifiedQuestion("Cap per session or per approver?", "default-able", default="Per session"),
        ClassifiedQuestion("Does the log keep the query?", "observable"),
    ],
)


def asked(text, options=(), default=None, tag=None):
    return server.AskedQuestion(text, tuple(options), default, tag)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_parse_questions_reads_each_question_text_options_default_and_tag(newline: str) -> None:
    assert server.parse_questions(AGENT_BODY.replace("\n", newline)) == [
        asked("Should the cap apply per session or per approver?",
              ["Per session: each browser gets its own 30 reads.",
               "Per approver: one budget across browsers."],
              "Per session", "product"),
        asked("Does the server already log the query string?", tag="observable"),
        asked("Is the 60 second cache long enough?", ["Yes", "No, use 300 seconds"]),
    ]


@pytest.mark.parametrize("visible", [False, True])
def test_parse_questions_reads_only_the_questions_section_of_questions_comment(visible: bool) -> None:
    body = questions_comment(
        "Add a read cap.\n- keep the cache as it is",
        [ClassifiedQuestion("Cap per session or per approver?", "default-able", default="Per session"),
         ClassifiedQuestion("Which colour should the widget be?", "product")],
        visible=visible,
    )
    assert server.parse_questions(body) == [
        asked("Cap per session or per approver?", default="Per session", tag="default-able"),
        asked("Which colour should the widget be?", tag="product"),
    ]


HEADER = "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n"


@pytest.mark.parametrize(("body", "expected"), [
    ("Which head should I review?", [asked("Which head should I review?")]),
    ("\nShould Cursor run as a build harness?\n- Yes, allow Cursor\n- No, review only\n",
     [asked("Should Cursor run as a build harness?", ["Yes, allow Cursor", "No, review only"])]),
    ("The plan names two heads.\nWhich head should I review?\n- The first\n- The second\n"
     "Should I wait for CI?\n",
     [asked("Which head should I review?", ["The first", "The second"]),
      asked("Should I wait for CI?")]),
    ("Pick the format for the export.\n- CSV\n- JSON\n",
     [asked("Pick the format for the export.", ["CSV", "JSON"])]),
    ("We still need an export format. Which option settles it?\n\n"
     "Options:\n- CSV: Preserves rows.\n- JSON: Preserves nesting.",
     [asked("We still need an export format. Which option settles it?",
            ["CSV: Preserves rows.", "JSON: Preserves nesting."])]),
    ("Which export format?\n**Options:**\n- CSV\n- JSON\n", [asked("Which export format?", ["CSV", "JSON"])]),
    ("Could you confirm these two decisions?\n1. Which region?\n2. Which export format?",
     [asked("Which region?"), asked("Which export format?")]),
    ("Could you confirm these two decisions?\n1. Which region?\n   - East\n   - West\n   - Default: East\n"
     "2. Which export format?\n   - CSV\n   - JSON\n   - Default: CSV",
     [asked("Which region?", ["East", "West"], "East"), asked("Which export format?", ["CSV", "JSON"], "CSV")]),
    ("No questions.", []),
    ("**Questions**\nNone.\n", []),
])
def test_parse_questions_keeps_a_prose_question_and_its_options(body: str, expected: list) -> None:
    assert server.parse_questions(HEADER + body) == expected


def test_parse_questions_reads_a_bulleted_default_apart_from_the_options() -> None:
    body = (HEADER + "\n"
            "- [observable] Does foo.py exist?\n"
            "- [product] Which Gemini auth mode should we use?\n"
            "  - Google sign-in OAuth\n"
            "  - API key\n"
            "- [default-able] Retry backoff seconds?\n"
            "  - Default: 5s\n"
            "- Which cache size?\n"
            "  1. Small\n"
            "  2. Large\n"
            "  * Default: Small\n")
    assert server.parse_questions(body) == [
        asked("Does foo.py exist?", tag="observable"),
        asked("Which Gemini auth mode should we use?", ["Google sign-in OAuth", "API key"], tag="product"),
        asked("Retry backoff seconds?", default="5s", tag="default-able"),
        asked("Which cache size?", ["Small", "Large"], "Small"),
    ]


@pytest.mark.parametrize("fence", ["~~~", "```", "````"])
def test_parse_questions_skips_a_questions_section_quoted_in_a_fenced_example(fence: str) -> None:
    body = questions_comment(
        f"Previous example:\n{fence}\n**Questions**\n- Obsolete question?\n{fence}",
        [ClassifiedQuestion("Which format?", "product")],
    )
    assert server.parse_questions(body) == [asked("Which format?", tag="product")]


def test_parse_questions_skips_a_fenced_example_without_a_questions_heading() -> None:
    body = (HEADER + "An earlier handoff asked:\n```\n- [product] Obsolete question?\n```\n"
            "- [product] Which format?\n  - CSV\n  - JSON\n")
    assert server.parse_questions(body) == [asked("Which format?", ["CSV", "JSON"], tag="product")]


@pytest.mark.parametrize(("body", "expected"), [
    ("## Questions\n- Which export format?\n  - CSV\n  - JSON\n\n"
     "## Questions\n- Which cache size?\n  - Small\n  - Large\n",
     [asked("Which export format?", ["CSV", "JSON"]), asked("Which cache size?", ["Small", "Large"])]),
    ("The plan is open.\n**Questions**\n- [product] Which format?\n"
     "**Questions:**\nWhich head should I review?\n- The first\n- The second\n",
     [asked("Which format?", tag="product"),
      asked("Which head should I review?", ["The first", "The second"])]),
    ("**Questions**\nNone.\n\n## Questions\n- Which cache size?\n",
     [asked("Which cache size?")]),
    ("Restated:\n```\n## Questions\n- Obsolete question?\n```\n"
     "## Questions\n- Which export format?\n\n## Questions\n- Which cache size?\n",
     [asked("Which export format?"), asked("Which cache size?")]),
])
def test_parse_questions_reads_every_questions_section_outside_fences(body: str, expected: list) -> None:
    assert server.parse_questions(HEADER + body) == expected


def test_a_questions_comment_with_none_asked_parses_to_no_questions() -> None:
    assert server.parse_questions(questions_comment("Nothing is open.", [])) == []


@pytest.mark.parametrize("body", [
    "",
    "- [product] Which colour?\n  - red\n",
    "<!-- orch:v1 kind=verdict from=reviewer -->\n- [product] Which colour?\n",
    "Before the header.\n<!-- orch:v1 kind=questions from=claude-bot -->\n- Which colour?\n",
    "<!-- not orch kind=questions -->\n- Which colour?\n",
    "<!-- orch:v1 -->\n- Which colour?\n",
    "`orch:v1`\n- Which colour?\n",
])
def test_parse_questions_refuses_a_comment_that_is_not_a_question_handoff(body: str) -> None:
    assert server.parse_questions(body) is None


@pytest.mark.parametrize("body", [AGENT_BODY, WRITTEN, questions_comment("x", [], visible=True)])
def test_question_parse_agrees_with_the_dispatcher(body: str) -> None:
    offers = _offers(parse_comment(body).body)
    for question in server.parse_questions(body):
        offer = next(o for o in offers if o.text == question.text and o.depth >= 0)
        assert offer.tag == question.tag
        assert tuple(o for o in offer.options if o != question.default) == question.options
        assert question.default is None or question.default in offer.options


@pytest.mark.parametrize(("body", "expected"), [
    ("Questions: Should the brief keep the old pricing table?\n- Keep it\n- Drop it\n\n"
     "## Questions\n- [default-able] Which cache size?\n - Small\n - Large\n Default: Small",
     [asked("Should the brief keep the old pricing table?", ["Keep it", "Drop it"]),
      asked("Which cache size?", ["Small", "Large"], "Small", "default-able")]),
    ("**Questions:** [product] Which tier ships first?\n\n**Questions**\n- Which cache size?\n",
     [asked("Which tier ships first?", tag="product"), asked("Which cache size?")]),
    ("**Restatement**\nAdd a read cap.\n\n## Context\nThe cap is new.\n\n"
     "**Questions:** [product] Which tier ships first?\n",
     [asked("Which tier ships first?", tag="product")]),
    ("**Restatement**\nKeep the export flow.\n\n**Questions:** [product] Which format?\n---------------\n\n"
     "## Questions\n- [product] Which color?",
     [asked("Which format?", tag="product"), asked("Which color?", tag="product")]),
    ("**Restatement**\nKeep the export flow.\n\n**Questions for the maintainer**\n- [product] Which format?\n\n"
     "## Questions\n- [product] Which color?",
     [asked("Which format?", tag="product"), asked("Which color?", tag="product")]),
    ("**Restatement**\nKeep the export flow.\n\n**Questions for the maintainer**\nWhich format should we use?\n",
     [asked("Which format should we use?")]),
    ("Restatement:\nKeep the export flow.\nScope:\nQuestions: [product] Which format?\n",
     [asked("Which format?", tag="product")]),
    ("## Questions: None.\n\n## Questions\n- Which cache size?\n",
     [asked("Which cache size?")]),
    ("Questions about the rollout?\n\n## Questions\n- Which cache size?\n",
     [asked("Questions about the rollout?"), asked("Which cache size?")]),
])
def test_parse_questions_reads_a_question_inline_on_its_questions_heading(body: str, expected: list) -> None:
    assert server.parse_questions(HEADER + body) == expected


@pytest.mark.parametrize(("body", "expected"), [
    ("Which export format?\n- CSV\n- JSON\n\n"
     "Questions about the rollout: which environment goes first?\n- Staging\n- Production",
     [asked("Which export format?", ["CSV", "JSON"]),
      asked("Questions about the rollout: which environment goes first?", ["Staging", "Production"])]),
    ("- [product] Which tier ships first?\n\n## Questions\n- Which cache size?\n",
     [asked("Which tier ships first?", tag="product"), asked("Which cache size?")]),
    ("The plan is open.\nThe cache stays.\n**Questions**\n- Which cache size?\n",
     [asked("Which cache size?")]),
    ("Which head?\n\n**Restatement**\nThe ticket asks: Which format?\n\n**Questions**\n- Which cache size?\n",
     [asked("Which head?"), asked("Which cache size?")]),
    ("## Context\nWhy is the cache 60 seconds?\n\n## Questions\n- Which cache size?\n",
     [asked("Which cache size?")]),
    ("## Context\nThe export needs a decision.\n\nQuestions: Which export format?\n- CSV\n- JSON\n\n"
     "## Questions\n- [product] Which cache size?\n - Small\n - Large",
     [asked("Which export format?", ["CSV", "JSON"]), asked("Which cache size?", ["Small", "Large"], tag="product")]),
])
def test_parse_questions_keeps_a_question_asked_before_the_first_questions_heading(
        body: str, expected: list) -> None:
    assert server.parse_questions(HEADER + body) == expected


@pytest.mark.parametrize("restatement", [
    "The ticket asks: Which export format should the report use?",
    "Questions about export formats came up last week.",
    "Questions about export formats: which one did the report use?",
    "Questions: which export format should the report use?",
    "**Questions** about export formats came up last week.",
    "**Questions:** which export format should the report use?",
    "The request says:\n**Questions** about old exports came up last week.",
    "The request says:\n**Questions:** which export format should the report use?",
    "**Questions remain out of scope.**",
    "**Questions remain out of scope**",
    "**Questions about export formats?**",
    "**Questions remain out of scope!**\nThe export keeps its columns.",
    "The request says:\n\n**Questions about old exports**",
    "**Questions remain out of scope**\nThe export keeps its columns.",
    "**Questions for the maintainer**\nWhich format should we use?",
    "**Questions for the maintainer**\n- [product] Which format?",
    "**Questions:** [product] Which format?\n---------------\nThe export keeps its columns.",
    "Keep the export flow.\n\n## Questions\n- Which format?",
    "**Questions**\n- [product] Which format?",
])
def test_parse_questions_leaves_a_question_in_the_written_restatement_out(restatement: str) -> None:
    body = questions_comment(restatement, [ClassifiedQuestion("Should the export include headers?", "product")])
    assert server.parse_questions(body) == [asked("Should the export include headers?", tag="product")]


@pytest.mark.parametrize("body", [
    "**Restatement**\nKeep the export flow.\n\n## Context\nThe export needs decisions.\n\n"
    "**Questions**\n- [product] Which format?\n\n**Questions**\n- [product] Which color?\n",
    "**Restatement**\nKeep the export flow.\n\n**Questions**\n- [product] Which format?\n\n"
    "**Questions**\n- [product] Which color?\n",
])
def test_parse_questions_keeps_every_bold_questions_heading_of_a_hand_written_handoff(body: str) -> None:
    assert server.parse_questions(HEADER + body) == [
        asked("Which format?", tag="product"), asked("Which color?", tag="product")]


@pytest.mark.parametrize(("questions", "expected"), [
    ([], []),
    ([ClassifiedQuestion("Which cache size?", "default-able", "Small"),
      ClassifiedQuestion("Does the log keep the query?", "observable")],
     [asked("Which cache size?", default="Small", tag="default-able"),
      asked("Does the log keep the query?", tag="observable")]),
])
def test_parse_questions_reads_only_the_writers_questions_under_a_bold_restatement_title(
        questions: list[ClassifiedQuestion], expected: list) -> None:
    body = questions_comment("**Questions remain out of scope**\nThe export keeps its columns.", questions)
    assert server.parse_questions(body) == expected


@pytest.mark.parametrize("heading", ["## Questions\n", ""])
def test_parse_questions_leaves_context_prose_above_a_question_list_out(heading: str) -> None:
    body = (heading + "The ticket asks: Which export format should the report use?\n"
            "- [product] Should the export include headers?\n- Should the export include totals?")
    assert server.parse_questions(HEADER + body) == [
        asked("Should the export include headers?", tag="product"),
        asked("Should the export include totals?")]


EXPORT_HEADERS = "## Questions\n- [product] Should the export include headers?"
BUTTON_LABEL = ("Which button label should we use?\n- Need help?\n- Contact support\n"
                "Default: Contact support\n")


@pytest.mark.parametrize("body", [
    "Restatement:\nThe ticket asks: Which export format should the report use?\n\n" + EXPORT_HEADERS,
    "Restatement\n-----------\nThe ticket asks: Which export format should the report use?\n\n"
    + EXPORT_HEADERS,
    "Restatement\n===\nThe ticket asks: Which export format should the report use?\n\n" + EXPORT_HEADERS,
    "Restatement\n -----------\nThe ticket asks: Which export format should the report use?\n\n"
    + EXPORT_HEADERS,
    "Restatement\n   ===\nThe ticket asks: Which export format should the report use?\n\n" + EXPORT_HEADERS,
    "See https://example.com/docs?view=all for the background.\n\n" + EXPORT_HEADERS,
])
def test_parse_questions_leaves_context_before_the_questions_heading_out(body: str) -> None:
    assert server.parse_questions(HEADER + body) == [
        asked("Should the export include headers?", tag="product")]


def test_parse_questions_does_not_count_a_question_mark_inside_a_link() -> None:
    body = "See https://example.com/docs?view=all for the background.\nWhich format should we use?\n"
    assert server.parse_questions(HEADER + body) == [asked("Which format should we use?")]


@pytest.mark.parametrize(("body", "expected"), [
    (BUTTON_LABEL, []),
    (BUTTON_LABEL.replace("?\n", "?\n\n", 1), []),
    (BUTTON_LABEL.replace("?\n", "?\n\n", 1)
     + "\nQuestions about the rollout: which environment goes first?\n- Staging\n- Production",
     [asked("Questions about the rollout: which environment goes first?", ["Staging", "Production"])]),
    ("## Questions\n" + BUTTON_LABEL.replace("?\n", "?\n\n", 1), []),
    (BUTTON_LABEL + "\nQuestions about the rollout: which environment goes first?\n- Staging\n- Production",
     [asked("Questions about the rollout: which environment goes first?", ["Staging", "Production"])]),
    ("## Questions\n" + BUTTON_LABEL + "- [product] Should it ship today?\n",
     [asked("Should it ship today?", tag="product")]),
])
def test_parse_questions_keeps_question_marked_choices_under_their_question(
        body: str, expected: list) -> None:
    assert server.parse_questions(HEADER + body) == [
        asked("Which button label should we use?", ["Need help?", "Contact support"], "Contact support"),
        *expected]


@pytest.mark.parametrize("line", [
    "Questions", "questions:", "## Questions", "### Questions:", "**Questions**", "**Questions:**",
    "**Questions**:", "Questions: Which tier?", "**Questions:** Which tier?", "## Questions about X?",
    "Questions.", "Questioning", "The Questions", "Questions:Which tier?",
])
def test_questions_heading_matches_the_dispatcher(line: str) -> None:
    dispatcher = _QUESTIONS_HEADING.fullmatch(line)
    dashboard = server.QUESTIONS_HEADING.fullmatch(line)
    assert (dashboard is None) == (dispatcher is None)
    assert dispatcher is None or dashboard.group("rest") == dispatcher.group("rest")


VERDICT_URL = "https://github.com/maxharris1/factory/pull/43#issuecomment-{}"


def verdict(comment_id: str, round_number: int, body: str) -> Comment:
    return Comment(comment_id, "codex-bot",
                   f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer verdict=REVISE round={round_number} -->\n"
                   f"**Verdict:** REVISE\n\n{body}", float(comment_id), VERDICT_URL.format(comment_id))


EXCHANGES = (
    StopExchange(
        1,
        verdict("101", 1, "- f-1 (blocking): The cache key drops the repo.\n"
                          "  Options:\n  - Split: not an option here\n\n"
                          "- f-2 (blocking): Something else.\n\n"
                          "A paragraph naming f-1 again: it still blocks.\n"),
        Comment("102", "claude-bot", "<!-- orch:v1 kind=ready from=claude-bot role=builder head=" + "a" * 40 + " -->\n"
                                     "f-1 is fixed by keying on the repo.\n", 102.0),
        frozenset({"f-1"}),
    ),
    StopExchange(
        2,
        verdict("103", 2, "- f-1 (blocking): " + "The key still drops the repo. " * 40 + "\n"),
        Comment("104", "claude-bot", "<!-- orch:v1 kind=ready from=claude-bot role=builder head=" + "d" * 40 + " -->\n",
                104.0, VERDICT_URL.format("104")),
        frozenset({"f-1"}),
    ),
    StopExchange(3, verdict("105", 3, "- f-1 (blocking): Same again.\n"), None, frozenset({"f-1"})),
)


def unquoted(quoted: str) -> str:
    return "\n".join(line.removeprefix(">").removeprefix(" ") for line in quoted.splitlines())


def written_quotes(exchanges) -> list:
    quotes = []
    for exchange in exchanges:
        quotes.append(server.StopQuote(f"Round {exchange.round} verdict", _comment_link(exchange.verdict),
                                       unquoted(_quote(exchange.verdict.body, exchange.ids))))
        if exchange.response is not None:
            quotes.append(server.StopQuote("Builder's response", _comment_link(exchange.response),
                                           unquoted(_quote(exchange.response.body, exchange.ids))))
    return quotes


@pytest.mark.parametrize("stop", get_args(Stop))
def test_stop_parse_agrees_with_stop_question(stop: Stop) -> None:
    body = stop_question(stop, frozenset({"f-1"}), 3, EXCHANGES)
    assert server.parse_stop(body) == server.StopAsk(
        body.split("\n\n", 1)[0],
        tuple(written_quotes(EXCHANGES)),
        tuple(server.AskOption(option.name, option.consequence) for option in STOP_OPTIONS[stop]),
    )


def test_stop_parse_keeps_each_quoted_block_of_a_verdict() -> None:
    body = stop_question("repeat", frozenset({"f-1"}), 1, EXCHANGES[:1])
    first = server.parse_stop(body).quotes[0]
    assert first.text.startswith("- f-1 (blocking): The cache key drops the repo.\n  Options:\n")
    assert first.text.endswith("\n\nA paragraph naming f-1 again: it still blocks.")


def test_stop_parse_keeps_a_quote_cut_at_the_limit() -> None:
    body = stop_question("capped", frozenset({"f-1"}), 2, EXCHANGES[1:2])
    assert server.parse_stop(body).quotes[0].text.endswith(" ...")


def test_stop_parse_reads_a_response_with_nothing_to_quote() -> None:
    body = stop_question("stalled", frozenset({"f-1"}), 2, EXCHANGES[1:2])
    assert server.parse_stop(body).quotes[1] == server.StopQuote(
        "Builder's response", VERDICT_URL.format("104"), "")


@pytest.mark.parametrize("wrap", [
    lambda body: body.replace("\n", "\r\n"),
    lambda body: "<!-- orch:v1 kind=questions from=grok-bot role=orchestrator -->\n" + body,
    lambda body: body + "\n",
])
def test_stop_parse_reads_a_posted_stop_ask(wrap) -> None:
    body = stop_question("unsat", frozenset({"f-1"}), 3, EXCHANGES)
    assert server.parse_stop(wrap(body)) == server.parse_stop(body)
    assert server.parse_ask(wrap(body))["kind"] == "stop"


STOP_BODY = stop_question("repeat", frozenset({"f-1"}), 3, EXCHANGES)


@pytest.mark.parametrize("body", [
    "",
    STOP_BODY.replace(" Which option settles it?", ""),
    STOP_BODY.rsplit("\n\nOptions:", 1)[0],
    STOP_BODY.replace("\n- Split:", "\nSplit:"),
    STOP_BODY.replace("\n- Split: ", "\n- Split "),
    STOP_BODY.replace("Round 1 verdict (", "Round 1 verdict ", 1),
    STOP_BODY.replace("\n> ", "\n", 1),
    "Before the stop ask.\n\n" + STOP_BODY,
    "<!-- orch:v1 kind=verdict from=codex-bot role=reviewer -->\n**Verdict:** REVISE\n\n- f-1 (blocking): x",
])
def test_stop_parse_refuses_a_body_stop_question_did_not_write(body: str) -> None:
    assert server.parse_stop(body) is None


QUESTIONS_HEADER = "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n"
ORDINARY_QUESTION = (QUESTIONS_HEADER +
                     "We still need an export format. Which option settles it?\n\n"
                     "Options:\n- CSV: Preserves rows.\n- JSON: Preserves nesting.")


@pytest.mark.parametrize("body", [
    ORDINARY_QUESTION,
    ORDINARY_QUESTION.replace("\n\nOptions:", "\n\nRound 1 verdict (https://example.com/1):\n> a quote\n\nOptions:"),
    QUESTIONS_HEADER + STOP_BODY.replace("The reviewer blocked f-1 again", "The reviewer blocked f-1 once more"),
    QUESTIONS_HEADER + STOP_BODY.replace("in round 3.", "in round three."),
])
def test_a_question_without_a_stop_opening_stays_a_question(body: str) -> None:
    assert server.parse_stop(body) is None
    assert server.parse_ask(body)["kind"] == "questions"


@pytest.mark.parametrize("stop", get_args(Stop))
@pytest.mark.parametrize("disputed", [frozenset(), frozenset({"f-1", "f-12", "qa-3"})])
def test_stop_parse_reads_each_stop_opening(stop: Stop, disputed: frozenset) -> None:
    body = stop_question(stop, disputed, 12, EXCHANGES[:1])
    assert server.parse_ask(body)["kind"] == "stop"


VERDICT_HEADER = "<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=1/2 verdict=REVISE -->\n"
VERDICT_BODIES = [
    ROUND_1,
    ROUND_2,
    "+ [blocking] f-2. A list item\n",
    "- [blocking] f-2. A list item\n\n    ```\n    - [blocking] f-9. In a repro\n    ```\n",
    "- [blocking] f-2. A list item\n\n      - [blocking] f-9. Indented code\n",
    "    - [blocking] f-9. Indented code\n",
    "- [blocking] f-1. Wrapped\nlazily onto the next line.\n- [blocking] f-2. Next.\n",
    "1. Findings\n   - [blocking] f-3. Nested\n     and wrapped.\n   - [closed] f-4. Gone.\n2) [blocking] f-5. Paren.\n",
    "- - [blocking] f-6. Nested on one line.\n",
    "> - [blocking] f-9. Quoted\n- [blocking] f-7. Kept\n",
    "* [blocking] f-8. Star\n\n  ~~~\n  * [blocking] f-9. Tilde fence\n  ~~~\n\n  Second paragraph [blocking] f-9.\n",
    "Prose [blocking] f-9. not an item\n\n-  [blocking] f-10. Two spaces\n",
    "- \n  [blocking] f-11. Opens on the next line.\n",
    "- [blocking] f-12. A setext heading\n  ---\n- [blocking] f-13. Kept\n",
    "Para\n2. [blocking] f-9. cannot interrupt\n\n10. [blocking] f-14. Starts a list\n",
]


def dispatcher_findings(body: str) -> list[dict]:
    found = [match for lead in list_item_leads(body) if (match := server.BLOCKING_FINDING.fullmatch(lead))]
    assert {match.group(1) for match in found} == {i for i in blocking_ids(body) if i.startswith("f-")}
    return [{"id": match.group(1), "text": match.group(2).strip()} for match in found]


@pytest.mark.parametrize("body", VERDICT_BODIES)
def test_verdict_findings_match_the_dispatchers_list_items(body: str) -> None:
    expected = dispatcher_findings(body)
    assert server.parse_ask(VERDICT_HEADER + body) == {"kind": "verdict", "verdict": "REVISE", "findings": expected}


def test_a_wrapped_finding_keeps_its_rule() -> None:
    findings = server.parse_ask(R2.body)["findings"]
    assert findings == [{"id": "f-4", "text": "`lib/queue.py:176`. A retry skips the hold. "
                                             "Rule: a restored job waits for reconciliation."}]
