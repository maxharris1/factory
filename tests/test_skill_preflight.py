"""The waiter's skill preflight on the placed device (issue #179, SF-7).

Before a harness starts, every file skills/skills.lock pins must be on the
placed device with the hash the lock records: the installed skills under the
bot's skills directory, and the whole pinned tree in the device's deployed
factory checkout, which the routers read pstack's docs/ and agents/ and
skills/factory/harness/ from. The box is read in place; a remote device
answers one ssh call (tests/fake_ssh.py here, which runs the real script
against a fake home).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest

from lib import account_home, device_sync, skill_preflight
from lib.device_pool import UNREACHABLE_BACKOFF_SECONDS, DevicePool, Placement
from lib.device_pool import placement_blocked as pool_blocked
from lib.job_state import MAX_FREE_REQUEUES, free_requeues
from lib.machines_yml import Device as MachinesDevice, load_machines_yml
from lib.pstack_pin import install_skills
from lib.remote import SshTransport
from lib.queue import SQLiteJobQueue, _ensure_job_events
from lib import waiter
from lib.waiter import HarnessCommand, Waiter
from tests.test_remote_start import Ssh
from tests.pool_helpers import LOCAL_BOX_MACHINES
from tests.test_waiter import FakeContext, FakeSpawn, enqueue, state
from tests.test_waiter_remote import remote_machines

REPO = Path(__file__).resolve().parents[1]

PSTACK = {
    "skills/poteto-mode/SKILL.md": "poteto-mode\n",
    "skills/poteto-mode/playbooks/orchestrate.md": "**token**\n",
    "skills/tdd/SKILL.md": "tdd\n",
    "skills/interrogate/SKILL.md": "interrogate: run arena\n",
    "skills/arena/SKILL.md": "arena\n",
    "skills/arena/references/rounds.md": "rounds\n",
    "README.md": "not installed\n",
    "LICENSE": "pstack license\n",
    "docs/harness/claude-code.md": "claude adapter\n",
    "agents/poteto-agent.md": "agent\n",
}
FACTORY = {
    "factory-builder/SKILL.md": "builder\n",
    "harness/codex.md": "not a router\n",
}
KIT = {
    "LICENSE": "kit license\n",
    "deslop/SKILL.md": "deslop\n",
}
INSTALLED = {
    "poteto-mode/SKILL.md": PSTACK["skills/poteto-mode/SKILL.md"],
    "poteto-mode/playbooks/orchestrate.md": PSTACK["skills/poteto-mode/playbooks/orchestrate.md"],
    "tdd/SKILL.md": PSTACK["skills/tdd/SKILL.md"],
    "factory-builder/SKILL.md": FACTORY["factory-builder/SKILL.md"],
    "deslop/SKILL.md": KIT["deslop/SKILL.md"],
}
SECTIONS = (("files", "skills/pstack", PSTACK), ("factory", "skills/factory", FACTORY),
            ("kit", "skills/cursor-team-kit", KIT))


@pytest.fixture
def _skill_preflight():
    """The real preflight, over the suite-wide no-op in tests/conftest.py."""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def lock_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "factory"
    lines = ['version: "1.0.0"', f"commit: {'a' * 40}", 'token: "t"']
    for key, _dir, tree in SECTIONS:
        lines.append(f"{key}:")
        lines += [f"  {rel}: {_sha(text)}" for rel, text in sorted(tree.items())]
    (root / "skills").mkdir(parents=True)
    (root / "skills" / "skills.lock").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(skill_preflight, "ROOT", root)
    monkeypatch.setattr(waiter, "FACTORY_CHECKOUT", root)
    return root


def deploy(checkout: Path, *, skip: str | None = None, change: str | None = None) -> None:
    """The deployed factory checkout: every file each lock section pins."""
    for rel, text in checkout_tree().items():
        if rel == skip:
            continue
        path = checkout / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + ("edited\n" if rel == change else ""), encoding="utf-8")


def checkout_tree() -> dict[str, str]:
    return {f"{base}/{rel}": text for _key, base, tree in SECTIONS for rel, text in tree.items()}


def checkout_files(checkout: Path) -> dict[str, str]:
    return {f"{checkout}/{rel}": _sha(text) for rel, text in checkout_tree().items()}


def install(home: Path, *, skip: str | None = None, change: str | None = None) -> None:
    for rel, text in INSTALLED.items():
        if rel == skip:
            continue
        path = home / ".claude" / "skills" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + ("edited\n" if rel == change else ""), encoding="utf-8")


def placed(skills: Path) -> dict[str, str]:
    """{path under the skills dir: sha256} for every file there, through symlinks, bar install markers."""
    found: dict[str, str] = {}
    for dirpath, _dirs, names in os.walk(skills, followlinks=True):
        for name in names:
            path = Path(dirpath) / name
            rel = path.relative_to(skills).as_posix()
            if name != ".orch-owned":
                found[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


def detail_of(db: Path, job_id: str) -> dict:
    with sqlite3.connect(db) as connection:
        raw = connection.execute("SELECT detail FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]
    return json.loads(raw)


class Device:
    """A waiter for claude-bot on the box or the fake-ssh pc, with a spawn that
    notes how many ssh calls had happened when the run started."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, remote: bool,
                 box_root: Path | None = None):
        self.ssh = Ssh(tmp_path)
        for name, value in self.ssh.env().items():
            monkeypatch.setenv(name, value)
        self.home = tmp_path / ("device-home" if remote else "box-home")
        self.home.mkdir()
        monkeypatch.setenv("FAKE_SSH_HOME", str(self.home))
        if not remote:
            monkeypatch.setenv("HOME", str(self.home))
        # Only the device under test is enabled, so it takes the job (issue
        # #223 sends an empty-pool tie off-box).
        machines = remote_machines(tmp_path, box_enabled=not remote, box_slots=5, pc=remote)
        self.checkout = tmp_path / "pc-factory"
        text = machines.read_text(encoding="utf-8")
        line = "    factory_root: /srv/factory\n"
        text = text.replace(line, f"    factory_root: {self.checkout}\n")
        if box_root is not None:
            text = text.replace("    local: true\n", f"    local: true\n    factory_root: {box_root}\n", 1)
        machines.write_text(text, encoding="utf-8")
        self.db = tmp_path / "orch.db"
        self.queue = SQLiteJobQueue(self.db, clock=time.time)
        config, findings = load_machines_yml(machines)
        assert config is not None, findings
        self.spawn = FakeSpawn()
        self.ssh_calls_at_spawn: list[int] = []
        self.log: list[str] = []

        def spawn(argv, **kwargs):
            self.ssh_calls_at_spawn.append(len(self.ssh.calls()))
            return self.spawn(argv, **kwargs)

        self.waiter = Waiter(
            bot="claude-bot",
            queue=self.queue,
            pool=DevicePool(self.queue, config),
            harness=HarnessCommand(bot="claude-bot", command=("fake-harness",)),
            context=FakeContext(),
            state_dir=tmp_path / "state",
            db=self.db,
            machines=machines,
            orch=("python3", "/factory/bin/orch"),
            spawn=spawn,
            log=self.log.append,
            environ={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        )

    def run_one(self) -> tuple[str, str | None]:
        job_id = enqueue(self.queue, "a")
        return job_id, self.waiter.step()

    def brief(self) -> str:
        [stdin] = self.spawn.stdin
        return stdin.decode("utf-8")


def test_the_pinned_set_is_every_installed_skill_file_and_the_whole_checkout(lock_root: Path) -> None:
    pinned = skill_preflight.pinned_files(lock_root)
    assert pinned.commit == "a" * 40
    assert pinned.installed == {rel: _sha(text) for rel, text in INSTALLED.items()}
    assert pinned.checkout == {rel: _sha(text) for rel, text in checkout_tree().items()}


def test_the_pinned_set_is_exactly_what_a_real_install_places(tmp_path: Path) -> None:
    root = tmp_path / "factory"
    shutil.copytree(REPO / "skills", root / "skills")
    home = tmp_path / "home"
    assert install_skills(root, home, "local") == []

    pinned = skill_preflight.pinned_files(root)

    for skills in (".claude/skills", ".agents/skills", ".cursor/skills"):
        assert placed(home / skills) == pinned.installed
    assert "deslop/SKILL.md" in pinned.installed
    assert "skills/cursor-team-kit/deslop/SKILL.md" in pinned.checkout


def test_the_pinned_set_covers_the_real_lock() -> None:
    pinned = skill_preflight.pinned_files(REPO)
    for rel in ("poteto-mode/SKILL.md", "principle-prove-it-works/SKILL.md", "tdd/SKILL.md",
                "factory-builder/SKILL.md", "deslop/SKILL.md"):
        assert rel in pinned.installed
    for excluded in ("arena/SKILL.md", "interrogate/SKILL.md", "figure-it-out/SKILL.md"):
        assert excluded not in pinned.installed
    assert not any(rel.startswith("harness/") for rel in pinned.installed)
    for rel in ("skills/pstack/docs/harness/claude-code.md", "skills/pstack/agents/poteto-agent.md",
                "skills/factory/harness/codex.md", "skills/pstack/skills/poteto-mode/SKILL.md",
                "skills/pstack/skills/arena/SKILL.md"):
        assert rel in pinned.checkout


@pytest.mark.parametrize("defect", ["missing", "hash"])
@pytest.mark.parametrize(
    "rel", ["skills/pstack/docs/harness/claude-code.md", "skills/pstack/agents/poteto-agent.md",
            "skills/factory/harness/codex.md"],
)
def test_a_real_install_with_a_router_dependency_missing_or_changed_fails(
    tmp_path: Path, defect: str, rel: str
) -> None:
    root = tmp_path / "factory"
    shutil.copytree(REPO / "skills", root / "skills")
    home = tmp_path / "home"
    assert install_skills(root, home, "local") == []
    report = skill_preflight.check(bot="claude-bot", placement=None, device=None,
                                   transport=SshTransport(), home=home,
                                   checkout=str(root.resolve()), root=root)
    assert report.error is None
    target = root / rel
    if defect == "missing":
        target.unlink()
    else:
        target.write_text("changed adapter\n", encoding="utf-8")

    report = skill_preflight.check(bot="claude-bot", placement=None, device=None,
                                   transport=SshTransport(), home=home,
                                   checkout=str(root.resolve()), root=root)

    assert report.error == f"preflight-{defect}: {root.resolve()}/{rel}"


@pytest.mark.parametrize("rel", ["tdd/SKILL.md", "deslop/SKILL.md"])
def test_a_remote_missing_a_referenced_skill_starts_no_harness_and_fails_with_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, rel: str
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home, skip=rel)
    deploy(device.checkout)

    job_id, started = device.run_one()

    assert started is None
    assert device.spawn.calls == []
    assert state(device.db, job_id) == "failed"
    assert any(f"preflight-missing: ~/.claude/skills/{rel}" in line for line in device.log)
    entry = detail_of(device.db, job_id)["skill_preflight"]
    assert entry["error"] == f"preflight-missing: ~/.claude/skills/{rel}"
    assert entry["device"] == "pc"
    assert len(device.ssh.calls()) == 1


