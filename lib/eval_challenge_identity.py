from __future__ import annotations

import ast
import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

IdentityStatus = Literal["duplicate", "distinct", "unscorable"]
_FuncNode = ast.FunctionDef | ast.AsyncFunctionDef

_COLLECTION_HOOKS = frozenset({
    "__test__",
    "pytestmark",
    "pytest_plugins",
    "pytest_generate_tests",
    "load_tests",
})
_DYNAMIC_BUILTINS = frozenset({
    "exec",
    "eval",
    "compile",
    "__import__",
    "globals",
    "locals",
    "vars",
    "setattr",
    "delattr",
})
_ALLOWED_MODULE_STMTS = (
    ast.Import,
    ast.ImportFrom,
    ast.Assign,
    ast.AnnAssign,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
)
_ALLOWED_CLASS_STMTS = (
    ast.Assign,
    ast.AnnAssign,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.Pass,
)


@dataclass(frozen=True)
class IdentityComparison:
    """Outcome of comparing one candidate Python test source against baseline sources."""

    status: IdentityStatus
    reason: str | None = None
    matched_baseline_index: int | None = None
    matched_test_name: str | None = None

    @property
    def is_duplicate(self) -> bool:
        return self.status == "duplicate"

    @property
    def is_distinct(self) -> bool:
        return self.status == "distinct"

    @property
    def is_unscorable(self) -> bool:
        return self.status == "unscorable"


class _Unscorable(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class _CallableSig:
    posonly_count: int
    pos_or_kw: tuple[str, ...]
    kw_map: Mapping[str, str]


@dataclass
class _Scope:
    kind: Literal["module", "class", "function", "comprehension"]
    bindings: dict[str, str]
    callables: dict[str, _CallableSig]
    local_names: set[str]
    nonlocal_names: set[str]
    prefix: str
    next_id: int = 0

    def alloc(self, name: str) -> str:
        mapped = self.bindings.get(name)
        if mapped is None:
            mapped = f"{self.prefix}{self.next_id}"
            self.next_id += 1
            self.bindings[name] = mapped
        return mapped


def _is_docstring(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if body and _is_docstring(body[0]):
        return body[1:]
    return body


def _is_pure_expr(node: ast.AST | None, *, allow_names: bool = True) -> bool:
    if node is None:
        return False
    if isinstance(node, ast.Constant):
        return True
    if allow_names and isinstance(node, ast.Name):
        return True
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, (ast.UAdd, ast.USub)):
            return (
                _is_pure_expr(node.operand, allow_names=True)
                if allow_names
                else isinstance(node.operand, ast.Constant) and isinstance(node.operand.value, (int, float, complex))
            )
        if allow_names and isinstance(node.op, ast.Not):
            return _is_pure_expr(node.operand, allow_names=True)
        return False
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_pure_expr(elt, allow_names=allow_names) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            k is not None and _is_pure_expr(k, allow_names=allow_names) and _is_pure_expr(v, allow_names=allow_names)
            for k, v in zip(node.keys, node.values)
        )
    return False


def _is_staticmethod(fn: _FuncNode) -> bool:
    return (
        len(fn.decorator_list) == 1
        and isinstance(fn.decorator_list[0], ast.Name)
        and fn.decorator_list[0].id == "staticmethod"
    )


def _is_plain_pytest_fixture(fn: _FuncNode) -> bool:
    if len(fn.decorator_list) != 1:
        return False
    dec = fn.decorator_list[0]
    if isinstance(dec, ast.Call):
        if dec.args or dec.keywords:
            return False
        dec = dec.func
    return (
        (isinstance(dec, ast.Attribute) and isinstance(dec.value, ast.Name) and dec.value.id == "pytest" and dec.attr == "fixture")
        or (isinstance(dec, ast.Name) and dec.id == "fixture")
    )


def _target_names(node: ast.AST) -> list[str]:
    names: list[str] = []

    def visit(cur: ast.AST) -> None:
        if isinstance(cur, ast.Name):
            names.append(cur.id)
        elif isinstance(cur, (ast.Tuple, ast.List)):
            for elt in cur.elts:
                visit(elt)
        elif isinstance(cur, ast.Starred):
            visit(cur.value)

    visit(node)
    return names


def _stmt_bound_names(stmt: ast.stmt) -> list[str]:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [stmt.name]
    if isinstance(stmt, ast.Assign):
        out: list[str] = []
        for target in stmt.targets:
            out.extend(_target_names(target))
        return out
    if isinstance(stmt, ast.AnnAssign):
        return _target_names(stmt.target)
    if isinstance(stmt, ast.Import):
        return [alias.asname or alias.name.partition(".")[0] for alias in stmt.names]
    if isinstance(stmt, ast.ImportFrom):
        return [alias.asname or alias.name for alias in stmt.names]
    return []


def _parse_source(source: object) -> ast.Module:
    if not isinstance(source, str):
        raise _Unscorable("invalid-source")
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        raise _Unscorable("syntax-error") from exc


