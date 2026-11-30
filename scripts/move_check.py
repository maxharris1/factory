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
import importlib
import subprocess
import sys
import textwrap
from collections.abc import Sequence
from pathlib import Path


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def target_key(targets: Sequence[ast.expr]) -> str:
    names: list[str] = []
    for target in targets:
        parts = target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target]
        names.extend(part.id if isinstance(part, ast.Name) else ast.unparse(part) for part in parts)
    return ",".join(names)


def node_start(node: ast.stmt) -> int:
    decorators = getattr(node, "decorator_list", [])
    return min([node.lineno, *(d.lineno for d in decorators)])


def span_text(lines: list[str], start: int, end: int, holes: Sequence[tuple[int, int]] = ()) -> str:
    kept = [line for n, line in enumerate(lines[start - 1:end], start) if not any(a <= n <= b for a, b in holes)]
    return textwrap.dedent("".join(kept))


def definitions(source: str) -> dict[str, list[str]]:
    lines = source.splitlines(keepends=True)
    found: dict[str, list[str]] = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.setdefault(node.name, []).append(span_text(lines, node_start(node), node.end_lineno))
        elif isinstance(node, ast.ClassDef):
            methods = [m for m in node.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
            holes = [(node_start(m), m.end_lineno) for m in methods]
            found.setdefault(node.name, []).append(span_text(lines, node_start(node), node.end_lineno, holes))
            for method in methods:
                text = span_text(lines, node_start(method), method.end_lineno)
                found.setdefault(f"{node.name}.{method.name}", []).append(text)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            found.setdefault(target_key(targets), []).append(span_text(lines, node.lineno, node.end_lineno))
    return found


def classify(base: list[str], found: list[tuple[str, str]]) -> str:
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


def check_python(base_text: str, root: Path, dests: list[Path], allow: set[str]) -> bool:
    base = definitions(base_text)
    found: dict[str, list[tuple[str, str]]] = {}
    for dest in dests:
        for key, texts in definitions((root / dest).read_text()).items():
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
    present = {line for dest in dests for line in (root / dest).read_text().split("\n")}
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


def dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (prefix := dotted(node.value)):
        return f"{prefix}.{node.attr}"
    return None


def imported_names(tree: ast.Module, path: str, module: str) -> list[tuple[int, str]]:
    package = Path(path).parent.parts
    parent, _, last = module.rpartition(".")
    refs: set[str] = set()
    names: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            refs.update(alias.asname or alias.name for alias in node.names if alias.name == module)
        elif isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else ()
            source = ".".join([*base, *([node.module] if node.module else [])])
            if source == module:
                names.extend((node.lineno, alias.name) for alias in node.names if alias.name != "*")
            elif source == parent:
                refs.update(alias.asname or alias.name for alias in node.names if alias.name == last)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and dotted(node.value) in refs:
            names.append((node.lineno, node.attr))
    return names


def check_exports(root: Path, module: str) -> bool:
    uses: list[tuple[str, int, str]] = []
    for path in git(root, "ls-files", "--cached", "--others", "--exclude-standard").splitlines():
        if not (root / path).is_file() or not is_python(root, path):
            continue
        try:
            tree = ast.parse((root / path).read_bytes())
        except (SyntaxError, ValueError):
            continue
        uses.extend((path, line, name) for line, name in imported_names(tree, path, module))
    sys.path.insert(0, str(root))
    try:
        loaded = importlib.import_module(module)
    except Exception as error:
        print(f"import {module} failed: {error!r}")
        return False
    misses = [(path, line, name) for path, line, name in uses if not hasattr(loaded, name)]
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
    root = Path(git(cwd, "rev-parse", "--show-toplevel").strip()).resolve()
    ok = True
    if args.source:
        source = (cwd / args.source).resolve().relative_to(root)
        base_text = git(root, "show", f"{args.base}:{source.as_posix()}")
        if source.suffix == ".md":
            ok &= check_markdown(base_text, root, destination_files(root, cwd, args.to, ".md"))
        else:
            dests = destination_files(root, cwd, args.to, ".py")
            ok &= check_python(base_text, root, dests, set(args.allow))
    if args.exports:
        ok &= check_exports(root, args.exports)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
