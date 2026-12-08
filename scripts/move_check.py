"""Proves a pure move changed nothing: every definition or line of a base file reappears verbatim at its destinations.

Run from anywhere in the repo:
`python3 scripts/move_check.py --base <rev> --from lib/feeder.py --to lib/feeder [--allow KEY ...]` compares each
top-level def, class, method and assignment of the base file against the working-tree destinations.
`python3 scripts/move_check.py --base <rev> --from docs/SPEC.md --to docs/guides` checks every non-blank line survives,
counting a line that differs only in its link targets `](...)` as relinked.
`python3 scripts/move_check.py --exports lib.feeder` checks every name the repo imports from the module still resolves.
Exit 0 only if every requested check passes.
"""

from __future__ import annotations

import argparse
import ast
import bisect
import importlib
import importlib.util
import io
import os
import re
import subprocess
import sys
import tokenize
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from markdown_it import MarkdownIt
from markdown_it.helpers import parseLinkDestination, parseLinkLabel
from markdown_it.parser_inline import RuleFuncInlineType
from markdown_it.rules_inline import StateInline, image, link

TYPE_ALIAS = getattr(ast, "TypeAlias", ())


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout


def target_key(targets: Sequence[ast.expr]) -> str:
    names: list[str] = []
    for target in targets:
        parts = target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target]
        names.extend(part.id if isinstance(part, ast.Name) else ast.unparse(part) for part in parts)
    return ",".join(names)


SKIPPED_TOKENS = {tokenize.ENCODING, tokenize.INDENT, tokenize.DEDENT, tokenize.NL, tokenize.ENDMARKER}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
Fingerprint = list[tuple[int, str, int, int]]


def definitions(data: bytes) -> dict[str, list[Fingerprint]]:
    tree = ast.parse(data)
    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    # bytes.splitlines matches the parser's line breaks; str.splitlines also splits on \f and friends.
    lines = [line.decode(encoding) for line in data.splitlines(keepends=True)]
    tokens = [t for t in tokenize.tokenize(io.BytesIO(data).readline) if t.type not in SKIPPED_TOKENS]
    starts = [t.start for t in tokens]

    def char_col(row: int, byte_col: int) -> int:
        return len(lines[row - 1].encode()[:byte_col].decode())

    def span(node: ast.stmt) -> tuple[tuple[int, int], tuple[int, int]]:
        decorators = getattr(node, "decorator_list", [])
        begin = (decorators[0].lineno, 0) if decorators else (node.lineno, char_col(node.lineno, node.col_offset))
        return begin, (node.end_lineno, char_col(node.end_lineno, node.end_col_offset))

    def fingerprint(node: ast.stmt, holes: Sequence[tuple[tuple[int, int], tuple[int, int]]] = ()) -> Fingerprint:
        begin, end = span(node)
        col0 = char_col(node.lineno, node.col_offset)
        kept: Fingerprint = []
        for t in tokens[bisect.bisect_left(starts, begin):bisect.bisect_left(starts, end)]:
            if any(a <= t.start < b for a, b in holes):
                continue
            row = t.start[0] - sum(max(0, min(b[0], t.start[0] - 1) - a[0] + 1) for a, b in holes)
            if t.type == tokenize.NEWLINE:
                kept.append((t.type, "", row - begin[0], 0))
            else:
                # The compiler reads \r\n and \r in source as \n, so a literal spanning lines keeps its value.
                text = t.string.replace("\r\n", "\n").replace("\r", "\n")
                kept.append((t.type, text, row - begin[0], t.start[1] - col0))
        return kept

    found: dict[str, list[Fingerprint]] = {}

    def collect(nodes: Iterable[ast.AST]) -> None:
        for node in nodes:
            if isinstance(node, FUNCTIONS):
                found.setdefault(node.name, []).append(fingerprint(node))
            elif isinstance(node, ast.ClassDef):
                methods = [m for m in node.body if isinstance(m, FUNCTIONS)]
                found.setdefault(node.name, []).append(fingerprint(node, [span(m) for m in methods]))
                for method in methods:
                    found.setdefault(f"{node.name}.{method.name}", []).append(fingerprint(method))
            else:
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    found.setdefault(target_key(targets), []).append(fingerprint(node))
                elif isinstance(node, TYPE_ALIAS):
                    found.setdefault(node.name.id, []).append(fingerprint(node))
                collect(c for c in ast.iter_child_nodes(node) if isinstance(c, (ast.stmt, ast.excepthandler, ast.match_case)))

    collect(tree.body)
    return found


