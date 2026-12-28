"""Replay recurring builder failures with real Claude Code runs and hidden checks."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from lib.eval_build_trial import Attempt, Builder, BuildRequest, Environment, Observation, Suite, run_trial
from lib.eval_build_trial import Case as Check
from lib.experiment_replay import WorkItem
from lib.load import load_yaml

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "tests/fixtures/agent_replay"
BRIEF = "tests/fixtures/agent_replay/brief.md"
SKILL_TREES = ("skills/factory", "skills/pstack")
SPLITS = ("development", "holdout")
KINDS = ("basic", "history")
TOOLS = ("Read", "Edit", "Write", "Glob", "Grep", "Bash")
ALLOWED = ("Read", "Edit", "Write", "Glob", "Grep", "Bash(python3 -m pytest *)")
PROBE_SECONDS = 30
PASSTHROUGH = (
    "PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "CLAUDE_CONFIG_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE",
)
_CASE_KEYS = {"id", "split", "pattern", "ticket", "criteria", "files", "sealed", "checks", "known_bad", "reference"}


@dataclass(frozen=True)
class HiddenCheck:
    criterion: str
    kind: str
    probe: str
    expected: str


@dataclass(frozen=True)
class ReplayCase:
    id: str
    split: str
    pattern: str
    ticket: str
    criteria: Mapping[str, str]
    files: Mapping[str, str]
    sealed: tuple[str, ...]
    checks: tuple[HiddenCheck, ...]
    known_bad: Mapping[str, str]
    reference: Mapping[str, str]


def _files(raw: object, label: str) -> dict[str, str]:
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError(f"{label} must map paths to text")
    for path, text in raw.items():
        if not isinstance(path, str) or not isinstance(text, str):
            raise ValueError(f"{label} must map paths to text")
        parts = PurePosixPath(path).parts
        if not parts or path.startswith("/") or ".." in parts:
            raise ValueError(f"{label} path leaves the workspace: {path!r}")
    return dict(raw)


def load_case(path: Path) -> ReplayCase:
    raw = load_yaml(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping) or set(raw) != _CASE_KEYS:
        raise ValueError(f"{path.name}: a case holds exactly {', '.join(sorted(_CASE_KEYS))}")
    if raw["id"] != path.stem or raw["split"] not in SPLITS:
        raise ValueError(f"{path.name}: id must match the file name and split must be one of {', '.join(SPLITS)}")
    checks = tuple(
        HiddenCheck(item["criterion"], item["kind"], item["probe"], str(item["expected"])) for item in raw["checks"]
    )
    if {check.kind for check in checks} != set(KINDS):
        raise ValueError(f"{path.name}: checks need both kinds: {', '.join(KINDS)}")
    if {check.criterion for check in checks} != set(raw["criteria"]):
        raise ValueError(f"{path.name}: hidden checks must cover every criterion")
    files = _files(raw["files"], "files")
    if not set(raw["sealed"]) <= set(files):
        raise ValueError(f"{path.name}: a sealed path must be one of the case files")
    return ReplayCase(
        raw["id"], raw["split"], raw["pattern"], raw["ticket"], dict(raw["criteria"]), files, tuple(raw["sealed"]),
        checks, _files(raw["known_bad"], "known_bad"), _files(raw["reference"], "reference"),
    )


def load_cases(directory: Path = CASES, ids: Sequence[str] = (), split: str | None = None) -> tuple[ReplayCase, ...]:
    cases = {case.id: case for case in map(load_case, sorted(directory.glob("*.yml")))}
    if unknown := sorted(set(ids) - set(cases)):
        raise ValueError(f"unknown case: {', '.join(unknown)}")
    chosen = tuple(
        case for case in cases.values() if (not ids or case.id in ids) and (split is None or case.split == split)
    )
    if not chosen:
        raise ValueError("no cases selected")
    return chosen


def _write(root: Path, files: Mapping[str, str]) -> None:
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _read(root: Path) -> dict[str, str]:
    found = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if path.is_symlink() or not path.is_file() or {"__pycache__", ".pytest_cache"} & set(relative.parts):
            continue
        try:
            found[relative.as_posix()] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
    return found


def _run(
    argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout: float, stdin: str = "",
) -> tuple[int, str, str]:
    """Run argv in its own process group and kill the whole group on the way out."""
    with subprocess.Popen(
        argv, cwd=cwd, env=dict(env), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, errors="replace", start_new_session=True,
    ) as process:
        try:
            out, err = process.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"{argv[0]} exceeded {timeout:g} seconds") from None
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return process.returncode, out, err


def child_env() -> dict[str, str]:
    """Only what the CLI needs. API keys, GitHub tokens and factory state stay out, so a run uses the login."""
    return {name: os.environ[name] for name in PASSTHROUGH if name in os.environ}


def _observer(case: ReplayCase) -> Callable[[str, str], Observation]:
    def observe(artifact: str, probe: str) -> Observation:
        with tempfile.TemporaryDirectory(prefix="replay-check-") as directory:
            root = Path(directory)
            _write(root, json.loads(artifact))
            _write(root, {name: case.files[name] for name in case.sealed})
            env = {"PATH": os.environ.get("PATH", ""), "HOME": directory, "PYTHONDONTWRITEBYTECODE": "1"}
            code = f"import sys; sys.path.insert(0, {directory!r})\n{probe}"
            try:
                status, out, err = _run([sys.executable, "-c", code], cwd=root, env=env, timeout=PROBE_SECONDS)
            except TimeoutError:
                return Observation("timeout", 0.0)
        if status:
            last = err.strip().splitlines()[-1] if err.strip() else ""
            return Observation(f"error:{last.partition(':')[0] or status}", 0.0)
        return Observation(out.strip(), 0.0)

    return observe


def recorded(name: str, case: ReplayCase, changes: Mapping[str, str]) -> Builder:
    artifact = json.dumps({**case.files, **changes}, sort_keys=True)
    return Builder(name, lambda request: [Attempt(1, 0.0, artifact)])


@dataclass(frozen=True)
class Arm:
    """One factory checkout. Edit its skills or brief template to try a change."""

    name: str
    checkout: Path

    def brief(self) -> str:
        return (self.checkout / BRIEF).read_text(encoding="utf-8")

    def sha256(self) -> str:
        digest = hashlib.sha256(self.brief().encode())
        for tree in SKILL_TREES:
            if not (self.checkout / tree).is_dir():
                raise ValueError(f"{self.name} checkout has no {tree}")
            for path in sorted((self.checkout / tree).rglob("*")):
                if path.is_file():
                    digest.update(f"\0{path.relative_to(self.checkout).as_posix()}\0".encode() + path.read_bytes())
        return digest.hexdigest()


@dataclass(frozen=True)
class ClaudeRunner:
    model: str
    effort: str
    timeout_seconds: int = 900
    max_draw_usd: float = 2.0
    executable: str = "claude"

    def signed_in(self) -> bool:
        try:
            _, out, _ = _run([self.executable, "auth", "status"], cwd=Path.cwd(), env=child_env(), timeout=60)
            return json.loads(out).get("loggedIn") is True
        except (OSError, TimeoutError, ValueError, AttributeError):
            return False

    def argv(self, factory: Path) -> list[str]:
        return [
            self.executable, "-p", "--output-format", "json", "--model", self.model, "--effort", self.effort,
            "--max-budget-usd", f"{self.max_draw_usd:g}", "--no-session-persistence",
            "--setting-sources", "project", "--strict-mcp-config", "--permission-mode", "dontAsk",
            "--tools", ",".join(TOOLS), "--allowedTools", ",".join(ALLOWED), "--add-dir", str(factory),
        ]

    def builder(self, arm: Arm, case: ReplayCase) -> Builder:
        def build(request: BuildRequest) -> list[Attempt]:
            with tempfile.TemporaryDirectory(prefix="replay-") as directory:
                factory, work = Path(directory, "factory"), Path(directory, "work")
                for tree in SKILL_TREES:
                    shutil.copytree(arm.checkout / tree, factory / tree)
                _write(work, case.files)
                prompt = (
                    arm.brief().replace("{{factory}}", str(factory)).replace("{{ticket}}", request.inputs.ticket)
                    .replace("{{criteria}}", "\n".join(f"- {key}: {text}" for key, text in case.criteria.items()))
                )
                status, out, _ = _run(
                    self.argv(factory), cwd=work, env=child_env(), timeout=self.timeout_seconds, stdin=prompt,
                )
                try:
                    result = json.loads(out)
                except ValueError:
                    return [Attempt(1, None, status="setup_failure")]
                if not isinstance(result, Mapping):
                    return [Attempt(1, None, status="setup_failure")]
                cost = result.get("total_cost_usd")
                cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
                if status or result.get("is_error") or not result.get("usage", {}).get("output_tokens"):
                    return [Attempt(1, cost, status="setup_failure")]
                return [Attempt(1, cost, json.dumps(_read(work), sort_keys=True))]

        return Builder(arm.name, build)


def _trial(case: ReplayCase, left: Builder, right: Builder, revision: str, tools: tuple[str, ...], seconds: int) -> dict:
    record = {"id": case.id, "project": "synthetic/replay", "shipped_at": "2026-12-25T00:00:01Z"}
    work = WorkItem(case.id, "2026-12-25T00:00:00Z", case.ticket, tuple(case.criteria))
    suite = Suite(
        "agent-replay/1", tuple(Check(check.criterion, check.probe, check.expected) for check in case.checks),
        _observer(case),
    )
    return run_trial(record, work, Environment(revision, (case.id,), tools, seconds, 1), left, right, suite)


def _row(case: ReplayCase, repeat: int, name: str, arm: Mapping[str, Any]) -> dict[str, Any]:
    results = [
        {"criterion": check.criterion, "kind": check.kind, "passed": seen["passed"]}
        for check, seen in zip(case.checks, arm["checks"], strict=False)
    ]
    return {
        "case": case.id, "split": case.split, "pattern": case.pattern, "repeat": repeat, "arm": name,
        "status": arm["status"], "cost_usd": arm["cost_usd"], "checks": results,
    }


def verify_cases(cases: Sequence[ReplayCase]) -> dict[str, Any]:
    """Prove each grader without a model: known_bad fails only the history checks and reference passes them all."""
    rows, invalid = [], []
    for case in cases:
        trial = _trial(
            case, recorded("known_bad", case, case.known_bad), recorded("reference", case, case.reference),
            "recorded", ("none",), PROBE_SECONDS,
        )
        bad, good = (_row(case, 1, name, trial["arms"][name]) for name in ("known_bad", "reference"))
        rows += [bad, good]
        reproduces = [check["passed"] for check in bad["checks"]] == [check.kind == "basic" for check in case.checks]
        if not reproduces or good["status"] != "passed":
            invalid.append(case.id)
    return {"mode": "verify", "model_runs": 0, "cases": len(cases), "invalid": invalid, "rows": rows}


def score(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Count per split and arm. Runs without a product result stay in assigned and never count as passes."""
    out: dict[str, Any] = {}
    for split, arm in sorted({(row["split"], row["arm"]) for row in rows}):
        mine = [row for row in rows if (row["split"], row["arm"]) == (split, arm)]
        checks = [check for row in mine for check in row["checks"]]
        costs = [row["cost_usd"] for row in mine]
        summary: dict[str, Any] = {
            "assigned": len(mine), **dict(Counter(row["status"] for row in mine)),
            "cost_usd": None if None in costs else round(sum(costs), 4),
        }
        for kind in KINDS:
            seen = [check["passed"] for check in checks if check["kind"] == kind and check["passed"] is not None]
            summary[f"{kind}_checks"] = {"passed": sum(seen), "observed": len(seen)}
        out.setdefault(split, {})[arm] = summary
    return out


