"""Names shared by the factory.md schema and the handoff format.

docs/SPEC.md sections 5, 6 and 7. Harnesses are the model families
check-config compares. Aut0 never gets GitHub label writes.
"""

HARNESSES = ("claude", "codex", "cursor", "gemini")
TICKETS = ("github", "linear")
AUT0_REPO = "aut0-code/aut0"

EFFORT_OPTION_HARNESSES = frozenset({"claude", "gemini"})
GEMINI_MODELS_WITHOUT_EFFORT = frozenset({"gemini-3.8-flash"})


def routed_effort_applies(harness: str, model: str | None) -> bool:
    if harness == "gemini" and (model or "").lower() in GEMINI_MODELS_WITHOUT_EFFORT:
        return False
    return harness in EFFORT_OPTION_HARNESSES or harness == "codex"