def classify(base: list[Fingerprint], found: list[tuple[str, Fingerprint]]) -> str:
    if not found:
        return "missing"
    if len(found) > len(base):
        return "duplicated"
    return "moved-unchanged" if sorted(base) == sorted(text for _, text in found) else "changed"


def destination_files(root: Path, cwd: Path, paths: Sequence[str], suffix: str) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        full = (cwd / path).resolve()
        files.extend(sorted(full.rglob(f"*{suffix}")) if full.is_dir() else [full])
    return [file.relative_to(root) for file in files]


def check_python(base_data: bytes, root: Path, dests: list[Path], allow: set[str]) -> bool:
    base = definitions(base_data)
    found: dict[str, list[tuple[str, Fingerprint]]] = {}
    for dest in dests:
        for key, texts in definitions((root / dest).read_bytes()).items():
            found.setdefault(key, []).extend((str(dest), text) for text in texts)
    counts = dict.fromkeys(["moved-unchanged", "changed", "missing", "duplicated", "allowed"], 0)
    for key, texts in base.items():
        hits = found.get(key, [])
        status = classify(texts, hits)
        allowed = status != "moved-unchanged" and key in allow
        counts["allowed" if allowed else status] += 1
        where = ",".join(dict.fromkeys(name for name, _ in hits)) or "-"
        print(f"{status}  {key}  {where}{' (allowed)' if allowed else ''}")
    print(", ".join(f"{name} {count}" for name, count in counts.items()))
    return counts["changed"] + counts["missing"] + counts["duplicated"] == 0


def markdown_lines(data: bytes) -> list[str]:
    # CommonMark ends a line at \n, \r\n, or a lone \r.
    return re.split(r"\r\n|\r|\n", data.decode("utf-8"))


def recording_destinations(rule: RuleFuncInlineType, label_offset: int, disable_nested: bool) -> RuleFuncInlineType:
    def record(state: StateInline, silent: bool) -> bool:
        start = state.pos
        matched = rule(state, silent)
        if matched and not silent and state.src[state.pos - 1] == ")":
            pos = parseLinkLabel(state, start + label_offset, disable_nested) + 2
            while state.src[pos] in " \t\n":
                pos += 1
            destination = parseLinkDestination(state.src, pos, state.posMax)
            if destination.ok:
                state.env["destinations"].setdefault(state.src, set()).add((pos, destination.pos))
        return matched

    return record


DESTINATIONS = MarkdownIt("commonmark")
DESTINATIONS.inline.ruler.at("link", recording_destinations(link, 0, True))
DESTINATIONS.inline.ruler.at("image", recording_destinations(image, 1, False))
HEADING_CLOSE = re.compile(r"(?:[ \t]+#+)?[ \t]*")


def content_column(source: str, content: str) -> int | None:
    stripped = content.lstrip()
    shift = len(content) - len(stripped)
    for column in range(len(source) - len(stripped), -1, -1):
        if source.startswith(stripped, column) and HEADING_CLOSE.fullmatch(source, column + len(stripped)):
            return column - shift
    return None


def unlinked(lines: list[str]) -> list[str]:
    env: dict = {"destinations": {}}
    spans: dict[int, list[tuple[int, int]]] = {}
    for token in DESTINATIONS.parse("\n".join(lines), env):
        found = env["destinations"].get(token.content, ())
        if not found or token.map is None:
            continue
        content_lines = token.content.split("\n")
        starts = [0]
        for content_line in content_lines:
            starts.append(starts[-1] + len(content_line) + 1)
        for begin, end in found:
            k = bisect.bisect_right(starts, begin) - 1
            row = token.map[0] + k
            column = content_column(lines[row], content_lines[k])
            if column is not None:
                spans.setdefault(row, []).append((column + begin - starts[k], column + end - starts[k]))
    blanked = list(lines)
    for row, cuts in spans.items():
        for begin, end in sorted(cuts, reverse=True):
            blanked[row] = blanked[row][:begin] + blanked[row][end:]
    return blanked


