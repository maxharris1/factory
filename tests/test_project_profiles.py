from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from lib.factory_md import QA_PROFILES
from lib.orch_yml import Intake, OrchConfig, Project
from lib.project_manifest import ProjectManifest, TrustedSettings, validate_manifest
from lib.project_profiles import CHECK_PREREQUISITE, PROFILE_NOTES, PROFILES, render_profile
from lib.project_scaffold import CHECK, SETUP, ScaffoldError, render_skeleton, write_skeleton
from lib.qa_capabilities import APP_SERVICES, BROWSER, DATASTORE, FIXTURES

CONFIG = OrchConfig(
    poll_seconds=60,
    projects=(Project(repo="acme/shop-web", factory_ref="main", intake=Intake(label="factory:ready")),),
    trusted_logins={"alice": frozenset()},
)
TRUSTED = TrustedSettings.from_orch_config(CONFIG)


def _manifest(qa_profile: str) -> ProjectManifest:
    data: dict[str, Any] = {
        "version": 1,
        "project": {"id": "acme-shop", "name": "Acme Shop"},
        "trusted_ref": "main",
        "repos": [{"repo": "acme/shop-web"}],
        "product_source": {"kind": "doc", "location": "docs/product.md"},
        "tracker": {"kind": "github"},
        "intake": {"label": "factory:ready"},
        "review": {"owners": ["alice"]},
        "verification": {"profile": qa_profile},
    }
    result = validate_manifest(data, TRUSTED)
    assert result.findings == ()
    assert result.manifest is not None
    return result.manifest


def _run(root: Path, script: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([root / script], capture_output=True, text=True, timeout=60, env=env)


def test_the_registry_offers_the_five_starting_points():
    assert set(PROFILES) == {"web", "content", "service", "python", "custom"}


@pytest.mark.parametrize("name", sorted(PROFILES))
def test_every_profile_declares_setup_verification_and_fixtures(name):
    profile = PROFILES[name]
    assert profile.qa_profiles and set(profile.qa_profiles) <= set(QA_PROFILES)
    assert profile.capabilities <= {APP_SERVICES, FIXTURES, DATASTORE, BROWSER}
    for area in ("setup", "verification", "fixtures"):
        declared = getattr(profile, area)
        assert declared or any(item.startswith(area) for item in profile.unresolved), (name, area)

    notes = {item.path: item.text for item in render_profile(_manifest(profile.qa_profiles[0]), name)}[PROFILE_NOTES]
    for item in (CHECK_PREREQUISITE, *profile.setup, *profile.verification, *profile.fixtures, *profile.unresolved):
        assert f"- {item}\n" in notes


def test_only_the_custom_profile_leaves_choices_unresolved():
    assert {name for name, profile in PROFILES.items() if profile.unresolved} == {"custom"}
    custom = PROFILES["custom"]
    assert (custom.setup, custom.verification, custom.fixtures) == ((), (), ())
    assert custom.qa_profiles == QA_PROFILES


def test_custom_profile_reports_unresolved_choices(tmp_path):
    write_skeleton(tmp_path, render_profile(_manifest("none"), "custom"))
    choices = PROFILES["custom"].unresolved
    assert {choice.split(":")[0] for choice in choices} == {"setup", "verification", "fixtures"}
    notes = (tmp_path / PROFILE_NOTES).read_text().split("## Unresolved choices\n")[1]
    assert notes.splitlines() == [f"- {choice}" for choice in choices]

    check = _run(tmp_path, CHECK)

    assert check.returncode != 0
    assert "check: factory.md matches base main and tracker github" in check.stdout
    assert "Unresolved choices" in check.stderr
    for choice in choices:
        assert choice in check.stderr


def test_capabilities_follow_the_kind_of_application():
    assert BROWSER in PROFILES["web"].capabilities
    assert FIXTURES in PROFILES["web"].capabilities
    assert APP_SERVICES in PROFILES["service"].capabilities
    assert BROWSER not in PROFILES["service"].capabilities
    assert PROFILES["python"].capabilities == frozenset()


@pytest.mark.parametrize(
    ("name", "qa_profile", "check_says"),
    [
        ("web", "full-stack", "smoke: GET / listed 2 seeded items"),
        ("python", "none", "smoke: python3 -m app greet Ada printed Hello, Ada!"),
    ],
)
def test_the_smoke_example_runs_in_a_disposable_directory(tmp_path, name, qa_profile, check_says):
    report = write_skeleton(tmp_path, render_profile(_manifest(qa_profile), name))
    assert report.conflicts == ()

    setup = _run(tmp_path, SETUP)
    assert setup.returncode == 0, setup.stderr
    check = _run(tmp_path, CHECK)
    assert check.returncode == 0, check.stdout + check.stderr
    assert "check: factory.md matches base main and tracker github" in check.stdout
    assert check_says in check.stdout


@pytest.mark.parametrize("name", sorted(PROFILES))
def test_setup_refuses_a_python_without_the_pyyaml_the_check_needs(tmp_path, name):
    write_skeleton(tmp_path / "app", render_profile(_manifest(PROFILES[name].qa_profiles[0]), name))
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", tmp_path / "clean"], check=True, timeout=60)
    env = {**os.environ, "PATH": f"{tmp_path / 'clean' / 'bin'}{os.pathsep}{os.environ['PATH']}"}

    setup = _run(tmp_path / "app", SETUP, env)

    assert setup.returncode != 0
    assert "setup: scripts/check.sh needs python3 with PyYAML" in setup.stderr


def test_the_web_example_finds_seeded_items_the_page_escapes(tmp_path):
    write_skeleton(tmp_path, render_profile(_manifest("full-stack"), "web"))
    (tmp_path / "fixtures" / "items.json").write_text(json.dumps([{"name": "Tea & Coffee"}, {"name": "<b>Bold</b>"}]))

    check = _run(tmp_path, CHECK)

    assert check.returncode == 0, check.stdout + check.stderr
    assert "smoke: GET / listed 2 seeded items" in check.stdout


def test_web_first_journey_passes_and_the_fixture_resets(tmp_path):
    write_skeleton(tmp_path, render_profile(_manifest("full-stack"), "web"))
    seed = tmp_path / "fixtures/items.json"
    original = seed.read_bytes()
    items = tmp_path / "var/items.json"

    check = _run(tmp_path, CHECK)
    assert check.returncode == 0, check.stdout + check.stderr
    assert "journey: added Tea & Coffee" in check.stdout
    expected = [*json.loads(original), {"name": "Tea & Coffee"}]
    assert json.loads(items.read_bytes()) == expected

    items.write_text("stale data")
    journey = subprocess.run(
        [sys.executable, tmp_path / "journeys/first-journey.py"], capture_output=True, text=True, timeout=60
    )
    assert journey.returncode == 0, journey.stdout + journey.stderr
    assert json.loads(items.read_bytes()) == expected
    reset = _run(tmp_path, "scripts/reset-fixtures.sh")
    assert reset.returncode == 0, reset.stderr
    assert items.read_bytes() == seed.read_bytes() == original


def test_python_check_runs_without_a_browser(tmp_path):
    files = render_profile(_manifest("none"), "python")
    write_skeleton(tmp_path, files)
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "dirname").symlink_to(shutil.which("dirname"))
    python = tools / "python3"
    python.write_text('#!/bin/sh\nexec "$PYTHON" "$@"\n')
    python.chmod(0o755)

    check = _run(tmp_path, CHECK, {"PATH": str(tools), "PYTHON": sys.executable})

    assert check.returncode == 0, check.stdout + check.stderr
    assert "Hello, Ada!" in check.stdout
    assert "Ran 1 test" in check.stderr
    assert BROWSER not in PROFILES["python"].capabilities
    for item in files:
        assert "browser" not in item.text.lower()
        assert "playwright" not in item.text.lower()


