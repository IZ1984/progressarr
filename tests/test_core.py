"""Tests for the progress sums, using a pretend Radarr/Sonarr. Run: python -m unittest discover tests"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from progressarr.core import ArrClient, ArrError, Tracker, is_video, parse_time  # noqa: E402

GB = 1_000_000_000


class FakeArr:
    """Answers the same API paths as the real apps, from plain dictionaries."""

    def __init__(self, kind):
        self.kind, self.name, self.version = kind, kind.capitalize(), "1.0"
        self.server_time = 1000.0
        self.commands, self.queue, self.things, self.folders = [], [], {}, {}
        self.down = False

    def get(self, path, params=None):
        if self.down:
            raise ArrError("cannot reach %s" % self.name)
        if path == "/api/v3/command":
            return self.commands
        if path == "/api/v3/queue":
            return {"records": self.queue}
        if path == "/api/v3/system/status":
            return {"version": self.version}
        if path in self.things:
            return self.things[path]
        raise ArrError("no such thing: " + path)

    def list_dir(self, path):
        if path.rstrip("/") not in self.folders:
            raise ArrError("no such folder: " + path)
        folders, files = self.folders[path.rstrip("/")]
        return (
            [{"name": n, "path": path.rstrip("/") + "/" + n, "size": 0, "modified": None} for n in folders],
            [{"name": n, "path": path.rstrip("/") + "/" + n, "size": s, "modified": m} for n, s, m in files],
        )


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def radarr_manual_import():
    arr = FakeArr("radarr")
    arr.commands = [{
        "id": 7, "name": "ManualImport", "status": "started", "message": "Processing file 1 of 1",
        "started": "2026-01-01T00:00:00Z",
        "body": {"files": [{"path": "/downloads/Film.2001/film.mkv", "movieId": 5, "downloadId": "abc"}]},
    }]
    arr.things["/api/v3/movie/5"] = {"title": "Film", "year": 2001, "path": "/movies/Film (2001)"}
    arr.folders["/downloads/Film.2001"] = ([], [("film.mkv", 50 * GB, 1.0)])
    arr.folders["/movies/Film (2001)"] = ([], [])
    return arr


class HelperTests(unittest.TestCase):
    def test_parse_time(self):
        self.assertEqual(parse_time("1970-01-01T00:01:00Z"), 60)
        self.assertEqual(parse_time("1970-01-01T01:00:00.1234567+01:00"), 0)
        self.assertIsNone(parse_time("nonsense"))
        self.assertIsNone(parse_time(None))

    def test_is_video(self):
        self.assertTrue(is_video("Film.MKV"))
        self.assertTrue(is_video("film.mkv.partial~"))
        self.assertFalse(is_video("poster.jpg"))


class ListDirTests(unittest.TestCase):
    def listing(self, asked, answer):
        client = ArrClient("radarr", "http://radarr.invalid", "key")
        client.get = lambda path, params=None: answer
        return client.list_dir(asked)

    def test_keeps_what_is_inside_the_folder(self):
        folders, files = self.listing("/tv/Show /", {
            "directories": [{"name": "Season 5", "path": "/tv/Show /Season 5/"}],
            "files": [{"name": "a.mkv", "path": "/tv/Show /a.mkv", "size": 7, "lastModified": "1970-01-01T00:00:09Z"}],
        })
        self.assertEqual([f["name"] for f in folders], ["Season 5"])
        self.assertEqual((files[0]["size"], files[0]["modified"]), (7, 9))

    def test_a_missing_folder_is_empty_even_if_the_app_lists_another_one(self):
        folders, files = self.listing("/downloads/gone", {
            "directories": [{"name": "other", "path": "/downloads/other/"}],
            "files": [{"name": "big.mkv", "path": "/downloads/big.mkv", "size": 9}],
        })
        self.assertEqual((folders, files), ([], []))


class ManualImportTests(unittest.TestCase):
    def setUp(self):
        self.arr, self.clock = radarr_manual_import(), Clock()
        self.tracker = Tracker([self.arr], clock=self.clock)

    def arrive(self, size, seconds=15):
        self.clock.now += seconds
        self.arr.server_time = self.clock.now
        self.arr.folders["/movies/Film (2001)"] = ([], [("Film (2001).mkv", size, self.clock.now)])
        self.tracker.poll()
        return self.tracker.snapshot()

    def test_percent_speed_and_time_left(self):
        self.tracker.poll()
        first = self.tracker.snapshot()["active"][0]
        self.assertEqual((first["state"], first["percent"], first["title"]), ("starting", 0.0, "Film (2001)"))
        self.arrive(10 * GB)
        item = self.arrive(20 * GB)["active"][0]
        self.assertEqual((item["state"], item["percent"], item["total"]), ("moving", 40.0, 50 * GB))
        self.assertAlmostEqual(item["speed"], 20 * GB / 30.0)
        self.assertAlmostEqual(item["eta"], 45.0)

    def test_an_old_file_in_the_folder_is_not_mistaken_for_the_new_one(self):
        self.arr.folders["/movies/Film (2001)"] = ([], [("old copy.mkv", 30 * GB, 5.0)])
        self.tracker.poll()
        self.assertEqual(self.tracker.snapshot()["active"][0]["percent"], 0.0)

    def test_finished_command_goes_to_recent(self):
        self.tracker.poll()
        self.arrive(50 * GB)
        self.arr.commands[0]["status"] = "completed"
        self.tracker.poll()
        data = self.tracker.snapshot()
        self.assertEqual(data["active"], [])
        self.assertTrue(data["recent"][0]["ok"])
        self.assertEqual(data["recent"][0]["percent"], 100.0)

    def test_failed_command_is_reported_as_stopped(self):
        self.tracker.poll()
        self.arrive(5 * GB)
        self.arr.commands[0].update(status="failed", message="Disk full")
        self.tracker.poll()
        record = self.tracker.snapshot()["recent"][0]
        self.assertFalse(record["ok"])
        self.assertEqual(record["note"], "Disk full")

    def test_app_going_away_keeps_the_item_and_shows_the_error(self):
        self.tracker.poll()
        self.arr.down = True
        self.tracker.poll()
        data = self.tracker.snapshot()
        self.assertEqual(len(data["active"]), 1)
        self.assertFalse(data["apps"][0]["ok"])
        self.assertIn("cannot reach", data["apps"][0]["error"])

    def test_queued_file_waits(self):
        self.arr.commands[0].update(status="queued", message=None)
        self.tracker.poll()
        data = self.tracker.snapshot()
        self.assertEqual(data["active"], [])
        self.assertEqual(data["queued"][0]["title"], "Film (2001)")


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.arr, self.clock = FakeArr("sonarr"), Clock()
        self.arr.things["/api/v3/series/3"] = {"title": "Show", "path": "/tv/Show", "seasonFolder": True}
        for number in (1, 2):
            self.arr.things["/api/v3/episode/%d" % number] = {"seasonNumber": 5, "episodeNumber": number, "title": "Ep %d" % number}
        self.arr.folders["/tv/Show"] = (["Season 4", "Season 5"], [])
        self.arr.folders["/tv/Show/Season 4"] = ([], [("s04e01.mkv", 3 * GB, 990.0)])
        self.arr.folders["/tv/Show/Season 5"] = ([], [])
        self.tracker = Tracker([self.arr], clock=self.clock)

    def record(self, episode, state="importing", messages=None):
        return {
            "id": episode, "downloadId": "pack", "title": "Show.S05.Pack", "seriesId": 3, "episodeId": episode,
            "seasonNumber": 5, "size": 8 * GB, "outputPath": "/downloads/Show.S05.Pack/",
            "trackedDownloadState": state, "statusMessages": [{"messages": messages or []}],
        }

    def step(self, source, season5):
        self.clock.now += 15
        self.arr.server_time = self.clock.now
        self.arr.folders["/downloads/Show.S05.Pack"] = ([], [(n, s, 1.0) for n, s in source])
        self.arr.folders["/tv/Show/Season 5"] = ([], [(n, s, self.clock.now) for n, s in season5])
        self.tracker.poll()
        return self.tracker.snapshot()

    def test_season_pack_adds_up_across_files(self):
        self.arr.queue = [self.record(1), self.record(2)]
        both = [("e01.mkv", 4 * GB), ("e02.mkv", 4 * GB)]
        item = self.step(both, [("Show - S05E01.mkv", 2 * GB)])["active"][0]
        self.assertEqual((item["percent"], item["title"]), (25.0, "Show · S05E01 + 1 more"))
        # The first file is complete and has left the download folder; the second has begun.
        item = self.step(both[1:], [("Show - S05E01.mkv", 4 * GB), ("Show - S05E02.mkv", 1 * GB)])["active"][0]
        self.assertEqual(item["percent"], 62.5)
        self.arr.queue = []
        self.assertTrue(self.step([], [])["recent"][0]["ok"])

    def test_a_failed_import_says_why_and_where(self):
        record = self.record(1, "importBlocked", ["Failed to import episode"])
        record.update(outputPath="/downloads/Show.S05E01/", series={"path": "/tv1/Show"})
        self.arr.queue = [record]
        self.arr.things["/api/v3/rootfolder"] = [{"path": "/tv1"}]
        self.arr.things["/api/v3/diskspace"] = [{"path": "/tv1", "freeSpace": GB, "totalSpace": 9 * GB}]
        self.arr.things["/api/v3/log"] = {"records": [
            {"message": "Couldn't import episode /downloads/Show.S05E01.Other/a.mkv: Permission denied"},
            {"message": "Couldn't import episode /downloads/Show.S05E01/a.mkv: Read-only file system : '/tv1/Show/a.mkv'"},
        ]}
        waiting = self.step([], [])["waiting"][0]
        self.assertEqual((waiting["to"], waiting["drive"]), ("/tv1/Show", "tv1"))
        self.assertEqual(len(waiting["reasons"]), 1)
        self.assertIn("Drive tv1 is read-only", waiting["reasons"][0])

    def test_waiting_items_show_the_reason_then_become_a_wheel(self):
        self.arr.queue = [self.record(1, "importPending", ["Not enough free space"])]
        data = self.step([("e01.mkv", 4 * GB)], [])
        self.assertEqual(data["active"], [])
        self.assertEqual(data["waiting"][0]["reasons"], ["Not enough free space"])
        self.arr.queue = [self.record(1)]
        data = self.step([("e01.mkv", 4 * GB)], [("Show - S05E01.mkv", 1 * GB)])
        self.assertEqual(data["waiting"], [])
        self.assertEqual(data["active"][0]["percent"], 25.0)

    def test_import_that_falls_back_to_waiting_is_reported_as_stopped(self):
        self.arr.queue = [self.record(1)]
        self.step([("e01.mkv", 4 * GB)], [("Show - S05E01.mkv", 1 * GB)])
        self.arr.queue = [self.record(1, "importBlocked", ["Not enough free space"])]
        data = self.step([("e01.mkv", 4 * GB)], [])
        self.assertFalse(data["recent"][0]["ok"])
        self.assertEqual(data["recent"][0]["note"], "Not enough free space")
        self.assertEqual(len(data["waiting"]), 1)


if __name__ == "__main__":
    unittest.main()
