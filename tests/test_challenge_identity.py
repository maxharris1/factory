import pytest

from lib.eval_challenge_identity import IdentityComparison, compare_test_identity

HELPER_XS = (
    "def check(xs):\n"
    "    assert dedupe(xs) == [3, 1]\n"
    "\n"
    "def test_old():\n"
    "    check(xs=[3, 1, 3])\n"
)

HELPER_ITEMS = (
    "def check(items):\n"
    "    assert dedupe(items) == [3, 1]\n"
    "\n"
    "def test_new():\n"
    "    check(items=[3, 1, 3])\n"
)

SIMPLE_BASELINE = "def test_order():\n    assert dedupe([3, 1, 3]) == [3, 1]\n"
OTHER_BASELINE = "def test_single():\n    assert dedupe([2, 2]) == [2]\n"
THIRD_BASELINE = "def test_empty():\n    assert dedupe([]) == []\n"


def test_consistent_helper_parameter_and_keyword_rename_is_duplicate_in_both_directions():
    forward = compare_test_identity(HELPER_ITEMS, [HELPER_XS])
    reverse = compare_test_identity(HELPER_XS, [HELPER_ITEMS])

    assert forward == IdentityComparison(
        status="duplicate",
        matched_baseline_index=0,
        matched_test_name="test_old",
    )
    assert reverse == IdentityComparison(
        status="duplicate",
        matched_baseline_index=0,
        matched_test_name="test_new",
    )
    assert forward.is_duplicate and not forward.is_distinct and not forward.is_unscorable


@pytest.mark.parametrize(
    "baseline, candidate",
    [
        (
            HELPER_XS,
            HELPER_ITEMS.replace("check", "verify"),
        ),
        (
            "def check(xs):\n    assert dedupe(xs) == [3, 1]\n\ndef test_a():\n    check([3, 1, 3])\n",
            HELPER_ITEMS,
        ),
        (
            "def check(want, *, xs):\n    assert dedupe(xs) == want\n\n"
            "def test_a():\n    check(xs=[3, 1, 3], want=[3, 1])\n",
            "def verify(expected, *, items):\n    assert dedupe(items) == expected\n\n"
            "def test_b():\n    verify(items=[3, 1, 3], expected=[3, 1])\n",
        ),
        (
            "def test_a():\n    def check(xs):\n        assert dedupe(xs) == [3, 1]\n"
            "    check(xs=[3, 1, 3])\n",
            "def test_b():\n    def verify(items):\n        assert dedupe(items) == [3, 1]\n"
            "    verify(items=[3, 1, 3])\n",
        ),
        (
            "class TestOld:\n    def check(self, xs):\n        assert dedupe(xs) == [3, 1]\n"
            "    def test_a(self):\n        self.check(xs=[3, 1, 3])\n",
            "class TestNew:\n    def verify(me, items):\n        assert dedupe(items) == [3, 1]\n"
            "    def test_b(me):\n        me.verify(items=[3, 1, 3])\n",
        ),
        (
            "def check(xs):\n    assert dedupe(xs) == [3, 1]\n\n"
            "def test_a():\n    xs = [3, 1, 3]\n    check(xs=xs)\n",
            "def check(items):\n    assert dedupe(items) == [3, 1]\n\n"
            "def test_b():\n    data = [3, 1, 3]\n    check(items=data)\n",
        ),
        (
            "def inner(xs, want):\n    assert dedupe(xs) == want\n\n"
            "def outer(xs):\n    inner(xs=xs, want=[3, 1])\n\n"
            "def test_a():\n    outer(xs=[3, 1, 3])\n",
            "def leaf(items, expected):\n    assert dedupe(items) == expected\n\n"
            "def wrap(items):\n    leaf(items=items, expected=[3, 1])\n\n"
            "def test_b():\n    wrap(items=[3, 1, 3])\n",
        ),
        (
            "def check(xs, want):\n    assert dedupe(xs) == want\n\n"
            "def test_a():\n    check(xs=[3, 1, 3], want=[3, 1])\n",
            "def check(items, expected):\n    assert dedupe(items) == expected\n\n"
            "def test_b():\n    check(expected=[3, 1], items=[3, 1, 3])\n",
        ),
        (
            "def check(xs):\n    assert dedupe(xs) == [3, 1]\n\n"
            "run = check\n\n"
            "def test_a():\n    run(xs=[3, 1, 3])\n",
            "def verify(items):\n    assert dedupe(items) == [3, 1]\n\n"
            "call = verify\n\n"
            "def test_b():\n    call(items=[3, 1, 3])\n",
        ),
    ],
)
def test_helper_keyword_and_scope_renames_stay_duplicate_in_both_directions(baseline, candidate):
    assert compare_test_identity(candidate, [baseline]).status == "duplicate"
    assert compare_test_identity(baseline, [candidate]).status == "duplicate"