def test_a_remote_hash_mismatch_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home, change="poteto-mode/playbooks/orchestrate.md")
    deploy(device.checkout)

    job_id, started = device.run_one()

    assert started is None
    assert device.spawn.calls == []
    assert state(device.db, job_id) == "failed"
    error = "preflight-hash: ~/.claude/skills/poteto-mode/playbooks/orchestrate.md"
    assert any(error in line for line in device.log)
    assert detail_of(device.db, job_id)["skill_preflight"]["error"] == error


def test_with_everything_present_the_job_detail_records_a_compact_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    deploy(device.checkout)

    job_id, started = device.run_one()

    assert started == job_id
    assert state(device.db, job_id) == "running"
    detail = detail_of(device.db, job_id)
    assert detail["risk"]  # the dispatcher's detail is kept
    entry = detail["skill_preflight"]
    assert entry == {
        "device": "pc",
        "root": "~/.claude/skills",
        "checkout": str(device.checkout),
        "commit": "a" * 40,
        "ok": True,
        "checked_count": len(INSTALLED) + len(checkout_files(device.checkout)),
    }


def test_a_failing_job_detail_lists_only_the_bad_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home, change="poteto-mode/playbooks/orchestrate.md")
    deploy(device.checkout, skip="skills/pstack/docs/harness/claude-code.md")

    job_id, started = device.run_one()

    assert started is None
    assert detail_of(device.db, job_id)["skill_preflight"] == {
        "device": "pc",
        "root": "~/.claude/skills",
        "checkout": str(device.checkout),
        "commit": "a" * 40,
        "ok": False,
        "error": f"preflight-missing: {device.checkout}/skills/pstack/docs/harness/claude-code.md",
        "checked_count": len(INSTALLED) + len(checkout_files(device.checkout)),
        "missing": [f"{device.checkout}/skills/pstack/docs/harness/claude-code.md"],
        "mismatched": ["~/.claude/skills/poteto-mode/playbooks/orchestrate.md"],
    }


