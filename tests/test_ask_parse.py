import importlib.util
from pathlib import Path

import pytest

from lib.dispatch.constants import _QUESTIONS_HEADING
from lib.dispatch.questions import _offers
from lib.handoff import parse_comment
from lib.orchestrate import ClassifiedQuestion, questions_comment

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
    ("## Questions: None.\n\n## Questions\n- Which cache size?\n",
     [asked("Which cache size?")]),
    ("Questions about the rollout?\n\n## Questions\n- Which cache size?\n",
     [asked("Questions about the rollout?"), asked("Which cache size?")]),
    ("Which export format?\n- CSV\n- JSON\n\n"
     "Questions about the rollout: which environment goes first?\n- Staging\n- Production",
     [asked("Which export format?", ["CSV", "JSON"]),
      asked("Questions about the rollout: which environment goes first?", ["Staging", "Production"])]),
    ("- [product] Which tier ships first?\n\n**Questions:** [default-able] Which cache size?\nDefault: Small",
     [asked("Which tier ships first?", tag="product"), asked("Which cache size?", default="Small", tag="default-able")]),
    ("Some context before the questions.\n\n## Questions\n- Which cache size?\n",
     [asked("Which cache size?")]),
])
def test_parse_questions_reads_a_question_inline_on_its_questions_heading(body: str, expected: list) -> None:
    assert server.parse_questions(HEADER + body) == expected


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
