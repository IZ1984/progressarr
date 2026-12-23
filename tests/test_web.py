"""Tests for the Clear finished button, against the real web server on a spare port."""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from progressarr.core import Tracker  # noqa: E402
from progressarr.web import serve  # noqa: E402

RECORD = {"key": "radarr:7", "app": "Radarr", "kind": "radarr", "title": "Film (2001)", "release": "Film.2001",
          "ok": True, "total": 5, "started": 1.0, "ended": 9.0, "seconds": 8.0, "percent": 100.0, "note": ""}


class ClearFinishedTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.history = os.path.join(self.folder.name, "history.json")
        with open(self.history, "w", encoding="utf-8") as handle:
            json.dump([RECORD, dict(RECORD, key="sonarr:3", app="Sonarr")], handle)
        self.tracker = Tracker([], config_dir=self.folder.name)
        self.server = serve(self.tracker, 0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def post(self, path, headers=None):
        request = urllib.request.Request(self.base + path, data=b"", headers=headers or {}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as reply:
                return reply.status, reply.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as reply:
            return reply.read().decode()

    def test_the_version_is_in_the_status_and_shown_at_the_top_of_the_page(self):
        from progressarr import __version__
        self.assertEqual(json.loads(self.get("/api/status"))["version"], __version__)
        page = self.get("/")
        self.assertIn('"Progressarr version " + data.version', page)
        self.assertLess(page.index('id="apps"'), page.index('id="active"'))

    def saved(self):
        with open(self.history, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def test_the_button_empties_the_list_and_the_saved_copy(self):
        self.assertEqual(len(self.tracker.snapshot()["recent"]), 2)
        status, body = self.post("/api/clear-finished", {"X-Progressarr": "clear-finished"})
        self.assertEqual((status, json.loads(body)), (200, {"cleared": 2}))
        self.assertEqual(self.tracker.snapshot()["recent"], [])
        self.assertEqual(self.saved(), [])
        self.assertEqual(Tracker([], config_dir=self.folder.name).snapshot()["recent"], [])

    def test_a_request_without_the_page_header_is_refused(self):
        status, _ = self.post("/api/clear-finished")
        self.assertEqual(status, 403)
        self.assertEqual(len(self.tracker.snapshot()["recent"]), 2)
        self.assertEqual(len(self.saved()), 2)

    def test_nothing_else_accepts_a_post(self):
        for path in ("/", "/api/status", "/api/log", "/health"):
            self.assertEqual(self.post(path, {"X-Progressarr": "clear-finished"})[0], 404)
        self.assertEqual(len(self.tracker.snapshot()["recent"]), 2)

    def test_clearing_an_empty_list_is_harmless(self):
        self.tracker.clear_recent()
        self.assertEqual(self.tracker.clear_recent(), 0)


if __name__ == "__main__":
    unittest.main()