def test_the_python_example_check_runs_its_unit_tests(tmp_path):
    write_skeleton(tmp_path, render_profile(_manifest("none"), "python"))
    (tmp_path / "app" / "__main__.py").write_text("raise SystemExit(3)\n")

    check = _run(tmp_path, CHECK)

    assert check.returncode != 0
    assert "FAILED" in check.stderr


def test_the_web_example_check_fails_when_the_page_loses_its_items(tmp_path):
    write_skeleton(tmp_path, render_profile(_manifest("full-stack"), "web"))
    (tmp_path / "fixtures" / "items.json").write_text("[]\n")

    check = _run(tmp_path, CHECK)

    assert check.returncode != 0
    assert "smoke:" in check.stderr


def test_a_profile_extends_the_skeleton_without_dropping_its_checks():
    manifest = _manifest("full-stack")
    skeleton = {item.path: item for item in render_skeleton(manifest)}
    profiled = {item.path: item for item in render_profile(manifest, "web")}

    assert set(skeleton) < set(profiled)
    for path in (SETUP, CHECK):
        assert profiled[path].text.startswith(skeleton[path].text)
        assert profiled[path].executable
    for path in set(skeleton) - {SETUP, CHECK}:
        assert profiled[path] == skeleton[path]


@pytest.mark.parametrize("name", sorted(PROFILES))
def test_a_rerun_renders_the_same_files(name):
    manifest = _manifest(PROFILES[name].qa_profiles[0])
    assert render_profile(manifest, name) == render_profile(manifest, name)


def test_an_unknown_profile_is_refused():
    with pytest.raises(ScaffoldError, match="unknown project profile 'mobile'"):
        render_profile(_manifest("none"), "mobile")


def test_a_profile_that_does_not_fit_the_manifest_qa_profile_is_refused():
    with pytest.raises(ScaffoldError, match="web profile needs verification.profile full-stack or supabase"):
        render_profile(_manifest("none"), "web")
