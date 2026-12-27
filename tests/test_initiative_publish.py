from __future__ import annotations

import copy
import json
import re
from dataclasses import replace
from types import MappingProxyType

import pytest

from lib.factory_md import FactoryConfig, HoldConfig
from lib.feeder_gates import GateLines, Holds, PathPolicy, Ref, _visible_gate_lines, github_ref, parse_gate_lines
from lib.initiative_graph import InitiativeGraph, ReadySet, Ticket
from lib.initiative_publish import (
    AmbiguousCreateError,
    AuthorizationError,
    DraftTicket,
    ManifestEntry,
    PublishAuthorization,
    PublishError,
    PublishHalted,
    PublishManifest,
    ReadbackMismatchError,
    StoredTicket,
    TrackerPermissionError,
    extract_program_key,
    plan_batch,
    program_key_marker,
    stage_publish,
)

APP = "org/app"


def _config(tickets: str = "github", **overrides) -> FactoryConfig:
    return FactoryConfig(
        base_branch="main",
        tickets=tickets,
        builder_harness="claude",
        reviewer_harness="codex",
        rounds_low=2,
        rounds_high=3,
        verify="none",
        ship="handoff",
        skills=(),
        **overrides,
    )


def _auth(initiative: str = "init", tracker: str = "github") -> PublishAuthorization:
    return PublishAuthorization(actor="max", initiative_id=initiative, tracker=tracker)


def _draft(tid: str, *touches: str, repo: str = APP, depends_on: tuple[str, ...] = (), risk: str = "low") -> DraftTicket:
    return DraftTicket(Ticket(tid, repo=repo, touches=touches, depends_on=depends_on), risk=risk)


def _plan(drafts, configs=None, **kwargs):
    kwargs.setdefault("authorization", _auth())
    return plan_batch("init", drafts, configs or {APP: _config()}, **kwargs)


def _feeder_wait(batch: tuple[str, ...], drafts, in_flight=(), max_holders=2):
    refs = {d.ticket.id: Ref("github", d.ticket.repo, d.ticket.id) for d in drafts}
    lines = {d.ticket.id: GateLines(touches=frozenset(d.ticket.touches)) for d in drafts}
    holds = Holds(policies={APP: PathPolicy(max_holders=max_holders)})
    for tid in in_flight:
        holds.take(refs[tid], (), lines[tid])
    for tid in batch:
        if (wait := holds.collision(refs[tid], lines[tid])) is not None:
            return wait
        holds.take(refs[tid], (), lines[tid])
    return None


DIRECTORY_DRAFTS = (_draft("a", "lib/x/"), _draft("b", "lib/y/"), _draft("c", "lib/"))


def test_in_flight_directory_case_admits_one_sibling() -> None:
    with_parent = _plan(DIRECTORY_DRAFTS, in_flight=("c",))
    assert with_parent.batch == ("a",)
    assert with_parent.alternatives == (("a",), ("b",))
    assert with_parent.optimality == "proven-widest"
    assert _feeder_wait(("a", "b"), DIRECTORY_DRAFTS, in_flight=("c",)) is not None

    released = _plan(DIRECTORY_DRAFTS, done=("c",))
    assert released.batch == ("a", "b")
    assert _feeder_wait(released.batch, DIRECTORY_DRAFTS) is None


def test_110_ticket_chain_is_feasible_not_proven() -> None:
    drafts = tuple(_draft(f"t{i:03}", f"f{i}.py", f"f{i + 1}.py") for i in range(110))
    plan = _plan(drafts, {APP: _config(max_holders_per_path=1)})
    assert plan.optimality == "feasible"
    assert len(plan.batch) == 55
    chosen = {int(tid[1:]) for tid in plan.batch}
    assert not any(i + 1 in chosen for i in chosen)
    for batch in plan.alternatives:
        assert _feeder_wait(batch, drafts, max_holders=1) is None


def test_small_graph_is_proven_widest_until_budget_runs_out() -> None:
    drafts = tuple(_draft(name, f"{name}.py", f"{nxt}.py") for name, nxt in zip("abcde", "bcdef"))
    assert _plan(drafts).optimality == "proven-widest"
    assert _plan(drafts, search_budget=4).optimality == "feasible"


@pytest.mark.parametrize(
    ("ready_batch", "kwargs", "reason"),
    [
        (("a", "b"), {"in_flight": ("c",)}, "waiting on file"),
        (("d",), {}, "unfinished dependencies c"),
    ],
)
def test_inadmissible_batch_fails_closed(monkeypatch, ready_batch, kwargs, reason) -> None:
    drafts = (*DIRECTORY_DRAFTS, _draft("d", "docs/d.md", depends_on=("c",)))
    forged = ReadySet(
        eligible=ready_batch,
        widest=ready_batch,
        widest_alternatives=(ready_batch,),
        blocked={},
        held={},
        optimal=True,
        explored=1,
    )
    monkeypatch.setattr(InitiativeGraph, "ready_set", lambda self, **_: forged)
    with pytest.raises(PublishError, match=reason):
        _plan(drafts, **kwargs)


def test_protected_changes_flagged_for_review() -> None:
    config = _config(hold=HoldConfig(paths=("lib/hold.py", ".github/**")))
    drafts = (
        _draft("risky", "src/r.py", risk="high"),
        _draft("held", "lib/hold.py"),
        _draft("workflows", ".github/"),
        _draft("plain", "src/p.py"),
    )
    plan = _plan(drafts, {APP: config})
    assert dict(plan.protected_review) == {
        "risky": ("Risk: high",),
        "held": ("hold path lib/hold.py",),
        "workflows": ("hold path .github/",),
    }
    assert set(plan.batch) == {"risky", "held", "workflows", "plain"}


@pytest.mark.parametrize(
    ("hold", "touch"),
    [
        ("lib/hold.py", "lib/*.py"),
        ("lib/hold.py", "lib/hold*.py"),
        ("lib/hold.py", "lib/?old.py"),
        ("lib/hold.py", "**/*.py"),
        ("lib/hold.py", "*"),
        (".github/workflows/**", ".github/**"),
        (".github/workflows/ci.yml", ".github/*/ci.yml"),
    ],
)
def test_wildcard_touch_that_can_reach_a_hold_path_is_flagged(hold: str, touch: str) -> None:
    plan = _plan((_draft("wild", touch),), {APP: _config(hold=HoldConfig(paths=(hold,)))})
    assert dict(plan.protected_review) == {"wild": (f"hold path {touch}",)}


@pytest.mark.parametrize("touch", ["src/*.py", "docs/**", "lib/sub/*.py"])
def test_wildcard_touch_outside_hold_paths_is_not_flagged(touch: str) -> None:
    plan = _plan((_draft("wild", touch),), {APP: _config(hold=HoldConfig(paths=("lib/hold.py",)))})
    assert dict(plan.protected_review) == {}


def _cycle_drafts():
    return (_draft("a", "a.py", depends_on=("b",)), _draft("b", "b.py", depends_on=("a",)))


@pytest.mark.parametrize(
    ("drafts", "configs", "authorization", "error", "message"),
    [
        (DIRECTORY_DRAFTS, None, None, AuthorizationError, "no publish authorization"),
        (DIRECTORY_DRAFTS, None, _auth(initiative="other"), AuthorizationError, "initiative other"),
        (DIRECTORY_DRAFTS, None, _auth(tracker="linear"), AuthorizationError, "tracker linear"),
        (
            (_draft("a", "a.py"), _draft("w", "w.py", repo="org/web")),
            {APP: _config(), "Org/Web": _config("linear")},
            _auth(),
            AuthorizationError,
            "more than one tracker",
        ),
        ((_draft("w", "w.py", repo="org/web"),), None, _auth(), PublishError, "has no factory config"),
        (_cycle_drafts(), None, _auth(), PublishError, "cycle: a -> b -> a"),
        ((_draft("a", "a.py", depends_on=("ghost",)),), None, _auth(), PublishError, "unknown id: a depends_on ghost"),
    ],
)
def test_rejects_unauthorized_or_cross_tracker_runs(drafts, configs, authorization, error, message) -> None:
    with pytest.raises(error, match=message):
        _plan(drafts, configs, authorization=authorization)


def test_invalid_authorization_and_risk_are_refused() -> None:
    with pytest.raises(ValueError, match="tracker"):
        PublishAuthorization(actor="max", initiative_id="init", tracker="jira")
    with pytest.raises(ValueError, match="actor"):
        replace(_auth(), actor=" ")
    with pytest.raises(ValueError, match="risk"):
        _draft("a", "a.py", risk="medium")


LIB = "org/lib"


class FakeGitHubTracker:
    def __init__(self, tamper=None, denied=()) -> None:
        self.tickets: dict[tuple[str, str], StoredTicket] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.next_id = {APP: 101, LIB: 201}
        self.tamper = tamper or (lambda stored: stored)
        self.ready_label: str | None = None
        self.denied = frozenset(denied)

    def check_permissions(self, repo):
        self.calls.append(("permissions", repo, ""))
        if repo in self.denied:
            raise TrackerPermissionError(f"cannot write issues in {repo}")

    def create_ticket(self, repo, *, title, body, labels=(), program_key):
        external_id = str(self.next_id[repo])
        self.next_id[repo] += 1
        stored = StoredTicket(repo, external_id, title, body, tuple(labels))
        self.tickets[repo, external_id] = stored
        self.calls.append(("create", repo, external_id))
        return stored

    def update_ticket(self, repo, external_id, *, body):
        stored = self.tickets[repo, external_id] = replace(self.tickets[repo, external_id], body=body)
        self.calls.append(("update", repo, external_id))
        return stored

    def read_ticket(self, repo, external_id):
        self.calls.append(("read", repo, external_id))
        return self.tamper(self.tickets[repo, external_id])

    def find_by_program_key(self, repo, program_key):
        self.calls.append(("find", repo, program_key))
        return [
            stored
            for (ticket_repo, _), stored in self.tickets.items()
            if ticket_repo == repo and extract_program_key(stored.body) == program_key
        ]

    def activate_ticket(self, repo, external_id, *, label):
        stored = self.tickets[repo, external_id]
        stored = self.tickets[repo, external_id] = replace(
            stored, labels=(*stored.labels, self.ready_label or label), active=True
        )
        self.calls.append(("activate", repo, external_id))
        return stored

    def kinds(self, kind: str) -> list[tuple[str, str]]:
        return [(repo, number) for seen, repo, number in self.calls if seen == kind]


