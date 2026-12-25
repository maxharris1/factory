from __future__ import annotations

import getpass
import os
import socket
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lib.factory_md import parse_factory_md
from lib.orch_yml import Intake, OrchConfig, Project
from lib.project_manifest import ProjectManifest, TrustedSettings, validate_manifest
from lib.project_scaffold import (
    CHECK,
    FACTORY_MD,
    INSTRUCTIONS,
    PRODUCT_NOTES,
    SETUP,
    ScaffoldError,
    render_skeleton,
    write_skeleton,
)

CONFIG = OrchConfig(
    poll_seconds=60,
    projects=(
        Project(repo="acme/shop-web", factory_ref="main", intake=Intake(label="factory:ready")),
        Project(
            repo="acme/shop-api",
            factory_ref="dev",
            linear_project_ids=frozenset({"lin-shop"}),
            intake=Intake(linear_state="Ready", base_branches={"lin-shop": "release"}),
        ),
    ),
    trusted_logins={"alice": frozenset()},
)
TRUSTED = TrustedSettings.from_orch_config(CONFIG)
PATHS = (FACTORY_MD, INSTRUCTIONS, PRODUCT_NOTES, SETUP, CHECK)


def _manifest(**overrides: Any) -> ProjectManifest:
    data: dict[str, Any] = {
        "version": 1,
        "project": {"id": "acme-shop", "name": "Acme Shop"},
        "trusted_ref": "main",
        "repos": [{"repo": "acme/shop-web"}],
        "product_source": {"kind": "doc", "location": "docs/product.md"},
        "tracker": {"kind": "github"},
        "intake": {"label": "factory:ready"},
        "review": {"owners": ["alice"]},
        "verification": {"profile": "none", "verify": "verify-shop"},
    }
    data.update(overrides)
    result = validate_manifest(data, TRUSTED)
    assert result.findings == ()
    assert result.manifest is not None
    return result.manifest


LINEAR = {
    "trusted_ref": "dev",
    "repos": [{"repo": "acme/shop-api", "base": "release"}],
    "product_source": {"kind": "linear", "location": "lin-shop"},
    "tracker": {"kind": "linear", "linear_project_ids": ["lin-shop"]},
    "intake": {"linear_state": "Ready"},
}


@pytest.mark.parametrize(
    ("overrides", "base", "tracker", "intake"),
    [
        ({}, "main", "github", "factory:ready"),
        (LINEAR, "release", "linear", "Ready"),
    ],
)
def test_every_file_carries_the_trusted_branch_and_tracker(overrides, base, tracker, intake):
    files = {item.path: item for item in render_skeleton(_manifest(**overrides))}

    assert tuple(files) == PATHS
    config, findings = parse_factory_md(files[FACTORY_MD].text, strict=True)
    assert findings == []
    assert config is not None
    assert (config.base_branch, config.tickets) == (base, tracker)
    for path in (INSTRUCTIONS, PRODUCT_NOTES):
        assert f"Base branch: `{base}`" in files[path].text
        assert f"Tracker: {tracker}" in files[path].text
        assert intake in files[path].text
    for path in (SETUP, CHECK):
        assert files[path].executable
        assert f"BASE_BRANCH={base}\n" in files[path].text
        assert f"TRACKER={tracker}\n" in files[path].text


def test_review_verify_follows_the_manifest():
    with_skill = render_skeleton(_manifest())[0].text
    without = render_skeleton(_manifest(verification={"profile": "none"}))[0].text

    assert parse_factory_md(with_skill)[0].verify == "verify-shop"
    assert parse_factory_md(without)[0].verify == "none"


def test_a_manifest_the_strict_parser_refuses_is_not_rendered():
    with pytest.raises(ScaffoldError, match="review.verify"):
        render_skeleton(_manifest(verification={"profile": "none", "verify": "Verify Shop"}))


def test_a_repo_outside_the_manifest_is_refused():
    with pytest.raises(ScaffoldError, match="acme/other"):
        render_skeleton(_manifest(), repo="acme/other")


