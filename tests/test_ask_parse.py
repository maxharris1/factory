import importlib.util
from pathlib import Path

import pytest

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