def _body(*gates: str, risk: str = "low", plan_first: str = "no", extra: str = "") -> str:
    return "\n".join((
        "## Goal", "", "Ship the slice.", "", f"Risk: {risk}", f"Plan first: {plan_first}", *gates, "",
        "## Acceptance criteria", "", "- ac-1: The slice works.", extra,
    ))


def _staged(tid, *touches, repo=APP, depends_on=(), conflicts_with=(), body=None, **fields) -> DraftTicket:
    ticket = Ticket(tid, repo=repo, touches=touches, depends_on=depends_on, conflicts_with=conflicts_with)
    fields.setdefault("title", f"feat: ship {tid}")
    return DraftTicket(ticket, body=body if body is not None else _body(), **fields)


CODE_AND_QUOTE = "\n```\nDepends on: b\n```\n\n> Depends on: c\n"
STAGED = (
    _staged(
        "a",
        "lib/a.py",
        risk="high",
        labels=("factory:hold",),
        body=_body("Depends on: #77", "Touches: lib/a.py", risk="high", plan_first="yes", extra=CODE_AND_QUOTE),
    ),
    _staged("b", "lib/b.py", repo=LIB),
    _staged("c", "lib/c.py", depends_on=("a", "b"), body=_body("Depends on: a, b", "Touches: lib/c.py")),
    _staged("d", "lib/d.py", conflicts_with=("a",), body=_body("- **Blocked by:** none", "Conflicts with: a")),
)
STAGED_CONFIGS = {APP: _config(), LIB: _config()}


def _stage(drafts=STAGED, client=None, configs=None, **kwargs):
    kwargs.setdefault("authorization", _auth())
    return stage_publish("init", drafts, configs or STAGED_CONFIGS, client or FakeGitHubTracker(), **kwargs)


def _round_trip(manifest: PublishManifest) -> PublishManifest:
    return PublishManifest.from_dict(json.loads(json.dumps(manifest.to_dict())))


def _assert_retained_halt(halted: PublishHalted, ids: dict[str, str], activated: tuple[str, ...] = ()) -> None:
    manifest = halted.manifest
    assert isinstance(halted, PublishHalted)
    assert manifest.halted
    assert manifest.halt_reason == str(halted)
    assert {tid: entry.external_id for tid, entry in manifest.entries.items()} == ids
    assert manifest.activated == activated
    assert _round_trip(manifest) == manifest


def test_stage_substitutes_real_ids_verifies_and_activates_only_the_batch() -> None:
    fake = FakeGitHubTracker()
    manifest = _stage(client=fake)

    ids = {tid: entry.external_id for tid, entry in manifest.entries.items()}
    assert ids == {"a": "101", "b": "201", "c": "102", "d": "103"}
    stored = {tid: fake.tickets[entry.repo, entry.external_id] for tid, entry in manifest.entries.items()}
    assert "Depends on: #101, org/lib#201\n" in stored["c"].body
    assert parse_gate_lines(stored["c"].body, APP).blocked_by == {github_ref(APP, 101), github_ref(LIB, 201)}
    assert "- **Depends on:** none\nConflicts with: #101\n" in stored["d"].body
    assert stored["b"].body.endswith("Depends on: none\nTouches: lib/b.py\n\n<!-- factory-program-key: init:b -->\n")
    a_body = stored["a"].body
    for kept in ("Risk: high", "Plan first: yes", "Depends on: #77", "Touches: lib/a.py", CODE_AND_QUOTE.strip()):
        assert kept in a_body
    assert stored["a"].labels == ("factory:hold", "factory:ready")

    phase = {"permissions": -1, "find": 0, "create": 0, "update": 1, "read": 2, "activate": 3}
    phases = [phase[kind] for kind, _, _ in fake.calls]
    assert phases == sorted(phases)
    assert fake.calls[:2] == [("permissions", APP, ""), ("permissions", LIB, "")]
    assert len(fake.kinds("read")) == 4
    assert manifest.activated == manifest.plan.batch
    assert set(manifest.activated) in ({"a", "b"}, {"b", "d"})
    assert "c" not in manifest.activated
    for tid, entry in manifest.entries.items():
        assert entry.readback_verified
        assert entry.activated is stored[tid].active is (tid in manifest.activated)
    assert manifest.entries["c"].dependencies == (github_ref(APP, 101), github_ref(LIB, 201))
    assert manifest.entries["a"].protected_reasons == ("Risk: high",)


def _edit(tid, change):
    number = {"a": "101", "c": "102"}[tid]
    return lambda stored: change(stored) if stored.external_id == number else stored


def _body_edit(tid, old, new):
    def change(stored):
        assert old in stored.body
        return replace(stored, body=stored.body.replace(old, new))

    return _edit(tid, change)


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        (_body_edit("c", "#101, ", ""), "gate lines"),
        (_body_edit("c", "#101", "#999"), "gate lines"),
        (_body_edit("c", "Ship the slice.", "Ship <ticket>."), "unresolved placeholder `<ticket>`"),
        (_body_edit("c", "org/lib#201", "org/lib#201, b"), "gate line names unresolved b"),
        (_body_edit("c", "\n<!-- factory-program-key: init:c -->", ""), "program key is None"),
        (_body_edit("c", "init:c", "init:x"), "program key is init:x"),
        (_body_edit("a", "Risk: high", "Risk: low"), "stored Risk is low"),
        (_body_edit("c", "Touches: lib/c.py", "Touches: lib/other.py"), "gate lines"),
        (_edit("a", lambda stored: replace(stored, labels=())), "dropped factory:hold"),
        (_edit("c", lambda stored: replace(stored, active=True)), "active=True"),
        (_edit("c", lambda stored: replace(stored, state="closed")), "closed"),
    ],
)
def test_readback_mismatch_halts_before_any_activation(tamper, message) -> None:
    fake = FakeGitHubTracker(tamper)
    with pytest.raises(ReadbackMismatchError, match=re.escape(message)) as caught:
        _stage(client=fake)
    assert fake.kinds("activate") == []
    _assert_retained_halt(caught.value, {"a": "101", "b": "201", "c": "102", "d": "103"})


@pytest.mark.parametrize(
    ("drafts", "configs", "authorization", "message"),
    [
        ((_staged("a", "a.py", labels=("factory:ready",)),), None, _auth(), "intake label factory:ready"),
        ((_staged("a", "a.py", title=""),), None, _auth(), "needs a title and a body"),
        ((_staged("a", "a.py", body=" "),), None, _auth(), "needs a title and a body"),
        (
            (_staged("a", "a.py", body=_body(extra="<!-- factory-program-key: other:a -->")),),
            None,
            _auth(),
            "program key other:a",
        ),
        ((_staged("a", "a.py", body=_body("Touches: b.py")),), None, _auth(), "Touches line names b.py"),
        ((_staged("a", "a.py"),), None, None, "no publish authorization"),
    ],
)
def test_preflight_refuses_before_any_tracker_write(drafts, configs, authorization, message) -> None:
    fake = FakeGitHubTracker()
    with pytest.raises(PublishError, match=re.escape(message)):
        _stage(drafts, fake, configs, authorization=authorization)
    assert fake.calls == []


def test_body_edge_missing_from_graph_is_refused_before_any_write() -> None:
    fake = FakeGitHubTracker()
    drafts = (_staged("a", "a.py"), _staged("b", "b.py", body=_body("Depends on: a")))
    with pytest.raises(PublishError, match=re.escape("b: Depends on line names a, graph has none")):
        _stage(drafts, fake)
    assert fake.calls == []


@pytest.mark.parametrize("line", ["Depends on: #77;a", "Depends on: #77 and a", "Depends on: #77 & a"])
def test_draft_id_joined_to_an_external_ref_is_checked_as_its_own_entry(line) -> None:
    fake = FakeGitHubTracker()
    drafts = (_staged("a", "a.py"), _staged("b", "b.py", body=_body(line, "Touches: b.py")))
    with pytest.raises(PublishError, match=re.escape("b: Depends on line names a, graph has none")):
        _stage(drafts, fake)
    assert fake.calls == []


@pytest.mark.parametrize("line", ["Depends on: #77 and #78", "Depends on: #77; #78", "Depends on: #77, and #78"])
def test_external_refs_joined_by_a_conjunction_are_kept(line) -> None:
    fake = FakeGitHubTracker()
    manifest = _stage((_staged("a", "a.py", body=_body(line)),), fake)
    body = fake.tickets[APP, "101"].body
    assert "Depends on: #77, #78\n" in body
    assert parse_gate_lines(body, APP).blocked_by == {github_ref(APP, 77), github_ref(APP, 78)}
    assert manifest.activated == ("a",)


@pytest.mark.parametrize(
    "body",
    [
        _body("Depends on: a", "<!-- note --> Depends on: #77;a"),
        _body("<!-- note --> Depends on: #77, a"),
        _body("<!-- note --> Depends on: a"),
        _body("Depends on: a", extra="<!-- x --> Conflicts with: a"),
    ],
)
def test_feeder_visible_header_the_rewriter_cannot_reach_is_refused_before_any_write(body) -> None:
    fake = FakeGitHubTracker()
    drafts = (_staged("a", "a.py"), _staged("b", "b.py", depends_on=("a",), body=body))
    with pytest.raises(PublishError, match="b: "):
        _stage(drafts, fake)
    assert fake.calls == []