def test_external_function_keyword_change_is_distinguishable():
    baseline = "def test_a():\n    assert dedupe(xs=[3, 1, 3]) == [3, 1]\n"
    candidate = "def test_b():\n    assert dedupe(items=[3, 1, 3]) == [3, 1]\n"
    assert compare_test_identity(candidate, [baseline]).status == "distinct"


@pytest.mark.parametrize(
    "baseline, candidate",
    [
        (
            SIMPLE_BASELINE,
            'def test_renamed():\n    """New docstring."""\n    assert dedupe([3, 1, 3]) == [3, 1]\n',
        ),
        (
            "class TestOld:\n    def test_x(self):\n        assert dedupe([3, 1, 3]) == [3, 1]\n",
            "class TestNew:\n    def test_y(me):\n        assert dedupe([3, 1, 3]) == [3, 1]\n",
        ),
        (
            SIMPLE_BASELINE,
            "class TestWrapped:\n    def test_y(self):\n        assert dedupe([3, 1, 3]) == [3, 1]\n",
        ),
        (
            "class TestOld:\n    XS = [3, 1, 3]\n    def test_x(self):\n        assert dedupe(self.XS) == [3, 1]\n",
            "class TestNew:\n    ITEMS = [3, 1, 3]\n    def test_y(me):\n        assert dedupe(me.ITEMS) == [3, 1]\n",
        ),
        (
            "def test_old():\n    got = dedupe([3, 1, 3])\n    assert got == [3, 1]\n",
            "def test_new():\n    actual = dedupe([3, 1, 3])\n    assert actual == [3, 1]\n",
        ),
        (
            "def test_old():\n    vals = [x for x in [3, 1, 3]]\n    assert dedupe(vals) == [3, 1]\n",
            "def test_new():\n    items = [y for y in [3, 1, 3]]\n    assert dedupe(items) == [3, 1]\n",
        ),
        (
            "TEST_INPUT = [3, 1, 3]\nWANT = [3, 1]\n\ndef test_old():\n    assert dedupe(TEST_INPUT) == WANT\n",
            "UNUSED = 99\nEXPECTED = [3, 1]\nINPUT = [3, 1, 3]\n\ndef test_new():\n    assert dedupe(INPUT) == EXPECTED\n",
        ),
        (
            "from pkg import dedupe\n\ndef test_old():\n    assert dedupe([3, 1, 3]) == [3, 1]\n",
            "from pkg import dedupe as uniq, unused_helper\n\ndef test_new():\n    assert uniq([3, 1, 3]) == [3, 1]\n",
        ),
        (
            "import pytest\n\n@pytest.fixture\ndef sample():\n    return [3, 1, 3]\n\n"
            "def test_old(sample):\n    assert dedupe(sample) == [3, 1]\n",
            "import pytest\n\n@pytest.fixture\ndef items():\n    return [3, 1, 3]\n\n"
            "def test_new(items):\n    assert dedupe(items) == [3, 1]\n",
        ),
        (
            "XS = [9, 9]\n\ndef test_old():\n    XS = [3, 1, 3]\n    assert dedupe(XS) == [3, 1]\n",
            "def test_new():\n    vals = [3, 1, 3]\n    assert dedupe(vals) == [3, 1]\n",
        ),
    ],
)
def test_renaming_functions_classes_locals_or_module_constants_stays_duplicate(baseline, candidate):
    assert compare_test_identity(candidate, [baseline]).status == "duplicate"
    assert compare_test_identity(baseline, [candidate]).status == "duplicate"


