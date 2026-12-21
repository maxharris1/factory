from __future__ import annotations

import re

from lib.qa_runners import Lane
from lib.qa_runners.grok_cli_contract import (
    PINNED_CLI_VERSION,
    CapabilityEvidence,
    CapabilityMatrix,
    CommandRequest,
    ContractDecision,
    HelpFixtures,
    capability_matrix,
    evaluate_contract,
)
from lib.qa_runners.grok_cli_help import capability_matrix_from_help
from lib.qa_runners.grok_cli_plan import SUPPORTED_CLI_PARAMS, PinRequest, Refusal

__all__ = ["evaluate_versioned_contract", "resolve_pin"]

# Copies of the grok_cli_plan pin rules: lib/ may not add private cross-module imports.
_AUTO_SEGMENTS = frozenset({"auto", "default", "latest"})
_GROK_PIN_RE = re.compile(r"\Agrok-[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_PARAM_VALUE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")


def _validate_model(model: object, approved_models: frozenset[str]) -> Refusal | None:
    if type(model) is not str or not model.strip():
        return Refusal("missing-pin", "model")
    segments = set(re.split(r"[^a-z0-9]+", model.lower()))
    if segments & _AUTO_SEGMENTS:
        return Refusal("auto", "model")
    if "unknown" in segments:
        return Refusal("unknown", "model")
    if not model.startswith("grok-"):
        return Refusal("non-grok", "model")
    if _GROK_PIN_RE.fullmatch(model) is None or model not in approved_models:
        return Refusal("unknown", "model")
    return None


def _valid_param_value(value: object) -> bool:
    return type(value) is str and _PARAM_VALUE_RE.fullmatch(value) is not None


def _lane_params(model_params: object) -> dict[str, str] | Refusal:
    if type(model_params) is not tuple:
        return Refusal("unrepresentable", "model_params")
    params: dict[str, str] = {}
    for entry in model_params:
        if type(entry) is not tuple or len(entry) != 2:
            return Refusal("unrepresentable", "model_params")
        key, value = entry
        if type(key) is not str or key not in SUPPORTED_CLI_PARAMS:
            return Refusal("unrepresentable", "model_params")
        if key in params or not _valid_param_value(value):
            return Refusal("unrepresentable", key)
        params[key] = value
    return params


def resolve_pin(lane: object, *, approved_models: object, operator_pin: object = None) -> PinRequest | Refusal:
    """Resolve the lane's explicit Grok pin; fall back to ``operator_pin`` only for a lane with no model or params."""
    if type(lane) is not Lane:
        return Refusal("invalid-target", "lane")
    if type(approved_models) is not frozenset or not all(type(item) is str for item in approved_models):
        return Refusal("invalid-target", "approved_models")

    if lane.model is None:
        if type(lane.model_params) is not tuple:
            return Refusal("unrepresentable", "model_params")
        if lane.model_params:
            return Refusal("missing-pin", "model")
        if type(operator_pin) is not PinRequest:
            return Refusal("missing-pin", "model")
        refusal = _validate_model(operator_pin.model, approved_models)
        if refusal is not None:
            return refusal
        for name in sorted(SUPPORTED_CLI_PARAMS):
            value = getattr(operator_pin, name)
            if value is not None and not _valid_param_value(value):
                return Refusal("unrepresentable", name)
        return PinRequest(model=operator_pin.model, effort=operator_pin.effort, speed=operator_pin.speed)

    refusal = _validate_model(lane.model, approved_models)
    if refusal is not None:
        return refusal
    params = _lane_params(lane.model_params)
    if isinstance(params, Refusal):
        return params
    return PinRequest(model=lane.model, effort=params.get("effort"), speed=params.get("speed"))


def _legacy_options(usage: str, flags: frozenset[str], value_flags: frozenset[str]) -> str:
    rows = [f"  {flag} <value>  d" if flag in value_flags else f"  {flag}  d" for flag in sorted(flags)]
    # The non-allowlisted help row keeps the Options: section non-empty when no allowlisted flag survives.
    return "\n".join([usage, "", "Options:", *rows, "  -h, --help  d"]) + "\n"


def _canonical_legacy_help(matrix: CapabilityMatrix) -> HelpFixtures:
    commands = [f"  {cmd}  d" for cmd in sorted(matrix.subcommands)]
    canonical = HelpFixtures(
        cli_version=PINNED_CLI_VERSION,
        cloud="\n".join(["Usage: grok cloud [options] [command]", "", "Commands:", *commands, "  help  d"]) + "\n",
        send=_legacy_options("Usage: grok cloud send [options]", matrix.send_flags, matrix.send_value_flags),
        get=_legacy_options("Usage: grok cloud get [options] <id>", matrix.get_flags, matrix.get_value_flags),
        list_help=_legacy_options("Usage: grok cloud list [options]", matrix.list_flags, matrix.list_value_flags),
    )
    if capability_matrix(canonical) != matrix:
        raise RuntimeError("canonical legacy help does not round-trip the capability matrix")
    return canonical


def evaluate_versioned_contract(
    help_fixtures: HelpFixtures,
    request: CommandRequest,
    evidence: CapabilityEvidence | None = None,
    *,
    expected_cli_version: str | None = None,
) -> ContractDecision:
    """Evaluate 2.0.25 help in either clap or legacy layout; other releases go to evaluate_contract() unchanged."""
    if (
        isinstance(help_fixtures, HelpFixtures)
        and type(help_fixtures.cli_version) is str
        and help_fixtures.cli_version == PINNED_CLI_VERSION
    ):
        matrix = capability_matrix_from_help(help_fixtures)
        if matrix is None:
            help_fixtures = HelpFixtures(cli_version=PINNED_CLI_VERSION, cloud="", send="", get="", list_help="")
        else:
            help_fixtures = _canonical_legacy_help(matrix)
    return evaluate_contract(help_fixtures, request, evidence, expected_cli_version=expected_cli_version)