def test_the_generated_check_passes_and_catches_a_drifted_branch(tmp_path):
    write_skeleton(tmp_path, render_skeleton(_manifest()))

    assert subprocess.run([tmp_path / SETUP], capture_output=True).returncode == 0
    assert subprocess.run([tmp_path / CHECK], capture_output=True).returncode == 0
    factory = tmp_path / FACTORY_MD
    factory.write_text(factory.read_text().replace("base_branch: main", "base_branch: dev"))
    assert subprocess.run([tmp_path / CHECK], capture_output=True).returncode != 0


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mode & 0o777)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_a_rerun_produces_the_same_files(tmp_path):
    first_dir, second_dir = tmp_path / "a", tmp_path / "b"
    first_dir.mkdir()
    second_dir.mkdir()

    first = write_skeleton(first_dir, render_skeleton(_manifest()))
    write_skeleton(second_dir, render_skeleton(_manifest()))
    before = _snapshot(first_dir)
    rerun = write_skeleton(first_dir, render_skeleton(_manifest()))

    assert first.written == PATHS
    assert (rerun.written, rerun.unchanged, rerun.conflicts) == ((), PATHS, ())
    assert _snapshot(first_dir) == before == _snapshot(second_dir)
    assert before[SETUP][1] == 0o755 and before[FACTORY_MD][1] == 0o644


def test_a_conflicting_user_file_is_preserved_and_reported(tmp_path):
    (tmp_path / "AGENTS.md").write_text("my own rules\n")
    (tmp_path / "docs").write_text("a file where a directory goes\n")

    report = write_skeleton(tmp_path, render_skeleton(_manifest()))

    assert report.conflicts == (INSTRUCTIONS, PRODUCT_NOTES)
    assert report.written == (FACTORY_MD, SETUP, CHECK)
    assert (tmp_path / "AGENTS.md").read_text() == "my own rules\n"
    assert (tmp_path / "docs").read_text() == "a file where a directory goes\n"


def test_a_symlinked_target_is_a_conflict_and_is_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "repo"
    root.mkdir()
    (root / "scripts").symlink_to(outside)

    report = write_skeleton(root, render_skeleton(_manifest()))

    assert report.conflicts == (SETUP, CHECK)
    assert list(outside.iterdir()) == []


