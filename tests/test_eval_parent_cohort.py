import random
from datetime import UTC, datetime, timedelta

import pytest

from lib.eval_parent_cohort import COHORT_SIZE, enroll, parse_register, register_digest

BASE = datetime(2026, 12, 1, tzinfo=UTC)


def _row(n, *, offset="Z", journey=None, **flags):
    instant = BASE + timedelta(hours=n)
    if offset == "Z":
        created = instant.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        sign = 1 if offset[0] == "+" else -1
        hours, minutes = map(int, offset[1:].split(":"))
        shift = timedelta(hours=hours, minutes=minutes) * sign
        created = (instant + shift).strftime("%Y-%m-%dT%H:%M:%S") + offset
    row = {
        "parent": flags.pop("parent", f"p{n:03d}"),
        "journey": journey or f"j{n % 4}",
        "project": "factory",
        "created_at": created,
        "route": flags.pop("route", "factory" if n % 3 else "direct"),
        "original": True,
        "user_facing": True,
        "challenge": False,
    }
    row.update(flags)
    return row


def _register(rows, seed=None):
    rows = [dict(r) for r in rows]
    if seed is not None:
        random.Random(seed).shuffle(rows)
    return {"schema_version": 1, "project": "factory", "rows": rows}


def _parents(rows):
    return [r.parent for r in rows]


def test_ac1_shuffled_intake_selects_first_twenty_by_utc_creation():
    offsets = ("Z", "+05:30", "-08:00")
    rows = [_row(n, offset=offsets[n % 3]) for n in range(30)]
    rows.append(_row(40, challenge=True))
    rows.append(_row(41, unresolved="no linked PR yet"))
    tied_late = _row(5, parent="p005b", offset="+05:30")
    rows.append(tied_late)

    runs = [enroll(parse_register(_register(rows, seed))) for seed in range(5)]
    first = runs[0]
    for other in runs[1:]:
        assert _parents(other.enrolled) == _parents(first.enrolled)
        assert _parents(other.beyond_boundary) == _parents(first.beyond_boundary)
        assert other.register_digest == first.register_digest

    expected = [f"p{n:03d}" for n in range(6)] + ["p005b"] + [f"p{n:03d}" for n in range(6, 19)]
    assert _parents(first.enrolled) == expected
    assert len(first.enrolled) == COHORT_SIZE
    assert first.shortfall == 0
    assert _parents(first.beyond_boundary) == [f"p{n:03d}" for n in range(19, 30)]
    assert first.enrolled[0].created_at == "2026-12-01T00:00:00Z"

    naive = _row(50)
    naive["created_at"] = "2026-12-01T00:00:00"
    with pytest.raises(ValueError, match="has no timezone"):
        parse_register(_register(rows + [naive]))
    overprecise = _row(51)
    overprecise["created_at"] = "2026-12-01T00:00:00.1234567Z"
    with pytest.raises(ValueError, match="finer than microseconds"):
        parse_register(_register(rows + [overprecise]))

    edited = [dict(r) for r in rows]
    edited[3]["route"] = "direct" if edited[3]["route"] == "factory" else "factory"
    assert register_digest(parse_register(_register(edited))) != first.register_digest


def test_ac1_exclusions_unresolved_routes_and_challenges_kept_apart():
    rows = [_row(n) for n in range(30)]
    rows[2] = _row(2, excluded="operator: duplicate of an internal test")
    rows[4] = _row(4, original=False)
    rows[6] = _row(6, user_facing=False)
    rows[8] = _row(8, unresolved="intake not triaged")
    rows[10] = _row(10, challenge=True)
    rows[12] = _row(12, challenge=True, unresolved="seeded")
    rows.append(_row(40, unresolved="awaiting owner"))
    register = parse_register(_register(rows, seed=7))

    result = enroll(register)

    assert result.excluded == (
        ("p002", "j2", "operator: duplicate of an internal test"),
        ("p004", "j0", "not an original request"),
        ("p006", "j2", "not user-facing"),
    )
    assert result.unresolved == (("p008", "j0", "intake not triaged"), ("p040", "j0", "awaiting owner"))
    assert _parents(result.challenges) == ["p010", "p012"]
    assert result.unresolved_before_boundary == ("p008",)

    eligible = [f"p{n:03d}" for n in range(30) if n not in (2, 4, 6, 8, 10, 12)]
    assert _parents(result.enrolled) == eligible[:COHORT_SIZE]
    assert _parents(result.beyond_boundary) == eligible[COHORT_SIZE:]
    assert result.routes == {
        "direct": sum(r.route == "direct" for r in result.enrolled),
        "factory": sum(r.route == "factory" for r in result.enrolled),
    }
    assert result.routes["direct"] and result.routes["factory"]

    buckets = (
        _parents(result.enrolled) + _parents(result.beyond_boundary) + _parents(result.challenges)
        + [p for p, _, _ in result.unresolved] + [p for p, _, _ in result.excluded]
    )
    assert sorted(buckets) == sorted(r.parent for r in register.rows)
    assert len(buckets) == len(register.rows)
    assert all(r.parent != r.journey for r in result.enrolled)

    same = _row(60, parent="j1", journey="j1")
    with pytest.raises(ValueError, match="parent equals its journey"):
        parse_register(_register(rows + [same]))
    with pytest.raises(ValueError, match="repeats parent p000"):
        parse_register(_register(rows + [_row(0)]))
    with pytest.raises(ValueError, match="mixed-project"):
        parse_register(_register(rows + [_row(61, project="other")]))
    with pytest.raises(ValueError, match="route"):
        parse_register(_register(rows + [_row(62, route="email")]))
    with pytest.raises(ValueError, match="original is not a boolean"):
        parse_register(_register(rows + [_row(63, original=1)]))


def test_ac1_later_success_never_backfills_earlier_failure():
    early = [_row(n) for n in range(COHORT_SIZE)]
    before = enroll(parse_register(_register(early)))

    late = [
        _row(100, journey=early[0]["journey"]),
        _row(101, original=False),
        _row(102),
    ]
    after = enroll(parse_register(_register(early + late, seed=3)))

    assert after.enrolled == before.enrolled
    assert _parents(after.beyond_boundary) == ["p100", "p102"]
    assert after.excluded == (("p101", "j1", "not an original request"),)
    assert after.register_digest != before.register_digest

    for outcome in ({"merged": True}, {"outcome": "verified"}, {"qa": "passed"}):
        with pytest.raises(ValueError, match="has unknown"):
            parse_register(_register(early + [_row(103, **outcome)]))
    with pytest.raises(ValueError, match="has unknown"):
        parse_register({**_register(early), "cohort_size": 40})


def test_ac1_short_register_reports_shortfall_and_every_unresolved_hole():
    rows = [_row(n) for n in range(5)] + [_row(9, unresolved="no owner")]
    result = enroll(parse_register(_register(rows)))
    assert _parents(result.enrolled) == [f"p{n:03d}" for n in range(5)]
    assert result.shortfall == COHORT_SIZE - 5
    assert result.unresolved_before_boundary == ("p009",)
