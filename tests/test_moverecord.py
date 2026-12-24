"""The kept record of moves between drives."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from progressarr.moves import MoveRecord  # noqa: E402

from test_core import Clock  # noqa: E402


class LogArr:
    name, kind, url = "Radarr", "radarr", "http://radarr"

    def __init__(self):
        self.lines = []  # oldest first
        self.movies = [{"path": "/tv8/Film (1999)", "title": "Film", "year": 1999, "sizeOnDisk": 5000}]

    def add(self, message, time="2026-01-01T10:00:00Z", logger="MoveMovieService"):
        self.lines.append({"id": len(self.lines) + 1, "time": time, "logger": logger, "message": message})

    def get(self, path, params=None):
        if path == "/api/v3/movie":
            return self.movies
        start = (params["page"] - 1) * params["pageSize"]
        return {"records": self.lines[::-1][start:start + params["pageSize"]]}


class MoveRecordTests(unittest.TestCase):
    def setUp(self):
        self.arr = LogArr()
        self.clock = Clock()
        self.clock.now = 1767261700  # a few minutes after the lines above
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def record(self):
        record = MoveRecord(self.folder, clock=self.clock)
        record.update([self.arr])
        return record

    def start(self, old="/tv5/Film (1999)", new="/tv8/Film (1999)"):
        self.arr.add("Moving Film from '%s' to '%s'" % (old, new))

    def done(self, new="/tv8/Film (1999)"):
        self.arr.add("Film moved successfully to " + new, time="2026-01-01T10:05:00Z")

    def test_keeps_a_finished_move_after_the_app_forgets_it(self):
        self.start()
        self.done()
        move = self.record().public()["moves"][0]
        self.assertEqual((move["title"], move["from"], move["to"], move["seconds"], move["size"], move["ok"]),
                         ("Film (1999)", "tv5", "tv8", 300, 5000, True))
        self.arr.lines = []
        self.assertEqual(len(self.record().public()["moves"]), 1)

    def test_move_seen_in_two_reads_is_recorded_once(self):
        self.start()
        record = self.record()
        self.assertEqual(record.public()["moves"], [])
        self.done()
        record = self.record()  # a restart in between
        record.update([self.arr])
        self.assertEqual(len(record.public()["moves"]), 1)

    def test_rename_on_the_same_drive_is_left_out(self):
        self.start(old="/tv8/Film (1998)")
        self.done()
        self.assertEqual(self.record().public()["moves"], [])

    def test_failed_move_is_marked(self):
        self.start()
        self.arr.add("Unable to move movie from '/tv5/Film (1999)' to '/tv8/Film (1999)'. Try moving files manually")
        self.assertFalse(self.record().public()["moves"][0]["ok"])

    def test_apostrophes_in_folder_names(self):
        self.start(old="/tv5/Ocean's (2001)", new="/tv8/Ocean's (2001)")
        self.done(new="/tv8/Ocean's (2001)")
        self.assertEqual(self.record().public()["moves"][0]["to_path"], "/tv8/Ocean's (2001)")

    def test_log_emptied_and_started_again(self):
        self.arr.add("noise", logger="Other")
        self.arr.add("noise", logger="Other")
        self.arr.add("noise", logger="Other")
        record = self.record()
        self.arr.lines = []
        self.start()
        self.done()
        record.update([self.arr])
        self.assertEqual(len(record.public()["moves"]), 1)


if __name__ == "__main__":
    unittest.main()
