from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from itertools import takewhile
from pathlib import Path

import pytest
import yaml

import lib.qa_runners.fake
import lib.qa_smoke
from lib import cli, github_actions, qa_evidence, qa_runners, qa_storage
from lib.factory_md import EXAMPLE_PATHS, QaRunner, parse_factory_md
from lib.journeys import map_ids, parse_source_paths
from lib.load import split_front_matter
from tests.qa_support import FakeStorage, bundle
from tests.spec_docs import spec_text

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_FACTORY_MDS = [path for path in EXAMPLE_PATHS if path.startswith("examples/")]
QA_EXAMPLES = ("examples/aut0/factory.md", "examples/cleffy/factory.md", "examples/tracy/factory.md")


def test_every_project_example_is_covered() -> None:
    shipped = sorted(str(path.relative_to(ROOT)) for path in ROOT.glob("examples/*/factory.md"))
    assert sorted(EXAMPLE_FACTORY_MDS) == shipped
    assert set(QA_EXAMPLES) <= set(shipped)


@pytest.mark.parametrize("relative", EXAMPLE_FACTORY_MDS)
def test_example_passes_check_config(relative: str, capsys: pytest.CaptureFixture[str]) -> None:
    status = cli._check_config(
        ["--orch", str(ROOT / "config/orch.example.yml"), "--factory", str(ROOT / relative)]
    )

    output = capsys.readouterr()
    assert status == 0, output.err
    assert output.err == ""


@pytest.mark.parametrize("relative", QA_EXAMPLES)
def test_example_qa_stanza_is_local_docker_with_visual_hold(relative: str) -> None:
    raw, body = split_front_matter((ROOT / relative).read_text(encoding="utf-8"))
    front = yaml.safe_load(raw)
    qa = front["qa"]
    assert qa["runners"] == ["local-docker"]
    assert qa["visual_hold"] is True
    assert "## QA" in body

    enabled = yaml.safe_dump({**front, "qa": {**qa, "enabled": True}}, sort_keys=False)
    config, findings = parse_factory_md(f"---\n{enabled}---\n{body}", strict=True)

    assert findings == []
    assert config is not None and config.qa is not None
    assert config.qa.runners == (QaRunner("local-docker", qa["local_docker"]["environment"], None),)
    assert config.qa.visual_hold is True


QA_DOCS = (*QA_EXAMPLES, "docs/AUT0-CLEANUP.md")


def _qa_section(relative: str) -> str:
    text = (ROOT / relative).read_text(encoding="utf-8")
    return text.split("\n## QA\n", 1)[1].split("\n## ", 1)[0]


@pytest.mark.parametrize("relative", QA_DOCS)
def test_qa_section_says_the_profile_provisions_nothing(relative: str) -> None:
    section = _qa_section(relative)
    assert re.search(r"profile[^.]*\bloads\b", section) is None
    assert "only labels the result comment's `env=` field" in section
    assert "starts no service for any profile" in section
    assert re.search(r"`lane\.boot` and `lane\.base_url` are placeholders", section)


def test_spec_profile_row_claims_no_provisioning() -> None:
    spec = spec_text()
    row = next(line for line in spec.splitlines() if line.startswith("  | `qa.profile` |"))
    assert "loads" not in row
    assert "starts no service" in row


SMOKE_ORCH = """\
poll_seconds: 30
projects:
  - repo: owner/repo
{storage}trusted_logins:
  maxharris1: [grok-bot]
"""

SMOKE_STORAGE = """\
    qa_storage:
      bucket: factory-qa-owner
      region: us-east-1
      access_key_env: QA_S3_KEY_ID
      secret_key_env: QA_S3_SECRET
      evidence_root: {root}
"""


def smoke_orch(tmp_path: Path, root: Path | None) -> Path:
    storage = "" if root is None else SMOKE_STORAGE.format(root=root)
    orch = tmp_path / "orch.yml"
    orch.write_text(SMOKE_ORCH.format(storage=storage), encoding="utf-8")
    return orch


def smoke(orch: Path, repo: str = "owner/repo", runner: str = "fake") -> int:
    return cli.main(["qa", "smoke", "--repo", repo, "--runner", runner, "--orch", str(orch)])