def _report(**fields: object) -> skill_preflight.Report:
    base: dict[str, object] = dict(
        device="pc", skills_dir=".claude/skills", checkout="/f", commit="c", checked_count=1500,
        missing=(), mismatched=(), error=None, account_home=None,
    )
    return skill_preflight.Report(**(base | fields))  # type: ignore[arg-type]


def test_a_passing_entry_has_no_paths() -> None:
    entry = _report(account_home="/h/.factory-accounts/a").entry()

    assert entry == {
        "device": "pc", "root": "~/.claude/skills", "checkout": "/f", "commit": "c",
        "ok": True, "checked_count": 1500, "account_home": "/h/.factory-accounts/a",
    }


def test_a_wiped_install_records_the_first_paths_and_the_count() -> None:
    missing = tuple(f"/f/skills/{n:04}.md" for n in range(1500))

    entry = _report(missing=missing, error=f"preflight-missing: {missing[0]}").entry()

    assert entry["ok"] is False
    assert entry["missing"] == list(missing[:20])
    assert entry["missing_count"] == 1500
    assert "mismatched" not in entry and "mismatched_count" not in entry


def test_a_short_failure_list_carries_no_count() -> None:
    entry = _report(mismatched=("/f/a",), error="preflight-hash: /f/a").entry()

    assert entry["mismatched"] == ["/f/a"]
    assert "mismatched_count" not in entry and "missing" not in entry


def test_remote_preflight_is_one_ssh_round_trip_before_the_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    deploy(device.checkout)

    device.run_one()

    # The waiter's own ssh: exactly the preflight, before it spawns
    # `orch job run` (which does the detached launch, #128/#129).
    assert device.ssh_calls_at_spawn == [1]
    [call] = device.ssh.calls()
    assert call["alias"] == "fakepc-claude-bot" and call["user"] == "claude-bot"
    assert "orch-skills" in call["script"]


@pytest.mark.parametrize(
    "defect, rel",
    [("missing", "skills/pstack/docs/harness/claude-code.md"),
     ("hash", "skills/pstack/docs/harness/claude-code.md"),
     ("missing", "skills/factory/harness/codex.md"),
     ("hash", "skills/pstack/agents/poteto-agent.md"),
     ("missing", "skills/cursor-team-kit/deslop/SKILL.md"),
     ("hash", "skills/cursor-team-kit/LICENSE")],
)
def test_a_remote_checkout_missing_or_changing_a_router_dependency_fails_in_one_ssh_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, defect: str, rel: str
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    deploy(device.checkout, **({"skip": rel} if defect == "missing" else {"change": rel}))

    job_id, started = device.run_one()

    assert started is None
    assert device.spawn.calls == []
    assert state(device.db, job_id) == "failed"
    error = f"preflight-{defect}: {device.checkout}/{rel}"
    assert any(error in line for line in device.log)
    assert detail_of(device.db, job_id)["skill_preflight"]["error"] == error
    assert len(device.ssh.calls()) == 1


def test_a_remote_without_a_factory_root_fails_without_ssh(tmp_path: Path, lock_root: Path) -> None:
    pc = MachinesDevice(name="pc", slot_max=1, harnesses={"claude": "claude-bot"},
                        workdir_root="/w/{bot}", ssh_alias="fakepc-{bot}")
    placement = Placement(job_id="j", device="pc", harness="claude", os_user="claude-bot", placed_at=0.0)

    class NoSsh:
        def call(self, *args, **kwargs):
            raise AssertionError("no ssh without a factory_root")

    with pytest.raises(skill_preflight.PreflightError, match="^preflight: pc has no factory_root for claude$"):
        skill_preflight.check(bot="claude-bot", placement=placement, device=pc, transport=NoSsh(),
                              home=tmp_path, checkout=skill_preflight.checkout_root(pc, "claude", lock_root),
                              root=lock_root)