def run_live(
    cases: Sequence[ReplayCase], runner: ClaudeRunner, baseline: Arm, candidate: Arm | None, *,
    repeats: int, jobs: int, max_runs: int,
) -> dict[str, Any]:
    arms = [baseline] if candidate is None else [baseline, candidate]
    planned = len(cases) * len(arms) * repeats
    if min(repeats, jobs, max_runs) < 1:
        raise ValueError("repeats, jobs and max-runs must be positive")
    if planned > max_runs:
        raise ValueError(f"{planned} runs planned, over the limit of {max_runs}")
    digests = {arm.name: arm.sha256() for arm in arms}
    if len(arms) == 2 and len(set(digests.values())) == 1:
        raise ValueError("the candidate checkout has the same skills and brief as the baseline")
    if not runner.signed_in():
        raise PermissionError("Claude Code is not signed in here, so no case ran and there is no score")
    tools = (f"model:{runner.model}", f"effort:{runner.effort}", *ALLOWED)
    revision = hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()

    def one(item: tuple[ReplayCase, int]) -> list[dict[str, Any]]:
        case, repeat = item
        right = runner.builder(candidate, case) if candidate else recorded("reference", case, case.reference)
        trial = _trial(case, runner.builder(baseline, case), right, revision, tools, runner.timeout_seconds)
        return [_row(case, repeat, arm.name, trial["arms"][arm.name]) for arm in arms]

    work = [(case, repeat) for repeat in range(1, repeats + 1) for case in cases]
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        rows = [row for pair in pool.map(one, work) for row in pair]
    return {
        "mode": "run", "model": runner.model, "effort": runner.effort, "arm_sha256": digests,
        "model_runs": planned, "repeats": repeats, "scores": score(rows), "rows": rows,
    }
