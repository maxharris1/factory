from __future__ import annotations

import ast
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import urllib.request
from itertools import takewhile
from pathlib import Path

import pytest
import yaml

import tests.qa_fakes
import lib.qa_smoke
from lib import cli, github_actions, qa_evidence, qa_runners, qa_storage
from lib.factory_md import EXAMPLE_PATHS, QaRunner, parse_factory_md
from lib.journeys import map_ids, parse_source_paths
from lib.load import split_front_matter
from tests.qa_support import FakeStorage, bundle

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
      evidence_url: https://dash.test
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
    down = tests.qa_fakes.FakeRunner()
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


def probe_project(tmp_path: Path, **overrides: object) -> Path:
    project = tmp_path / "product"
    project.mkdir()
    raw, _ = split_front_matter((ROOT / "examples/cleffy/factory.md").read_text())
    front = yaml.safe_load(raw)
    front["qa"] = {
        "enabled": True,
        "runners": ["local-docker"],
        "local_docker": {"environment": "fixture:offline"},
        "profile": "full-stack",
        "setup": "test -f tracked && test ! -f untracked && test -z \"$PROBE_SECRET\" && touch prepared",
        "lane": {
            "boot": "test -f prepared && touch running",
            "doctor": ["test -f running", "touch healthy"],
            "base_url": "http://127.0.0.1:8080",
        },
        "fixtures": {"load": "test -f healthy && test ! -f seeded && touch seeded && echo PRIVATE"},
        **overrides,
    }
    (project / "factory.md").write_text(f"---\n{yaml.safe_dump(front)}---\n")
    (project / "tracked").touch()
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "add", "."], cwd=project, check=True)
    subprocess.run(
        [
            "git",
            "-c", "maintenance.auto=false",
            "-c", "gc.auto=0",
            "-c", "user.name=qa",
            "-c", "user.email=qa@example.org",
            "commit", "-qm", "fixture",
        ],
        cwd=project,
        check=True,
    )
    (project / "untracked").touch()
    return project


@pytest.fixture
def probe_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    monkeypatch.setenv("PROBE_SECRET", "PRIVATE")
    calls: list[str] = []
    containers: dict[str, subprocess.Popen] = {}
    run = subprocess.run

    def docker(argv, **kwargs):
        if argv[0] != "docker":
            return run(argv, **kwargs)
        calls.append(argv[1])
        if argv[1] == "version":
            return subprocess.CompletedProcess(argv, 0, "PRIVATE", "")
        if argv[1] == "rm":
            process = containers.pop(argv[-1])
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2)
            if getattr(request, "param", 0):
                raise subprocess.CalledProcessError(1, argv, stderr=b"PRIVATE")
            return subprocess.CompletedProcess(argv, 0)
        assert argv[1] == "run"
        assert {"--network=none", "--pull=never", "--rm", "fixture:offline"} <= set(argv)
        assert not {"-v", "--volume", "--mount", "-e", "--env-file"} & set(argv)
        name = argv[argv.index("--name") + 1]
        assert 0 < kwargs["timeout"] <= lib.qa_smoke.PROBE_SECONDS
        command = [argv[argv.index("--entrypoint") + 1], *argv[argv.index("fixture:offline") + 1:]]
        with tempfile.TemporaryDirectory(dir=tmp_path) as workspace:
            timeout = kwargs.pop("timeout")
            process = subprocess.Popen(command, cwd=workspace, env={"PATH": os.defpath},
                                       start_new_session=True, **kwargs)
            containers[name] = process
            stdout, _ = process.communicate(timeout=timeout)
            containers.pop(name)
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            return subprocess.CompletedProcess(argv, process.returncode, stdout)

    monkeypatch.setattr(subprocess, "run", docker)
    yield calls
    assert not containers


def probe(orch: Path, project: Path) -> int:
    return cli.main(["qa", "smoke", "--repo", "owner/repo", "--runner", "local-docker",
                     "--orch", str(orch), "--probe-project", str(project)])


def test_project_probe_repeats_in_a_clean_fixture(tmp_path, capsys, probe_docker):
    root = tmp_path / "PRIVATE"
    root.mkdir()
    project = probe_project(tmp_path)
    orch = smoke_orch(tmp_path, root)
    before = _tree(project)
    reports = []
    for _ in range(2):
        assert probe(orch, project) == 0
        output = capsys.readouterr()
        assert not output.err and "PRIVATE" not in output.out
        reports.append(output.out)
        assert [line.split(":")[0] for line in output.out.splitlines()] == [
            "ok project", "ok runner", "ok evidence root", "ok evidence write",
            "ok setup", "ok boot", "ok health", "ok seed",
        ]
        assert _tree(project) == before
        assert not (root / "owner/repo/smoke").exists()
    assert reports[0] == reports[1]
    assert probe_docker.count("run") == 2