def test_a_draft_may_require_a_host_capability() -> None:
    def needing_docker(draft: DraftTicket) -> DraftTicket:
        return replace(draft, body=draft.body.rstrip("\n") + "\n\nRequires: docker\n")

    fake = FakeGitHubTracker()
    manifest = _stage((needing_docker(_staged("a", "a.py")),), fake)
    stored = fake.tickets[APP, manifest.entries["a"].external_id].body
    assert parse_gate_lines(stored, APP).requires == {"docker"}
    assert _stage_linear((needing_docker(LINEAR[0]), *LINEAR[1:])).entries


def test_a_draft_gate_inside_html_is_rewritten_on_the_line_the_feeder_reads() -> None:
    fake = FakeGitHubTracker()
    drafts = (
        _staged("a", "a.py"),
        _staged("b", "b.py", depends_on=("a",), body=_body(extra="<div>\nDepends on: a\n</div>")),
    )
    manifest = _stage(drafts, fake)
    stored = fake.tickets[APP, manifest.entries["b"].external_id].body
    assert "Depends on: a\n" not in stored
    assert "<div>\nDepends on: #101\n</div>" in stored
    assert parse_gate_lines(stored, APP).blocked_by == {github_ref(APP, 101)}


@pytest.mark.parametrize(
    ("extra", "hidden"),
    [
        ("<div>\nDepends on: a <!-- note\nBlocked by: #999\n-->\n</div>", "#999"),
        ("<div>\nDepends on: a <!-- note\nsecret text\n-->\n</div>", "secret text"),
        ("\nDepends on: a <!-- note\nBlocked by: #999\n-->\n", "#999"),
        ("<div>\nDepends on: a <!-- x --> <!-- note\nBlocked by: #999\n-->\n</div>", "#999"),
        ("\nDepends on: a\nBlocked by: a <!-- note\nBlocked by: #999\n-->\n", "#999"),
        ("\n- Depends on: a <!-- note\n  Blocked by: #999\n  -->\n", "#999"),
    ],
)
def test_rewriting_a_visible_gate_keeps_its_comment_hidden(extra: str, hidden: str) -> None:
    fake = FakeGitHubTracker()
    drafts = (_staged("a", "a.py"), _staged("b", "b.py", depends_on=("a",), body=_body(extra=extra)))
    manifest = _stage(drafts, fake)
    stored = fake.tickets[APP, manifest.entries["b"].external_id].body
    assert "Depends on: #101" in stored
    assert hidden in stored
    assert parse_gate_lines(stored, APP).blocked_by == {github_ref(APP, 101)}
    assert not any(hidden in line for line in _visible_gate_lines(stored))
    assert not manifest.halted


def test_a_gate_after_a_nonbreaking_space_line_is_rewritten_in_place() -> None:
    fake = FakeGitHubTracker()
    drafts = (
        _staged("a", "a.py"),
        _staged("b", "b.py", depends_on=("a",), body=_body(extra="\n \nDepends on: a")),
    )
    manifest = _stage(drafts, fake)
    stored = fake.tickets[APP, manifest.entries["b"].external_id].body
    assert " \nDepends on: #101\n" in stored
    assert parse_gate_lines(stored, APP).blocked_by == {github_ref(APP, 101)}


@pytest.mark.parametrize("indent", [" ", "  "])
def test_a_gate_after_a_tab_indented_line_is_rewritten_in_place(indent: str) -> None:
    fake = FakeGitHubTracker()
    extra = f"\n- Notes\n\tmore\n{indent}Depends on: a"
    drafts = (_staged("a", "a.py"), _staged("b", "b.py", depends_on=("a",), body=_body(extra=extra)))
    manifest = _stage(drafts, fake)
    stored = fake.tickets[APP, manifest.entries["b"].external_id].body
    assert f"\tmore\n{indent}Depends on: #101\n" in stored
    assert parse_gate_lines(stored, APP).blocked_by == {github_ref(APP, 101)}


LEGACY_HTML_GATE = _body(extra="<div>\nDepends on: none\n</div>")


def _halt_after_first_activation(fake, drafts):
    orig_activate = fake.activate_ticket
    _deny(fake, "activate_ticket", 2)
    with pytest.raises(PublishHalted) as caught:
        _stage(drafts, fake)
    fake.activate_ticket = orig_activate
    fake.calls.clear()
    return _round_trip(caught.value.manifest)


# What the publisher stored before it rewrote gate lines inside HTML in place.
LEGACY_APPENDED = LEGACY_HTML_GATE + "\n\nDepends on: none\nTouches: a.py\n\n<!-- factory-program-key: init:a -->\n"


def test_resume_accepts_a_ticket_activated_with_the_old_appended_gate_line() -> None:
    fake = FakeGitHubTracker()
    drafts = (_staged("a", "a.py", body=LEGACY_HTML_GATE), _staged("b", "b.py"))
    halted = _halt_after_first_activation(fake, drafts)
    assert halted.activated == ("a",)
    fake.tickets[APP, "101"] = replace(fake.tickets[APP, "101"], body=LEGACY_APPENDED)

    manifest = _stage(drafts, fake, resume_manifest=halted)
    assert manifest.activated == ("a", "b")
    assert fake.kinds("activate") == [(APP, "102")]
    assert fake.kinds("update") == []


# Each draft extra with the body the publisher stored for it before gate lines inside HTML were rewritten.
LEGACY_STORED = (
    (
        "<div>\nDepends on: https://github.com/org/app/issues/42\n</div>",
        "<div>\nDepends on: https://github.com/org/app/issues/42\n</div>\n\nDepends on: #42\nTouches: a.py",
    ),
    ("\nDepends on: none <!-- note -->", "\nDepends on: none\n\nTouches: a.py"),
    (
        "\nDepends on: #42 <!-- upstream -->\nTouches: a.py <!-- scope -->",
        "\nDepends on: #42\nTouches: a.py <!-- scope -->\n",
    ),
    ("\nDepends on: none\nDepends on: none <!-- note -->", "\nDepends on: none\n\nTouches: a.py"),
    (
        "\nConflicts with: #7 <!-- x -->\nConflicts with: #8 <!-- y -->",
        "\nConflicts with: #7, #8\n\nDepends on: none\nTouches: a.py",
    ),
    ("\nBlocked by: #42 <!-- a -->\nDepends on: #43 <!-- b -->", "\nDepends on: #42, #43\n\nTouches: a.py"),
)


@pytest.mark.parametrize(("extra", "legacy"), LEGACY_STORED)
def test_resume_accepts_each_body_the_old_publisher_stored(extra: str, legacy: str) -> None:
    fake = FakeGitHubTracker()
    drafts = (_staged("a", "a.py", body=_body(extra=extra)), _staged("b", "b.py"))
    halted = _halt_after_first_activation(fake, drafts)
    assert halted.activated == ("a",)
    stored = _body(extra=legacy) + "\n\n<!-- factory-program-key: init:a -->\n"
    fake.tickets[APP, "101"] = replace(fake.tickets[APP, "101"], body=stored)

    manifest = _stage(drafts, fake, resume_manifest=halted)
    assert manifest.activated == ("a", "b")
    assert fake.kinds("activate") == [(APP, "102")]
    assert fake.kinds("update") == []


def test_resume_halts_when_an_activated_ticket_touches_another_path() -> None:
    fake = FakeGitHubTracker()
    drafts = (_staged("a", "a.py", "b.py"), _staged("b", "c.py"))
    halted = _halt_after_first_activation(fake, drafts)
    stored = fake.tickets[APP, "101"].body
    assert "Touches: a.py, b.py" in stored
    edited = stored.replace("Touches: a.py, b.py", "Touches: a.py, _b.py")
    fake.tickets[APP, "101"] = replace(fake.tickets[APP, "101"], body=edited)
    with pytest.raises(ReadbackMismatchError, match="activated ticket body differs"):
        _stage(drafts, fake, resume_manifest=halted)
    assert fake.kinds("activate") == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Ship the slice.", "Ship another slice."),
        ("none\nTouches", "#5\nTouches"),
        ("<div>\nDepends on: none", "<div>\nDepends on: #5"),
        ("Touches: a.py", "Touches: b.py"),
        ("Depends on: none\n</div>", "Depends on: none <!-- edited -->\n</div>"),
    ],
)
def test_resume_still_halts_on_an_edited_activated_ticket(old: str, new: str) -> None:
    fake = FakeGitHubTracker()
    drafts = (_staged("a", "a.py", body=LEGACY_HTML_GATE), _staged("b", "b.py"))
    halted = _halt_after_first_activation(fake, drafts)
    assert old in LEGACY_APPENDED
    fake.tickets[APP, "101"] = replace(fake.tickets[APP, "101"], body=LEGACY_APPENDED.replace(old, new, 1))
    with pytest.raises(ReadbackMismatchError, match="activated ticket body differs"):
        _stage(drafts, fake, resume_manifest=halted)
    assert fake.kinds("update") == []
    assert fake.kinds("activate") == []


def test_prose_that_starts_like_a_gate_keeps_its_text() -> None:
    fake = FakeGitHubTracker()
    prose = "- Conflicts with existing entries are reported to the user."
    manifest = _stage((_staged("a", "a.py", body=_body("Depends on: none", extra=prose)),), fake)
    body = fake.tickets[APP, "101"].body
    assert prose in body
    assert "Conflicts with: none" not in body
    assert manifest.activated == ("a",)