@pytest.mark.parametrize(
    "baseline, candidate",
    [
        (
            SIMPLE_BASELINE,
            "def test_order():\n    assert dedupe([3, 2, 3]) == [3, 1]\n",
        ),
        (
            "TEST_INPUT = [3, 1, 3]\nWANT = [3, 1]\n\ndef test_old():\n    assert dedupe(TEST_INPUT) == WANT\n",
            "INPUT = [1, 3, 1]\nEXPECTED = [3, 1]\n\ndef test_new():\n    assert dedupe(INPUT) == EXPECTED\n",
        ),
        (
            "def test_old():\n    got = dedupe([3, 1, 3])\n    assert got == [3, 1]\n",
            "def test_new():\n    actual = dedupe([3, 1, 2])\n    assert actual == [3, 1]\n",
        ),
        (
            "class TestOld:\n    XS = [3, 1, 3]\n    def test_x(self):\n        assert dedupe(self.XS) == [3, 1]\n",
            "class TestNew:\n    ITEMS = [1, 2, 1]\n    def test_y(me):\n        assert dedupe(me.ITEMS) == [3, 1]\n",
        ),
        (
            HELPER_XS,
            "def check(items):\n    assert dedupe(items) == [3, 1]\n\ndef test_new():\n    check(items=[1, 3, 1])\n",
        ),
        (
            SIMPLE_BASELINE,
            "def test_order():\n    assert dedupe([3, 1, 3]) == [1, 3]\n",
        ),
        (
            SIMPLE_BASELINE,
            "def test_order():\n    assert dedupe([3, 1, 3]) != [3, 1]\n",
        ),
        (
            SIMPLE_BASELINE,
            "def test_order():\n    assert len(dedupe([3, 1, 3])) == 2\n",
        ),
        (
            HELPER_XS,
            "def check(items):\n    assert dedupe(items)[0] == 3\n\ndef test_new():\n    check(items=[3, 1, 3])\n",
        ),
        (
            "class TestOld:\n    def test_x(self):\n        assert dedupe([3, 1, 3]) == [3, 1]\n",
            "class TestNew:\n    def test_y(me):\n        assert dedupe([3, 1, 3]) != [1, 3]\n",
        ),
        (
            "TEST_INPUT = [3, 1, 3]\nWANT = [3, 1]\n\ndef test_old():\n    assert dedupe(TEST_INPUT) == WANT\n",
            "INPUT = [3, 1, 3]\nEXPECTED = [3, 1]\n\ndef test_new():\n    assert sorted(INPUT) == EXPECTED\n",
        ),
    ],
)
def test_changing_values_or_assertions_is_distinguishable(baseline, candidate):
    result = compare_test_identity(candidate, [baseline])
    assert result.status == "distinct"
    assert result.is_distinct and not result.is_duplicate and not result.is_unscorable
    assert result.matched_baseline_index is None
    assert result.matched_test_name is None


def test_constant_spelling_with_test_prefix_is_scorable_for_distinct_tests():
    with_test_prefix = "TEST_INPUT = [3, 1, 3]\n\ndef test_order():\n    assert dedupe(TEST_INPUT) == [3, 1]\n"
    with_plain_name = "INPUT = [3, 1, 3]\n\ndef test_order():\n    assert dedupe(INPUT) == [3, 1]\n"
    assert compare_test_identity(with_test_prefix, [OTHER_BASELINE]).status == "distinct"
    assert compare_test_identity(with_plain_name, [OTHER_BASELINE]).status == "distinct"
    assert compare_test_identity(with_test_prefix, [with_plain_name]).status == "duplicate"


def test_duplicate_found_outside_first_position_in_baseline_set_and_multi_test_module():
    result = compare_test_identity(HELPER_ITEMS, [OTHER_BASELINE, THIRD_BASELINE, HELPER_XS])
    assert result == IdentityComparison(
        status="duplicate",
        matched_baseline_index=2,
        matched_test_name="test_old",
    )

    multi_test_module = (
        "def test_first():\n"
        "    assert dedupe([2, 2]) == [2]\n"
        "\n"
        "def check(xs):\n"
        "    assert dedupe(xs) == [3, 1]\n"
        "\n"
        "def test_second():\n"
        "    check(xs=[3, 1, 3])\n"
    )
    in_second_test = compare_test_identity(HELPER_ITEMS, [THIRD_BASELINE, multi_test_module])
    assert in_second_test == IdentityComparison(
        status="duplicate",
        matched_baseline_index=1,
        matched_test_name="test_second",
    )


