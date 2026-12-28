#!/usr/bin/env python3
"""Executable architectural, security, contract, and prose-hygiene invariants.

Replaces unstructured prose rules previously scattered across factory.md,
lib/dispatch/README.md, lib/dashboard_pages/README.md, docs/architecture/security.md,
bots/*-bot/SKILL.md, and skills/factory/orchestrator/SKILL.md.
"""

from __future__ import annotations

import argparse
import ast
import gc
import re
import sys
import tokenize
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DISPATCH_MIXIN_MODULES = frozenset({
    "caps", "comments", "detail", "jobs", "merge_queue", "poll",
    "questions", "ready", "rebase", "tracking", "verdict",
})
DISPATCH_FORBIDDEN_IMPORTS = frozenset({
    "subprocess", "lib.waiter", "lib.job_run", "lib.brief", "lib.placed_run",
    "lib.dashboard",
})
DISPATCH_FORBIDDEN_OS_ATTRS = frozenset({
    "system", "popen", "execl", "execle", "execlp", "execlpe",
    "execv", "execve", "execvp", "execvpe", "spawnl", "spawnle",
    "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
})

SECRET_LITERAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("Linear API key", re.compile(r"\blin_api_[A-Za-z0-9]{20,}\b")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("OpenAI API key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b")),
    ("xAI API key", re.compile(r"\bxai-[A-Za-z0-9_-]{20,}\b")),
)

FROZEN_ROUTE_REQUEST_REQUIRED = ("config", "risk", "urgent", "summary", "likely_files")
FROZEN_HANDOFF_BASE_KEYS = (
    "kind", "from", "role", "round", "head", "ac", "verdict", "risk",
    "state", "builder", "reviewer", "repeat", "unsat", "check",
)
FROZEN_HANDOFF_QA_KEYS = (
    "result", "cause", "scope", "lanes", "env", "runner", "arm", "attempt",
)

OMITTED_FACTORY_SECTIONS = frozenset({"review", "ship"})
MAX_FACTORY_BODY_BYTES = 2800
MAX_README_BYTES = 2000
MAX_BOT_SKILL_BYTES = 600
FACTORY_SKILL_MAX_BYTES: dict[str, int] = {
    "factory-builder": 7500,
    "factory-qa": 1000,
    "factory-reviewer": 7000,
    "feed-ticket": 18000,
    "headless-engineering": 4000,
    "headless-plan": 2000,
    "headless-review": 2500,
    "orchestrator": 18500,
    "verify-factory": 10800,
}
DEFAULT_FACTORY_SKILL_MAX_BYTES = 4000
_ORCHESTRATOR_STOP_MATRIX_HEADER = re.compile(r"^\s*\|\s*Stop\s*\|\s*GitHub\s*\|\s*Linear\s*\|", re.M | re.I)

# All fence regexes in lib/ must follow CommonMark (`^ {0,3}` or `lib/markdown_fences.py::non_fenced_lines`).
_BAD_FENCE_REGEX = re.compile(r"""['"]\^(?:\\s\*|\(\?:?\\s\*\)|\[ \\t\]\*| \*)\(?[^'"]*(?:`\{3|```|~~~)""")


