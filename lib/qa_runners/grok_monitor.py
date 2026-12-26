"""Opt-in, single-flight cloud runner for the personal Grok 2.0.25 CLI.

A committed reservation precedes the only send. No timeout, empty listing,
local exit, stop request or lost response is evidence of remote termination.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import fcntl
import tempfile
from typing import TypedDict

from lib.qa_runners import AgentInfo, AgentStatus, Lane, Launched, LaunchFailed, RunnerOutage, uncertain_submission
from lib.qa_runners.grok_composer import installed, submit
from lib.qa_runners.grok_cli import (
    GrokCliTransport, PersonalCliSource, ProductionOptIn, TransportStatus, TransportRefused, monitor_candidates,
)
from lib.qa_runners.grok_cli_accounts import ProfileKey, measure_profile, trusted_identity, signed_in
from lib.qa_runners.grok_cli_lifecycle import AttendedStopReceipt
from lib.qa_runners.grok_cli_plan import CheckoutSpec, ChildProfile, LaunchPlan
from lib.qa_runners.grok_cli_qualification import RevisionControl, monitor_control_matches
from lib.qa_runners.grok_cli_records import AttemptBinding, DecodedRecord, decode_get_record
from lib.qa_runners.grok_cli_send import GrokCliSender, SendCommand, build_send, read_monitor_run

_VERSION = "grok-cli-2.0.25"
_BINARY_SHA = "beab55874d800d0c12946f349f2508e83c64cf4773c03f377611dafcf30e6f6f"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}")


@dataclass(frozen=True, repr=False)
class MonitorPolicy:
    """Trusted host opt-in. A control never grants access to another project."""

    controls: tuple[RevisionControl, ...]
    # Host verifies the exact terminal contract and reconciles earlier control
    # attempts independently. Absence of a local marker alone is insufficient.
    cleared: Callable[[], bool]
    checkout_for: Callable[[str, tuple[str, ...]], CheckoutSpec] | None = None
    # An operator can attribute a lost reply to an exact hosted attempt.
    # It can only drain a reservation, never reattach evidence or trigger a send.
    reconcile: Mapping[str, AttemptBinding] = field(default_factory=dict)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _agent(lane_id: str) -> str:
    return "monitor-" + _digest(lane_id)


def _binding(lane: Lane) -> str:
    return _digest(json.dumps((lane.repo, lane.base_ref, lane.commits, lane.environment_name,
                               lane.model, lane.model_params)))


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


class _Receipt(TypedDict):
    agent: str
    binding: str
    owner: str
    profile: str
    login: str
    created: float
    remote: str | None
    pair: str | None
    draining: bool
    ended: bool


def _validate(rows: dict[str, _Receipt]) -> None:
    active = 0
    remote_ids = set()
    for name, row in rows.items():
        if (row["agent"] != name or not re.fullmatch(r"monitor-[0-9a-f]{64}", name)
                or type(row["ended"]) is not bool or type(row["draining"]) is not bool
                or not all(type(x) is str and x for x in (row["binding"], row["owner"], row["profile"], row["login"]))):
            raise ValueError
        remote = row["remote"]
        if remote is not None:
            if not re.fullmatch(r"bc-[a-z0-9-]{1,197}", remote) or remote in remote_ids:
                raise ValueError
            remote_ids.add(remote)
        if (set(row) != set(_Receipt.__annotations__) or type(row["created"]) not in (int, float)
                or not math.isfinite(row["created"]) or row["created"] < 0):
            raise ValueError
        if row["pair"] is not None and not re.fullmatch(r"[0-9a-f]{64}", row["pair"]):
            raise ValueError
        if row["ended"] and (not remote or not row["pair"]):
            raise ValueError
        if not row["ended"]:
            active += 1
    if active > 1:
        raise ValueError


class MonitorTransport(GrokCliTransport):
    def __init__(
        self, opt: ProductionOptIn, sender: GrokCliSender, read: Callable[[ProfileKey], tuple[int, bytes]],
        clock: Callable[[], int | float], policy: MonitorPolicy,
    ) -> None:
        super().__init__(opt, sender, read_status=read, clock=clock)
        if type(policy) is not MonitorPolicy or not callable(policy.cleared):
            raise LaunchFailed("grok-transport-config")
        self.policy = policy
        self.read_login = read
        self.root = Path(sender.config.work_root) / "composer-v1"
        self.next_poll = 0.0
        try:
            self.root.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            with self._store():
                pass
        else:
            with self._store(initialize=True):
                pass

    @property
    def work_roots(self) -> tuple[Path, ...]:
        return (self.root.parent,)

    @contextmanager
    def _store(self, *, initialize: bool = False) -> Iterator[dict[str, _Receipt]]:
        """Serialize the reservation, never hold the directory lock across a CLI call."""
        path = self.root / "runs.json"
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            meta = os.fstat(fd)
            if (meta.st_uid != os.geteuid() or meta.st_mode & 0o077 or self.root.resolve() != self.root
                    or path.is_symlink() or (initialize and path.exists())):
                raise RunnerOutage("grok-monitor-storage")
            raw = b"" if initialize else path.read_bytes()
            rows: dict[str, _Receipt] = {} if initialize else json.loads(raw, object_pairs_hook=_object)
            _validate(rows)
            yield rows
            _validate(rows)
            data = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
            if raw != data:
                with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as output:
                    temp = Path(output.name)
                    try:
                        output.write(data)
                        output.flush()
                        os.fsync(output.fileno())
                        os.replace(temp, path)
                        os.fsync(fd)
                    finally:
                        temp.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
            raise RunnerOutage("grok-monitor-storage") from None
        finally:
            os.close(fd)

    def _row(self, agent: str | None = None) -> _Receipt | None:
        with self._store() as rows:
            if agent is None:
                return next((r for r in rows.values() if not r["ended"]), None)
            return rows.get(agent)

    def monitor_busy(self) -> bool:
        try:
            return self._row() is not None
        except (RunnerOutage, OSError):
            return True

    def owns(self, agent_id: str) -> bool:
        return agent_id.startswith("monitor-") and self._row(agent_id) is not None

    def may_have_sent(self, lane_id: str) -> bool:
        try:
            return self._row(_agent(lane_id)) is not None
        except Exception:
            return True

    def _binary(self) -> str:
        binary = self._sender.config.cli_binary
        with open(binary, "rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != _BINARY_SHA:
                raise LaunchFailed("grok-monitor-binary")
        return binary

    def _choose(self, lane: Lane) -> tuple[LaunchPlan, str]:
        now = self._clock()
        opt = self._opt_in
        if not opt.enabled or self.policy.cleared() is not True or not installed():
            raise TransportRefused("trusted-opt-in", "invalid-binding")
        if self.policy.checkout_for is not None and opt.enabled is True:
            if not any(c.record.launch_plan.lane.repo == lane.repo for c in self.policy.controls):
                raise LaunchFailed("grok-monitor-project")
            checkout = self.policy.checkout_for(lane.repo, lane.commits)
            opt = replace(opt, checkouts={lane.repo: checkout})
        for plan, scope in monitor_candidates(lane, opt, now, self.read_login):
            if plan.spend_start_before is not None:
                # Monitor-only sessions have no enforceable lifetime.
                continue
            if any(monitor_control_matches(control, self._opt_in, plan, scope, now)
                   for control in self.policy.controls):
                return plan, scope.login_digest
        raise LaunchFailed("grok-monitor-unqualified")

    def transport_status(self, lane: Lane | None = None) -> TransportStatus:
        if not self._opt_in.enabled:
            return TransportStatus("grok-cli", _VERSION, "rolled-back", "trusted-opt-in", "opt-in-disabled")
        try:
            if self.policy.cleared() is not True:
                return TransportStatus("grok-cli", _VERSION, "refused", "trusted-opt-in", "control-unauthorized")
            if not installed():
                return TransportStatus("grok-cli", _VERSION, "refused", "cli-contract", "contract-incompatible")
            if lane is None:
                return TransportStatus("grok-cli", _VERSION, "refused", "revision-and-environment", "lane-required")
            if self._row() is not None:
                raise LaunchFailed("grok-monitor-unavailable")
            self._choose(lane)
            self._binary()
        except Exception:
            return TransportStatus("grok-cli", _VERSION, "refused", "trusted-opt-in", "invalid-binding")
        return TransportStatus("grok-cli", _VERSION, "ready")

    def ping(self) -> str:
        if (not self._opt_in.enabled or not self.policy.controls or self._row() is not None
                or self.policy.cleared() is not True):
            raise RunnerOutage("grok-monitor-unavailable")
        self._binary()
        return _VERSION

    def launch(self, lane: Lane) -> Launched:
        agent = _agent(lane.lane_id)
        try:
            prior = self.recover(lane)
            if prior is not None:
                return prior
            if self._row() is not None:
                raise RunnerOutage("grok-monitor-busy")
            self._binary()
            plan, login = self._choose(lane)
            config = self._sender.config
            selected, = (c.profile for c in self._opt_in.candidates if c.account == plan.account)
            cmd = build_send(plan, config, now=self._clock(), approved_profile=selected)

            def reserve() -> None:
                # Recheck the subscription and published checkout after CLI startup.
                current, current_login = self._choose(lane)
                if ((current, current_login) != (plan, login) or self._binary() != cmd.argv[0]
                        or build_send(current, config, now=self._clock(), approved_profile=selected) != cmd):
                    raise LaunchFailed("grok-monitor-drift")
                profile = measure_profile(ChildProfile(cmd.env["HOME"], cmd.env["GROK_HOME"]))
                if not isinstance(profile, ProfileKey):
                    raise LaunchFailed("grok-monitor-profile")
                with self._store() as rows:
                    if agent in rows or any(not item["ended"] for item in rows.values()):
                        raise RunnerOutage("grok-monitor-busy")
                    rows[agent] = _Receipt(
                        agent=agent, binding=_binding(lane), owner=plan.account, profile=repr(profile),
                        login=login, created=self._clock(), remote=None, pair=None, draining=False, ended=False,
                    )

            remote = submit(cmd, reserve=reserve, timeout=config.timeout_seconds)
            with self._store() as rows:
                if rows[agent]["remote"] is not None:
                    raise RunnerOutage("grok-monitor-unresolved")
                rows[agent]["remote"] = remote
            self._observe(agent)
            return Launched(agent, "", adopted=False)
        except Exception as exc:
            if self.may_have_sent(lane.lane_id):
                raise uncertain_submission(RunnerOutage("grok-monitor-unresolved")) from None
            if isinstance(exc, (RunnerOutage, TransportRefused)):
                raise
            if isinstance(exc, LaunchFailed):
                raise TransportRefused("cli-contract", "contract-unverified") from None
            raise RunnerOutage("grok-monitor-preflight") from None

    def recover(self, lane: Lane) -> Launched | None:
        agent = _agent(lane.lane_id)
        try:
            row = self._row(agent)
            if row is None:
                return None
            if row["binding"] == _binding(lane) and row["remote"] and not row["draining"]:
                self._observe(agent)
                return Launched(agent, "", adopted=True)
        except Exception:
            pass
        raise uncertain_submission(RunnerOutage("grok-monitor-unresolved"))

    def reconcile(self, lane: Lane) -> Launched:
        found = self.recover(lane)
        if found is None:
            raise RunnerOutage("grok-monitor-no-reservation")
        return found

    def _get(self, row: _Receipt) -> DecodedRecord:
        candidate, = (c for c in self._opt_in.candidates if c.account == row["owner"])
        profile = measure_profile(candidate.profile)
        if (not isinstance(profile, ProfileKey) or repr(profile) != row["profile"]
                or trusted_identity(self._opt_in.evidence, profile) != (row["login"], row["owner"])):
            raise RunnerOutage("grok-monitor-profile")
        if not signed_in(*self.read_login(profile)):
            raise RunnerOutage("grok-monitor-login")
        env = {"HOME": str(candidate.profile.home), "GROK_HOME": str(candidate.profile.grok_home),
               "PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
        remote = row["remote"]
        if not remote:
            raise RunnerOutage("grok-monitor-unresolved")
        cmd = SendCommand((self._binary(), "cloud", "get", remote, "--format", "json"), "/", env, b"")
        raw = read_monitor_run(cmd, replace(self._sender.config, timeout_seconds=8))
        record = decode_get_record(raw.decode("utf-8"), cli_version="2.0.25").record
        if (record is None or record.bc_id != row["remote"] or record.model_name != "grok-4.7"
                or record.is_archived or record.is_killed or profile != measure_profile(candidate.profile)):
            raise RunnerOutage("grok-monitor-mismatch")
        return record

    def _observe(self, agent: str) -> AgentStatus:
        row = self._row(agent)
        if row is None or not row["remote"]:
            raise RunnerOutage("grok-monitor-unresolved")
        if row["ended"]:
            return "ended"
        record = self._get(row)
        pair = _digest(json.dumps((record.workflow_id, record.agent_session_id)))
        with self._store() as rows:
            current = rows[agent]
            if current["remote"] != record.bc_id or current["pair"] not in (None, pair):
                raise RunnerOutage("grok-monitor-identity")
            current["pair"] = pair
            current["ended"] = current["ended"] or record.status == "FINISHED"
            return "ended" if current["ended"] else "running"

    def status(self, agent_id: str) -> AgentStatus:
        try:
            return self._observe(agent_id)
        except Exception:
            raise RunnerOutage("grok-monitor-unresolved") from None

    def stop(self, agent_id: str, *, attended_receipt: AttendedStopReceipt | None = None) -> None:
        with self._store() as rows:
            rows[agent_id]["draining"] = True
        if self.status(agent_id) != "ended":
            raise RunnerOutage("grok-monitor-draining")

    def describe(self, agent_id: str) -> AgentInfo:
        return AgentInfo("cursor-cloud", _VERSION)

    def _reconcile_lost_reply(self, row: _Receipt) -> None:
        binding = self.policy.reconcile.get(row["agent"])
        if (type(binding) is not AttemptBinding or _agent(binding.attempt_id) != row["agent"]
                or binding.profile.account != row["owner"] or not _ID.fullmatch(binding.bc_id)):
            raise RunnerOutage("grok-monitor-unresolved")
        pair = _digest(json.dumps((binding.workflow_id, binding.agent_session_id)))
        if not re.fullmatch(r"bc-[a-z0-9-]+", binding.bc_id):
            raise RunnerOutage("grok-monitor-unresolved")
        with self._store() as rows:
            current = rows[row["agent"]]
            if current["remote"] is None:
                current["draining"] = True
                current["remote"] = binding.bc_id
                current["pair"] = pair

    def poll_monitor(self) -> str | None:
        """Keep following the reservation even when the worker already closed the lane."""
        now = self._clock()
        if now < self.next_poll:
            return None
        self.next_poll = now + 30
        row = self._row()
        if row is None:
            return None
        if not row["remote"]:
            if row["agent"] not in self.policy.reconcile:
                return "submission unresolved, reconcile in hosted history"
            self._reconcile_lost_reply(row)
        if self.status(row["agent"]) == "ended":
            return "remote completion confirmed"
        if row["draining"] or now - row["created"] > 1800:
            return "still running, check hosted stop control"
        return None


def build_source(
    opt: ProductionOptIn, policy: MonitorPolicy, *, binary: Path, work_root: Path,
) -> "PersonalCliSource":
    """Bind a host-owned login pool to the existing worker without enabling dispatch."""
    from lib.qa_runners.grok_cli import profile_status_reader
    from lib.qa_runners.grok_cli_lifecycle import GrokCliLifecycle, GrokCliLifecycleConfig
    from lib.qa_runners.grok_cli_send import GrokCliSendConfig

    if (not binary.is_absolute() or not work_root.is_absolute() or opt.cli_version != "2.0.25"
            or not opt.candidates or not policy.controls):
        raise LaunchFailed("grok-monitor-config")
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != _BINARY_SHA:
            raise LaunchFailed("grok-monitor-binary")
    readers = {}
    for candidate in opt.candidates:
        if candidate.account in readers:
            raise LaunchFailed("grok-monitor-config")
        readers[candidate.account] = GrokCliLifecycle(GrokCliLifecycleConfig(
            str(binary), home=Path(candidate.profile.home),
            extra_env={"GROK_HOME": str(candidate.profile.grok_home)}, cli_version=opt.cli_version,
            work_root=work_root / ("reader-" + _digest(candidate.account)),
        ))
    sender = GrokCliSender(GrokCliSendConfig(str(binary), work_root=work_root, timeout_seconds=90))
    return PersonalCliSource(opt, sender, profile_status_reader(readers), monitor=policy)
