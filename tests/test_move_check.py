import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = str(Path(__file__).resolve().parent.parent / "scripts" / "move_check.py")
ENV = {key: value for key, value in os.environ.items() if not key.startswith("ORCH_")}

BIG = '''import os


def helper(x):
    # keep
    return x + 1


class Box:
    kind = "box"

    def size(self):
        return 3


@staticmethod
def decorated():
    return os.sep


LIMIT = 10
'''

PART_A = '''import os


def helper(x):
    # keep
    return x + 1


@staticmethod
def decorated():
    return os.sep
'''

PART_B = '''from typing import Any

LIMIT = 10


class Box:
    kind = "box"

    def size(self):
        return 3
'''


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def repo(tmp_path: Path, files: dict[str, str]) -> Path:
    write(tmp_path, files)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
        cwd=tmp_path, check=True,
    )
    return tmp_path


def run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, SCRIPT, *args], cwd=root, capture_output=True, text=True, env=ENV)


def move(tmp_path: Path, a: str = PART_A, b: str = PART_B, *extra: str) -> subprocess.CompletedProcess[str]:
    root = repo(tmp_path, {"big.py": BIG})
    write(root, {"pkg/a.py": a, "pkg/b.py": b})
    return run(root, "--base", "HEAD", "--from", "big.py", "--to", "pkg", *extra)


def test_unchanged_move_passes(tmp_path):
    result = move(tmp_path)
    assert result.returncode == 0, result.stdout
    lines = result.stdout.splitlines()
    assert [line.split("  ")[:2] for line in lines[:-1]] == [
        ["moved-unchanged", "helper"],
        ["moved-unchanged", "Box"],
        ["moved-unchanged", "Box.size"],
        ["moved-unchanged", "decorated"],
        ["moved-unchanged", "LIMIT"],
    ]
    assert lines[-1] == "moved-unchanged 5, changed 0, missing 0, duplicated 0, allowed 0"


def test_edited_method_is_changed(tmp_path):
    result = move(tmp_path, PART_A, PART_B.replace("return 3", "return 4"))
    assert result.returncode == 1
    assert "changed  Box.size  pkg/b.py" in result.stdout
    assert "moved-unchanged  Box  pkg/b.py" in result.stdout


def test_dropped_def_is_missing(tmp_path):
    result = move(tmp_path, PART_A.split("@staticmethod")[0], PART_B)
    assert result.returncode == 1
    assert "missing  decorated  -" in result.stdout


def test_def_in_two_files_is_duplicated(tmp_path):
    result = move(tmp_path, PART_A, PART_B + "\n\ndef helper(x):\n    # keep\n    return x + 1\n")
    assert result.returncode == 1
    assert "duplicated  helper  pkg/a.py,pkg/b.py" in result.stdout


def test_allowed_key_passes(tmp_path):
    result = move(tmp_path, PART_A, PART_B.replace("return 3", "return 4"), "--allow", "Box.size")
    assert result.returncode == 0, result.stdout
    assert "changed  Box.size  pkg/b.py (allowed)" in result.stdout
    assert result.stdout.splitlines()[-1].endswith("allowed 1")


def test_markdown_move(tmp_path):
    root = repo(tmp_path, {"SPEC.md": "# Spec\n\nIntro line.\n\n## Part\n\nDetail line.\n"})
    write(root, {"guides/one.md": "# Spec\n\nIntro line.\n", "guides/two.md": "## Part\n\nDetail line.\n"})
    assert run(root, "--base", "HEAD", "--from", "SPEC.md", "--to", "guides").returncode == 0
    write(root, {"guides/two.md": "## Part\n"})
    result = run(root, "--base", "HEAD", "--from", "SPEC.md", "--to", "guides")
    assert result.returncode == 1
    assert "missing line 7: Detail line." in result.stdout
    assert result.stdout.splitlines()[-1] == "missing lines: 1"


def test_markdown_line_whose_link_target_changed_is_relinked(tmp_path):
    root = repo(tmp_path, {"SPEC.md": "# Spec\n\nSee [routing](#routing) and [plan](PLAN.md#a).\n\nPlain line.\n"})
    write(root, {"guides/one.md": "# Spec\n\nSee [routing](two.md#routing) and [plan](../PLAN.md#a).\n\nPlain line.\n"})
    result = run(root, "--base", "HEAD", "--from", "SPEC.md", "--to", "guides")
    assert result.returncode == 0, result.stdout
    assert "relinked line 3: See [routing](#routing) and [plan](PLAN.md#a)." in result.stdout
    assert result.stdout.splitlines()[-2:] == ["relinked lines: 1", "missing lines: 0"]


