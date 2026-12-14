"""Reusable starting points that extend the project skeleton for one kind of application.

Profile steps go after the skeleton's own, so a profile never drops its factory.md check.
"""

from __future__ import annotations

from dataclasses import dataclass

from lib.factory_md import QA_PROFILES
from lib.project_manifest import ProjectManifest
from lib.project_scaffold import CHECK, SETUP, ScaffoldError, SkeletonFile, render_skeleton
from lib.qa_capabilities import APP_SERVICES, BROWSER, DATASTORE, FIXTURES

PROFILE_NOTES = "docs/profile.md"
CHECK_PREREQUISITE = f"python3 with PyYAML is on PATH; `{CHECK}` reads the factory.md front matter with it."


@dataclass(frozen=True)
class Profile:
    name: str
    summary: str
    qa_profiles: tuple[str, ...]
    capabilities: frozenset[str]
    setup: tuple[str, ...]
    verification: tuple[str, ...]
    fixtures: tuple[str, ...]
    unresolved: tuple[str, ...] = ()
    files: tuple[SkeletonFile, ...] = ()
    setup_steps: str = ""
    check_steps: str = ""


_NEEDS_PYYAML = f"""\
python3 -c "import yaml" 2>/dev/null || {{ echo "setup: {CHECK} needs python3 with PyYAML" >&2; exit 1; }}
"""

_STDLIB_ONLY = """\
echo "setup: the example app uses only the python3 standard library"
"""

_WEB_SERVER = '''\
import html
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ITEMS = Path(__file__).resolve().parent.parent / "fixtures" / "items.json"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/":
            self.send_error(404)
            return
        items = json.loads(ITEMS.read_text(encoding="utf-8"))
        rows = "".join(f"<li>{html.escape(item['name'])}</li>" for item in items)
        body = f"<!doctype html>\\n<title>Items</title>\\n<ul>{rows}</ul>\\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def make_server(port=8000):
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    make_server().serve_forever()
'''

_WEB_ITEMS = """\
[
  {"name": "First item"},
  {"name": "Second item"}
]
"""

_WEB_SMOKE = '''\
import html
import json
import sys
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.server import make_server  # noqa: E402

items = json.loads((ROOT / "fixtures" / "items.json").read_text(encoding="utf-8"))
server = make_server(port=0)
threading.Thread(target=server.serve_forever, daemon=True).start()
try:
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    with urllib.request.urlopen(url, timeout=10) as response:
        page = response.read().decode()
finally:
    server.shutdown()
missing = [item["name"] for item in items if f"<li>{html.escape(item['name'])}</li>" not in page]
if not items or missing:
    sys.exit(f"smoke: GET / is missing seeded items {missing or 'because fixtures/items.json is empty'}")
print(f"smoke: GET / listed {len(items)} seeded items")
'''

_CLI = '''\
import argparse


def main(argv=None):
    parser = argparse.ArgumentParser(prog="app")
    commands = parser.add_subparsers(dest="command", required=True)
    greet = commands.add_parser("greet", help="greet someone by name")
    greet.add_argument("name")
    args = parser.parse_args(argv)
    print(f"Hello, {args.name}!")
    return 0
'''

_CLI_MAIN = """\
import sys

from app.cli import main

sys.exit(main())
"""

_CLI_TEST = '''\
import subprocess
import sys
import unittest


class GreetTest(unittest.TestCase):
    def test_greet_prints_a_greeting(self):
        result = subprocess.run(
            [sys.executable, "-m", "app", "greet", "Ada"], capture_output=True, text=True, check=True
        )
        self.assertEqual(result.stdout, "Hello, Ada!\\n")


if __name__ == "__main__":
    unittest.main()
'''

_CLI_CHECK = """\
python3 -m unittest discover -s tests
greeting=$(python3 -m app greet Ada)
[ "$greeting" = "Hello, Ada!" ] || { echo "smoke: python3 -m app greet Ada printed $greeting" >&2; exit 1; }
echo "smoke: python3 -m app greet Ada printed $greeting"
"""

