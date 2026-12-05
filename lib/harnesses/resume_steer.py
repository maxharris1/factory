from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

HARNESS = "harness"
NOT_PRINT_MODE = "not print mode"
ALREADY_RESUMES = "already resumes"
AMBIGUOUS_PROMPT = "ambiguous prompt"

_RESUME_OPTIONS = frozenset({"--resume", "--conversation", "-r", "--continue"})
_RESUME_PREFIXES = ("--resume=", "--conversation=")


@dataclass(frozen=True)
class ResumeSpec:
    flag: str
    print_flags: frozenset[str]
    prompt_prefixes: tuple[str, ...]
    value_options: frozenset[str]
    resume_options: frozenset[str] = _RESUME_OPTIONS


RESUME_SPECS: dict[str, ResumeSpec] = {
    "cursor": ResumeSpec(
        flag="--resume",
        print_flags=frozenset({"-p", "--print"}),
        prompt_prefixes=(),
        value_options=frozenset(
            {"--output-format", "--model", "-m", "--mode", "--api-key", "--workspace"}
        ),
    ),
    "gemini": ResumeSpec(
        flag="--conversation",
        print_flags=frozenset({"-p", "--print", "--prompt"}),
        prompt_prefixes=("--prompt=", "--print="),
        value_options=frozenset(
            {
                "-o",
                "--output-format",
                "--model",
                "-m",
                "--effort",
                "--input-format",
                "--print-timeout",
            }
        ),
        resume_options=_RESUME_OPTIONS | {"-c"},
    ),
}


@dataclass(frozen=True)
class Unsupported:
    reason: str


@dataclass(frozen=True)
class ResumeCommand:
    flag: str
    head: tuple[str, ...]
    tail: tuple[str, ...]
    prompt_prefix: str

    def argv(self, session_id: str, message: str) -> tuple[str, ...]:
        return (
            self.head[0],
            self.flag,
            session_id,
            *self.head[1:],
            self.prompt_prefix + message,
            *self.tail,
        )


def resume_command(driver: str, argv: Sequence[str]) -> ResumeCommand | Unsupported:
    spec = RESUME_SPECS.get(driver)
    if spec is None:
        return Unsupported(HARNESS)
    cmd = tuple(argv)
    rest = cmd[1:]
    if not any(
        part in spec.print_flags or part.startswith(spec.prompt_prefixes) for part in rest
    ):
        return Unsupported(NOT_PRINT_MODE)
    if any(part in spec.resume_options or part.startswith(_RESUME_PREFIXES) for part in rest):
        return Unsupported(ALREADY_RESUMES)
    slots: list[tuple[int, str]] = []
    skip_value = False
    for index, part in enumerate(rest, start=1):
        if skip_value:
            skip_value = False
        elif part in spec.value_options:
            skip_value = True
        elif prefix := next((p for p in spec.prompt_prefixes if part.startswith(p)), None):
            slots.append((index, prefix))
        elif part == "-" or not part.startswith("-"):
            slots.append((index, ""))
    if len(slots) > 1:
        return Unsupported(AMBIGUOUS_PROMPT)
    if not slots:
        return ResumeCommand(spec.flag, cmd, (), "")
    index, prefix = slots[0]
    return ResumeCommand(spec.flag, cmd[:index], cmd[index + 1 :], prefix)