def test_markdown_line_whose_text_changed_beyond_its_links_is_missing(tmp_path):
    root = repo(tmp_path, {"SPEC.md": "# Spec\n\nSee [routing](#routing).\n"})
    write(root, {"guides/one.md": "# Spec\n\nSee [the routing guide](two.md#routing).\n"})
    result = run(root, "--base", "HEAD", "--from", "SPEC.md", "--to", "guides")
    assert result.returncode == 1
    assert "missing line 3: See [routing](#routing)." in result.stdout
    assert "relinked line 3" not in result.stdout
    assert result.stdout.splitlines()[-2:] == ["relinked lines: 0", "missing lines: 1"]


@pytest.mark.parametrize(("base", "dest"), [
    ("See [one](old(a).md).", "See [one](new.md)."),
    ('See [one](old.md "Same title").', 'See [one](new.md "Same title").'),
    ("See [one](<old name.md>) and ![logo](old.png).", "See [one](new.md) and ![logo](img/new.png)."),
    ("> - See [one](old.md).", "> - See [one](new.md)."),
    ("## Part [one](old.md) ##", "## Part [one](new.md) ##"),
    ("[![badge](old.svg)](old.md)", "[![badge](new.svg)](new.md)"),
    ("See [one]().", "See [one](new.md)."),
    ("See [one](new.md).", "See [one]()."),
    ("See [one]( ) and ![logo]().", "See [one]( new.md) and ![logo](new.png)."),
    ("See [one](<>).", "See [one](new.md)."),
])
def test_markdown_line_whose_only_change_is_a_link_destination_is_relinked(tmp_path, base, dest):
    root = repo(tmp_path, {"SPEC.md": f"# Spec\n\n{base}\n"})
    write(root, {"guides/one.md": f"# Spec\n\n{dest}\n"})
    result = run(root, "--base", "HEAD", "--from", "SPEC.md", "--to", "guides")
    assert result.returncode == 0, result.stdout
    assert result.stdout.splitlines()[-2:] == ["relinked lines: 1", "missing lines: 0"]


@pytest.mark.parametrize(("base", "dest"), [
    ('See [one](old.md "Old title").', 'See [one](old.md "New title").'),
    ("A ticket may carry a `[KEY-n](https://linear.app/<workspace>/issue/KEY-n)` link.",
     "A ticket may carry a `[KEY-n](https://example.org/wrong)` link."),
    ("See [one] (old.md).", "See [one] (new.md)."),
])
def test_markdown_line_with_literal_text_changed_is_missing(tmp_path, base, dest):
    root = repo(tmp_path, {"SPEC.md": f"# Spec\n\n{base}\n"})
    write(root, {"guides/one.md": f"# Spec\n\n{dest}\n"})
    result = run(root, "--base", "HEAD", "--from", "SPEC.md", "--to", "guides")
    assert result.returncode == 1, result.stdout
    assert result.stdout.splitlines()[-2:] == ["relinked lines: 0", "missing lines: 1"]


def test_markdown_link_lookalike_in_a_code_block_is_missing_when_changed(tmp_path):
    root = repo(tmp_path, {"SPEC.md": "# Spec\n\n```\n[one](old.md)\n```\n\n    [two](old.md)\n"})
    write(root, {"guides/one.md": "# Spec\n\n```\n[one](new.md)\n```\n\n    [two](new.md)\n"})
    result = run(root, "--base", "HEAD", "--from", "SPEC.md", "--to", "guides")
    assert result.returncode == 1, result.stdout
    assert result.stdout.splitlines()[-2:] == ["relinked lines: 0", "missing lines: 2"]


def test_unresolved_export_fails(tmp_path):
    root = repo(tmp_path, {
        "lib/__init__.py": "",
        "lib/mod.py": "a = 1\n",
        "use_from.py": "from lib.mod import a, gone\n",
        "use_attr.py": "from lib import mod\n\nmod.other\n",
    })
    result = run(root, "--exports", "lib.mod")
    assert result.returncode == 1
    assert "unresolved use_from.py:1 lib.mod.gone" in result.stdout
    assert "unresolved use_attr.py:3 lib.mod.other" in result.stdout
    assert "lib.mod.a" not in result.stdout
    write(root, {"lib/mod.py": "a = 1\ngone = 2\nother = 3\n"})
    fixed = run(root, "--exports", "lib.mod")
    assert fixed.returncode == 0, fixed.stdout
    assert fixed.stdout.splitlines()[-1] == "exports: 3 names, 0 unresolved"


