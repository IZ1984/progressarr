import unittest

from progressarr.due import look


class Fake:
    """Answers like Sonarr, with one full drive and one download folder."""

    kind, name = "sonarr", "Sonarr"

    def __init__(self, recycle=""):
        self.recycle = recycle

    def get(self, path, params=None):
        queue = [
            {"downloadId": "a", "seriesId": 1, "episodeId": 11, "size": 100, "title": "Show.S01E01", "status": "completed",
             "trackedDownloadState": "importPending"},
            {"downloadId": "b", "seriesId": 1, "episodeId": 11, "size": 90, "title": "Show.S01E01.copy",
             "status": "paused", "trackedDownloadState": "downloading"},
        ]
        return {
            "/api/v3/diskspace": [{"path": "/downloads", "freeSpace": 1, "totalSpace": 2},
                                  {"path": "/tv1", "freeSpace": 40, "totalSpace": 10 ** 12}],
            "/api/v3/rootfolder": [{"path": "/tv1/"}],
            "/api/v3/config/mediamanagement": {"recycleBin": self.recycle},
            "/api/v3/queue": {"records": queue},
            "/api/v3/command": [],
            "/api/v3/history": {"records": [
                {"eventType": "downloadIgnored", "sourceTitle": "Show.S01E02", "seriesId": 1, "episodeId": 12,
                 "date": "2026-12-01T10:00:00Z"}]},
            "/api/v3/series": [{"id": 1, "title": "Show", "path": "/tv1/Show"}],
            "/api/v3/episode": [
                {"id": 11, "seasonNumber": 1, "episodeNumber": 1, "episodeFile": {"id": 5, "size": 30}},
                {"id": 12, "seasonNumber": 1, "episodeNumber": 2}],
        }[path]

    def list_dir(self, path):
        def entry(name, size=0):
            return {"name": name, "path": path + "/" + name, "size": size, "modified": 0}

        if path == "/downloads":
            return [entry("complete")], []
        if path == "/downloads/complete":
            return [entry("Show.S01E02")], []
        return [], [entry("e.mkv", 50)]


class Due(unittest.TestCase):
    def test_counts_one_copy_adds_held_and_takes_off_old_files(self):
        result = look([Fake()], now=1)
        self.assertEqual([(r["title"], r["state"], r["size"]) for r in result["rows"]],
                         [("Show S01E01", "Downloaded, waiting to import", 100), ("Show S01E02", "Held or set aside", 50)])
        self.assertEqual(result["copies"], 1)
        drive = result["drives"][0]
        self.assertEqual((drive["coming"], drive["leaving"], drive["free"], drive["short"], drive["too_big"]),
                         (150, 30, 40, 80, True))

    def test_a_recycle_bin_on_the_same_drive_frees_nothing(self):
        drive = look([Fake("/tv1/bin")], now=1)["drives"][0]
        self.assertEqual((drive["leaving"], drive["short"]), (0, 110))


if __name__ == "__main__":
    unittest.main()