def _tree(root: Path) -> list[tuple[str, int]]:
    return sorted((str(p.relative_to(root)), p.stat().st_mode) for p in root.rglob("*"))


def test_qa_smoke_passes_with_a_fake_runner_and_leaves_only_the_folders_intake_shares(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "evidence"
    root.mkdir()
    (root / "kept.txt").write_text("operator file\n")
    mode = root.stat().st_mode

    status = smoke(smoke_orch(tmp_path, root))

    out = capsys.readouterr().out.splitlines()
    assert status == 0, out
    assert [line.split(":")[0] for line in out] == [
        "ok project", "ok runner", "ok evidence root", "ok evidence write",
    ]
    assert out[1] == "ok runner: fake fake-1.0"
    assert [path for path, _mode in _tree(root)] == [".staging", "kept.txt", "owner", "owner/repo"]
    assert root.stat().st_mode == mode
    assert (root / "kept.txt").read_text() == "operator file\n"


def test_qa_smoke_writes_where_the_dashboard_reads_and_touches_no_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("orch qa smoke reached GitHub or the network")

    for owner, name in (
        (subprocess, "run"), (subprocess, "Popen"), (urllib.request, "urlopen"), (qa_storage, "urlopen"),
        (github_actions.GitHubReviewActions, "post_issue_comment"),
        (github_actions.GitHubReviewActions, "post_issue_comment_once"),
    ):
        monkeypatch.setattr(owner, name, forbidden)
    root = tmp_path / "evidence"
    root.mkdir()

    status = smoke(smoke_orch(tmp_path, root))

    out = capsys.readouterr().out.splitlines()
    assert status == 0, out
    assert re.fullmatch(
        rf"ok evidence write: {re.escape(str(root))}/owner/repo/smoke/smoke-\d{{14}}-\d+/lane-1/result\.json",
        out[3],
    )
    assert [path for path, _mode in _tree(root)] == [".staging", "owner", "owner/repo"]
    tree = ast.parse(Path(lib.qa_smoke.__file__).read_text(encoding="utf-8"))
    imported = [
        f"{getattr(node, 'module', '')}.{alias.name}"
        for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    ]
    assert imported and not any("github" in name for name in imported)


def test_qa_smoke_keeps_evidence_that_intake_stores_while_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "evidence"
    root.mkdir()
    result = json.dumps({"run_id": "r-1", "lane": 1, "artifacts": []}).encode()
    prefix = qa_storage.lane_prefix("owner/repo", "r-1", 1)
    upload = FakeStorage({prefix + qa_storage.RESULT_NAME: result, prefix + qa_storage.BUNDLE_NAME: bundle()})
    ordinary = qa_evidence.lane_dir(root, "owner/repo", "7", "r-1", 1)
    real_rmtree = shutil.rmtree

    def intake_then_rmtree(path: Path, *args: object, **kwargs: object) -> None:
        if not ordinary.exists() and Path(path).is_relative_to(root / "owner"):
            assert qa_evidence.collect("r-1", 1, storage=upload, repo="owner/repo", ticket="7", root=root)
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", intake_then_rmtree)

    status = smoke(smoke_orch(tmp_path, root))

    assert status == 0, capsys.readouterr().out
    assert (ordinary / qa_storage.RESULT_NAME).read_bytes() == result
    assert not (root / "owner" / "repo" / "smoke").exists()


@pytest.mark.parametrize("pause", ["staging allocation", "lane parent creation"])
def test_qa_smoke_on_a_fresh_root_does_not_break_intake_paused_mid_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], pause: str
) -> None:
    root = tmp_path / "evidence"
    root.mkdir()
    result = json.dumps({"run_id": "r-1", "lane": 1, "artifacts": []}).encode()
    prefix = qa_storage.lane_prefix("owner/repo", "r-1", 1)
    upload = FakeStorage({prefix + qa_storage.RESULT_NAME: result, prefix + qa_storage.BUNDLE_NAME: bundle()})
    paused, smoke_done = threading.Event(), threading.Event()
    outcome: list[object] = []
    real_mkdtemp, real_mkdir = tempfile.mkdtemp, os.mkdir

    def ordinary() -> None:
        try:
            outcome.append(qa_evidence.collect("r-1", 1, storage=upload, repo="owner/repo", ticket="7", root=root))
        except Exception as exc:
            outcome.append(exc)
        finally:
            paused.set()

    intake = threading.Thread(target=ordinary)

    def hold_intake() -> None:
        paused.set()
        smoke_done.wait(10)

    def mkdtemp(*args: object, **kwargs: object) -> str:
        if threading.current_thread() is intake:
            if pause == "staging allocation":
                hold_intake()
        elif not intake.is_alive() and not outcome:
            intake.start()
            paused.wait(10)
        return real_mkdtemp(*args, **kwargs)

    def mkdir(path: object, *args: object, **kwargs: object) -> None:
        real_mkdir(path, *args, **kwargs)
        shared = Path(path) == root / "owner" / "repo"
        if shared and pause == "lane parent creation" and threading.current_thread() is intake:
            hold_intake()

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(os, "mkdir", mkdir)

    status = smoke(smoke_orch(tmp_path, root))
    smoke_done.set()
    intake.join(10)

    assert status == 0, capsys.readouterr().out
    assert len(outcome) == 1 and isinstance(outcome[0], dict), outcome
    assert (qa_evidence.lane_dir(root, "owner/repo", "7", "r-1", 1) / qa_storage.RESULT_NAME).read_bytes() == result


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_qa_smoke_fails_when_intake_cannot_stage_under_a_read_only_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "evidence"
    (root / "owner" / "repo").mkdir(parents=True)
    root.chmod(0o555)
    try:
        status = smoke(smoke_orch(tmp_path, root))
        tree = _tree(root)
    finally:
        root.chmod(0o755)

    output = capsys.readouterr()
    assert status == 1
    assert f"fail evidence write: Permission denied: {root}/.staging" in output.out.splitlines()
    assert [path for path, _mode in tree] == ["owner", "owner/repo"]
    assert "Traceback" not in output.err


