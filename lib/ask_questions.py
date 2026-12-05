from __future__ import annotations

import functools
import importlib.util
from pathlib import Path
from types import ModuleType

from lib.handoff import HandoffError, parse_comment

SERVER = Path(__file__).resolve().parents[1] / "deploy" / "factory-dashboard-http.py"
QUESTIONS_HEADER = "<!-- orch:v1 kind=questions -->\n"


@functools.cache
def _server() -> ModuleType:
    spec = importlib.util.spec_from_file_location("factory_dashboard_http_asks", SERVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def asked_questions(stored: str) -> list[dict]:
    try:
        body = parse_comment(stored).body
    except HandoffError:
        body = stored
    parsed = _server().parse_ask(QUESTIONS_HEADER + body)
    if parsed.get("kind") == "stop":
        return [{"text": parsed["opening"], "options": [option["name"] for option in parsed["options"]],
                 "default": None}]
    questions = parsed.get("questions", [])
    product = [question for question in questions if question["tag"] == "product"]
    return [
        {"text": question["text"], "options": list(question["options"]), "default": question["default"]}
        for question in product or questions
    ]
