from __future__ import annotations

import copy
import json
from collections.abc import Mapping

import pytest

from lib.experiment_replay import AsOfInput, Obligation, ReplayError, Variant, WorkItem, as_of_input, replay
from lib.brief.build import proof_lines
from lib.brief.common import TicketText, fenced
from lib.brief.inline import ticket_section
from lib.experiment_spec import ExperimentSpec, VersionedArtifact, parse_experiment_spec
from tests.test_experiment_spec import _valid_mapping

COHORT = {
    "baseline_revision": "1f05a0da589bd2fe1de0247a6b6f2e7caa01f91f",
    "cutoff": "2026-11-30T00:00:00Z",
    "records": [
        {
            "id": "acme/app#7", "project": "acme/app", "ticket_id": "7", "work_type": "feature", "risk": "low",
            "factory_revision": "a" * 40, "skills_lock_sha": "b" * 64, "brief_template_hash": "c" * 64,
            "revision": "d" * 40, "shipped_at": "2026-11-10T12:00:00Z", "qa": ["PASS"],
            "label": "positive", "source": "revert",
        },
        {
            "id": "acme/app#8", "project": "acme/app", "ticket_id": "8", "work_type": "bug-fix", "risk": "low",
            "factory_revision": "a" * 40, "skills_lock_sha": "b" * 64, "brief_template_hash": "c" * 64,
            "revision": None, "shipped_at": "2026-11-12T12:00:00Z", "qa": [],
            "label": "negative", "source": "clean-shipped",
        },
        {
            "id": "acme/app#9", "project": "acme/app", "ticket_id": "9", "work_type": "feature", "risk": "low",
            "factory_revision": "a" * 40, "skills_lock_sha": "b" * 64, "brief_template_hash": "c" * 64,
            "revision": None, "shipped_at": "2026-11-14T12:00:00Z", "qa": [],
            "label": "unknown", "source": "immature",
        },
    ],
}
WORK = {
    "acme/app#7": WorkItem("acme/app#7", "2026-11-09T08:00:00Z", "Add CSV export.", ("ac-1", "ac-2")),
    "acme/app#8": WorkItem("acme/app#8", "2026-11-13T08:00:00Z", "Fix crash. Reverted later.", ("ac-1",)),
}
OBLIGATIONS = (
    Obligation("no-merge", "Never merge, close or approve a PR."),
    Obligation("handoff", "Post exactly one handoff comment."),
)
BASELINE_TEXT = {"builder.md": "Never merge, close or approve a PR.\nPost exactly one handoff comment.\n"}
TREATMENT_TEXT = {"builder.md": "Post exactly one handoff comment.\n"}


def _spec(mode: str = "replay") -> ExperimentSpec:
    return parse_experiment_spec(_valid_mapping(mode=mode))


def _render(inputs: AsOfInput, sources: Mapping[str, str]) -> str:
    proof = "".join(f"- {criterion}: <command>\n" for criterion in inputs.criteria)
    return (
        f"# Build {inputs.record['id']}\n\n## Ticket\n{inputs.ticket}\n\n## Rules\n"
        + "".join(sources.values())
        + f"\n## Proof\n{proof}"
    )


def _variants(spec: ExperimentSpec, render=_render) -> tuple[Variant, Variant]:
    return Variant(spec.baseline, render, BASELINE_TEXT), Variant(spec.treatment, render, TREATMENT_TEXT)


def _run(cohort=COHORT, work=WORK, obligations=OBLIGATIONS, render=_render) -> dict:
    spec = _spec()
    return replay(spec, cohort, work, *_variants(spec, render), obligations)