def test_qa_smoke_fails_cleanly_on_a_missing_evidence_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "missing"

    status = smoke(smoke_orch(tmp_path, root))

    output = capsys.readouterr()
    assert status == 1
    assert f"fail evidence root: {root} does not exist" in output.out.splitlines()
    assert "fail evidence write: skipped (evidence root failed)" in output.out.splitlines()
    assert not root.exists()
    assert "Traceback" not in output.err


def test_qa_smoke_without_qa_storage_fails_project_and_skips_the_rest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = smoke(smoke_orch(tmp_path, None))

    out = capsys.readouterr().out.splitlines()
    assert status == 1
    assert out[0].startswith("fail project: ")
    assert "qa_storage" in out[0]
    assert out[1] == "ok runner: fake fake-1.0"
    assert out[2:] == [
        "fail evidence root: skipped (project failed)",
        "fail evidence write: skipped (evidence root failed)",
    ]


def test_qa_smoke_reports_a_runner_outage_and_an_unknown_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    down = lib.qa_runners.fake.FakeRunner()
    down.ping_error = qa_runners.RunnerOutage("docker daemon unavailable")
    monkeypatch.setitem(qa_runners._REGISTRY, "fake-down", lambda: down)
    root = tmp_path / "evidence"
    root.mkdir()
    orch = smoke_orch(tmp_path, root)

    assert smoke(orch, runner="fake-down") == 1
    assert "fail runner: docker daemon unavailable" in capsys.readouterr().out.splitlines()

    assert smoke(orch, runner="nope") == 1
    assert "fail runner: no QA runner named 'nope'" in capsys.readouterr().out.splitlines()


def test_qa_smoke_matches_the_repo_case_insensitively_and_refuses_an_unknown_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "evidence"
    root.mkdir()
    orch = smoke_orch(tmp_path, root)

    assert smoke(orch, repo="Owner/Repo") == 0
    capsys.readouterr()
    assert smoke(orch, repo="owner/other") == 1
    assert capsys.readouterr().out.startswith("fail project: owner/other is not in ")


