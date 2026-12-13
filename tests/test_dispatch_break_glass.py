import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from lib.brief import render_brief
from lib.factory_md import FactoryContext
from tests.regenerate_brief_snapshots import HEAD
from tests.test_brief import FACTORY_ROOT, job
from tests.test_dispatcher import factory, setup, ticket


@pytest.mark.parametrize("label", ["factory:main-fix", "incident:break-glass", "Incident:Break-Glass"])
def test_review_detail_marks_break_glass_for_each_label(tmp_path: Path, label: str) -> None:
    dispatcher, _ = setup(tmp_path)
    config = replace(factory(), break_glass=True)
    tracked = replace(ticket(head=HEAD, factory_config=config), labels=("bug", label), pr_number="42")

    raw = dispatcher._job_detail(tracked, action="review", head=HEAD, round_number=1)

    assert json.loads(raw)["break_glass"] is True
    brief = render_brief(
        job("review", "codex", head=HEAD, raw_detail=raw),
        bot="codex-bot",
        context=FactoryContext(config, ""),
        factory_root=FACTORY_ROOT,
    )
    assert "Mode: `light`" in brief
    assert "Break glass" in brief


@pytest.mark.parametrize(
    ("action", "enabled", "labels"),
    [
        ("review", False, ("factory:main-fix",)),
        ("review", False, None),
        ("review", True, ("bug",)),
        ("review", True, ()),
        ("fix", True, ("incident:break-glass",)),
    ],
)
def test_detail_omits_break_glass_without_an_eligible_review(
    tmp_path: Path, action: str, enabled: bool, labels: tuple[str, ...] | None
) -> None:
    dispatcher, _ = setup(tmp_path)
    dispatcher.feeder = Mock()
    dispatcher.feeder.main_fix_pr.return_value = True
    config = replace(factory(), break_glass=enabled)
    tracked = replace(ticket(factory_config=config), labels=labels)

    assert "break_glass" not in json.loads(dispatcher._job_detail(tracked, action=action))
    dispatcher.feeder.main_fix_pr.assert_not_called()


@pytest.mark.parametrize("main_fix", [True, False, None])
def test_unread_labels_fall_back_to_the_main_fix_record(tmp_path: Path, main_fix: bool | None) -> None:
    dispatcher, _ = setup(tmp_path)
    if main_fix is not None:
        dispatcher.feeder = Mock()
        dispatcher.feeder.main_fix_pr.return_value = main_fix
    tracked = ticket(factory_config=replace(factory(), break_glass=True))

    detail = json.loads(dispatcher._job_detail(tracked, action="review"))

    if main_fix:
        assert detail["break_glass"] is True
    else:
        assert "break_glass" not in detail
    if main_fix is not None:
        dispatcher.feeder.main_fix_pr.assert_called_once_with(tracked.repo, tracked.ticket_id)
