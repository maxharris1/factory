"""Send only Factory's disposable browser control. No PR brief or upload capability."""
from __future__ import annotations

import hashlib
import json
import os
import pwd
import subprocess
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.qa_runners import grok_cli_plan as planner
from lib.qa_runners.grok_cli_accounts import measure_profile
from scripts import qa_cursor_subscription as pilot

MODEL = "grok-4.7"
DIGEST = "beab55874d800d0c12946f349f2508e83c64cf4773c03f377611dafcf30e6f6f"
REPO = "maxharris1/factory"
ORIGINS = {f"https://github.com/{REPO}", f"git@github.com:{REPO}"}
TASK = (
    "Check git rev-parse HEAD equals {head} before any test. Stop on mismatch. "
    "Run only the Hosted control in docs/qa-cursor-subscription.md with a fresh "
    "private directory outside the checkout. Keep control.tar private for retrieval. "
    "Report completion or the first blocker. Do not change files in the repository, "
    "install anything, push, open a PR, or post externally."
)


def _failure(stderr: bytes | None) -> str:
    # Classify only. Provider messages may contain private URLs, identity or prompt text.
    text = (stderr or b"")[:8192].lower()
    for code, terms in (
        ("git-access", (b"permission denied (publickey", b"could not read username", b"repository not found",
                        b"authentication failed for", b"ls-remote", b"terminal prompts disabled")),
        ("checkout", (b"not a git repository", b"working tree", b"untracked", b"upstream", b"branch", b"origin")),
        ("signin", (b"not logged in", b"unauthenticated", b"sign in", b"unauthorized")),
        ("quota", (b"usage limit", b"quota", b"rate limit", b"spend limit")),
        ("network", (b"could not resolve", b"connection refused", b"timed out", b"certificate")),
        ("model", (b"model not found", b"unsupported model", b"invalid model")),
        ("arguments", (b"unexpected argument", b"unrecognized option", b"usage: grok")),
    ):
        if any(term in text for term in terms):
            return code
    return "unknown"