def test_qa_smoke_argument_errors_exit_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["qa", "smoke", "--runner", "fake"]) == 2
    assert cli.main(["qa", "launch"]) == 2
    assert cli.main(["qa", "smoke", "--repo", "owner/repo", "--runner", "fake",
                     "--orch", str(tmp_path / "absent.yml")]) == 1
    assert "orch qa smoke: " in capsys.readouterr().err


ONBOARDING = ROOT / "docs/qa-onboarding.md"
WEB_PROJECTS = ("cleffy", "aut0", "tracy")


def _per_project(web: str, cli_or_service: str) -> list[tuple[str, str]]:
    return [(web, project) for project in WEB_PROJECTS] + [(cli_or_service, "coo")]


def _template(heading: str) -> str:
    lines = iter(ONBOARDING.read_text(encoding="utf-8").splitlines())
    next(line for line in lines if line == f"### {heading}")
    for line in lines:
        assert not line.startswith("#"), f"no fenced block under ### {heading}"
        if line.startswith("```"):
            fence = line[: len(line) - len(line.lstrip("`"))]
            return "\n".join(takewhile(lambda inner: inner != fence, lines)) + "\n"
    raise AssertionError(f"no fenced block under ### {heading}")


def _headings(text: str, level: int) -> list[str]:
    marker, inside, found = "#" * level + " ", False, []
    for line in text.splitlines():
        if line.startswith("```"):
            inside = not inside
        elif not inside and line.startswith(marker):
            found.append(line[len(marker):].strip())
    return found


@pytest.mark.parametrize(("heading", "project"), _per_project("Web stanza", "CLI or service stanza"))
def test_onboarding_stanza_parses_strictly_once_enabled(heading: str, project: str) -> None:
    stanza = yaml.safe_load(_template(heading).replace("<project>", project))
    assert list(stanza) == ["qa"]
    qa = stanza["qa"]
    assert qa["enabled"] is False

    raw, body = split_front_matter((ROOT / "examples/aut0/factory.md").read_text(encoding="utf-8"))
    front = yaml.safe_load(raw)
    front["review"]["verify"] = f"verify-{project}"
    front["qa"] = {**qa, "enabled": True}
    config, findings = parse_factory_md(f"---\n{yaml.safe_dump(front, sort_keys=False)}---\n{body}", strict=True)

    assert findings == []
    assert config is not None and config.qa is not None
    assert config.qa.verify == f"verify-{project}"
    assert config.qa.runners == (QaRunner("local-docker", qa["local_docker"]["environment"], None),)
    assert config.qa.visual_hold is True
    assert config.qa.lane.doctor


@pytest.mark.parametrize(("heading", "project"), _per_project("Web verify skill", "CLI or service verify skill"))
def test_onboarding_verify_skill_has_front_matter_and_sections(heading: str, project: str) -> None:
    raw, body = split_front_matter(_template(heading).replace("<project>", project))
    front = yaml.safe_load(raw)
    assert front["name"] == f"verify-{project}"
    assert isinstance(front["description"], str) and front["description"].strip()
    assert _headings(body, 2) == ["Launch", "Doctor", "Drive", "Evidence", "Cleanup"]


@pytest.mark.parametrize(("heading", "project"), _per_project("Web journey", "CLI or service journey"))
def test_onboarding_journey_has_required_and_optional_source_paths_sections(heading: str, project: str) -> None:
    text = _template(heading).replace("<project>", project).replace("<journey>", "sign-in")
    assert len(_headings(text, 1)) == 1
    assert _headings(text, 2) == [
        "Sub-features",
        "How to get to it (user POV)",
        f"Driving it with verify-{project}",
        "Gotchas",
        "Source paths",
    ]
    source_paths = parse_source_paths(text)
    assert len(source_paths) >= 2


