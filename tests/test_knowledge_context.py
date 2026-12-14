from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from lib import role_context
from lib.knowledge_claims import ClaimAuthority, ClaimResolutionQuery, ClaimScope
from lib.knowledge_retrieval import write_index
from lib import qa_cloud
from lib.brief import render_brief
from lib.brief.qa import render_qa_brief
from lib.dispatcher import Dispatcher
from lib.evidence.findings import Finding
from lib.knowledge_claims import ClaimScope as Scope
from lib.role_context import (
    KnowledgeContext,
    KnowledgeSources,
    build_role_context,
    inject_knowledge,
    select_knowledge,
)
from tests.regenerate_brief_snapshots import QA_FACTS
from tests.test_brief import FACTORY_ROOT
from tests.test_brief import job as brief_job
from tests.test_dispatcher import setup, ticket
from tests.test_knowledge_retrieval import (
    BASE_TIME,
    PROJECT_A,
    REPO_A,
    REPO_KEY_A,
    SHA_A_CURRENT,
    SHA_A_OLD,
    _make_claim,
    _make_guidance,
    _open_store,
    _registry,
)
from tests.test_role_context import facts  # noqa: F401

QUERY = ClaimResolutionQuery(requester_repo=REPO_A, subsystems=("lib/storage",))
TEXT = "SQLite WAL locking readers"
SCOPE = ClaimScope.for_project(PROJECT_A, repo_key=REPO_KEY_A)
REQUIRED = _make_guidance(line=1, headings=("Risk",), text="Schema migrations need human review.")
TRUSTED = _make_guidance(line=20, headings=("Locking",), text="SQLite WAL locking must stay under 500ms.")
PROOF = _make_claim(
    "c-proof", scope=SCOPE, claim_key="sqlite.wal", statement="SQLite WAL locking test reproduces the stall.",
    source_kind="test_proof", authority=ClaimAuthority.VERIFIED_FACT, url="https://example.test/run/1",
)
VERDICT = _make_claim(
    "c-verdict", scope=SCOPE, claim_key="sqlite.verdict", statement="SQLite WAL locking readers fix is done.",
    source_kind="agent_inference", authority=ClaimAuthority.INFERRED_PREFERENCE,
)


HEAD = "3f9c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6"
SOURCE_FIELDS = ("index_path", "store", "registry", "trusted_revisions", "trusted", "required")


@pytest.fixture
def knowledge(tmp_path):
    store = _open_store(tmp_path)
    for claim in (PROOF, VERDICT):
        store.record(claim)
    index = tmp_path / "retrieval.sqlite"
    write_index(index, claims=(PROOF, VERDICT), guidance=(REQUIRED, TRUSTED))
    return dict(
        query=QUERY, text=TEXT, index_path=index, store=store, registry=_registry(),
        trusted=(TRUSTED,), required=(REQUIRED,), trusted_revisions={REPO_A: SHA_A_CURRENT}, now=BASE_TIME,
    )


def ids(knowledge: KnowledgeContext) -> dict[str, str]:
    return {fact.ref_id: fact.reason for fact in knowledge.facts}


def _knowledge_section(text: str) -> str:
    start = text.index("## Project knowledge")
    end = text.find("\n## ", start + 1)
    return text[start:] if end < 0 else text[start:end]


def _alpha_ticket():
    body = "## Acceptance criteria\n- SQLite WAL locking readers never stall"
    return replace(ticket(repo=REPO_A), issue_body=body)


