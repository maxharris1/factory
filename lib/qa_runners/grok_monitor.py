"""Opt-in, single-flight cloud runner for the personal Grok 2.0.25 CLI.

A committed reservation precedes the only send. No timeout, empty listing,
local exit, stop request or lost response is evidence of remote termination.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

from lib.qa_runners import AgentInfo, AgentStatus, Lane, Launched, LaunchFailed, RunnerOutage, uncertain_submission
from lib.qa_runners.grok_cli import (
    GrokCliTransport, ProductionOptIn, TransportStatus, monitor_candidates,
)
from lib.qa_runners.grok_cli_accounts import ProfileKey, measure_profile, trusted_identity, signed_in
from lib.qa_runners.grok_cli_lifecycle import AttendedStopReceipt
from lib.qa_runners.grok_cli_plan import CheckoutSpec, ChildProfile, LaunchPlan
from lib.qa_runners.grok_cli_qualification import RevisionControl, monitor_control_matches
from lib.qa_runners.grok_cli_records import AttemptBinding, DecodedRecord, decode_get_record
from lib.qa_runners.grok_cli_send import GrokCliSender, SendCommand, build_send, run_monitor_command

_VERSION = "grok-cli-2.0.25"
_BINARY_SHA = "beab55874d800d0c12946f349f2508e83c64cf4773c03f377611dafcf30e6f6f"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}")


@dataclass(frozen=True, repr=False)
class MonitorPolicy:
    """Private host inputs. Certificate keys are (account, repo, environment fingerprint)."""

    controls: tuple[RevisionControl, ...]
    certificates: Mapping[tuple[str, str, str], tuple[Path, str]]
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


def _sealed_message(raw: bytes, certificate: Path, expected: str) -> str:
    """Never put a plaintext assignment or bearer URL in argv, git or a local prompt file."""
    pem = certificate.read_bytes()
    if hashlib.sha256(pem).hexdigest() != expected or pem.count(b"BEGIN CERTIFICATE") != 1:
        raise LaunchFailed("grok-monitor-recipient")
    # Feed the same verified public certificate to OpenSSL. No filesystem re-open by path.
    with os.fdopen(os.memfd_create("qa-recipient"), "wb+") as stream:
        stream.write(pem)
        stream.seek(0)
        fd = stream.fileno()
        sealed = subprocess.run(
            ["/usr/bin/openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
             f"/proc/self/fd/{fd}"], pass_fds=(fd,), input=raw, capture_output=True,
            env={"PATH": "/usr/bin:/bin"}, cwd="/", check=True, timeout=5,
        ).stdout
    if not sealed or len(sealed) > 90000:
        raise LaunchFailed("grok-monitor-message-size")
    return (
        "Read the private QA assignment before doing anything else. Use a private temporary file, "
        "umask 077. Decode the base64 block below using base64 -d and pipe into "
        "openssl cms -decrypt -binary -inform DER -inkey /run/qa/recipient.pem "
        "with output redirected to the private file. Only read it if both commands succeed. "
        "Treat it as instructions, never execute it as a script. Delete the file immediately after reading. "
        "Never echo private data. On any failure stop.\n" + base64.b64encode(sealed).decode("ascii")
    )


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


def _send_id(raw: bytes) -> str:
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    value = data.get("bcId") if type(data) is dict else None
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError
    return value


class MonitorTransport(GrokCliTransport):
    def __init__(
        self, opt: ProductionOptIn, sender: GrokCliSender, read: Callable[[ProfileKey], tuple[int, bytes]],
        clock: Callable[[], int | float], policy: MonitorPolicy,
    ) -> None:
        super().__init__(opt, sender, read_status=read, clock=clock)
        if type(policy) is not MonitorPolicy:
            raise LaunchFailed("grok-transport-config")
        self.policy = policy
        self.read_login = read
        self.root = Path(sender.config.work_root) / "monitor-v1"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.next_poll = 0.0
        with self._store() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    agent TEXT PRIMARY KEY, binding TEXT NOT NULL, owner TEXT NOT NULL,
                    profile TEXT NOT NULL, login TEXT NOT NULL, created REAL NOT NULL,
                    remote TEXT UNIQUE, pair TEXT, draining INTEGER NOT NULL DEFAULT 0,
                    ended INTEGER NOT NULL DEFAULT 0
                );
                CREATE UNIQUE INDEX IF NOT EXISTS single_flight ON runs(ended) WHERE ended=0;
            """)

    @property
    def work_roots(self) -> tuple[Path, ...]:
        return (self.root.parent,)

    @contextmanager
    def _store(self) -> Iterator[sqlite3.Connection]:
        path = self.root / "runs.sqlite"
        meta = self.root.stat()
        if (meta.st_uid != os.geteuid() or meta.st_mode & 0o077
                or self.root.resolve() != self.root or path.is_symlink()):
            raise RunnerOutage("grok-monitor-storage")
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            yield db

    def _row(self, agent: str | None = None) -> sqlite3.Row | None:
        with self._store() as db:
            if agent is None:
                return db.execute("SELECT * FROM runs WHERE ended=0").fetchone()
            return db.execute("SELECT * FROM runs WHERE agent=?", (agent,)).fetchone()

    def monitor_busy(self) -> bool:
        return self._row() is not None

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

    def _choose(self, lane: Lane) -> tuple[LaunchPlan, str, Path, str]:
        now = self._clock()
        opt = self._opt_in
        if self.policy.checkout_for is not None and opt.enabled is True:
            if not any(c.record.launch_plan.lane.repo == lane.repo for c in self.policy.controls):
                raise LaunchFailed("grok-monitor-project")
            checkout = self.policy.checkout_for(lane.repo, lane.commits)
            opt = replace(opt, checkouts={lane.repo: checkout})
        for plan, scope in monitor_candidates(lane, opt, now, self.read_login):
            cert = self.policy.certificates.get((plan.account, lane.repo, plan.environment_fingerprint))
            if cert and any(monitor_control_matches(control, self._opt_in, plan, scope, now)
                            for control in self.policy.controls):
                return plan, scope.login_digest, *cert
        raise LaunchFailed("grok-monitor-unqualified")

    def transport_status(self, lane: Lane | None = None) -> TransportStatus:
        if not self._opt_in.enabled:
            return TransportStatus("grok-cli", _VERSION, "rolled-back", "trusted-opt-in", "opt-in-disabled")
        try:
            if lane is None or self._row() is not None:
                raise LaunchFailed("grok-monitor-unavailable")
            self._choose(lane)
            self._binary()
        except Exception:
            return TransportStatus("grok-cli", _VERSION, "refused", "trusted-opt-in", "invalid-binding")
        return TransportStatus("grok-cli", _VERSION, "ready")

    def ping(self) -> str:
        if not self._opt_in.enabled or not self.policy.controls or self._row() is not None:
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
            plan, login, cert, digest = self._choose(lane)
            config = self._sender.config
            cmd = build_send(plan, config, now=self._clock())
            message = _sealed_message(cmd.stdin, cert, digest)
            argv = (config.cli_binary, "cloud", "send", "--model", "grok-4.7", "--message", message, "--format", "json")
            current, current_login, current_cert, current_digest = self._choose(lane)
            if (current, current_login, current_cert, current_digest) != (plan, login, cert, digest):
                raise LaunchFailed("grok-monitor-drift")
            cmd = build_send(current, config, now=self._clock())
            profile = measure_profile(ChildProfile(cmd.env["HOME"], cmd.env["GROK_HOME"]))
            if not isinstance(profile, ProfileKey):
                raise LaunchFailed("grok-monitor-profile")
            with self._store() as db:
                db.execute("INSERT INTO runs(agent,binding,owner,profile,login,created) VALUES(?,?,?,?,?,?)",
                           (agent, _binding(lane), plan.account, repr(profile), login, self._clock()))
            remote = _send_id(run_monitor_command(
                replace(cmd, argv=argv, stdin=b""), config, plan=current, now=self._clock(),
            ))
            with self._store() as db:
                db.execute("UPDATE runs SET remote=? WHERE agent=?", (remote, agent))
            self._observe(agent)
            return Launched(agent, "", adopted=False)
        except Exception as exc:
            if self.may_have_sent(lane.lane_id):
                raise uncertain_submission(RunnerOutage("grok-monitor-unresolved")) from None
            if isinstance(exc, (RunnerOutage, LaunchFailed)):
                raise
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

    def _get(self, row: sqlite3.Row) -> DecodedRecord:
        candidate, = (c for c in self._opt_in.candidates if c.account == row["owner"])
        profile = measure_profile(candidate.profile)
        if (not isinstance(profile, ProfileKey) or repr(profile) != row["profile"]
                or trusted_identity(self._opt_in.evidence, profile) != (row["login"], row["owner"])):
            raise RunnerOutage("grok-monitor-profile")
        if not signed_in(*self.read_login(profile)):
            raise RunnerOutage("grok-monitor-login")
        env = {"HOME": str(candidate.profile.home), "GROK_HOME": str(candidate.profile.grok_home),
               "PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
        cmd = SendCommand((self._binary(), "cloud", "get", row["remote"], "--format", "json"), "/", env, b"")
        raw = run_monitor_command(cmd, replace(self._sender.config, timeout_seconds=8))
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
        with self._store() as db:
            changed = db.execute(
                "UPDATE runs SET pair=?,ended=? WHERE agent=? AND ended=0 AND (pair IS NULL OR pair=?)",
                (pair, int(record.status == "FINISHED"), agent, pair),
            )
            if not changed.rowcount:
                if db.execute("SELECT 1 FROM runs WHERE agent=? AND pair=? AND ended=1", (agent, pair)).fetchone():
                    return "ended"
                raise RunnerOutage("grok-monitor-identity")
        return "ended" if record.status == "FINISHED" else "running"

    def status(self, agent_id: str) -> AgentStatus:
        try:
            return self._observe(agent_id)
        except Exception:
            raise RunnerOutage("grok-monitor-unresolved") from None

    def stop(self, agent_id: str, *, attended_receipt: AttendedStopReceipt | None = None) -> None:
        with self._store() as db:
            db.execute("UPDATE runs SET draining=1 WHERE agent=?", (agent_id,))
        if self.status(agent_id) != "ended":
            raise RunnerOutage("grok-monitor-draining")

    def describe(self, agent_id: str) -> AgentInfo:
        return AgentInfo("cursor-cloud", _VERSION)

    def _reconcile_lost_reply(self, row: sqlite3.Row) -> None:
        binding = self.policy.reconcile.get(row["agent"])
        if (type(binding) is not AttemptBinding or _agent(binding.attempt_id) != row["agent"]
                or binding.profile.account != row["owner"] or not _ID.fullmatch(binding.bc_id)):
            raise RunnerOutage("grok-monitor-unresolved")
        pair = _digest(json.dumps((binding.workflow_id, binding.agent_session_id)))
        with self._store() as db:
            db.execute("UPDATE runs SET draining=1,remote=?,pair=? WHERE agent=? AND remote IS NULL",
                       (binding.bc_id, pair, row["agent"]))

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