def test_prior_work_without_tracker_ids_is_refused_before_any_write() -> None:
    a, b = _staged("a", "a.py"), _staged("b", "b.py", depends_on=("a",))
    for kwargs in ({"done": ("a",)}, {"in_flight": ("a",)}):
        fake = FakeGitHubTracker()
        with pytest.raises(PublishError, match="a: prior work"):
            _stage((a, b), fake, **kwargs)
        assert fake.calls == []


def test_activation_uses_and_verifies_the_configured_intake_label() -> None:
    fake = FakeGitHubTracker()
    manifest = _stage((_staged("a", "a.py"),), fake, intake_labels={APP: "queue:ready"})
    assert manifest.activated == ("a",)
    assert "queue:ready" in fake.tickets[APP, "101"].labels

    fake = FakeGitHubTracker()
    fake.ready_label = "factory:ready"
    with pytest.raises(ReadbackMismatchError, match="queue:ready"):
        _stage((_staged("a", "a.py"),), fake, intake_labels={APP: "queue:ready"})


class FakeLinearTracker:
    STATE_TYPES = {"Backlog": "backlog", "Todo": "unstarted", "Done": "completed"}

    def __init__(self, tamper=None, external=None, denied=()) -> None:
        self.tickets: dict[str, StoredTicket] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.next_id = {APP: 1, LIB: 1}
        self.external = {"ENG-77": "started", **(external or {})}
        self.tamper = tamper or (lambda stored: stored)
        self.landed_state: str | None = None
        self.denied = frozenset(denied)

    def check_permissions(self, repo):
        self.calls.append(("permissions", repo, ""))
        if repo in self.denied:
            raise TrackerPermissionError(f"cannot write issues in {repo}")

    def create_ticket(self, repo, *, title, body, labels=(), program_key):
        external_id = f"{repo.split('/')[1].upper()}-{self.next_id[repo]}"
        self.next_id[repo] += 1
        stored = self.tickets[external_id] = StoredTicket(repo, external_id, title, body, tuple(labels), "Backlog")
        self.calls.append(("create", repo, external_id))
        return stored

    def update_ticket(self, repo, external_id, *, body):
        self.calls.append(("update", repo, external_id))
        stored = self.tickets[external_id] = replace(self.tickets[external_id], body=body)
        return stored

    def _state_type(self, key):
        return self.STATE_TYPES[self.tickets[key].state] if key in self.tickets else self.external[key]

    def add_linear_blocker(self, repo, external_id, *, blocker_id):
        self.calls.append(("block", repo, external_id))
        stored = self.tickets[external_id]
        blockers = (*stored.linear_blocked_by, (blocker_id, self._state_type(blocker_id)))
        stored = self.tickets[external_id] = replace(stored, linear_blocked_by=blockers)
        return stored

    def read_ticket(self, repo, external_id):
        self.calls.append(("read", repo, external_id))
        return self.tamper(self.tickets[external_id])

    def find_by_program_key(self, repo, program_key):
        self.calls.append(("find", repo, program_key))
        return [
            stored
            for stored in self.tickets.values()
            if stored.repo == repo and extract_program_key(stored.body) == program_key
        ]

    def activate_ticket(self, repo, external_id, *, state):
        self.calls.append(("activate", repo, external_id))
        stored = replace(self.tickets[external_id], state=self.landed_state or state, active=True)
        self.tickets[external_id] = stored
        return stored

    def kinds(self, kind: str) -> list[str]:
        return [key for seen, _, key in self.calls if seen == kind]


LINEAR_CONFIGS = {APP: _config("linear"), LIB: _config("linear")}
LINEAR_STATES = {APP: "Todo", "Org/Lib": "Todo"}
LINEAR = (
    _staged(
        "P09-1",
        "lib/a.py",
        risk="high",
        labels=("factory:hold",),
        body=_body("Depends on: ENG-77", "Touches: lib/a.py", risk="high", plan_first="yes"),
    ),
    _staged("b", "lib/b.py", repo=LIB),
    _staged("c", "lib/c.py", depends_on=("P09-1", "b"), body=_body("Depends on: P09-1, b", "Touches: lib/c.py")),
    _staged("d", "lib/d.py", conflicts_with=("P09-1",), body=_body("- **Blocked by:** none", "Conflicts with: P09-1")),
)


def _stage_linear(drafts=LINEAR, client=None, **kwargs) -> PublishManifest:
    kwargs.setdefault("authorization", _auth(tracker="linear"))
    kwargs.setdefault("intake_states", LINEAR_STATES)
    return stage_publish("init", drafts, LINEAR_CONFIGS, client or FakeLinearTracker(), **kwargs)


def test_linear_stage_wires_native_blockers_verifies_and_activates_only_batch() -> None:
    fake = FakeLinearTracker()
    manifest = _stage_linear(client=fake)

    ids = {tid: entry.external_id for tid, entry in manifest.entries.items()}
    assert ids == {"P09-1": "APP-1", "b": "LIB-1", "c": "APP-2", "d": "APP-3"}
    stored = {tid: fake.tickets[key] for tid, key in ids.items()}
    assert "Depends on: APP-1, LIB-1\n" in stored["c"].body
    assert "- **Depends on:** none\nConflicts with: APP-1\n" in stored["d"].body
    assert "Depends on: ENG-77\n" in stored["P09-1"].body
    for ticket in stored.values():
        assert parse_gate_lines(ticket.body, ticket.repo).blocked_by == frozenset()
    assert stored["P09-1"].linear_blocked_by == (("ENG-77", "started"),)
    assert stored["c"].linear_blocked_by == (("APP-1", "backlog"), ("LIB-1", "backlog"))
    assert stored["d"].linear_blocked_by == ()
    assert manifest.entries["c"].dependencies == (Ref("linear", APP, "APP-1"), Ref("linear", LIB, "LIB-1"))

    phase = {"permissions": -1, "find": 0, "create": 0, "update": 1, "block": 2, "read": 3, "activate": 4}
    phases = [phase[kind] for kind, _, _ in fake.calls]
    assert phases == sorted(phases)
    assert [call[:2] for call in fake.calls[:2]] == [("permissions", APP), ("permissions", LIB)]
    assert sorted(fake.kinds("block")) == ["APP-1", "APP-2", "APP-2"]
    assert manifest.activated == manifest.plan.batch
    assert set(manifest.activated) in ({"P09-1", "b"}, {"b", "d"})
    for tid, entry in manifest.entries.items():
        assert entry.readback_verified
        assert entry.activated is stored[tid].active is (tid in manifest.activated)
        assert stored[tid].state == ("Todo" if tid in manifest.activated else "Backlog")
    assert stored["c"].linear_blocked_by == (("APP-1", "backlog"), ("LIB-1", "backlog"))
    assert stored["P09-1"].labels == ("factory:hold",)


def _linear_edit(key, change):
    return lambda stored: change(stored) if stored.external_id == key else stored


def _linear_body(key, old, new):
    def change(stored):
        assert old in stored.body
        return replace(stored, body=stored.body.replace(old, new))

    return _linear_edit(key, change)


def _blockers(key, blockers):
    return _linear_edit(key, lambda stored: replace(stored, linear_blocked_by=blockers))


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        (_blockers("APP-2", (("APP-1", "backlog"),)), "native blockers are APP-1, expected APP-1, LIB-1"),
        (
            _blockers("APP-2", (("APP-1", "backlog"), ("LIB-1", "backlog"), ("ENG-9", "started"))),
            "native blockers are APP-1, LIB-1, ENG-9",
        ),
        (_blockers("APP-1", (("ENG-77", "canceled"),)), "native blocker ENG-77 is canceled"),
        (_blockers("APP-2", (("APP-1", "completed"), ("LIB-1", "backlog"))), "native blocker APP-1 is completed"),
        (_blockers("APP-2", (("APP-1", "backlog"), ("LIB-1", "backlog"), ("APP-1", "backlog"))), "native blockers"),
        (_linear_body("APP-2", "APP-1, LIB-1", "#101, LIB-1"), "Linear gate lines name GitHub refs #101"),
        (_linear_body("APP-3", "Conflicts with: APP-1", "Conflicts with: org/app#101"), "GitHub refs #101"),
        (_linear_body("APP-2", "APP-1, LIB-1", "P09-1, LIB-1"), "gate line names unresolved P09-1"),
        (_linear_body("APP-2", "APP-1, LIB-1", "LIB-1"), "stored Linear Depends on line names LIB-1, manifest has APP-1, LIB-1"),
        (_linear_body("APP-1", "Risk: high", "Risk: low"), "stored Risk is low"),
        (_linear_body("APP-2", "init:c", "init:x"), "program key is init:x"),
        (_linear_edit("APP-1", lambda stored: replace(stored, labels=())), "dropped factory:hold"),
        (_linear_edit("APP-2", lambda stored: replace(stored, state="Todo")), "'Todo', active=False"),
        (_linear_edit("APP-2", lambda stored: replace(stored, active=True)), "active=True"),
        (_linear_edit("APP-2", lambda stored: replace(stored, state="Done")), "'Done'"),
    ],
)
def test_linear_readback_mismatch_halts_before_any_activation(tamper, message) -> None:
    fake = FakeLinearTracker(tamper)
    with pytest.raises(ReadbackMismatchError, match=re.escape(message)) as caught:
        _stage_linear(client=fake)
    assert fake.kinds("activate") == []
    _assert_retained_halt(caught.value, {"P09-1": "APP-1", "b": "LIB-1", "c": "APP-2", "d": "APP-3"})


class _NoBlocks:
    def create_ticket(self, *args, **kwargs):
        raise AssertionError("wrote a ticket")


