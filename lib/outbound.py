"""Secrets are looked for in what a job sends to GitHub before it is sent.

`bin/guard` holds a `gh` and a `git` that a run finds first on its PATH:

* `gh` reads every argument, and every file or standard input an argument
  names, before the real `gh` starts;
* `git` hands every command to the real `git`; for `push` it adds the
  pre-push hook in `bin/guard/hooks`, so `--no-verify` and a repository's own
  `core.hooksPath` do not turn the check off. The hook reads what each commit
  the remote does not hold adds, its message, and a pushed tag's message, then
  runs the repository's own pre-push hook.

`bin/guard/install-hook` also writes the hook into a job's checkout, for a shell
that resets PATH (a login shell reads /etc/profile).

Text matching a `lib/secret_scan.py` pattern, or holding the value of a variable
of this environment whose name reads as a secret, is not sent: the command exits
1 and names the place and the pattern, never the text. Text the remote branch or
its default branch already holds may be pushed again, and a remote this clone has
never fetched is taken to hold what its other remotes hold. A push to a path on this
machine is not read. The check stops a slip; a program that calls the API itself
or runs the real binary by its path goes around it.

`mask` hides the same patterns in text the control process posts.

The guard runs under whatever `python3` a device has, so this file imports only
the standard library and `lib.secret_scan`.
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.secret_scan import PATTERNS

GUARD_DIR = "bin/guard"
GUARD_MARK = "FACTORY_GUARD"
PYTHON_ENV = "FACTORY_GUARD_PYTHON"
MAX_SPINS = 5
CHAIN_ENV = "FACTORY_GUARD_CHAIN"
HOOK_MARK = b"factory outbound guard"
MASK = "[redacted]"
MIN_VALUE = 16
MAX_EDGE = 5
MAX_PATH = 4096
MAX_FILE_BYTES = 64 << 20
PIECE_BYTES = 16 << 20
PIECE_OVERLAP = 1 << 16
_LOCAL_SUPABASE = b"sb_" b"secret_" b"N7UND0UgjKTVK-Uodkm0Hg_xSvEMPvz"
_NOT_INPUT = ("/dev/stdout", "/dev/stderr")
_WORDS = re.compile(rb"(?:sk|xai)(?:-(?:[a-z]{1,15}|[0-9]{1,4}|[a-z][0-9]{1,2}|[0-9][a-z]))+")
_ZERO = re.compile(r"0+")
_SECRET_NAME = re.compile(r"(?i)token|secret|passw|pwd|api_?key|_key$|credential|private|proof")
_NOT_SECRET_NAME = re.compile(
    r"(?i)^(?:next|expo|nuxt)_public_|(?:^|_)(?:public|anon|publishable)_key$|^goprivate$"
    r"|(?:endpoint|registry|_name|_arn|(?<!secret)_id)$"
)
_PLAIN_URL = re.compile(r"https?://[^@\s]*")
_GUARD_SETTING = re.compile(r"\s*'core\.hookspath(?:'=')?=?[^']*/bin/guard/hooks'$", re.IGNORECASE)
_LOCAL_URL = re.compile(r"(?i)file://|(?![a-z][a-z0-9+.-]*://)(?![^/]*:)")
# A key's header, what may stand between it and the key (line ends, quotes, comment
# marks, PEM header lines), the key, and its footer when there is one. JSON may
# write the key's `/` as `\/`.
_BETWEEN = r"(?:\\\\?[nr]|\\(?=[\r\n])|[\s\"'`+,>|#/*;-])"
_BODY = r"(?:\\/|[A-Za-z0-9+/=])"
_KEY = (
    r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
    rf"(?:{_BETWEEN}|[A-Za-z][A-Za-z-]{{2,20}}: [^\n\\]{{0,200}}(?:\\?\n|\\\\?[nr])){{0,80}}"
    rf"{_BODY}{{40}}"
    r"(?:(?:(?!-----BEGIN )[\s\S]){0,16000}?-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
    rf"|(?:{_BETWEEN}*{_BODY}{{16,}})*)"
)
_KEY_TEXT = re.compile(_KEY)
_KEY_BYTES = re.compile(_KEY.encode("ascii"))
_TEXT_PATTERNS = tuple(
    (name, _KEY_TEXT if name == "private-key" else re.compile(pattern.pattern.decode("ascii")))
    for name, pattern in PATTERNS
)
# A flag whose value is the next argument, so that value is no command and no file.
_VALUE_NEXT = re.compile(r"-[pw]*[Rdf]|--(?:repo|desc|filename)")
_API_FIELDS = ("-f", "--raw-field", "-F", "--field")
_TEXT_FLAGS = ("-b", "--body", "-t", "--title")
_TEXT_FIELDS = ("body=", "title=", "message=", "commit_title=", "commit_message=")


class Unreadable(Exception):
    """What would be sent cannot be read. One line, no content."""


def secret_values(environ: Mapping[str, str]) -> tuple[bytes, ...]:
    """The values of environ's secret-named variables that are long enough not to
    turn up by chance. A path (SSH_AUTH_SOCK, *_KEY_FILE) is not a secret."""
    return tuple(
        os.fsencode(value.strip())
        for name, value in environ.items()
        if _SECRET_NAME.search(name)
        and len(value.strip()) >= MIN_VALUE
        and not _NOT_SECRET_NAME.search(name)
        and not value.strip().startswith(("/", "~", "./"))
        and not value.strip().isdigit()
        and not _PLAIN_URL.fullmatch(value.strip())
    )


def _placeholder(name: str, text: bytes) -> bool:
    """A value made to be published (AWS's documentation keys, a Supabase anon key,
    the keys of a local Supabase, jwt.io's sample), or a name made of words, such as
    a model's or a branch's, that only starts as an `sk-` or `xai-` key does."""
    if name == "aws-access-key":
        return text.endswith(b"EXAMPLE")
    if name in ("api-key", "xai-api-key"):
        return not re.search(rb"[0-9]", text) or _WORDS.fullmatch(text) is not None
    if name == "supabase-token":
        return text == _LOCAL_SUPABASE
    if name != "jwt":
        return False
    part = text.split(b".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(part + b"=" * (-len(part) % 4)))
    except ValueError:
        return False
    return isinstance(claims, dict) and (
        claims.get("role") == "anon" or claims.get("iss") == "supabase-demo"
        or claims.get("sub") == "1234567890"
    )


def find(data: bytes, values: Iterable[bytes] = ()) -> Iterator[tuple[str, bytes]]:
    """(pattern name, matched text) of each secret in data. A private key's text
    is its whole block; a header with no key under it is not one."""
    for name, pattern in PATTERNS:
        for match in (_KEY_BYTES if name == "private-key" else pattern).finditer(data):
            if not _placeholder(name, match[0]):
                yield name, match[0]
    for value in values:
        if value in data:
            yield "environment-value", value


def mask(text: str) -> str:
    """text with every secret pattern replaced; a private key goes whole."""
    for name, pattern in _TEXT_PATTERNS:
        text = pattern.sub(
            lambda match, name=name: match[0]
            if _placeholder(name, match[0].encode("utf-8", "replace"))
            else MASK,
            text,
        )
    return text


def mask_fields(args: Sequence[str]) -> list[str]:
    """A `gh api` argv with the text fields it writes masked."""
    return [
        mask(arg) if index and args[index - 1] == "-f" and arg.startswith(_TEXT_FIELDS) else arg
        for index, arg in enumerate(args)
    ]


# --- gh -------------------------------------------------------------------------


def _paths(arg: str) -> Iterator[str]:
    """Each way gh may read a file name out of one argument: `f`, `@f`, `k=@f`,
    `--flag=f`, `-Ff`, `-dFf`, and `f#label`."""
    tails = [arg]
    if arg.startswith("-") and not arg.startswith("--"):
        tails.append(arg[2:])
        tails += [arg[index + 1 :] for index in range(2, min(len(arg), 9)) if arg[index] == "F"]
    start = max(0, len(arg) - MAX_PATH - 1)
    tails += [arg[index + 1 :] for index in range(start, len(arg)) if arg[index] == "="]
    for tail in tails:
        if len(tail) > MAX_PATH + 1:
            continue
        tail = tail[1:] if tail.startswith("@") else tail
        for path in (tail, tail.rpartition("#")[0]):
            if path:
                yield path


def _names_no_input(args: Sequence[str], index: int) -> bool:
    """Whether the argument is one gh sends or uses as written, never as a file:
    `gh api -f k=v`, `gh api -F k=v` without an `@`, and all of `gh pr diff`."""
    arg, before = args[index], args[index - 1] if index else ""
    if list(args[2:4] if args[0] in ("-R", "--repo") else args[:2]) == ["pr", "diff"]:
        return True
    if args[0] != "api" or (arg.startswith("-") and before in _API_FIELDS):
        return False
    if before in ("-f", "--raw-field") or arg.startswith(("--raw-field=", "-f")):
        return True
    return (before in _API_FIELDS or arg.startswith(("--field=", "-F"))) and "=@" not in arg


def _names_input(args: Sequence[str], index: int) -> bool:
    """Whether the argument names standard input as a file."""
    arg = args[index]
    if _names_no_input(args, index) or arg.startswith(("--body=", "--title=")):
        return False
    if arg in ("-", "@-"):
        return not index or args[index - 1] not in _TEXT_FLAGS
    return arg.endswith("=@-") or (arg.startswith("-") and arg.endswith(("=-", "F-")))


def _pieces(path: str) -> Iterator[bytes]:
    """A regular file in pieces that overlap, so no secret is cut in two."""
    kept = b""
    with open(path, "rb") as handle:
        while piece := handle.read(PIECE_BYTES):
            yield kept + piece
            kept = piece[-PIECE_OVERLAP:]


def _reads_input_unnamed(args: Sequence[str]) -> bool:
    """Whether gh reads standard input though no argument says so."""
    words = [
        arg for before, arg in zip(("", *args), args)
        if not arg.startswith("-") and not _VALUE_NEXT.fullmatch(before)
    ]
    if words[:2] in (["gist", "create"], ["gist", "new"]):
        return len(words) == 2
    if words[:2] == ["workflow", "run"]:
        return any(arg == "--json" or arg.startswith("--json=") for arg in args)
    if words[:2] == ["variable", "set"]:
        return not any(arg.startswith(("-b", "--body", "-f", "--env-file")) for arg in args)
    return False


def _read_all(stream) -> bytes:
    data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise Unreadable(f"more than {MAX_FILE_BYTES >> 20} MiB, too much to check")
    return data


def gh(args: Sequence[str], environ: Mapping[str, str]) -> int:
    real, environ = real_binary("gh", environ)
    if real is None:
        print("gh: not found", file=sys.stderr)
        return 127
    argv = list(args)
    # Only `-R` may stand first: gh takes the word after any other flag as its value.
    command = argv[2:3] if argv[:1] in (["-R"], ["--repo"]) else argv[:1]
    if command in (["auth"], ["secret"]):
        os.execve(real, [real, *argv], dict(environ))
    values = secret_values(environ)
    found: list[str] = []
    stdin: bytes | None = None
    copies: list[str] = []

    def check(where: str, data: bytes) -> None:
        for name in dict.fromkeys(name for name, _ in find(data, values)):
            found.append(f"{where}: {name}")

    try:
        for index, arg in enumerate(args):
            check(f"argument {index + 1}", os.fsencode(arg))
            named = _names_input(args, index)
            if stdin is None and (index == 0 and _reads_input_unnamed(args) or named):
                stdin = b"" if sys.stdin is None else _read_all(sys.stdin.buffer)
                check("standard input", stdin)
            for path in () if _names_no_input(args, index) else dict.fromkeys(_paths(arg)):
                try:
                    mode = os.stat(path).st_mode
                except (OSError, ValueError):
                    continue
                if stat.S_ISDIR(mode) or path in _NOT_INPUT or os.path.realpath(path) == os.devnull:
                    continue
                once = not stat.S_ISREG(mode) or path.startswith(("/dev/std", "/dev/fd/", "/proc/self/fd/"))
                try:
                    if not once:
                        for piece in _pieces(path):
                            check(path, piece)
                        continue
                    with open(path, "rb") as stream:
                        data = _read_all(stream)
                except OSError as exc:
                    raise Unreadable(f"{path}: {exc.strerror}") from None
                check(path, data)
                if not found:
                    # This gives its bytes once, so gh reads a copy.
                    handle, copy = tempfile.mkstemp(prefix="factory-gh-")
                    copies.append(copy)
                    with os.fdopen(handle, "wb") as out:
                        out.write(data)
                    argv[index] = argv[index].replace(path, copy)
        if found:
            return _refuse("gh", list(dict.fromkeys(found)))
        if stdin is None and not copies:
            sys.stdout.flush()
            os.execve(real, [real, *argv], dict(environ))
        return _exit_code(subprocess.run([real, *argv], input=stdin, env=dict(environ), check=False))
    except Unreadable as exc:
        print(f"gh: nothing was sent: {exc}", file=sys.stderr)
        return 1
    finally:
        for copy in copies:
            os.unlink(copy)


# --- git push -------------------------------------------------------------------


def pre_push(remote: str, url: str, updates: bytes, environ: Mapping[str, str]) -> int:
    if not _LOCAL_URL.match(url):
        try:
            found = pushed_secrets(remote, updates, secret_values(environ))
        except Unreadable as exc:
            print(f"git push: nothing was pushed: {exc}", file=sys.stderr)
            return 1
        if found:
            return _refuse("git push", found)
    if environ.get(CHAIN_ENV) == "1":
        return _own_hook(remote, url, updates, environ)
    return 0


def pushed_secrets(remote: str, updates: bytes, values: Sequence[bytes]) -> list[str]:
    found: list[str] = []
    for line in updates.decode("utf-8", "surrogateescape").splitlines():
        _, local, _, old = line.split()
        if _ZERO.fullmatch(local):
            continue
        published = [
            ref
            for ref in (old, *(f"refs/remotes/{remote}/{name}" for name in ("HEAD", "main", "master")))
            if not _ZERO.fullmatch(ref) and _git("cat-file", "-e", f"{ref}^{{commit}}").returncode == 0
        ]
        new, edge = _new_commits(remote, local, published[:1] if published[:1] == [old] else [])
        published += edge
        for where, data in _published_by(local, new):
            hits = [
                name for name, text in find(data, values) if not _already_out(text, published)
            ]
            found += [f"{where}: {name}" for name in dict.fromkeys(hits)]
    return list(dict.fromkeys(found))


def _new_commits(remote: str, local: str, old: Sequence[str]) -> tuple[list[str], list[str]]:
    """The commits remote does not hold, and those it holds that they stand on. A
    remote with no tracking refs is taken to hold what the other ones hold; one
    that is a path on this machine tells nothing."""
    if _git("cat-file", "-e", f"{local}^{{commit}}").returncode != 0:
        return [], []
    names = [name for name in _git("remote").stdout.decode("utf-8", "replace").split()
             if not _LOCAL_URL.match(_git("remote", "get-url", "--push", name).stdout.decode("utf-8", "replace"))]
    if remote in names and _git("for-each-ref", "--count=1", f"refs/remotes/{remote}/").stdout:
        names = [remote]
    held = [f"--remotes={name}" for name in names]
    if not held and not old:
        listed = _output("rev-list", local)
    else:
        listed = _output("rev-list", "--boundary", local, "--not", *held, *old)
    commits = listed.decode("ascii").split()
    return (
        [commit for commit in commits if not commit.startswith("-")],
        [commit[1:] for commit in commits if commit.startswith("-")][:MAX_EDGE],
    )


def _published_by(local: str, new: Sequence[str]) -> Iterator[tuple[str, bytes]]:
    """(place, text) of what pushing local makes public: each new commit's
    message and added lines, and an annotated tag's own text."""
    if _output("cat-file", "-t", local).strip() == b"tag":
        yield f"tag {local[:12]}", _output("cat-file", "tag", local)
    if _git("cat-file", "-e", f"{local}^{{commit}}").returncode != 0:
        yield f"object {local[:12]}", _output("cat-file", "-p", local)
        return
    for commit in new:
        yield f"commit {commit[:12]} message", _output("cat-file", "commit", commit)
        diff = _output(
            "-c", "log.showRoot=true", "-c", "log.showSignature=false",
            "show", "--format=", "-c", "--text", "--unified=0", "--find-renames", "--no-color",
            "--no-ext-diff", "--no-textconv", "--no-relative", "--submodule=short",
            "--src-prefix=a/", "--dst-prefix=b/", commit,
        )
        for path, added in added_text(diff):
            yield f"commit {commit[:12]} {path}", path.encode("utf-8", "replace") + b"\n" + added


def added_text(diff: bytes) -> Iterator[tuple[str, bytes]]:
    """(path, added lines) per file. In a merge's combined diff a line counts
    when no parent has it."""
    path = ""
    parents = 0
    lines: list[bytes] = []
    for line in diff.split(b"\n"):
        if line.startswith((b"diff --git ", b"diff --combined ", b"diff --cc ")):
            if lines:
                yield path, b"\n".join(lines)
            path, parents, lines = "", 0, []
        elif line.startswith(b"@@"):
            parents = len(line) - len(line.lstrip(b"@")) - 1
        elif not parents:
            if line.startswith(b"+++ "):
                path = line[4:].decode("utf-8", "replace").strip('"\t')[2:]
        elif line.startswith(b"+" * parents):
            lines.append(line[parents:])
    if lines:
        yield path, b"\n".join(lines)


def _already_out(text: bytes, published: Sequence[str]) -> bool:
    """Whether one published commit holds every line of text."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return any(
        all(
            _git("grep", "-q", "-a", "-F", "-f", "-", ref, input=line).returncode == 0
            for line in lines
        )
        for ref in published
    )


def _own_hook(remote: str, url: str, updates: bytes, environ: Mapping[str, str]) -> int:
    """Run the pre-push hook git would have run without the guard's hooksPath."""
    env = {name: value for name, value in environ.items() if name != CHAIN_ENV}
    # The settings of the push itself, without the one bin/guard/git added.
    settings = _GUARD_SETTING.sub("", env.pop("GIT_CONFIG_PARAMETERS", ""))
    if settings:
        env["GIT_CONFIG_PARAMETERS"] = settings
    asked = subprocess.run(
        ["git", "rev-parse", "--git-path", "hooks/pre-push"], env=env, capture_output=True, check=False
    )
    hook = Path(os.fsdecode(asked.stdout.rstrip(b"\n")))
    if asked.returncode != 0 or not hook.is_file() or not os.access(hook, os.X_OK):
        return 0
    if HOOK_MARK in hook.read_bytes():
        return 0
    return _exit_code(subprocess.run([str(hook.absolute()), remote, url], input=updates, env=env, check=False))


def _git(*args: str, input: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], input=input, capture_output=True, check=False)


