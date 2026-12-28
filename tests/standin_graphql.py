"""A small GraphQL executor for the stand-in GitHub and Linear servers.

A type is a dict of its fields. A field's value may be a callable, which gets the
field's arguments. Selecting a field the dict lacks, or passing an argument the
callable does not take, raises Unsupported: a stand-in that answered null would
let a query it does not model look like an empty result.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_TOKEN = re.compile(r'\.\.\.|"(?:[^"\\]|\\.)*"|-?[0-9]+(?:\.[0-9]+)?|[A-Za-z_][A-Za-z0-9_]*|[{}()\[\]:!=$|@&]')
_IGNORED = re.compile(r"(?:[\s,\ufeff]|#[^\n]*)*")
_CONSTANTS = {"true": True, "false": False, "null": None}


class Unsupported(Exception):
    """The query needs something the stand-in does not model."""


class QueryError(Exception):
    """An error the real server would report beside data."""

    def __init__(self, message: str, kind: str = "NOT_FOUND"):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Variable:
    name: str


@dataclass(frozen=True)
class Field:
    alias: str
    name: str
    arguments: Mapping[str, Any]
    selection: tuple[Field | Spread, ...]


@dataclass(frozen=True)
class Spread:
    fragment: str | None
    on_type: str | None
    selection: tuple[Field | Spread, ...]


@dataclass(frozen=True)
class Document:
    operation: str
    selection: tuple[Field | Spread, ...]
    fragments: Mapping[str, Spread]


class _Parser:
    def __init__(self, text: str):
        self.tokens: list[str] = []
        at = _IGNORED.match(text).end()  # type: ignore[union-attr]
        while at < len(text):
            match = _TOKEN.match(text, at)
            if match is None:
                raise Unsupported(f"GraphQL syntax at {text[at:at + 40]!r}")
            self.tokens.append(match.group())
            at = _IGNORED.match(text, match.end()).end()  # type: ignore[union-attr]
        self.at = 0

    def peek(self) -> str:
        return self.tokens[self.at] if self.at < len(self.tokens) else ""

    def next(self, wanted: str | None = None) -> str:
        token = self.peek()
        if not token or (wanted is not None and token != wanted):
            raise Unsupported(f"GraphQL syntax: wanted {wanted or 'a token'}, got {token or 'the end'}")
        self.at += 1
        return token

    def document(self) -> Document:
        operation: tuple[str, tuple[Field | Spread, ...]] | None = None
        fragments: dict[str, Spread] = {}
        while self.peek():
            if self.peek() == "fragment":
                self.next()
                name = self.next()
                self.next("on")
                fragments[name] = Spread(None, self.next(), self.selection())
                continue
            if operation is not None:
                raise Unsupported("more than one GraphQL operation")
            kind = "query" if self.peek() == "{" else self.next()
            if kind not in ("query", "mutation"):
                raise Unsupported(f"GraphQL operation {kind}")
            while self.peek() not in ("{", ""):  # its name and variable types
                self.next()
            operation = (kind, self.selection())
        if operation is None:
            raise Unsupported("no GraphQL operation")
        return Document(*operation, fragments)

    def selection(self) -> tuple[Field | Spread, ...]:
        self.next("{")
        found: list[Field | Spread] = []
        while self.peek() != "}":
            if self.peek() == "...":
                self.next()
                if self.peek() == "on":
                    self.next()
                    found.append(Spread(None, self.next(), self.selection()))
                else:
                    found.append(Spread(self.next(), None, ()))
                continue
            alias = name = self.next()
            if self.peek() == ":":
                self.next()
                name = self.next()
            arguments: dict[str, Any] = {}
            if self.peek() == "(":
                self.next()
                while self.peek() != ")":
                    key = self.next()
                    self.next(":")
                    arguments[key] = self.value()
                self.next(")")
            found.append(Field(alias, name, arguments, self.selection() if self.peek() == "{" else ()))
        self.next("}")
        return tuple(found)

    def value(self) -> Any:
        token = self.next()
        if token == "$":
            return Variable(self.next())
        if token == "[":
            items = []
            while self.peek() != "]":
                items.append(self.value())
            self.next("]")
            return items
        if token == "{":
            fields: dict[str, Any] = {}
            while self.peek() != "}":
                key = self.next()
                self.next(":")
                fields[key] = self.value()
            self.next("}")
            return fields
        if token.startswith('"'):
            return json.loads(token)
        if token in _CONSTANTS:
            return _CONSTANTS[token]
        if re.fullmatch(r"-?[0-9]+", token):
            return int(token)
        if re.fullmatch(r"-?[0-9.]+", token):
            return float(token)
        return token  # an enum value


def _bound(value: Any, variables: Mapping[str, Any]) -> Any:
    if isinstance(value, Variable):
        return variables.get(value.name)
    if isinstance(value, list):
        return [_bound(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: _bound(item, variables) for key, item in value.items()}
    return value


class _Run:
    def __init__(self, document: Document, variables: Mapping[str, Any]):
        self.document = document
        self.variables = variables
        self.errors: list[dict[str, Any]] = []

    def select(
        self, source: Any, selection: Sequence[Field | Spread], path: tuple[str | int, ...]
    ) -> Any:
        if source is None:
            return None
        if isinstance(source, (list, tuple)):
            return [self.select(item, selection, (*path, index)) for index, item in enumerate(source)]
        if not isinstance(source, Mapping):
            raise Unsupported(f"{'.'.join(map(str, path))} has no fields")
        found: dict[str, Any] = {}
        for item in selection:
            if isinstance(item, Spread):
                spread = item if item.fragment is None else self.document.fragments[item.fragment]
                if source.get("__typename", spread.on_type) == spread.on_type:
                    found.update(self.select(source, spread.selection, path))
                continue
            here = (*path, item.alias)
            if item.name not in source:
                raise Unsupported(f"field {source.get('__typename', '')}.{item.name}")
            value = source[item.name]
            arguments = _bound(dict(item.arguments), self.variables)
            try:
                if callable(value):
                    value = value(**arguments)
                elif arguments:
                    raise Unsupported(f"arguments {sorted(arguments)} of {item.name}")
                elif isinstance(value, (dict, list, tuple)) and not item.selection:
                    raise Unsupported(f"{item.name} needs a selection")
                found[item.alias] = self.select(value, item.selection, here) if item.selection else value
            except QueryError as error:
                self.errors.append({"type": error.kind, "path": list(here), "message": str(error)})
                found[item.alias] = None
            except TypeError as error:
                raise Unsupported(f"{item.name}{sorted(arguments)}: {error}") from error
        return found


def execute(
    text: str,
    variables: Mapping[str, Any],
    query: Mapping[str, Any],
    mutation: Mapping[str, Any],
) -> dict[str, Any]:
    document = _Parser(text).document()
    run = _Run(document, variables)
    root = mutation if document.operation == "mutation" else query
    answer: dict[str, Any] = {"data": run.select(root, document.selection, ())}
    if run.errors:
        answer["errors"] = run.errors
    return answer


def connection(nodes: Sequence[Any]) -> Callable[..., dict[str, Any]]:
    """The field for a paged list, with a cursor that is a position in it."""

    def page(first: int | None = None, last: int | None = None, after: str | None = None) -> dict[str, Any]:
        start = int(after) + 1 if after else 0
        rest = list(nodes[start:])
        shown = rest if first is None else rest[:first]
        if last is not None:
            shown = shown[-last:]
        end = start + len(shown)
        return {
            "totalCount": len(nodes),
            "nodes": shown,
            "pageInfo": {"hasNextPage": first is not None and end < len(nodes),
                         "endCursor": str(end - 1) if shown else None},
        }

    return page