def _validate_module(module: ast.Module) -> None:
    for node in ast.walk(module):
        if isinstance(node, ast.alias):
            if node.name == "*":
                raise _Unscorable("unsupported-wildcard-import")
            parts = set(node.name.split("."))
            if node.asname:
                parts.add(node.asname)
            if _COLLECTION_HOOKS & parts:
                raise _Unscorable("unsupported-collection-hook")
            if node.name == "builtins" or node.name.startswith("builtins."):
                raise _Unscorable("unsupported-dynamic-code")
        elif isinstance(node, ast.ImportFrom) and node.module in ("builtins",):
            raise _Unscorable("unsupported-dynamic-code")
        elif isinstance(node, ast.Global):
            raise _Unscorable("unsupported-global-statement")
        elif isinstance(node, ast.Name) and node.id in _COLLECTION_HOOKS:
            raise _Unscorable("unsupported-collection-hook")
        elif isinstance(node, ast.Attribute) and node.attr in _COLLECTION_HOOKS:
            raise _Unscorable("unsupported-collection-hook")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in _COLLECTION_HOOKS:
            raise _Unscorable("unsupported-collection-hook")

    seen_module: set[str] = set()
    for index, stmt in enumerate(module.body):
        if index == 0 and _is_docstring(stmt):
            continue
        if not isinstance(stmt, _ALLOWED_MODULE_STMTS):
            raise _Unscorable("unsupported-top-level-statement")
        _validate_binding_stmt(stmt, seen_module)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name.startswith("test"):
                if stmt.decorator_list:
                    raise _Unscorable("unsupported-test-decorator")
            elif stmt.decorator_list and not _is_plain_pytest_fixture(stmt):
                raise _Unscorable("unsupported-decorator")
        elif isinstance(stmt, ast.ClassDef):
            _validate_class(stmt)

    module_bound = frozenset(seen_module)
    for index, stmt in enumerate(module.body):
        if index == 0 and _is_docstring(stmt):
            continue
        for kind, ref in _extract_refs(stmt, bound=module_bound):
            if kind == "mod" and ref in _DYNAMIC_BUILTINS:
                raise _Unscorable("unsupported-dynamic-code")


def _validate_class(cls: ast.ClassDef) -> None:
    if cls.bases or cls.keywords or cls.decorator_list:
        raise _Unscorable("unsupported-class")
    seen_class: set[str] = set()
    has_test = False
    has_init = False
    for index, stmt in enumerate(cls.body):
        if index == 0 and _is_docstring(stmt):
            continue
        if not isinstance(stmt, _ALLOWED_CLASS_STMTS):
            raise _Unscorable("unsupported-class-body")
        if isinstance(stmt, ast.Pass):
            continue
        _validate_binding_stmt(stmt, seen_class)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name == "__init__":
                has_init = True
            if stmt.name.startswith("test"):
                has_test = True
                if stmt.decorator_list:
                    raise _Unscorable("unsupported-test-decorator")
            elif stmt.decorator_list and not _is_staticmethod(stmt):
                raise _Unscorable("unsupported-decorator")
    if has_test and has_init:
        raise _Unscorable("unsupported-class-init")