@pytest.mark.parametrize("action", ["build", "review"])
def test_dispatch_gives_every_harness_the_same_permitted_facts(tmp_path, knowledge, action):
    dispatcher, _ = setup(tmp_path)
    dispatcher.knowledge = lambda _ticket: KnowledgeSources(**{k: knowledge[k] for k in SOURCE_FIELDS})
    raw = dispatcher._job_detail(_alpha_ticket(), action=action, head=HEAD, round_number=1, cap=3)
    packet = json.loads(raw)["role_context"]
    remote = role_context.read_record(json.loads(json.dumps(packet)))
    assert remote.knowledge.bytes == sum(fact.bytes for fact in remote.knowledge.facts) > 0
    for fact in remote.knowledge.facts:
        assert fact.bytes == len(f"{fact.snippet} ({', '.join(fact.links)})".encode())

    sections = {
        bot: _knowledge_section(render_brief(
            brief_job(action, bot, head=HEAD, raw_detail=raw), bot=f"{bot}-bot", factory_root=FACTORY_ROOT,
            context=None, context_note="not configured",
        ))
        for bot in ("codex", "claude")
    }
    assert sections["codex"] == sections["claude"]
    assert PROOF.statement in sections["claude"] and REQUIRED.text in sections["claude"]
    assert (VERDICT.statement in sections["claude"]) is (action == "build")


def test_qa_lanes_get_the_same_permitted_facts_without_the_verdict(tmp_path, knowledge):
    dispatcher, _ = setup(tmp_path)
    dispatcher.knowledge = lambda _ticket: KnowledgeSources(**{k: knowledge[k] for k in SOURCE_FIELDS})
    selected = dispatcher._qa_knowledge(_alpha_ticket())
    assert "c-proof" in ids(selected) and selected.withheld == 1
    raw = json.loads(json.dumps(role_context.knowledge_record(selected)))
    detail = qa_cloud.Detail.of({
        "head": HEAD, "scope": "full", "runner": "claude-cloud", "arm": "primary", "run_id": "r",
        "pr_number": 1, "scenarios": [], "live": [], "knowledge": raw,
    })
    assert detail.knowledge == selected
    briefs = [render_qa_brief(replace(QA_FACTS, knowledge=detail.knowledge), r) for r in ("claude-cloud", "cursor-cloud")]
    assert _knowledge_section(briefs[0]) == _knowledge_section(briefs[1])
    assert PROOF.statement in briefs[0] and VERDICT.statement not in briefs[0]


def test_qa_job_detail_carries_the_selected_facts(tmp_path, knowledge):
    from tests.test_dispatch_qa import _brief_with_refs, _qa_job

    selected = select_knowledge("qa", **knowledge)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Dispatcher, "_qa_knowledge", lambda self, _ticket: selected, raising=False)
        job = _qa_job(tmp_path, _brief_with_refs())
    assert role_context.read_knowledge(job["knowledge"]) == selected


def test_a_failing_knowledge_source_never_blocks_dispatch(tmp_path):
    dispatcher, _ = setup(tmp_path)

    def broken(_ticket):
        raise RuntimeError("index unreadable")

    dispatcher.knowledge = broken
    detail = json.loads(dispatcher._job_detail(_alpha_ticket(), action="build"))
    assert detail["role_context"]["knowledge"] is None


@pytest.mark.parametrize("role", ["review", "qa"])
def test_verifiers_get_targets_and_reproductions_without_builder_verdict(facts, knowledge, role):  # noqa: F811
    selected = select_knowledge(role, **knowledge)
    assert "c-proof" in ids(selected) and "c-verdict" not in ids(selected)
    assert selected.withheld == 1
    if role == "review":
        review = inject_knowledge(build_role_context("review", facts), **knowledge)
        assert review.review_target == facts.review_target
        assert facts.builder_conclusion not in json.dumps(role_context.to_record(review))
        assert "fix is done" not in json.dumps(role_context.to_record(review))


def test_missing_index_falls_back_to_trusted_sources(knowledge, tmp_path):
    selected = select_knowledge("build", **dict(knowledge, index_path=tmp_path / "missing.sqlite"))
    assert selected.fallback == "no-index"
    assert ids(selected) == {REQUIRED.anchor: "required-policy", TRUSTED.anchor: "trusted-fallback"}