@pytest.mark.parametrize(
    ("drafts", "kwargs", "message"),
    [
        (LINEAR, {"intake_states": None}, "repo org/app has no Linear intake state"),
        (LINEAR, {"intake_states": {APP: "Todo", LIB: " "}}, "repo org/lib has no Linear intake state"),
        (LINEAR, {"intake_labels": {APP: "factory:ready"}}, "intake_labels are GitHub labels"),
        (LINEAR, {"client": _NoBlocks()}, "no add_linear_blocker"),
        ((_staged("a", "a.py", body=_body("Depends on: #77")),), {}, "Linear draft names GitHub refs #77"),
        (
            (_staged("a", "a.py", body=_body("Depends on: https://github.com/org/app/issues/7")),),
            {},
            "GitHub refs #7",
        ),
        (
            (_staged("P09-1", "a.py"), _staged("b", "b.py", depends_on=("P09-1",), body=_body("<!-- n --> Depends on: P09-1"))),
            {},
            "b: gate line the publisher cannot rewrite names P09-1",
        ),
        (
            (_staged("P09-1", "a.py"), _staged("b", "b.py", body=_body("Depends on: P09-1"))),
            {},
            "b: Depends on line names P09-1, graph has none",
        ),
        ((_staged("a", "a.py", body=_body("Conflicts with: ENG-77")),), {}, "a: Conflicts with line names ENG-77"),
        (
            (
                _staged("P09-1", "a.py"),
                _staged("b", "b.py", conflicts_with=("P09-1",), body=_body("Conflicts with: P09-1, OPS-8")),
            ),
            {},
            "b: Conflicts with line names OPS-8",
        ),
    ],
)
def test_linear_preflight_refuses_before_any_tracker_write(drafts, kwargs, message) -> None:
    fake = kwargs.pop("client", None) or FakeLinearTracker()
    with pytest.raises(PublishError, match=re.escape(message)):
        _stage_linear(drafts, fake, **kwargs)
    assert getattr(fake, "calls", []) == []


def test_github_initiative_refuses_linear_intake_states() -> None:
    fake = FakeGitHubTracker()
    with pytest.raises(PublishError, match="intake_states are Linear workflow states"):
        _stage((_staged("a", "a.py"),), fake, intake_states={APP: "Todo"})
    assert fake.calls == []


def test_linear_activation_must_land_in_intake_state_with_blockers_intact() -> None:
    drafts = (_staged("a", "a.py", body=_body("Depends on: ENG-77")),)
    manifest = _stage_linear(drafts, intake_states={APP: "Triage queue"})
    assert manifest.activated == ("a",)

    fake = FakeLinearTracker()
    fake.landed_state = "In Progress"
    with pytest.raises(ReadbackMismatchError, match="not intake state 'Todo'"):
        _stage_linear(drafts, fake)

    class DropsBlockers(FakeLinearTracker):
        def activate_ticket(self, repo, external_id, *, state):
            return replace(super().activate_ticket(repo, external_id, state=state), linear_blocked_by=())

    with pytest.raises(ReadbackMismatchError, match="activation changed the stored ticket"):
        _stage_linear(drafts, DropsBlockers())


def test_linear_draft_id_equal_to_its_assigned_key_verifies() -> None:
    fake = FakeLinearTracker()
    manifest = _stage_linear((_staged("APP-1", "a.py"), _staged("b", "b.py", depends_on=("APP-1",))), fake)
    assert {tid: entry.external_id for tid, entry in manifest.entries.items()} == {"APP-1": "APP-1", "b": "APP-2"}
    assert "Depends on: APP-1\n" in fake.tickets["APP-2"].body
    assert fake.tickets["APP-2"].linear_blocked_by == (("APP-1", "backlog"),)
    assert manifest.activated == ("APP-1",)


def test_linear_activation_accepts_reordered_native_blockers() -> None:
    reverse = lambda stored: replace(stored, linear_blocked_by=stored.linear_blocked_by[::-1])
    fake = FakeLinearTracker(reverse, external={"OPS-8": "started"})
    drafts = (_staged("a", "a.py", body=_body("Depends on: ENG-77, OPS-8")), _staged("b", "b.py"))
    assert _stage_linear(drafts, fake).activated == ("a", "b")

    class ChangesBlockerStatus(FakeLinearTracker):
        def activate_ticket(self, repo, external_id, *, state):
            stored = super().activate_ticket(repo, external_id, state=state)
            return replace(stored, linear_blocked_by=tuple((key, "canceled") for key, _ in stored.linear_blocked_by))

    with pytest.raises(ReadbackMismatchError, match="activation changed the stored ticket"):
        _stage_linear(drafts, ChangesBlockerStatus(external={"OPS-8": "started"}))