def _is_simple_target(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return True
    if isinstance(node, (ast.Tuple, ast.List)):
        return all(_is_simple_target(elt) for elt in node.elts)
    if isinstance(node, ast.Starred):
        return _is_simple_target(node.value)
    return False


def _validate_binding_stmt(stmt: ast.stmt, seen: set[str]) -> None:
    names = _stmt_bound_names(stmt)
    for name in names:
        if name in seen:
            raise _Unscorable("unsupported-redefinition")
        seen.add(name)
        if isinstance(stmt, (ast.Import, ast.ImportFrom)) and name.startswith("test"):
            raise _Unscorable("unsupported-test-alias")
    if isinstance(stmt, ast.Assign):
        if any(not _is_simple_target(t) for t in stmt.targets):
            raise _Unscorable("unsupported-top-level-statement")
        if any(name.startswith("test") for name in names) and not _is_pure_expr(stmt.value, allow_names=False):
            raise _Unscorable("unsupported-test-alias")
    elif isinstance(stmt, ast.AnnAssign):
        if not isinstance(stmt.target, ast.Name):
            raise _Unscorable("unsupported-top-level-statement")
        if stmt.target.id.startswith("test") and not _is_pure_expr(stmt.value, allow_names=False):
            raise _Unscorable("unsupported-test-alias")


def _discover_tests(module: ast.Module) -> list[tuple[ast.ClassDef | None, _FuncNode, str]]:
    found: list[tuple[ast.ClassDef | None, _FuncNode, str]] = []
    for stmt in module.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test"):
            found.append((None, stmt, stmt.name))
        elif isinstance(stmt, ast.ClassDef):
            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith("test"):
                    found.append((stmt, member, f"{stmt.name}.{member.name}"))
    return found


def _all_param_names(args: ast.arguments) -> list[str]:
    names = [a.arg for a in args.posonlyargs]
    names.extend(a.arg for a in args.args)
    if args.vararg is not None:
        names.append(args.vararg.arg)
    names.extend(a.arg for a in args.kwonlyargs)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return names


def _callable_sig_from_args(args: ast.arguments, *, drop_first: bool = False) -> _CallableSig:
    posonly = list(args.posonlyargs)
    normal = list(args.args)
    if drop_first:
        if posonly:
            posonly = posonly[1:]
        elif normal:
            normal = normal[1:]
    idx = 0
    posonly_count = len(posonly)
    idx += posonly_count
    pos_or_kw: list[str] = []
    kw_map: dict[str, str] = {}
    for arg in normal:
        canon = f"_p{idx}"
        idx += 1
        pos_or_kw.append(canon)
        kw_map[arg.arg] = canon
    if args.vararg is not None:
        idx += 1
    for arg in args.kwonlyargs:
        canon = f"_p{idx}"
        idx += 1
        kw_map[arg.arg] = canon
    return _CallableSig(posonly_count=posonly_count, pos_or_kw=tuple(pos_or_kw), kw_map=kw_map)


def _method_receiver(fn: _FuncNode) -> str | None:
    if _is_staticmethod(fn):
        return None
    if fn.args.posonlyargs:
        return fn.args.posonlyargs[0].arg
    if fn.args.args:
        return fn.args.args[0].arg
    return None


def _collect_func_locals(body: Sequence[ast.stmt]) -> tuple[set[str], set[str]]:
    local_names: set[str] = set()
    nonlocal_names: set[str] = set()

    def scan_node(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            local_names.add(node.name)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # Walrus targets inside comprehensions bind in the enclosing function scope.
            for sub in ast.walk(node):
                if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name):
                    local_names.add(sub.target.id)
            return
        if isinstance(node, ast.Nonlocal):
            nonlocal_names.update(node.names)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            local_names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            local_names.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            local_names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            local_names.add(node.rest)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local_names.add(alias.asname or alias.name.partition(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                local_names.add(alias.asname or alias.name)
        for child in ast.iter_child_nodes(node):
            scan_node(child)

    for stmt in body:
        scan_node(stmt)
    local_names.difference_update(nonlocal_names)
    return local_names, nonlocal_names


def _extract_refs(
    node: ast.AST,
    *,
    bound: frozenset[str] = frozenset(),
    receiver: str | None = None,
    holder_name: str | None = None,
) -> list[tuple[Literal["mod", "cls"], str]]:
    refs: list[tuple[Literal["mod", "cls"], str]] = []

    def visit(cur: ast.AST, cur_bound: frozenset[str], cur_recv: str | None) -> None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in cur.decorator_list:
                visit(dec, cur_bound, cur_recv)
            for default in cur.args.defaults:
                visit(default, cur_bound, cur_recv)
            for kw_default in cur.args.kw_defaults:
                if kw_default is not None:
                    visit(kw_default, cur_bound, cur_recv)
            for arg in (*cur.args.posonlyargs, *cur.args.args, *cur.args.kwonlyargs):
                if arg.annotation is not None:
                    visit(arg.annotation, cur_bound, cur_recv)
            if cur.args.vararg and cur.args.vararg.annotation is not None:
                visit(cur.args.vararg.annotation, cur_bound, cur_recv)
            if cur.args.kwarg and cur.args.kwarg.annotation is not None:
                visit(cur.args.kwarg.annotation, cur_bound, cur_recv)
            if cur.returns is not None:
                visit(cur.returns, cur_bound, cur_recv)
            locals_here, _ = _collect_func_locals(cur.body)
            params_here = set(_all_param_names(cur.args))
            inner_bound = cur_bound | locals_here | params_here
            if cur is node:
                inner_recv = None if cur_recv in locals_here else cur_recv
            else:
                inner_recv = None if cur_recv in (locals_here | params_here) else cur_recv
            for stmt in _strip_docstring(list(cur.body)):
                visit(stmt, inner_bound, inner_recv)
            return

        if isinstance(cur, ast.Lambda):
            for default in cur.args.defaults:
                visit(default, cur_bound, cur_recv)
            for kw_default in cur.args.kw_defaults:
                if kw_default is not None:
                    visit(kw_default, cur_bound, cur_recv)
            params = set(_all_param_names(cur.args))
            inner_recv = None if cur_recv in params else cur_recv
            visit(cur.body, cur_bound | params, inner_recv)
            return

        if isinstance(cur, ast.ClassDef):
            for dec in cur.decorator_list:
                visit(dec, cur_bound, cur_recv)
            for base in cur.bases:
                visit(base, cur_bound, cur_recv)
            for kw in cur.keywords:
                visit(kw.value, cur_bound, cur_recv)
            class_locals: set[str] = set()
            for stmt in _strip_docstring(list(cur.body)):
                class_locals.update(_stmt_bound_names(stmt))
            for stmt in _strip_docstring(list(cur.body)):
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    visit(stmt, cur_bound, cur_recv)
                else:
                    visit(stmt, cur_bound | class_locals, cur_recv)
            return

        if isinstance(cur, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_bound = cur_bound
            comp_recv = cur_recv
            for index, gen in enumerate(cur.generators):
                visit(gen.iter, cur_bound if index == 0 else comp_bound, cur_recv if index == 0 else comp_recv)
                targets = set(_target_names(gen.target))
                comp_bound = comp_bound | targets
                if comp_recv in targets:
                    comp_recv = None
                for cond in gen.ifs:
                    visit(cond, comp_bound, comp_recv)
            if isinstance(cur, ast.DictComp):
                visit(cur.key, comp_bound, comp_recv)
                visit(cur.value, comp_bound, comp_recv)
            else:
                visit(cur.elt, comp_bound, comp_recv)
            return

        if isinstance(cur, ast.Attribute):
            if isinstance(cur.value, ast.Name) and isinstance(cur.value.ctx, ast.Load):
                if cur_recv is not None and cur.value.id == cur_recv:
                    refs.append(("cls", cur.attr))
                    return
                if holder_name is not None and cur.value.id == holder_name and holder_name not in cur_bound:
                    refs.append(("cls", cur.attr))
                    return
            visit(cur.value, cur_bound, cur_recv)
            return

        if isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Load):
            if cur.id not in cur_bound and cur.id != holder_name:
                refs.append(("mod", cur.id))
            return

        for child in ast.iter_child_nodes(cur):
            visit(child, cur_bound, cur_recv)

    visit(node, bound, receiver)
    return refs


def _build_module_bindings(
    module: ast.Module,
    *,
    exclude_stmt: ast.stmt,
) -> dict[str, ast.stmt]:
    bindings: dict[str, ast.stmt] = {}
    for index, stmt in enumerate(module.body):
        if index == 0 and _is_docstring(stmt):
            continue
        if stmt is exclude_stmt:
            continue
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                name = alias.asname or alias.name.partition(".")[0]
                bindings[name] = ast.Import(names=[copy.deepcopy(alias)])
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                name = alias.asname or alias.name
                bindings[name] = ast.ImportFrom(
                    module=stmt.module,
                    names=[copy.deepcopy(alias)],
                    level=stmt.level,
                )
        else:
            for name in _stmt_bound_names(stmt):
                bindings[name] = stmt
    return bindings


def _build_class_bindings(holder: ast.ClassDef, *, exclude_test: _FuncNode) -> dict[str, ast.stmt]:
    bindings: dict[str, ast.stmt] = {}
    for index, stmt in enumerate(holder.body):
        if index == 0 and _is_docstring(stmt):
            continue
        if stmt is exclude_test or isinstance(stmt, ast.Pass):
            continue
        for name in _stmt_bound_names(stmt):
            bindings[name] = stmt
    return bindings


def _register_callable_for_stmt(
    stmt: ast.stmt,
    callables: dict[str, _CallableSig],
    *,
    bound_method: bool = False,
) -> None:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        drop_first = bound_method and not _is_staticmethod(stmt)
        callables[stmt.name] = _callable_sig_from_args(stmt.args, drop_first=drop_first)
    elif isinstance(stmt, ast.ClassDef):
        for member in stmt.body:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name == "__init__":
                callables[stmt.name] = _callable_sig_from_args(member.args, drop_first=True)
                break
    elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
        target = stmt.targets[0].id
        if isinstance(stmt.value, ast.Lambda):
            callables[target] = _callable_sig_from_args(stmt.value.args)
        elif isinstance(stmt.value, ast.Name) and stmt.value.id in callables:
            callables[target] = callables[stmt.value.id]
    elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
        target = stmt.target.id
        if isinstance(stmt.value, ast.Lambda):
            callables[target] = _callable_sig_from_args(stmt.value.args)
        elif isinstance(stmt.value, ast.Name) and stmt.value.id in callables:
            callables[target] = callables[stmt.value.id]


class _Normalizer:
    def __init__(
        self,
        module_scope: _Scope,
        class_scope: _Scope | None,
        holder_name: str | None,
        class_bound_callables: Mapping[str, _CallableSig],
        class_unbound_callables: Mapping[str, _CallableSig],
    ) -> None:
        self.scopes: list[_Scope] = [module_scope]
        self.class_scope = class_scope
        self.holder_name = holder_name
        self.class_bound_callables = class_bound_callables
        self.class_unbound_callables = class_unbound_callables
        self.active_receiver: str | None = None
        self.receiver_used = False

    def _resolve_name(self, name: str) -> str | None:
        for scope in reversed(self.scopes):
            if name in scope.bindings:
                return scope.bindings[name]
            if name in scope.local_names:
                return scope.alloc(name)
        if self.holder_name is not None and name == self.holder_name:
            return "_cls"
        return None

    def _resolve_callable(self, func: ast.expr) -> _CallableSig | None:
        if isinstance(func, ast.Name):
            for scope in reversed(self.scopes):
                if func.id in scope.callables:
                    return scope.callables[func.id]
                if func.id in scope.bindings or func.id in scope.local_names:
                    return None
            return None
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            if self.active_receiver is not None and func.value.id == self.active_receiver:
                return self.class_bound_callables.get(func.attr)
            if self.holder_name is not None and func.value.id == self.holder_name:
                if self._resolve_name(self.holder_name) == "_cls":
                    return self.class_unbound_callables.get(func.attr)
        if isinstance(func, ast.Lambda):
            return _callable_sig_from_args(func.args)
        return None

    def _non_comp_scope(self) -> _Scope:
        for scope in reversed(self.scopes):
            if scope.kind != "comprehension":
                return scope
        return self.scopes[0]

    def normalize_stmt(self, stmt: ast.stmt) -> ast.stmt:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return self.normalize_func(stmt)
        if isinstance(stmt, ast.ClassDef):
            return self.normalize_helper_class(stmt)
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                orig = alias.asname or alias.name.partition(".")[0]
                canon = self._bind_or_resolve(orig)
                if "." in alias.name and alias.asname is None:
                    alias.asname = f"{canon}:root"
                else:
                    alias.asname = canon
            return stmt
        if isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                orig = alias.asname or alias.name
                alias.asname = self._bind_or_resolve(orig)
            return stmt
        if isinstance(stmt, ast.Assign):
            self._track_local_alias(stmt)
            stmt.value = self.normalize_expr(stmt.value)
            stmt.targets = [self.normalize_expr(t) for t in stmt.targets]
            return stmt
        if isinstance(stmt, ast.AnnAssign):
            self._track_local_alias(stmt)
            if stmt.annotation is not None:
                stmt.annotation = self.normalize_expr(stmt.annotation)
            if stmt.value is not None:
                stmt.value = self.normalize_expr(stmt.value)
            stmt.target = self.normalize_expr(stmt.target)
            return stmt
        if isinstance(stmt, ast.Nonlocal):
            stmt.names = [self._resolve_name(n) or n for n in stmt.names]
            return stmt
        self._normalize_children(stmt)
        return stmt

    def _track_local_alias(self, stmt: ast.Assign | ast.AnnAssign) -> None:
        cur = self.scopes[-1]
        if cur.kind != "function":
            return
        target: ast.expr | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
        elif isinstance(stmt, ast.AnnAssign):
            target = stmt.target
        if not isinstance(target, ast.Name):
            return
        name = target.id
        if stmt.value is None:
            return
        sig = self._resolve_callable(stmt.value)
        if sig is not None:
            cur.callables[name] = sig
        else:
            cur.callables.pop(name, None)

    def normalize_helper_class(self, cls: ast.ClassDef) -> ast.ClassDef:
        cls.name = self._bind_or_resolve(cls.name)
        cls.decorator_list = [self.normalize_expr(d) for d in cls.decorator_list]
        cls.bases = [self.normalize_expr(b) for b in cls.bases]
        for kw in cls.keywords:
            kw.value = self.normalize_expr(kw.value)
        cls.body = _strip_docstring(list(cls.body))
        for member in cls.body:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                recv = _method_receiver(member)
                self._normalize_func_inner(member, keep_name=True, is_test=False, receiver=recv, fixture_params=frozenset())
            else:
                self._normalize_children(member)
        return cls

    def normalize_func(
        self,
        fn: _FuncNode,
        *,
        is_test: bool = False,
        receiver: str | None = None,
        fixture_params: frozenset[str] = frozenset(),
    ) -> _FuncNode:
        return self._normalize_func_inner(
            fn,
            keep_name=False,
            is_test=is_test,
            receiver=receiver,
            fixture_params=fixture_params,
        )

    def _normalize_func_inner(
        self,
        fn: _FuncNode,
        *,
        keep_name: bool,
        is_test: bool,
        receiver: str | None,
        fixture_params: frozenset[str],
    ) -> _FuncNode:
        if is_test:
            fn.name = "_"
        elif not keep_name:
            fn.name = self._bind_or_resolve(fn.name)

        fn.decorator_list = [self.normalize_expr(d) for d in fn.decorator_list]
        fn.args.defaults = [self.normalize_expr(d) for d in fn.args.defaults]
        fn.args.kw_defaults = [
            None if d is None else self.normalize_expr(d)
            for d in fn.args.kw_defaults
        ]
        for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
            if arg.annotation is not None:
                arg.annotation = self.normalize_expr(arg.annotation)
        if fn.args.vararg and fn.args.vararg.annotation is not None:
            fn.args.vararg.annotation = self.normalize_expr(fn.args.vararg.annotation)
        if fn.args.kwarg and fn.args.kwarg.annotation is not None:
            fn.args.kwarg.annotation = self.normalize_expr(fn.args.kwarg.annotation)
        if fn.returns is not None:
            fn.returns = self.normalize_expr(fn.returns)

        fn.body = _strip_docstring(list(fn.body))
        local_names, nonlocal_names = _collect_func_locals(fn.body)
        param_bindings: dict[str, str] = {}
        param_idx = 0

        def bind_param(arg: ast.arg, *, is_receiver: bool = False) -> None:
            nonlocal param_idx
            if is_receiver:
                param_bindings[arg.arg] = "_self"
                arg.arg = "_self"
                return
            if is_test:
                if arg.arg in fixture_params:
                    mapped = self.scopes[0].bindings[arg.arg]
                    param_bindings[arg.arg] = mapped
                    arg.arg = mapped
                else:
                    param_bindings[arg.arg] = arg.arg
                return
            canon = f"_p{param_idx}"
            param_idx += 1
            param_bindings[arg.arg] = canon
            arg.arg = canon

        receiver_bound = False
        for arg in fn.args.posonlyargs:
            is_recv = receiver is not None and not receiver_bound and arg.arg == receiver
            if is_recv:
                receiver_bound = True
            bind_param(arg, is_receiver=is_recv)
        for arg in fn.args.args:
            is_recv = receiver is not None and not receiver_bound and arg.arg == receiver
            if is_recv:
                receiver_bound = True
            bind_param(arg, is_receiver=is_recv)
        if fn.args.vararg is not None:
            bind_param(fn.args.vararg)
        for arg in fn.args.kwonlyargs:
            bind_param(arg)
        if fn.args.kwarg is not None:
            bind_param(fn.args.kwarg)

        local_names.difference_update(param_bindings)
        func_callables: dict[str, _CallableSig] = {}
        for stmt in fn.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                func_callables[stmt.name] = _callable_sig_from_args(stmt.args)

        frame = _Scope(
            kind="function",
            bindings=param_bindings,
            callables=func_callables,
            local_names=local_names,
            nonlocal_names=nonlocal_names,
            prefix="_l",
        )
        prev_receiver = self.active_receiver
        prev_used = self.receiver_used
        if receiver is not None:
            self.active_receiver = receiver
            self.receiver_used = False
        elif prev_receiver in param_bindings or prev_receiver in local_names:
            self.active_receiver = None

        self.scopes.append(frame)
        try:
            fn.body = [self.normalize_stmt(stmt) for stmt in fn.body]
        finally:
            self.scopes.pop()
            used_here = self.receiver_used
            self.active_receiver = prev_receiver
            self.receiver_used = prev_used or (used_here if receiver is None else False)

        if is_test and receiver is not None and not used_here and self.class_scope is None:
            if fn.args.posonlyargs and fn.args.posonlyargs[0].arg == "_self":
                fn.args.posonlyargs = fn.args.posonlyargs[1:]
            elif fn.args.args and fn.args.args[0].arg == "_self":
                fn.args.args = fn.args.args[1:]

        return fn

    def _bind_or_resolve(self, name: str) -> str:
        cur = self.scopes[-1]
        if name in cur.bindings:
            return cur.bindings[name]
        if name in cur.local_names:
            return cur.alloc(name)
        resolved = self._resolve_name(name)
        return resolved if resolved is not None else name

    def normalize_expr(self, expr: ast.expr) -> ast.expr:
        if isinstance(expr, ast.Call):
            sig = self._resolve_callable(expr.func)
            expr.func = self.normalize_expr(expr.func)
            expr.args = [self.normalize_expr(arg) for arg in expr.args]
            for kw in expr.keywords:
                kw.value = self.normalize_expr(kw.value)
            if sig is not None:
                if any(kw.arg is None for kw in expr.keywords):
                    raise _Unscorable("unsupported-dynamic-kwargs")
                for kw in expr.keywords:
                    if kw.arg is not None and kw.arg in sig.kw_map:
                        kw.arg = sig.kw_map[kw.arg]
                if not any(isinstance(arg, ast.Starred) for arg in expr.args):
                    canonical_kw = frozenset(sig.kw_map.values())
                    if len(expr.keywords) > 1 and all(
                        kw.arg in canonical_kw and _is_pure_expr(kw.value)
                        for kw in expr.keywords
                    ):
                        expr.keywords.sort(key=lambda kw: int(kw.arg[2:]))
                    while expr.keywords:
                        pos = len(expr.args) - sig.posonly_count
                        if 0 <= pos < len(sig.pos_or_kw) and expr.keywords[0].arg == sig.pos_or_kw[pos]:
                            expr.args.append(expr.keywords.pop(0).value)
                        else:
                            break
            return expr

        if isinstance(expr, ast.Attribute):
            if isinstance(expr.value, ast.Name) and isinstance(expr.value.ctx, ast.Load):
                if self.active_receiver is not None and expr.value.id == self.active_receiver:
                    self.receiver_used = True
                    expr.value = self.normalize_expr(expr.value)
                    if self.class_scope is not None and expr.attr in self.class_scope.bindings:
                        expr.attr = self.class_scope.bindings[expr.attr]
                    return expr
                if (
                    self.holder_name is not None
                    and expr.value.id == self.holder_name
                    and self._resolve_name(self.holder_name) == "_cls"
                ):
                    expr.value = self.normalize_expr(expr.value)
                    if self.class_scope is not None and expr.attr in self.class_scope.bindings:
                        expr.attr = self.class_scope.bindings[expr.attr]
                    return expr
            expr.value = self.normalize_expr(expr.value)
            return expr

        if isinstance(expr, ast.Name):
            if self.active_receiver is not None and expr.id == self.active_receiver:
                self.receiver_used = True
            resolved = self._resolve_name(expr.id)
            if resolved is not None:
                expr.id = resolved
            elif expr.id in _DYNAMIC_BUILTINS:
                raise _Unscorable("unsupported-dynamic-code")
            return expr

        if isinstance(expr, ast.Lambda):
            expr.args.defaults = [self.normalize_expr(d) for d in expr.args.defaults]
            expr.args.kw_defaults = [
                None if d is None else self.normalize_expr(d)
                for d in expr.args.kw_defaults
            ]
            param_bindings: dict[str, str] = {}
            idx = 0
            for arg in (*expr.args.posonlyargs, *expr.args.args):
                canon = f"_p{idx}"
                idx += 1
                param_bindings[arg.arg] = canon
                arg.arg = canon
            if expr.args.vararg is not None:
                canon = f"_p{idx}"
                idx += 1
                param_bindings[expr.args.vararg.arg] = canon
                expr.args.vararg.arg = canon
            for arg in expr.args.kwonlyargs:
                canon = f"_p{idx}"
                idx += 1
                param_bindings[arg.arg] = canon
                arg.arg = canon
            if expr.args.kwarg is not None:
                canon = f"_p{idx}"
                idx += 1
                param_bindings[expr.args.kwarg.arg] = canon
                expr.args.kwarg.arg = canon
            frame = _Scope("function", param_bindings, {}, set(), set(), "_l")
            prev_receiver = self.active_receiver
            if prev_receiver in param_bindings:
                self.active_receiver = None
            self.scopes.append(frame)
            try:
                expr.body = self.normalize_expr(expr.body)
            finally:
                self.scopes.pop()
                self.active_receiver = prev_receiver
            return expr

        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            expr.generators[0].iter = self.normalize_expr(expr.generators[0].iter)
            comp_frame = _Scope("comprehension", {}, {}, set(), set(), "_g")
            prev_receiver = self.active_receiver
            self.scopes.append(comp_frame)
            try:
                for index, gen in enumerate(expr.generators):
                    if index > 0:
                        gen.iter = self.normalize_expr(gen.iter)
                    targets = _target_names(gen.target)
                    comp_frame.local_names.update(targets)
                    if self.active_receiver in targets:
                        self.active_receiver = None
                    gen.target = self.normalize_expr(gen.target)
                    gen.ifs = [self.normalize_expr(cond) for cond in gen.ifs]
                if isinstance(expr, ast.DictComp):
                    expr.key = self.normalize_expr(expr.key)
                    expr.value = self.normalize_expr(expr.value)
                else:
                    expr.elt = self.normalize_expr(expr.elt)
            finally:
                self.scopes.pop()
                self.active_receiver = prev_receiver
            return expr

        if isinstance(expr, ast.NamedExpr):
            expr.value = self.normalize_expr(expr.value)
            if isinstance(expr.target, ast.Name):
                owner = self._non_comp_scope()
                if expr.target.id in owner.bindings:
                    expr.target.id = owner.bindings[expr.target.id]
                elif expr.target.id in owner.local_names:
                    expr.target.id = owner.alloc(expr.target.id)
            else:
                expr.target = self.normalize_expr(expr.target)
            return expr

        self._normalize_children(expr)
        return expr

    def _normalize_children(self, node: ast.AST) -> None:
        if isinstance(node, ast.ExceptHandler) and node.name:
            node.name = self._bind_or_resolve(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            node.name = self._bind_or_resolve(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            node.rest = self._bind_or_resolve(node.rest)

        for field, value in ast.iter_fields(node):
            if isinstance(value, list):
                new_list = []
                for item in value:
                    if isinstance(item, ast.stmt):
                        new_list.append(self.normalize_stmt(item))
                    elif isinstance(item, ast.expr):
                        new_list.append(self.normalize_expr(item))
                    elif isinstance(item, ast.AST):
                        self._normalize_children(item)
                        new_list.append(item)
                    else:
                        new_list.append(item)
                setattr(node, field, new_list)
            elif isinstance(value, ast.stmt):
                setattr(node, field, self.normalize_stmt(value))
            elif isinstance(value, ast.expr):
                setattr(node, field, self.normalize_expr(value))
            elif isinstance(value, ast.AST):
                self._normalize_children(value)


def _build_signature(module: ast.Module, holder: ast.ClassDef | None, test: _FuncNode) -> str:
    exclude = holder if holder is not None else test
    module_bindings = _build_module_bindings(module, exclude_stmt=exclude)
    class_bindings = _build_class_bindings(holder, exclude_test=test) if holder is not None else {}
    holder_name = holder.name if holder is not None else None
    test_receiver = _method_receiver(test) if holder is not None else None

    fixture_names = frozenset(
        name
        for name, stmt in module_bindings.items()
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_plain_pytest_fixture(stmt)
    )
    test_fixture_params = frozenset(
        p for p in _all_param_names(test.args) if p != test_receiver and p in fixture_names
    )

    selected_class_stmts: list[ast.stmt] = []
    selected_module_stmts: list[ast.stmt] = []
    seen_class_ids: set[int] = set()
    seen_module_ids: set[int] = set()
    class_name_map: dict[str, str] = {}
    module_name_map: dict[str, str] = {}

    def select_class_attr(attr: str) -> None:
        stmt = class_bindings.get(attr)
        if stmt is None or id(stmt) in seen_class_ids:
            return
        seen_class_ids.add(id(stmt))
        for name in _stmt_bound_names(stmt):
            class_name_map.setdefault(name, f"_c{len(class_name_map)}")
        selected_class_stmts.append(copy.deepcopy(stmt))
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            recv = _method_receiver(stmt)
            for kind, ref in _extract_refs(stmt, receiver=recv, holder_name=holder_name):
                if kind == "cls":
                    select_class_attr(ref)
                else:
                    select_module_name(ref)
        else:
            for kind, ref in _extract_refs(stmt, holder_name=holder_name):
                if kind == "cls" or ref in class_bindings:
                    select_class_attr(ref)
                else:
                    select_module_name(ref)

    def select_module_name(name: str) -> None:
        stmt = module_bindings.get(name)
        if stmt is None or id(stmt) in seen_module_ids:
            return
        seen_module_ids.add(id(stmt))
        for bound_name in _stmt_bound_names(stmt):
            module_name_map.setdefault(bound_name, f"_m{len(module_name_map)}")
        selected_module_stmts.append(copy.deepcopy(stmt))
        for _, ref in _extract_refs(stmt):
            select_module_name(ref)

    for param in _all_param_names(test.args):
        if param in test_fixture_params:
            select_module_name(param)
    for kind, ref in _extract_refs(test, receiver=test_receiver, holder_name=holder_name):
        if kind == "cls":
            select_class_attr(ref)
        else:
            select_module_name(ref)

    module_callables: dict[str, _CallableSig] = {}
    for stmt in selected_module_stmts:
        _register_callable_for_stmt(stmt, module_callables, bound_method=False)
    for stmt in selected_module_stmts:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            _register_callable_for_stmt(stmt, module_callables, bound_method=False)

    class_bound_callables: dict[str, _CallableSig] = {}
    class_unbound_callables: dict[str, _CallableSig] = {}
    for stmt in selected_class_stmts:
        _register_callable_for_stmt(stmt, class_bound_callables, bound_method=True)
        _register_callable_for_stmt(stmt, class_unbound_callables, bound_method=False)
    for stmt in selected_class_stmts:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            _register_callable_for_stmt(stmt, class_bound_callables, bound_method=True)
            _register_callable_for_stmt(stmt, class_unbound_callables, bound_method=False)

    module_scope = _Scope(
        kind="module",
        bindings=module_name_map,
        callables=module_callables,
        local_names=set(),
        nonlocal_names=set(),
        prefix="_m",
        next_id=len(module_name_map),
    )
    class_scope = (
        _Scope(
            kind="class",
            bindings=class_name_map,
            callables=class_unbound_callables,
            local_names=set(),
            nonlocal_names=set(),
            prefix="_c",
            next_id=len(class_name_map),
        )
        if selected_class_stmts
        else None
    )

    normalizer = _Normalizer(
        module_scope=module_scope,
        class_scope=class_scope,
        holder_name=holder_name,
        class_bound_callables=class_bound_callables,
        class_unbound_callables=class_unbound_callables,
    )

    normalized_nodes: list[ast.AST] = []
    normalized_test = normalizer.normalize_func(
        copy.deepcopy(test),
        is_test=True,
        receiver=test_receiver,
        fixture_params=test_fixture_params,
    )
    normalized_nodes.append(normalized_test)

    if class_scope is not None:
        normalizer.scopes.append(class_scope)
        try:
            for cstmt in selected_class_stmts:
                if isinstance(cstmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    recv = _method_receiver(cstmt)
                    normalized_nodes.append(
                        normalizer.normalize_func(cstmt, is_test=False, receiver=recv)
                    )
                else:
                    normalized_nodes.append(normalizer.normalize_stmt(cstmt))
        finally:
            normalizer.scopes.pop()

    for mstmt in selected_module_stmts:
        normalized_nodes.append(normalizer.normalize_stmt(mstmt))

    return "\n".join(ast.dump(node) for node in normalized_nodes)


def _extract_test_signatures(source: object, *, require_single: bool) -> list[tuple[str, str]]:
    module = _parse_source(source)
    _validate_module(module)
    tests = _discover_tests(module)
    if require_single:
        if not tests:
            raise _Unscorable("no-candidate-test")
        if len(tests) > 1:
            raise _Unscorable("multiple-candidate-tests")
    elif not tests:
        raise _Unscorable("no-baseline-test")
    return [(name, _build_signature(module, holder, test)) for holder, test, name in tests]


def compare_test_identity(candidate: str, baselines: Sequence[str]) -> IdentityComparison:
    """Compare one candidate Python test against inert baseline sources without executing code.

    Returns ``duplicate`` when the candidate matches any baseline test after scope-aware
    alpha-renaming (including helper parameters and their call-site keywords), ``distinct`` only
    when the candidate and every baseline source are scorable and none match, and ``unscorable``
    whenever identity cannot be reliably established.
    """
    if isinstance(baselines, (str, bytes)):
        raise TypeError("baselines must be a sequence of source strings, not a single string")

    try:
        [(_, candidate_sig)] = _extract_test_signatures(candidate, require_single=True)
    except _Unscorable as exc:
        return IdentityComparison(status="unscorable", reason=exc.reason)

    unscorable_reason: str | None = None
    for index, baseline in enumerate(baselines):
        try:
            baseline_sigs = _extract_test_signatures(baseline, require_single=False)
        except _Unscorable as exc:
            if unscorable_reason is None:
                unscorable_reason = f"baseline[{index}]:{exc.reason}"
            continue
        for test_name, baseline_sig in baseline_sigs:
            if baseline_sig == candidate_sig:
                return IdentityComparison(
                    status="duplicate",
                    matched_baseline_index=index,
                    matched_test_name=test_name,
                )

    if unscorable_reason is not None:
        return IdentityComparison(status="unscorable", reason=unscorable_reason)
    return IdentityComparison(status="distinct")
