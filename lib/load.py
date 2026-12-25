"""YAML loading for orch.yml and factory.md front matter."""

from __future__ import annotations

import functools
import pickle
from dataclasses import dataclass

import yaml
from yaml.composer import ComposerError
from yaml.constructor import ConstructorError


@dataclass(frozen=True)
class Finding:
    severity: str
    message: str

    def format(self, path: str) -> str:
        if self.severity == "warning":
            return f"{path}: warning: {self.message}"
        if self.severity == "error":
            return f"{path}: {self.message}"
        raise ValueError(self.severity)


def is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


ALIAS_NODES_MAX = 10_000


class UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys and aliases that repeat too much of the document."""

    def get_single_node(self) -> yaml.Node | None:
        node = super().get_single_node()
        if node is not None:
            _check_aliases(node)
        return node


def _check_aliases(root: yaml.Node) -> None:
    """Refuse a document whose aliases, written out in full, add over ALIAS_NODES_MAX nodes."""
    sizes: dict[yaml.Node, int] = {}

    def size(node: yaml.Node) -> int:
        if node in sizes:
            if sizes[node] == 0:
                raise ComposerError(None, None, "an alias names a node that contains it", node.start_mark)
            return sizes[node]
        sizes[node] = 0
        children: list[yaml.Node] = []
        if isinstance(node, yaml.MappingNode):
            children = [part for pair in node.value for part in pair]
        elif isinstance(node, yaml.SequenceNode):
            children = node.value
        sizes[node] = 1 + sum(map(size, children))
        return sizes[node]

    if size(root) > len(sizes) + ALIAS_NODES_MAX:
        raise ComposerError(None, None, "aliases repeat too much of the document", root.start_mark)


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.Node, deep: bool = False) -> dict:
    mapping: dict = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            hash(key)
        except TypeError as exc:
            raise ConstructorError(
                "while constructing a mapping", node.start_mark, f"unhashable key ({exc})", key_node.start_mark
            ) from exc
        if key in mapping:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping,
)


@functools.lru_cache(maxsize=32)
def _packed(text: str) -> bytes:
    return pickle.dumps(yaml.load(text, Loader=UniqueKeyLoader), pickle.HIGHEST_PROTOCOL)


def load_yaml(text: str) -> object:
    """The parsed document; any malformed text raises yaml.YAMLError.

    The poller and dashboard read the same few files again and again, so the last
    documents parsed are kept. Each call returns its own copy. Errors are not kept.
    """
    try:
        return pickle.loads(_packed(text))
    except yaml.YAMLError:
        raise
    except Exception as exc:
        raise yaml.YAMLError(f"invalid YAML: {exc}") from exc


def split_front_matter(text: str) -> tuple[str, str]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise ValueError("missing YAML front matter")
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            raw = "".join(lines[1:index])
            body = "".join(lines[index + 1 :])
            return raw, body
    raise ValueError("unterminated YAML front matter")