def test_stale_index_falls_back_to_trusted_sources(knowledge, tmp_path):
    stale = tmp_path / "stale.sqlite"
    old = replace(TRUSTED, revision=replace(TRUSTED.revision, git_sha=SHA_A_OLD))
    write_index(stale, claims=(PROOF, VERDICT), guidance=(old,))
    selected = select_knowledge("build", **dict(knowledge, index_path=stale))
    assert selected.fallback == "stale-index"
    assert ids(selected) == {REQUIRED.anchor: "required-policy", TRUSTED.anchor: "trusted-fallback"}


def test_corrupt_index_counts_as_stale(knowledge, tmp_path):
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"not a database")
    assert select_knowledge("build", **dict(knowledge, index_path=corrupt)).fallback == "stale-index"


def test_budget_overflow_falls_back_and_keeps_required_policy(knowledge):
    floor = select_knowledge("build", **knowledge, max_bytes=0)
    assert floor.fallback == "budget-overflow"
    assert ids(floor) == {REQUIRED.anchor: "required-policy"}
    assert floor.facts[0].snippet == REQUIRED.text
    assert floor.omitted == 1

    roomy = len(role_context._encoded(floor)) + 260
    tight = select_knowledge("build", **knowledge, max_bytes=roomy)
    assert tight.fallback == "budget-overflow"
    assert ids(tight) == {REQUIRED.anchor: "required-policy", TRUSTED.anchor: "trusted-fallback"}


def test_required_policy_must_come_from_a_trusted_revision(knowledge):
    old = replace(REQUIRED, revision=replace(REQUIRED.revision, git_sha=SHA_A_OLD))
    with pytest.raises(ValueError, match="trusted revision"):
        select_knowledge("build", **dict(knowledge, required=(old,)))


def test_untrusted_fallback_sources_are_never_injected(knowledge, tmp_path):
    old = replace(TRUSTED, revision=replace(TRUSTED.revision, git_sha=SHA_A_OLD))
    selected = select_knowledge("build", **dict(knowledge, trusted=(old,), index_path=tmp_path / "missing.sqlite"))
    assert ids(selected) == {REQUIRED.anchor: "required-policy"}


def test_knowledge_never_displaces_required_context(facts, knowledge):  # noqa: F811
    base = build_role_context("fix", facts)
    floor = replace(base, knowledge=select_knowledge("fix", **knowledge, max_bytes=0))
    budget = len(role_context._encoded(replace(floor, truncated=True, omissions=("knowledge",))))
    fix = inject_knowledge(base, **knowledge, max_bytes=budget)
    assert fix.fix_delta == base.fix_delta and fix.intent == base.intent
    assert ids(fix.knowledge) == {REQUIRED.anchor: "required-policy"}

    later = role_context.attach_evidence(
        replace(base, knowledge=select_knowledge("fix", **knowledge)), max_bytes=budget
    )
    assert ids(later.knowledge) == {REQUIRED.anchor: "required-policy"}
    assert "knowledge" in later.omissions and later.knowledge.omitted == 3
    assert later.fix_delta == base.fix_delta

    tight = inject_knowledge(base, **knowledge, max_bytes=len(role_context._encoded(floor)) - 1)
    assert ids(tight.knowledge) == {REQUIRED.anchor: "required-policy"}
    assert tight.omissions == ("memory_notes",)
    assert tight.fix_delta == base.fix_delta and tight.intent == base.intent


def test_optional_fields_are_shed_before_required_policy(facts, knowledge):  # noqa: F811
    base = build_role_context("build", facts)
    filler = role_context.DEFAULT_MAX_BYTES - 100 - len(role_context._encoded(base))
    base = replace(base, obligations=replace(base.obligations, plan_text="x" * filler))
    assert len(role_context._encoded(base)) <= role_context.DEFAULT_MAX_BYTES

    for packet in (
        inject_knowledge(base, **knowledge),
        role_context.attach_evidence(replace(base, knowledge=select_knowledge("build", **knowledge))),
    ):
        assert ids(packet.knowledge) == {REQUIRED.anchor: "required-policy"}
        assert packet.obligations.plan_text is None and "plan_text" in packet.omissions
        assert "budget-floor" not in packet.omissions
        assert len(role_context._encoded(packet)) <= role_context.DEFAULT_MAX_BYTES