def attempt_of(db: Path, job_id: str) -> int:
    with sqlite3.connect(db) as connection:
        return int(connection.execute("SELECT attempt FROM jobs WHERE id = ?", (job_id,)).fetchone()[0])


def with_job_events(db: Path) -> None:
    with sqlite3.connect(db) as connection:
        _ensure_job_events(connection)


def events_of(db: Path, job_id: str) -> list[tuple[str, str]]:
    with sqlite3.connect(db) as connection:
        return connection.execute(
            "SELECT event, detail FROM job_events WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()


def test_an_unreachable_remote_requeues_the_job_with_no_attempt_charged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    deploy(device.checkout)
    with_job_events(device.db)
    device.ssh.offline("fakepc-claude-bot").touch()

    job_id, started = device.run_one()

    assert started is None
    assert device.spawn.calls == []
    assert state(device.db, job_id) == "queued", "an unreachable device never fails the job"
    assert attempt_of(device.db, job_id) == 1
    assert slot_count(device.db) == 0
    assert detail_of(device.db, job_id)["skill_preflight"]["error"].startswith(
        "preflight-unreachable: pc"
    )
    [(event, detail)] = events_of(device.db, job_id)
    assert event == "requeued-unreachable"
    assert detail.endswith("; requeued, no round or attempt charged")
    with sqlite3.connect(device.db) as connection:
        assert free_requeues(connection, job_id) == 0, "no free requeue is spent"


def test_repeated_unreachable_starts_never_fail_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    deploy(device.checkout)
    with_job_events(device.db)
    now = [1_800_000_000.0]
    device.queue.clock = lambda: now[0]
    device.ssh.offline("fakepc-claude-bot").touch()
    job_id, _ = device.run_one()

    for _ in range(MAX_FREE_REQUEUES + 2):
        assert device.waiter.step() is None
        assert slot_count(device.db) == 0, "the only device is backed off: nothing is placed"
        now[0] += UNREACHABLE_BACKOFF_SECONDS
        assert device.waiter.step() is None

    assert state(device.db, job_id) == "queued"
    assert attempt_of(device.db, job_id) == 1
    assert [event for event, _ in events_of(device.db, job_id)] == (
        ["requeued-unreachable"] * (MAX_FREE_REQUEUES + 3)
    )


def test_an_unreachable_device_gets_no_placement_until_its_backoff_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    real = skill_preflight.preflight
    monkeypatch.setattr(
        skill_preflight, "preflight",
        lambda *args, device, **kwargs: None if device is None or device.local
        else real(*args, device=device, **kwargs),
    )
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    deploy(device.checkout)
    now = [1_800_000_000.0]
    device.queue.clock = lambda: now[0]
    pool = device.waiter.pool
    pool.config = replace(pool.config, devices=tuple(
        replace(d, enabled=True) for d in pool.config.devices
    ))
    device.ssh.offline("fakepc-claude-bot").touch()

    job_id, started = device.run_one()
    assert started is None
    assert state(device.db, job_id) == "queued"

    assert device.waiter.step() == job_id, "the same row is claimed again at once"
    assert placed_on(device.db, job_id) == "box", "the backed-off pc is skipped for the free box"
    assert attempt_of(device.db, job_id) == 1

    device.ssh.offline("fakepc-claude-bot").unlink()
    now[0] += UNREACHABLE_BACKOFF_SECONDS - 1
    with sqlite3.connect(device.db) as connection:
        assert pool_blocked(connection, now[0], None, None).blocks("pc", "codex"), "the whole device backs off"
    later = enqueue(device.queue, "b")
    assert device.waiter.step() == later
    assert placed_on(device.db, later) == "box", "still inside the backoff"

    now[0] += 1
    third = enqueue(device.queue, "c")
    assert device.waiter.step() == third
    assert placed_on(device.db, third) == "pc", "the backoff has ended"


@pytest.mark.parametrize("timeout_minutes", [1, 5])
def test_an_unreachable_start_waits_out_its_backoff_with_the_dispatcher_reconciling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, timeout_minutes: int
) -> None:
    from lib.dispatcher import Dispatcher
    from tests.test_dispatcher import TRUSTED_LOGINS, FakeGrokDelivery, FakeReviewActions

    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    deploy(device.checkout)
    now = [1_800_000_000.0]
    device.queue.clock = lambda: now[0]
    pool = device.waiter.pool

    class Devices:
        config = pool.config

        def reconcile(self, now, lost_after, on_lost):
            return None

    dispatcher = Dispatcher(
        device.db, device.queue, trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(), grok_delivery=FakeGrokDelivery(), devices=Devices(),
    )
    device.ssh.offline("fakepc-claude-bot").touch()
    job_id = enqueue(device.queue, "a", timeout_seconds=timeout_minutes * 60)
    assert device.waiter.step() is None
    assert state(device.db, job_id) == "queued"

    started = now[0]
    expiry = UNREACHABLE_BACKOFF_SECONDS
    for offset in [*range(60, expiry + 1, 60), expiry + 1, expiry + timeout_minutes * 60 - 1]:
        now[0] = started + offset
        dispatcher.reconcile_jobs()
        assert [job.id for job in device.queue.outstanding()] == [job_id], f"at +{offset}s"
        assert state(device.db, job_id) == "queued"

    device.ssh.offline("fakepc-claude-bot").unlink()
    assert device.waiter.step() == job_id
    assert attempt_of(device.db, job_id) == 1
    with sqlite3.connect(device.db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM ticket_state WHERE stuck = 1").fetchone()[0] == 0


def test_reconciling_during_an_unreachable_preflight_never_charges_an_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    from lib.dispatcher import Dispatcher
    from tests.test_dispatcher import TRUSTED_LOGINS, FakeGrokDelivery, FakeReviewActions

    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    deploy(device.checkout)
    now = [1_800_000_000.0]
    device.queue.clock = lambda: now[0]
    pool = device.waiter.pool

    class Devices:
        config = pool.config

        def reconcile(self, now, lost_after, on_lost):
            return None

    dispatcher = Dispatcher(
        device.db, device.queue, trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(), grok_delivery=FakeGrokDelivery(), devices=Devices(),
    )
    device.ssh.offline("fakepc-claude-bot").touch()
    original_call = SshTransport.call
    in_flight: list[str] = []

    def slow_unreachable(transport, *args, **kwargs):
        now[0] += 61
        dispatcher.reconcile_jobs()
        in_flight.append(state(device.db, job_id))
        return original_call(transport, *args, **kwargs)

    monkeypatch.setattr(SshTransport, "call", slow_unreachable)
    job_id = enqueue(device.queue, "a", timeout_seconds=60)

    for _ in range(2):
        assert device.waiter.step() is None
        now[0] += UNREACHABLE_BACKOFF_SECONDS

    assert in_flight == ["running", "running"], "the sweep never fails a claim still in preflight"
    assert state(device.db, job_id) == "queued"
    assert attempt_of(device.db, job_id) == 1
    assert device.spawn.calls == []
    with sqlite3.connect(device.db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM ticket_state WHERE stuck = 1").fetchone()[0] == 0


def placed_on(db: Path, job_id: str) -> str:
    with sqlite3.connect(db) as connection:
        return str(connection.execute(
            "SELECT device FROM device_slots WHERE job_id = ?", (job_id,)
        ).fetchone()[0])


def test_the_box_is_checked_in_place_without_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=False)
    install(device.home, skip="tdd/SKILL.md")
    deploy(lock_root)

    job_id, started = device.run_one()

    assert started is None
    assert device.ssh.calls() == []
    assert detail_of(device.db, job_id)["skill_preflight"]["error"].startswith(
        "preflight-missing: ~/.claude/skills/tdd/SKILL.md (install-skills: "
    )


def test_a_complete_box_starts_and_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=False)
    install(device.home)
    deploy(lock_root)

    job_id, started = device.run_one()

    assert started == job_id
    assert device.ssh.calls() == []
    entry = detail_of(device.db, job_id)["skill_preflight"]
    assert entry["device"] == "box"
    assert entry["checkout"] == str(lock_root.resolve())
    assert entry["ok"] is True
    assert entry["checked_count"] == len(INSTALLED) + len(checkout_files(lock_root.resolve()))
    assert "files" not in entry