def published(root: Path, checkout: dict, child: dict[str, str] | None = None) -> bool:
    branch, head = checkout["branch"], checkout["head"]
    if branch in {"dev", "master", "main"} or planner._worktree_issue(root, REPO):
        return False
    origin = planner._git(root, "remote", "get-url", "origin")
    if not origin or origin.removesuffix(".git") not in ORIGINS:
        return False
    ref = f"refs/heads/{branch}"
    if planner._git(root, "symbolic-ref", "-q", "HEAD") != ref or planner._git(root, "rev-parse", "HEAD") != head:
        return False
    # Operator access cannot establish the isolated CLI's ability to see this branch.
    git_env = dict(child) if child is not None else {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    git_env.update(GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https:ssh", PATH="/usr/bin:/bin")
    resolved = subprocess.run(
        ["git", "ls-remote", "--get-url", "origin"], cwd=root, env=git_env, check=True,
        timeout=10, stdin=subprocess.DEVNULL, capture_output=True,
    )
    if resolved.stdout != origin.encode() + b"\n":
        return False
    remote = subprocess.run(
        ["git", "ls-remote", "--exit-code", "--heads", "origin", ref], cwd=root,
        env=git_env, check=True, timeout=30,
        stdin=subprocess.DEVNULL, capture_output=True,
    )
    return remote.stdout == f"{head}\t{ref}\n".encode()


def profile_tag(profile: planner.ChildProfile) -> str | None:
    key = measure_profile(profile)
    if isinstance(key, planner.Refusal):
        return None
    return hashlib.sha256(repr(key).encode()).hexdigest()[:16]


def once(packet: dict, binary: Path, home: Path, grok_home: Path, root: Path, state: Path) -> str:
    selected = pilot.select(packet, int(time.time()))
    if selected.transport != "direct-cli" or selected.model != MODEL:
        return "preflight-refused"
    if state.exists():
        return "already-reserved"
    profile = planner.ChildProfile(home, grok_home)
    env = planner.child_env(profile, os.environ, checkout_cwd=root)
    if isinstance(env, planner.Refusal) or profile_tag(profile) != packet["account"]:
        return "profile-refused"
    if not binary.is_absolute() or not os.access(binary, os.X_OK):
        return "binary-refused"
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != DIGEST:
            return "binary-refused"
    try:
        ok = published(root, packet["checkout"], dict(env))
    except subprocess.CalledProcessError as exc:
        return "checkout-refused-" + _failure(exc.stderr)
    if not ok:
        return "checkout-refused"
    if pilot.select(packet, int(time.time())) != selected:
        return "preflight-expired"
    command = [str(binary), "cloud", "send", "--model", MODEL,
               "--message", TASK.format(head=packet["head"]), "--format", "json"]
    # A single reservation across both accounts, even if the process dies before a reply.
    try:
        state.mkdir(mode=0o700)
    except FileExistsError:
        return "already-reserved"
    try:
        # Persist the reservation across a host restart before any possible send.
        parent = os.open(state.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        (state / "plan.json").write_text(json.dumps(packet))
        with (state / "reply.json").open("xb") as out:
            result = subprocess.run(command, cwd=root, env=dict(env), stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=subprocess.PIPE, timeout=120)
        if result.returncode:
            (state / "failure.json").write_text(json.dumps({"category": _failure(result.stderr)}))
        (state / "exit.json").write_text(json.dumps({"local_exit": result.returncode}))
        if result.returncode == 0:
            return "reconcile-reply"
    except (OSError, subprocess.SubprocessError) as exc:
        code = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "local-error"
        try:
            (state / "failure.json").write_text(json.dumps({"category": code}))
        except OSError:
            pass
    return "reconcile-uncertain"


def check_checkout(home: Path, grok_home: Path, root: Path) -> str:
    """Compare Git visibility without reading or writing a reservation or invoking Grok."""
    child = planner.child_env(planner.ChildProfile(home, grok_home), os.environ, checkout_cwd=root)
    if isinstance(child, planner.Refusal):
        return "profile-refused"
    ref = planner._git(root, "symbolic-ref", "-q", "HEAD")
    head = planner._git(root, "rev-parse", "HEAD")
    if not ref or not ref.startswith("refs/heads/") or not head:
        return "checkout-refused"
    checkout = {"branch": ref.removeprefix("refs/heads/"), "head": head}
    categories = []
    for name, env in (("operator", None), ("isolated", dict(child))):
        try:
            result = "ok" if published(root, checkout, env) else "mismatch"
        except subprocess.CalledProcessError as exc:
            result = _failure(exc.stderr)
        except (OSError, subprocess.SubprocessError):
            result = "unavailable"
        categories.append(f"{name}={result}")
    return " ".join(categories)


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "check-checkout":
        outcome = check_checkout(Path(sys.argv[2]), Path(sys.argv[3]), Path.cwd())
        print(outcome)
        return 0 if outcome == "operator=ok isolated=ok" else 2
    if len(sys.argv) == 4 and sys.argv[1] == "profile-tag":
        tag = profile_tag(planner.ChildProfile(*map(Path, sys.argv[2:])))
        if tag:
            print(tag)
            return 0
        return 2
    if len(sys.argv) != 5 or sys.argv[1] != "send-once":
        print("usage: qa_cursor_once.py send-once BINARY PROFILE_HOME GROK_HOME < plan.json")
        return 2
    os.umask(0o077)
    state = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".factory-cursor-browser-once"
    try:
        packet = json.load(sys.stdin, object_pairs_hook=pilot._unique)
        outcome = once(packet, *map(Path, sys.argv[2:]), root=Path.cwd(), state=state)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        outcome = "check-failed"
    print(outcome)
    return 0 if outcome == "reconcile-reply" else 2


if __name__ == "__main__":
    raise SystemExit(main())