PROFILES: dict[str, Profile] = {
    profile.name: profile
    for profile in (
        Profile(
            name="web",
            summary="A full-stack web application: an HTTP server, seeded data and a page a user opens.",
            qa_profiles=("full-stack", "supabase"),
            capabilities=frozenset({APP_SERVICES, DATASTORE, FIXTURES, BROWSER}),
            setup=("python3 is on PATH; the example server uses only the standard library.",),
            verification=(
                "`python3 scripts/smoke.py` starts `app/server.py` on a free local port and checks "
                "that `GET /` lists every seeded item.",
            ),
            fixtures=("`fixtures/items.json` seeds the items the page lists.",),
            files=(
                SkeletonFile("app/__init__.py", ""),
                SkeletonFile("app/server.py", _WEB_SERVER),
                SkeletonFile("fixtures/items.json", _WEB_ITEMS),
                SkeletonFile("scripts/smoke.py", _WEB_SMOKE),
            ),
            setup_steps=_STDLIB_ONLY,
            check_steps="python3 scripts/smoke.py\n",
        ),
        Profile(
            name="content",
            summary="A content site: pages built from source files and read in a browser.",
            qa_profiles=("none", "full-stack"),
            capabilities=frozenset({BROWSER}),
            setup=("Install the site generator the project chooses.",),
            verification=(
                "Build every page without errors.",
                "Open the built pages in a browser and check links and console output.",
            ),
            fixtures=("Sample pages that every build renders.",),
        ),
        Profile(
            name="service",
            summary="A backend service: an API with its own datastore and no user-facing page.",
            qa_profiles=("full-stack", "supabase"),
            capabilities=frozenset({APP_SERVICES, DATASTORE, FIXTURES}),
            setup=("Install the service runtime and start an isolated datastore.",),
            verification=(
                "Run the service's unit tests.",
                "Start the service and probe its health endpoint and one API call.",
            ),
            fixtures=("Seed records loaded into the isolated datastore before checks run.",),
        ),
        Profile(
            name="python",
            summary="A Python command-line tool or library checked without a browser.",
            qa_profiles=("none",),
            capabilities=frozenset(),
            setup=("python3 is on PATH; the example CLI uses only the standard library.",),
            verification=(
                "`python3 -m unittest discover -s tests` runs the unit tests.",
                "`python3 -m app greet Ada` prints `Hello, Ada!`.",
            ),
            fixtures=("None: tests build their own inputs.",),
            files=(
                SkeletonFile("app/__init__.py", ""),
                SkeletonFile("app/cli.py", _CLI),
                SkeletonFile("app/__main__.py", _CLI_MAIN),
                SkeletonFile("tests/test_cli.py", _CLI_TEST),
            ),
            setup_steps=_STDLIB_ONLY,
            check_steps=_CLI_CHECK,
        ),
        Profile(
            name="custom",
            summary="A project that fits no other profile; the owner makes every choice.",
            qa_profiles=QA_PROFILES,
            capabilities=frozenset(),
            setup=(),
            verification=(),
            fixtures=(),
            unresolved=(
                "setup: how to install the toolchain and dependencies.",
                "verification: which command proves a change works.",
                "fixtures: which seed data checks need, or that they need none.",
            ),
        ),
    )
}


def render_profile(manifest: ProjectManifest, name: str, repo: str | None = None) -> tuple[SkeletonFile, ...]:
    profile = PROFILES.get(name)
    if profile is None:
        raise ScaffoldError(f"unknown project profile {name!r}; expected one of {', '.join(PROFILES)}")
    qa_profile = manifest.verification.profile
    if qa_profile not in profile.qa_profiles:
        raise ScaffoldError(
            f"{name} profile needs verification.profile {' or '.join(profile.qa_profiles)}, not {qa_profile}"
        )
    extra = {SETUP: _NEEDS_PYYAML + profile.setup_steps, CHECK: profile.check_steps}
    skeleton = tuple(
        SkeletonFile(item.path, item.text + extra[item.path], item.executable) if item.path in extra else item
        for item in render_skeleton(manifest, repo)
    )
    notes = SkeletonFile(PROFILE_NOTES, _notes(profile, manifest.name or str(manifest.project_id), qa_profile))
    return (*skeleton, notes, *profile.files)


def _notes(profile: Profile, project: str, qa_profile: str) -> str:
    capabilities = ", ".join(sorted(profile.capabilities)) or "none"
    lines = [
        f"# {project} project profile: {profile.name}",
        "",
        profile.summary,
        "",
        f"- QA profile: `{qa_profile}`",
        f"- QA capabilities: {capabilities}",
    ]
    for title, items in (
        ("Setup", (CHECK_PREREQUISITE, *profile.setup)),
        ("Verification", profile.verification),
        ("Fixtures", profile.fixtures),
        ("Unresolved choices", profile.unresolved),
    ):
        if items:
            lines += ["", f"## {title}", *(f"- {item}" for item in items)]
    return "\n".join(lines) + "\n"