class _AmbiguousMixin:
    def __init__(self, outcomes=(), *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._outcomes = iter(outcomes)

    def create_ticket(self, repo, *, title, body, labels=(), program_key):
        outcome = next(self._outcomes, "ok")
        if outcome == "unlanded":
            self.calls.append(("create", repo, "ambiguous"))
            raise AmbiguousCreateError(f"create for {program_key} timed out before landing")
        stored = super().create_ticket(repo, title=title, body=body, labels=labels, program_key=program_key)
        if outcome == "landed":
            raise AmbiguousCreateError(f"create for {program_key} timed out after landing")
        if outcome == "duplicate":
            super().create_ticket(repo, title=title, body=body, labels=labels, program_key=program_key)
            raise AmbiguousCreateError(f"create for {program_key} landed twice")
        return stored


class AmbiguousTracker(_AmbiguousMixin, FakeGitHubTracker):
    pass


class AmbiguousLinearTracker(_AmbiguousMixin, FakeLinearTracker):
    pass


@pytest.mark.parametrize(
    ("tracker", "expected_id"),
    [
        ("github", "101"),
        ("linear", "APP-1"),
    ],
)
def test_ambiguous_create_that_landed_is_adopted_not_retried(tracker: str, expected_id: str) -> None:
    drafts = (_staged("a", "lib/a.py"),)
    if tracker == "github":
        fake = AmbiguousTracker(("landed",))
        manifest = _stage(drafts, fake)
    else:
        fake = AmbiguousLinearTracker(("landed",))
        manifest = _stage_linear(drafts, fake)

    assert len(fake.kinds("create")) == 1
    assert len(fake.tickets) == 1
    assert manifest.entries["a"].external_id == expected_id
    assert manifest.activated == ("a",)


@pytest.mark.parametrize(
    ("tracker", "expected_id"),
    [
        ("github", "101"),
        ("linear", "APP-1"),
    ],
)
def test_ambiguous_create_that_did_not_land_is_retried_once(tracker: str, expected_id: str) -> None:
    drafts = (_staged("a", "lib/a.py"),)
    if tracker == "github":
        fake = AmbiguousTracker(("unlanded", "ok"))
        manifest = _stage(drafts, fake)
    else:
        fake = AmbiguousLinearTracker(("unlanded", "ok"))
        manifest = _stage_linear(drafts, fake)

    assert len(fake.kinds("create")) == 2
    assert len(fake.tickets) == 1
    assert manifest.entries["a"].external_id == expected_id
    assert manifest.activated == ("a",)


@pytest.mark.parametrize(
    ("outcomes", "should_adopt"),
    [
        (("unlanded", "landed"), True),
        (("unlanded", "unlanded"), False),
    ],
)
def test_repeated_ambiguity_reconciles_then_halts_if_still_absent(outcomes, should_adopt: bool) -> None:
    fake = AmbiguousTracker(outcomes)
    drafts = (_staged("a", "lib/a.py"),)
    if should_adopt:
        manifest = _stage(drafts, fake)
        assert len(fake.kinds("create")) == 2
        assert len(fake.tickets) == 1
        assert manifest.entries["a"].external_id == "101"
        assert manifest.activated == ("a",)
    else:
        with pytest.raises(ReadbackMismatchError, match="stayed ambiguous after one retry") as caught:
            _stage(drafts, fake)
        assert len(fake.kinds("create")) == 2
        assert fake.kinds("activate") == []
        assert caught.value.manifest.halted
        assert caught.value.manifest.activated == ()


@pytest.mark.parametrize("seeded", [True, False])
def test_duplicate_program_key_halts_before_any_activation(seeded: bool) -> None:
    drafts = (_staged("a", "lib/a.py"), _staged("b", "lib/b.py"))
    if seeded:
        fake = FakeGitHubTracker()
        keyed = _body() + "\n\n" + program_key_marker("init:a") + "\n"
        fake.tickets[APP, "101"] = StoredTicket(APP, "101", "feat: ship a", keyed)
        fake.tickets[APP, "102"] = StoredTicket(APP, "102", "feat: ship a", keyed)
    else:
        fake = AmbiguousTracker(("duplicate",))

    with pytest.raises(ReadbackMismatchError, match=re.escape("program key init:a matches org/app#101, #102")) as caught:
        _stage(drafts, fake)
    assert fake.kinds("activate") == []
    assert caught.value.manifest.halted
    assert caught.value.manifest.activated == ()


def test_existing_ticket_for_program_key_is_adopted_on_rerun() -> None:
    fake = FakeGitHubTracker()
    keyed = _body() + "\n\n" + program_key_marker("init:a") + "\n"
    fake.tickets[APP, "55"] = StoredTicket(APP, "55", "feat: ship a", keyed)
    drafts = (_staged("a", "lib/a.py"), _staged("b", "lib/b.py", depends_on=("a",), body=_body("Depends on: a")))

    manifest = _stage(drafts, fake)
    assert fake.kinds("create") == [(APP, "101")]
    assert manifest.entries["a"].external_id == "55"
    assert manifest.entries["b"].external_id == "101"
    assert "Depends on: #55\n" in fake.tickets[APP, "101"].body
    assert manifest.activated == ("a",)

    fake.calls.clear()
    with pytest.raises(ReadbackMismatchError, match="active=True before activation") as caught:
        _stage(drafts, fake)
    assert fake.kinds("create") == []
    assert fake.kinds("activate") == []
    assert caught.value.manifest.halted
    assert caught.value.manifest.activated == ()


@pytest.mark.parametrize(
    ("bad_ticket", "message"),
    [
        (StoredTicket(LIB, "201", "feat: ship a", _body() + "\n\n" + program_key_marker("init:a") + "\n"), "expected repo org/app"),
        (StoredTicket(APP, "101", "feat: ship a", _body()), "program key None, expected init:a"),
        (
            StoredTicket(
                APP,
                "101",
                "feat: ship a",
                _body() + "\n\n" + program_key_marker("init:a") + "\n" + program_key_marker("init:b") + "\n",
            ),
            "2 program key markers",
        ),
    ],
)
def test_adopted_ticket_boundary_mismatch_halts_before_activation(bad_ticket: StoredTicket, message: str) -> None:
    class BadLookupTracker(FakeGitHubTracker):
        def find_by_program_key(self, repo, program_key):
            self.calls.append(("find", repo, program_key))
            return [bad_ticket]

    fake = BadLookupTracker()
    with pytest.raises(ReadbackMismatchError, match=re.escape(message)) as caught:
        _stage((_staged("a", "lib/a.py"),), fake)
    assert fake.kinds("create") == []
    assert fake.kinds("activate") == []
    assert caught.value.manifest.halted
    assert caught.value.manifest.activated == ()


def test_non_ambiguous_create_error_propagates_without_retry() -> None:
    class HardFailTracker(FakeGitHubTracker):
        def create_ticket(self, repo, *, title, body, labels=(), program_key):
            self.calls.append(("create", repo, "fail"))
            raise RuntimeError("403 forbidden")

    fake = HardFailTracker()
    with pytest.raises(RuntimeError, match="403 forbidden"):
        _stage((_staged("a", "lib/a.py"),), fake)
    assert len(fake.kinds("create")) == 1
    assert fake.kinds("activate") == []


def _run(tracker: str, fake=None, drafts=None, **kwargs):
    if tracker == "github":
        return _stage(drafts or STAGED, fake, **kwargs)
    return _stage_linear(drafts or LINEAR, fake, **kwargs)


def _fake(tracker: str, **kwargs):
    return FakeGitHubTracker(**kwargs) if tracker == "github" else FakeLinearTracker(**kwargs)


def _deny(fake, method: str, nth: int):
    real = getattr(fake, method)
    seen = 0

    def denied(repo, *args, **kwargs):
        nonlocal seen
        seen += 1
        if seen == nth:
            raise TrackerPermissionError(f"{method} forbidden in {repo}")
        return real(repo, *args, **kwargs)

    setattr(fake, method, denied)
    return fake


@pytest.mark.parametrize("tracker", ["github", "linear"])
def test_missing_permissions_halts_before_any_tracker_write(tracker: str) -> None:
    fake = _fake(tracker, denied=(LIB,))
    with pytest.raises(PublishHalted, match="missing tracker permission: cannot write issues in org/lib") as caught:
        _run(tracker, fake)
    assert not isinstance(caught.value, ReadbackMismatchError)
    assert [kind for kind, _, _ in fake.calls] == ["permissions", "permissions"]
    assert fake.tickets == {}
    _assert_retained_halt(caught.value, {})


@pytest.mark.parametrize(
    ("tracker", "method", "nth", "ids"),
    [
        ("github", "create_ticket", 3, {"a": "101", "b": "201"}),
        ("github", "update_ticket", 1, {"a": "101", "b": "201", "c": "102", "d": "103"}),
        ("github", "read_ticket", 2, {"a": "101", "b": "201", "c": "102", "d": "103"}),
        ("linear", "create_ticket", 2, {"P09-1": "APP-1"}),
        ("linear", "add_linear_blocker", 2, {"P09-1": "APP-1", "b": "LIB-1", "c": "APP-2", "d": "APP-3"}),
    ],
)
def test_permission_error_mid_publish_retains_created_entries(tracker, method, nth, ids) -> None:
    fake = _deny(_fake(tracker), method, nth)
    with pytest.raises(PublishHalted, match=f"{method} forbidden") as caught:
        _run(tracker, fake)
    assert fake.kinds("activate") == []
    _assert_retained_halt(caught.value, ids)
    assert len(fake.tickets) == len(ids)


@pytest.mark.parametrize("tracker", ["github", "linear"])
def test_permission_error_on_second_activation_keeps_the_first(tracker: str) -> None:
    fake = _deny(_fake(tracker), "activate_ticket", 2)
    with pytest.raises(PublishHalted, match="activate_ticket forbidden") as caught:
        _run(tracker, fake)
    manifest = caught.value.manifest
    first = manifest.plan.batch[0]
    assert len(fake.kinds("activate")) == 1
    assert all(entry.readback_verified for entry in manifest.entries.values())
    assert [tid for tid, entry in manifest.entries.items() if entry.activated] == [first]
    _assert_retained_halt(caught.value, {tid: e.external_id for tid, e in manifest.entries.items()}, (first,))


def test_activation_mismatch_on_second_ticket_keeps_the_first_activation() -> None:
    class ChangesSecondBody(FakeGitHubTracker):
        def activate_ticket(self, repo, external_id, *, label):
            stored = super().activate_ticket(repo, external_id, label=label)
            return replace(stored, body="edited") if len(self.kinds("activate")) == 2 else stored

    fake = ChangesSecondBody()
    with pytest.raises(ReadbackMismatchError, match="activation changed the stored ticket") as caught:
        _stage(client=fake)
    first = caught.value.manifest.plan.batch[0]
    _assert_retained_halt(caught.value, {"a": "101", "b": "201", "c": "102", "d": "103"}, (first,))


def test_unexpected_error_during_permission_check_propagates() -> None:
    class Broken(FakeGitHubTracker):
        def check_permissions(self, repo):
            raise RuntimeError("tracker down")

    with pytest.raises(RuntimeError, match="tracker down"):
        _stage(client=Broken())


def _halted_github():
    with pytest.raises(ReadbackMismatchError) as caught:
        _stage(client=FakeGitHubTracker(_body_edit("c", "#101", "#999")))
    return caught.value.manifest


def _halted_linear():
    with pytest.raises(ReadbackMismatchError) as caught:
        _stage_linear(client=FakeLinearTracker(_linear_body("APP-1", "Risk: high", "Risk: low")))
    return caught.value.manifest


@pytest.mark.parametrize(
    "build",
    [lambda: _stage(), lambda: _stage_linear(), _halted_github, _halted_linear],
    ids=["github-complete", "linear-complete", "github-halted", "linear-halted"],
)
def test_manifest_json_round_trip(build) -> None:
    manifest = build()
    restored = _round_trip(manifest)
    assert restored == manifest
    assert restored.to_dict() == manifest.to_dict()
    assert restored.plan.blocked["c"].open_blockers
    assert restored.plan.protected_review
    for mapping in (restored.entries, restored.plan.blocked, restored.plan.held, restored.plan.protected_review):
        assert isinstance(mapping, MappingProxyType)
    with pytest.raises(TypeError):
        restored.entries["x"] = restored.entries["c"]


def _mutate(path: tuple, value=None, delete: bool = False):
    def change(data):
        *parents, last = path
        target = data
        for key in parents:
            target = target[key]
        if delete:
            del target[last]
        else:
            target[last] = value
        return data

    return change


def _set_activated(data):
    data["entries"]["c"]["activated"] = True
    return data


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda data: [data], "manifest must be an object"),
        (_mutate(("version",), 2), "version must be 1"),
        (_mutate(("version",), True), "version must be 1"),
        (_mutate(("version",), delete=True), "manifest is missing version"),
        (_mutate(("surprise",), 1), "unknown keys surprise"),
        (_mutate(("plan", "explored"), True), "explored must be a non-negative integer"),
        (_mutate(("plan", "explored"), -1), "explored must be a non-negative integer"),
        (_mutate(("plan", "batch"), "a"), "plan.batch must be a list"),
        (_mutate(("plan", "batch", 0), " a"), "plan.batch[0] must be a nonempty stripped string"),
        (_mutate(("plan", "optimality"), "best"), "optimality must be"),
        (_mutate(("plan", "initiative_id"), "other"), "plan.initiative_id 'other'"),
        (_mutate(("plan", "tracker"), "linear"), "plan.tracker 'linear'"),
        (_mutate(("tracker",), "jira"), "tracker must be one of"),
        (_mutate(("plan", "blocked", "c", "attention"), ""), "attention must be a nonempty stripped string"),
        (_mutate(("plan", "blocked", "c", "open_blockers", 0), ["linear", "org/app"]), "must be [tracker, repo, key]"),
        (_mutate(("plan", "held", "x"), {"reason": "r"}), "plan.held[x] is missing attention, open_blockers"),
        (_mutate(("halted",), 1), "halted must be true or false"),
        (_mutate(("halted",), True), "halted=True needs a halt_reason"),
        (_mutate(("halt_reason",), "stopped"), "halted=False needs no halt_reason"),
        (_mutate(("entries", "c", "ticket_id"), "d"), "entries[c].ticket_id is 'd'"),
        (_mutate(("entries", "c", "program_key"), "init:d"), "program_key init:d is not init:c"),
        (_mutate(("entries", "c", "external_id"), 102), "external_id must be a nonempty stripped string"),
        (_mutate(("entries", "c", "readback_verified"), "yes"), "readback_verified must be true or false"),
        (_mutate(("entries", "c", "dependencies", 0, 0), "linear"), "is a linear ref in a github manifest"),
        (_mutate(("entries", "c", "conflicts"), [["github", "org/app"]]), "must be [tracker, repo, key]"),
        (_mutate(("entries", "c", "repo"), None), "entries[c].repo must be a nonempty stripped string"),
        (_mutate(("entries", "c", "protected_reasons"), "Risk: high"), "protected_reasons must be a list"),
        (_mutate(("entries",), []), "entries must be an object"),
        (_mutate(("activated",), ["a", "a"]), "activated repeats a ticket"),
        (_mutate(("activated",), ["a"]), "disagrees with the entries marked activated"),
        (_set_activated, "disagrees with the entries marked activated"),
    ],
)
def test_manifest_from_dict_rejects_malformed(change, message) -> None:
    data = change(copy.deepcopy(_stage().to_dict()))
    with pytest.raises(PublishError, match=re.escape(message)):
        PublishManifest.from_dict(data)