def test_onboarding_and_intake_decision_permit_optional_source_paths_section() -> None:
    onboarding = ONBOARDING.read_text(encoding="utf-8")
    how_parts = onboarding.split("\n## How the parts connect\n", 1)[1].split("\n## 1. ", 1)[0]
    feature_map_section = onboarding.split("\n## 3. The feature map\n", 1)[1].split("\n## 4. ", 1)[0]
    assert "Source paths" in how_parts
    assert "exactly four H2" not in feature_map_section
    assert "Source paths" in feature_map_section
    assert "repository-relative" in feature_map_section
    assert "**" in feature_map_section
    assert "remain valid" in feature_map_section

    decision = (ROOT / "docs/decisions/204-intake-template.md").read_text(encoding="utf-8")
    assert "(the four H2s)" not in decision
    assert "Source paths" in decision

    required_h2s = [
        "Sub-features",
        "How to get to it (user POV)",
        "Driving it with verify-factory",
        "Gotchas",
    ]
    features_dir = ROOT / "skills/factory/verify-factory/features"
    journeys = sorted(path for path in features_dir.glob("*.md") if path.name != "README.md")
    assert journeys
    for journey in journeys:
        headings = _headings(journey.read_text(encoding="utf-8"), 2)
        assert headings in (required_h2s, [*required_h2s, "Source paths"]), journey.name


def test_onboarding_feature_map_links_a_journey_the_map_accepts() -> None:
    readme = _template("Feature map README").replace("<journey>", "sign-in")
    links = re.findall(r"\]\(\./([^)]+)\)", readme)
    assert links == ["sign-in.md"]
    assert map_ids({"README.md", *links}) == {"sign-in"}


def test_onboarding_check_config_command_passes_once_qa_is_turned_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)
    monkeypatch.chdir(tmp_path)
    smoke_orch(tmp_path, None)
    (tmp_path / "orch.local.yml").write_text(
        "projects:\n  - repo: owner/repo\n" + SMOKE_STORAGE.format(root=tmp_path), encoding="utf-8"
    )
    raw, body = split_front_matter((ROOT / "examples/aut0/factory.md").read_text(encoding="utf-8"))
    front = yaml.safe_load(raw)
    front["qa"] = {**yaml.safe_load(_template("Web stanza").replace("<project>", "aut0"))["qa"], "enabled": True}
    (tmp_path / "factory.md").write_text(f"---\n{yaml.safe_dump(front, sort_keys=False)}---\n{body}", encoding="utf-8")

    commands = re.findall(r"`orch check-config ([^`]*)`", ONBOARDING.read_text(encoding="utf-8"))
    assert commands
    for command in commands:
        argv = command.replace("<owner>/<repo>", "owner/repo").split()
        status = cli._check_config([*argv, "--orch", str(tmp_path / "orch.yml")])
        output = capsys.readouterr()
        assert status == 0, output.err


def test_onboarding_worker_commands_are_ones_the_service_script_accepts() -> None:
    script = (ROOT / "deploy/qa-worker-service.sh").read_text(encoding="utf-8")
    usage = re.search(r"usage: qa-worker-service\.sh \{([^}]*)\}", script)
    assert usage
    accepted = set(usage.group(1).split("|"))
    section = ONBOARDING.read_text(encoding="utf-8").split("\n## 5. Run the QA worker\n", 1)[1]
    commands = set(re.findall(r"deploy/qa-worker-service\.sh ([a-z-]+)", section))
    assert commands == accepted
    for phrase in ("ORCH_QA_CLOUD_ENV_FILE", "0600", "orch qa smoke --repo <owner>/<repo> --runner claude-cloud`"):
        assert phrase in section, phrase


def _worker_section() -> str:
    return ONBOARDING.read_text(encoding="utf-8").split("\n## 5. Run the QA worker\n", 1)[1]


