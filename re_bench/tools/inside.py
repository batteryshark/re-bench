"""Inside the agent CLI namespace: private loopback TCP->Unix forwarder, no network egress.

Usage: inside.py MAX_POST PORT COMMAND [ARG...]; an argument equal to "@task" becomes the prompt.
"""
import http.client
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
from threading import Thread


class Forward(socketserver.BaseRequestHandler):
    def handle(self):
        with self.request.makefile("rb") as req, socket.socket(socket.AF_UNIX) as upstream:
            line = req.readline(1024)
            headers = http.client.parse_headers(req)
            try:
                n = int(headers.get("Content-Length", "0"))
            except ValueError:
                n = 0
            max_post = int(sys.argv[1])
            if (line != b"POST /v1/chat/completions HTTP/1.1\r\n"
                    or not 0 < n <= max_post
                    or "Transfer-Encoding" in headers):
                self.request.sendall(b"HTTP/1.0 400 Bad Request\r\n\r\n")
                return
            body = req.read(n)
            upstream.connect("/model.sock")
            upstream.sendall(line + b"Content-Length: %d\r\n\r\n" % len(body) + body)
            while chunk := upstream.recv(65536):
                self.request.sendall(chunk)


class ReusableTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if socket.if_nameindex() != [(1, "lo")]:
    raise SystemExit("expected isolated loopback namespace")
port = int(sys.argv[2])
server = ReusableTCPServer(("127.0.0.1", port), Forward)
Thread(target=server.serve_forever, daemon=True).start()
task = Path("/task").read_text()
raise SystemExit(subprocess.call([task if arg == "@task" else arg for arg in sys.argv[3:]]))