def _output(*args: str) -> bytes:
    result = _git(*args)
    if result.returncode != 0:
        raise Unreadable(f"git {args[0]} could not read what the push holds")
    return result.stdout


# --- shared ---------------------------------------------------------------------


def real_binary(name: str, environ: Mapping[str, str]) -> tuple[str | None, dict[str, str]]:
    """The name on PATH to run, chosen as bin/guard/git chooses, and the environment
    to run it with, which names it when it is a script that may come back here."""
    mark = f"FACTORY_GUARD_{name.upper()}"
    spins, _, listed = environ.get(mark, ":").partition(":")
    tried = [path for path in listed.split(":") if path]
    front: list[str] = []
    behind: list[str] = []
    guards = False
    for folder in filter(None, environ.get("PATH", os.defpath).split(os.pathsep)):
        path = os.path.join(folder, name)
        if os.path.exists(os.path.join(folder, GUARD_MARK)):
            guards = True
        elif os.path.isfile(path) and os.access(path, os.X_OK):
            (behind if guards else front).append(path)
    options = behind + front
    real = next((path for path in options if path not in tried), None)
    if real is None:
        spins, tried = spins + "x", []
        if not options or len(spins) >= MAX_SPINS:
            return None, dict(environ)
        real = options[0]
    try:
        with open(real, "rb") as handle:
            script = handle.read(2) == b"#!"
    except OSError:
        script = False
    if not script:
        return real, dict(environ)
    return real, {**environ, mark: f"{spins}:{':'.join([*tried, real])}:"}


