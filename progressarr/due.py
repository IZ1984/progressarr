"""Everything waiting to be imported, and the room each drive needs for it.

This only reads (HTTP GET). It takes what is in the Radarr and Sonarr queues (downloading,
finished or stuck) and downloads that were held or set aside and are still in the download
folder, and works out which drive each one will land on.

Where the same film or episode is queued more than once, only one copy is counted.
"""

import time

from .core import ArrError
from .leftovers import MAX_FOLDERS, _Records, _entries, _measure, _plain, _under

# the order copies of the same thing are preferred in
ORDER = ("Importing now", "Downloaded, waiting to import", "Stuck", "Held or set aside", "Downloading", "Queued or paused")


def _state(record):
    tracked = record.get("trackedDownloadState")
    if tracked == "importing":
        return "Importing now"
    if tracked in ("importBlocked", "failedPending"):
        return "Stuck"
    if tracked in ("importPending", "imported"):
        return "Downloaded, waiting to import"
    return "Downloading" if record.get("status") == "downloading" else "Queued or paused"


class _Library:
    """The drives, titles and existing files of one app, read once."""

    def __init__(self, client, recycle):
        self.client = client
        self.recycle = recycle
        disks = client.get("/api/v3/diskspace") or []
        self.drives = []
        for root in client.get("/api/v3/rootfolder") or []:
            path = (root.get("path") or "").rstrip("/\\")
            on = [d for d in disks if _under(path, d.get("path") or "")]
            if on:
                disk = max(on, key=lambda d: len(d["path"].rstrip("/\\")))
                self.drives.append({"path": path, "name": path.replace("\\", "/").rsplit("/", 1)[-1] or path,
                                    "free": int(disk.get("freeSpace") or 0), "total": int(disk.get("totalSpace") or 0)})
        kind = "movie" if client.kind == "radarr" else "series"
        self.titles = {t.get("id"): t for t in client.get("/api/v3/%s" % kind) or []}
        self._episodes = {}

    def drive(self, ident):
        folder = (self.titles.get(ident) or {}).get("path") or ""
        on = [d for d in self.drives if _under(folder, d["path"])]
        return max(on, key=lambda d: len(d["path"])) if on else None

    def episodes(self, series):
        if series not in self._episodes:
            found = self.client.get("/api/v3/episode", {"seriesId": series, "includeEpisodeFile": "true"}) or []
            self._episodes[series] = {e.get("id"): e for e in found}
        return self._episodes[series]

    def describe(self, ident, episodes):
        """(title, {file id: size of the file that would be replaced})"""
        entry = self.titles.get(ident) or {}
        title = entry.get("title") or ""
        if self.client.kind == "radarr":
            if title and entry.get("year"):
                title += " (%s)" % entry["year"]
            old = entry.get("movieFile") or {}
            return title, {old.get("id"): int(old.get("size") or 0)} if old else {}
        known = self.episodes(ident) if ident else {}
        wanted = sorted((known[i] for i in episodes if i in known),
                        key=lambda e: (e.get("seasonNumber") or 0, e.get("episodeNumber") or 0))
        if wanted:
            title += " S%02dE%02d" % (wanted[0].get("seasonNumber") or 0, wanted[0].get("episodeNumber") or 0)
            if len(wanted) > 1:
                title += " + %d more" % (len(wanted) - 1)
        files = {e["episodeFile"]["id"]: int(e["episodeFile"].get("size") or 0)
                 for e in wanted if e.get("episodeFile")}
        return title, files


def _queued(client):
    """One entry per download in the app's queue (a season pack is one download)."""
    unknown = "includeUnknownMovieItems" if client.kind == "radarr" else "includeUnknownSeriesItems"
    found = {}
    for record in client.get("/api/v3/queue", {"pageSize": 1000, unknown: "true"}).get("records") or []:
        key = record.get("downloadId") or "queue-%s" % record.get("id")
        item = found.get(key)
        if item is None:
            item = found[key] = {"id": record.get("movieId") or record.get("seriesId"), "episodes": set(),
                                 "release": record.get("title") or "", "size": int(record.get("size") or 0),
                                 "state": _state(record)}
        if record.get("episodeId"):
            item["episodes"].add(record["episodeId"])
    return list(found.values())