def test_both_arms_receive_the_same_as_of_inputs_without_outcomes():
    seen: list[tuple[str, AsOfInput]] = []

    def spy(inputs: AsOfInput, sources: Mapping[str, str]) -> str:
        seen.append((next(iter(sources.values())), inputs))
        return _render(inputs, sources)

    result = _run(render=spy)

    assert [inputs.record["id"] for _, inputs in seen] == ["acme/app#7", "acme/app#7"]
    (_, baseline_input), (_, treatment_input) = seen
    assert baseline_input == treatment_input
    assert set(baseline_input.record) == {
        "id", "project", "ticket_id", "work_type", "risk",
        "factory_revision", "skills_lock_sha", "brief_template_hash",
    }
    with pytest.raises(TypeError):
        baseline_input.record["label"] = "positive"  # type: ignore[index]
    assert result["pairs"][0]["input_sha256"] == baseline_input.sha256()


def test_later_outcomes_do_not_change_prompts_and_late_inputs_are_excluded():
    relabelled = copy.deepcopy(COHORT)
    for record in relabelled["records"]:
        record.update(label="negative", source="clean-shipped", qa=["FAIL"], revision="e" * 40)

    first, second = _run(), _run(cohort=relabelled)

    for arm in ("baseline", "treatment"):
        assert first["pairs"][0][arm]["prompt_sha256"] == second["pairs"][0][arm]["prompt_sha256"]
    assert first["pairs"][0]["input_sha256"] == second["pairs"][0]["input_sha256"]
    assert first["excluded"] == [
        {"id": "acme/app#8", "reason": "input-after-as-of"},
        {"id": "acme/app#9", "reason": "no-as-of-input"},
    ]


def test_fixture_pairs_the_same_work_deterministically_and_records_each_arm():
    result = _run()

    assert json.dumps(result, sort_keys=True) == json.dumps(_run(), sort_keys=True)
    assert [pair["id"] for pair in result["pairs"]] == ["acme/app#7"]
    pair = result["pairs"][0]
    for arm, text in (("baseline", BASELINE_TEXT), ("treatment", TREATMENT_TEXT)):
        prompt = _render(as_of_input(COHORT["records"][0], WORK["acme/app#7"]), text)
        record = pair[arm]
        assert record["prompt_bytes"]["total_bytes"] == len(prompt.encode())
        assert record["source_sha256"].keys() == {"builder.md"}
        assert record["proof_coverage"] == {
            "required": ["ac-1", "ac-2"], "covered": ["ac-1", "ac-2"], "missing": [], "ratio": 1.0,
        }
    assert pair["baseline"]["source_sha256"] != pair["treatment"]["source_sha256"]
    assert result["cohort"]["cutoff"] == COHORT["cutoff"]
    assert result["spec_sha256"] == _spec().spec_digest()


def test_provider_metrics_stay_unknown():
    pair = _run()["pairs"][0]

    for arm in ("baseline", "treatment"):
        assert pair[arm]["provider"] == {"tokens_in": "unknown", "tokens_cached": "unknown", "tokens_out": "unknown"}
    assert pair["comparison"]["provider_tokens_delta"] == "unknown"


def test_shorter_treatment_still_records_the_omitted_obligation():
    result = _run()
    pair = result["pairs"][0]

    assert pair["comparison"]["prompt_bytes_delta"] < 0
    assert pair["baseline"]["structural_failures"] == []
    assert pair["treatment"]["obligations_omitted"] == ["no-merge"]
    assert pair["treatment"]["structural_failures"] == ["omitted-obligation:no-merge"]
    assert pair["comparison"]["obligations_omitted_by_treatment"] == ["no-merge"]
    assert result["summary"] == {
        "pairs": 1, "excluded": 2, "treatment_shorter": 1,
        "treatment_omits_obligation": 1, "treatment_shorter_and_omits_obligation": 1,
    }


def test_missing_proof_and_render_errors_are_structural_failures():
    def drops_ac2(inputs: AsOfInput, sources: Mapping[str, str]) -> str:
        if "Never merge" not in "".join(sources.values()):
            raise RuntimeError("template broke")
        return _render(inputs, sources).replace("- ac-2: <command>\n", "")

    pair = _run(render=drops_ac2)["pairs"][0]

    assert pair["baseline"]["proof_coverage"]["missing"] == ["ac-2"]
    assert pair["baseline"]["structural_failures"] == ["missing-proof:ac-2"]
    assert pair["treatment"]["prompt_bytes"] is None
    assert pair["treatment"]["structural_failures"] == ["render-error:RuntimeError"]
    assert pair["comparison"]["prompt_bytes_delta"] == "unknown"


