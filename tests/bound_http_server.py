import fcntl
import http.server
import socket
import sys
import tempfile
from pathlib import Path

sock = socket.socket(fileno=int(sys.argv[1]))
port = sock.getsockname()[1]
lock_file = open(Path(tempfile.gettempdir()) / f"factory-loopback-{port}.lock", "a+b")
try:
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit(1)
handler = http.server.SimpleHTTPRequestHandler
if len(sys.argv) > 2:
    directory = sys.argv[2]
    handler = lambda *args, **kwargs: http.server.SimpleHTTPRequestHandler(
        *args, directory=directory, **kwargs
    )
server = http.server.HTTPServer(sock.getsockname(), handler, bind_and_activate=False)
server.socket.close()
server.socket = sock
server.server_activate()
server.serve_forever()