def _held(records, clients, taken):
    """Downloads set aside in an app that are still sitting in the download folder."""
    budget, found = [MAX_FOLDERS], []
    for client, root in records.downloads:
        entries = _entries(client, root)
        for entry in [e for e in entries if e["folder"] and e["name"].lower() == "complete"]:
            entries += _entries(client, entry["path"])
        for entry in entries:
            name = _plain(entry["name"])
            targets = records.targets.get(name)
            if not targets or name in taken or records.ignored.get(name, -1) < records.imported.get(name, 0):
                continue
            taken.add(name)
            app, ident = next(iter(targets))[:2]
            size, _ = _measure(client, entry, budget)
            if size:
                found.append((clients[app], {"id": ident, "episodes": {t[2] for t in targets if t[2]},
                                             "release": entry["name"], "size": size, "state": "Held or set aside"}))
    return found


def look(clients, now=None):
    """Look once. Returns plain data for the page. Raises ArrError when an app cannot be read."""
    if not clients:
        raise ArrError("Radarr and Sonarr are not set up yet")
    records, libraries, downloads, taken = _Records(), {}, [], set()
    for client in clients:
        records.read(client)
    for client in clients:
        libraries[client.name] = _Library(client, records.bins_of.get(client.name, ""))
        for item in _queued(client):
            taken.add(_plain(item["release"]))
            downloads.append((client, item))
    downloads += _held(records, {c.name: c for c in clients}, taken)
    downloads.sort(key=lambda pair: (ORDER.index(pair[1]["state"]), -pair[1]["size"]))

    drives, rows, covered, leaving, copies = [], [], set(), set(), 0
    for client, item in downloads:
        library = libraries[client.name]
        targets = {(client.name, item["id"], e) for e in item["episodes"] or [None]} if item["id"] else set()
        if targets and targets <= covered:
            copies += 1
            continue
        covered |= targets
        title, old = library.describe(item["id"], item["episodes"])
        on = library.drive(item["id"])
        row = {"app": client.name, "title": title or item["release"], "release": item["release"],
               "state": item["state"], "size": item["size"], "old": sum(old.values()), "drive": ""}
        rows.append(row)
        if not on:
            continue
        for drive in drives:
            if drive["total"] == on["total"] and abs(drive["free"] - on["free"]) < 5e8:
                break
        else:
            drive = {"names": [], "free": on["free"], "total": on["total"], "coming": 0, "leaving": 0,
                     "biggest": 0, "count": 0}
            drives.append(drive)
        if on["name"] not in drive["names"]:
            drive["names"].append(on["name"])
        row["drive"] = on["name"]
        drive["coming"] += item["size"]
        drive["biggest"] = max(drive["biggest"], item["size"])
        drive["count"] += 1
        # The old file makes room only if it leaves the drive: deleted, or binned somewhere else.
        if not (library.recycle and _under(library.recycle, on["path"])):
            for ident, size in old.items():
                if (client.name, ident) not in leaving:
                    leaving.add((client.name, ident))
                    drive["leaving"] += size
    for drive in drives:
        drive["short"] = max(0, drive["coming"] - drive["leaving"] - drive["free"])
        # The apps want room for a new file before the old one goes.
        drive["too_big"] = drive["biggest"] > drive["free"]
    drives.sort(key=lambda d: (-d["short"], not d["too_big"], d["free"] - d["coming"] + d["leaving"]))
    return {"drives": drives, "rows": rows, "copies": copies,
            "total": sum(r["size"] for r in rows), "checked": time.time() if now is None else now}
