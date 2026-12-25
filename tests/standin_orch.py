#!/usr/bin/env python3
"""Runs real `orch` commands for one Factory of the two-Factory test, each in its own
process: a JSON line {"argv", "out", "environ", "seconds"} on stdin, a JSON
line {"code"} back, 124 when the command ran out of its seconds and was killed.

This process imports the CLI once and forks per command, so a command starts with
none of an earlier one's memory, as under `orch poll --once`, without paying for the
imports again. Only the two API addresses are changed, to $STANDIN_URL.
"""

import functools
import http.client
import json
import os
import signal
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _point_at_standin() -> None:
    import lib.poll.github
    import lib.poll.linear
    import lib.poll.source
    import lib.poll_source

    url = os.environ["STANDIN_URL"]
    host = url.removeprefix("http://")
    lib.poll.github.GitHubHttp = functools.partial(  # type: ignore[misc,assignment]
        lib.poll.github.GitHubHttp,
        connect=lambda timeout: http.client.HTTPConnection(host, timeout=timeout),
    )
    for module in (lib.poll.linear, lib.poll.source, lib.poll_source):
        assert module.LINEAR_ENDPOINT == "https://api.linear.app/graphql"
        module.LINEAR_ENDPOINT = f"{url}/linear/graphql"


def _run(argv: list[str], out: str) -> int:
    from lib.cli import main

    log = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.dup2(log, 1)
    os.dup2(log, 2)
    try:
        return main(argv)
    except BaseException:
        traceback.print_exc()
        return 70
    finally:
        sys.stdout.flush()
        sys.stderr.flush()


def _wait(child: int, seconds: float) -> int:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        pid, status = os.waitpid(child, os.WNOHANG)
        if pid:
            return os.waitstatus_to_exitcode(status)
        time.sleep(0.01)
    os.kill(child, signal.SIGKILL)
    os.waitpid(child, 0)
    return 124


def serve() -> None:
    import lib.cli
    import lib.commands.poll  # noqa: F401

    del lib.cli
    _point_at_standin()
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        request = json.loads(line)
        child = os.fork()
        if child == 0:
            code = 70
            os.environ.update(request["environ"])
            try:
                code = _run(request["argv"], request["out"])
            finally:
                os._exit(code)
        print(json.dumps({"code": _wait(child, request["seconds"])}), flush=True)


if __name__ == "__main__":
    serve()