@pytest.mark.parametrize("tracker", ["github", "linear"])
@pytest.mark.parametrize("message", ["activate_ticket forbidden in org/app\n", "", " \t"])
def test_permission_halt_reason_round_trips_whatever_the_error_text(tracker: str, message: str) -> None:
    fake = _fake(tracker)
    real = fake.activate_ticket

    def denied(repo, external_id, **kwargs):
        if fake.kinds("activate"):
            raise TrackerPermissionError(message)
        return real(repo, external_id, **kwargs)

    fake.activate_ticket = denied
    with pytest.raises(PublishHalted) as caught:
        _run(tracker, fake)
    manifest = caught.value.manifest
    assert manifest.halt_reason.startswith("missing tracker permission: ")
    ids = {tid: entry.external_id for tid, entry in manifest.entries.items()}
    _assert_retained_halt(caught.value, ids, (manifest.plan.batch[0],))


@pytest.mark.parametrize(
    ("tracker", "outcomes", "method", "nth", "pending"),
    [
        ("github", ("landed",), "find_by_program_key", 2, "a"),
        ("github", ("unlanded",), "create_ticket", 2, "a"),
        ("linear", ("landed",), "find_by_program_key", 2, "P09-1"),
    ],
)
def test_permission_halt_after_ambiguous_create_retains_the_pending_ticket(
    tracker, outcomes, method, nth, pending
) -> None:
    fake = AmbiguousTracker(outcomes) if tracker == "github" else AmbiguousLinearTracker(outcomes)
    with pytest.raises(PublishHalted, match=f"{method} forbidden") as caught:
        _run(tracker, _deny(fake, method, nth))
    _assert_retained_halt(caught.value, {pending: None})
    entry = caught.value.manifest.entries[pending]
    assert entry.program_key == f"init:{pending}" and not entry.readback_verified


def test_lookup_denied_before_any_create_retains_no_entry() -> None:
    with pytest.raises(PublishHalted, match="find_by_program_key forbidden") as caught:
        _stage(client=_deny(AmbiguousTracker(("landed",)), "find_by_program_key", 1))
    _assert_retained_halt(caught.value, {})


def test_create_that_stays_ambiguous_retains_the_pending_ticket() -> None:
    with pytest.raises(ReadbackMismatchError, match="stayed ambiguous") as caught:
        _stage(client=AmbiguousTracker(("unlanded", "unlanded")))
    _assert_retained_halt(caught.value, {"a": None})


def _lagging_find(fake) -> None:
    def find(repo, program_key):
        fake.calls.append(("find", repo, program_key))
        return []

    fake.find_by_program_key = find


def _tampered_halt(tracker: str):
    if tracker == "github":
        fake = FakeGitHubTracker(_body_edit("c", "#101", "#999"))
    else:
        fake = FakeLinearTracker(_linear_body("APP-1", "Risk: high", "Risk: low"))
    with pytest.raises(ReadbackMismatchError) as caught:
        _run(tracker, fake)
    return fake, _round_trip(caught.value.manifest)


@pytest.mark.parametrize("tracker", ["github", "linear"])
def test_resume_after_readback_mismatch_is_duplicate_free(tracker: str) -> None:
    fake, halted = _tampered_halt(tracker)
    tickets_before = len(fake.tickets)
    fake.tamper = lambda stored: stored
    _lagging_find(fake)
    fake.calls.clear()

    manifest = _run(tracker, fake, resume_manifest=halted)
    assert not manifest.halted
    assert manifest.halt_reason is None
    assert manifest.activated == manifest.plan.batch
    assert fake.kinds("create") == []
    assert fake.kinds("find") == []
    assert fake.kinds("update") == []
    if tracker == "linear":
        assert fake.kinds("block") == []
    assert len(fake.tickets) == tickets_before
    assert all(entry.readback_verified for entry in manifest.entries.values())


@pytest.mark.parametrize("tracker", ["github", "linear"])
def test_resume_after_permission_halt_is_duplicate_free(tracker: str) -> None:
    fake = _fake(tracker, denied=(LIB,))
    with pytest.raises(PublishHalted) as caught:
        _run(tracker, fake)
    upfront = _round_trip(caught.value.manifest)

    fake.denied = frozenset()
    fake.calls.clear()
    manifest = _run(tracker, fake, resume_manifest=upfront)
    assert not manifest.halted
    assert manifest.activated == manifest.plan.batch
    assert len(fake.tickets) == 4

    nth = 3 if tracker == "github" else 2
    partial = _fake(tracker)
    orig_create = partial.create_ticket
    _deny(partial, "create_ticket", nth)
    with pytest.raises(PublishHalted) as mid_caught:
        _run(tracker, partial)
    mid_manifest = _round_trip(mid_caught.value.manifest)
    expected_ids = {tid: entry.external_id for tid, entry in mid_manifest.entries.items()}

    partial.denied = frozenset((LIB,))
    with pytest.raises(PublishHalted) as denied_again:
        _run(tracker, partial, resume_manifest=mid_manifest)
    _assert_retained_halt(denied_again.value, expected_ids)

    partial.denied = frozenset()
    partial.create_ticket = orig_create
    _lagging_find(partial)
    partial.calls.clear()
    resumed = _run(tracker, partial, resume_manifest=mid_manifest)
    assert not resumed.halted
    assert resumed.activated == resumed.plan.batch
    assert len(partial.tickets) == 4
    assert len(partial.kinds("create")) == 4 - len(expected_ids)


@pytest.mark.parametrize("tracker", ["github", "linear"])
def test_resume_skips_already_activated_entries(tracker: str) -> None:
    fake = _fake(tracker)
    orig_activate = fake.activate_ticket
    _deny(fake, "activate_ticket", 2)
    with pytest.raises(PublishHalted) as caught:
        _run(tracker, fake)
    halted = _round_trip(caught.value.manifest)
    first = halted.plan.batch[0]
    tickets_before = len(fake.tickets)

    fake.activate_ticket = orig_activate
    _lagging_find(fake)
    fake.calls.clear()
    manifest = _run(tracker, fake, resume_manifest=halted)
    assert not manifest.halted
    assert manifest.activated == manifest.plan.batch
    assert fake.kinds("create") == []
    assert fake.kinds("find") == []
    assert fake.kinds("update") == []
    if tracker == "linear":
        assert fake.kinds("block") == []
    assert len(fake.kinds("activate")) == len(manifest.plan.batch) - 1
    first_id = halted.entries[first].external_id
    activated_ids = [item[1] if tracker == "github" else item for item in fake.kinds("activate")]
    assert first_id not in activated_ids
    assert len(fake.tickets) == tickets_before


def test_resume_halts_when_an_activated_ticket_is_no_longer_live() -> None:
    fake = FakeGitHubTracker()
    orig_activate = fake.activate_ticket
    _deny(fake, "activate_ticket", 2)
    with pytest.raises(PublishHalted) as caught:
        _stage(client=fake)
    halted = _round_trip(caught.value.manifest)
    first = halted.plan.batch[0]
    first_entry = halted.entries[first]
    ids = {tid: entry.external_id for tid, entry in halted.entries.items()}

    fake.activate_ticket = orig_activate
    fake.tickets[first_entry.repo, first_entry.external_id] = replace(
        fake.tickets[first_entry.repo, first_entry.external_id], active=False
    )
    fake.calls.clear()
    with pytest.raises(ReadbackMismatchError, match="no longer active") as dead:
        _stage(client=fake, resume_manifest=halted)
    assert fake.kinds("activate") == []
    assert fake.kinds("update") == []
    _assert_retained_halt(dead.value, ids, (first,))

    fake.tickets[first_entry.repo, first_entry.external_id] = replace(
        fake.tickets[first_entry.repo, first_entry.external_id],
        active=True,
        body=fake.tickets[first_entry.repo, first_entry.external_id].body + "\nextra\n",
    )
    fake.calls.clear()
    with pytest.raises(ReadbackMismatchError, match="activated ticket body differs") as drifted:
        _stage(client=fake, resume_manifest=halted)
    assert fake.kinds("update") == []
    assert fake.kinds("activate") == []
    _assert_retained_halt(drifted.value, ids, (first,))


def test_resume_entry_with_wrong_stored_key_halts() -> None:
    fake, halted = _tampered_halt("github")
    fake.tamper = lambda stored: stored
    ticket_c = fake.tickets[APP, "102"]
    fake.tickets[APP, "102"] = replace(ticket_c, body=ticket_c.body.replace("init:c", "init:other"))
    fake.calls.clear()

    with pytest.raises(ReadbackMismatchError, match="program key init:other, expected init:c") as caught:
        _stage(client=fake, resume_manifest=halted)
    assert fake.kinds("create") == []
    assert fake.kinds("update") == []
    assert fake.kinds("activate") == []
    _assert_retained_halt(caught.value, {"a": "101", "b": "201", "c": "102", "d": "103"})


