"""Read-only observation of a known personal CLI run, including after restart."""

from lib.qa_runners import LaunchError
from lib.qa_runners.grok_cli_accounts import ProfileKey
from lib.qa_runners.grok_cli_lifecycle import BoundRun, GrokCliLifecycle, RequestedProfile
from lib.qa_runners.grok_cli_records import (
    CLI_VERSION_2_0_25, VERSIONED_REASON_CODES, AttemptBinding, DecodeLimits, RecordObservation,
    TrustedProfile, observe_versioned_records, valid_attempt_binding,
)


def observe_bound_attempt(
    lifecycle: GrokCliLifecycle, binding: AttemptBinding | None, *,
    attempt_id: str, profile: TrustedProfile, profile_key: ProfileKey,
) -> RecordObservation:
    """Compare an independent launch binding with the worker's expected attempt and profile."""
    refused = RecordObservation(CLI_VERSION_2_0_25, "unknown", "absent-binding")
    if not valid_attempt_binding(binding) or type(profile) is not TrustedProfile:
        return refused
    try:
        if binding.attempt_id != attempt_id or binding.profile != profile:
            return refused
        expected = BoundRun(attempt_id, binding.bc_id, profile.account,
                            RequestedProfile(profile.requested_model, profile.requested_effort))
        pair = lifecycle.read_bound_pair(expected, profile_key=profile_key)
    except (AttributeError, ValueError, LaunchError):
        return refused
    if pair.error:
        reason = pair.error if pair.error in VERSIONED_REASON_CODES else "cli-failed"
        return RecordObservation(CLI_VERSION_2_0_25, "unknown", reason)
    return observe_versioned_records(
        CLI_VERSION_2_0_25, binding, pair.get_raw, pair.list_raw, limits=DecodeLimits(max_list_records=pair.limit),
    )
