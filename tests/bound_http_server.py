import http.server
import socket
import sys

sock = socket.socket(fileno=int(sys.argv[1]))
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