def test_the_box_checks_its_checkout_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=False)
    install(device.home)
    deploy(lock_root, skip="skills/pstack/docs/harness/claude-code.md")

    job_id, started = device.run_one()

    assert started is None
    assert device.ssh.calls() == []
    assert detail_of(device.db, job_id)["skill_preflight"]["error"] == (
        f"preflight-missing: {lock_root.resolve()}/skills/pstack/docs/harness/claude-code.md"
    )


def test_a_symlinked_skill_dir_counts(tmp_path: Path, lock_root: Path) -> None:
    source = tmp_path / "source"
    install(source)
    skills = tmp_path / "home" / ".claude" / "skills"
    skills.mkdir(parents=True)
    for name in ("poteto-mode", "tdd", "factory-builder", "deslop"):
        (skills / name).symlink_to(source / ".claude" / "skills" / name)
    deploy(lock_root)
    expected = skill_preflight.wanted(".claude/skills", str(lock_root), skill_preflight.pinned_files(lock_root))
    found = skill_preflight.local_hashes(tmp_path / "home", sorted(expected))
    assert skill_preflight.compare(expected, found) is None


def test_the_box_checkout_is_its_factory_root_when_its_device_names_one(lock_root: Path) -> None:
    config, findings = load_machines_yml(LOCAL_BOX_MACHINES)
    assert config is not None, findings
    box = next(device for device in config.devices if device.local)
    named = box.factory_root_for("claude")
    assert named not in (None, str(lock_root.resolve()))

    assert skill_preflight.checkout_root(box, "claude", lock_root) == named
    assert skill_preflight.checkout_root(None, "claude", lock_root) == str(lock_root.resolve())


@pytest.mark.parametrize(
    "defect, rel",
    [("missing", "skills/pstack/docs/harness/claude-code.md"),
     ("hash", "skills/pstack/docs/harness/claude-code.md"),
     ("missing", "skills/factory/factory-builder/SKILL.md"),
     ("hash", "skills/cursor-team-kit/LICENSE")],
)
def test_the_box_checks_the_factory_root_it_names_in_the_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, defect: str, rel: str
) -> None:
    configured = tmp_path / "configured-factory"
    device = Device(tmp_path, monkeypatch, remote=False, box_root=configured)
    install(device.home)
    deploy(lock_root)
    deploy(configured, **({"skip": rel} if defect == "missing" else {"change": rel}))

    job_id, started = device.run_one()

    assert started is None
    assert device.spawn.calls == []
    assert state(device.db, job_id) == "failed"
    error = f"preflight-{defect}: {configured}/{rel}"
    assert any(error in line for line in device.log)
    entry = detail_of(device.db, job_id)["skill_preflight"]
    assert entry["checkout"] == str(configured)
    assert entry["error"] == error