def check_markdown(base_data: bytes, root: Path, dests: list[Path]) -> bool:
    present: set[str] = set()
    relinkable: set[str] = set()
    for dest in dests:
        lines = markdown_lines((root / dest).read_bytes())
        present.update(lines)
        relinkable.update(unlinked(lines))
    base = markdown_lines(base_data)
    relinked = missing = 0
    for n, (line, key) in enumerate(zip(base, unlinked(base)), 1):
        if not line.strip() or line in present:
            continue
        if key in relinkable:
            relinked += 1
            print(f"relinked line {n}: {line}")
        else:
            missing += 1
            print(f"missing line {n}: {line}")
    print(f"relinked lines: {relinked}")
    print(f"missing lines: {missing}")
    return missing == 0


def is_python(root: Path, path: str) -> bool:
    if path.endswith(".py"):
        return True
    try:
        with open(root / path, "rb") as handle:
            first = handle.readline()
    except OSError:
        return False
    return first.startswith(b"#!") and b"python" in first


SCOPES = (*FUNCTIONS, ast.ClassDef, ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
UNBOUND = ""
Values = frozenset[str | None]
State = dict[str, Values] | None


def merge(*states: State) -> State:
    live = [state for state in states if state is not None]
    if not live:
        return None
    keys = {key for state in live for key in state}
    return {key: frozenset().union(*(state.get(key, {UNBOUND}) for state in live)) for key in keys}


@dataclass
class Scope:
    kind: str
    names: set[str]
    declared: dict[str, str]
    state: State
    loops: list[tuple[list[State], list[State]]] = field(default_factory=list)
    trys: list[list[State]] = field(default_factory=list)
    exits: list[State] = field(default_factory=list)


def scope_nodes(body: Iterable[ast.AST]) -> Iterable[ast.AST]:
    stack = list(body)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def body_of(fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> list[ast.AST]:
    return fn.body if isinstance(fn.body, list) else [fn.body]


def runs_after_call(fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> bool:
    return isinstance(fn, ast.AsyncFunctionDef) or any(
        isinstance(n, (ast.Yield, ast.YieldFrom, ast.Await)) for n in scope_nodes(body_of(fn))
    )


class ModuleUses(ast.NodeVisitor):
    def __init__(self, path: str, module: str) -> None:
        self.package = Path(path).parent.parts
        self.module = module
        self.chain: list[Scope] = []
        self.function_bodies: list[tuple[list[Scope], ast.AST, list[str], int]] = []
        self.queued: set[int] = set()
        self.uses: dict[tuple[int, int, str], bool] = {}
        self.calls: dict[str, list[State]] = {}
        self.escaped: set[str] = set()
        self.children: dict[str, list[str]] = {}
        self.call_at: dict[str, int] = {}
        self.history: list[State] = []
        self.since = 0
        self.recording = True
        self.lazy_annotations = False

    @property
    def scope(self) -> Scope:
        return self.chain[-1]

    def source(self, node: ast.ImportFrom) -> str:
        base = self.package[:max(0, len(self.package) - node.level + 1)] if node.level else ()
        return ".".join([*base, *([node.module] if node.module else [])])

    def local_names(self, nodes: Iterable[ast.AST]) -> tuple[set[str], dict[str, str]]:
        names: set[str] = set()
        declared: dict[str, str] = {}
        stack = list(nodes)
        while stack:
            node = stack.pop()
            if isinstance(node, ast.Import):
                names.update(a.asname or a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.update(a.asname or a.name for a in node.names if a.name != "*")
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                declared.update(dict.fromkeys(node.names, "global" if isinstance(node, ast.Global) else "nonlocal"))
            elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                names.add(node.id)
            elif isinstance(node, (*FUNCTIONS, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                names.add(node.name)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                names.add(node.rest)
            if not isinstance(node, SCOPES):
                stack.extend(ast.iter_child_nodes(node))
        return names - set(declared), declared

    def enter(self, kind: str, nodes: Sequence[ast.AST], params: Sequence[str] = ()) -> Scope:
        names, declared = self.local_names(nodes)
        bound = [name for name in params if name not in declared]
        scope = Scope(kind, names | set(bound), declared, dict.fromkeys(bound, frozenset({None})))
        self.chain.append(scope)
        return scope

    def bind(self, name: str, value: str | None = None, scope: Scope | None = None) -> None:
        scope = scope or self.scope
        if name not in scope.declared and scope.state is not None:
            scope.state = {**scope.state, name: frozenset({value})}

    def values(self, scope: Scope, name: str) -> Values:
        return frozenset() if scope.state is None else scope.state.get(name, frozenset({UNBOUND}))

    def lookup(self, name: str) -> set[str]:
        for depth, scope in enumerate(reversed(self.chain)):
            if depth and scope.kind == "class":
                continue
            kind = scope.declared.get(name)
            if kind == "global":
                return {v for v in self.values(self.chain[0], name) if v}
            if kind == "nonlocal" or name not in scope.names:
                continue
            found = self.values(scope, name)
            hits = {v for v in found if v}
            if UNBOUND in found and scope.kind == "class":
                hits |= {v for v in self.values(self.chain[0], name) if v}
            return hits
        return set()

    def resolve(self, node: ast.expr) -> set[str]:
        if isinstance(node, ast.Name):
            return self.lookup(node.id)
        if isinstance(node, ast.Attribute):
            return {f"{prefix}.{node.attr}" for prefix in self.resolve(node.value)}
        return set()

    def use(self, node: ast.AST, name: str, imported: bool) -> None:
        key = (node.lineno, node.col_offset, name)
        self.uses[key] = self.uses.get(key, False) or imported

    def child_imported(self, child: str) -> bool:
        key = f"import {child}"
        return any(scope.state and key in scope.state and UNBOUND not in scope.state[key] for scope in self.chain)

    def attribute_use(self, node: ast.Attribute) -> None:
        if self.module in self.resolve(node.value):
            self.use(node, node.attr, self.child_imported(node.attr))

    def in_function(self) -> bool:
        return any(scope.kind == "function" for scope in self.chain)

    def imported_children(self, node: ast.Import | ast.ImportFrom) -> list[str]:
        if isinstance(node, ast.Import):
            sources = [alias.name for alias in node.names]
        else:
            sources = [self.source(node)]
            if sources[0] == self.module:
                return [alias.name for alias in node.names if alias.name != "*"]
        prefix = f"{self.module}."
        return [name[len(prefix):].split(".")[0] for name in sources if name.startswith(prefix)]

    def import_children(self, children: Iterable[str]) -> None:
        for child in children:
            self.bind(f"import {child}", child, self.chain[0])

    def run(self, body: Iterable[ast.stmt]) -> None:
        for stmt in body:
            self.visit(stmt)
            for collected in self.scope.trys:
                collected.append(self.scope.state)
            if self.recording and self.scope is self.chain[0]:
                self.history.append(self.scope.state)

    def branch(self, start: State, body: Iterable[ast.stmt]) -> State:
        self.scope.state = start
        self.run(body)
        return self.scope.state

    def finish(self, body: Iterable[ast.stmt]) -> None:
        self.run(body)
        self.scope.state = merge(self.scope.state, *self.scope.exits)

    def visit_Module(self, node: ast.Module) -> None:
        self.lazy_annotations = any(
            isinstance(s, ast.ImportFrom) and s.module == "__future__" and any(a.name == "annotations" for a in s.names)
            for s in node.body
        )
        functions = [fn for fn in ast.walk(node) if isinstance(fn, (*FUNCTIONS, ast.Lambda))]
        names_read_in_functions = {
            n.id for fn in functions for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
        }
        module = self.enter("module", node.body)
        self.finish(node.body)
        self.recording = False
        while self.function_bodies:
            chain, fn, params, since = self.function_bodies.pop(0)
            marker = f"def {id(fn)}"
            states = self.calls.get(marker, [])
            body = body_of(fn)
            pinned = len(chain) == 1 and marker not in self.escaped and getattr(fn, "name", None) not in names_read_in_functions
            if pinned and not states:
                states = [module.state]
            else:
                since = self.call_at[marker] if pinned else since
                if not pinned or runs_after_call(fn):
                    states = [*states, *self.history[since:], module.state]
            self.since = since
            self.chain = [replace(module, state=merge(*states), loops=[], trys=[], exits=[]), *chain[1:]]
            self.enter("function", body, params)
            if isinstance(fn.body, list):
                self.finish(body)
            else:
                self.visit(fn.body)

    def visit_Import(self, node: ast.Import | ast.ImportFrom) -> None:
        children = self.imported_children(node)
        for child in children:
            self.use(node, child, True)
        self.import_children(children)
        if isinstance(node, ast.ImportFrom):
            source = self.source(node)
            for alias in node.names:
                if alias.name != "*":
                    self.bind(alias.asname or alias.name, f"{source}.{alias.name}")
            return
        for alias in node.names:
            if alias.asname:
                self.bind(alias.asname, alias.name)
            else:
                self.bind(alias.name.split(".")[0], alias.name.split(".")[0])

    visit_ImportFrom = visit_Import

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if not isinstance(node.ctx, ast.Store):
            self.attribute_use(node)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.escaped.update(self.lookup(node.id))
        else:
            self.bind(node.id)

    def visit_Call(self, node: ast.Call) -> None:
        targets = self.lookup(node.func.id) if isinstance(node.func, ast.Name) else set()
        if not targets or self.in_function():
            self.generic_visit(node)
        else:
            for target in targets:
                self.calls.setdefault(target, []).append(self.chain[0].state)
                self.call_at.setdefault(target, len(self.history))
            for arg in [*node.args, *node.keywords]:
                self.visit(arg)
        self.import_children(child for target in targets for child in self.children.get(target, []))

    def visit_Assign(self, node: ast.Assign | ast.AugAssign | ast.AnnAssign | ast.NamedExpr) -> None:
        targets = getattr(node, "targets", [getattr(node, "target", None)])
        if isinstance(node, ast.AnnAssign) and node.value is None and isinstance(node.target, ast.Name):
            targets = []
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Attribute):
            self.attribute_use(node.target)
        annotation = getattr(node, "annotation", None)
        if self.lazy_annotations or self.scope.kind == "function":
            annotation = None
        for expr in [annotation, node.value, *targets]:
            if expr is not None:
                self.visit(expr)
        if isinstance(node.value, ast.Lambda) and len(targets) == 1 and isinstance(targets[0], ast.Name):
            self.bind(targets[0].id, f"def {id(node.value)}")

    visit_AugAssign = visit_AnnAssign = visit_NamedExpr = visit_Assign

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        args = node.args
        arguments = [a for a in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg] if a]
        annotations = [] if self.lazy_annotations else [a.annotation for a in arguments] + [getattr(node, "returns", None)]
        decorators = getattr(node, "decorator_list", [])
        for expr in [*decorators, *args.defaults, *args.kw_defaults, *annotations]:
            if expr is not None:
                self.visit(expr)
        params = [a.arg for a in arguments]
        if not runs_after_call(node):
            self.children[f"def {id(node)}"] = [
                child for n in scope_nodes(body_of(node)) if isinstance(n, (ast.Import, ast.ImportFrom))
                for child in self.imported_children(n)
            ]
        if id(node) not in self.queued:
            self.queued.add(id(node))
            since = len(self.history) if self.recording else self.since
            self.function_bodies.append((list(self.chain), node, params, since))
        if decorators:
            self.escaped.add(f"def {id(node)}")
        if not isinstance(node, ast.Lambda):
            self.bind(node.name, f"def {id(node)}")

    visit_AsyncFunctionDef = visit_Lambda = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for expr in [*node.decorator_list, *node.bases, *node.keywords]:
            self.visit(expr)
        self.enter("class", node.body)
        self.run(node.body)
        self.chain.pop()
        self.bind(node.name)

    def visit_ListComp(self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> None:
        first, *rest = node.generators
        self.visit(first.iter)
        targets = [n.id for g in node.generators for n in ast.walk(g.target) if isinstance(n, ast.Name)]
        self.chain.append(Scope("comprehension", set(targets), {}, dict.fromkeys(targets, frozenset({None}))))
        parts = [first.target, *first.ifs, *rest, *(getattr(node, f) for f in ("elt", "key", "value") if hasattr(node, f))]
        for part in parts:
            self.visit(part)
        self.chain.pop()

    visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_ListComp

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        start = self.scope.state
        taken = self.branch(start, node.body)
        self.scope.state = merge(taken, self.branch(start, node.orelse))

    def loop(self, node: ast.For | ast.AsyncFor | ast.While) -> None:
        start = entry = self.scope.state
        for _ in range(2):
            self.scope.state = entry
            if isinstance(node, ast.While):
                self.visit(node.test)
            else:
                self.visit(node.target)
            self.scope.loops.append(([], []))
            self.run(node.body)
            breaks, continues = self.scope.loops.pop()
            entry = merge(start, self.scope.state, *continues)
        endless = isinstance(node, ast.While) and isinstance(node.test, ast.Constant) and bool(node.test.value)
        self.scope.state = merge(*([] if endless else [self.branch(entry, node.orelse)]), *breaks)

    def visit_For(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        self.loop(node)

    visit_AsyncFor = visit_For

    def visit_While(self, node: ast.While) -> None:
        self.visit(node.test)
        self.loop(node)

    def visit_Break(self, node: ast.Break) -> None:
        self.scope.loops[-1][0].append(self.scope.state)
        self.scope.state = None

    def visit_Continue(self, node: ast.Continue) -> None:
        self.scope.loops[-1][1].append(self.scope.state)
        self.scope.state = None

    def visit_Return(self, node: ast.Return | ast.Raise) -> None:
        self.generic_visit(node)
        self.scope.exits.append(self.scope.state)
        self.scope.state = None

    visit_Raise = visit_Return

    def visit_Try(self, node: ast.Try) -> None:
        start = self.scope.state
        self.scope.trys.append([start])
        self.run(node.body)
        raised = merge(*self.scope.trys.pop())
        ends = [self.branch(self.scope.state, node.orelse)]
        for handler in node.handlers:
            self.scope.state = raised
            if handler.type:
                self.visit(handler.type)
            if handler.name:
                self.bind(handler.name)
            self.run(handler.body)
            ends.append(self.scope.state)
        self.scope.state = merge(*ends)
        if node.finalbody:
            self.scope.state = self.branch(merge(*ends, raised), node.finalbody)

    visit_TryStar = visit_Try

    def visit_With(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            self.visit(item)
        self.run(node.body)

    visit_AsyncWith = visit_With

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        start = self.scope.state
        ends = [start]
        for case in node.cases:
            self.scope.state = start
            self.visit(case.pattern)
            if case.guard:
                self.visit(case.guard)
            self.run(case.body)
            ends.append(self.scope.state)
        self.scope.state = merge(*ends)

    def visit_MatchAs(self, node: ast.MatchAs | ast.MatchStar | ast.MatchMapping) -> None:
        self.generic_visit(node)
        name = node.rest if isinstance(node, ast.MatchMapping) else node.name
        if name:
            self.bind(name)

    visit_MatchStar = visit_MatchMapping = visit_MatchAs


def resolves(loaded: object, module: str, name: str, child_ok: bool) -> bool:
    if hasattr(loaded, name):
        return True
    if not child_ok or not hasattr(loaded, "__path__"):
        return False
    try:
        return importlib.util.find_spec(f"{module}.{name}") is not None
    except (ImportError, ValueError):
        return False


def _collect_module_uses(root: Path, module: str) -> list[tuple[str, int, str, bool]]:
    uses: list[tuple[str, int, str, bool]] = []
    listed = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0")
    for path in map(os.fsdecode, filter(None, listed)):
        if not (root / path).is_file() or not is_python(root, path):
            continue
        try:
            tree = ast.parse((root / path).read_bytes())
        except (SyntaxError, ValueError) as error:
            print(f"skipped {path}: {error}")
            continue
        visitor = ModuleUses(path, module)
        visitor.visit(tree)
        uses.extend(
            (path, line, name, imported)
            for (line, _, name), imported in sorted(visitor.uses.items())
        )
    return uses


def _reexported_names(root: Path, module: str) -> tuple[str | None, list[str]]:
    rel_file = Path(*module.split(".")).with_suffix(".py")
    rel_pkg = Path(*module.split(".")) / "__init__.py"
    target = rel_file if (root / rel_file).is_file() else (rel_pkg if (root / rel_pkg).is_file() else None)
    if target is None:
        return None, []
    tree = ast.parse((root / target).read_bytes())
    names: list[str] = []
    seen: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                if bound not in seen:
                    seen.add(bound)
                    names.append(bound)
    return target.as_posix(), names


def report_unused_exports(root: Path, module: str) -> bool:
    """List top-level re-exported names in `module` with zero production callers outside tests/."""
    rel, reexports = _reexported_names(root, module)
    if rel is None:
        print(f"module source not found for {module}")
        return False
    uses = _collect_module_uses(root, module)
    prod_used: set[str] = set()
    test_used: set[str] = set()
    for path, _line, name, _child_ok in uses:
        if path == rel:
            continue
        if path.startswith("tests/"):
            test_used.add(name)
        else:
            prod_used.add(name)
    zero_anywhere = sorted(name for name in reexports if name not in prod_used and name not in test_used)
    test_only = sorted(name for name in reexports if name not in prod_used and name in test_used)
    for name in zero_anywhere:
        print(f"unused-export (no callers): {module}.{name}")
    for name in test_only:
        print(f"unused-export (tests only): {module}.{name}")
    print(
        f"unused-exports: {len(reexports)} re-exports, "
        f"{len(zero_anywhere)} unreferenced, {len(test_only)} test-only"
    )
    return True


def check_exports(root: Path, module: str) -> bool:
    uses = _collect_module_uses(root, module)
    sys.path.insert(0, str(root))
    try:
        loaded = importlib.import_module(module)
    except Exception as error:
        print(f"import {module} failed: {error!r}")
        return False
    misses = [(path, line, name) for path, line, name, child_ok in uses if not resolves(loaded, module, name, child_ok)]
    for path, line, name in misses:
        print(f"unresolved {path}:{line} {module}.{name}")
    print(f"exports: {len({name for _, _, name, _ in uses})} names, {len(misses)} unresolved")
    return not misses


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base")
    parser.add_argument("--from", dest="source")
    parser.add_argument("--to", nargs="+", default=[])
    parser.add_argument("--allow", nargs="+", action="extend", default=[])
    parser.add_argument("--exports")
    parser.add_argument("--unused-exports", dest="unused_exports")
    args = parser.parse_args(argv)
    move_args = [args.base, args.source, args.to]
    if any(move_args) and not all(move_args):
        parser.error("--base, --from and --to are required together")
    if not any(move_args) and not args.exports and not args.unused_exports:
        parser.error("give --base/--from/--to, --exports, --unused-exports, or a combination")
    cwd = Path.cwd().resolve()
    root = Path(os.fsdecode(git(cwd, "rev-parse", "--show-toplevel").strip())).resolve()
    ok = True
    if args.source:
        source = (cwd / args.source).resolve().relative_to(root)
        base_data = git(root, "show", f"{args.base}:{source.as_posix()}")
        if source.suffix == ".md":
            ok &= check_markdown(base_data, root, destination_files(root, cwd, args.to, ".md"))
        else:
            dests = destination_files(root, cwd, args.to, ".py")
            ok &= check_python(base_data, root, dests, set(args.allow))
    if args.exports:
        ok &= check_exports(root, args.exports)
    if args.unused_exports:
        ok &= report_unused_exports(root, args.unused_exports)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