def move_one(tmp_path: Path, base: str, dest: str) -> subprocess.CompletedProcess[str]:
    root = repo(tmp_path, {"base.py": base})
    write(root, {"pkg/part.py": dest})
    return run(root, "--base", "HEAD", "--from", "base.py", "--to", "pkg")


LITERAL_FUNCTION = 'def payload():\n    return """hello\n    \nworld"""\n'
LITERAL_METHOD = 'class Box:\n    def text(self):\n        return """a\n        b"""\n'


def test_edits_that_dedent_or_line_splitting_would_hide_are_changed(tmp_path):
    cases = [
        ("payload", LITERAL_FUNCTION, LITERAL_FUNCTION.replace("\n    \n", "\n\n")),
        ("Box.text", LITERAL_METHOD, LITERAL_METHOD.replace("        b", "    b")),
        ("LIMIT", "# first page\n\f\nLIMIT = 1\n", "# first page\n\f\nLIMIT = 2\n"),
    ]
    for n, (key, base, dest) in enumerate(cases):
        result = move_one(tmp_path / str(n), base, dest)
        assert result.returncode == 1, result.stdout
        assert f"changed  {key}  pkg/part.py" in result.stdout


def test_same_line_import_is_not_part_of_an_assignment(tmp_path):
    result = move_one(tmp_path, "import os; COUNT = 1\n", "COUNT = 1\n")
    assert result.returncode == 0, result.stdout
    assert "moved-unchanged  COUNT  pkg/part.py" in result.stdout


GUARDED = '''import sys
if sys.platform == "win32":
    TIMEOUT = 15
else:
    TIMEOUT = 30
try:
    import json
except ImportError:
    def loads(text):
        return text
'''


def test_assignments_under_module_level_blocks_are_keys(tmp_path):
    dropped = move_one(tmp_path / "dropped", GUARDED, "")
    assert dropped.returncode == 1, dropped.stdout
    assert "missing  TIMEOUT  -" in dropped.stdout
    assert "missing  loads  -" in dropped.stdout
    moved = move_one(tmp_path / "moved", GUARDED, "TIMEOUT = 15\nTIMEOUT = 30\n\n\ndef loads(text):\n    return text\n")
    assert moved.returncode == 0, moved.stdout
    assert "moved-unchanged  TIMEOUT  pkg/part.py" in moved.stdout


def exports(tmp_path: Path, files: dict[str, str]) -> subprocess.CompletedProcess[str]:
    base = {"lib/__init__.py": "from . import feeder\n", "lib/feeder.py": "existing = 1\n"}
    return run(repo(tmp_path, {**base, **files}), "--exports", "lib.feeder")


def test_fully_qualified_attribute_uses_are_scanned(tmp_path):
    result = exports(tmp_path, {
        "consumer.py": "import lib\nprint(lib.feeder.removed)\n",
        "aliased.py": "import lib.feeder as fd\n\nfd.gone\n",
        "nested.py": "def f():\n    import lib.feeder\n    return lib.feeder.absent\n",
    })
    assert result.returncode == 1, result.stdout
    assert "unresolved consumer.py:2 lib.feeder.removed" in result.stdout
    assert "unresolved aliased.py:3 lib.feeder.gone" in result.stdout
    assert "unresolved nested.py:3 lib.feeder.absent" in result.stdout


SHADOWED = '''from lib import feeder
print(feeder.existing)


def text_length(feeder):
    return feeder.upper()


class Holder:
    feeder = "text"
    shout = feeder.upper()

    def method(self):
        return feeder.existing


lengths = [feeder.upper() for feeder in ["a"]]
call = (lambda feeder: feeder.upper())("ok")


def rebinds():
    feeder = "text"
    return feeder.upper()


def closure():
    def inner():
        return feeder.existing
    return inner
'''