@pytest.mark.parametrize("where", ["box", "box-configured", "pc"])
def test_the_checkout_preflight_checks_is_the_one_the_brief_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, where: str
) -> None:
    configured = tmp_path / "configured-factory"
    device = Device(tmp_path, monkeypatch, remote=where == "pc",
                    box_root=configured if where == "box-configured" else None)
    install(device.home)
    for checkout in (lock_root, configured, device.checkout):
        deploy(checkout)

    job_id, started = device.run_one()

    assert started == job_id
    checkout = detail_of(device.db, job_id)["skill_preflight"]["checkout"]
    assert checkout == {"box": str(lock_root.resolve()), "box-configured": str(configured),
                        "pc": str(device.checkout)}[where]
    assert f"{checkout}/skills/factory/factory-builder/SKILL.md" in device.brief()


def commit_checkout(checkout: Path) -> str:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "deploy")
    return git("rev-parse", "HEAD")


def box_head(root: Path, sha: str) -> None:
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "HEAD").write_text(sha + "\n", encoding="utf-8")


def sync_rows(db: Path) -> list[tuple[str, str, str, str]]:
    with sqlite3.connect(db) as connection:
        return [(r.device, r.bot, r.state, r.detail) for r in device_sync.read(connection)]


def slot_count(db: Path) -> int:
    with sqlite3.connect(db) as connection:
        return int(connection.execute("SELECT COUNT(*) FROM device_slots").fetchone()[0])


def test_a_remote_checkout_behind_the_box_fails_for_t6_and_marks_it_lagging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    deploy(device.checkout)
    old = commit_checkout(device.checkout)
    box_head(lock_root, "c" * 40)

    job_id, started = device.run_one()

    assert started is None
    assert device.spawn.calls == []
    assert state(device.db, job_id) == "failed"
    assert slot_count(device.db) == 0
    error = f"preflight-lagging: pc claude-bot {device.checkout} at {old[:12]}, box at {'c' * 12}"
    assert detail_of(device.db, job_id)["skill_preflight"]["error"] == error
    assert sync_rows(device.db) == [("pc", "claude-bot", "lagging", error)]
    assert any("failed for T6 to requeue after a backoff" in line for line in device.log)
    assert len(device.ssh.calls()) == 1


def test_a_missing_remote_checkout_is_refused_by_name_before_any_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    box_head(lock_root, "c" * 40)

    job_id, started = device.run_one()

    assert started is None
    assert state(device.db, job_id) == "failed"
    assert detail_of(device.db, job_id)["skill_preflight"] == {
        "device": "pc", "ok": False, "error": f"preflight-no-checkout: pc claude-bot {device.checkout}",
    }
    assert [row[2] for row in sync_rows(device.db)] == ["lagging"]


def test_a_remote_checkout_on_the_box_commit_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=True)
    install(device.home)
    deploy(device.checkout)
    box_head(lock_root, commit_checkout(device.checkout))

    job_id, started = device.run_one()

    assert started == job_id
    assert sync_rows(device.db) == []
    assert len(device.ssh.calls()) == 1


def box_behind_origin_main(root: Path) -> tuple[str, str]:
    """Commit the deployed checkout, merge one more commit to origin/main and
    leave HEAD on the first: (head, origin/main)."""
    head = commit_checkout(root)
    (root / "later").write_text("merged\n", encoding="utf-8")
    subprocess.run([*git_in(root), "add", "later"], check=True)
    subprocess.run([*git_in(root), "commit", "-qm", "merged"], check=True)
    later = subprocess.run([*git_in(root), "rev-parse", "HEAD"], check=True, capture_output=True,
                           text=True).stdout.strip()
    subprocess.run([*git_in(root), "update-ref", "refs/remotes/origin/main", later], check=True)
    subprocess.run([*git_in(root), "reset", "-q", "--hard", head], check=True)
    return head, later


def git_in(root: Path) -> list[str]:
    return ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t"]


def test_a_box_checkout_behind_its_origin_main_fails_for_t6_and_marks_the_box_lagging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path
) -> None:
    device = Device(tmp_path, monkeypatch, remote=False)
    install(device.home)
    deploy(lock_root)
    head, later = box_behind_origin_main(lock_root)

    job_id, started = device.run_one()

    assert started is None
    assert device.spawn.calls == []
    assert state(device.db, job_id) == "failed"
    error = (f"preflight-lagging: box claude-bot {lock_root.resolve()} at {head[:12]}, "
             f"origin/main at {later[:12]}")
    assert detail_of(device.db, job_id)["skill_preflight"]["error"] == error
    assert sync_rows(device.db) == [("box", "claude-bot", "lagging", error)]
    assert any("failed for T6 to requeue after a backoff" in line for line in device.log)


