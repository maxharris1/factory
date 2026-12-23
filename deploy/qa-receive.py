#!/usr/bin/python3 -I
"""One-use local channel between a private bootstrap and a checkout-free receiver.

Install from a reviewed release outside the checkout. The operator must
isolate the receiver filesystem, user, process namespace and network.
Share only the empty channel directory with the trusted bootstrap.
"""
from __future__ import annotations

import base64
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile

CHANNEL = Path("/run/factory-qa-channel")
KEY = Path("/run/credentials/factory-qa/recipient.pem")
PRIVATE = Path("/run/factory-qa-private")
LIMIT = 120000


def _private(path: Path) -> None:
    info = path.stat()
    if path.resolve() != path or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError


def _peer(sock: socket.socket) -> None:
    _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.geteuid():
        raise ValueError


def _read(sock: socket.socket) -> bytes:
    output = bytearray()
    while len(output) <= LIMIT:
        chunk = sock.recv(8192)
        if not chunk:
            return bytes(output)
        output.extend(chunk)
    raise ValueError


def serve(channel: Path, key: Path) -> None:
    """Receiver side. The service has no checkout, repository credentials or network."""
    _private(channel)
    _private(key)
    endpoint = channel / "once.sock"
    with socket.socket(socket.AF_UNIX) as server:
        server.settimeout(600)
        server.bind(str(endpoint))
        try:
            server.listen(1)
            client, _ = server.accept()
        finally:
            endpoint.unlink(missing_ok=True)
    with client:
        client.settimeout(10)
        _peer(client)
        envelope = base64.b64decode(_read(client), validate=True)
        # Keep OpenSSL output private until the command has verified the entire envelope.
        result = subprocess.run(
            ["/usr/bin/openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-inkey", str(key)],
            cwd="/", env={"PATH": "/usr/bin:/bin"}, input=envelope, capture_output=True,
            check=True, timeout=5,
        )
        if not result.stdout or len(result.stdout) > LIMIT - 4:
            raise ValueError
        client.sendall(struct.pack("!I", len(result.stdout)) + result.stdout)


def receive(channel: Path, private: Path, encoded: bytes) -> Path:
    """Bootstrap side. Return only the private file name to the agent."""
    _private(channel)
    _private(private)
    if not 0 < len(encoded) <= LIMIT:
        raise ValueError
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(10)
        client.connect(str(channel / "once.sock"))
        _peer(client)
        client.sendall(encoded)
        client.shutdown(socket.SHUT_WR)
        raw = _read(client)
    if len(raw) <= 4 or raw[:4] != struct.pack("!I", len(raw) - 4):
        raise ValueError
    with tempfile.NamedTemporaryFile(dir=private, delete=False) as output:
        try:
            output.write(raw[4:])
            output.flush()
        except Exception:
            Path(output.name).unlink(missing_ok=True)
            raise
    return Path(output.name)


def main(args: list[str]) -> int:
    os.umask(0o077)
    if os.geteuid() == 0:
        return 1
    try:
        if args == ["--serve"]:
            serve(CHANNEL, KEY)
        elif not args:
            print(receive(CHANNEL, PRIVATE, sys.stdin.buffer.read(LIMIT + 2).strip()))
        else:
            return 2
    except Exception:
        print("QA receiver unavailable or delivery rejected", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
