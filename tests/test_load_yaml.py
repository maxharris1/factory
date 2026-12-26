import pytest
import yaml

from lib import orch_yml
from lib.factory_md import trust_front_matter_changed
from lib.load import ALIAS_NODES_MAX, UniqueKeyLoader, load_yaml

MALFORMED = [
    "broken: [\n",
    "a: 1\na: 2\n",
    "key: *missing\n",
    "? [a, b]\n: value\n",
    "? {a: 1}\n: value\n",
    "{[a]: 1}\n",
    "outer:\n  ? - a\n  : 1\n",
    "a: !!int zz\n",
    "a: !!float zz\n",
    "a: !!timestamp 2020-13-45\n",
    "a: !!timestamp zz\n",
    "a: !!bool zz\n",
    "a: !!int +\n",
    "a: 1" + "0" * 5000 + "\n",
    "[" * 20000 + "]" * 20000,
    "{a: " * 5000 + "1" + "}" * 5000,
]


@pytest.mark.parametrize("text", MALFORMED)
def test_malformed_yaml_raises_only_yaml_error(text: str) -> None:
    with pytest.raises(yaml.YAMLError):
        load_yaml(text)


SAFE_TAGS = sorted(tag for tag in UniqueKeyLoader.yaml_constructors if tag)
JUNK = ["zz", "+", "-", "0x", "0b", "0o", ":", "1:", "1:2:", "!", "=", "_", ".", "1e", "2020-", "2020-1-1T", "[a]", "{a: 1}"]


@pytest.mark.parametrize("tag", SAFE_TAGS)
@pytest.mark.parametrize("junk", JUNK)
def test_any_tag_on_any_junk_value_raises_only_yaml_error(tag: str, junk: str) -> None:
    try:
        load_yaml(f"a: !<{tag}> {junk}\n")
    except yaml.YAMLError:
        pass


def test_well_formed_yaml_still_loads() -> None:
    assert load_yaml("a: [1, 2]\nb: {c: d}\n") == {"a": [1, 2], "b": {"c": "d"}}


def repeated(levels: int, width: int = 10) -> str:
    lines = ["l0: &l0 [1]"]
    lines += [f"l{n}: &l{n} [{', '.join([f'*l{n - 1}'] * width)}]" for n in range(1, levels + 1)]
    return "\n".join(lines) + "\n"


def test_aliases_load_until_they_repeat_too_much_of_the_document() -> None:
    assert load_yaml(repeated(2))["l2"] == [[[1]] * 10] * 10

    with pytest.raises(yaml.YAMLError, match="aliases repeat too much"):
        load_yaml(repeated(5))
    with pytest.raises(yaml.YAMLError, match="contains it"):
        load_yaml("a: &a [*a]\n")


def test_a_large_document_without_aliases_loads() -> None:
    assert len(load_yaml("- 1\n" * (ALIAS_NODES_MAX + 5))) == ALIAS_NODES_MAX + 5


def test_a_trust_read_treats_refused_aliases_as_unreadable() -> None:
    assert orch_yml.trust_values(repeated(5)) is None
    assert orch_yml.trust_changed("projects: []\n", repeated(5)) is None
    base = "---\nhold:\n  approver: max\n---\n"
    assert trust_front_matter_changed(base, f"---\n{repeated(5)}---\n") is True


def test_a_repeated_text_is_parsed_once_and_each_caller_gets_its_own_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    parses: list[str] = []
    real = yaml.load
    monkeypatch.setattr(yaml, "load", lambda text, Loader: parses.append(text) or real(text, Loader=Loader))
    text = "once: &x {a: [1], on: 2020-01-02}\nagain: *x\n"
    first, second = load_yaml(text), load_yaml(text)
    assert first == second and parses == [text]
    assert first["once"] is first["again"]
    first["once"]["a"].append(2)
    assert second == load_yaml(text) == real(text, Loader=UniqueKeyLoader)

    for _ in range(2):
        with pytest.raises(yaml.YAMLError):
            load_yaml("once: 1\nonce: 2\n")
    assert parses[1:] == ["once: 1\nonce: 2\n"] * 2