def test_names_that_shadow_the_module_are_not_its_exports(tmp_path):
    result = exports(tmp_path, {"consumer.py": SHADOWED})
    assert result.returncode == 0, result.stdout
    assert result.stdout.splitlines()[-1] == "exports: 1 names, 0 unresolved"
    leaked = exports(tmp_path / "leak", {"consumer.py": SHADOWED.replace("feeder.existing\n\n\nlengths", "feeder.lost\n\n\nlengths")})
    assert leaked.returncode == 1, leaked.stdout
    assert "unresolved consumer.py:14 lib.feeder.lost" in leaked.stdout


def test_package_submodules_resolve_through_from_import(tmp_path):
    root = repo(tmp_path, {
        "lib/__init__.py": "",
        "lib/feeder/__init__.py": "",
        "lib/feeder/core.py": "existing = 1\n",
        "consumer.py": "from lib.feeder import core\nprint(core.existing)\n",
    })
    result = run(root, "--exports", "lib.feeder")
    assert result.returncode == 0, result.stdout
    write(root, {"other.py": "from lib.feeder import nothing\nimport lib.feeder.absent\n"})
    missing = run(root, "--exports", "lib.feeder")
    assert missing.returncode == 1, missing.stdout
    assert "unresolved other.py:1 lib.feeder.nothing" in missing.stdout
    assert "unresolved other.py:2 lib.feeder.absent" in missing.stdout


def test_non_ascii_filenames_are_scanned(tmp_path):
    root = repo(tmp_path, {
        "lib/__init__.py": "",
        "lib/feeder.py": "",
        "café.py": "from lib.feeder import removed\n",
    })
    result = run(root, "--exports", "lib.feeder")
    assert result.returncode == 1, result.stdout
    assert "unresolved café.py:1 lib.feeder.removed" in result.stdout


def test_logical_line_breaks_are_part_of_a_definition(tmp_path):
    cases = [
        ("f", "def f():\n    return \\\n    1\n", "def f():\n    return\n    1\n"),
        ("g", "def g():\n    a = 1; b = 2\n", "def g():\n    a = 1\n    b = 2\n"),
    ]
    for n, (key, base, dest) in enumerate(cases):
        result = move_one(tmp_path / str(n), base, dest)
        assert result.returncode == 1, result.stdout
        assert f"changed  {key}  pkg/part.py" in result.stdout


def test_line_endings_alone_do_not_change_a_definition(tmp_path):
    base = 'def f():\n    return """a\n    b"""\n'
    result = move_one(tmp_path, base, base.replace("\n", "\r\n"))
    assert result.returncode == 0, result.stdout
    assert "moved-unchanged  f  pkg/part.py" in result.stdout


def test_a_later_binding_replaces_an_earlier_one(tmp_path):
    root = repo(tmp_path, {
        "lib/__init__.py": "",
        "lib/feeder.py": "existing = 1\n",
        "rebound_to_module.py": "import math as lib\nimport lib.feeder\nprint(lib.feeder.removed)\n",
        "rebound_away.py": "import lib.feeder as f\nimport math as f\nprint(f.sqrt(4))\n",
        "used_before_rebind.py": "import lib.feeder as f\nf.early\nimport math as f\nf.sqrt(4)\n",
        "closure_sees_final.py": "import lib.feeder as f\n\n\ndef g():\n    return f.sqrt(4)\n\n\nimport math as f\n",
        "closure_sees_module.py": "import math as f\n\n\ndef g():\n    return f.late\n\n\nimport lib.feeder as f\n",
        "either_branch.py": "import sys\nif sys.argv:\n    import lib.feeder as f\nelse:\n    import math as f\nf.branch\n",
        "loop_carried.py": "import math as f\nfor _ in range(2):\n    f.looped\n    import lib.feeder as f\n",
        "after_raise.py": "try:\n    import lib.feeder as f\n    import math as f\nexcept ImportError:\n    f.handled\n",
        "closure_after_exit.py": "import lib.feeder as f\n\n\ndef g():\n    return f.after_exit\n\n\nraise SystemExit(0)\n",
        "returned.py": "def h(x):\n    import lib.feeder as f\n    if x:\n        import math as f\n        return f.sqrt(4)\n    return f.existing\n",
    })
    result = run(root, "--exports", "lib.feeder")
    assert result.returncode == 1, result.stdout
    unresolved = {line for line in result.stdout.splitlines() if line.startswith("unresolved")}
    assert unresolved == {
        "unresolved rebound_to_module.py:3 lib.feeder.removed",
        "unresolved used_before_rebind.py:2 lib.feeder.early",
        "unresolved closure_sees_module.py:5 lib.feeder.late",
        "unresolved either_branch.py:6 lib.feeder.branch",
        "unresolved loop_carried.py:3 lib.feeder.looped",
        "unresolved after_raise.py:5 lib.feeder.handled",
        "unresolved closure_after_exit.py:5 lib.feeder.after_exit",
    }


