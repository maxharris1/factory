"""Tests for execution venue routing (`lib/venue_routing.py`)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lib.venue_routing import (
    DEFAULT_POLICY,
    VenueRequest,
    VenueSettingRefused,
    VenueSettings,
    change_settings,
    editor_snapshot,
    live_settings,
    parse_settings,
    read_ticket_override,
    resolve_venue,
    set_ticket_override,
)


def _req(**overrides: object) -> VenueRequest:
    base: dict[str, object] = {
        "repo": "maxharris1/factory",
        "ticket_id": "101",
        "role": "build",
        "action": "build",
        "repo_cloud_ready": True,
        "cloud_healthy": True,
        "cloud_has_capacity": True,
        "local_has_capacity": True,
    }
    base.update(overrides)
    return VenueRequest(**base)  # type: ignore[arg-type]


def test_defaults_route_dev_roles_local_and_qa_cloud() -> None:
    defaults = VenueSettings()
    assert defaults.policy == DEFAULT_POLICY
    for role in ("plan", "build", "fix", "review"):
        decision = resolve_venue(_req(role=role, action=role), defaults)
        assert decision.venue == "local"
        assert decision.held is False
    qa = resolve_venue(_req(role="qa", action="qa"), defaults)
    assert qa.venue == "cloud"
    assert qa.reason == "weighted-draw-cloud"


def test_cloud_first_with_automatic_local_fallback_on_outage_or_cap() -> None:
    settings = parse_settings({"roles": {"build": 100}})
    healthy = resolve_venue(_req(), settings)
    assert healthy.venue == "cloud"
    assert healthy.reason == "weighted-draw-cloud"
    assert healthy.fallback_from is None

    outage = resolve_venue(_req(cloud_healthy=False), settings)
    assert outage.venue == "local"
    assert outage.reason == "cloud-fallback-local"
    assert outage.fallback_from == "cloud"
    assert outage.held is False

    capped = resolve_venue(_req(cloud_has_capacity=False), settings)
    assert capped.venue == "local"
    assert capped.reason == "cloud-fallback-local"
    assert capped.fallback_from == "cloud"


def test_cloud_only_holds_instead_of_spilling_local() -> None:
    settings = parse_settings({"policy": "cloud-only", "roles": {"plan": 100}})
    decision = resolve_venue(_req(role="plan", action="plan", cloud_healthy=False), settings)
    assert decision.venue == "cloud"
    assert decision.held is True
    assert decision.reason == "cloud-held-unavailable"


def test_local_first_overflow_uses_cloud_only_when_local_full() -> None:
    settings = parse_settings({"policy": "local-first-cloud-overflow", "roles": {"build": 100}})
    local_ok = resolve_venue(_req(local_has_capacity=True), settings)
    assert local_ok.venue == "local"
    assert local_ok.reason == "local-capacity-available"

    overflow = resolve_venue(_req(local_has_capacity=False), settings)
    assert overflow.venue == "cloud"
    assert overflow.reason == "local-overflow-cloud"

    zero_share = parse_settings({"policy": "local-first-cloud-overflow", "roles": {"build": 0}})
    disabled = resolve_venue(_req(local_has_capacity=False), zero_share)
    assert disabled.venue == "local"
    assert disabled.reason == "weighted-draw-local"


def test_guardrails_pin_maintenance_unready_repo_review_and_directory_local_only_paths() -> None:
    settings = parse_settings({"roles": {"build": 100, "plan": 100, "review": 100}})

    for action in ("update-from-main", "rebase", "merge-only"):
        dec = resolve_venue(_req(action=action), settings, ticket_override="cloud")
        assert dec.venue == "local"
        assert dec.reason == "maintenance-local"

    # Cross-family cloud review fails closed even under ticket_override="cloud" until ready.
    unready_review = resolve_venue(
        _req(role="review", action="review", cross_family_cloud_review_ready=False),
        settings,
        ticket_override="cloud",
    )
    assert unready_review.venue == "local"
    assert unready_review.reason == "review-cross-family-not-ready"

    ready_review = resolve_venue(
        _req(role="review", action="review", cross_family_cloud_review_ready=True),
        settings,
    )
    assert ready_review.venue == "cloud"

    unready = resolve_venue(_req(repo_cloud_ready=False), settings)
    assert unready.venue == "local"
    assert unready.reason == "repo-not-cloud-ready"

    for touched in ("supabase/migrations/20261222_init.sql", "supabase/migrations/", "supabase/"):
        docker_only = resolve_venue(
            _req(touched_paths=(touched,), local_only_paths=("supabase/migrations/**",)),
            settings,
        )
        assert docker_only.venue == "local"
        assert docker_only.reason == "local-only-path"


def test_prefer_cloud_paths_promotes_ui_tickets_including_directory_touches() -> None:
    partial = parse_settings({"roles": {"plan": 10}})
    for touched in ("lib/dashboard_pages/story.py", "lib/dashboard_pages/"):
        ui_decision = resolve_venue(
            _req(
                role="plan",
                action="plan",
                touched_paths=(touched,),
                prefer_cloud_paths=("lib/dashboard_pages/**",),
            ),
            partial,
        )
        assert ui_decision.venue == "cloud"
        assert ui_decision.reason == "prefer-cloud-path"

    zero_share = parse_settings({"roles": {"plan": 0}})
    still_local = resolve_venue(
        _req(
            role="plan",
            action="plan",
            touched_paths=("lib/dashboard_pages/story.py",),
            prefer_cloud_paths=("lib/dashboard_pages/**",),
        ),
        zero_share,
    )
    assert still_local.venue == "local"
    assert still_local.reason == "weighted-draw-local"


def test_fix_inherits_prior_build_venue_respects_killswitch_cloud_only_and_correlates_draw() -> None:
    # build == 0 acts as a kill-switch even when prior_build_venue was cloud.
    killswitch = parse_settings({"roles": {"build": 0, "fix": None}})
    halted = resolve_venue(_req(role="fix", action="fix", prior_build_venue="cloud"), killswitch)
    assert halted.venue == "local"
    assert halted.reason == "weighted-draw-local"

    # Active build share lets fix inherit prior build venue cleanly.
    active = parse_settings({"roles": {"build": 50, "fix": None}})
    cloud_fix = resolve_venue(_req(role="fix", action="fix", prior_build_venue="cloud"), active)
    assert cloud_fix.venue == "cloud"
    assert cloud_fix.reason == "inherited-build-venue"

    local_fix = resolve_venue(_req(role="fix", action="fix", prior_build_venue="local"), active)
    assert local_fix.venue == "local"
    assert local_fix.reason == "inherited-build-venue"

    # Under cloud-only + build == 100, fix does not stay stuck local even if prior build fell back local.
    cloud_only = parse_settings({"policy": "cloud-only", "roles": {"build": 100, "fix": None}})
    promoted = resolve_venue(_req(role="fix", action="fix", prior_build_venue="local"), cloud_only)
    assert promoted.venue == "cloud"
    assert promoted.reason == "weighted-draw-cloud"

    # When prior_build_venue is None, fix correlates with the exact same draw as build.
    for tid in ("1", "2", "42", "99"):
        b_dec = resolve_venue(_req(role="build", action="build", ticket_id=tid), active)
        f_dec = resolve_venue(_req(role="fix", action="fix", ticket_id=tid, prior_build_venue=None), active)
        assert f_dec.venue == b_dec.venue
        assert f_dec.draw == b_dec.draw

    explicit_fix = parse_settings({"roles": {"build": 0, "fix": 100}})
    forced_fix = resolve_venue(_req(role="fix", action="fix", prior_build_venue="local"), explicit_fix)
    assert forced_fix.venue == "cloud"
    assert forced_fix.reason == "weighted-draw-cloud"


def test_monotonic_ramp_and_duplicate_repo_rejection() -> None:
    low = VenueSettings(roles={"plan": 0, "build": 25, "fix": None, "review": 0, "qa": 100}, version=1)
    high = VenueSettings(roles={"plan": 0, "build": 50, "fix": None, "review": 0, "qa": 100}, version=2)
    for i in range(200):
        d_low = resolve_venue(_req(ticket_id=str(i)), low)
        d_high = resolve_venue(_req(ticket_id=str(i)), high)
        assert d_low.draw == d_high.draw
        if d_low.venue == "cloud":
            assert d_high.venue == "cloud"

    with pytest.raises(VenueSettingRefused) as exc_info:
        parse_settings(
            {
                "repos": {
                    "maxharris1/Cleffy": {"policy": "local-only"},
                    "maxharris1/cleffy": {"roles": {"build": 100}},
                }
            }
        )
    assert exc_info.value.reason == "bad-repo"


def test_deterministic_ticket_stickiness_and_repo_overrides() -> None:
    settings = parse_settings(
        {
            "roles": {"build": 50},
            "repos": {
                "maxharris1/Cleffy": {"roles": {"build": 100}},
                "aut0-code/aut0": {"policy": "local-only"},
            },
        }
    )
    # Same ticket always gets the same draw under the same policy version.
    first = resolve_venue(_req(repo="maxharris1/factory", ticket_id="42"), settings)
    second = resolve_venue(_req(repo="maxharris1/factory", ticket_id="42"), settings)
    assert first == second

    # Distribution over 400 tickets at 50% share is balanced.
    cloud_hits = sum(
        resolve_venue(_req(repo="maxharris1/factory", ticket_id=str(i)), settings).venue == "cloud"
        for i in range(400)
    )
    assert 160 <= cloud_hits <= 240

    # Repo overrides are case-insensitive.
    cleffy = resolve_venue(_req(repo="MAXHARRIS1/cleffy", ticket_id="12"), settings)
    assert cleffy.venue == "cloud"
    assert cleffy.share == 100

    aut0 = resolve_venue(_req(repo="aut0-code/aut0", ticket_id="AUT-55"), settings)
    assert aut0.venue == "local"
    assert aut0.reason == "policy-local-only"


def test_per_ticket_override_precedence_and_detail_serialization() -> None:
    settings = parse_settings({"roles": {"build": 100}})
    forced_local = resolve_venue(_req(), settings, ticket_override="local")
    assert forced_local.venue == "local"
    assert forced_local.reason == "ticket-override-local"

    zero_settings = parse_settings({"roles": {"build": 0}})
    forced_cloud = resolve_venue(_req(), zero_settings, ticket_override="cloud")
    assert forced_cloud.venue == "cloud"
    assert forced_cloud.reason == "ticket-override-cloud"
    detail = forced_cloud.to_job_detail()
    assert detail["venue"] == "cloud"
    assert detail["reason"] == "ticket-override-cloud"
    assert detail["policy_version"] == "defaults"


def test_sqlite_live_settings_audit_idempotency_and_concurrency(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"

    # Non-approver is refused.
    denied = change_settings(
        db,
        request_id="req-1",
        actor="someone-else",
        approver="maxharris1",
        action="save",
        expect=None,
        value={"roles": {"plan": 100}},
        now=1000.0,
    )
    assert denied.result == "refused"
    assert denied.error == "not-approver"
    assert denied.new is None

    # Approver save succeeds and sets version = row id.
    saved = change_settings(
        db,
        request_id="req-2",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=None,
        value={
            "name": "factory+cleffy cloud pilot",
            "policy": "cloud-first-local-fallback",
            "roles": {"plan": 100, "build": 50},
            "repos": {"maxharris1/Cleffy": {"roles": {"plan": 100, "build": 100}}},
        },
        now=1001.0,
    )
    assert saved.result == "applied"
    assert saved.new is not None

    # Idempotent replay of req-2 returns same outcome without duplicating.
    replayed = change_settings(
        db,
        request_id="req-2",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=None,
        value={"roles": {"plan": 0}},
        now=1002.0,
    )
    assert replayed == saved

    # Stale expect version is refused with 'changed'.
    stale = change_settings(
        db,
        request_id="req-3",
        actor="maxharris1",
        approver="maxharris1",
        action="save",
        expect=None,
        value={"roles": {"build": 100}},
        now=1003.0,
    )
    assert stale.result == "refused"
    assert stale.error == "changed"

    with closing(sqlite3.connect(db)) as conn:
        current = live_settings(conn)
        assert current.version == saved.new
        assert current.name == "factory+cleffy cloud pilot"
        assert current.effective_share("maxharris1/factory", "plan") == 100
        assert current.effective_share("maxharris1/Cleffy", "build") == 100

    # Reset returns to safe 0% defaults.
    reset = change_settings(
        db,
        request_id="req-4",
        actor="maxharris1",
        approver="maxharris1",
        action="reset",
        expect=saved.new,
        now=1004.0,
    )
    assert reset.result == "applied"
    assert reset.new is None

    with closing(sqlite3.connect(db)) as conn:
        after_reset = live_settings(conn)
        assert after_reset.version is None
        assert after_reset.effective_share("maxharris1/factory", "plan") == 0


def test_sqlite_ticket_overrides_and_editor_snapshot(tmp_path: Path) -> None:
    db = tmp_path / "orch.db"

    denied = set_ticket_override(
        db,
        request_id="ov-0",
        actor="intruder",
        approver="maxharris1",
        repo="maxharris1/factory",
        ticket_id="7565",
        override="cloud",
        now=2000.0,
    )
    assert denied.result == "refused"
    assert denied.error == "not-approver"

    applied = set_ticket_override(
        db,
        request_id="ov-1",
        actor="maxharris1",
        approver="maxharris1",
        repo="maxharris1/Factory",
        ticket_id="7565",
        override="cloud",
        now=2001.0,
    )
    assert applied.result == "applied"
    assert applied.repo == "maxharris1/factory"
    assert applied.override == "cloud"

    with closing(sqlite3.connect(db)) as conn:
        assert read_ticket_override(conn, "maxharris1/factory", "7565") == "cloud"
        snap = editor_snapshot(conn)
        assert len(snap["ticket_overrides"]) == 1
        assert snap["ticket_overrides"][0]["ticket_id"] == "7565"

    cleared = set_ticket_override(
        db,
        request_id="ov-2",
        actor="maxharris1",
        approver="maxharris1",
        repo="maxharris1/factory",
        ticket_id="7565",
        override="auto",
        now=2002.0,
    )
    assert cleared.result == "applied"

    with closing(sqlite3.connect(db)) as conn:
        assert read_ticket_override(conn, "maxharris1/factory", "7565") == "auto"
        assert editor_snapshot(conn)["ticket_overrides"] == []


@pytest.mark.parametrize(
    ("payload", "expected_reason"),
    [
        ("not-a-dict", "bad-shape"),
        ({"unknown": 1}, "bad-shape"),
        ({"policy": "bogus"}, "unknown-policy"),
        ({"roles": {"unknown": 50}}, "unknown-role"),
        ({"roles": {"build": 101}}, "bad-share"),
        ({"roles": {"build": True}}, "bad-share"),
        ({"roles": {"build": None}}, "bad-share"),
        ({"repos": {"bad repo": {"policy": "local-only"}}}, "bad-repo"),
        ({"name": "bad\x00name"}, "bad-name"),
    ],
)
def test_parse_settings_rejects_invalid_inputs(payload: object, expected_reason: str) -> None:
    with pytest.raises(VenueSettingRefused) as exc_info:
        parse_settings(payload)
    assert exc_info.value.reason == expected_reason


@pytest.mark.parametrize(
    ("settings", "override", "request_fields"),
    [
        ({"policy": "cloud-only", "roles": {"build": 100}}, "auto", {}),
        ({"roles": {"build": 100}}, "auto", {}),
        ({"roles": {"build": 1}}, "auto", {"touched_paths": ("ui/a.tsx",), "prefer_cloud_paths": ("ui/**",)}),
        ({"roles": {"build": 100, "fix": None}}, "auto", {"role": "fix", "action": "fix", "prior_build_venue": "cloud"}),
        ({"policy": "local-first-cloud-overflow", "roles": {"build": 100}}, "auto", {"local_has_capacity": False}),
        ({}, "cloud", {}),
        ({"policy": "cloud-only"}, "cloud", {"cloud_healthy": False}),
    ],
)
def test_a_docker_job_never_goes_to_a_cloud_without_verified_docker(settings, override, request_fields) -> None:
    parsed = parse_settings(settings) if settings else VenueSettings()

    def decide(**extra: object):
        return resolve_venue(_req(**request_fields, **extra), parsed, ticket_override=override)

    assert decide().venue == "cloud"
    for offered in (frozenset(), frozenset({"browser"})):
        refused = decide(required_capabilities=("docker",), cloud_capabilities=offered)
        assert (refused.venue, refused.reason, refused.held) == ("local", "missing-cloud-capability", False)
    assert decide(required_capabilities=("docker",), cloud_capabilities=frozenset({"docker"})) == decide()