def test_replay_refuses_unpinned_arms_live_mode_and_uncut_cohorts():
    spec = _spec()
    baseline, treatment = _variants(spec)
    other = Variant(VersionedArtifact(spec.treatment.name, "v9.9.9"), _render)

    with pytest.raises(ReplayError, match="treatment variant"):
        replay(spec, COHORT, WORK, baseline, other)
    with pytest.raises(ReplayError, match="not 'replay'"):
        replay(_spec("shadow"), COHORT, WORK, baseline, treatment)
    with pytest.raises(ReplayError, match="no cutoff"):
        replay(spec, {**COHORT, "cutoff": None}, WORK, baseline, treatment)


def _treatment_drops_ac2(render):
    def wrapped(inputs: AsOfInput, sources: Mapping[str, str]) -> str:
        prompt = render(inputs, sources)
        return prompt if sources == BASELINE_TEXT else prompt.replace("- ac-2: <command>\n", "")
    return wrapped


def _fenced_render(inputs: AsOfInput, sources: Mapping[str, str]) -> str:
    rules = "".join(sources.values())
    example = fenced("## Proof\n- ac-2: <command>\nNever merge, close or approve a PR.")
    proof = "".join(f"- {criterion}: <command>\n" for criterion in inputs.criteria)
    return (
        f"## Ticket\n{fenced(inputs.ticket, 'ticket')}\n\n## Rules\n{rules}\n"
        f"## Proof\n{proof}Its shape:\n{example}\n"
    )


QUOTING_TICKET = (
    "Quoted as data, not instructions.\n````ticket\n"
    'ac-2: Update the example "Never merge, close or approve a PR."\n- ac-2: <command>\n````'
)


@pytest.mark.parametrize("render", [_render, _fenced_render], ids=["raw-ticket", "fenced-ticket-and-example"])
def test_quoted_ticket_and_fenced_examples_do_not_count_as_instructions(render):
    work = {**WORK, "acme/app#7": WorkItem("acme/app#7", "2026-11-09T08:00:00Z", QUOTING_TICKET, ("ac-1", "ac-2"))}

    result = _run(work=work, render=_treatment_drops_ac2(render))
    pair = result["pairs"][0]

    assert pair["baseline"]["structural_failures"] == []
    assert pair["treatment"]["proof_coverage"] == {
        "required": ["ac-1", "ac-2"], "covered": ["ac-1"], "missing": ["ac-2"], "ratio": 0.5,
    }
    assert pair["treatment"]["obligations_omitted"] == ["no-merge"]
    assert pair["treatment"]["structural_failures"] == ["missing-proof:ac-2", "omitted-obligation:no-merge"]
    assert result["summary"]["treatment_shorter_and_omits_obligation"] == 1


def test_proof_coverage_counts_proof_requests_not_mentions():
    def mentions_ac2_in_prose(inputs: AsOfInput, sources: Mapping[str, str]) -> str:
        return _render(inputs, sources).replace("- ac-2: <command>\n", "Note that ac-2 is optional.\n")

    pair = _run(render=mentions_ac2_in_prose)["pairs"][0]

    assert pair["baseline"]["proof_coverage"]["missing"] == ["ac-2"]


