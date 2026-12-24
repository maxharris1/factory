"""Import one private browser control for a trusted monitor launcher. No sends or approvals."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile

from lib.qa_runners.grok_cli import (
    BillingProof, PrivateCollectionProof, ProductionProofBundle, ServedProfileProof, monitor_evidence_issue,
)
from lib.qa_runners.grok_cli_plan import PROVIDER, ChildProfile, LaunchPlan
from lib.qa_runners.grok_cli_qualification import ControlRecord
from lib.qa_runners.grok_cli_records import decode_get_record
from lib.qa_trial_profiles import ExecutionReceipt, environment_fingerprint
from lib.qa_trial_readiness import DEFAULT_MAX_AGE_SECONDS
from scripts import qa_cursor_once as control
from scripts import qa_cursor_subscription as pilot


# Expected database facts in the fixed disposable Factory browser control.
_FACTS = {"title:4": "Show the live run on the ticket page",
          "title:6": "Retry the build on a fresh worker", "qa:5": "passed"}
_FILES = ("submission.json", "record.json", "before.png", "after.png")


def _regrade(files: dict[str, bytes]) -> None:
    browser = pilot.browser
    index = 0
    with tempfile.TemporaryDirectory() as private:
        run = Path(private)
        for case in browser.controls.build(browser.manifest_inputs()).cases:
            journey, size = browser.case_journey(case.journey)
            want = browser.requirement(journey, _FACTS)
            for profile in case.slot_order:
                for grade in browser.PLANNED[case.variant]:
                    index += 1
                    prefix = f"out/evidence/{profile}/{index:03d}/"
                    # Only fixed filenames go to disk. Never extract an archive path.
                    for leaf in _FILES:
                        (run / leaf).write_bytes(files.pop(prefix + leaf))
                    submission = json.loads((run / "submission.json").read_bytes(), object_pairs_hook=pilot._unique)
                    outcome = browser.regrade(submission, run, case.case_id, journey, size, want)
                    if outcome["status"] != "accepted" or outcome["regraded"] != browser.GRADES[grade]:
                        raise ValueError


def _archive(path: Path) -> tuple[str, dict]:
    # Hash and inspect the same bytes.
    limit = 64 * 1024 * 1024
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if not raw or len(raw) > limit:
        raise ValueError
    names: set[str] = set()
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for member in archive:
            name = member.name
            if (name in names or len(names) >= 1024 or not (member.isdir() or member.isfile())
                    or name.startswith("/") or ".." in name.split("/") or member.issparse()):
                raise ValueError
            names.add(name)
            if member.isdir():
                continue
            if not 0 < member.size <= 8 * 1024 * 1024:
                raise ValueError
            file = archive.extractfile(member)
            if file is None:
                raise ValueError
            files[name] = file.read()
    summary = json.loads(files.pop("summary.json"), object_pairs_hook=pilot._unique)
    if not isinstance(summary, dict):
        raise ValueError
    _regrade(files)
    if set(files) != {"out/evaluator/manifest.json", "out/evaluator/observations.json"}:
        raise ValueError
    return hashlib.sha256(raw).hexdigest(), summary


def import_control(
    plan: LaunchPlan, *, qualification_id: str, packet: dict, get_json: str,
    expected_bc_id: str, archive: Path, now: int,
) -> ControlRecord:
    """Bind host-verified sources to the control plan. Authority is separately supplied.

    The caller obtains the original plan, expected ID, same-profile get, private
    archive and itemized receipts independently. None are job or PR inputs.
    """
    try:
        record = decode_get_record(get_json, cli_version="2.0.25").record
        if (not record or record.bc_id != expected_bc_id or record.status != "FINISHED"
                or record.is_archived or record.is_killed or record.model_name != control.MODEL):
            raise ValueError
        env = dict(plan.env)
        tag = control.profile_tag(ChildProfile(env["HOME"], env["GROK_HOME"]))
        attempt = hashlib.sha256(expected_bc_id.encode()).hexdigest()[:16]
        run = packet["run"]
        lane = plan.lane
        if (not tag or packet["account"] != tag or run["run_id"] != attempt
                or run["head"] != plan.head or packet["checkout"]["branch"] != plan.branch
                or plan.environment_fingerprint != environment_fingerprint(PROVIDER, lane.environment_name)
                or run["environment"] != environment_fingerprint("cursor-cloud", lane.environment_name)
                or lane.model != control.MODEL or lane.model_params or lane.repo != control.REPO
                or lane.brief != control.TASK.format(head=plan.head)
                or packet["cli"]["monitor_only"] is not True or "production" in packet
                or "retained" in packet or packet["send"]["reconciled"] is not True):
            raise ValueError
        digest, summary = _archive(archive)
        retained = dict(run_id=attempt, transport="direct-cli", archive_sha256=digest, summary=summary)
        audit = pilot.audit({**packet, "retained": retained}, now)
        if audit.get("phase") != "hosted-completion" or audit["pilot"] != "verified":
            raise ValueError
        billing, serving, browser = packet["billing"], packet["serving"], packet["browser"]
        scope = (plan.account, plan.head, plan.environment_fingerprint)
        # The provider audit checks both receipts against the cursor-cloud
        # fingerprint. Bind that same verified name to the worker's CLI scope.
        receipts = tuple(ExecutionReceipt(
            "provider", attempt, "cursor-cloud", plan.environment_fingerprint, model, None, serving["recorded_at"]
        ) for model in serving["models"])
        bundle = ProductionProofBundle(
            billing=BillingProof(*scope, billing["recorded_at"], billing["final"], billing["category"],
                                 billing["paid_credit_debit"], billing["new_charges"], attempt_id=attempt),
            served_profile=ServedProfileProof(*scope, serving["recorded_at"], attempt, run["started_at"], receipts),
            private_collection=PrivateCollectionProof(
                *scope, browser["recorded_at"], browser["archive_sha256"], digest, True, True, attempt_id=attempt,
            ),
        )
        if monitor_evidence_issue(bundle, plan, now, DEFAULT_MAX_AGE_SECONDS) is not None:
            raise ValueError
        return ControlRecord(qualification_id, plan, bundle)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError,
            OverflowError, tarfile.TarError):
        raise ValueError("grok-control-unverified") from None