@pytest.mark.parametrize("stage", ["setup", "boot", "health", "seed", "evidence root", "evidence write"])
def test_project_probe_identifies_first_failure_and_skips_dependents(
    tmp_path, capsys, probe_docker, monkeypatch, stage,
):
    root = tmp_path / "PRIVATE"
    if stage != "evidence root":
        root.mkdir()
    if stage == "evidence write":
        (root / ".staging").touch()
    fail = "echo PRIVATE >&2; exit 7"
    lane = {"base_url": "http://localhost:8080", "boot": "true", "doctor": ["true", "true"]}
    overrides = {}
    if stage == "setup":
        overrides["setup"] = fail
    if stage == "boot":
        lane["boot"] = fail
    if stage == "health":
        lane["doctor"] = ["true", fail]
        monkeypatch.setattr(lib.qa_smoke, "PROBE_SECONDS", 1)
    if stage == "seed":
        overrides["fixtures"] = {"load": fail}
    project = probe_project(tmp_path, lane=lane, **overrides)
    assert probe(smoke_orch(tmp_path, root), project) == 1
    output = capsys.readouterr()
    assert not output.err and "PRIVATE" not in output.out
    assert f"first issue: {stage}:" in output.out
    stages = ["evidence root", "evidence write", "setup", "boot", "health", "seed"]
    for skipped in stages[stages.index(stage) + 1:]:
        assert f"fail {skipped}: skipped (" in output.out
    assert ("run" in probe_docker) == (not stage.startswith("evidence"))
    assert not (root / "owner/repo/smoke").exists()


@pytest.mark.parametrize("stage,probe_docker", [("setup", 0), ("health", 1)], indirect=["probe_docker"])
def test_project_probe_timeout_removes_the_container(tmp_path, capsys, probe_docker, monkeypatch, stage):
    hang = "echo PRIVATE; exec sleep 30"
    lane = {"base_url": "http://localhost", "boot": "true", "doctor": [hang]}
    project = probe_project(tmp_path, setup=hang if stage == "setup" else "true", lane=lane)
    monkeypatch.setattr(lib.qa_smoke, "PROBE_SECONDS", 1)
    assert probe(smoke_orch(tmp_path, tmp_path), project) == 1
    output = capsys.readouterr()
    assert "PRIVATE" not in output.out + output.err
    assert f"first issue: {stage}: timed out" in output.out
    assert f"fail seed: skipped ({stage} failed)" in output.out
    assert probe_docker[-1] == "rm"
    if stage == "health":
        assert "cleanup failed" in output.out


def test_project_probe_waits_for_a_foreground_server(tmp_path, capsys, probe_docker):
    lane = {"boot": "sleep 0.4 && touch running && exec sleep 30",
            "doctor": ["test -f running"], "base_url": "http://localhost"}
    project = probe_project(tmp_path, lane=lane, fixtures={})
    assert probe(smoke_orch(tmp_path, tmp_path), project) == 0
    assert "ok seed: not configured" in capsys.readouterr().out


def test_project_probe_waits_for_a_service_after_its_launcher_exits(tmp_path, capsys, probe_docker):
    lane = {"boot": "(sleep 0.5 && touch running) >/dev/null 2>&1 &",
            "doctor": ["test -f running", "touch healthy"], "base_url": "http://localhost"}
    project = probe_project(tmp_path, lane=lane)
    assert probe(smoke_orch(tmp_path, tmp_path), project) == 0
    output = capsys.readouterr().out
    assert "ok health: passed" in output
    assert "ok seed: passed" in output
    assert probe_docker == ["version", "run"]


def test_project_probe_stops_an_unhealthy_service_at_the_deadline(tmp_path, capsys, probe_docker, monkeypatch):
    lane = {"boot": "true", "doctor": ["echo PRIVATE; test -f never"], "base_url": "http://localhost"}
    project = probe_project(tmp_path, lane=lane, fixtures={"load": "echo PRIVATE >&3; touch seeded"})
    monkeypatch.setattr(lib.qa_smoke, "PROBE_SECONDS", 1)
    assert probe(smoke_orch(tmp_path, tmp_path), project) == 1
    output = capsys.readouterr()
    assert "PRIVATE" not in output.out + output.err
    assert "first issue: health: timed out, check qa.lane.doctor" in output.out
    assert "fail seed: skipped (health failed)" in output.out
    assert probe_docker[-1] == "rm"


def test_project_probe_requires_enabled_qa_in_the_commit(tmp_path, capsys, probe_docker):
    project = probe_project(tmp_path, enabled=False)
    (project / "factory.md").write_text("PRIVATE")
    assert probe(smoke_orch(tmp_path, tmp_path), project) == 1
    output = capsys.readouterr()
    assert "first issue: setup: check committed factory.md" in output.out
    assert "fail boot: skipped (setup failed)" in output.out
    assert "PRIVATE" not in output.out + output.err
    assert probe_docker == ["version"]


def test_project_probe_never_pings_a_cloud_runner(tmp_path, capsys, monkeypatch):
    def forbidden(*args):
        pytest.fail("offline probe contacted a cloud runner")

    monkeypatch.setattr(qa_runners, "create_for_host", forbidden)
    status = cli.main(["qa", "smoke", "--repo", "owner/repo", "--runner", "claude-cloud",
                       "--orch", str(smoke_orch(tmp_path, tmp_path)), "--probe-project", str(tmp_path)])
    assert status == 1
    assert "first issue: runner: project probes require local-docker" in capsys.readouterr().out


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