def test_attribute_access_needs_the_submodule_imported(tmp_path):
    root = repo(tmp_path, {
        "lib/__init__.py": "",
        "lib/feeder/__init__.py": "",
        "lib/feeder/core.py": "existing = 1\n",
        "lib/feeder/extra.py": "existing = 1\n",
        "consumer.py": "import lib.feeder\nprint(lib.feeder.core)\n",
        "imported.py": "import lib.feeder.extra\nprint(lib.feeder.extra.existing)\n",
    })
    result = run(root, "--exports", "lib.feeder")
    assert result.returncode == 1, result.stdout
    unresolved = [line for line in result.stdout.splitlines() if line.startswith("unresolved")]
    assert unresolved == ["unresolved consumer.py:2 lib.feeder.core"]


def test_identical_markdown_with_any_line_ending_passes(tmp_path):
    for n, ending in enumerate([b"\r\n", b"\r", b"\n"]):
        body = ending.join([b"# title", b"body", b""])
        root = tmp_path / str(n)
        root.mkdir()
        (root / "base.md").write_bytes(body)
        repo(root, {})
        (root / "pkg").mkdir()
        (root / "pkg/part.md").write_bytes(body)
        result = run(root, "--base", "HEAD", "--from", "base.md", "--to", "pkg")
        assert result.returncode == 0, result.stdout
        assert result.stdout.splitlines()[-1] == "missing lines: 0"


def feeder_package(tmp_path: Path, files: dict[str, str]) -> subprocess.CompletedProcess[str]:
    base = {"lib/__init__.py": "", "lib/feeder/__init__.py": "existing = 1\n", "lib/feeder/core.py": "existing = 1\n"}
    return run(repo(tmp_path, {**base, **files}), "--exports", "lib.feeder")


def unresolved(result: subprocess.CompletedProcess[str]) -> set[str]:
    return {line for line in result.stdout.splitlines() if line.startswith("unresolved")}


def test_only_statements_that_assign_a_value_rebind_a_name(tmp_path):
    result = feeder_package(tmp_path, {
        "annotated.py": "import lib.feeder as f\nf: object\nprint(f.removed)\n",
        "class_annotated.py": "import lib.feeder as f\n\n\nclass C:\n    f: object\n    x = f.in_class\n",
        "stored.py": "import lib.feeder as f\nf.added = 1\nf.added_too: int = 2\nf.counter += 1\n",
        "local_annotation.py": "import lib.feeder as f\ndef g():\n    x: f.unevaluated = 1\n    return x\ng()\n",
        "lazy_annotations.py": "from __future__ import annotations\nimport lib.feeder as f\nx: f.lazy = 1\ndef g(a: f.lazy_arg) -> f.lazy_return:\n    return a\n",
    })
    assert result.returncode == 1, result.stdout
    assert unresolved(result) == {
        "unresolved annotated.py:3 lib.feeder.removed",
        "unresolved class_annotated.py:6 lib.feeder.in_class",
        "unresolved stored.py:4 lib.feeder.counter",
    }


def test_a_function_sees_the_bindings_of_the_moment_it_is_called(tmp_path):
    result = feeder_package(tmp_path, {
        "called_early.py": "import math as f\ndef use():\n    return f.sqrt(4)\nprint(use())\nimport lib.feeder as f\n",
        "called_late.py": "import math as f\ndef use():\n    return f.late\nimport lib.feeder as f\nprint(use())\n",
        "escapes.py": "import math as f\ndef use():\n    return f.escaped\nprint(use())\nhandlers = [use]\nimport lib.feeder as f\n",
        "called_inside.py": "import math as f\ndef use():\n    return f.inside\nprint(use())\ndef later():\n    return use()\nimport lib.feeder as f\n",
        "decorated.py": "import math as f\nhandlers = []\n@handlers.append\ndef use():\n    return f.decorated\nimport lib.feeder as f\n",
        "nested.py": "import math\nimport lib.feeder as f\ndef outer():\n    def inner():\n        return f.sqrt(4)\n    return inner\ng = outer()\nf = math\ng()\n",
    })
    assert result.returncode == 1, result.stdout
    assert unresolved(result) == {
        "unresolved called_late.py:3 lib.feeder.late",
        "unresolved escapes.py:3 lib.feeder.escaped",
        "unresolved called_inside.py:3 lib.feeder.inside",
        "unresolved decorated.py:5 lib.feeder.decorated",
        "unresolved nested.py:5 lib.feeder.sqrt",
    }