def test_old_packets_without_knowledge_still_read(facts):  # noqa: F811
    record = role_context.to_record(build_role_context("review", facts))
    del record["knowledge"]
    assert role_context.read_record(record).knowledge is None


def test_inconsistent_knowledge_bytes_are_rejected(facts, knowledge):  # noqa: F811
    record = role_context.to_record(inject_knowledge(build_role_context("build", facts), **knowledge))
    record["knowledge"]["bytes"] += 1
    with pytest.raises(ValueError, match="knowledge bytes"):
        role_context.read_record(record)


FOREIGN = _make_guidance(
    line=40, headings=("Other",), text="SQLite WAL locking in lib/other uses a writer queue.",
    scope=Scope.for_subsystem(PROJECT_A, "lib/other", repo_key=REPO_KEY_A),
)


@pytest.mark.parametrize("role", ["build", "review", "qa"])
def test_out_of_scope_guidance_is_never_admitted(knowledge, tmp_path, role):
    missing = tmp_path / "missing.sqlite"
    selected = select_knowledge(role, **dict(knowledge, index_path=missing, trusted=(FOREIGN, TRUSTED)))
    assert ids(selected) == {REQUIRED.anchor: "required-policy", TRUSTED.anchor: "trusted-fallback"}
    selected = select_knowledge(role, **dict(knowledge, index_path=missing, required=(REQUIRED, FOREIGN)))
    assert FOREIGN.anchor not in ids(selected)


@pytest.mark.parametrize("role", ["review", "qa"])
def test_a_verdict_superseded_during_selection_is_still_withheld(knowledge, role, monkeypatch):
    store = knowledge["store"]
    read = type(store)._read_verified_active_candidates

    def racing(self, *args, **kwargs):
        verified = read(self, *args, **kwargs)
        store.record(replace(PROOF, claim_id="c-later", claim_key=VERDICT.claim_key, supersedes=(VERDICT.claim_id,)))
        return verified

    monkeypatch.setattr(type(store), "_read_verified_active_candidates", racing)
    selected = select_knowledge(role, **knowledge)
    assert "c-verdict" not in ids(selected) and selected.withheld == 1


@pytest.mark.parametrize(("prefix", "required"), [(0, ()), (38, ()), (0, (REQUIRED,)), (38, (REQUIRED,))])
def test_knowledge_metadata_never_truncates_required_reproductions(facts, prefix, required):  # noqa: F811
    text = "Details " * 141 + "step: Run verify_export_619"
    findings = tuple(Finding(f"f-{n}", "data", "x" * prefix * (n == 1) + text, 1, "verdict") for n in range(1, 16))
    target = replace(facts.review_target, open_findings=findings)
    base = build_role_context("review", replace(facts, review_target=target))
    assert len(role_context._encoded(base)) <= role_context.DEFAULT_MAX_BYTES
    assert json.dumps(role_context.to_record(base)).count("verify_export_619") == 15

    injected = inject_knowledge(
        base, query=QUERY, text=TEXT, index_path="missing.sqlite", store=None, registry=_registry(),
        trusted_revisions={REPO_A: SHA_A_CURRENT}, required=required, now=BASE_TIME,
    )
    for packet in (injected, role_context.attach_evidence(injected), role_context.attach_evidence(
        replace(base, knowledge=select_knowledge("review", **dict(
            query=QUERY, text=TEXT, index_path="missing.sqlite", store=None, registry=_registry(),
            trusted_revisions={REPO_A: SHA_A_CURRENT}, required=required, now=BASE_TIME,
        )))
    )):
        assert json.dumps(role_context.to_record(packet)).count("verify_export_619") == 15
        assert packet.review_target == base.review_target
        assert "open_findings.text" not in packet.omissions
        if required:
            assert ids(packet.knowledge) == {REQUIRED.anchor: "required-policy"}
            for bot in ("codex", "claude"):
                brief = render_brief(
                    brief_job("review", bot, head=HEAD, raw_detail=json.dumps(
                        {"role_context": role_context.to_record(packet)}
                    )),
                    bot=f"{bot}-bot", factory_root=FACTORY_ROOT, context=None, context_note="not configured",
                )
                assert REQUIRED.text in brief
        else:
            assert len(role_context._encoded(packet)) <= role_context.DEFAULT_MAX_BYTES


