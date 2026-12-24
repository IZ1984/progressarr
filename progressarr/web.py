"""The small web server: one page, and the data behind it.

Everything is a GET, except the POSTs that change Progressarr itself: emptying its own
Finished list, and saving its own settings. Nothing here can change Radarr or Sonarr.
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import due, leftovers
from .core import ArrError
from .settings import Settings, SettingsError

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


BODY_LIMIT = 16384
SETTINGS_POSTS = ("/api/settings", "/api/settings/test", "/api/settings/reset", "/api/settings/notify-test")


def serve(tracker, port, log_file=None, poll_seconds=15, settings=None, on_change=None, moves=None):
    """Start the page. `settings` is what the Settings page reads and saves; `on_change`
    is called after a save so the next poll can start at once."""
    if settings is None:
        settings = Settings(env={"POLL_SECONDS": poll_seconds})

    def changed():
        tracker.set_clients(settings.clients())
        if on_change:
            on_change()

    looking = threading.Lock()  # one look through the download folder at a time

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
                data["poll_seconds"] = settings.poll_seconds
                data["low_gb"] = settings.low_gb
                self._send(200, json.dumps(data), "application/json")
            elif url.path == "/api/moves":
                data = moves.public() if moves else {"ok": True, "moves": [], "checked": None, "errors": []}
                self._send(200, json.dumps(data), "application/json")
            elif url.path == "/api/leftovers":
                self._look(leftovers.scan, "leftovers")
            elif url.path == "/api/due":
                self._look(due.look, "what is due to be imported")
            elif url.path == "/api/settings":
                self._send(200, json.dumps(settings.public()), "application/json")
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

        def _look(self, how, what):
            if not looking.acquire(blocking=False):
                return self._send(200, json.dumps({"ok": False, "message": "Already looking. Try again in a moment."}), "application/json")
            try:
                answer = dict(how(list(tracker.clients)), ok=True)
            except ArrError as error:
                answer = {"ok": False, "message": str(error)}
            except Exception:
                tracker.log.exception("could not look for %s", what)
                answer = {"ok": False, "message": "Something went wrong, see the log."}
            finally:
                looking.release()
            self._send(200, json.dumps(answer), "application/json")

        do_HEAD = do_GET

        def do_POST(self):
            # What the page can change: Progressarr's own Finished list and its own settings.
            try:
                length = max(0, int(self.headers.get("Content-Length") or 0))
            except ValueError:
                length = 0
            if length > BODY_LIMIT:
                self.close_connection = True
                return self._send(413, "too much", "text/plain")
            body = self.rfile.read(length) if length else b""
            path = urlparse(self.path).path
            wanted = "clear-finished" if path == "/api/clear-finished" else "settings" if path in SETTINGS_POSTS else None
            if wanted is None:
                self._send(404, "not found", "text/plain")
            elif self.headers.get("X-Progressarr") != wanted:
                # Another website cannot add this header, so it cannot press the button for you.
                self._send(403, "this request must come from the Progressarr page", "text/plain")
            elif wanted == "clear-finished":
                self._send(200, json.dumps({"cleared": tracker.clear_recent()}), "application/json")
            else:
                self._settings(path, body)

        def _settings(self, path, body):
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except ValueError:
                return self._send(400, json.dumps({"ok": False, "errors": {"": "Could not read what was sent."}}), "application/json")
            if path in ("/api/settings/test", "/api/settings/notify-test"):
                if settings.locked:
                    return self._send(403, json.dumps({"ok": False, "message": "Settings are locked."}), "application/json")
                test = settings.test if path == "/api/settings/test" else settings.test_notify
                return self._send(200, json.dumps(test(payload)), "application/json")
            try:
                kept = True
                if path == "/api/settings/reset":
                    settings.reset()
                else:
                    kept = settings.update(payload)
            except SettingsError as error:
                answer = {"ok": False, "errors": error.errors}
                return self._send(403 if error.locked else 400, json.dumps(answer), "application/json")
            changed()
            self._send(200, json.dumps({"ok": True, "kept": kept, "settings": settings.public()}), "application/json")

        def log_message(self, *args):  # keep the log for imports, not page views
            pass

    return ThreadingHTTPServer(("", port), Handler)