def test_a_submodule_attribute_needs_its_import_to_run_first(tmp_path):
    result = feeder_package(tmp_path, {
        "before.py": "import lib.feeder\nprint(lib.feeder.core)\nimport lib.feeder.core\n",
        "one_branch.py": "import sys\nimport lib.feeder\nif sys.argv:\n    import lib.feeder.core\nprint(lib.feeder.core)\n",
        "after.py": "import lib.feeder\nfrom lib.feeder import core\nprint(lib.feeder.core.existing)\n",
        "called_after.py": "import lib.feeder\ndef g():\n    return lib.feeder.core\nimport lib.feeder.core\ng()\n",
        "in_function.py": "import lib.feeder\ndef load():\n    import lib.feeder.core\nload()\nprint(lib.feeder.core.existing)\n",
        "in_class.py": "import lib.feeder\nclass C:\n    import lib.feeder.core\nprint(lib.feeder.core.existing)\n",
        "in_endless_loop.py": "import lib.feeder\nwhile True:\n    import lib.feeder.core\n    break\nprint(lib.feeder.core.existing)\n",
    })
    assert result.returncode == 1, result.stdout
    assert unresolved(result) == {
        "unresolved before.py:2 lib.feeder.core",
        "unresolved one_branch.py:5 lib.feeder.core",
    }


def test_a_body_that_may_run_at_any_later_moment_sees_every_later_binding(tmp_path):
    result = feeder_package(tmp_path, {
        "lambda_called_early.py": "import math as f\ng = lambda: f.sqrt(4)\nprint(g())\nimport lib.feeder as f\n",
        "generator.py": "import math as f\ndef gen():\n    yield f.sqrt(4)\nit = gen()\nimport lib.feeder as f\nnext(it)\n",
        "coroutine.py": "import asyncio\nimport math as f\nasync def co():\n    return f.sqrt(4)\nc = co()\nimport lib.feeder as f\nasyncio.run(c)\n",
        "escaped_mid_file.py": "import math\nimport lib.feeder as f\ndef use():\n    return f.gone\nh = [use]\nh[0]()\nf = math\n",
        "method_mid_file.py": "import math\nimport lib.feeder as f\nclass C:\n    def m(self):\n        return f.method\nC().m()\nf = math\n",
    })
    assert result.returncode == 1, result.stdout
    assert unresolved(result) == {
        "unresolved generator.py:3 lib.feeder.sqrt",
        "unresolved coroutine.py:4 lib.feeder.sqrt",
        "unresolved escaped_mid_file.py:4 lib.feeder.gone",
        "unresolved method_mid_file.py:5 lib.feeder.method",
    }


def test_a_submodule_imported_inside_a_function_counts_only_once_that_import_runs(tmp_path):
    result = feeder_package(tmp_path, {
        "used_before_call.py": "import lib.feeder\nprint(lib.feeder.core)\ndef load():\n    import lib.feeder.core\nload()\n",
        "used_before_import.py": "import lib.feeder\ndef g():\n    print(lib.feeder.core)\n    from lib.feeder import core\ng()\n",
        "used_after_import.py": "import lib.feeder\ndef g():\n    from lib.feeder import core\n    return lib.feeder.core.existing\ng()\n",
        "generator_not_run.py": "import lib.feeder\ndef load():\n    import lib.feeder.core\n    yield\nload()\nprint(lib.feeder.core)\n",
        "loaded_by_callee.py": "import lib.feeder\ndef load():\n    import lib.feeder.core\ndef main():\n    load()\n    return lib.feeder.core.existing\nmain()\n",
    })
    assert result.returncode == 1, result.stdout
    assert unresolved(result) == {
        "unresolved used_before_call.py:2 lib.feeder.core",
        "unresolved used_before_import.py:3 lib.feeder.core",
        "unresolved generator_not_run.py:6 lib.feeder.core",
    }