def test_an_expired_only_hit_falls_back_to_trusted_sources(knowledge, tmp_path):
    repro = replace(
        PROOF, claim_id="c-timeout", claim_key="sqlite.timeout", statement="TimeoutRepro",
        expires_at=BASE_TIME + timedelta(days=1),
    )
    knowledge["store"].record(repro)
    index = tmp_path / "timeout.sqlite"
    write_index(index, claims=(repro,), guidance=(REQUIRED, TRUSTED))
    query = dict(knowledge, index_path=index, text="TimeoutRepro")

    before = select_knowledge("build", **query)
    assert ids(before) == {REQUIRED.anchor: "required-policy", "c-timeout": "retrieved"}
    assert before.fallback is None

    expired = select_knowledge("build", **dict(query, now=BASE_TIME + timedelta(days=1)))
    assert expired.fallback == "stale-index"
    assert ids(expired) == {REQUIRED.anchor: "required-policy", TRUSTED.anchor: "trusted-fallback"}


FACTORY_MD = "---\nship: handoff\n---\n# Factory\n\n## Risk\nSQLite WAL locking changes need human review.\n"


def _polled_dispatcher(tmp_path, monkeypatch):
    from lib.commands import poll

    database = tmp_path / "orch.db"
    orch = tmp_path / "orch.yml"
    orch.write_text(
        "poll_seconds: 60\n"
        "grok:\n  webhook_url_env: U\n  webhook_key_env: K\n"
        "trusted_logins:\n  grok-login: [grok-bot]\n"
        f"projects:\n  - repo: {REPO_A}\n    factory_ref: main\n",
        encoding="utf-8",
    )
    poll._runtime(database, orch, create=True)
    dispatcher, source = poll._runtime(database, orch, create=False)
    reads = []
    monkeypatch.setattr(source, "_factory", lambda _project: None)
    monkeypatch.setattr(source.github, "branch_sha", lambda repo, ref: SHA_A_CURRENT if ref == "main" else None)
    monkeypatch.setattr(source, "_content_text", lambda *read: reads.append(read) or FACTORY_MD)
    return dispatcher, database, reads


def _briefs(dispatcher) -> list[str]:
    raw = dispatcher._job_detail(_alpha_ticket(), action="review", head=HEAD, round_number=1, cap=3)
    briefs = [
        render_brief(
            brief_job("review", bot, head=HEAD, raw_detail=raw), bot=f"{bot}-bot", factory_root=FACTORY_ROOT,
            context=None, context_note="not configured",
        )
        for bot in ("codex", "claude")
    ]
    lane = role_context.knowledge_record(dispatcher._qa_knowledge(_alpha_ticket()))
    knowledge = qa_cloud.Detail.of({
        "head": HEAD, "scope": "full", "runner": "claude-cloud", "arm": "primary", "run_id": "r",
        "pr_number": 1, "scenarios": [], "live": [], "knowledge": lane,
    }).knowledge
    briefs += [render_qa_brief(replace(QA_FACTS, knowledge=knowledge), r) for r in ("claude-cloud", "cursor-cloud")]
    sections = [_knowledge_section(brief) for brief in briefs]
    assert sections[0] == sections[1] and sections[2] == sections[3]
    return briefs


def test_the_poller_falls_back_to_trusted_factory_md_without_an_index(tmp_path, monkeypatch):
    dispatcher, _database, reads = _polled_dispatcher(tmp_path, monkeypatch)
    for brief in _briefs(dispatcher):
        assert "SQLite WAL locking changes need human review." in brief
        assert f"{REPO_A}@{SHA_A_CURRENT}:factory.md#L6" in brief
        assert "fell back to trusted sources: no-index" in brief
        assert "ship: handoff" not in _knowledge_section(brief)
    assert reads == [(REPO_A, "factory.md", SHA_A_CURRENT)]