def guard_dir(factory_root: str | None) -> str | None:
    """The guard folder of a deployed checkout on this machine, when it is there."""
    if factory_root is None:
        return None
    folder = os.path.join(factory_root, GUARD_DIR)
    return folder if os.path.isfile(os.path.join(folder, GUARD_MARK)) else None


def install_hook(guard: str, checkout: Path, log: Callable[[str], None]) -> None:
    result = subprocess.run(
        [os.path.join(guard, "install-hook"), str(checkout)], capture_output=True, check=False
    )
    if result.returncode != 0:
        log("outbound guard: no pre-push hook in the checkout")


def _exit_code(result: subprocess.CompletedProcess) -> int:
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


def _refuse(command: str, found: Sequence[str]) -> int:
    print(f"{command}: nothing was sent. This text reads as a secret:", file=sys.stderr)
    for item in found:
        print(f"  {item}", file=sys.stderr)
    print(
        "Take the secret out and run the command again. For a pushed commit, rewrite the commit "
        "that adds it: a later commit that removes it still publishes it. If it is a made-up test "
        "value, build it from parts at run time.",
        file=sys.stderr,
    )
    return 1


def main(argv: Sequence[str]) -> int:
    if argv[:1] == ["gh"]:
        return gh(argv[1:], os.environ)
    if argv[:1] == ["pre-push"] and len(argv) == 3:
        return pre_push(argv[1], argv[2], sys.stdin.buffer.read(), os.environ)
    print("outbound.py: gh <args> | pre-push <remote> <url>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
