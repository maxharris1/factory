from __future__ import annotations

import os
import shlex
import subprocess
import time
import urllib.request
from pathlib import Path

from tests.loopback import bound_http_server, port_of, reserved_port


def test_only_one_adopter_serves_a_held_socket_whatever_its_tmpdir(tmp_path: Path) -> None:
    roots = []
    for name in ("first", "second"):
        root = tmp_path / name
        (root / "tmp").mkdir(parents=True)
        (root / "index.html").write_text(name)
        roots.append(root)
    with reserved_port(inheritable=True) as sock:
        procs = [
            subprocess.Popen(
                shlex.split(bound_http_server(sock, str(root))), pass_fds=(sock.fileno(),),
                env={**os.environ, "TMPDIR": str(root / "tmp")},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            for root in roots
        ]
        try:
            deadline = time.monotonic() + 10
            while sum(proc.poll() is None for proc in procs) > 1 and time.monotonic() < deadline:
                time.sleep(0.05)
            alive = [proc for proc in procs if proc.poll() is None]
            assert len(alive) == 1, [proc.returncode for proc in procs]
            markers = set()
            for _ in range(6):
                with urllib.request.urlopen(f"http://127.0.0.1:{port_of(sock)}/", timeout=5) as response:
                    markers.add(response.read().decode())
            assert markers == {roots[procs.index(alive[0])].name}
        finally:
            for proc in procs:
                proc.kill()
                proc.wait()
