import base64
import json
import random
import re
import secrets
from pathlib import Path

import pytest

from scripts import journey_browser_control as jbc
from scripts.verify_dashboard import chrome
from tests.dashboard_test_support import CHROME

ROOT = Path(__file__).resolve().parents[1]
needs_chrome = pytest.mark.skipif(CHROME is None, reason="no Chrome or Chromium found")
PHONE_CELL = "@390x844"


@pytest.fixture(scope="module")
def benchmark():
    observations, key = jbc.run(Path(CHROME), seed=11)
    return observations, key


def by_condition(observations, key, size):
    return {key[o["subject"]]: o for o in observations if o["viewport"] == list(size)}


def observe_layout(layout, size=jbc.PHONE, wait=15, **options):
    subject = secrets.token_hex(6)
    with jbc.fixture({subject: layout}) as url, chrome(Path(CHROME), size, 15) as browser:
        browser.timeout = wait
        return jbc.observe(browser, url, subject, size, **options)


def test_benchmark_states_differ_only_in_css_and_name_no_condition():
    pages = {c: jbc.page(c).decode() for c in jbc.CONDITIONS}
    markup = {re.sub(r"<style>.*</style>", "", html, flags=re.S) for html in pages.values()}

    assert len(markup) == 1
    for html in pages.values():
        assert not re.search(r"clean|clipped|repaired|expect|verdict", html, re.I)


def test_missing_chromium_leaves_every_cell_unavailable(tmp_path, capsys):
    code = jbc.main(["--chrome", str(tmp_path / "missing-chrome"), "--key", str(tmp_path / "key.json")])
    summary = json.loads(capsys.readouterr().out)

    assert code == 3
    assert summary["caught"] is False
    assert set(summary["grades"].values()) == set(summary["dom_presence"].values()) == {"unavailable"}
    assert len(summary["unavailable"]) == 6
    assert all(problems == ["record: unavailable (chromium)", "control: unavailable (chromium)"]
               for problems in summary["evidence"].values())


def test_cli_keeps_observations_and_key_outside_the_repository(tmp_path):
    assert jbc.main(["--out", str(ROOT / "observations"), "--chrome", str(tmp_path / "none")]) == 2
    assert jbc.main(["--key", str(ROOT / "key.json"), "--chrome", str(tmp_path / "none")]) == 2


@needs_chrome
def test_measured_intersection_catches_the_clip_a_dom_presence_check_misses(benchmark):
    observations, key = benchmark
    phone = by_condition(observations, key, jbc.PHONE)
    ratios = [phone[c]["measurement"]["explanation"]["ancestor_ratio"] for c in jbc.CONDITIONS]

    assert ratios[0] == ratios[2] == 1 and 0 < ratios[1] < 1
    for record in phone.values():
        measurement = record["measurement"]
        assert record["input"] == measurement["action_input"] == "touch"
        assert measurement["recovery"]["hit"] and measurement["recovery"]["ancestor_ratio"] == 1
        assert measurement["explanation"]["present"]
        assert measurement["explanation"]["text"].count(".") == 2
        assert jbc.dom_presence(record) == "pass"
    assert [jbc.evaluate(phone[c])["explanation"] for c in jbc.CONDITIONS] == ["complete", "partial", "complete"]
    assert [jbc.evaluate(phone[c])["verdict"] for c in jbc.CONDITIONS] == ["pass", "fail", "pass"]


@needs_chrome
def test_evidence_record_is_validated_against_its_full_size_control(benchmark):
    observations, key = benchmark
    phone = by_condition(observations, key, jbc.PHONE)
    control = by_condition(observations, key, jbc.CONTROL)

    for condition in jbc.CONDITIONS:
        assert control[condition]["input"] == "mouse"
        assert jbc.evaluate(control[condition])["verdict"] == "pass"
        assert jbc.check_record(phone[condition], control[condition]) == []
    record, full = phone["clipped"], control["clipped"]
    png = base64.b64decode(record["capture"]["png"])
    assert png[16:24] == (390).to_bytes(4, "big") + (844).to_bytes(4, "big")
    tampered = {**record, "capture": {**record["capture"], "png": base64.b64encode(png + b"x").decode()}}
    unmasked = {**record, "capture": {**record["capture"], "masked": False}}
    stale = {**record, "observed_at": record["captured_at"] + 1}
    other = {**full, "fixture_version": "recovery-intersection-v0"}

    assert "image bytes are missing, unmasked or do not match their digest" in jbc.check_record(tampered, full)[0]
    assert "unmasked" in jbc.check_record(unmasked, full)[0]
    assert jbc.check_record(stale, full) == ["record: observation time is not between load and capture"]
    assert jbc.check_record(record, other) == ["control: fixture version 'recovery-intersection-v0'"]
    assert jbc.check_record(record, control["clean"]) == ["control is not the same subject at full size"]
    assert jbc.check_record(record, record) == ["control is not the same subject at full size"]


@needs_chrome
def test_ancestor_clipping_is_measured_apart_from_document_scrolling():
    below = observe_layout("below-fold")["measurement"]["explanation"]
    clipped = observe_layout("clipped")["measurement"]["explanation"]

    assert below["ancestor_ratio"] == 1 and below["viewport_ratio"] == 0
    assert 0 < clipped["ancestor_ratio"] < 1 and clipped["viewport_ratio"] == 1


@needs_chrome
def test_capture_after_an_automatic_reposition_is_rejected(benchmark):
    observations, key = benchmark
    subject = next(s for s, c in key.items() if c == "clipped")
    control = next(o for o in observations if o["subject"] == subject and o["viewport"] == list(jbc.CONTROL))
    record = observe_layout("clipped", reposition=True)
    record["subject"] = subject

    assert record["capture"]["scroll"] != record["measurement"]["scroll"]
    assert jbc.check_record(record, control) == ["record: captured after an automatic reposition"]


@needs_chrome
def test_observations_are_blind_and_grading_survives_shuffled_labels(benchmark):
    observations, key = benchmark
    emitted = json.dumps([{k: v for k, v in o.items() if k != "capture"} for o in observations])

    assert not re.search(r"clean|clipped|repaired|pass|fail|expect|verdict", emitted, re.I)
    assert not set(key.values()) & set(emitted.split('"'))
    relabel = {subject: secrets.token_hex(6) for subject in key}
    shuffled = [{**o, "subject": relabel[o["subject"]]} for o in observations]
    random.Random(5).shuffle(shuffled)
    blind = [jbc.evaluate(o)["verdict"] for o in shuffled]
    summary = jbc.score(shuffled, {relabel[s]: c for s, c in key.items()})

    assert sorted(blind) == ["fail"] + ["pass"] * 5
    assert summary["caught"] is True
    assert [cell for cell, grade in summary["grades"].items() if grade == "fail"] == ["clipped" + PHONE_CELL]


@needs_chrome
@pytest.mark.parametrize(("layout", "wait", "reason"), [("stale", 15, "reset"), ("inert", 2, "measurement")])
def test_an_unreset_subject_or_missing_measurement_is_unavailable(layout, wait, reason):
    record = observe_layout(layout, wait=wait)

    assert record["status"] == "unavailable" and record["reason"] == reason
    assert jbc.evaluate(record)["verdict"] == jbc.dom_presence(record) == "unavailable"