def test_onboarding_smoke_command_runs_with_the_qa_cloud_env(tmp_path: Path) -> None:
    smoke = _worker_section().split("\n### Smoke\n", 1)[1]
    command = next(span for span in re.findall(r"`([^`]+)`", smoke) if "qa smoke" in span)
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    (home / ".config/factory").mkdir(parents=True)
    (home / "factory").symlink_to(ROOT)
    env_file = home / ".config/factory/qa-cloud.env"
    env_file.write_text("ORCH_QA_CLAUDE_CONFIG_DIR=/srv/claude-config\n", encoding="utf-8")
    env_file.chmod(0o600)
    orch = home / ".local/bin/orch"
    orch.write_text('#!/bin/sh\necho "$* config=${ORCH_QA_CLAUDE_CONFIG_DIR:-unset}"\n', encoding="utf-8")
    orch.chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{home}/.local/bin:/usr/bin:/bin"}
    result = subprocess.run(
        ["bash", "-c", command.replace("<owner>/<repo>", "o/r")],
        env=env, text=True, capture_output=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "qa smoke --repo o/r --runner claude-cloud config=/srv/claude-config\n"


def _sentences(text: str, word: str) -> list[str]:
    flat = " ".join(text.split())
    return [sentence for sentence in re.split(r"(?<=\.) ", flat) if word in sentence]


def test_onboarding_names_every_condition_for_claude_cloud_ssh_mode() -> None:
    [condition] = _sentences(_worker_section(), "orch_host")
    for word in ("local: true", "claude", "another user"):
        assert word in condition, word


def test_onboarding_scopes_the_env_file_override_to_the_shell_service() -> None:
    [override] = _sentences(_worker_section(), "ORCH_QA_CLOUD_ENV_FILE")
    assert "qa-worker-service.sh" in override
    assert "orch-qa-worker.service" in override


_PATH_LIST_KEYS = frozenset(
    {"qa.paths", "hold.paths", "shared_paths", "feeder.exclusive_paths", "ci.force_rerun_paths"}
)


def _path_list_findings(key: str, paths: list[str]) -> list[object]:
    assert key in _PATH_LIST_KEYS, key
    raw, body = split_front_matter((ROOT / "examples/aut0/factory.md").read_text(encoding="utf-8"))
    front = yaml.safe_load(raw)
    if key == "shared_paths":
        front["shared_paths"] = paths
    else:
        section, field = key.split(".", 1)
        front[section] = {**front.get(section, {}), field: paths}
    _, findings = parse_factory_md(f"---\n{yaml.safe_dump(front, sort_keys=False)}---\n{body}", strict=True)
    return findings


def test_onboarding_and_config_docs_match_accepted_path_grammars() -> None:
    mismatches: list[str] = []

    onboarding = ONBOARDING.read_text(encoding="utf-8")
    feature_map_section = onboarding.split("\n## 3. The feature map\n", 1)[1].split("\n## 4. ", 1)[0]
    [grammar_sentence] = _sentences(feature_map_section, "grammar")
    template_paths: list[str] = []
    for heading in ("Web journey", "CLI or service journey"):
        text = _template(heading).replace("<project>", "cleffy").replace("<journey>", "sign-in")
        template_paths.extend(parse_source_paths(text))
    assert any(path.endswith("/") for path in template_paths)

    onboarding_keys = [span for span in re.findall(r"`([^`]+)`", grammar_sentence) if span in _PATH_LIST_KEYS]
    assert "qa.paths" in onboarding_keys
    assert _path_list_findings("hold.paths", ["src/components/sign-in/"])
    for key in onboarding_keys:
        findings = _path_list_findings(key, template_paths)
        if findings:
            mismatches.append(f"docs/qa-onboarding.md: {key} rejected template paths: {findings}")

    config_doc = (ROOT / "docs/architecture/config.md").read_text(encoding="utf-8")
    qa_paths_row = next(line for line in config_doc.splitlines() if line.startswith("  | `qa.paths` |"))
    row_after_key = qa_paths_row.split("  | `qa.paths` |", 1)[1]
    compared_keys = [span for span in re.findall(r"`([^`]+)`", row_after_key) if span in _PATH_LIST_KEYS]
    assert compared_keys

    dir_prefix = ["src/components/search/"]
    qa_accepts_dir = _path_list_findings("qa.paths", dir_prefix) == []
    assert qa_accepts_dir
    for key in compared_keys:
        key_accepts_dir = _path_list_findings(key, dir_prefix) == []
        if key_accepts_dir is not qa_accepts_dir:
            mismatches.append(
                f"docs/architecture/config.md: qa.paths accepts {dir_prefix!r} ({qa_accepts_dir}) "
                f"but compared key {key} disagrees ({key_accepts_dir})"
            )

    assert mismatches == []
