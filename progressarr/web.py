"""The small web server: one page, and the data behind it.

Everything is a GET, except one POST that empties Progressarr's own Finished list.
"""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
CSP = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:"


def _tail(path, lines):
    """The last lines of the log file, without reading the whole file."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 200_000))
            text = handle.read().decode("utf-8", "replace")
    except (OSError, TypeError):
        return ""
    return "\n".join(text.splitlines()[-lines:])


def serve(tracker, port, log_file=None, poll_seconds=15):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Progressarr"

        def _send(self, status, body, kind):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                with open(PAGE, "r", encoding="utf-8") as handle:
                    self._send(200, handle.read(), "text/html")
            elif url.path == "/api/status":
                data = tracker.snapshot()
                data["poll_seconds"] = poll_seconds
                self._send(200, json.dumps(data), "application/json")
            elif url.path == "/api/log":
                try:
                    lines = min(2000, max(1, int(parse_qs(url.query).get("lines", ["300"])[0])))
                except ValueError:
                    lines = 300
                self._send(200, _tail(log_file, lines), "text/plain")
            elif url.path == "/health":
                self._send(200, "ok", "text/plain")
            else:
                self._send(404, "not found", "text/plain")

        do_HEAD = do_GET

        def do_POST(self):
            # The one thing the page can change: Progressarr's own Finished list.
            try:
                length = min(4096, max(0, int(self.headers.get("Content-Length") or 0)))
            except ValueError:
                length = 0
            if length:
                self.rfile.read(length)
            if urlparse(self.path).path != "/api/clear-finished":
                self._send(404, "not found", "text/plain")
            elif self.headers.get("X-Progressarr") != "clear-finished":
                # Another website cannot add this header, so it cannot press the button for you.
                self._send(403, "this request must come from the Progressarr page", "text/plain")
            else:
                self._send(200, json.dumps({"cleared": tracker.clear_recent()}), "application/json")

        def log_message(self, *args):  # keep the log for imports, not page views
            pass

    return ThreadingHTTPServer(("", port), Handler)
