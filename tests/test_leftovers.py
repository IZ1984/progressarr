import unittest

from progressarr.core import ArrError
from progressarr.leftovers import scan

NOW = 1_800_000_000.0


class Fake:
    """Answers like Radarr: a download folder, a queue and a history."""

    kind, name = "radarr", "Radarr"

    def __init__(self, names, history=(), queue=(), broken=False):
        self.names, self.history, self.queue, self.broken = names, list(history), list(queue), broken

    def get(self, path, params=None):
        if self.broken:
            raise ArrError("cannot reach Radarr")
        return {
            "/api/v3/diskspace": [{"path": "/downloads"}, {"path": "/movies1"}],
            "/api/v3/config/mediamanagement": {"recycleBin": "/downloads/bin/"},
            "/api/v3/queue": {"records": self.queue},
            "/api/v3/command": [],
            "/api/v3/history": {"records": self.history},
        }[path]

    def list_dir(self, path):
        def entry(name, size=0, modified=NOW - 90000):
            return {"name": name, "path": path + "/" + name, "size": size, "modified": modified}

        if path == "/downloads":
            return [entry("complete"), entry("incomplete"), entry("bin")], []
        if path == "/downloads/complete":
            return [entry(n, modified=NOW - 60 if n == "Fresh" else NOW - 90000) for n in self.names], []
        return [], [entry("film.mkv", 100)]


def event(kind, title, when="2026-12-01T10:00:00Z", **data):
    return {"eventType": kind, "sourceTitle": title, "date": when, "data": data}


class Leftovers(unittest.TestCase):
    def test_sorts_into_left_over_and_kept(self):
        fake = Fake(
            ["Done.2020", "Done.2021.1", "Held.2020", "Queued.2020", "Fresh", "Mystery", "Again.2020"],
            history=[
                event("downloadIgnored", "Held.2020"),
                event("downloadFolderImported", "Done.2020"),
                event("downloadFolderImported", "x", droppedPath="/downloads/complete/Done.2021/film.mkv"),
                event("downloadIgnored", "Again.2020", "2026-12-01T09:00:00Z"),
                event("downloadFolderImported", "Again.2020", "2026-12-01T11:00:00Z"),
            ],
            queue=[{"title": "Queued.2020", "outputPath": "/downloads/complete/Queued.2020"}],
        )
        result = scan([fake], now=NOW)
        self.assertEqual({r["name"] for r in result["leftover"]}, {"Done.2020", "Done.2021.1", "Mystery", "Again.2020"})
        self.assertEqual({r["name"] for r in result["kept"]}, {"Held.2020", "Queued.2020", "Fresh"})
        self.assertEqual(result["total"], 400)

    def test_nothing_is_called_left_over_when_an_app_cannot_be_read(self):
        with self.assertRaises(ArrError):
            scan([Fake(["A"]), Fake([], broken=True)], now=NOW)
        with self.assertRaises(ArrError):
            scan([], now=NOW)


if __name__ == "__main__":
    unittest.main()
