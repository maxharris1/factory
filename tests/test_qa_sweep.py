from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib import cli
from lib.qa_storage import S3Storage, StoredObject
from tests.test_check_config_qa_storage import ENTRY, write_orch

OLD = "qa/repo/run-1/lane-1/result.json"
NEW = "qa/repo/run-2/lane-1/result.json"
PACK = "packs/pack-a"


class AgedStorage:
    def __init__(self, ages: dict[str, int]) -> None:
        now = datetime.now(timezone.utc)
        self.objects = {key: now - timedelta(days=days) for key, days in ages.items()}
        self.prefixes: list[str] = []
        self.entries: list[object] = []

    def list_objects(self, prefix: str) -> list[StoredObject]:
        self.prefixes.append(prefix)
        return [StoredObject(key, when) for key, when in self.objects.items() if key.startswith(prefix)]

    def delete(self, key: str) -> bool:
        return self.objects.pop(key, None) is not None


@pytest.fixture(autouse=True)
def overlay_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> AgedStorage:
    storage = AgedStorage({OLD: 10, NEW: 3, PACK: 400})

    def from_entry(entry):
        storage.entries.append(entry)
        return storage

    monkeypatch.setattr(S3Storage, "from_entry", staticmethod(from_entry))
    return storage


def orch(tmp_path: Path) -> str:
    return str(write_orch(tmp_path, ENTRY + "      lifecycle_days: 7\n"))


def test_sweep_deletes_only_qa_objects_older_than_lifecycle_days(
    tmp_path: Path, store: AgedStorage, capsys: pytest.CaptureFixture[str]
) -> None:
    status = cli.main(["qa", "sweep", "--repo", "Owner/Repo", "--orch", orch(tmp_path)])

    out = capsys.readouterr()
    assert status == 0, out.err
    assert set(store.objects) == {NEW, PACK}
    assert store.prefixes == ["qa/repo/"]
    assert store.entries[0].bucket == "factory-qa-owner"
    assert out.out.splitlines() == [
        f"deleted {OLD}",
        "1 objects under qa/repo/ older than 7 days deleted",
    ]


def test_sweep_dry_run_deletes_nothing(
    tmp_path: Path, store: AgedStorage, capsys: pytest.CaptureFixture[str]
) -> None:
    status = cli.main(["qa", "sweep", "--repo", "owner/repo", "--orch", orch(tmp_path), "--dry-run"])

    assert status == 0
    assert set(store.objects) == {OLD, NEW, PACK}
    assert capsys.readouterr().out.splitlines() == [
        f"would delete {OLD}",
        "1 objects under qa/repo/ older than 7 days would be deleted",
    ]


def test_sweep_without_qa_storage_exits_1(
    tmp_path: Path, store: AgedStorage, capsys: pytest.CaptureFixture[str]
) -> None:
    status = cli.main(["qa", "sweep", "--repo", "owner/repo", "--orch", str(write_orch(tmp_path))])

    assert status == 1
    assert capsys.readouterr().err.startswith("orch qa sweep: owner/repo has no projects[].qa_storage")
    assert set(store.objects) == {OLD, NEW, PACK}


def test_sweep_of_an_unknown_repo_exits_1(
    tmp_path: Path, store: AgedStorage, capsys: pytest.CaptureFixture[str]
) -> None:
    status = cli.main(["qa", "sweep", "--repo", "owner/other", "--orch", orch(tmp_path)])

    assert status == 1
    assert capsys.readouterr().err.startswith("orch qa sweep: owner/other")


def test_sweep_reports_a_storage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("QA_S3_KEY_ID", raising=False)

    status = cli.main(["qa", "sweep", "--repo", "owner/repo", "--orch", orch(tmp_path)])

    assert status == 1
    assert capsys.readouterr().err == "orch qa sweep: environment variable QA_S3_KEY_ID is not set\n"