def test_no_generated_file_holds_host_values_or_remote_writes(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the scaffold started a process")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    write_skeleton(tmp_path, render_skeleton(_manifest(**LINEAR)))

    text = "\n".join(content.decode() for content, _ in _snapshot(tmp_path).values())
    host_values = {str(tmp_path), str(Path.home()), os.getcwd(), socket.gethostname(), getpass.getuser()}
    for value in host_values:
        assert value not in text
    for remote in ("git push", "git remote", "gh ", "curl", "wget", "http://", "https://"):
        assert remote not in text


def _check_exit(root: Path) -> int:
    return subprocess.run([root / CHECK], capture_output=True).returncode


@pytest.mark.parametrize("ref", ["2026", "v1.3", "yes", "on-call"])
def test_the_generated_check_passes_for_any_strict_branch(tmp_path, ref):
    config = OrchConfig(
        poll_seconds=60,
        projects=(Project(repo="acme/shop-web", factory_ref=ref, intake=Intake(label="factory:ready")),),
        trusted_logins={"alice": frozenset()},
    )
    result = validate_manifest(
        {
            "version": 1,
            "project": {"id": "acme-shop"},
            "trusted_ref": ref,
            "repos": [{"repo": "acme/shop-web"}],
            "product_source": {"kind": "doc", "location": "docs/product.md"},
            "tracker": {"kind": "github"},
            "intake": {"label": "factory:ready"},
            "review": {"owners": ["alice"]},
            "verification": {"profile": "none"},
        },
        TrustedSettings.from_orch_config(config),
    )
    assert result.findings == () and result.manifest is not None
    files = render_skeleton(result.manifest)
    assert parse_factory_md(files[0].text, strict=True)[0].base_branch == ref

    write_skeleton(tmp_path, files)

    assert _check_exit(tmp_path) == 0


def test_the_generated_check_compares_front_matter_values_literally(tmp_path):
    root = tmp_path / "dotted"
    root.mkdir()
    write_skeleton(root, render_skeleton(_manifest(trusted_ref="main", repos=[{"repo": "acme/shop-web", "base": "main"}])))
    factory = root / FACTORY_MD
    original = factory.read_text()

    factory.write_text(original.replace("base_branch: main", "base_branch: mai."))
    assert _check_exit(root) != 0

    factory.write_text(original.replace("tickets: github", "tickets: linear") + "\n```yaml\ntickets: github\n```\n")
    assert _check_exit(root) != 0

    factory.write_text(original)
    assert _check_exit(root) == 0


def test_the_generated_check_limits_repeated_aliases(tmp_path):
    write_skeleton(tmp_path, render_skeleton(_manifest()))
    factory = tmp_path / FACTORY_MD
    original = factory.read_text()

    def with_levels(count: int) -> str:
        lines = ["a0: &a0 !!set {k0, k1}"]
        lines += [f"a{n}: &a{n} !!set {{<<: [{', '.join([f'*a{n - 1}'] * 10)}]}}" for n in range(1, count)]
        return original.replace("---\n", "---\n" + "\n".join(lines) + "\n", 1)

    factory.write_text(with_levels(2))
    assert _check_exit(tmp_path) == 0
    factory.write_text(with_levels(6))
    assert _check_exit(tmp_path) != 0
    factory.write_text(original.replace("---\n", "---\nloop: &loop [*loop]\n", 1))
    assert _check_exit(tmp_path) != 0


def _relinear(text: str) -> str:
    return text.replace("tickets: github", "tickets: linear") + "\n```yaml\ntickets: github\n```\n"


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda text: text.replace("\n---\n", "\n--- \n", 1), id="closing-trailing-space"),
        pytest.param(lambda text: _relinear(text).replace("\n---\n", "\n--- \n", 1), id="closing-trailing-space-relinear"),
        pytest.param(lambda text: _relinear(text).replace("\n---\n", "\n\t---\r\n", 1), id="closing-tab-cr-relinear"),
        pytest.param(lambda text: text.replace("---\n", "--- \n", 1), id="opening-trailing-space"),
        pytest.param(lambda text: text.replace("---\n", " ---\t\n", 1), id="opening-surrounding-space"),
        pytest.param(lambda text: text.replace("\n", "\r\n"), id="crlf"),
        pytest.param(lambda text: text.replace("\n---\n", "\n", 1), id="unterminated"),
        pytest.param(lambda text: text.replace("tickets: github", 'tickets: "github"'), id="double-quoted-tracker"),
        pytest.param(lambda text: text.replace("tickets: github", "tickets:  github"), id="extra-space-after-key"),
        pytest.param(lambda text: text.replace("base_branch: main", "base_branch: 'main'"), id="single-quoted-branch"),
        pytest.param(lambda text: text.replace("tickets: github", "tickets: github # tracker"), id="trailing-comment"),
        pytest.param(lambda text: text.replace("tickets: github", "tickets: linear\ntickets: github"), id="duplicate-key"),
        pytest.param(lambda text: text.replace("base_branch: main", "base_branch: 'mai'"), id="quoted-other-branch"),
    ],
)
def test_the_generated_check_agrees_with_strict_parsing(tmp_path, mutate):
    write_skeleton(tmp_path, render_skeleton(_manifest()))
    factory = tmp_path / FACTORY_MD
    factory.write_bytes(mutate(factory.read_text()).encode())

    config, findings = parse_factory_md(factory.read_bytes().decode(), strict=True)
    agrees = not findings and config is not None and (config.base_branch, config.tickets) == ("main", "github")

    assert (_check_exit(tmp_path) == 0) == agrees


@pytest.mark.parametrize(
    "location",
    ["/home/someone/product.md", "~/product.md", "C:\\Users\\someone\\product.md", "file:///srv/product.md", "../../product.md"],
)
def test_a_local_host_path_product_source_is_refused(location):
    manifest = _manifest(product_source={"kind": "doc", "location": location})

    with pytest.raises(ScaffoldError, match="product_source.location"):
        render_skeleton(manifest)


def test_a_rerun_reports_an_entrypoint_that_lost_its_executable_bit(tmp_path):
    write_skeleton(tmp_path, render_skeleton(_manifest()))
    (tmp_path / CHECK).chmod(0o644)

    report = write_skeleton(tmp_path, render_skeleton(_manifest()))

    assert report.conflicts == (CHECK,)
    assert (tmp_path / CHECK).stat().st_mode & 0o777 == 0o644