def configured_behind_box(lock_root: Path, configured: Path) -> tuple[str, str]:
    deploy(lock_root)
    old = commit_checkout(lock_root)
    subprocess.run([*git_in(lock_root), "update-ref", "refs/remotes/origin/main", old], check=True)
    subprocess.run(["git", "clone", "-q", str(lock_root), str(configured)], check=True)
    (lock_root / "new-code.py").write_text("version = 2\n", encoding="utf-8")
    subprocess.run([*git_in(lock_root), "add", "new-code.py"], check=True)
    subprocess.run([*git_in(lock_root), "commit", "-qm", "new factory code"], check=True)
    new = subprocess.run([*git_in(lock_root), "rev-parse", "HEAD"], check=True,
                         capture_output=True, text=True).stdout.strip()
    subprocess.run([*git_in(lock_root), "update-ref", "refs/remotes/origin/main", new], check=True)
    return old, new


def test_a_configured_box_checkout_behind_the_box_head_is_refused_as_lagging(
    tmp_path: Path, lock_root: Path
) -> None:
    configured = tmp_path / "configured"
    old, new = configured_behind_box(lock_root, configured)
    home = tmp_path / "home"
    install(home)

    with pytest.raises(skill_preflight.CheckoutLagging) as refused:
        skill_preflight.check(bot="claude-bot", placement=None, device=None, transport=None,
                              home=home, checkout=str(configured), root=lock_root)

    assert str(refused.value) == (
        f"preflight-lagging: box claude-bot {configured} at {old[:12]}, box at {new[:12]}")


@pytest.mark.parametrize("current", [False, True], ids=["behind", "fast-forwarded"])
def test_a_waiter_starts_on_a_configured_box_checkout_only_at_the_box_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, current: bool
) -> None:
    configured = tmp_path / "configured"
    old, new = configured_behind_box(lock_root, configured)
    if current:
        subprocess.run([*git_in(configured), "pull", "-q", "--ff-only"], check=True)
    device = Device(tmp_path, monkeypatch, remote=False, box_root=configured)
    install(device.home)

    job_id, started = device.run_one()

    if current:
        assert started == job_id
        assert len(device.spawn.calls) == 1
        assert sync_rows(device.db) == []
        return
    assert len(device.spawn.calls) == 0
    assert started is None
    assert state(device.db, job_id) == "failed"
    error = f"preflight-lagging: box claude-bot {configured} at {old[:12]}, box at {new[:12]}"
    assert detail_of(device.db, job_id)["skill_preflight"]["error"] == error
    assert sync_rows(device.db) == [("box", "claude-bot", "lagging", error)]
    assert any("failed for T6 to requeue after a backoff" in line for line in device.log)


@pytest.mark.parametrize("held_at", ["origin/main", "an older origin/main"])
@pytest.mark.parametrize("remote", [False, True], ids=["box", "pc"])
def test_a_box_held_at_its_commit_still_starts_jobs_until_origin_main_moves_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, remote: bool, held_at: str
) -> None:
    device = Device(tmp_path, monkeypatch, remote=remote)
    install(device.home)
    deploy(lock_root)
    head, later = box_behind_origin_main(lock_root)
    if remote:
        subprocess.run(["git", "clone", "-q", str(lock_root), str(device.checkout)], check=True)
    with sqlite3.connect(device.db) as connection:
        device_sync.upsert(connection, device="box", bot="", harness="", checkout=str(lock_root),
                           target=later if held_at == "origin/main" else "f" * 40, sha=head,
                           state=device_sync.HELD, detail="local edits conflict with upstream: "
                           "orch.yml", now=time.time())

    job_id, started = device.run_one()

    if held_at == "origin/main":
        assert started == job_id
        assert len(device.spawn.calls) == 1
        return
    assert started is None
    assert state(device.db, job_id) == "failed"
    assert detail_of(device.db, job_id)["skill_preflight"]["error"] == (
        f"preflight-lagging: box claude-bot {lock_root.resolve()} at {head[:12]}, "
        f"origin/main at {later[:12]}")


@pytest.mark.parametrize("account_newer", [False, True], ids=["cached-older", "fetched-newer"])
def test_a_held_box_starts_jobs_on_a_configured_checkout_at_its_head_whatever_its_origin_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, account_newer: bool
) -> None:
    deploy(lock_root)
    head, intermediate = box_behind_origin_main(lock_root)
    configured = tmp_path / "account-factory"
    subprocess.run(["git", "clone", "-q", str(lock_root), str(configured)], check=True)
    subprocess.run([*git_in(configured), "fetch", "-q", "origin",
                    "refs/remotes/origin/main:refs/remotes/origin/main"], check=True)
    subprocess.run([*git_in(lock_root), "checkout", "-q", intermediate], check=True)
    (lock_root / "latest").write_text("latest\n", encoding="utf-8")
    subprocess.run([*git_in(lock_root), "add", "latest"], check=True)
    subprocess.run([*git_in(lock_root), "commit", "-qm", "latest"], check=True)
    latest = subprocess.run([*git_in(lock_root), "rev-parse", "HEAD"], check=True,
                            capture_output=True, text=True).stdout.strip()
    subprocess.run([*git_in(lock_root), "update-ref", "refs/remotes/origin/main", latest], check=True)
    subprocess.run([*git_in(lock_root), "checkout", "-q", "main"], check=True)
    if account_newer:
        subprocess.run([*git_in(configured), "fetch", "-q", "origin",
                        "refs/remotes/origin/main:refs/remotes/origin/main"], check=True)
        subprocess.run([*git_in(lock_root), "update-ref", "refs/remotes/origin/main", intermediate],
                       check=True)
    box_upstream = intermediate if account_newer else latest
    account_upstream = latest if account_newer else intermediate
    assert skill_preflight.checkout_sha(configured) == head
    assert skill_preflight.checkout_sha(configured, "refs/remotes/origin/main") == account_upstream
    device = Device(tmp_path, monkeypatch, remote=False, box_root=configured)
    install(device.home)
    with sqlite3.connect(device.db) as connection:
        device_sync.upsert(connection, device="box", bot="", harness="", checkout=str(lock_root),
                           target=box_upstream, sha=head, state=device_sync.HELD,
                           detail="local edits conflict with upstream: orch.yml", now=time.time())

    job_id, started = device.run_one()

    assert started == job_id
    assert len(device.spawn.calls) == 1


