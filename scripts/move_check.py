"""Proves a pure move changed nothing: every definition or line of a base file reappears verbatim at its destinations.

Run from anywhere in the repo:
`python3 scripts/move_check.py --base <rev> --from lib/feeder.py --to lib/feeder [--allow KEY ...]` compares each
top-level def, class, method and assignment of the base file against the working-tree destinations.
`python3 scripts/move_check.py --base <rev> --from docs/SPEC.md --to docs/guides` checks every non-blank line survives.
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
import subprocess
import sys
import tokenize
from collections.abc import Iterable, Sequence
from pathlib import Path

TYPE_ALIAS = getattr(ast, "TypeAlias", ())


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout


def target_key(targets: Sequence[ast.expr]) -> str:
    names: list[str] = []
    for target in targets:
        parts = target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target]
        names.extend(part.id if isinstance(part, ast.Name) else ast.unparse(part) for part in parts)
    return ",".join(names)


SKIPPED_TOKENS = {tokenize.ENCODING, tokenize.INDENT, tokenize.DEDENT, tokenize.NL, tokenize.NEWLINE, tokenize.ENDMARKER}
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
            kept.append((t.type, t.string, row - begin[0], t.start[1] - col0))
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


def check_markdown(base_text: str, root: Path, dests: list[Path]) -> bool:
    present = {line for dest in dests for line in (root / dest).read_text(encoding="utf-8").split("\n")}
    missing = 0
    for n, line in enumerate(base_text.split("\n"), 1):
        if line.strip() and line not in present:
            missing += 1
            print(f"missing line {n}: {line}")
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
Scope = tuple[dict[str, str | None], bool]


class ModuleUses(ast.NodeVisitor):
    def __init__(self, path: str, module: str) -> None:
        self.package = Path(path).parent.parts
        self.module = module
        self.scopes: list[Scope] = []
        self.uses: list[tuple[int, str]] = []

    def source(self, node: ast.ImportFrom) -> str:
        base = self.package[:max(0, len(self.package) - node.level + 1)] if node.level else ()
        return ".".join([*base, *([node.module] if node.module else [])])

    def bindings(self, nodes: Iterable[ast.AST], seed: Iterable[str] = ()) -> dict[str, str | None]:
        plain: dict[str, str | None] = dict.fromkeys(seed)
        imports: dict[str, str | None] = {}
        declared: set[str] = set()
        stack = list(nodes)
        while stack:
            node = stack.pop()
            if isinstance(node, ast.Import):
                imports.update((a.asname, a.name) if a.asname else (a.name.split(".")[0],) * 2 for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                source = self.source(node)
                imports.update((a.asname or a.name, f"{source}.{a.name}") for a in node.names if a.name != "*")
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                declared.update(node.names)
            elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                plain[node.id] = None
            elif isinstance(node, (*FUNCTIONS, ast.ClassDef)):
                plain[node.name] = None
            elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                plain[node.name] = None
            elif isinstance(node, ast.MatchMapping) and node.rest:
                plain[node.rest] = None
            if not isinstance(node, SCOPES):
                stack.extend(ast.iter_child_nodes(node))
        return {name: path for name, path in {**plain, **imports}.items() if name not in declared}

    def scoped(self, nodes: Sequence[ast.AST], seed: Iterable[str] = (), is_class: bool = False) -> None:
        self.scopes.append((self.bindings(nodes, seed), is_class))
        for node in nodes:
            self.visit(node)
        self.scopes.pop()

    def lookup(self, name: str) -> str | None:
        for depth, (names, is_class) in enumerate(reversed(self.scopes)):
            if name in names and not (is_class and depth):
                return names[name]
        return None

    def resolve(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self.lookup(node.id)
        if isinstance(node, ast.Attribute) and (prefix := self.resolve(node.value)):
            return f"{prefix}.{node.attr}"
        return None

    def submodule(self, lineno: int, name: str) -> None:
        if name.startswith(f"{self.module}."):
            self.uses.append((lineno, name[len(self.module) + 1:].split(".")[0]))

    def visit_Module(self, node: ast.Module) -> None:
        self.scoped(node.body)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.submodule(node.lineno, alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        source = self.source(node)
        if source == self.module:
            self.uses.extend((node.lineno, a.name) for a in node.names if a.name != "*")
        self.submodule(node.lineno, source)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if self.resolve(node.value) == self.module:
            self.uses.append((node.lineno, node.attr))
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        for expr in [*getattr(node, "decorator_list", []), node.args, *filter(None, [getattr(node, "returns", None)])]:
            self.visit(expr)
        args = node.args
        params = [a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg] if a]
        self.scoped(node.body if isinstance(node.body, list) else [node.body], params)

    visit_AsyncFunctionDef = visit_Lambda = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for expr in [*node.decorator_list, *node.bases, *node.keywords]:
            self.visit(expr)
        self.scoped(node.body, is_class=True)

    def visit_ListComp(self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> None:
        first, *rest = node.generators
        self.visit(first.iter)
        targets = [n.id for g in node.generators for n in ast.walk(g.target) if isinstance(n, ast.Name)]
        self.scopes.append((dict.fromkeys(targets), False))
        parts = [first.target, *first.ifs, *rest, *(getattr(node, f) for f in ("elt", "key", "value") if hasattr(node, f))]
        for part in parts:
            self.visit(part)
        self.scopes.pop()

    visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_ListComp


def resolves(loaded: object, module: str, name: str) -> bool:
    if hasattr(loaded, name):
        return True
    if not hasattr(loaded, "__path__"):
        return False
    try:
        return importlib.util.find_spec(f"{module}.{name}") is not None
    except (ImportError, ValueError):
        return False


def check_exports(root: Path, module: str) -> bool:
    uses: list[tuple[str, int, str]] = []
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
        uses.extend((path, line, name) for line, name in visitor.uses)
    sys.path.insert(0, str(root))
    try:
        loaded = importlib.import_module(module)
    except Exception as error:
        print(f"import {module} failed: {error!r}")
        return False
    misses = [(path, line, name) for path, line, name in uses if not resolves(loaded, module, name)]
    for path, line, name in misses:
        print(f"unresolved {path}:{line} {module}.{name}")
    print(f"exports: {len({name for _, _, name in uses})} names, {len(misses)} unresolved")
    return not misses


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base")
    parser.add_argument("--from", dest="source")
    parser.add_argument("--to", nargs="+", default=[])
    parser.add_argument("--allow", nargs="+", action="extend", default=[])
    parser.add_argument("--exports")
    args = parser.parse_args(argv)
    move_args = [args.base, args.source, args.to]
    if any(move_args) and not all(move_args):
        parser.error("--base, --from and --to are required together")
    if not any(move_args) and not args.exports:
        parser.error("give --base/--from/--to, --exports, or both")
    cwd = Path.cwd().resolve()
    root = Path(os.fsdecode(git(cwd, "rev-parse", "--show-toplevel").strip())).resolve()
    ok = True
    if args.source:
        source = (cwd / args.source).resolve().relative_to(root)
        base_data = git(root, "show", f"{args.base}:{source.as_posix()}")
        if source.suffix == ".md":
            ok &= check_markdown(base_data.decode("utf-8"), root, destination_files(root, cwd, args.to, ".md"))
        else:
            dests = destination_files(root, cwd, args.to, ".py")
            ok &= check_python(base_data, root, dests, set(args.allow))
    if args.exports:
        ok &= check_exports(root, args.exports)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
