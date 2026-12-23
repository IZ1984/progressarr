"""Tests for drive space, the "what is it waiting for" line, the space fix and phone messages."""

import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from progressarr import notify  # noqa: E402
from progressarr.core import Tracker  # noqa: E402
from progressarr.settings import Settings, SettingsError  # noqa: E402

from test_core import GB, Clock, radarr_manual_import  # noqa: E402


def drives(arr, free=1.6 * GB):
    arr.things["/api/v3/rootfolder"] = [{"path": "/movies"}]
    arr.things["/api/v3/diskspace"] = [
        {"path": "/", "freeSpace": 600 * GB, "totalSpace": 800 * GB},
        {"path": "/movies", "freeSpace": int(free), "totalSpace": 17000 * GB},
        {"path": "/downloads", "freeSpace": 1400 * GB, "totalSpace": 1800 * GB},
    ]


def tracker_for(arr, **more):
    clock = Clock()
    return Tracker([arr], clock=clock, **more), clock


class DriveTests(unittest.TestCase):
    def test_one_bar_per_drive_and_only_the_useful_ones(self):
        arr = radarr_manual_import()
        drives(arr)
        tracker, _ = tracker_for(arr)
        tracker.poll()
        found = tracker.snapshot()["drives"]
        self.assertEqual([d["names"] for d in found], [["movies"], ["downloads"]])
        self.assertEqual(found[0]["free"], int(1.6 * GB))

    def test_two_apps_on_the_same_drive_share_a_bar(self):
        tracker, _ = tracker_for(radarr_manual_import())
        entry = {"free": 5 * GB, "total": 100 * GB}
        tracker._drives = {"Radarr": (0, [dict(entry, name="movies1", path="/movies1")]),
                           "Sonarr": (0, [dict(entry, name="tv1", path="/tv1")])}
        self.assertEqual([d["names"] for d in tracker.snapshot()["drives"]], [["movies1", "tv1"]])

    def test_an_app_without_these_answers_still_works(self):
        tracker, _ = tracker_for(radarr_manual_import())
        tracker.poll()
        data = tracker.snapshot()
        self.assertEqual((data["drives"], data["apps"][0]["ok"]), ([], True))


class StageTests(unittest.TestCase):
    def setUp(self):
        self.arr = radarr_manual_import()
        self.arr.things["/api/v3/movie/5"]["movieFile"] = {"path": "/movies/Film (2001)/old.mkv", "size": 40 * GB}
        self.arr.things["/api/v3/config/mediamanagement"] = {"recycleBin": "/downloads/bin/"}
        self.arr.folders["/movies/Film (2001)"] = ([], [("old.mkv", 40 * GB, 1.0)])
        self.tracker, _ = tracker_for(self.arr)

    def stage(self):
        self.tracker.poll()
        return self.tracker.snapshot()["active"][0]["stage"]

    def test_says_the_old_file_goes_to_the_bin_first(self):
        self.assertIn("Moving the old file (40.00 GB) to the recycle bin first", self.stage())

    def test_shows_how_far_the_old_file_has_got(self):
        self.arr.folders["/downloads/bin/Film (2001)"] = ([], [("old.mkv", 10 * GB, 1.0)])
        self.assertIn("10.00 GB of 40.00 GB (25%)", self.stage())

    def test_says_when_the_old_file_is_gone(self):
        self.stage()
        self.arr.folders["/movies/Film (2001)"] = ([], [])
        self.assertIn("out of the way", self.stage())

    def test_nothing_to_replace(self):
        del self.arr.things["/api/v3/movie/5"]["movieFile"]
        self.assertIn("Waiting for Radarr to start writing", self.stage())


class StuckTests(unittest.TestCase):
    def setUp(self):
        self.arr = radarr_manual_import()
        self.arr.commands = []
        drives(self.arr)
        self.record = {"id": 1, "downloadId": "zz", "movieId": 5, "title": "Film.2001", "size": 54 * GB,
                       "trackedDownloadState": "importBlocked",
                       "statusMessages": [{"messages": ["Not enough free space"]}]}
        self.sent = []
        self.tracker, _ = tracker_for(self.arr, notify=lambda title, message: self.sent.append((title, message)))

    def test_says_which_drive_and_how_much_to_clear(self):
        self.arr.queue = [self.record]
        self.tracker.poll()
        fix = self.tracker.snapshot()["waiting"][0]["fix"]
        self.assertEqual(fix, "Drive movies has 1.60 GB free and this needs 54.00 GB. Clear at least 52.50 GB on it.")

    def test_one_message_when_something_gets_stuck(self):
        self.tracker.poll()
        self.arr.queue = [self.record]
        self.tracker.poll()
        self.tracker.poll()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "Radarr: import is stuck")

    def test_no_message_for_what_was_stuck_before_it_started(self):
        self.arr.queue = [self.record]
        self.tracker.poll()
        self.assertEqual(self.sent, [])

    def test_a_message_when_an_import_finishes(self):
        arr = radarr_manual_import()
        sent = []
        tracker, _ = tracker_for(arr, notify=lambda title, message: sent.append(title))
        tracker.poll()
        arr.commands[0]["status"] = "completed"
        tracker.poll()
        self.assertEqual(sent, ["Radarr: import finished"])


class PhoneTests(unittest.TestCase):
    def test_the_message_is_posted_as_plain_text(self):
        got = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                got.append((self.path, self.headers["Title"], self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d/topic" % server.server_address[1]
        self.assertEqual(notify.send(url, "Title ·", "Film · done"), (True, "Sent. Check your phone."))
        self.assertEqual(got, [("/topic", "Title ?", "Film · done".encode("utf-8"))])
        self.assertTrue(Settings(env={}).test_notify({"notify_url": url})["ok"])

    def test_off_until_typed_and_kept_after_a_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = Settings(env={}, config_dir=folder)
            self.assertEqual((settings.notify_url, settings.low_gb), ("", 50))
            settings.update({"notify_url": "https://ntfy.sh/abc", "low_gb": "80"})
            settings.update({"poll_seconds": 20})  # an older page that does not send them
            again = Settings(env={}, config_dir=folder)
            self.assertEqual((again.notify_url, again.low_gb), ("https://ntfy.sh/abc", 80))
            again.update({"notify_url": ""})
            self.assertEqual(Settings(env={"NOTIFY_URL": "https://ntfy.sh/env"}, config_dir=folder).notify_url, "")

    def test_bad_values_are_refused(self):
        with self.assertRaises(SettingsError) as caught:
            Settings(env={}).update({"notify_url": "ntfy.sh/abc", "low_gb": "0"})
        self.assertEqual(set(caught.exception.errors), {"notify_url", "low_gb"})


if __name__ == "__main__":
    unittest.main()