def _foreign_manifest(kind: str) -> PublishManifest:
    base = _halted_github()
    if kind == "initiative":
        return replace(base, initiative_id="other")
    if kind == "tracker":
        return _halted_linear()
    if kind == "unknown-ticket":
        entries = dict(base.entries)
        entries["ghost"] = ManifestEntry("ghost", APP, "init:ghost", external_id="999")
        return replace(base, entries=MappingProxyType(entries))
    if kind == "repo":
        entries = dict(base.entries)
        entries["a"] = replace(entries["a"], repo=LIB)
        return replace(base, entries=MappingProxyType(entries))
    if kind == "program-key":
        entries = dict(base.entries)
        entries["a"] = replace(entries["a"], program_key="init:wrong")
        return replace(base, entries=MappingProxyType(entries))
    if kind == "activated-without-id":
        entries = dict(base.entries)
        entries["a"] = replace(entries["a"], external_id=None, readback_verified=True, activated=True)
        return replace(base, entries=MappingProxyType(entries), activated=("a",))
    if kind == "activated-unverified":
        entries = dict(base.entries)
        entries["a"] = replace(entries["a"], readback_verified=False, activated=True)
        return replace(base, entries=MappingProxyType(entries), activated=("a",))
    if kind == "duplicate-external-id":
        entries = dict(base.entries)
        entries["c"] = replace(entries["c"], external_id=entries["a"].external_id)
        return replace(base, entries=MappingProxyType(entries))
    raise AssertionError(kind)


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("initiative", "initiative other"),
        ("tracker", "tracker linear"),
        ("unknown-ticket", "unknown ticket ghost"),
        ("repo", "repo is org/lib"),
        ("program-key", "program key is init:wrong"),
        ("activated-without-id", "needs an external_id and readback_verified"),
        ("activated-unverified", "needs an external_id and readback_verified"),
        ("duplicate-external-id", "shares external_id 101"),
    ],
)
def test_resume_refuses_foreign_manifest(kind: str, message: str) -> None:
    fake = FakeGitHubTracker()
    with pytest.raises(PublishError, match=re.escape(message)):
        _stage(client=fake, resume_manifest=_foreign_manifest(kind))
    assert fake.calls == []


def test_resume_pending_entry_is_adopted_by_lookup() -> None:
    fake = AmbiguousTracker(("landed",))
    orig_find = fake.find_by_program_key
    with pytest.raises(PublishHalted) as caught:
        _stage(client=_deny(fake, "find_by_program_key", 2))
    pending = _round_trip(caught.value.manifest)
    assert pending.entries["a"].external_id is None
    assert (APP, "101") in fake.tickets

    fake.find_by_program_key = orig_find
    fake.calls.clear()
    manifest = _stage(client=fake, resume_manifest=pending)
    assert not manifest.halted
    assert manifest.entries["a"].external_id == "101"
    assert len(fake.kinds("create")) == 3
    assert len(fake.tickets) == 4
    assert manifest.activated == manifest.plan.batch

    unlanded = AmbiguousTracker(("unlanded", "unlanded"))
    with pytest.raises(ReadbackMismatchError) as stalled:
        _stage(client=unlanded)
    pending_unlanded = _round_trip(stalled.value.manifest)
    assert pending_unlanded.entries["a"].external_id is None
    _lagging_find(unlanded)
    unlanded.calls.clear()
    created_once = _stage(client=unlanded, resume_manifest=pending_unlanded)
    assert not created_once.halted
    assert len(unlanded.kinds("create")) == 4
    assert len(unlanded.tickets) == 4
    assert created_once.activated == created_once.plan.batch


def test_resume_rejects_incompatible_replan_with_prior_activation() -> None:
    drafts = (
        DraftTicket(Ticket("a", APP), title="feat: a", body=_body()),
        DraftTicket(Ticket("b", APP, conflicts_with=("a",)), title="feat: b", body=_body("Conflicts with: a")),
    )
    configs = {APP: _config("github")}
    fake = FakeGitHubTracker()
    first = stage_publish(
        "init",
        drafts,
        configs,
        fake,
        authorization=_auth(tracker="github"),
        blocked=("a",),
    )
    assert first.activated == ("b",)
    fake.calls.clear()

    with pytest.raises(PublishError, match="already activated b"):
        stage_publish(
            "init",
            drafts,
            configs,
            fake,
            authorization=_auth(tracker="github"),
            resume_manifest=_round_trip(first),
        )
    assert fake.calls == []


@pytest.mark.parametrize("tracker", ["github", "linear"])
def test_resume_verifies_existing_ids_before_creating_new_drafts(tracker: str) -> None:
    draft_b = DraftTicket(Ticket("b", APP), title="feat: b", body=_body())
    draft_a = DraftTicket(Ticket("a", APP), title="feat: a", body=_body())
    configs = {APP: _config(tracker)}
    kwargs: dict[str, object] = {"intake_states": {APP: "Todo"}} if tracker == "linear" else {}

    fake = _fake(tracker)
    first = stage_publish(
        "init",
        (draft_b,),
        configs,
        fake,
        authorization=_auth(tracker=tracker),
        **kwargs,
    )
    b_id = first.entries["b"].external_id
    assert b_id is not None

    class MissingStoreTracker(type(fake)):
        def read_ticket(self, repo, external_id):
            self.calls.append(("read", repo, external_id))
            raise PublishError(f"ticket {repo}#{external_id} not found in tracker store")

    missing = MissingStoreTracker()
    with pytest.raises(PublishHalted, match="not found in tracker store") as caught:
        stage_publish(
            "init",
            (draft_a, draft_b),
            configs,
            missing,
            authorization=_auth(tracker=tracker),
            resume_manifest=_round_trip(first),
            **kwargs,
        )
    assert missing.kinds("create") == []
    assert missing.tickets == {}
    assert "a" not in caught.value.manifest.entries
    assert caught.value.manifest.entries["b"].external_id == b_id
    assert caught.value.manifest.activated == ("b",)


@pytest.mark.parametrize("tracker", ["github", "linear"])
def test_id_collision_and_invalid_id_preserve_usable_manifest(tracker: str) -> None:
    draft_b = DraftTicket(Ticket("b", APP), title="feat: b", body=_body())
    draft_a = DraftTicket(Ticket("a", APP), title="feat: a", body=_body())
    configs = {APP: _config(tracker)}
    kwargs: dict[str, object] = {"intake_states": {APP: "Todo"}} if tracker == "linear" else {}

    fake = _fake(tracker)
    first = stage_publish(
        "init",
        (draft_b,),
        configs,
        fake,
        authorization=_auth(tracker=tracker),
        **kwargs,
    )
    b_id = first.entries["b"].external_id
    assert b_id is not None

    orig_create = fake.create_ticket

    def colliding_create(repo, *, title, body, labels=(), program_key):
        fake.calls.append(("create", repo, b_id))
        return StoredTicket(repo, b_id, title, body, tuple(labels), "Backlog" if tracker == "linear" else "open")

    fake.create_ticket = colliding_create
    with pytest.raises(ReadbackMismatchError, match=re.escape(f"tracker reused {APP}#{b_id}")) as caught:
        stage_publish(
            "init",
            (draft_a, draft_b),
            configs,
            fake,
            authorization=_auth(tracker=tracker),
            resume_manifest=_round_trip(first),
            **kwargs,
        )
    halted = _round_trip(caught.value.manifest)
    assert set(halted.entries) == {"b"}
    assert halted.entries["b"].external_id == b_id
    assert halted.activated == ("b",)

    fake.create_ticket = orig_create
    resumed = stage_publish(
        "init",
        (draft_a, draft_b),
        configs,
        fake,
        authorization=_auth(tracker=tracker),
        resume_manifest=halted,
        **kwargs,
    )
    assert not resumed.halted
    assert resumed.entries["b"].external_id == b_id
    assert resumed.entries["a"].external_id != b_id
    assert set(resumed.activated) == {"a", "b"}

    # Invalid external_id format from tracker must also stay out of the halted manifest.
    bad_fake = _fake(tracker)
    orig_bad_create = bad_fake.create_ticket
    count = 0

    def invalid_second_create(repo, *, title, body, labels=(), program_key):
        nonlocal count
        count += 1
        if count == 2:
            bad_fake.calls.append(("create", repo, "not-valid"))
            return StoredTicket(
                repo, "not-valid", title, body, tuple(labels), "Backlog" if tracker == "linear" else "open"
            )
        return orig_bad_create(repo, title=title, body=body, labels=labels, program_key=program_key)

    bad_fake.create_ticket = invalid_second_create
    with pytest.raises(ReadbackMismatchError, match=re.escape(f"tracker returned {APP}#not-valid")) as bad_caught:
        stage_publish(
            "init",
            (draft_a, draft_b),
            configs,
            bad_fake,
            authorization=_auth(tracker=tracker),
            **kwargs,
        )
    bad_halted = _round_trip(bad_caught.value.manifest)
    assert set(bad_halted.entries) == {"a"}
    assert bad_halted.entries["a"].external_id is not None


@pytest.mark.parametrize("tracker", ["github", "linear"])
def test_tracker_publish_error_after_partial_writes_halts_with_manifest(tracker: str) -> None:
    draft_a = DraftTicket(Ticket("a", APP), title="feat: a", body=_body())
    draft_b = DraftTicket(Ticket("b", APP), title="feat: b", body=_body())
    configs = {APP: _config(tracker)}
    kwargs: dict[str, object] = {"intake_states": {APP: "Todo"}} if tracker == "linear" else {}

    fake = _fake(tracker)
    orig_read = fake.read_ticket
    reads = 0

    def failing_read(repo, external_id):
        nonlocal reads
        reads += 1
        if reads == 2:
            raise PublishError(f"ticket {repo}#{external_id} not found in tracker store")
        return orig_read(repo, external_id)

    fake.read_ticket = failing_read
    with pytest.raises(PublishHalted, match="not found in tracker store") as caught:
        stage_publish(
            "init",
            (draft_a, draft_b),
            configs,
            fake,
            authorization=_auth(tracker=tracker),
            **kwargs,
        )
    manifest = caught.value.manifest
    assert manifest.halted is True
    assert set(manifest.entries) == {"a", "b"}
    assert all(entry.external_id is not None for entry in manifest.entries.values())
    assert manifest.activated == ()