@pytest.mark.parametrize(
    "bad_source",
    [
        None,
        123,
        "",
        "def test_broken(:\n    pass\n",
        "def test_null():\n    assert 'a\x00b'\n",
        "def helper():\n    assert dedupe([3, 1, 3]) == [3, 1]\n",
        SIMPLE_BASELINE + "\n" + OTHER_BASELINE,
        "from helpers import *\n\ndef test_x():\n    assert dedupe([3, 1, 3]) == [3, 1]\n",
        "def test_x():\n    exec('assert True')\n",
        "def test_x():\n    assert eval('1 == 1')\n",
        "def test_x():\n    globals()['x'] = 1\n",
        "pytestmark = []\n\ndef test_x():\n    assert dedupe([3, 1, 3]) == [3, 1]\n",
        "def pytest_generate_tests(metafunc):\n    pass\n\ndef test_x():\n    assert True\n",
        "import pytest\n\n@pytest.mark.parametrize('xs', [[3, 1, 3]])\ndef test_x(xs):\n    assert dedupe(xs) == [3, 1]\n",
        "import unittest\n\nclass TestSub(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(dedupe([3, 1, 3]), [3, 1])\n",
        "def helper():\n    assert dedupe([3, 1, 3]) == [3, 1]\n\ntest_alias = helper\n",
        "from helpers import test_more\n\ndef test_x():\n    assert dedupe([3, 1, 3]) == [3, 1]\n",
        "if True:\n    def test_x():\n        assert dedupe([3, 1, 3]) == [3, 1]\n",
        "def check(xs):\n    assert dedupe(xs) == [3, 1]\n\ndef test_x():\n    check(**{'xs': [3, 1, 3]})\n",
        "_ = exec('def test_hidden(): pass')\n\ndef test_x():\n    assert dedupe([3, 1, 3]) == [3, 1]\n",
    ],
)
def test_invalid_or_unsupported_candidate_is_unscorable_with_no_novelty_claim(bad_source):
    result = compare_test_identity(bad_source, [OTHER_BASELINE])
    assert result.status == "unscorable"
    assert result.is_unscorable and not result.is_distinct and not result.is_duplicate
    assert result.reason


@pytest.mark.parametrize(
    "bad_baseline",
    [
        None,
        "",
        "def test_broken(:\n    pass\n",
        "def helper():\n    return 1\n",
        "from helpers import *\n\ndef test_x():\n    assert dedupe([2, 2]) == [2]\n",
        "import pytest\n\n@pytest.mark.parametrize('xs', [[2, 2]])\ndef test_x(xs):\n    assert dedupe(xs) == [2]\n",
        "def test_x():\n    exec('assert True')\n",
    ],
)
def test_invalid_or_unsupported_baseline_blocks_positive_novelty_claim(bad_baseline):
    result = compare_test_identity(SIMPLE_BASELINE, [OTHER_BASELINE, bad_baseline])
    assert result.status == "unscorable"
    assert not result.is_distinct
    assert result.reason


def test_duplicate_later_in_baseline_set_still_matches_even_if_earlier_baseline_is_unscorable():
    result = compare_test_identity(HELPER_ITEMS, ["def broken(:", HELPER_XS])
    assert result == IdentityComparison(
        status="duplicate",
        matched_baseline_index=1,
        matched_test_name="test_old",
    )


def test_single_string_baselines_argument_raises_type_error():
    with pytest.raises(TypeError, match="sequence"):
        compare_test_identity(SIMPLE_BASELINE, SIMPLE_BASELINE)


def test_source_is_never_executed_during_comparison(tmp_path):
    marker = tmp_path / "executed.txt"
    payload = (
        f"import pathlib\n"
        f"def test_inert():\n"
        f"    pathlib.Path({str(marker)!r}).write_text('ran')\n"
        f"    assert True\n"
    )
    result = compare_test_identity(payload, [OTHER_BASELINE])
    assert result.status == "distinct"
    assert not marker.exists()


def test_re_compile_attribute_call_is_allowed_and_external_fixture_names_stay_distinct():
    regex_test = "import re\n\ndef test_pattern():\n    assert re.compile('a+').match('aaa')\n"
    assert compare_test_identity(regex_test, [OTHER_BASELINE]).status == "distinct"
    assert compare_test_identity(
        "def test_a(fixture_a):\n    assert fixture_a == 1\n",
        ["def test_b(fixture_b):\n    assert fixture_b == 1\n"],
    ).status == "distinct"

