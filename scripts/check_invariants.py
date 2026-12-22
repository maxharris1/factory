#!/usr/bin/env python3
"""Executable architectural, security, contract, and prose-hygiene invariants.

Replaces unstructured prose rules previously scattered across factory.md,
lib/dispatch/README.md, lib/dashboard_pages/README.md, docs/architecture/security.md,
bots/*-bot/SKILL.md, and skills/factory/orchestrator/SKILL.md.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
import tokenize
from collections import deque
from collections.abc import Iterator
from pathlib import Path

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


class _RepoCache:
    """Shared per-run source and AST cache across invariant checks."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._files: dict[tuple[str, ...], list[tuple[str, Path]]] = {}
        self._sources: dict[Path, str | None] = {}
        self._trees: dict[Path, ast.AST | None] = {}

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
_NODE_HARNESS_HINTS = ("nothing to click", "run_harness", "_run_page")


def check_dashboard_node_harness(root: Path = ROOT, *, cache: _RepoCache | None = None) -> list[str]:
    errors: list[str] = []
    py_files = cache.files("lib", "tests") if cache is not None else _python_files(root)
    for rel, path in py_files:
        if rel == NODE_HARNESS_OWNER:
            continue
        source = cache.source(path) if cache is not None else _python_source(path)
        if source is None or not any(hint in source for hint in _NODE_HARNESS_HINTS):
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


def _read_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
    return names


def _mentions_module(text: str, mod: str) -> bool:
    if mod in text:
        return True
    parent, _, name = mod.rpartition(".")
    if not parent or f"from {parent} import" not in text:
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

    parsed: dict[str, ast.AST] = {}
    exporters: set[str] = set()
    for rel, source in texts.items():
        if not any(owner in source for owner in HELPER_OWNERS):
            continue
        tree = _get_tree(rel, source)
        if tree is None:
            continue
        parsed[rel] = tree
        mod = _module_name(rel)
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and _from_module(rel, mod, node) in HELPER_OWNERS:
                exporters.add(mod)
                break

    returners: dict[tuple[str, str], str] = {}
    reached = set(exporters)
    while True:
        for rel, source in texts.items():
            if rel in parsed or not any(_mentions_module(source, mod) for mod in reached):
                continue
            tree = _get_tree(rel, source)
            if tree is not None:
                parsed[rel] = tree
        found = _module_returners(parsed, reached)
        if found.keys() <= returners.keys():
            break
        returners.update(found)
        reached.update(mod for mod, _ in found)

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

    errors: list[str] = []
    for rel, tree in parsed.items():
        if rel == _FACADE:
            continue
        mod = _module_name(rel)
        if mod in star_imports:
            continue
        owner_imports = [
            node
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and _from_module(rel, mod, node) in HELPER_OWNERS
        ]
        if not owner_imports:
            continue
        read = _read_names(tree)
        for node in owner_imports:
            source = _from_module(rel, mod, node)
            assert source is not None
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                if bound in read:
                    continue
                readers = [other for other in imported_from.get((mod, bound), ()) if other != rel]
                if readers:
                    continue
                errors.append(
                    f"{rel}:{node.lineno}: unused import `{bound}` from `{source}`; "
                    f"delete it and import `{alias.name}` from `{source}` where it is read"
                )
    return errors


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
        tree = repo_cache.tree(path, rel)
        if tree is None:
            continue
        for node in ast.walk(tree):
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


def _count_private_lib_imports(tree: ast.AST, rel: str, mod: str) -> int:
    count = 0
    for node in ast.walk(tree):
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
        tree = cache.tree(path, rel) if cache is not None else _parse_python(rel, path.read_text(encoding="utf-8"))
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
        tree = cache.tree(path, rel) if cache is not None else _parse_python(rel, path.read_text(encoding="utf-8"))
        if tree is None:
            continue
        parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent
        for node in ast.walk(tree):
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
_RESERVED_PORT_FIX = (
    "hold the socket with tests.loopback.reserved_port() until the listener owns the port"
)


