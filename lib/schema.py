"""Names shared by the factory.md schema and the handoff format.

docs/SPEC.md sections 5, 6 and 7. Harnesses are the model families
check-config compares. Aut0 never gets GitHub label writes.
"""

import re
from collections.abc import Mapping

HARNESSES = ("claude", "codex", "cursor", "gemini")
TICKETS = ("github", "linear")
AUT0_REPO = "aut0-code/aut0"

EFFORTS: tuple[str, ...] = ("max", "xhigh", "high", "medium", "low")
MODEL_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
EFFORT_OPTION_HARNESSES = frozenset({"claude", "gemini"})
GEMINI_MODELS_WITHOUT_EFFORT = frozenset({"gemini-3.8-flash"})


def routed_slot(
    routing: Mapping[str, object], *, action: object, harness: str, plan_mode: object = None
) -> tuple[object, object]:
    side = "reviewer" if action == "review" else "builder"
    side_harness = routing.get(side)
    if side_harness is not None and side_harness != harness:
        return None, None
    if action == "plan":
        planner = routing.get("planner")
        if isinstance(planner, str):
            if planner != harness:
                return None, None
            return routing.get("plan_model"), routing.get("plan_effort")
        if plan_mode == "light":
            return None, None
    return routing.get(f"{side}_model"), routing.get(f"{side}_effort")


def routed_effort_applies(harness: str, model: str | None) -> bool:
    if harness == "gemini" and (model or "").lower() in GEMINI_MODELS_WITHOUT_EFFORT:
        return False
    return harness in EFFORT_OPTION_HARNESSES or harness == "codex"
