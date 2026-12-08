#!/usr/bin/env python3
"""LibCST codemod to migrate `from <old> import <names>` to `from <new> import ...`.

Preserves formatting, comments, aliases, and surrounding imports by editing the
Concrete Syntax Tree rather than doing text find-and-replace.

Example:
    python scripts/codemods/rewrite_imports.py \\
        --from lib.dashboard --to lib.redact --names redact redact_key_blocks \\
        --apply lib tests
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

import libcst as cst


def _module_name(node: cst.BaseExpression | None) -> str:
    if node is None:
        return ""
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        left = _module_name(node.value)
        return f"{left}.{node.attr.value}" if left else node.attr.value
    return ""


def _dotted_expr(dotted: str) -> cst.Name | cst.Attribute:
    parts = dotted.split(".")
    expr: cst.Name | cst.Attribute = cst.Name(parts[0])
    for part in parts[1:]:
        expr = cst.Attribute(value=expr, attr=cst.Name(part))
    return expr


def _clean_aliases(aliases: list[cst.ImportAlias]) -> list[cst.ImportAlias]:
    cleaned: list[cst.ImportAlias] = []
    for idx, alias in enumerate(aliases):
        is_last = idx == len(aliases) - 1
        comma = cst.MaybeSentinel.DEFAULT if is_last else cst.Comma(whitespace_after=cst.SimpleWhitespace(" "))
        cleaned.append(alias.with_changes(comma=comma))
    return cleaned


class RewriteFromImports(cst.CSTTransformer):
    """Move selected (or all) imported names from `old_module` to `new_module`."""

    def __init__(self, old_module: str, new_module: str, names: frozenset[str] | None = None) -> None:
        self.old_module = old_module
        self.new_module = new_module
        self.names = names
        self.changed = False

    def leave_SimpleStatementLine(
        self, original_node: cst.SimpleStatementLine, updated_node: cst.SimpleStatementLine
    ) -> cst.BaseStatement | cst.FlattenSentinel[cst.BaseStatement]:
        if len(updated_node.body) != 1 or not isinstance(updated_node.body[0], cst.ImportFrom):
            return updated_node
        imp = updated_node.body[0]
        if imp.relative or _module_name(imp.module) != self.old_module:
            return updated_node
        if isinstance(imp.names, cst.ImportStar):
            if self.names is not None:
                return updated_node
            self.changed = True
            return updated_node.with_changes(body=[imp.with_changes(module=_dotted_expr(self.new_module))])

        moved: list[cst.ImportAlias] = []
        kept: list[cst.ImportAlias] = []
        for alias in imp.names:
            orig_name = _module_name(alias.name)
            if self.names is None or orig_name in self.names:
                moved.append(alias)
            else:
                kept.append(alias)
        if not moved:
            return updated_node

        self.changed = True
        new_module_expr = _dotted_expr(self.new_module)
        if not kept:
            return updated_node.with_changes(body=[imp.with_changes(module=new_module_expr)])

        kept_imp = imp.with_changes(names=_clean_aliases(kept))
        moved_imp = cst.ImportFrom(module=new_module_expr, names=_clean_aliases(moved))
        kept_line = updated_node.with_changes(body=[kept_imp])
        moved_line = cst.SimpleStatementLine(
            body=[moved_imp],
            leading_lines=[],
            trailing_whitespace=cst.TrailingWhitespace(),
        )
        return cst.FlattenSentinel([kept_line, moved_line])


def rewrite_source(
    source: str,
    *,
    old_module: str,
    new_module: str,
    names: Sequence[str] | None = None,
) -> tuple[str, bool]:
    tree = cst.parse_module(source)
    transformer = RewriteFromImports(
        old_module=old_module,
        new_module=new_module,
        names=frozenset(names) if names else None,
    )
    updated = tree.visit(transformer)
    if not transformer.changed:
        return source, False
    return updated.code, True


def _iter_python_files(paths: Sequence[Path]) -> list[Path]:
    found: list[Path] = []
    for path in paths:
        if path.is_file() and path.suffix == ".py":
            found.append(path)
        elif path.is_dir():
            found.extend(sorted(p for p in path.rglob("*.py") if p.is_file()))
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from", dest="old_module", required=True, help="Source dotted module name")
    parser.add_argument("--to", dest="new_module", required=True, help="Target dotted module name")
    parser.add_argument("--names", nargs="+", default=None, help="Specific symbol names to move (default: all)")
    parser.add_argument("--apply", action="store_true", help="Write changes in place (default is dry-run)")
    parser.add_argument("--check", action="store_true", help="Exit 1 if any file would change")
    parser.add_argument("paths", nargs="+", type=Path, help="Files or directories to rewrite")
    args = parser.parse_args(argv)

    changed_files: list[Path] = []
    for path in _iter_python_files(args.paths):
        source = path.read_text(encoding="utf-8")
        updated, changed = rewrite_source(
            source,
            old_module=args.old_module,
            new_module=args.new_module,
            names=args.names,
        )
        if not changed:
            continue
        changed_files.append(path)
        if args.apply:
            path.write_text(updated, encoding="utf-8")
            print(f"rewrote {path}")
        else:
            print(f"would rewrite {path}")
    print(f"codemod: {len(changed_files)} file(s) {'rewritten' if args.apply else 'matched'}")
    if args.check and changed_files:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