def _is_type_checking(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _runtime_imports_from_tree(tree: ast.AST) -> set[str]:
    """Return dotted module names imported outside `if TYPE_CHECKING:` blocks."""
    imports: set[str] = set()

    def _walk(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            for stmt in node.orelse:
                _walk(stmt)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module)
        for child in ast.iter_child_nodes(node):
            _walk(child)

    _walk(tree)
    return imports


def _runtime_imports(path: Path) -> set[str]:
    """Return dotted module names imported outside `if TYPE_CHECKING:` blocks."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return _runtime_imports_from_tree(tree)


def _forbidden_exec_calls_from_tree(tree: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                if fn.value.id == "os" and fn.attr in DISPATCH_FORBIDDEN_OS_ATTRS:
                    hits.append(f"os.{fn.attr} (line {node.lineno})")
                elif fn.value.id == "subprocess":
                    hits.append(f"subprocess.{fn.attr} (line {node.lineno})")
            elif isinstance(fn, ast.Name) and fn.id in {"exec", "eval"}:
                hits.append(f"{fn.id}() (line {node.lineno})")
    return hits


def _forbidden_exec_calls(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return _forbidden_exec_calls_from_tree(tree)


def check_dashboard_facade_boundary(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    """lib/dashboard.py and lib/dashboard_telemetry.py must import pages via lib.dashboard_page."""
    errors: list[str] = []
    for rel in ("lib/dashboard.py", "lib/dashboard_telemetry.py"):
        path = root / rel
        if not path.is_file():
            continue
        tree = cache.tree(path, rel) if cache is not None else ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if tree is None:
            continue
        for mod in sorted(_runtime_imports_from_tree(tree)):
            if mod == "lib.dashboard_pages" or mod.startswith("lib.dashboard_pages."):
                errors.append(f"{rel}: direct import of `{mod}`; import from `lib.dashboard_page` facade instead")
    return errors


def _imported_mixin_names_from_tree(tree: ast.AST) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("lib.dispatch"):
            for alias in node.names:
                if alias.name.endswith("Mixin"):
                    found.append(f"{node.module}.{alias.name}")
    return found


def _imported_mixin_names(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return _imported_mixin_names_from_tree(tree)


def check_dispatch_isolation(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    """Enforce import & zero-exec invariants across all lib/dispatch/**/*.py modules."""
    errors: list[str] = []
    dispatch_dir = root / "lib" / "dispatch"
    if not dispatch_dir.is_dir():
        return errors

    for path in sorted(dispatch_dir.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        tree = cache.tree(path, rel) if cache is not None else ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if tree is None:
            continue
        imports = _runtime_imports_from_tree(tree)

        if "lib.dispatcher" in imports:
            errors.append(f"{rel}: runtime import of `lib.dispatcher` is forbidden")

        bad_mods = sorted(
            m
            for m in imports
            if m in DISPATCH_FORBIDDEN_IMPORTS
            or m.startswith("subprocess.")
            or m.startswith("lib.dashboard.")
            or m.startswith("lib.dashboard_")
        )
        for mod in bad_mods:
            errors.append(f"{rel}: forbidden runtime import `{mod}` in dispatcher package")

        for call in _forbidden_exec_calls_from_tree(tree):
            errors.append(f"{rel}: forbidden exec call `{call}` in dispatcher package")

        rel_parts = path.relative_to(dispatch_dir).parts
        if path.name != "__init__.py":
            for mixin_ref in _imported_mixin_names_from_tree(tree):
                errors.append(f"{rel}: importing sibling mixin class `{mixin_ref}` is forbidden")

        # Mixin modules must not import sibling mixin modules
        if len(rel_parts) == 1 and path.stem in DISPATCH_MIXIN_MODULES:
            for mod in sorted(imports):
                if mod.startswith("lib.dispatch."):
                    target = mod.split(".")[2]
                    if target in DISPATCH_MIXIN_MODULES and target != path.stem:
                        errors.append(f"{rel}: mixin imports sibling mixin `{mod}`")

        # Inside caps/ and verdict/, only __init__.py imports rule modules
        if len(rel_parts) == 2 and rel_parts[0] in ("caps", "verdict") and rel_parts[1] != "__init__.py":
            pkg = f"lib.dispatch.{rel_parts[0]}"
            for mod in sorted(imports):
                if mod == pkg or (mod.startswith(pkg + ".") and mod != "lib.dispatch.verdict.convergence"):
                    errors.append(f"{rel}: sub-rule module imports sibling `{mod}` (only `{pkg}/__init__.py` may compose)")
                if mod.startswith("lib.dispatch."):
                    target = mod.split(".")[2]
                    if target in DISPATCH_MIXIN_MODULES and target != rel_parts[0]:
                        errors.append(f"{rel}: sub-rule module imports dispatcher mixin `{mod}`")

    return errors


def check_no_secret_literals(root: Path = ROOT) -> list[str]:
    """Config, deploy, and workflow files must contain env var names only, never secret literals."""
    errors: list[str] = []
    candidates: list[Path] = []
    for name in ("orch.yml", "machines.yml", "factory.md"):
        p = root / name
        if p.is_file():
            candidates.append(p)
    for folder in ("config", "deploy", ".github/workflows"):
        d = root / folder
        if d.is_dir():
            for p in sorted(d.rglob("*")):
                if p.is_file() and p.suffix in (".yml", ".yaml", ".service", ".sh", ".env", ".json", ".toml", ".md"):
                    candidates.append(p)

    for path in candidates:
        text = path.read_text(encoding="utf-8", errors="ignore")
        rel = path.relative_to(root).as_posix()
        for label, pat in SECRET_LITERAL_PATTERNS:
            if pat.search(text):
                errors.append(f"{rel}: possible literal {label} found")
    return errors


def check_test_isolation(root: Path = ROOT) -> list[str]:
    """Ensure tests/conftest.py isolates ORCH_DB."""
    conftest = root / "tests" / "conftest.py"
    if not conftest.is_file():
        return []
    text = conftest.read_text(encoding="utf-8")
    if "ORCH_DB" not in text:
        return ["tests/conftest.py: missing ORCH_DB isolation guard"]
    return []


def check_git_maintenance_disabled(root: Path = ROOT) -> list[str]:
    """Suite-owned git maintenance disable; local test patches recreate the race."""
    errors: list[str] = []
    conftest = root / "tests" / "conftest.py"
    text = conftest.read_text(encoding="utf-8") if conftest.is_file() else ""
    if "maintenance.auto" not in text or "gc.auto" not in text:
        errors.append(
            "tests/conftest.py: disable git auto-maintenance for the suite; "
            "a commit otherwise starts maintenance that races tests"
        )
    tests = root / "tests"
    if tests.is_dir():
        for path in sorted(tests.rglob("*.py")):
            if path == conftest:
                continue
            if "maintenance.auto" in path.read_text(encoding="utf-8"):
                rel = path.relative_to(root).as_posix()
                errors.append(
                    f"{rel}: git auto-maintenance is already disabled in tests/conftest.py"
                )
    return errors


def check_handoff_and_route_contract(root: Path = ROOT) -> list[str]:
    """Freeze RouteRequest required fields and orch:v1 KEYS via AST inspection."""
    errors: list[str] = []

    orch_path = root / "lib" / "orchestrate.py"
    if orch_path.is_file():
        tree = ast.parse(orch_path.read_text(encoding="utf-8"), filename=str(orch_path))
        cls = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "RouteRequest"), None)
        if cls is None:
            errors.append("lib/orchestrate.py: RouteRequest class missing")
        else:
            required = tuple(
                stmt.target.id
                for stmt in cls.body
                if isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.value is None
            )
            if required != FROZEN_ROUTE_REQUEST_REQUIRED:
                errors.append(
                    f"lib/orchestrate.py: RouteRequest required fields changed to {required} "
                    f"(frozen contract: {FROZEN_ROUTE_REQUEST_REQUIRED})"
                )

    handoff_path = root / "lib" / "handoff.py"
    if handoff_path.is_file():
        tree = ast.parse(handoff_path.read_text(encoding="utf-8"), filename=str(handoff_path))
        qa_keys: tuple[str, ...] = ()
        base_keys: tuple[str, ...] = ()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "QA_KEYS" and isinstance(node.value, ast.Dict):
                        qa_keys = tuple(
                            k.value for k in node.value.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)
                        )
                    elif isinstance(target, ast.Name) and target.id == "KEYS" and isinstance(node.value, ast.Tuple):
                        base_keys = tuple(
                            e.value for e in node.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)
                        )
        if base_keys != FROZEN_HANDOFF_BASE_KEYS:
            errors.append(
                f"lib/handoff.py: KEYS base entries changed to {base_keys} (frozen: {FROZEN_HANDOFF_BASE_KEYS})"
            )
        if qa_keys != FROZEN_HANDOFF_QA_KEYS:
            errors.append(
                f"lib/handoff.py: QA_KEYS changed to {qa_keys} (frozen: {FROZEN_HANDOFF_QA_KEYS})"
            )
    return errors


def _lf_bytes(text: str) -> int:
    return len(text.replace("\r\n", "\n").encode("utf-8"))


def _dead_factory_sections(rel: str, raw: str) -> list[str]:
    norm = raw.replace("\r\n", "\n")
    parts = norm.split("---", 2)
    body = parts[2].strip() if len(parts) >= 3 else norm
    errors: list[str] = []
    for m in re.finditer(r"^##\s+(.+?)\s*$", body, re.M):
        heading = m.group(1).strip().lower()
        if heading in OMITTED_FACTORY_SECTIONS:
            errors.append(
                f"{rel}: dead section `## {m.group(1).strip()}` is stripped at runtime by lib/brief/context.py"
            )
    return errors


def _markdown_section(text: str, heading: str) -> str:
    norm = text.replace("\r\n", "\n")
    match = re.search(rf"^##\s+{re.escape(heading)}\s*$", norm, re.M)
    if match is None:
        return ""
    rest = norm[match.end():]
    nxt = re.search(r"^##\s+", rest, re.M)
    return rest[: nxt.start()] if nxt is not None else rest


def check_prose_hygiene(root: Path = ROOT) -> list[str]:
    """Enforce root/skill prose ceilings, stop-matrix drift guard, factory.example.md validity, and bot parity."""
    errors: list[str] = []

    fmd = root / "factory.md"
    if fmd.is_file():
        raw = fmd.read_text(encoding="utf-8")
        parts = raw.split("---", 2)
        body = parts[2].strip() if len(parts) >= 3 else raw
        body_bytes = _lf_bytes(body)
        if body_bytes > MAX_FACTORY_BODY_BYTES:
            errors.append(f"factory.md: prose body is {body_bytes} bytes (max {MAX_FACTORY_BODY_BYTES})")
        errors.extend(_dead_factory_sections("factory.md", raw))

    readme = root / "README.md"
    if readme.is_file():
        sz = _lf_bytes(readme.read_text(encoding="utf-8"))
        if sz > MAX_README_BYTES:
            errors.append(f"README.md: {sz} bytes exceeds ceiling of {MAX_README_BYTES} bytes")

    bots_dir = root / "bots"
    if bots_dir.is_dir():
        normalized: dict[str, str] = {}
        for skill in sorted(bots_dir.glob("*-bot/SKILL.md")):
            bot = skill.parent.name
            text = skill.read_text(encoding="utf-8")
            sz = _lf_bytes(text)
            if sz > MAX_BOT_SKILL_BYTES:
                errors.append(f"bots/{bot}/SKILL.md: {sz} bytes exceeds ceiling of {MAX_BOT_SKILL_BYTES} bytes")
            norm = re.sub(r"(?:Claude|Codex|Cursor|Gemini) Bot", "<BOT>", text.replace("\r\n", "\n"))
            norm = re.sub(r"(?:claude|codex|cursor|gemini)-bot", "<bot>", norm)
            norm = re.sub(r"(?:claude -p|codex exec|cursor-agent -p|agy -p)", "<harness>", norm)
            normalized[bot] = norm
        if len(set(normalized.values())) > 1:
            errors.append("bots/*-bot/SKILL.md: bot skill files have drifted apart; keep one shared template")

    factory_skills_dir = root / "skills" / "factory"
    if factory_skills_dir.is_dir():
        for skill in sorted(factory_skills_dir.glob("*/SKILL.md")):
            name = skill.parent.name
            rel = f"skills/factory/{name}/SKILL.md"
            text = skill.read_text(encoding="utf-8")
            sz = _lf_bytes(text)
            ceiling = FACTORY_SKILL_MAX_BYTES.get(name, DEFAULT_FACTORY_SKILL_MAX_BYTES)
            if sz > ceiling:
                errors.append(f"{rel}: {sz} bytes exceeds ceiling of {ceiling} bytes")
            if name == "orchestrator":
                if _ORCHESTRATOR_STOP_MATRIX_HEADER.search(text.replace("\r\n", "\n")):
                    errors.append(
                        f"{rel}: inline Stop/GitHub/Linear matrix table is forbidden; "
                        "reference `orch orchestrator stop-action` instead"
                    )
                stalled = _markdown_section(text, "Stalled ticket")
                if "orch orchestrator stop-action" not in stalled:
                    errors.append(
                        f"{rel}: `## Stalled ticket` must reference `orch orchestrator stop-action`"
                    )

    example = root / "docs" / "factory.example.md"
    if example.is_file():
        raw = example.read_text(encoding="utf-8")
        errors.extend(_dead_factory_sections("docs/factory.example.md", raw))
        from lib.factory_md import load_factory_md

        cfg, findings = load_factory_md(example)
        if findings:
            errors.extend(finding.format("docs/factory.example.md") for finding in findings)
        elif cfg is None:
            errors.append("docs/factory.example.md: load_factory_md returned no FactoryConfig")

    return errors


TRUST_PROMPT_OWNER = "lib/qa_runners/_claude_cloud_exec.py"
_TRUST_PROMPT_NAMES = frozenset({"_looks_like_trust_prompt", "looks_like_trust_prompt"})


def _python_source(path: Path) -> str | None:
    """Read a Python file the way the interpreter does, including a UTF-8 BOM."""
    try:
        with tokenize.open(path) as handle:
            return handle.read()
    except (OSError, SyntaxError, UnicodeError):
        return None


def _import_nodes(tree: ast.AST) -> list[ast.Import | ast.ImportFrom]:
    """Every import in the tree. Imports are statements, so expressions are never visited."""
    found: list[ast.Import | ast.ImportFrom] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
            continue
        for field in ("body", "orelse", "handlers", "finalbody", "cases"):
            children = getattr(node, field, None)
            if isinstance(children, list):
                stack.extend(children)
    return found


class _RepoCache:
    """Shared per-run source and AST cache across invariant checks."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._files: dict[tuple[str, ...], list[tuple[str, Path]]] = {}
        self._sources: dict[Path, str | None] = {}
        self._trees: dict[Path, ast.AST | None] = {}
        self._imports: dict[Path, list[ast.Import | ast.ImportFrom]] = {}

    def files(self, *folders: str) -> list[tuple[str, Path]]:
        if folders not in self._files:
            found: list[tuple[str, Path]] = []
            for folder in folders:
                base = self.root / folder
                if not base.is_dir():
                    continue
                for path in sorted(base.rglob("*.py")):
                    found.append((path.relative_to(self.root).as_posix(), path))
            self._files[folders] = found
        return self._files[folders]

    def source(self, path: Path) -> str | None:
        if path not in self._sources:
            self._sources[path] = _python_source(path)
        return self._sources[path]

    def tree(self, path: Path, rel: str | None = None) -> ast.AST | None:
        if path not in self._trees:
            src = self.source(path)
            self._trees[path] = None if src is None else _parse_python(rel or str(path), src)
        return self._trees[path]

    def imports(self, path: Path, rel: str | None = None) -> list[ast.Import | ast.ImportFrom]:
        if path not in self._imports:
            tree = self.tree(path, rel)
            self._imports[path] = [] if tree is None else _import_nodes(tree)
        return self._imports[path]


def _trust_prompt_defs(path: Path, rel: str, *, cache: _RepoCache | None = None) -> list[tuple[str, int, str, bool]]:
    source = cache.source(path) if cache is not None else _python_source(path)
    if source is None or "looks_like_trust_prompt" not in source:
        return []
    tree = cache.tree(path, rel) if cache is not None else _parse_python(rel, source)
    if tree is None:
        return []
    module_level = {
        id(node)
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in _TRUST_PROMPT_NAMES
    }
    found: list[tuple[str, int, str, bool]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in _TRUST_PROMPT_NAMES:
            found.append((rel, node.lineno, node.name, id(node) in module_level))
    return found


def check_trust_prompt_detector(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    """One packed-PTY trust-prompt detector, the copy the SSH helper ships."""
    errors: list[str] = []
    lib_dir = root / "lib"
    if not lib_dir.is_dir():
        return errors
    hits: list[tuple[str, int, str, bool]] = []
    lib_files = cache.files("lib") if cache is not None else [
        (path.relative_to(root).as_posix(), path) for path in sorted(lib_dir.rglob("*.py"))
    ]
    for rel, path in lib_files:
        hits.extend(_trust_prompt_defs(path, rel, cache=cache))
    owner_hits = [
        hit for hit in hits
        if hit[0] == TRUST_PROMPT_OWNER and hit[2] == "_looks_like_trust_prompt" and hit[3]
    ]
    kept = owner_hits[0] if owner_hits else None
    for rel, lineno, name, _module_level in hits:
        if kept is not None and (rel, lineno, name) == kept[:3]:
            continue
        errors.append(
            f"{rel}:{lineno}: trust-prompt detector copied here; "
            "call `_claude_cloud_exec._looks_like_trust_prompt` "
            f"(the copy shipped over SSH in {TRUST_PROMPT_OWNER})"
        )
    runner_present = (lib_dir / "qa_runners" / "claude_cloud.py").is_file()
    owner_present = (root / TRUST_PROMPT_OWNER).is_file()
    if (owner_present or runner_present) and not owner_hits:
        errors.append(
            f"{TRUST_PROMPT_OWNER}: define `_looks_like_trust_prompt` here; "
            "the local runner calls this SSH-shipped copy"
        )
    return errors


NODE_HARNESS_OWNER = "tests/dashboard_test_support.py"
_NODE_HARNESS_MARKERS = ("class Node {", "nothing to click")
_NODE_HARNESS_FUNCS = frozenset({"run_harness", "_run_page"})
_NODE_HARNESS_DEF = re.compile(r"\bdef\s+(?:run_harness|_run_page)\b")


def check_dashboard_node_harness(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    errors: list[str] = []
    py_files = cache.files("lib", "tests") if cache is not None else _python_files(root)
    for rel, path in py_files:
        if rel == NODE_HARNESS_OWNER:
            continue
        source = cache.source(path) if cache is not None else _python_source(path)
        if source is None or not (
            "nothing to click" in source
            or (any(name in source for name in _NODE_HARNESS_FUNCS) and _NODE_HARNESS_DEF.search(source))
        ):
            continue
        tree = cache.tree(path, rel) if cache is not None else _parse_python(rel, source)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and all(
                marker in node.value for marker in _NODE_HARNESS_MARKERS
            ):
                errors.append(
                    f"{rel}:{node.lineno}: Node page harness copied here; "
                    "import HARNESS from tests.dashboard_test_support"
                )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in _NODE_HARNESS_FUNCS:
                errors.append(
                    f"{rel}:{node.lineno}: def {node.name} copies the Node page harness; "
                    f"import {node.name} from tests.dashboard_test_support"
                )
    return sorted(errors, key=lambda err: (err.split(":", 1)[0], int(err.split(":", 2)[1])))


HELPER_OWNERS = frozenset({
    "lib.dispatch.shared_rules",
    "lib.dashboard_pages.common",
    "tests.dashboard_test_support",
})
_FACADE = "lib/dashboard_page.py"


def _module_name(rel: str) -> str:
    mod = rel[:-3].replace("/", ".")
    if mod.endswith(".__init__"):
        return mod[:-9]
    return mod


def _from_module(rel: str, mod: str, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    package = mod if rel.endswith("/__init__.py") else mod.rpartition(".")[0]
    parts = package.split(".") if package else []
    keep = parts[: len(parts) - (node.level - 1)]
    if node.module:
        keep.extend(node.module.split("."))
    return ".".join(part for part in keep if part) or None


def _unread_names(tree: ast.AST, names: set[str]) -> set[str]:
    unread = set(names)
    for node in ast.walk(tree):
        if not unread:
            break
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            unread.discard(node.id)
        elif isinstance(node, ast.arg):
            unread.discard(node.arg)
    return unread


def _mentions_module(text: str, mod: str) -> bool:
    if mod in text:
        return True
    parent, _, name = mod.rpartition(".")
    if not parent or name not in text or not (f"from {parent} import" in text or "from ." in text):
        return False
    return re.search(rf"\b{re.escape(name)}\b", text) is not None


def _bind_import(
    rel: str, mod: str, node: ast.AST, aliases: dict[str, str], callables: dict[str, str],
    returners: dict[tuple[str, str], str],
) -> None:
    if isinstance(node, ast.Import):
        for alias in node.names:
            aliases[alias.asname or alias.name.rpartition(".")[2]] = alias.name
        return
    if not isinstance(node, ast.ImportFrom):
        return
    source = _from_module(rel, mod, node)
    if not source:
        return
    for alias in node.names:
        if alias.name == "*":
            continue
        bound = alias.asname or alias.name
        returned = returners.get((source, alias.name))
        if returned:
            callables[bound] = returned
        else:
            callables.pop(bound, None)
        aliases[bound] = f"{source}.{alias.name}"


def _call_returns_module(
    expr: ast.AST, aliases: dict[str, str], callables: dict[str, str], returners: dict[tuple[str, str], str],
) -> str | None:
    if not isinstance(expr, ast.Call):
        return None
    func = expr.func
    if isinstance(func, ast.Name):
        return callables.get(func.id)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id not in callables:
        module = aliases.get(func.value.id)
        if module:
            return returners.get((module, func.attr))
    return None


def _returned_module(fn: ast.AST, rel: str, mod: str) -> str | None:
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    aliases: dict[str, str] = {}
    returned = None
    for stmt in fn.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            _bind_import(rel, mod, stmt, aliases, {}, {})
            continue
        if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Name) and stmt.value.id in aliases:
            returned = aliases[stmt.value.id]
            continue
        return None
    return returned


def _string_set(expr: ast.AST, constants: dict[str, set[str]]) -> set[str] | None:
    if isinstance(expr, ast.Name):
        return constants.get(expr.id)
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        values: set[str] = set()
        for elt in expr.elts:
            if not isinstance(elt, ast.Constant) or not isinstance(elt.value, str):
                return None
            values.add(elt.value)
        return values
    return None


def _getattr_names(call: ast.AST, constants: dict[str, set[str]]) -> set[str] | None:
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != "getattr":
        return None
    if len(call.args) < 2:
        return None
    attr = call.args[1]
    if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
        return {attr.value}
    if isinstance(attr, ast.Name):
        return constants.get(attr.id)
    return None


def _attribute_reads(
    rel: str, tree: ast.AST, returners: dict[tuple[str, str], str],
) -> set[tuple[str, str]]:
    mod = _module_name(rel)
    reads: set[tuple[str, str]] = set()

    def expr_module(expr: ast.AST, aliases: dict[str, str], callables: dict[str, str]) -> str | None:
        returned = _call_returns_module(expr, aliases, callables, returners)
        if returned:
            return returned
        if isinstance(expr, ast.Name) and expr.id in aliases and expr.id not in callables:
            return aliases[expr.id]
        return None

    def note(
        node: ast.AST, aliases: dict[str, str], callables: dict[str, str], constants: dict[str, set[str]],
    ) -> None:
        if not aliases and not callables:
            return
        bound = dict(constants)
        for child in ast.walk(node):
            if isinstance(child, ast.For) and isinstance(child.target, ast.Name):
                values = _string_set(child.iter, bound)
                if values is not None:
                    bound[child.target.id] = values
            elif isinstance(child, ast.Assign) and len(child.targets) == 1 and isinstance(child.targets[0], ast.Name):
                values = _string_set(child.value, bound)
                if values is not None:
                    bound[child.targets[0].id] = values
            if isinstance(child, ast.Attribute):
                module = expr_module(child.value, aliases, callables)
                if module:
                    reads.add((module, child.attr))
                continue
            names = _getattr_names(child, bound)
            if not names or not isinstance(child, ast.Call):
                continue
            module = expr_module(child.args[0], aliases, callables)
            if module:
                reads.update((module, name) for name in names)

    def note_exprs(
        stmt: ast.stmt, aliases: dict[str, str], callables: dict[str, str], constants: dict[str, set[str]],
    ) -> None:
        if not aliases and not callables:
            return
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in stmt.decorator_list:
                note(dec, aliases, callables, constants)
            for default in (*stmt.args.defaults, *(d for d in stmt.args.kw_defaults if d is not None)):
                note(default, aliases, callables, constants)
            if stmt.returns is not None:
                note(stmt.returns, aliases, callables, constants)
            return
        if isinstance(stmt, ast.ClassDef):
            for dec in stmt.decorator_list:
                note(dec, aliases, callables, constants)
            for base in stmt.bases:
                note(base, aliases, callables, constants)
            for kw in stmt.keywords:
                note(kw, aliases, callables, constants)
            return
        if isinstance(stmt, ast.If):
            note(stmt.test, aliases, callables, constants)
            return
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            note(stmt.iter, aliases, callables, constants)
            return
        if isinstance(stmt, ast.While):
            note(stmt.test, aliases, callables, constants)
            return
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                note(item, aliases, callables, constants)
            return
        if isinstance(stmt, ast.Try):
            for handler in stmt.handlers:
                if handler.type is not None:
                    note(handler.type, aliases, callables, constants)
            return
        note(stmt, aliases, callables, constants)

    def scan(
        stmts: list[ast.stmt], aliases: dict[str, str], callables: dict[str, str], constants: dict[str, set[str]],
    ) -> None:
        aliases = dict(aliases)
        callables = dict(callables)
        constants = dict(constants)
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and (mod, stmt.name) in returners:
                callables[stmt.name] = returners[(mod, stmt.name)]
        for stmt in stmts:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                _bind_import(rel, mod, stmt, aliases, callables, returners)
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                note_exprs(stmt, aliases, callables, constants)
                scan(stmt.body, aliases, callables, constants)
                continue
            value = None
            target = None
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                target, value = stmt.targets[0].id, stmt.value
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                target, value = stmt.target.id, stmt.value
            loop_constants = constants
            if isinstance(stmt, ast.For) and isinstance(stmt.target, ast.Name):
                values = _string_set(stmt.iter, constants)
                if values is not None:
                    loop_constants = dict(constants)
                    loop_constants[stmt.target.id] = values
            note_exprs(stmt, aliases, callables, loop_constants)
            if target and value is not None:
                strings = _string_set(value, constants)
                if strings is not None:
                    constants[target] = strings
                found = expr_module(value, aliases, callables)
                if found:
                    aliases[target] = found
                    callables.pop(target, None)
            if isinstance(stmt, ast.If):
                scan(stmt.body, aliases, callables, constants)
                scan(stmt.orelse, aliases, callables, constants)
            elif isinstance(stmt, ast.For):
                scan(stmt.body, aliases, callables, loop_constants)
                scan(stmt.orelse, aliases, callables, constants)
            elif isinstance(stmt, (ast.While, ast.With)):
                scan(stmt.body, aliases, callables, constants)
            elif isinstance(stmt, ast.Try):
                scan(stmt.body, aliases, callables, constants)
                for handler in stmt.handlers:
                    scan(handler.body, aliases, callables, constants)
                scan(stmt.orelse, aliases, callables, constants)
                scan(stmt.finalbody, aliases, callables, constants)

    scan(tree.body, {}, {}, {})
    return reads


def _walk_defs(stmts: list[ast.stmt]) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    found: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    stack: list[list[ast.stmt]] = [stmts]
    while stack:
        for stmt in stack.pop():
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.append(stmt)
                stack.append(stmt.body)
            elif isinstance(stmt, ast.ClassDef):
                stack.append(stmt.body)
            elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                stack.append(stmt.body)
                if stmt.orelse:
                    stack.append(stmt.orelse)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                stack.append(stmt.body)
            elif isinstance(stmt, ast.Try):
                stack.append(stmt.body)
                for handler in stmt.handlers:
                    stack.append(handler.body)
                if stmt.orelse:
                    stack.append(stmt.orelse)
                if stmt.finalbody:
                    stack.append(stmt.finalbody)
    return found


def _module_returners(parsed: dict[str, ast.AST], targets: set[str]) -> dict[tuple[str, str], str]:
    found: dict[tuple[str, str], str] = {}
    for rel, tree in parsed.items():
        if not isinstance(tree, ast.Module):
            continue
        mod = _module_name(rel)
        for node in _walk_defs(tree.body):
            returned = _returned_module(node, rel, mod)
            if returned in targets:
                found[(mod, node.name)] = returned
    while True:
        grown = False
        for rel, tree in parsed.items():
            if not isinstance(tree, ast.Module):
                continue
            mod = _module_name(rel)
            for node in tree.body:
                if not isinstance(node, ast.ImportFrom):
                    continue
                source = _from_module(rel, mod, node)
                for alias in node.names:
                    returned = found.get((source, alias.name))
                    key = (mod, alias.asname or alias.name)
                    if returned and key not in found:
                        found[key] = returned
                        grown = True
        if not grown:
            return found


def _python_files(root: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for folder in ("lib", "tests"):
        base = root / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            found.append((path.relative_to(root).as_posix(), path))
    return found


def _parse_python(rel: str, source: str) -> ast.AST | None:
    try:
        return ast.parse(source, filename=rel)
    except SyntaxError:
        return None


def check_moved_helper_imports(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    """A name taken from a moved helper's owner must be read here, or imported from here."""
    py_files = cache.files("lib", "tests") if cache is not None else _python_files(root)
    paths: dict[str, Path] = {}
    texts: dict[str, str] = {}
    for rel, path in py_files:
        source = cache.source(path) if cache is not None else _python_source(path)
        if source is not None:
            paths[rel] = path
            texts[rel] = source

    def _get_tree(rel: str, source: str) -> ast.AST | None:
        if cache is not None:
            return cache.tree(paths[rel], rel)
        return _parse_python(rel, source)

    # First find the names nothing in the importing file reads. There are only ever a few, so the
    # search for an outside reader below is limited to files that could hold one.
    unread: list[tuple[str, str, int, str, str, str]] = []
    for rel, source in texts.items():
        if rel == _FACADE or not any(owner in source for owner in HELPER_OWNERS):
            continue
        tree = _get_tree(rel, source)
        if tree is None:
            continue
        mod = _module_name(rel)
        owner_imports = [
            (owner, node)
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and (owner := _from_module(rel, mod, node)) in HELPER_OWNERS
        ]
        if not owner_imports:
            continue
        bindings = [
            (node.lineno, alias.asname or alias.name, owner, alias.name)
            for owner, node in owner_imports for alias in node.names if alias.name != "*"
        ]
        unread_here = _unread_names(tree, {bound for _, bound, _, _ in bindings})
        unread.extend(
            (rel, mod, lineno, bound, owner, name)
            for lineno, bound, owner, name in bindings if bound in unread_here
        )
    if not unread:
        return []

    parsed: dict[str, ast.AST] = {}
    read_hints = ("import *", "import*", *sorted({item[3] for item in unread}))
    for rel, source in texts.items():
        if any(hint in source for hint in read_hints) and (tree := _get_tree(rel, source)) is not None:
            parsed[rel] = tree

    returners: dict[tuple[str, str], str] = {}
    reached = {item[1] for item in unread}
    pending = set(reached)
    while True:
        for rel, source in texts.items():
            if rel in parsed or not any(_mentions_module(source, mod) for mod in pending):
                continue
            tree = _get_tree(rel, source)
            if tree is not None:
                parsed[rel] = tree
        found = _module_returners(parsed, reached)
        if found.keys() <= returners.keys():
            break
        returners.update(found)
        pending = {mod for mod, _ in found} - reached
        reached |= pending

    imported_from: dict[tuple[str, str], list[str]] = {}
    star_imports: set[str] = set()
    for rel, tree in parsed.items():
        mod = _module_name(rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            source = _from_module(rel, mod, node)
            if not source:
                continue
            for alias in node.names:
                if alias.name == "*":
                    star_imports.add(source)
                else:
                    imported_from.setdefault((source, alias.name), []).append(rel)
        for module, attr in _attribute_reads(rel, tree, returners):
            imported_from.setdefault((module, attr), []).append(rel)

    return [
        f"{rel}:{lineno}: unused import `{bound}` from `{owner}`; "
        f"delete it and import `{name}` from `{owner}` where it is read"
        for rel, mod, lineno, bound, owner, name in unread
        if mod not in star_imports and not any(other != rel for other in imported_from.get((mod, bound), ()))
    ]


def check_commonmark_fence_regexes(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    """Prevent recurring non-CommonMark fence regexes (`^\\s*`, `^[ \\t]*`, `^ *`) in lib/."""
    errors: list[str] = []
    lib_dir = root / "lib"
    if not lib_dir.is_dir():
        return errors
    lib_files = cache.files("lib") if cache is not None else [
        (path.relative_to(root).as_posix(), path) for path in sorted(lib_dir.rglob("*.py"))
    ]
    for rel, path in lib_files:
        text = cache.source(path) if cache is not None else path.read_text(encoding="utf-8", errors="ignore")
        if text is None or "FENCE" not in text.upper():
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if "FENCE" in line.upper() and _BAD_FENCE_REGEX.search(line):
                errors.append(
                    f"{rel}:{lineno}: non-CommonMark fence regex (use `lib.markdown_fences.non_fenced_lines` or `^ {{0,3}}`)"
                )
    return errors


LEAF_MODULES = (
    "lib/redact.py",
    "lib/pr_title.py",
    "lib/types.py",
    "lib/markdown_fences.py",
    "lib/ticket_type.py",
)
LEAF_FORBIDDEN = (
    "lib.dispatch",
    "lib.dispatcher",
    "lib.dashboard",
    "lib.queue",
    "lib.commands",
)


def _top_level_import_names(tree: ast.AST, rel: str, mod: str) -> set[str]:
    if not isinstance(tree, ast.Module):
        return set()
    names: set[str] = set()
    stack: list[list[ast.stmt]] = [tree.body]
    while stack:
        for stmt in stack.pop():
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    names.add(alias.name)
            elif isinstance(stmt, ast.ImportFrom):
                base = _from_module(rel, mod, stmt)
                if base:
                    for alias in stmt.names:
                        names.add(base if alias.name == "*" else f"{base}.{alias.name}")
            elif isinstance(stmt, ast.If):
                if not _is_type_checking(stmt.test):
                    stack.append(stmt.body)
                if stmt.orelse:
                    stack.append(stmt.orelse)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                stack.append(stmt.body)
                for handler in stmt.handlers:
                    stack.append(handler.body)
                if stmt.orelse:
                    stack.append(stmt.orelse)
                if stmt.finalbody:
                    stack.append(stmt.finalbody)
            elif isinstance(stmt, (ast.With, ast.ClassDef)):
                stack.append(stmt.body)
            elif isinstance(stmt, (ast.For, ast.While)):
                stack.append(stmt.body)
                if stmt.orelse:
                    stack.append(stmt.orelse)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    stack.append(case.body)
    return names


def _resolve_lib_module(name: str, known: set[str]) -> str | None:
    while name:
        if name in known:
            return name
        parent, sep, _ = name.rpartition(".")
        if not sep:
            return None
        name = parent
    return None


def _tarjan_sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    index_counter = 0
    index: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    for start in sorted(graph):
        if start in index:
            continue
        index[start] = lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)
        call_stack: list[tuple[str, Iterator[str]]] = [(start, iter(sorted(graph[start])))]
        while call_stack:
            v, neighbors = call_stack[-1]
            try:
                w = next(neighbors)
            except StopIteration:
                call_stack.pop()
                if lowlink[v] == index[v]:
                    comp: list[str] = []
                    while True:
                        member = stack.pop()
                        on_stack.remove(member)
                        comp.append(member)
                        if member == v:
                            break
                    if len(comp) > 1:
                        sccs.append(sorted(comp))
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[v])
                continue
            if w not in index:
                index[w] = lowlink[w] = index_counter
                index_counter += 1
                stack.append(w)
                on_stack.add(w)
                call_stack.append((w, iter(sorted(graph[w]))))
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], index[w])

    return sorted(sccs)


def _cycle_trace(graph: dict[str, set[str]], comp: list[str]) -> list[str]:
    comp_set = set(comp)
    start = comp[0]
    queue: deque[tuple[str, list[str]]] = deque()
    seen: set[str] = set()
    for nxt in sorted(graph[start] & comp_set):
        seen.add(nxt)
        queue.append((nxt, [start, nxt]))
    while queue:
        node, path = queue.popleft()
        for nxt in sorted(graph[node] & comp_set):
            if nxt == start:
                return [*path, start]
            if nxt not in seen:
                seen.add(nxt)
                queue.append((nxt, [*path, nxt]))
    return [*comp, start]


def check_import_cycles(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    repo_cache = cache if cache is not None else _RepoCache(root)
    lib_files = repo_cache.files("lib")
    known = {_module_name(rel) for rel, _ in lib_files}
    graph: dict[str, set[str]] = {mod: set() for mod in known}
    for rel, path in lib_files:
        tree = repo_cache.tree(path, rel)
        if tree is None:
            continue
        mod = _module_name(rel)
        targets = graph[mod]
        for raw in _top_level_import_names(tree, rel, mod):
            target = _resolve_lib_module(raw, known)
            if target is None or target == mod or mod.startswith(target + "."):
                continue
            targets.add(target)
    errors: list[str] = []
    for comp in _tarjan_sccs(graph):
        trace = " -> ".join(_cycle_trace(graph, comp))
        errors.append(f"lib import cycle: {', '.join(comp)} ({trace})")
    return errors


def _is_forbidden_leaf_import(name: str) -> bool:
    if name.startswith("lib.dashboard_"):
        return True
    return any(name == target or name.startswith(target + ".") for target in LEAF_FORBIDDEN)


def _runtime_forbidden_leaf_imports(tree: ast.AST, rel: str, mod: str) -> set[str]:
    flagged: set[str] = set()

    def _walk(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            for stmt in node.orelse:
                _walk(stmt)
            return
        if isinstance(node, ast.Import):
            flagged.update(alias.name for alias in node.names if _is_forbidden_leaf_import(alias.name))
        elif isinstance(node, ast.ImportFrom):
            base = _from_module(rel, mod, node)
            if base and _is_forbidden_leaf_import(base):
                flagged.add(base)
            elif base:
                for alias in node.names:
                    candidate = f"{base}.{alias.name}"
                    if alias.name != "*" and _is_forbidden_leaf_import(candidate):
                        flagged.add(candidate)
        for child in ast.iter_child_nodes(node):
            _walk(child)

    _walk(tree)
    return flagged


def check_layer_boundaries(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    repo_cache = cache if cache is not None else _RepoCache(root)
    errors: list[str] = []
    for rel in LEAF_MODULES:
        path = root / rel
        if not path.is_file():
            continue
        tree = repo_cache.tree(path, rel)
        if tree is None:
            continue
        mod = _module_name(rel)
        for bad in sorted(_runtime_forbidden_leaf_imports(tree, rel, mod)):
            errors.append(f"{rel}: leaf module imports `{bad}` at runtime")
    return errors


IMPORT_DISTRIBUTIONS = {
    "yaml": "PyYAML",
    "markdown_it": "markdown-it-py",
}
_REQUIREMENT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")


def _canonical_distribution(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared_requirements(root: Path) -> set[str]:
    path = root / "requirements.txt"
    if not path.is_file():
        return set()
    declared: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _REQUIREMENT_NAME.match(line.split("#", 1)[0].strip())
        if match:
            declared.add(_canonical_distribution(match.group(0)))
    return declared


def _bin_python_scripts(root: Path) -> list[tuple[str, Path]]:
    base = root / "bin"
    if not base.is_dir():
        return []
    found: list[tuple[str, Path]] = []
    for path in sorted(base.iterdir()):
        if not path.is_file():
            continue
        if path.suffix != ".py":
            with path.open("rb") as handle:
                first = handle.readline()
            if not (first.startswith(b"#!") and b"python" in first):
                continue
        found.append((path.relative_to(root).as_posix(), path))
    return found


def _is_first_party(root: Path, top: str) -> bool:
    return (root / top).is_dir() or (root / f"{top}.py").is_file()


def check_dependency_manifest(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    repo_cache = cache if cache is not None else _RepoCache(root)
    declared = _declared_requirements(root)
    first_importer: dict[str, str] = {}
    for rel, path in [*repo_cache.files("lib"), *_bin_python_scripts(root)]:
        for node in repo_cache.imports(path, rel):
            if isinstance(node, ast.Import):
                tops = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                tops = [node.module.split(".")[0]]
            else:
                continue
            for top in tops:
                first_importer.setdefault(top, rel)
    errors: list[str] = []
    for top, rel in sorted(first_importer.items()):
        if top in sys.stdlib_module_names or _is_first_party(root, top):
            continue
        dist = IMPORT_DISTRIBUTIONS.get(top, top)
        if _canonical_distribution(dist) not in declared:
            errors.append(f"{rel}: imports `{top}` but requirements.txt does not declare `{dist}`")
    return errors


PRIVATE_IMPORT_BASELINE = 919


def _count_private_lib_imports(imports: list[ast.Import | ast.ImportFrom], rel: str, mod: str) -> int:
    count = 0
    for node in imports:
        if not isinstance(node, ast.ImportFrom):
            continue
        base = _from_module(rel, mod, node)
        if base is None or base == mod or not (base == "lib" or base.startswith("lib.")):
            continue
        count += sum(1 for alias in node.names if alias.name.startswith("_"))
    return count


_GATE_HIDE_MARKERS = frozenset({"fence", "code_block", "html_block", "blockquote_open"})
GATE_VISIBILITY_OWNER = "lib/feeder_gates.py"


def check_gate_line_visibility(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    """Gate lines are hidden in one place, the walker the feeder already uses."""
    errors: list[str] = []
    lib_dir = root / "lib"
    lib_files = cache.files("lib") if cache is not None else (
        [(path.relative_to(root).as_posix(), path) for path in sorted(lib_dir.rglob("*.py"))]
        if lib_dir.is_dir() else []
    )
    owner_found = False
    for rel, path in lib_files:
        source = cache.source(path) if cache is not None else _python_source(path)
        if source is None or not (rel == GATE_VISIBILITY_OWNER or all(marker in source for marker in _GATE_HIDE_MARKERS)):
            continue
        tree = cache.tree(path, rel) if cache is not None else _parse_python(rel, source)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if rel == GATE_VISIBILITY_OWNER and isinstance(node, ast.FunctionDef) and node.name == "visible_gate_entries":
                owner_found = True
            if rel == GATE_VISIBILITY_OWNER or not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                continue
            values = {
                elt.value
                for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            }
            if _GATE_HIDE_MARKERS <= values:
                errors.append(
                    f"{rel}:{node.lineno}: gate-line visibility copied here; "
                    "use `lib.feeder_gates.visible_gate_entries`"
                )
    if (root / GATE_VISIBILITY_OWNER).is_file() and not owner_found:
        errors.append(
            f"{GATE_VISIBILITY_OWNER}: define `visible_gate_entries` here; "
            "publish and the feeder both read gate lines through it"
        )
    return errors


SCOPE_SQL_OWNER = "lib/knowledge_store.py"
SCOPE_SQL_FUNCTION = "scope_filter_clauses"
_SCOPE_SQL_PREDICATE = re.compile(r"\bscope_kind\s*(?:[=!<>]|\b(?:IN|IS|LIKE|GLOB)\b)", re.IGNORECASE)


def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST | None:
    current: ast.AST | None = node
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
        current = parents.get(current)
    return None


def check_knowledge_scope_sql(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    """One scope-SQL writer. Store reads and retrieval both call it."""
    errors: list[str] = []
    lib_dir = root / "lib"
    lib_files = cache.files("lib") if cache is not None else (
        [(path.relative_to(root).as_posix(), path) for path in sorted(lib_dir.rglob("*.py"))]
        if lib_dir.is_dir() else []
    )
    owner_found = False
    seen: set[tuple[str, int]] = set()
    for rel, path in lib_files:
        source = cache.source(path) if cache is not None else _python_source(path)
        if source is None or "scope_kind" not in source.lower():
            continue
        tree = cache.tree(path, rel) if cache is not None else _parse_python(rel, source)
        if tree is None:
            continue
        nodes, parents = _nodes_and_parents(tree)
        for node in nodes:
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if not _SCOPE_SQL_PREDICATE.search(node.value):
                continue
            owner = _enclosing_function(node, parents)
            if rel == SCOPE_SQL_OWNER and owner is not None and owner.name == SCOPE_SQL_FUNCTION:
                owner_found = True
                continue
            key = (rel, node.lineno)
            if key in seen:
                continue
            seen.add(key)
            errors.append(
                f"{rel}:{node.lineno}: knowledge scope SQL copied here; "
                f"call `{SCOPE_SQL_OWNER.removesuffix('.py').replace('/', '.')}.{SCOPE_SQL_FUNCTION}`"
            )
    if (root / SCOPE_SQL_OWNER).is_file() and not owner_found:
        errors.append(
            f"{SCOPE_SQL_OWNER}: define `{SCOPE_SQL_FUNCTION}` here; "
            "store reads and retrieval indexes both call it"
        )
    return errors


_PORT_HELPER_NAMES = frozenset({
    "free_port", "_free_port", "closed_port", "_closed_port_url",
    "_closed_loopback_port", "_closed_local_base_url",
})
# Every finding needs one of these names in the file, so a file without them is not parsed.
_PORT_SOURCE_NAMES = (*sorted(_PORT_HELPER_NAMES), "getsockname", "port_of")
_RESERVED_PORT_FIX = (
    "hold the socket with tests.loopback.reserved_port() until the listener owns the port"
)


_PORT = "port"
# getsockname() for AF_INET and AF_INET6. Each entry says whether that position holds the port.
_SOCKET_ADDRESSES = ((None, _PORT), (None, _PORT, None, None))


def _nodes_and_parents(tree: ast.AST) -> tuple[list[ast.AST], dict[ast.AST, ast.AST]]:
    """Every node in `ast.walk` order, and the parent of each, from one pass."""
    nodes = [tree]
    parents: dict[ast.AST, ast.AST] = {}
    for parent in nodes:
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
            nodes.append(child)
    return nodes, parents


def _enclosing_scope(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST:
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            return current
    return current


def _dotted_name(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (base := _dotted_name(node.value)):
        return f"{base}.{node.attr}"
    return None


def _call_name(node: ast.AST, imported: dict[str, str]) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return imported.get(node.func.id, node.func.id) if isinstance(node.func, ast.Name) else None


def _method_owner(node: ast.AST, *methods: str) -> str | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in methods:
        return _dotted_name(node.func.value)
    return None


def _has_ephemeral_address(call: ast.Call) -> bool:
    address = call.args[0] if call.args else None
    if not isinstance(address, ast.Tuple) or len(address.elts) < 2:
        return False
    port = address.elts[1]
    return isinstance(port, ast.Constant) and port.value == 0


def _carries_port(shape: object) -> bool:
    return shape == _PORT or (isinstance(shape, tuple) and any(map(_carries_port, shape)))


def _element_shape(shape: object, index: ast.AST) -> object:
    if not isinstance(shape, tuple):
        return shape
    try:
        if isinstance(index, ast.Slice):
            bounds = (index.lower, index.upper, index.step)
            return shape[slice(*(None if bound is None else ast.literal_eval(bound) for bound in bounds))]
        return shape[ast.literal_eval(index)]
    except IndexError:
        return None
    except (TypeError, ValueError):
        return _PORT if _carries_port(shape) else None


def _target_shapes(target: ast.AST, shape: object) -> Iterator[tuple[str, object]]:
    """Each name an assignment gives the port to, with the port's position inside its value."""
    if not _carries_port(shape):
        return
    if isinstance(target, ast.Starred):
        yield from _target_shapes(target.value, shape)
    elif isinstance(target, ast.Subscript):
        yield from _target_shapes(target.value, _PORT)
    elif isinstance(target, (ast.Tuple, ast.List)):
        parts: list[object] = [_PORT] * len(target.elts)
        if isinstance(shape, tuple):
            star = next((i for i, elt in enumerate(target.elts) if isinstance(elt, ast.Starred)), None)
            parts = list(shape)
            if star is not None:
                end = max(star, len(shape) - (len(target.elts) - star - 1))
                parts = [*shape[:star], shape[star:end], *shape[end:]]
        for elt, part in zip(target.elts, parts, strict=False):
            yield from _target_shapes(elt, part)
    elif name := _dotted_name(target):
        yield name, shape


class _Kept(NamedTuple):
    """The names that hold the port of `sockets`, given the shape `address` of getsockname()."""

    sockets: set[str]
    address: tuple
    names: dict[str, object]


class _LoopbackScope:
    """Finds sockets one function (or module) binds to port 0, releases, and then uses the port of."""

    def __init__(self, scope: ast.AST, parents: dict[ast.AST, ast.AST], imported: dict[str, str]) -> None:
        self.scope = scope
        self.parents = parents
        self.imported = imported

    def _call_name(self, node: ast.AST) -> str | None:
        return _call_name(node, self.imported)

    def _context(self, node: ast.AST) -> ast.AST:
        """The context manager behind `closing(...)` or `stack.enter_context(...)`."""
        while self._call_name(node) in {"closing", "enter_context"} and node.args:
            node = node.args[0]
        return node

    @staticmethod
    def _bindings(region: ast.AST) -> Iterator[tuple[ast.AST, ast.AST, ast.AST]]:
        """(statement, target, value) for each assignment and `with ... as`."""
        for node in ast.walk(region):
            if isinstance(node, ast.Assign):
                yield from ((node, target, node.value) for target in node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                yield node, node.target, node.value
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                yield from ((node, item.optional_vars, item.context_expr) for item in node.items if item.optional_vars)

    def _sockets(self, region: ast.AST, owners: set[str]) -> set[str]:
        """The owners, their aliases, and what `held.__enter__()` or `held.enter_context(...)` gave out."""
        sockets = set(owners)
        while True:
            found = {
                name
                for _, target, value in self._bindings(region)
                if (name := _dotted_name(target)) and (
                    _dotted_name(self._context(value)) in sockets
                    or _method_owner(value, "__enter__", "enter_context") in sockets
                )
            }
            if found <= sockets:
                return sockets
            sockets |= found

    def _reservations(self, region: ast.AST, sockets: set[str]) -> list[ast.Call]:
        return [
            context
            for _, target, value in self._bindings(region)
            if _dotted_name(target) in sockets
            and isinstance(context := self._context(value), ast.Call)
            and self._call_name(context) == "reserved_port"
        ]

    def _binds_port_zero(self, region: ast.AST, sockets: set[str]) -> bool:
        return any(
            isinstance(node, ast.Call) and _method_owner(node, "bind") in sockets and _has_ephemeral_address(node)
            for node in ast.walk(region)
        ) or any(
            _dotted_name(target) in sockets
            and isinstance(context := self._context(value), ast.Call)
            and self._call_name(context) == "create_server"
            and _has_ephemeral_address(context)
            for _, target, value in self._bindings(region)
        )

    def _handed_over(self, reservations: list[ast.Call], sockets: set[str], released: tuple[int, int]) -> bool:
        """An inheritable reservation may close once a child has its descriptor: the child owns the port."""
        inheritable = any(
            keyword.arg == "inheritable" and not (isinstance(keyword.value, ast.Constant) and not keyword.value.value)
            for call in reservations for keyword in call.keywords
        )
        return inheritable and any(
            isinstance(node, ast.Call)
            and (node.lineno, node.col_offset) < released
            and self._call_name(node) != "port_of"
            and (
                _method_owner(node, "fileno") in sockets
                or any(_dotted_name(arg) in sockets for arg in [*node.args, *(kw.value for kw in node.keywords)])
            )
            for node in ast.walk(self.scope)
        )

    def _shape(self, node: ast.AST, kept: _Kept) -> object:
        """Where the value holds the port: `_PORT`, a tuple of element shapes, or None. A client's result has none."""
        def shape(child: ast.AST) -> object:
            return self._shape(child, kept)

        if name := _dotted_name(node):
            return kept.names.get(name)
        if _method_owner(node, "getsockname") in kept.sockets:
            return kept.address
        if isinstance(node, ast.Subscript):
            return _element_shape(shape(node.value), node.slice)
        if isinstance(node, (ast.NamedExpr, ast.Starred)):
            return shape(node.value)
        if isinstance(node, (ast.Tuple, ast.List)) and not any(isinstance(elt, ast.Starred) for elt in node.elts):
            return tuple(map(shape, node.elts))
        if isinstance(node, ast.Call):
            values = [*node.args, *(keyword.value for keyword in node.keywords)]
            called = self._call_name(node)
            if called == "port_of":
                return _PORT if any(_dotted_name(value) in kept.sockets for value in values) else None
            if called in {"list", "tuple"} and len(values) == 1:
                return shape(values[0])
            keeps = called == "format" or (isinstance(node.func, ast.Name) and called in {"int", "str"})
            return _PORT if keeps and any(_carries_port(shape(value)) for value in values) else None
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return _PORT if _carries_port(shape(node.elt)) else None
        if isinstance(node, (
            ast.JoinedStr, ast.FormattedValue, ast.BinOp, ast.Tuple, ast.List, ast.Set, ast.Dict, ast.IfExp, ast.BoolOp,
        )):
            return _PORT if any(_carries_port(shape(child)) for child in ast.iter_child_nodes(node)) else None
        return None

    def _kept_ports(self, region: ast.AST, sockets: set[str], address: tuple) -> _Kept:
        stores = [(target, value) for _, target, value in self._bindings(region)]
        for node in ast.walk(region):
            if isinstance(node, ast.AugAssign):
                stores.append((node.target, node.value))
            elif _method_owner(node, "append", "add", "extend"):
                stores.extend((node.func.value, ast.List([arg], ast.Load())) for arg in node.args)
        names: dict[str, object] = {}
        kept = _Kept(sockets, address, names)
        while True:
            before = dict(names)
            for target, value in stores:
                for name, shape in _target_shapes(target, self._shape(value, kept)):
                    names[name] = shape if names.get(name, shape) == shape else _PORT
            if names == before:
                return kept

    def _mentions_port(self, node: ast.AST, kept: _Kept) -> bool:
        if _carries_port(self._shape(node, kept)):
            return True
        if isinstance(node, ast.Subscript) and _carries_port(self._shape(node.value, kept)):
            return False
        return any(self._mentions_port(child, kept) for child in ast.iter_child_nodes(node))

    def _ancestors(self, node: ast.AST) -> Iterator[ast.AST]:
        while node in self.parents and node is not self.scope:
            node = self.parents[node]
            yield node

    def _block(self, statement: ast.AST) -> list[ast.stmt]:
        fields = ast.iter_fields(self.parents[statement])
        return next((block for _, block in fields if isinstance(block, list) and statement in block), [])

    def _only_asserted(self, use: ast.AST) -> bool:
        """An assertion that compares the port with recorded text does not reuse it. One that calls out with it does."""
        for ancestor in self._ancestors(use):
            if isinstance(ancestor, ast.Assert):
                return True
            if isinstance(ancestor, ast.stmt) or (
                isinstance(ancestor, ast.Call) and self._call_name(ancestor) not in {"str", "int", "format", "replace"}
            ):
                return False
        return False

    def _last_position(self, release: ast.AST) -> tuple[float, float]:
        """Where control leaves the function after the release, as in `s.close(); pytest.skip(...)`."""
        statement = next(node for node in (release, *self._ancestors(release)) if isinstance(node, ast.stmt))
        for later in self._block(statement):
            leaves = isinstance(later, (ast.Return, ast.Raise)) or (
                isinstance(later, ast.Expr) and self._call_name(later.value) in {"skip", "fail"}
            )
            if leaves and later.lineno >= statement.end_lineno:
                return (later.end_lineno, later.end_col_offset)
        return (float("inf"), 0)

    def _rebound(self, name: str, released: tuple[int, int], use: ast.AST) -> bool:
        """True when every path from the release to the use gives the name a new value first."""
        path = [use, *self._ancestors(use)]
        for statement, target, _ in self._bindings(self.scope):
            stored = {_dotted_name(node) for node in ast.walk(target) if isinstance(getattr(node, "ctx", None), ast.Store)}
            if isinstance(statement, ast.NamedExpr) or name not in stored:
                continue
            end = target if isinstance(statement, (ast.With, ast.AsyncWith)) else statement
            if not released < (end.end_lineno, end.end_col_offset) <= (use.lineno, use.col_offset):
                continue
            while isinstance(self.parents.get(statement), (ast.With, ast.AsyncWith)):
                statement = self.parents[statement]
            block = self._block(statement)
            if any(node in block for node in path):
                return True
        return False

    def _used_after(self, release: ast.AST, kept: _Kept) -> bool:
        released, last = (release.end_lineno, release.end_col_offset), self._last_position(release)
        for node in ast.walk(self.scope):
            name = _dotted_name(node)
            if name not in kept.names or not isinstance(node.ctx, ast.Load):
                continue
            if not released <= (node.lineno, node.col_offset) < last:
                continue
            value = node
            while isinstance(parent := self.parents[value], ast.Subscript) and parent.value is value:
                value = parent
            if (
                _carries_port(self._shape(value, kept))
                and not self._only_asserted(value)
                and not self._rebound(name, released, node)
            ):
                return True
        return False

    def _returned(self, block: ast.AST, kept: _Kept, *, wrapped: bool) -> bool:
        return any(
            isinstance(node, ast.Return) and node.value is not None
            and _enclosing_scope(node, self.parents) is self.scope
            and (self._mentions_port(node.value, kept) if wrapped else _carries_port(self._shape(node.value, kept)))
            for node in ast.walk(block)
        )

    def _releases_port(
        self, release: ast.AST, region: ast.AST, owners: set[str], returning: ast.AST | None,
    ) -> bool:
        sockets = self._sockets(region, owners)
        reservations = self._reservations(region, sockets)
        if not reservations and not self._binds_port_zero(region, sockets):
            return False
        if self._handed_over(reservations, sockets, (release.end_lineno, release.end_col_offset)):
            return False
        # A raw socket's block also rejects a port returned inside another value, such as `Endpoint(port)`.
        wrapped = not reservations and release is returning
        return any(
            self._used_after(release, kept)
            or (returning is not None and self._returned(returning, kept, wrapped=wrapped))
            for kept in (self._kept_ports(region, sockets, address) for address in _SOCKET_ADDRESSES)
        )

    def exit_releases_port(self, node: ast.With | ast.AsyncWith) -> bool:
        for item in node.items:
            entered = _dotted_name(self._context(item.context_expr))
            owners = {name for name in (entered, _dotted_name(item.optional_vars)) if name}
            if owners and self._releases_port(node, self.scope if entered else node, owners, node):
                return True
        return False

    def close_releases_port(self, node: ast.Call) -> bool:
        owner = _method_owner(node, "close", "__exit__")
        if owner is None:
            return False
        path = [node, *self._ancestors(node)]
        returning = next((
            parent for child, parent in zip(path, path[1:], strict=False)
            if isinstance(parent, ast.Try) and child in parent.finalbody
        ), None)
        return self._releases_port(node, self.scope, {owner}, returning)


def check_held_loopback_ports(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    """Tests must not bind port 0, close the socket, then reuse the released port number."""
    repo_cache = cache if cache is not None else _RepoCache(root)
    errors: list[str] = []
    files = [
        *repo_cache.files("tests"),
        *[
            (path.relative_to(root).as_posix(), path)
            for path in sorted((root / "scripts").glob("*.py"))
        ],
    ]
    for rel, path in files:
        if rel == "tests/loopback.py":
            continue
        source = repo_cache.source(path)
        if source is None or not any(name in source for name in _PORT_SOURCE_NAMES):
            continue
        tree = repo_cache.tree(path, rel)
        if tree is None:
            continue
        nodes, parents = _nodes_and_parents(tree)
        imported = {
            alias.asname: alias.name
            for node in nodes if isinstance(node, ast.ImportFrom)
            for alias in node.names if alias.asname
        }
        reads_port = any(_call_name(node, imported) in {"getsockname", "port_of"} for node in nodes)
        for node in nodes:
            if isinstance(node, ast.FunctionDef) and node.name in _PORT_HELPER_NAMES:
                errors.append(f"{rel}:{node.lineno}: `{node.name}` releases a loopback port; {_RESERVED_PORT_FIX}")
            if isinstance(node, ast.ImportFrom):
                errors.extend(
                    f"{rel}:{node.lineno}: `{alias.name}` releases a loopback port; {_RESERVED_PORT_FIX}"
                    for alias in node.names if alias.name in _PORT_HELPER_NAMES
                )
            if isinstance(node, ast.Call):
                func = node.func
                name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
                if name in _PORT_HELPER_NAMES:
                    errors.append(f"{rel}:{node.lineno}: `{name}()` releases a loopback port; {_RESERVED_PORT_FIX}")
                if (
                    reads_port
                    and _method_owner(node, "close", "__exit__") is not None
                    and _LoopbackScope(_enclosing_scope(node, parents), parents, imported).close_releases_port(node)
                ):
                    errors.append(
                        f"{rel}:{node.lineno}: `{ast.unparse(func)}()` releases a loopback port "
                        f"before it is reused; {_RESERVED_PORT_FIX}"
                    )
            if reads_port and isinstance(node, (ast.With, ast.AsyncWith)):
                scope = _LoopbackScope(_enclosing_scope(node, parents), parents, imported)
                if scope.exit_releases_port(node):
                    errors.append(
                        f"{rel}:{node.lineno}: bind-and-close picks a loopback port; {_RESERVED_PORT_FIX}"
                    )
    return errors


def _literal_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _literal_str(node.left), _literal_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _signin_call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            return func.attr
    return None


def _compile_pattern(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call) or _signin_call_name(node) != "compile" or not node.args:
        return None
    return _literal_str(node.args[0])


def _harness_signin_patterns(root: Path) -> tuple[dict[str, str], dict[str, str], list[str]]:
    urls: dict[str, str] = {}
    codes: dict[str, str] = {}
    errors: list[str] = []
    harness_dir = root / "lib" / "harnesses"
    if not harness_dir.is_dir():
        return urls, codes, ["lib/harnesses: missing; sign-in URL patterns live on each driver's signin_spec"]
    for path in sorted(harness_dir.glob("*.py")):
        if path.name.startswith("_") or path.name == "__init__.py":
            continue
        rel = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except (OSError, SyntaxError) as exc:
            errors.append(f"{rel}: cannot read sign-in patterns ({exc})")
            continue
        harness = path.stem
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _signin_call_name(node) != "SignInSpec":
                continue
            keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}
            url = _literal_str(keywords["url_pattern"]) if "url_pattern" in keywords else None
            if url is None:
                errors.append(
                    f"{rel}:{node.lineno}: SignInSpec.url_pattern must be a string literal so "
                    "deploy/factory-dashboard-http.py SIGNIN_URLS can be checked against it"
                )
                continue
            urls[harness] = url
            if "code_pattern" in keywords and not (
                isinstance(keywords["code_pattern"], ast.Constant) and keywords["code_pattern"].value is None
            ):
                code = _literal_str(keywords["code_pattern"])
                if code is None:
                    errors.append(
                        f"{rel}:{node.lineno}: SignInSpec.code_pattern must be a string literal so "
                        "deploy/factory-dashboard-http.py SIGNIN_CODE can be checked against it"
                    )
                else:
                    codes[harness] = code
    return urls, codes, errors


def _server_signin_patterns(root: Path) -> tuple[dict[str, str], str | None, list[str]]:
    rel = "deploy/factory-dashboard-http.py"
    path = root / rel
    if not path.is_file():
        return {}, None, [f"{rel}: missing; copy each harness signin_spec.url_pattern into SIGNIN_URLS"]
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
    except (OSError, SyntaxError) as exc:
        return {}, None, [f"{rel}: cannot read SIGNIN_URLS ({exc})"]
    urls: dict[str, str] = {}
    code: str | None = None
    found_urls = False
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        name = node.targets[0].id
        if name == "SIGNIN_URLS" and isinstance(node.value, ast.Dict):
            found_urls = True
            for key, value in zip(node.value.keys, node.value.values, strict=True):
                harness = _literal_str(key) if key is not None else None
                pattern = _compile_pattern(value)
                if harness is None or pattern is None:
                    return {}, None, [
                        f"{rel}:{node.lineno}: SIGNIN_URLS must map harness names to re.compile of the "
                        "matching lib/harnesses/<harness>.py url_pattern"
                    ]
                urls[harness] = pattern
        elif name == "SIGNIN_CODE":
            code = _compile_pattern(node.value)
            if code is None:
                return {}, None, [
                    f"{rel}:{node.lineno}: SIGNIN_CODE must be re.compile of "
                    "lib/harnesses/codex.py code_pattern"
                ]
    errors: list[str] = []
    if not found_urls:
        errors.append(
            f"{rel}: SIGNIN_URLS missing; copy each lib/harnesses/<harness>.py url_pattern into SIGNIN_URLS"
        )
    if code is None:
        errors.append(
            f"{rel}: SIGNIN_CODE missing; copy lib/harnesses/codex.py code_pattern into SIGNIN_CODE"
        )
    return urls, code, errors


def check_dashboard_signin_url_copy(root: Path = ROOT) -> list[str]:
    """The stdlib dashboard server cannot import harness drivers, so its copied patterns must match them."""
    harness_urls, harness_codes, errors = _harness_signin_patterns(root)
    server_urls, server_code, server_errors = _server_signin_patterns(root)
    errors.extend(server_errors)
    if errors:
        return errors
    rel = "deploy/factory-dashboard-http.py"
    for harness, pattern in sorted(harness_urls.items()):
        copied = server_urls.get(harness)
        if copied != pattern:
            errors.append(
                f"{rel}: SIGNIN_URLS[{harness!r}] drifted from lib/harnesses/{harness}.py url_pattern; "
                f"copy that url_pattern into SIGNIN_URLS"
            )
    for harness in sorted(set(server_urls) - set(harness_urls)):
        errors.append(
            f"{rel}: SIGNIN_URLS has {harness!r} with no signin_spec in lib/harnesses; "
            "delete it or add the driver spec"
        )
    if len(harness_codes) != 1:
        errors.append(
            "lib/harnesses: expected exactly one code_pattern (codex); "
            "deploy/factory-dashboard-http.py SIGNIN_CODE copies that pattern"
        )
    else:
        expected_code = next(iter(harness_codes.values()))
        if server_code != expected_code:
            errors.append(
                f"{rel}: SIGNIN_CODE drifted from lib/harnesses/codex.py code_pattern; "
                "copy that code_pattern into SIGNIN_CODE"
            )
    return errors


def check_private_import_ratchet(
    root: Path = ROOT, *, cache: _RepoCache | None = None, baseline: int = PRIVATE_IMPORT_BASELINE
) -> list[str]:
    repo_cache = cache if cache is not None else _RepoCache(root)
    count = 0
    for rel, path in [*repo_cache.files("lib"), *_bin_python_scripts(root)]:
        mod = _module_name(rel) if rel.endswith(".py") else rel.replace("/", ".")
        count += _count_private_lib_imports(repo_cache.imports(path, rel), rel, mod)
    if count > baseline:
        return [
            f"lib/ and bin/ import {count} private names across lib modules, above baseline {baseline}; "
            "import a public name instead"
        ]
    return []


def run_all(root: Path = ROOT, *, check_prose: bool = False) -> list[str]:
    cache = _RepoCache(root)
    errors: list[str] = []
    errors.extend(check_dashboard_facade_boundary(root, cache=cache))
    errors.extend(check_dispatch_isolation(root, cache=cache))
    errors.extend(check_no_secret_literals(root))
    errors.extend(check_test_isolation(root))
    errors.extend(check_git_maintenance_disabled(root))
    errors.extend(check_handoff_and_route_contract(root))
    errors.extend(check_trust_prompt_detector(root, cache=cache))
    errors.extend(check_dashboard_node_harness(root, cache=cache))
    errors.extend(check_moved_helper_imports(root, cache=cache))
    errors.extend(check_commonmark_fence_regexes(root, cache=cache))
    errors.extend(check_import_cycles(root, cache=cache))
    errors.extend(check_layer_boundaries(root, cache=cache))
    errors.extend(check_dependency_manifest(root, cache=cache))
    errors.extend(check_private_import_ratchet(root, cache=cache))
    errors.extend(check_held_loopback_ports(root, cache=cache))
    errors.extend(check_gate_line_visibility(root, cache=cache))
    errors.extend(check_knowledge_scope_sql(root, cache=cache))
    errors.extend(check_dashboard_signin_url_copy(root))
    if check_prose:
        errors.extend(check_prose_hygiene(root))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check executable repo invariants.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--check-prose", action="store_true", help="Also enforce root prose ceilings and bot parity.")
    args = parser.parse_args(argv)
    # Syntax trees hold no cycles, and collections over millions of live nodes free nothing.
    gc.disable()
    errors = run_all(args.root, check_prose=args.check_prose)
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1
    print("OK: all repo invariants passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