def _is_socket_constructor(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
    if name == "closing" and node.args:
        return _is_socket_constructor(node.args[0])
    return name == "socket"


def _binds_ephemeral_port(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if not isinstance(child, ast.Call) or not isinstance(child.func, ast.Attribute):
            continue
        if child.func.attr != "bind" or not child.args:
            continue
        addr = child.args[0]
        if isinstance(addr, ast.Tuple) and addr.elts:
            port = addr.elts[-1]
            if isinstance(port, ast.Constant) and port.value == 0:
                return True
    return False


def _getsockname_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "getsockname"
    )


def _port_from_getsockname(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript) and _getsockname_call(node.value):
        return True
    return _getsockname_call(node)


def _carries_port(node: ast.AST, names: set[str], sock: str | None) -> bool:
    """True when the value holds the port of `sock` (None: any socket). Another call's result does not."""
    if isinstance(node, ast.Name):
        return node.id in names
    if _getsockname_call(node):
        return sock is None or _method_call_on(node, "getsockname") == sock
    if isinstance(node, ast.Subscript):
        host_only = isinstance(node.slice, ast.Constant) and node.slice.value == 0
        return not host_only and _carries_port(node.value, names, sock)
    if isinstance(node, ast.Call):
        converts = isinstance(node.func, ast.Name) and node.func.id in {"int", "str"}
        return converts and any(_carries_port(arg, names, sock) for arg in node.args)
    if isinstance(node, (ast.JoinedStr, ast.FormattedValue, ast.BinOp, ast.Tuple, ast.List, ast.Dict)):
        return any(_carries_port(child, names, sock) for child in ast.iter_child_nodes(node))
    return False


def _target_port_names(target: ast.AST) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        # getsockname() puts the host first, and a host is safe to reuse.
        return {child.id for elt in target.elts[1:] for child in ast.walk(elt) if isinstance(child, ast.Name)}
    return set()


def _assigned_port_names(node: ast.AST, sock: str | None = None) -> set[str]:
    assignments = [
        (child.targets if isinstance(child, ast.Assign) else [child.target], child.value)
        for child in ast.walk(node)
        if isinstance(child, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and child.value is not None
    ]
    names: set[str] = set()
    while True:
        found = {
            name
            for targets, value in assignments if _carries_port(value, names, sock)
            for target in targets
            for name in _target_port_names(target)
        }
        if found <= names:
            return names
        names |= found


def _returns_released_port(node: ast.With) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Return) and child.value is not None:
            if any(_port_from_getsockname(sub) or (
                isinstance(sub, ast.Name) and sub.id in _assigned_port_names(node)
            ) for sub in ast.walk(child.value)):
                return True
        if isinstance(child, ast.Yield) and child.value is not None:
            assigned = _assigned_port_names(node)
            if any(
                _port_from_getsockname(sub) or (isinstance(sub, ast.Name) and sub.id in assigned)
                for sub in ast.walk(child.value)
            ):
                closes_early = any(
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "close"
                    for call in ast.walk(node)
                )
                if closes_early:
                    return True
    return False


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _enclosing_scope(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST:
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            return current
    return current


def _name_used_after(scope: ast.AST, names: set[str], after_lineno: int) -> bool:
    if not names:
        return False
    for child in ast.walk(scope):
        if isinstance(child, ast.Name) and child.id in names and getattr(child, "lineno", 0) > after_lineno:
            return True
    return False


def _releases_bound_port(node: ast.With, parents: dict[ast.AST, ast.AST]) -> bool:
    if not _binds_ephemeral_port(node):
        return False
    assigned = _assigned_port_names(node)
    uses_getsockname = any(_getsockname_call(child) for child in ast.walk(node))
    if not uses_getsockname:
        return False
    if _returns_released_port(node):
        return True
    scope = _enclosing_scope(node, parents)
    return _name_used_after(scope, assigned, node.end_lineno or node.lineno)


def _method_call_on(node: ast.AST, method: str) -> str | None:
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == method
        and isinstance(node.func.value, ast.Name)
    ):
        return node.func.value.id
    return None


def _returned_before_close(close: ast.Call, ports: set[str], sock: str, parents: dict[ast.AST, ast.AST]) -> bool:
    child: ast.AST = close
    while child in parents:
        parent = parents[child]
        if isinstance(parent, ast.Try) and child in parent.finalbody:
            return any(
                isinstance(sub, ast.Return) and sub.value is not None and _carries_port(sub.value, ports, sock)
                for sub in ast.walk(parent)
            )
        child = parent
    return False


def _closes_before_reuse(node: ast.Call, parents: dict[ast.AST, ast.AST]) -> bool:
    name = _method_call_on(node, "close")
    if name is None:
        return False
    scope = _enclosing_scope(node, parents)
    binds_zero = any(
        _method_call_on(child, "bind") == name and _binds_ephemeral_port(child) for child in ast.walk(scope)
    )
    if not binds_zero:
        return False
    ports = _assigned_port_names(scope, name)
    return _name_used_after(scope, ports, node.lineno) or _returned_before_close(node, ports, name, parents)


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
        tree = repo_cache.tree(path, rel)
        if tree is None:
            continue
        parents = _parent_map(tree)
        for node in ast.walk(tree):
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
                if _closes_before_reuse(node, parents):
                    errors.append(
                        f"{rel}:{node.lineno}: `{_method_call_on(node, 'close')}.close()` releases a loopback port "
                        f"before it is reused; {_RESERVED_PORT_FIX}"
                    )
            if isinstance(node, ast.With):
                socket_with = any(
                    _is_socket_constructor(item.context_expr) for item in node.items
                )
                if socket_with and _releases_bound_port(node, parents):
                    errors.append(
                        f"{rel}:{node.lineno}: bind-and-close picks a loopback port; {_RESERVED_PORT_FIX}"
                    )
    return errors


def check_private_import_ratchet(
    root: Path = ROOT, *, cache: _RepoCache | None = None, baseline: int = PRIVATE_IMPORT_BASELINE
) -> list[str]:
    repo_cache = cache if cache is not None else _RepoCache(root)
    count = 0
    for rel, path in [*repo_cache.files("lib"), *_bin_python_scripts(root)]:
        tree = repo_cache.tree(path, rel)
        if tree is None:
            continue
        mod = _module_name(rel) if rel.endswith(".py") else rel.replace("/", ".")
        count += _count_private_lib_imports(tree, rel, mod)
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
    if check_prose:
        errors.extend(check_prose_hygiene(root))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check executable repo invariants.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--check-prose", action="store_true", help="Also enforce root prose ceilings and bot parity.")
    args = parser.parse_args(argv)
    errors = run_all(args.root, check_prose=args.check_prose)
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1
    print("OK: all repo invariants passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
