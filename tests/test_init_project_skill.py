from __future__ import annotations

import hashlib
import re
from pathlib import Path

import yaml

from lib.load import split_front_matter
from lib.orch_yml import Intake, OrchConfig, Project
from lib.pstack_pin import ROOT, SKILL_DIRS, install_skills, load_pin, verify_pin
from lib.project_manifest import TrustedSettings, import_registration, validate_manifest
from scripts.check_invariants import DEFAULT_FACTORY_SKILL_MAX_BYTES, FACTORY_SKILL_MAX_BYTES

SKILL_ROOT = ROOT / "skills" / "factory" / "init-project"
SKILL_MD = SKILL_ROOT / "SKILL.md"
SECTIONS = ("Vision", "Users", "Exclusions", "Proof journeys", "Open decisions")
ADOPTED = Project(repo="acme/shop-web", factory_ref="main", intake=Intake(label="factory:ready"))


def _text() -> str:
    return SKILL_MD.read_text(encoding="utf-8")


def _example(heading: str) -> tuple[dict[str, str], dict]:
    section = _text().split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
    record_text, manifest_text = re.findall(r"```(?:text|yaml)\n(.*?)```", section, flags=re.DOTALL)
    record = dict(line.split(": ", 1) for line in record_text.splitlines())
    return record, yaml.safe_load(manifest_text)


def test_skill_frontmatter_and_size() -> None:
    text = _text()
    ceiling = FACTORY_SKILL_MAX_BYTES.get("init-project", DEFAULT_FACTORY_SKILL_MAX_BYTES)
    assert len(text.encode()) <= ceiling
    assert "—" not in text
    raw_front, body = split_front_matter(text)
    front = yaml.safe_load(raw_front)
    assert front["name"] == "init-project"
    assert front["description"].strip() and body.strip()


def test_skill_is_pinned_and_installable(tmp_path: Path) -> None:
    assert verify_pin(ROOT) == []
    expected = hashlib.sha256(SKILL_MD.read_bytes()).hexdigest()
    assert load_pin(ROOT).factory_hashes().get("init-project/SKILL.md") == expected

    home = tmp_path / "home"
    assert install_skills(ROOT, home, "local") == []
    for rel in SKILL_DIRS:
        link = home / rel / "init-project"
        assert link.is_symlink() and link.resolve() == SKILL_ROOT.resolve()


def test_skill_inspects_first_and_asks_one_recommended_choice_at_a_time() -> None:
    text = _text()
    assert text.index("## Inspect first") < text.index("## Interview")
    for token in ("before the first question", "One question per turn", "Multiple choice", "recommended"):
        assert token in text
    assert "The record has five sections: " + ", ".join(SECTIONS) in text
    for heading in ("Greenfield example", "Adoption example"):
        record, _ = _example(heading)
        assert list(record) == ["Q1", *SECTIONS]
        options = re.findall(r"\d\. ", record["Q1"])
        assert 2 <= len(options) <= 4
        assert "1. " in record["Q1"] and "(recommended:" in record["Q1"].split("2. ")[0]


def test_examples_separate_behavior_from_intent() -> None:
    greenfield, _ = _example("Greenfield example")
    adoption, _ = _example("Adoption example")
    for record in (greenfield, adoption):
        for name in SECTIONS[:-1]:
            assert record[name].startswith(("behavior: ", "intent: ")), (name, record[name])
    assert not any(v.startswith("behavior: ") for v in greenfield.values())
    assert {adoption[n].split(":")[0] for n in SECTIONS[:-1]} == {"behavior", "intent"}
    assert all("(" in adoption[n] for n in SECTIONS[:-1] if adoption[n].startswith("behavior: "))


def test_examples_stop_before_unauthorized_external_actions() -> None:
    text = _text()
    stop = text.split("## Stop\n", 1)[1].split("\n## ", 1)[0]
    for action in ("creating a repo", "editing orch.yml", "filing tickets", "provisioning", "the owner's project"):
        assert action in stop
    greenfield, _ = _example("Greenfield example")
    adoption, _ = _example("Adoption example")
    assert "create acme/book-vote and register it (owner)" in greenfield["Open decisions"]
    assert "enable Stripe gift cards (owner)" in adoption["Open decisions"]


def test_greenfield_manifest_validates_for_an_unregistered_repo() -> None:
    _, manifest = _example("Greenfield example")
    trusted = TrustedSettings.from_orch_config(
        OrchConfig(poll_seconds=60, projects=(), trusted_logins={"alice": frozenset()})
    )
    result = validate_manifest(manifest, trusted)
    assert result.findings == ()
    assert result.manifest is not None and result.manifest.verification.journeys == ()


def test_adoption_manifest_extends_the_imported_registration_and_validates() -> None:
    _, manifest = _example("Adoption example")
    config = OrchConfig(poll_seconds=60, projects=(ADOPTED,), trusted_logins={"alice": frozenset()})
    imported = import_registration(config, "acme/shop-web")
    for key in ("version", "project", "trusted_ref", "repos", "product_source", "tracker", "intake", "review"):
        assert manifest[key] == imported[key], key
    result = validate_manifest(manifest, TrustedSettings.from_orch_config(config, journeys=("checkout",)))
    assert result.findings == ()
    assert validate_manifest(manifest, TrustedSettings.from_orch_config(config)).manifest is None