def test_a_held_row_excuses_only_the_checkout_it_names(tmp_path: Path, lock_root: Path) -> None:
    deploy(lock_root)
    head, later = box_behind_origin_main(lock_root)
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(lock_root), str(other)], check=True)
    subprocess.run([*git_in(other), "reset", "-q", "--hard", head], check=True)
    subprocess.run([*git_in(other), "update-ref", "refs/remotes/origin/main", later], check=True)
    with sqlite3.connect(tmp_path / "held.db") as connection:
        device_sync.upsert(connection, device="box", bot="", harness="", checkout=str(lock_root),
                           target=later, sha=head, state=device_sync.HELD,
                           detail="local edits conflict with upstream: orch.yml", now=time.time())
        held = device_sync.held(connection, "box")

    assert skill_preflight.box_behind_origin("box", "claude-bot", str(lock_root), held) is None
    assert skill_preflight.box_behind_origin("box", "claude-bot", str(other), held) == (
        f"preflight-lagging: box claude-bot {other} at {head[:12]}, origin/main at {later[:12]}")


ACCOUNT = "claude-max-2"


def on_account(device: Device, name: str, monkeypatch: pytest.MonkeyPatch,
               *, account: str | None = ACCOUNT) -> Path:
    machines = device.waiter.machines
    text = machines.read_text(encoding="utf-8")
    text = text.replace(f"  - name: {name}\n", f"  - name: {name}\n    home: {device.home}\n", 1)
    text = f"accounts:\n  - {{id: {ACCOUNT}, harness: claude, signed_in_on: [{name}]}}\n" + text
    machines.write_text(text, encoding="utf-8")
    config, findings = load_machines_yml(machines)
    assert config is not None, findings
    device.waiter.pool.config = config
    start = device.waiter._start

    def placed_on_account(job, placement, proof):
        if placement is not None and account is not None:
            placement = replace(placement, account=account)
        return start(job, placement, proof)

    monkeypatch.setattr(device.waiter, "_start", placed_on_account)
    return device.home / ".factory-accounts" / ACCOUNT


@pytest.mark.parametrize("remote", [False, True], ids=["box", "pc"])
def test_an_account_folder_missing_a_pinned_skill_fails_with_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, remote: bool
) -> None:
    device = Device(tmp_path, monkeypatch, remote=remote)
    folder = on_account(device, "pc" if remote else "box", monkeypatch)
    install(device.home)
    deploy(device.checkout if remote else lock_root)

    job_id, started = device.run_one()

    first = sorted(INSTALLED)[0]
    error = f"preflight-missing: {folder}/skills/{first}"
    assert started is None
    assert device.spawn.calls == []
    assert state(device.db, job_id) == "failed"
    assert any(error in line for line in device.log)
    entry = detail_of(device.db, job_id)["skill_preflight"]
    assert entry["error"] == error
    assert entry["account_home"] == str(folder)
    assert len(device.ssh.calls()) == (1 if remote else 0)


@pytest.mark.parametrize("remote", [False, True], ids=["box", "pc"])
def test_an_account_folder_passes_after_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, remote: bool
) -> None:
    device = Device(tmp_path, monkeypatch, remote=remote)
    folder = on_account(device, "pc" if remote else "box", monkeypatch)
    install(device.home)
    deploy(device.checkout if remote else lock_root)
    changes = account_home.prepare(
        device.waiter.pool.config, "pc" if remote else "box", "claude-bot", device.home, ACCOUNT
    )
    assert any(change.path == str(folder / "skills") for change in changes)

    job_id, started = device.run_one()

    assert started == job_id
    entry = detail_of(device.db, job_id)["skill_preflight"]
    assert "error" not in entry
    assert entry["account_home"] == str(folder)
    assert entry["checked_count"] == 2 * len(INSTALLED) + len(checkout_files(device.checkout))


@pytest.mark.parametrize("remote", [False, True], ids=["box", "pc"])
def test_a_default_account_job_checks_exactly_todays_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_root: Path, remote: bool
) -> None:
    device = Device(tmp_path, monkeypatch, remote=remote)
    on_account(device, "pc" if remote else "box", monkeypatch, account=None)
    install(device.home)
    checkout = device.checkout if remote else lock_root
    deploy(checkout)

    job_id, started = device.run_one()

    assert started == job_id
    entry = detail_of(device.db, job_id)["skill_preflight"]
    assert "account_home" not in entry
    assert entry["checked_count"] == len(INSTALLED) + len(checkout_files(checkout))


def test_a_codex_account_folder_adds_no_path(tmp_path: Path, lock_root: Path) -> None:
    home = tmp_path / "home"
    for rel, text in INSTALLED.items():
        path = home / ".agents" / "skills" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    deploy(lock_root)
    checkout = str(lock_root.resolve())

    report = skill_preflight.check(
        bot="codex-bot", placement=None, device=None, transport=SshTransport(), home=home,
        checkout=checkout, root=lock_root, account_home=f"{home}/.factory-accounts/codex-max-2",
    )

    assert report.error is None
    assert report.checked_count == len(INSTALLED) + len(checkout_files(Path(checkout)))
    assert report.missing == report.mismatched == ()