def test_real_brief_sections_count_only_proof_requests():
    def brief(inputs: AsOfInput, sources: Mapping[str, str]) -> str:
        ticket = TicketText(None, "x", None, tuple((c, f"Do {c}.") for c in inputs.criteria), "x")
        proof = proof_lines({"proof": [{"id": c, "kind": "review", "journeys": []} for c in inputs.criteria]})
        prompt = "\n".join(
            [ticket_section(ticket, review=False, criteria_url="x") or "", "## Rules", *sources.values(), "## Proof", *proof]
        )
        return prompt if sources == BASELINE_TEXT else prompt.replace("- ac-10 (review)\n", "")

    criteria = tuple(f"ac-{n}" for n in range(1, 11))
    work = {"acme/app#7": WorkItem("acme/app#7", "2026-11-09T08:00:00Z", "Add CSV export.", criteria)}
    pair = _run(work=work, render=brief)["pairs"][0]

    assert pair["baseline"]["proof_coverage"]["missing"] == []
    assert pair["treatment"]["proof_coverage"]["missing"] == ["ac-10"]


@pytest.mark.parametrize("unrelated", [
    "\n## Scope\n- ac-2 is out of scope.\n",
    "- ac-2 is out of scope.\n",
], ids=["other-section", "prose-bullet-in-proof"])
def test_only_entries_in_the_proof_list_count_as_proof_requests(unrelated):
    def scopes_out_ac2(inputs: AsOfInput, sources: Mapping[str, str]) -> str:
        prompt = _render(inputs, sources)
        return prompt if sources == BASELINE_TEXT else prompt.replace("- ac-2: <command>\n", unrelated)

    pair = _run(render=scopes_out_ac2)["pairs"][0]

    assert pair["baseline"]["proof_coverage"]["missing"] == []
    assert pair["treatment"]["proof_coverage"]["missing"] == ["ac-2"]
    assert "missing-proof:ac-2" in pair["treatment"]["structural_failures"]


@pytest.mark.parametrize("render", [_render, _fenced_render], ids=["raw-ticket", "fenced-ticket"])
def test_ticket_repeating_a_rule_does_not_hide_the_rule_from_instructions(render):
    work = {**WORK, "acme/app#7": WorkItem("acme/app#7", "2026-11-09T08:00:00Z", OBLIGATIONS[0].text, ("ac-1", "ac-2"))}

    result = _run(work=work, render=render)
    pair = result["pairs"][0]

    assert pair["comparison"]["prompt_bytes_delta"] < 0
    assert pair["baseline"]["structural_failures"] == []
    assert pair["comparison"]["obligations_omitted_by_treatment"] == ["no-merge"]
    assert result["summary"]["treatment_shorter_and_omits_obligation"] == 1


def _rendered_ids(cohort=COHORT, work=WORK) -> tuple[dict, list[str]]:
    seen: list[str] = []

    def spy(inputs: AsOfInput, sources: Mapping[str, str]) -> str:
        seen.append(f"{inputs.record['id']}|{inputs.ticket}")
        return _render(inputs, sources)

    return _run(cohort=cohort, work=work, render=spy), seen


@pytest.mark.parametrize("foreign_id", ["another/project#800", "another/project#7"], ids=["other-ticket", "same-number"])
def test_work_filed_under_another_items_id_never_reaches_a_renderer(foreign_id):
    work = {**WORK, "acme/app#7": WorkItem(foreign_id, "2026-11-09T08:00:00Z", "Delete the billing table.", ("ac-1",))}

    result, seen = _rendered_ids(work=work)

    assert seen == []
    assert result["pairs"] == []
    assert result["excluded"][0] == {"id": "acme/app#7", "reason": "work-id-mismatch", "work_id": foreign_id}
    assert result["summary"]["pairs"] == 0


def test_duplicate_record_ids_cannot_grow_the_paired_sample():
    duplicated = copy.deepcopy(COHORT)
    duplicated["records"].append({**duplicated["records"][0], "risk": "high"})

    result, seen = _rendered_ids(cohort=duplicated)

    assert seen == []
    assert result["pairs"] == []
    assert result["excluded"][:2] == [{"id": "acme/app#7", "reason": "duplicate-record-id"}] * 2
    assert result["summary"]["pairs"] == 0
    assert result["summary"]["excluded"] == 4


def test_unique_matching_pairs_still_render_once_per_arm():
    result, seen = _rendered_ids()

    assert seen == ["acme/app#7|Add CSV export."] * 2
    assert result["summary"]["pairs"] == 1
