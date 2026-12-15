import pytest

from lib.eval_build_trial import Observation
from lib.eval_challenge_observation import ControlObservation, PytestControl

pytest_plugins = ["pytester"]

INSERTION_ORDER = "def dedupe(xs): return list(dict.fromkeys(xs))"
SORTED_UNIQUE = "def dedupe(xs): return sorted(set(xs))"


def observe(pytester, source, *args, cost_usd=0.25, **expected):
    pytester.makepyfile(test_proposal=source)
    control = PytestControl()
    run = pytester.runpytest_inprocess(
        "--disable-plugin-autoload", "--confcutdir=.", *args, plugins=[control]
    )
    run.assert_outcomes(**expected)
    return control.observation(cost_usd=cost_usd)


@pytest.mark.parametrize(("implementation", "outcomes"), [
    pytest.param(INSERTION_ORDER, ("pass", "pass"), id="two-passes"),
    pytest.param(SORTED_UNIQUE, ("fail", "pass"), id="failure-and-pass"),
])
def test_external_fixture_expansion(pytester, implementation, outcomes):
    pytester.makeconftest("""
        import pytest

        @pytest.fixture(params=[[3, 1, 3], [1, 1, 2]])
        def xs(request):
            return request.param
    """)
    result = observe(
        pytester, implementation + "\ndef test_order(xs): assert dedupe(xs)[0] == xs[0]",
        passed=outcomes.count("pass"), failed=outcomes.count("fail"),
    )
    assert result.collected == 2
    assert result.outcomes == outcomes
    assert result.cost_usd == 0.25
    assert result.single is None


@pytest.mark.parametrize("name", ["TEST_INPUT", "INPUT"])
@pytest.mark.parametrize(("implementation", "actual"), [
    pytest.param(INSERTION_ORDER, "pass", id="pass"),
    pytest.param(SORTED_UNIQUE, "fail", id="assertion-failure"),
])
def test_one_case_preserves_observation(pytester, name, implementation, actual):
    source = f"{implementation}\n{name} = [3, 1, 3]\ndef test_order(): assert dedupe({name}) == [3, 1]"
    result = observe(pytester, source, passed=int(actual == "pass"), failed=int(actual == "fail"))
    assert result.collected == 1
    assert result.single == Observation(actual, cost_usd=0.25)


def test_missing_cost_preserves_the_assertion_failure(pytester):
    result = observe(pytester, "def test_order(): assert False", cost_usd=None, failed=1)
    assert result.single == Observation("fail", cost_usd=None)


@pytest.mark.parametrize("count", [None, True, 1.0])
def test_unknown_or_invalid_count_cannot_certify_a_failure(count):
    result = ControlObservation(collected=count, outcomes=("fail",), cost_usd=0.5, runner_error=False)
    assert result.single is None


@pytest.mark.parametrize(("source", "expected"), [
    pytest.param("INPUT = [1]", {}, id="no-cases"),
    pytest.param("def test_bad(:", {"errors": 1}, id="collection-error"),
    pytest.param("import pytest\ndef test_skip(): pytest.skip()", {"skipped": 1}, id="skip"),
    pytest.param("def setup_function(): assert False\ndef test_ok(): assert True", {"errors": 1}, id="setup-error"),
    pytest.param("def test_error(): raise ValueError", {"failed": 1}, id="call-error"),
    pytest.param("import pytest\n@pytest.mark.xfail\ndef test_xpass(): assert True", {"xpassed": 1}, id="xpass"),
])
def test_missing_assertion_evidence(pytester, source, expected):
    result = observe(pytester, source, **expected)
    assert result.outcomes == ()
    assert result.single is None


def test_stopping_after_one_failure_does_not_hide_other_cases(pytester):
    source = "def test_first(): assert False\ndef test_second(): assert True"
    result = observe(pytester, source, "-x", failed=1)
    assert result.collected == 2
    assert result.outcomes == ("fail",)
    assert result.single is None


def test_collection_error_invalidates_a_lone_pass(pytester):
    pytester.makepyfile(test_broken="def test_bad(:")
    result = observe(
        pytester, "def test_ok(): assert True", "--continue-on-collection-errors", passed=1, errors=1,
    )
    assert result.outcomes == ("pass",)
    assert result.single is None


def test_teardown_error_invalidates_a_lone_failure(pytester):
    pytester.makeconftest("""
        import pytest

        @pytest.fixture(autouse=True)
        def cleanup():
            yield
            raise RuntimeError
    """)
    result = observe(pytester, "def test_order(): assert False", failed=1, errors=1)
    assert result.outcomes == ("fail",)
    assert result.single is None
