"""The brief's Skills section names the router by absolute path (#180, T09)."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from lib.brief import render_brief
from lib.brief.skills import (
    ACTION_FILES,
    BUILD_HELPER_ROLES,
    PLAN_HELPER_ROLES,
    REVIEW_HELPER_ROLES,
    REVIEWER_FULL_FILES,
    REVIEWER_SCOPED_FILES,
    SKILL_SCOPES,
    builder_files,
    files_for,
    pinned_paths,
    resolve,
)
from lib.factory_md import parse_factory_context
from lib.feeder import plan_mode_for
from lib.ticket_type import ticket_type_of
from lib.pstack_models import brief_lines
from lib.pstack_pin import install_skills, load_pin
from lib import skill_preflight
from lib.remote import SshTransport
from tests.regenerate_brief_snapshots import FACTORY_MD, UPDATE, evidence_bundle
from tests.test_brief import job

ROOT = Path(__file__).resolve().parents[1]
FACTORY_ROOT = "/home/claude-bot/factory"
HEAD_KINDS = ("kind=plan", "kind=ready", "kind=verdict")

ROUTER_JOBS = [
    ("plan", "claude", {}),
    ("build", "claude", {}),
    ("fix", "claude", {"instruction": "https://github.com/owner/repo/pull/42#issuecomment-7"}),
    ("build", "codex", {}),
    ("review", "codex", {"round": "2/3"}),
    ("review", "claude", {"round": "2/3"}),
    ("build", "cursor", {}),
    ("review", "cursor", {"round": "2/3"}),
    ("build", "gemini", {}),
    ("review", "gemini", {"round": "2/3"}),
]
ALL_JOBS = [*ROUTER_JOBS, ("fix", "claude", {"kind": "merge-only"})]


def _brief(action: str, recipient: str, extra: dict, **kwargs: object) -> str:
    kwargs.setdefault("factory_root", FACTORY_ROOT)
    return render_brief(job(action, recipient, **extra), bot=f"{recipient}-bot", context=None, **kwargs)


def _named(text: str) -> list[str]:
    return re.findall(r"^- `(/[^`]+)`$", text, flags=re.MULTILINE)


@pytest.mark.parametrize(("action", "recipient", "extra"), ROUTER_JOBS)
def test_every_named_path_is_absolute_inside_factory_root_and_pinned(
    action: str, recipient: str, extra: dict
) -> None:
    pin = load_pin(ROOT)
    pinned = (
        {f"skills/pstack/{rel}" for rel, _ in pin.files}
        | {f"skills/factory/{rel}" for rel, _ in pin.factory}
        | {f"skills/cursor-team-kit/{rel}" for rel, _ in pin.kit}
    )
    for remote in (None, "pc"):
        named = _named(_brief(action, recipient, extra, remote_device=remote))
        assert named, "no path named"
        for path in named:
            assert path.startswith(FACTORY_ROOT + "/")
            assert ".." not in path.split("/")
            assert path.removeprefix(FACTORY_ROOT + "/") in pinned
            assert (ROOT / path.removeprefix(FACTORY_ROOT + "/")).is_file()


def test_the_router_comes_first_and_the_adapter_follows_the_harness() -> None:
    claude = _named(_brief("build", "claude", {}))
    codex = _named(_brief("build", "codex", {}))
    review = _named(_brief("review", "codex", {"round": "2/3"}))
    assert claude[0] == f"{FACTORY_ROOT}/skills/factory/factory-builder/SKILL.md"
    assert review[0] == f"{FACTORY_ROOT}/skills/factory/factory-reviewer/SKILL.md"
    assert f"{FACTORY_ROOT}/skills/pstack/docs/harness/claude-code.md" in claude
    assert f"{FACTORY_ROOT}/skills/factory/harness/codex.md" in codex
    assert f"{FACTORY_ROOT}/skills/factory/harness/codex.md" not in claude
    assert len(claude) == len(builder_files("build")) + 1
    assert len(review) == len(REVIEWER_FULL_FILES) + 1


def _skills_prose(text: str) -> str:
    skills = text.split("## Skills\n", 1)[1].split("\n## ", 1)[0]
    return "\n".join(line for line in skills.splitlines() if not line.startswith("- `/"))


ADAPTER_PATHS = {
    "claude": "skills/pstack/docs/harness/claude-code.md",
    "codex": "skills/factory/harness/codex.md",
    "cursor": "skills/factory/harness/cursor.md",
    "gemini": "skills/factory/harness/gemini.md",
}
READ_TOOLS = {
    "claude": "`Read`, not the Skill tool",
    "codex": "the shell",
    "cursor": "the file-read tool or shell",
    "gemini": "`read_file` or the shell",
}


@pytest.mark.parametrize(("action", "recipient", "extra"), ROUTER_JOBS)
def test_the_read_with_line_names_the_harness_tool_and_points_at_the_adapter_by_position(
    action: str, recipient: str, extra: dict
) -> None:
    text = _brief(action, recipient, extra)
    read_with = next(line for line in _skills_prose(text).splitlines() if "Read each file with" in line)
    assert f"Read each file with {READ_TOOLS[recipient]} (Tools in your adapter, the last path)." in read_with
    assert _named(text)[-1] == f"{FACTORY_ROOT}/{ADAPTER_PATHS[recipient]}"


@pytest.mark.parametrize(("action", "recipient", "extra"), ROUTER_JOBS)
def test_the_skills_prose_names_no_path_a_worktree_could_resolve(action: str, recipient: str, extra: dict) -> None:
    prose = _skills_prose(_brief(action, recipient, extra))
    assert not re.findall(r"`[^`\s]*(?:skills|harness)/[^`\s]*`", prose)


@pytest.mark.parametrize(("action", "recipient", "extra"), ROUTER_JOBS)
def test_the_model_lines_and_the_helper_permission_are_there_with_no_cap(
    action: str, recipient: str, extra: dict
) -> None:
    text = _brief(action, recipient, extra)
    roles_by_action = {
        "plan": PLAN_HELPER_ROLES,
        "build": BUILD_HELPER_ROLES,
        "review": REVIEW_HELPER_ROLES,
        "fix": (),
    }
    expected_roles = roles_by_action[action]
    if expected_roles:
        assert brief_lines(recipient, roles=expected_roles) in text
        assert "You may start helper agents as pstack recommends." in text
    else:
        assert "Helper models," not in text
        assert "You may start helper agents as pstack recommends." not in text
    assert "arena runners:" not in text
    assert "arena cross-judge pool:" not in text
    for gone in ("They win over any other model config", "They do research only; you write the verdict.",
                 "start a general helper", "They never post to GitHub or push."):
        assert gone not in text, gone
    assert not re.search(r"(at most|up to|no more than) \w+ (helper|agent)", text, re.IGNORECASE)
    assert not re.search(r"\b\d+ (helper|agent)s?\b", text, re.IGNORECASE)


def test_codex_reviewer_helpers_run_on_sol() -> None:
    text = _brief("review", "codex", {"round": "2/3"})
    assert "interrogate reviewers: gpt-6.2-astra high" in text


@pytest.mark.parametrize(("action", "recipient", "extra"), ALL_JOBS)
def test_no_brief_asks_for_a_skills_read_line(action: str, recipient: str, extra: dict) -> None:
    for remote in (None, "pc"):
        assert "Skills read" not in _brief(action, recipient, extra, remote_device=remote)


@pytest.mark.parametrize(("action", "recipient", "extra"), ALL_JOBS)
def test_the_old_harness_and_no_rebase_rules_are_gone(action: str, recipient: str, extra: dict) -> None:
    for remote in (None, "pc"):
        text = _brief(action, recipient, extra, remote_device=remote)
        assert "Never start another harness" not in text
        assert "No force-push and no rebase of a pushed branch" not in text
        assert "Never start another factory job." in text
        assert text.lower().count("message no other bot") == 1
        assert "Run as poteto-mode" not in text


def test_merge_only_has_no_router_section() -> None:
    text = _brief("fix", "claude", {"kind": "merge-only"})
    assert "## Skills" not in text
    assert "Skills read:" not in text
    assert "kind=ready" in text


def _assert_questions_only(text: str, named: str) -> None:
    assert "kind=questions" in text
    assert named in text
    for header in HEAD_KINDS:
        assert header not in text
    assert "## Skills" not in text
    for line in ("Build ticket ", "Plan ticket ", "Review PR #", "Fix the red CI", "Fix the `[blocking]`"):
        assert line not in text


def test_a_path_missing_from_the_pin_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    lock = (ROOT / "skills" / "skills.lock").read_text(encoding="utf-8")
    dropped = "  agents/comment-sicko.md:"
    assert dropped in lock
    kept = "\n".join(line for line in lock.splitlines() if not line.startswith(dropped))
    (tmp_path / "skills" / "skills.lock").write_text(kept + "\n", encoding="utf-8")
    shutil.copytree(ROOT / "config", tmp_path / "config")
    setup = Path("skills/pstack/skills/setup-pstack/SKILL.md")
    (tmp_path / setup).parent.mkdir(parents=True)
    shutil.copy(ROOT / setup, tmp_path / setup)
    build_text = _brief("build", "claude", {}, pin_root=tmp_path)
    _assert_questions_only(build_text, f"{FACTORY_ROOT}/skills/pstack/agents/comment-sicko.md")
    fix_text = _brief("fix", "claude", ROUTER_JOBS[2][2], pin_root=tmp_path)
    assert "kind=ready" in fix_text
    review = _brief("review", "codex", {"round": "2/3"}, pin_root=tmp_path)
    assert "kind=verdict" in review


def test_an_unreadable_pin_fails_closed(tmp_path: Path) -> None:
    text = _brief("build", "claude", {}, pin_root=tmp_path)
    _assert_questions_only(text, "skills.lock")


@pytest.mark.parametrize("root", [None, "REPLACE_WITH_FACTORY_ROOT", "home/claude-bot/factory",
                                  "/home/{bot}/factory", "/srv/../etc", "/srv/REPLACE_WITH_X"])
def test_a_bad_factory_root_fails_closed(root: str | None) -> None:
    for action, recipient, extra in ROUTER_JOBS:
        text = _brief(action, recipient, extra, factory_root=root)
        _assert_questions_only(text, "factory_root")


@pytest.mark.parametrize("recipient", sorted(READ_TOOLS))
def test_a_harness_with_no_adapter_fails_closed(monkeypatch: pytest.MonkeyPatch, recipient: str) -> None:
    from lib.brief import skills as brief_skills

    monkeypatch.delitem(brief_skills.ADAPTERS, f"{recipient}-bot")
    assert resolve("builder", f"{recipient}-bot", FACTORY_ROOT) == f"{recipient}-bot has no pstack harness adapter"
    _assert_questions_only(_brief("build", recipient, {}), recipient)


PLACEMENTS = {"local": (FACTORY_ROOT, None), "remote": ("/srv/factory", "pc")}
IDENTICAL_JOB = {"proof": [{"id": "ac-1", "kind": "review", "journeys": []}]}
# Skills-section bytes for the identical build job. Harnesses differ only by
# the read-with phrase, the adapter path and the helper-model block. Remote differs from local by
# n_paths * (len("/srv/factory") - len(FACTORY_ROOT)) bytes.
SKILLS_BYTES = {
    ("claude", "local"): 1158, ("claude", "remote"): 1086,
    ("codex", "local"): 1169, ("codex", "remote"): 1097,
    ("cursor", "local"): 1160, ("cursor", "remote"): 1088,
    ("gemini", "local"): 1157, ("gemini", "remote"): 1085,
}


def _section(text: str, heading: str) -> str:
    return f"## {heading}\n" + text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]


def test_identical_jobs_keep_the_proof_bar_and_pinned_files_and_differ_only_in_documented_bytes() -> None:
    briefs = {
        (recipient, where): _brief("build", recipient, IDENTICAL_JOB, factory_root=root, remote_device=device)
        for recipient in READ_TOOLS
        for where, (root, device) in PLACEMENTS.items()
    }
    proof = {_section(text, "Proof") for text in briefs.values()}
    assert len(proof) == 1 and "ac-1 (review)" in proof.pop()
    for (recipient, where), text in briefs.items():
        root = PLACEMENTS[where][0]
        rels = [path.removeprefix(f"{root}/") for path in pinned_paths(text)]
        assert all(path.startswith(f"{root}/skills/") for path in pinned_paths(text))
        assert rels == [*(item.path for item in builder_files("build")), ADAPTER_PATHS[recipient]]
    sizes = {key: len(_section(text, "Skills").encode()) for key, text in briefs.items()}
    assert sizes == SKILLS_BYTES
    shift = len(PLACEMENTS["remote"][0]) - len(FACTORY_ROOT)
    for recipient in READ_TOOLS:
        paths = len(pinned_paths(briefs[(recipient, "local")]))
        assert sizes[(recipient, "remote")] - sizes[(recipient, "local")] == paths * shift


def _without_harness_parts(skills: str, recipient: str) -> str:
    models = brief_lines(recipient, ROOT, roles=BUILD_HELPER_ROLES).rstrip("\n")
    assert models in skills
    return (
        skills.replace(READ_TOOLS[recipient], "")
        .replace(f"- `/srv/factory/{ADAPTER_PATHS[recipient]}`", "")
        .replace(models, "")
    )


def test_the_documented_harness_differences_account_for_every_byte() -> None:
    from lib.brief import skills as brief_skills

    rest = {
        recipient: _without_harness_parts(
            _section(_brief("build", recipient, IDENTICAL_JOB, factory_root="/srv/factory", remote_device="pc"), "Skills"),
            recipient,
        )
        for recipient in READ_TOOLS
    }
    assert len(set(rest.values())) == 1
    assert "helper-model block" in " ".join(brief_skills.__doc__.split())


@pytest.mark.parametrize("recipient", sorted(READ_TOOLS))
def test_local_and_remote_examples_each_finish_through_their_own_database(recipient: str) -> None:
    local = _section(_brief("build", recipient, {}), "Finish the job")
    remote_text = _brief("build", recipient, {}, factory_root="/srv/factory", remote_device="pc")
    remote = _section(remote_text, "Finish the job")
    assert f"`orch job done {recipient}-bot " in local
    assert "ORCH-HANDOFF" not in local and "no orch database" not in local
    assert (
        "This device (pc) has no orch database: do not run `orch job done`; the waiter runs it from your last line."
        in remote
    )
    assert "ORCH-HANDOFF: <comment-id>" in remote and f"orch job done {recipient}-bot" not in remote
    assert "$ORCH_JOB_PROOF" not in remote
    assert FACTORY_ROOT not in remote_text


@pytest.mark.parametrize(("action", "recipient", "extra"), ROUTER_JOBS)
def test_the_device_check_runs_before_any_read(action: str, recipient: str, extra: dict) -> None:
    text = _brief(action, recipient, extra)
    section = text.split("## Skills\n", 1)[1].split("\n## ", 1)[0]
    check = section.index("`test -f`")
    assert check < section.index(f"`{FACTORY_ROOT}/")
    assert "post a `questions` handoff naming it and do no other work." in section


@pytest.mark.parametrize("recipient", ["claude", "codex", "cursor"])
def test_the_brief_lists_the_agent_files_and_leaves_the_fallback_to_the_adapter(recipient: str) -> None:
    text = _brief("build", recipient, {})
    for gone in ('`subagent_type: "general-purpose"`', '`agent_type: "default"`',
                 "tell it first to read and follow the agent file"):
        assert gone not in text, gone
    assert f"`{FACTORY_ROOT}/skills/pstack/agents/comment-sicko.md`" in text
    assert f"`{FACTORY_ROOT}/skills/pstack/agents/poteto-agent.md`" not in text


def _started_brief(tmp_path: Path, device: str, box_root: str | None = None) -> str:
    from tests.test_waiter import FakeSpawn, enqueue, slots
    from tests.test_waiter_remote import make_waiter, remote_machines

    machines = remote_machines(tmp_path, box_enabled=device == "box", pc=device == "pc")
    if box_root is not None:
        text = machines.read_text(encoding="utf-8")
        machines.write_text(text.replace("    local: true\n", f"    local: true\n    factory_root: {box_root}\n"),
                            encoding="utf-8")
    spawn = FakeSpawn()
    waiter, queue, _ = make_waiter(tmp_path, machines, spawn)
    job_id = enqueue(queue, "a")
    assert waiter.step() == job_id
    assert slots(tmp_path / "orch.db") == {job_id: device}
    return spawn.stdin[0].decode("utf-8")


def test_a_remote_job_names_the_devices_factory_root_never_its_workdir(tmp_path: Path) -> None:
    text = _started_brief(tmp_path, "pc")
    named = _named(text)
    assert named and all(path.startswith("/srv/factory/skills/") for path in named)
    assert not any(str(tmp_path) in path for path in named)


def test_a_box_job_names_the_box_factory_root(tmp_path: Path) -> None:
    named = _named(_started_brief(tmp_path, "box", box_root="/opt/orch/factory"))
    assert named and all(path.startswith("/opt/orch/factory/skills/") for path in named)


def test_a_box_with_no_factory_root_names_its_own_checkout(tmp_path: Path) -> None:
    named = _named(_started_brief(tmp_path, "box"))
    assert named and all(path.startswith(f"{ROOT}/skills/") for path in named)


SOURCES = ("skills/skills.lock", "config/pstack-models.yml", "skills/pstack/skills/setup-pstack/SKILL.md")
CORRUPTIONS = [b"broken: [\n", b"a: 1\na: 2\n", b"key: *missing\n", b"\xff\xfe\n", b"- a list\n", b"",
               b"? [a, b]\n: value\n", b"a: !!int zz\n", b"[" * 20000,
               b"a: !!timestamp zz\n", b"a: !!bool zz\n", b"a: !!int +\n"]


def _pin_copy(root: Path, bad: str, content: bytes) -> Path:
    for source in SOURCES:
        target = root / source
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / source, target)
    (root / bad).write_bytes(content)
    return root


@pytest.mark.parametrize("bad", SOURCES)
@pytest.mark.parametrize("content", CORRUPTIONS)
def test_any_malformed_pin_input_fails_closed(tmp_path: Path, bad: str, content: bytes) -> None:
    pin = _pin_copy(tmp_path, bad, content)
    named = "skills.lock" if bad == SOURCES[0] else "helper model map"
    targets = ROUTER_JOBS if bad == SOURCES[0] else [j for j in ROUTER_JOBS if j[0] != "fix"]
    for action, recipient, extra in targets:
        _assert_questions_only(_brief(action, recipient, extra, pin_root=pin), named)


@pytest.mark.parametrize("bad", SOURCES)
@pytest.mark.parametrize("content", CORRUPTIONS)
def test_a_malformed_pin_input_still_starts_the_job_with_a_questions_brief(
    tmp_path: Path, bad: str, content: bytes
) -> None:
    from functools import partial
    from unittest.mock import patch

    pin = _pin_copy(tmp_path / "pin", bad, content)
    run = tmp_path / "run"
    run.mkdir()
    with patch("lib.waiter.render_brief", partial(render_brief, pin_root=pin)):
        text = _started_brief(run, "pc")
    _assert_questions_only(text, "skills.lock" if bad == SOURCES[0] else "helper model map")


ROOT_CANDIDATES = [
    "/srv/factory checkout",
    "/srv/factory+checkout",
    "/srv/fäctory",
    "/srv/o'brien/factory",
    "/srv/a$b/factory",
    "/srv/a,b@c~d/factory",
    "/srv/a`b/factory",
    "/srv/a\tb/factory",
    "/srv/factory/",
    "/srv//factory",
    "/srv/./factory",
    "/mnt/c/factory",
    "/",
    "srv/factory",
    "/srv/{bot}/factory",
    "/srv/{user}/factory",
]


@pytest.mark.parametrize("root", ROOT_CANDIDATES)
def test_the_brief_accepts_exactly_the_factory_roots_the_machines_schema_accepts(root: str) -> None:
    from lib.brief.skills import resolve
    from lib.machines_yml import workdir_problem

    schema_ok = workdir_problem(root) is None and "{bot}" not in root
    router = resolve("builder", "claude-bot", root)
    assert isinstance(router, str) != schema_ok, router
    if schema_ok:
        named = _named(_brief("build", "claude", {}, factory_root=root))
        assert named and all(path.startswith(root + "/skills/") for path in named)


PSTACK = f"{FACTORY_ROOT}/skills/pstack/skills"
FACTORY_SKILLS = f"{FACTORY_ROOT}/skills/factory"
PLAYBOOK_PATH = re.compile(r"/poteto-mode/playbooks/(feature|bug-fix|refactoring|perf-issue)\.md$")
PLAYBOOK_JOBS = [job_ for job_ in ROUTER_JOBS if job_[0] in ("plan", "build")]
BUILDER_JOBS = [job_ for job_ in ROUTER_JOBS if job_[0] != "review"]
HEADLESS_ENGINEERING = f"{FACTORY_SKILLS}/headless-engineering/SKILL.md"
HEADLESS_PLAN = f"{FACTORY_SKILLS}/headless-plan/SKILL.md"
HEADLESS_REVIEW = f"{FACTORY_SKILLS}/headless-review/SKILL.md"
TDD = f"{PSTACK}/tdd/SKILL.md"


def _playbooks(text: str) -> list[str]:
    return [path for path in _named(text) if PLAYBOOK_PATH.search(path)]


@pytest.mark.parametrize("ticket_type", ["feature", "bug-fix", "refactoring", "perf-issue", None, "bugfix"])
@pytest.mark.parametrize(("action", "recipient", "extra"), PLAYBOOK_JOBS)
def test_plan_and_build_use_curated_headless_engineering_instead_of_interactive_playbooks(
    ticket_type: object, action: str, recipient: str, extra: dict
) -> None:
    typed = {} if ticket_type is None else {"ticket_type": ticket_type}
    text = _brief(action, recipient, {**extra, **typed})
    named = _named(text)
    assert _playbooks(text) == []
    assert POTETO_MODE not in named
    assert HEADLESS_ENGINEERING in named


def test_fix_brief_omits_poteto_mode_playbooks_and_opening_a_pr() -> None:
    text = _brief("fix", "claude", {"instruction": "https://github.com/owner/repo/pull/42#issuecomment-7", "ticket_type": "bug-fix"})
    named = _named(text)
    assert _playbooks(text) == []
    assert POTETO_MODE not in named
    assert HEADLESS_ENGINEERING not in named
    assert f"{PSTACK}/poteto-mode/playbooks/opening-a-pr.md" not in named
    assert TDD in named and PROVE_IT_WORKS in named


def test_a_review_brief_names_no_playbook_whatever_the_type() -> None:
    assert _playbooks(_brief("review", "codex", {"round": "2/3", "ticket_type": "bug-fix"})) == []


@pytest.mark.parametrize(("action", "recipient", "extra"), BUILDER_JOBS)
def test_build_and_fix_briefs_name_tdd_and_plans_name_headless_plan(
    action: str, recipient: str, extra: dict
) -> None:
    text = _brief(action, recipient, extra)
    named = _named(text)
    assert "Test first." not in text
    if action == "plan":
        assert HEADLESS_PLAN in named and HEADLESS_ENGINEERING in named
        assert TDD not in named
    else:
        assert TDD in named
        assert HEADLESS_PLAN not in named


def test_every_playbook_and_action_file_is_pinned() -> None:
    pin = load_pin(ROOT)
    pinned = {"files": pin.hashes(), "factory": pin.factory_hashes(), "kit": pin.kit_hashes()}
    dirs = {
        "files": ROOT / "skills" / "pstack",
        "factory": ROOT / "skills" / "factory",
        "kit": ROOT / "skills" / "cursor-team-kit",
    }
    for item in (
        *(entry for row in ACTION_FILES.values() for entry in row),
        *(entry for scope in SKILL_SCOPES.values() for entry in scope.files),
    ):
        assert item.rel in pinned[item.section], (item.section, item.rel)
        assert (dirs[item.section] / item.rel).is_file(), item.path


def test_a_plan_whose_headless_plan_is_unpinned_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    lock = (ROOT / "skills" / "skills.lock").read_text(encoding="utf-8")
    dropped = "headless-plan/SKILL.md"
    assert f"  {dropped}:" in lock
    kept = "\n".join(line for line in lock.splitlines() if not line.startswith(f"  {dropped}:"))
    (tmp_path / "skills" / "skills.lock").write_text(kept + "\n", encoding="utf-8")
    shutil.copytree(ROOT / "config", tmp_path / "config")
    setup = Path("skills/pstack/skills/setup-pstack/SKILL.md")
    (tmp_path / setup).parent.mkdir(parents=True)
    shutil.copy(ROOT / setup, tmp_path / setup)
    _assert_questions_only(_brief("plan", "claude", {}, pin_root=tmp_path), HEADLESS_PLAN)
    assert "kind=ready" in _brief("build", "claude", {}, pin_root=tmp_path)


@pytest.mark.parametrize(
    ("brief_text", "expected"),
    [
        ("**Brief for #7: X** (factory feeder)\n\n- Goal: X\n- Type: bug-fix\n- Start: building\n", "bug-fix"),
        ("**Brief for #7: X** (factory feeder)\n\n- Goal: X\n- Start: building\n", None),
        ("**Brief**\n\n- Type: bugfix\n", None),
        ("**Brief**\n\n- Goal: X\n\n### Ticket\n```\n- Type: perf-issue\n```\n", None),
        ("**Brief**\n\n### Acceptance criteria\n- Type: perf-issue\n", None),
    ],
)
def test_the_type_comes_only_from_the_briefs_header_lines(brief_text: str, expected: str | None) -> None:
    assert ticket_type_of(brief_text) == expected


INTERROGATE = f"{PSTACK}/interrogate/SKILL.md"
BLAST_RADIUS = f"{PSTACK}/blast-radius/SKILL.md"
POTETO_MODE = f"{PSTACK}/poteto-mode/SKILL.md"
PROVE_IT_WORKS = f"{PSTACK}/principle-prove-it-works/SKILL.md"


def test_direct_resolve_defaults_to_full_reviewer_files_and_filters_when_non_full() -> None:
    full = resolve("reviewer", "codex-bot", FACTORY_ROOT)
    assert not isinstance(full, str)
    assert len(full.paths) == len(REVIEWER_FULL_FILES) + 1
    assert PROVE_IT_WORKS in full.paths and HEADLESS_REVIEW in full.paths
    assert POTETO_MODE not in full.paths and INTERROGATE not in full.paths and BLAST_RADIUS not in full.paths

    for mode in ("light", "fix-check", "update-check"):
        scoped = resolve("reviewer", "codex-bot", FACTORY_ROOT, mode=mode)
        assert not isinstance(scoped, str)
        assert len(scoped.paths) == len(REVIEWER_SCOPED_FILES) + 1
        assert PROVE_IT_WORKS in scoped.paths
        assert POTETO_MODE not in scoped.paths
        assert HEADLESS_REVIEW not in scoped.paths and INTERROGATE not in scoped.paths and BLAST_RADIUS not in scoped.paths

    light_scope = SKILL_SCOPES[("review", "light")]
    assert light_scope.files == REVIEWER_SCOPED_FILES and light_scope.helper_roles == ()
    light = resolve("reviewer", "codex-bot", FACTORY_ROOT, mode="light")
    assert not isinstance(light, str) and light.models is None

    evidence_check = resolve("reviewer", "codex-bot", FACTORY_ROOT, mode="evidence-check")
    assert not isinstance(evidence_check, str)
    assert evidence_check.paths == (
        f"{FACTORY_ROOT}/skills/factory/factory-reviewer/SKILL.md",
        f"{FACTORY_ROOT}/skills/factory/harness/codex.md",
    )
    assert evidence_check.models is None

    unknown_mode = resolve("reviewer", "codex-bot", FACTORY_ROOT, mode="unknown-mode")
    assert isinstance(unknown_mode, str) and "unknown skill scope" in unknown_mode
    empty_mode = resolve("reviewer", "codex-bot", FACTORY_ROOT, mode="")
    assert isinstance(empty_mode, str) and "unknown skill scope" in empty_mode
    unknown_action = resolve("builder", "claude-bot", FACTORY_ROOT, action="unknown-action")
    assert isinstance(unknown_action, str) and "unknown skill scope" in unknown_action
    unknown_builder_mode = resolve("builder", "claude-bot", FACTORY_ROOT, action="build", mode="full")
    assert isinstance(unknown_builder_mode, str) and "unknown skill scope" in unknown_builder_mode
    unknown_role = resolve("qa", "claude-bot", FACTORY_ROOT)
    assert isinstance(unknown_role, str)


def test_review_skills_omit_interrogate_and_blast_radius_for_non_full_modes() -> None:
    user_impact, findings = parse_factory_context(
        FACTORY_MD.replace("review:\n", "review:\n  block_on: user-impact\n")
    )
    assert user_impact is not None, findings

    update_named = _named(_brief("review", "codex", {"round": "1/3", **UPDATE}))
    assert HEADLESS_REVIEW not in update_named and INTERROGATE not in update_named and BLAST_RADIUS not in update_named
    assert POTETO_MODE not in update_named
    assert f"{FACTORY_ROOT}/skills/factory/factory-reviewer/SKILL.md" in update_named
    assert PROVE_IT_WORKS in update_named

    fix_evidence_named = _named(_brief("review", "codex", {"round": "2/3", "evidence": evidence_bundle(2)}))
    assert HEADLESS_REVIEW not in fix_evidence_named and INTERROGATE not in fix_evidence_named and BLAST_RADIUS not in fix_evidence_named
    assert POTETO_MODE not in fix_evidence_named
    assert PROVE_IT_WORKS in fix_evidence_named

    fix_user_impact_named = _named(
        render_brief(
            job("review", "codex", round="2/3"),
            bot="codex-bot",
            context=user_impact,
            factory_root=FACTORY_ROOT,
        )
    )
    assert HEADLESS_REVIEW not in fix_user_impact_named and INTERROGATE not in fix_user_impact_named and BLAST_RADIUS not in fix_user_impact_named
    assert POTETO_MODE not in fix_user_impact_named
    assert PROVE_IT_WORKS in fix_user_impact_named

    full_round_one = _named(_brief("review", "codex", {"round": "1/3"}))
    assert POTETO_MODE not in full_round_one
    assert PROVE_IT_WORKS in full_round_one and HEADLESS_REVIEW in full_round_one

    rebased_fix = _named(
        _brief(
            "review",
            "codex",
            {
                "round": "2/3",
                "evidence": evidence_bundle(2),
                "rebase": {"last_reviewed_head": "a" * 40, "reviewed_base": "e" * 40, "base": "f" * 40},
            },
        )
    )
    assert POTETO_MODE not in rebased_fix
    assert PROVE_IT_WORKS in rebased_fix
    assert HEADLESS_REVIEW not in rebased_fix and INTERROGATE not in rebased_fix and BLAST_RADIUS not in rebased_fix

    rebased_r1 = _named(
        _brief(
            "review",
            "codex",
            {
                "round": "1/3",
                "rebase": {"last_reviewed_head": "a" * 40, "reviewed_base": "e" * 40, "base": "f" * 40},
            },
        )
    )
    assert POTETO_MODE not in rebased_r1
    assert PROVE_IT_WORKS in rebased_r1 and HEADLESS_REVIEW in rebased_r1


EXPECTED_SCOPE_PATHS: dict[tuple[str, str | None], list[str]] = {
    ("plan", None): [
        "skills/factory/factory-builder/SKILL.md",
        "skills/factory/headless-engineering/SKILL.md",
        "skills/factory/headless-plan/SKILL.md",
    ],
    ("plan", "light"): [
        "skills/factory/factory-builder/SKILL.md",
    ],
    ("build", None): [
        "skills/factory/factory-builder/SKILL.md",
        "skills/factory/headless-engineering/SKILL.md",
        "skills/pstack/skills/tdd/SKILL.md",
        "skills/pstack/skills/principle-prove-it-works/SKILL.md",
        "skills/pstack/agents/comment-sicko.md",
    ],
    ("fix", None): [
        "skills/factory/factory-builder/SKILL.md",
        "skills/pstack/skills/tdd/SKILL.md",
        "skills/pstack/skills/principle-prove-it-works/SKILL.md",
    ],
    ("review", "full"): [
        "skills/factory/factory-reviewer/SKILL.md",
        "skills/pstack/skills/principle-prove-it-works/SKILL.md",
        "skills/factory/headless-review/SKILL.md",
    ],
    ("review", "light"): [
        "skills/factory/factory-reviewer/SKILL.md",
        "skills/pstack/skills/principle-prove-it-works/SKILL.md",
    ],
    ("review", "fix-check"): [
        "skills/factory/factory-reviewer/SKILL.md",
        "skills/pstack/skills/principle-prove-it-works/SKILL.md",
    ],
    ("review", "update-check"): [
        "skills/factory/factory-reviewer/SKILL.md",
        "skills/pstack/skills/principle-prove-it-works/SKILL.md",
    ],
    ("review", "evidence-check"): [
        "skills/factory/factory-reviewer/SKILL.md",
    ],
}


def test_every_skill_scope_resolves_the_exact_golden_file_list() -> None:
    assert set(SKILL_SCOPES) == set(EXPECTED_SCOPE_PATHS)
    for (action, mode), expected in EXPECTED_SCOPE_PATHS.items():
        assert [item.path for item in files_for(action, mode)] == expected, (action, mode)
    for action, extra in (
        ("build", {}),
        ("fix", {"instruction": "https://github.com/owner/repo/pull/42#issuecomment-7"}),
    ):
        assert "deslop/SKILL.md" not in _brief(action, "claude", extra)


def _type_bullets(raw: str) -> dict[str, str]:
    bullets: dict[str, str] = {}
    for line in raw.splitlines():
        match = re.match(r"^\s*-\s+\*\*(bug-fix|perf-issue|feature|refactoring):\*\*\s*(.+)$", line)
        if match:
            bullets[match.group(1)] = match.group(2)
    return bullets


def test_headless_skills_specialize_verification_skip_unrelated_discovery_and_preserve_contracts() -> None:
    engineering_raw = (ROOT / "skills/factory/headless-engineering/SKILL.md").read_text(encoding="utf-8")
    plan_raw = (ROOT / "skills/factory/headless-plan/SKILL.md").read_text(encoding="utf-8")
    engineering = " ".join(engineering_raw.split())
    plan = " ".join(plan_raw.split())

    assert len(engineering_raw.encode("utf-8")) <= 4000
    assert len(plan_raw.encode("utf-8")) <= 2000

    expected_methods = {
        "bug-fix": ("regression test", "before/after"),
        "perf-issue": ("before/after", "workload"),
        "feature": ("boundary/behavior", "live QA"),
        "refactoring": ("snapshot", "unchanged behavior"),
    }
    for name, raw in (("headless-engineering", engineering_raw), ("headless-plan", plan_raw)):
        bullets = _type_bullets(raw)
        assert set(bullets) == set(expected_methods), name
        for ticket_type, required_tokens in expected_methods.items():
            for token in required_tokens:
                assert token in bullets[ticket_type], (name, ticket_type, token)

    for text in (engineering, plan):
        for token in ("unrelated codebase discovery", "ac-<n>", "`questions`", "stop at"):
            assert token in text, token

    assert "challenge the premise" in engineering.lower()
    assert "don't do it -> don't repeat it -> do it less/later/cheaper" in engineering
    assert "Scoped fixes" in engineering
    for duplicated in (
        "Default to direct execution",
        "Helpers never push, post, or open PRs.",
        "Diff-gated comment hygiene",
    ):
        assert duplicated not in engineering, duplicated

    for kept_plan_rule in ("Deletions: <n>", "Risk: low", "Risk: high", "hold.paths"):
        assert kept_plan_rule in plan, kept_plan_rule
    assert "line-count and criterion-count caps" not in plan


@pytest.mark.parametrize(
    ("label", "touches"),
    [
        (
            "six-files-one-subsystem",
            (
                "lib/brief/build.py",
                "lib/brief/plan.py",
                "lib/brief/fix.py",
                "lib/brief/common.py",
                "lib/brief/skills.py",
                "lib/brief/inline.py",
            ),
        ),
        (
            "five-files-two-subsystems",
            (
                "lib/brief/build.py",
                "lib/brief/plan.py",
                "lib/brief/fix.py",
                "lib/feeder/gates.py",
                "lib/feeder/runner.py",
            ),
        ),
    ],
)
def test_scoped_fix_full_plan_has_no_conflicting_discovery_instructions(
    label: str, touches: tuple[str, ...]
) -> None:
    body = "Type: bug-fix\nTouches: " + ", ".join(touches) + "\n"
    assert plan_mode_for(body, plan_first=False, risk="low") == "full", label
    paths = pinned_paths(_brief("plan", "claude", {"ticket_type": "bug-fix"}))
    assert paths is not None and HEADLESS_PLAN in paths and HEADLESS_ENGINEERING in paths

    plan_lines = (ROOT / "skills/factory/headless-plan/SKILL.md").read_text(encoding="utf-8").splitlines()
    scoped_line = next(line for line in plan_lines if "Scoped fixes" in line)
    other_line = next(line for line in plan_lines if "how explorer" in line)

    assert "`<=5` files or one subsystem" in scoped_line
    assert "skip unrelated codebase discovery and sub-agents" in scoped_line
    assert "precedence" in scoped_line.lower()

    assert "`>5` files or multiple subsystems" not in other_line
    assert "`>5` files across multiple subsystems" in other_line
    assert "you may fan out read-only explorers" in other_line

    engineering = " ".join(
        (ROOT / "skills/factory/headless-engineering/SKILL.md").read_text(encoding="utf-8").split()
    )
    assert "`<=5` touched files, or one subsystem" in engineering
    assert "takes precedence" in engineering.lower()
    assert "skip for scoped fixes" in engineering.lower()


@pytest.mark.parametrize("ticket_type", ["bug-fix", "perf-issue", "feature", "refactoring"])
def test_task_examples_select_expected_required_reads_without_routing_changes(ticket_type: str) -> None:
    adapter = f"{FACTORY_ROOT}/skills/pstack/docs/harness/claude-code.md"
    builder = f"{FACTORY_SKILLS}/factory-builder/SKILL.md"

    plan_full = pinned_paths(_brief("plan", "claude", {"ticket_type": ticket_type}))
    assert plan_full == (builder, HEADLESS_ENGINEERING, HEADLESS_PLAN, adapter)

    plan_light = pinned_paths(_brief("plan", "claude", {"ticket_type": ticket_type, "plan_mode": "light"}))
    assert plan_light == (builder, adapter)

    build = pinned_paths(_brief("build", "claude", {"ticket_type": ticket_type}))
    assert build == (
        builder,
        HEADLESS_ENGINEERING,
        TDD,
        PROVE_IT_WORKS,
        f"{FACTORY_ROOT}/skills/pstack/agents/comment-sicko.md",
        adapter,
    )

    scoped_fix = pinned_paths(
        _brief(
            "fix",
            "claude",
            {"instruction": "https://github.com/owner/repo/pull/42#issuecomment-7", "ticket_type": ticket_type},
        )
    )
    assert scoped_fix == (builder, TDD, PROVE_IT_WORKS, adapter)


@pytest.mark.parametrize(
    ("rel", "blocked_actions", "unaffected_action"),
    [
        ("headless-plan/SKILL.md", ("plan",), "build"),
        ("headless-engineering/SKILL.md", ("plan", "build"), "fix"),
    ],
)
def test_missing_headless_skill_fails_closed_in_brief_and_preflight(
    tmp_path: Path, rel: str, blocked_actions: tuple[str, ...], unaffected_action: str
) -> None:
    pin_root = tmp_path / "pin"
    (pin_root / "skills").mkdir(parents=True)
    lock = (ROOT / "skills/skills.lock").read_text(encoding="utf-8")
    assert f"  {rel}:" in lock
    kept = "\n".join(line for line in lock.splitlines() if not line.startswith(f"  {rel}:"))
    (pin_root / "skills/skills.lock").write_text(kept + "\n", encoding="utf-8")
    shutil.copytree(ROOT / "config", pin_root / "config")
    setup = Path("skills/pstack/skills/setup-pstack/SKILL.md")
    (pin_root / setup).parent.mkdir(parents=True)
    shutil.copy(ROOT / setup, pin_root / setup)

    expected_path = f"{FACTORY_SKILLS}/{rel}"
    for action in blocked_actions:
        _assert_questions_only(_brief(action, "claude", {}, pin_root=pin_root), expected_path)
    extra = {"instruction": "https://github.com/owner/repo/pull/42#issuecomment-7"} if unaffected_action == "fix" else {}
    assert "kind=ready" in _brief(unaffected_action, "claude", extra, pin_root=pin_root)

    checkout = tmp_path / "factory"
    shutil.copytree(ROOT / "skills", checkout / "skills")
    home = tmp_path / "home"
    assert install_skills(checkout, home, "local") == []
    ok = skill_preflight.check(
        bot="claude-bot",
        placement=None,
        device=None,
        transport=SshTransport(),
        home=home,
        checkout=str(checkout.resolve()),
        root=checkout,
    )
    assert ok.error is None

    (checkout / "skills/factory" / rel).unlink()
    missing = skill_preflight.check(
        bot="claude-bot",
        placement=None,
        device=None,
        transport=SshTransport(),
        home=home,
        checkout=str(checkout.resolve()),
        root=checkout,
    )
    assert missing.error is not None
    assert missing.error.startswith(f"preflight-missing: {checkout.resolve()}/skills/factory/{rel}")
    assert f"{checkout.resolve()}/skills/factory/{rel}" in missing.missing
    assert f"~/.claude/skills/{rel}" in missing.missing