def test_the_poller_delivers_indexed_facts_to_every_harness_and_qa(tmp_path, monkeypatch):
    from lib.knowledge_sources import document_entries
    from lib.knowledge_store import KnowledgeStore
    from lib.project_identity import default_project_id

    dispatcher, database, _reads = _polled_dispatcher(tmp_path, monkeypatch)
    scope = ClaimScope.for_project(default_project_id(REPO_A), repo_key=REPO_KEY_A)
    proof, verdict = replace(PROOF, scope=scope), replace(VERDICT, scope=scope)
    store = KnowledgeStore(database)
    for claim in (proof, verdict):
        store.record(claim)
    guidance = document_entries(REPO_A, scope, "factory.md", FACTORY_MD, revision=SHA_A_CURRENT, ref="main")
    write_index(database.with_suffix(".knowledge.sqlite"), claims=(proof, verdict), guidance=guidance)
    for brief in _briefs(dispatcher):
        assert PROOF.statement in brief and VERDICT.statement not in brief
        assert "fell back" not in brief


def test_the_documented_rebuild_serves_the_poller(tmp_path, monkeypatch, capsys):
    from lib.knowledge_retrieval import main as knowledge_cli
    from lib.knowledge_store import KnowledgeStore
    from lib.project_identity import default_project_id

    dispatcher, database, _reads = _polled_dispatcher(tmp_path, monkeypatch)
    scope = ClaimScope.for_project(default_project_id(REPO_A), repo_key=REPO_KEY_A)
    store = KnowledgeStore(database)
    for claim in (replace(PROOF, scope=scope), replace(VERDICT, scope=scope)):
        store.record(claim)
    index = database.with_suffix(".knowledge.sqlite")
    assert knowledge_cli(["rebuild", "--db", str(database), "--index", str(index)]) == 0
    assert "0 guidance sections" in capsys.readouterr().out
    for brief in _briefs(dispatcher):
        assert PROOF.statement in brief and VERDICT.statement not in brief
        assert "SQLite WAL locking changes need human review." in brief
        assert "stale-index" not in brief


def test_an_index_with_guidance_at_another_revision_stays_stale(knowledge, tmp_path):
    index = tmp_path / "mixed.sqlite"
    old = replace(TRUSTED, revision=replace(TRUSTED.revision, git_sha=SHA_A_OLD))
    write_index(index, claims=(PROOF, VERDICT), guidance=(old, REQUIRED))
    assert select_knowledge("build", **dict(knowledge, index_path=index)).fallback == "stale-index"


def test_dispatch_applies_the_ticket_scope_to_every_source(tmp_path, knowledge):
    dispatcher, _ = setup(tmp_path)
    scope = ClaimScope.for_ticket(PROJECT_A, "42", repo_key=REPO_KEY_A)
    required, trusted = replace(REQUIRED, scope=scope), replace(TRUSTED, scope=scope)
    sources = {k: knowledge[k] for k in SOURCE_FIELDS}
    sources.update(index_path=tmp_path / "missing.sqlite", required=(required,), trusted=(trusted,))
    dispatcher.knowledge = lambda _ticket: KnowledgeSources(**sources)
    expected = {REQUIRED.anchor: "required-policy", TRUSTED.anchor: "trusted-fallback"}
    for action in ("build", "review"):
        raw = dispatcher._job_detail(_alpha_ticket(), action=action, head=HEAD, round_number=1, cap=3)
        assert ids(role_context.read_record(json.loads(raw)["role_context"]).knowledge) == expected
    assert ids(dispatcher._qa_knowledge(_alpha_ticket())) == expected
    other = replace(_alpha_ticket(), ticket_id="43")
    assert ids(dispatcher._qa_knowledge(other)) == {}
