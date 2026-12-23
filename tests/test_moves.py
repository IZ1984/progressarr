"""Moving a movie or series to another folder or drive."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from progressarr.core import Tracker  # noqa: E402

from test_core import GB, Clock, FakeArr  # noqa: E402


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.arr = FakeArr("sonarr")
        self.arr.things["/api/v3/series/3"] = {"title": "Show"}
        self.arr.things["/api/v3/series/4"] = {"title": "Other"}
        self.command = {"id": 9, "name": "MoveSeries", "status": "started",
                        "message": "Moving Show from '/tv5/Show' to '/tv8/Show'",
                        "body": {"seriesId": 3, "sourcePath": "/tv5/Show", "destinationPath": "/tv8/Show"}}
        self.arr.commands = [self.command]
        self.layout(source=[("e1.mkv", 10), ("e2.mkv", 30)], target=[])
        self.clock, self.sent = Clock(), []
        self.tracker = Tracker([self.arr], clock=self.clock, notify=lambda title, message: self.sent.append(title))

    def layout(self, source, target, show="Show"):
        for drive, files in (("tv5", source), ("tv8", target)):
            self.arr.folders["/%s/%s" % (drive, show)] = (["Season 1"], [])
            self.arr.folders["/%s/%s/Season 1" % (drive, show)] = ([], [(n, s * GB, 1.0) for n, s in files])

    def poll(self):
        self.tracker.poll()
        self.clock.now += 10
        return self.tracker.snapshot()

    def test_follows_a_move_to_the_end(self):
        item = self.poll()["active"][0]
        self.assertEqual((item["title"], item["release"], item["percent"]), ("Show", "Moving from tv5 to tv8", 0.0))
        self.assertIn("start copying", item["stage"])
        self.layout(source=[("e2.mkv", 30)], target=[("e1.mkv", 10), ("e2.mkv.partial~", 10)])
        item = self.poll()["active"][0]
        self.assertEqual((item["percent"], item["total"]), (50.0, 40 * GB))
        self.layout(source=[], target=[("e1.mkv", 10), ("e2.mkv", 30)])
        self.command["status"] = "completed"
        done = self.poll()["recent"][0]
        self.assertEqual((done["ok"], done["total"]), (True, 40 * GB))
        self.assertEqual(self.sent, ["Sonarr: move finished"])

    def test_files_left_behind_count_as_failed(self):
        self.poll()
        self.command["status"] = "completed"  # the apps say completed even when a title could not be moved
        data = self.poll()
        self.assertEqual((data["recent"][0]["ok"], data["active"]), (False, []))
        self.assertIn("still in the old folder", data["recent"][0]["note"])

    def test_bulk_move_shows_one_title_at_a_time(self):
        self.command.update(name="BulkMoveSeries", status="queued", body={
            "destinationRootFolder": "/tv8",
            "series": [{"seriesId": 3, "sourcePath": "/tv5/Show"}, {"seriesId": 4, "sourcePath": "/tv5/Other"}]})
        data = self.poll()
        self.assertEqual(data["queued"][0]["title"], "Move of 2 titles")
        self.command.update(status="started", message="Moving Show from '/tv5/Show' to '/tv8/Show' (1/2)")
        data = self.poll()
        self.assertEqual(data["queued"], [])
        self.assertEqual(data["active"][0]["release"], "Moving from tv5 to tv8 · 1 more after this")
        self.layout(source=[], target=[("e1.mkv", 10), ("e2.mkv", 30)])
        self.layout(source=[("x.mkv", 5)], target=[], show="Other")
        self.command["message"] = "Moving Other from '/tv5/Other' to '/tv8/Other' (2/2)"
        data = self.poll()
        self.assertEqual([i["title"] for i in data["active"]], ["Other"])
        self.assertEqual([(r["title"], r["ok"]) for r in data["recent"]], [("Show", True)])


if __name__ == "__main__":
    unittest.main()
