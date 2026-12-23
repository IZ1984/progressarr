"""Files and folders left in the download folder that Radarr and Sonarr have finished with.

This only reads. It lists the folder through Radarr or Sonarr (HTTP GET) and compares it
with their queue and history. It never moves or deletes anything.

It leans to the safe side: anything that might still be wanted is listed as "kept", and if
one of the apps cannot be read nothing at all is called a leftover.
"""

import re
import time

from .core import PARTIAL, ArrError, parse_time

RECENT = 2 * 3600  # changed this recently: something may still be writing it
HISTORY = 3000  # how many history lines are looked at, newest first
MAX_FOLDERS = 2000  # folders opened in one look, so a huge download folder cannot run for ever


def _base(path):
    return re.split(r"[\\/]", (path or "").rstrip("/\\"))[-1]


def _under(path, folder):
    path, folder = path.rstrip("/\\"), folder.rstrip("/\\")
    return bool(folder) and (path == folder or path.startswith(folder + "/") or path.startswith(folder + "\\"))


def _plain(name):
    """A release name, however it was written: folder, file or history title."""
    name = re.sub(r"\.(mkv|mp4|m4v|avi|ts|m2ts|iso|nzb)$", "", (name or "").lower())
    name = re.sub(r"\.\d{1,2}$", "", name)  # SABnzbd adds .1 to a second copy
    return re.sub(r"[^a-z0-9]", "", name)


class _Records:
    """What Radarr and Sonarr know about the things in the download folder."""

    def __init__(self):
        self.busy_paths = []  # in a queue or being imported
        self.busy_names = set()
        self.ignored = {}  # name -> when it was last set aside
        self.imported = {}  # name -> when it was last imported
        self.other = {}  # name -> "failed" or "grabbed"
        self.bins = []
        self.bins_of = {}  # app name -> its recycle bin
        self.targets = {}  # ignored name -> {(app name, movie or series id, episode id)}
        self.downloads = []  # (client, download folder)

    def read(self, client):
        for disk in client.get("/api/v3/diskspace") or []:
            path = (disk.get("path") or "").rstrip("/\\")
            if path.lower().endswith("downloads") and path not in [p for _, p in self.downloads]:
                self.downloads.append((client, path))
        recycle = (client.get("/api/v3/config/mediamanagement") or {}).get("recycleBin") or ""
        if recycle:
            self.bins.append(recycle.rstrip("/\\"))
            self.bins_of[client.name] = recycle.rstrip("/\\")
        unknown = "includeUnknownMovieItems" if client.kind == "radarr" else "includeUnknownSeriesItems"
        for record in client.get("/api/v3/queue", {"pageSize": 1000, unknown: "true"}).get("records") or []:
            self.busy_names.add(_plain(record.get("title")))
            if record.get("outputPath"):
                self.busy_paths.append(record["outputPath"])
        for command in client.get("/api/v3/command") or []:
            if command.get("status") in ("queued", "started"):
                for entry in (command.get("body") or {}).get("files") or []:
                    if isinstance(entry, dict) and entry.get("path"):
                        self.busy_paths.append(entry["path"])
        history = client.get("/api/v3/history", {
            "page": 1, "pageSize": HISTORY, "sortKey": "date", "sortDirection": "descending"})
        for record in history.get("records") or []:
            self._note(record)
            ident = record.get("movieId") or record.get("seriesId")
            if record.get("eventType") == "downloadIgnored" and ident:
                self.targets.setdefault(_plain(record.get("sourceTitle")), set()).add(
                    (client.name, ident, record.get("episodeId")))

    def _note(self, record):
        event = record.get("eventType")
        data = record.get("data") or {}
        names = {_plain(record.get("sourceTitle"))}
        dropped = data.get("droppedPath")
        if dropped:
            parts = re.split(r"[\\/]", dropped.rstrip("/\\"))
            names.update(_plain(part) for part in parts[-2:])
        names.discard("")
        when = parse_time(record.get("date")) or 0
        for name in names:
            if event == "downloadIgnored":
                self.ignored[name] = max(when, self.ignored.get(name, 0))
            elif event in ("downloadFolderImported", "movieFolderImported", "seriesFolderImported"):
                self.imported[name] = max(when, self.imported.get(name, 0))
            elif event == "downloadFailed":
                self.other[name] = "failed"
            elif event == "grabbed":
                self.other.setdefault(name, "grabbed")

    def judge(self, entry, now):
        """(is it a leftover, the reason in plain words)"""
        name = _plain(entry["name"])
        if entry["name"].startswith("_UNPACK_") or entry["name"].endswith(PARTIAL):
            return False, "Still being unpacked or copied"
        if name in self.busy_names or any(_under(p, entry["path"]) for p in self.busy_paths):
            return False, "Still in the Radarr or Sonarr queue"
        if name in self.ignored and self.ignored[name] >= self.imported.get(name, 0):
            return False, "Held or set aside: it may be waiting for you (for example in Upgradarr)"
        if entry["modified"] is not None and now - entry["modified"] < RECENT:
            return False, "Changed in the last 2 hours"
        if name in self.imported:
            return True, "Already imported into your library: this is what was left behind"
        if self.other.get(name) == "failed":
            return True, "The download failed"
        if self.other.get(name) == "grabbed":
            return True, "Grabbed, but never imported, and no longer in the queue"
        return True, "Radarr and Sonarr have no record of it"


def _measure(client, entry, budget):
    """Size of a file, or of everything in a folder. Returns (bytes, is it the whole answer)."""
    if not entry["folder"]:
        return entry["size"], True
    total, todo = 0, [entry["path"]]
    while todo:
        if budget[0] <= 0:
            return total, False
        budget[0] -= 1
        folders, files = client.list_dir(todo.pop())
        total += sum(f["size"] for f in files)
        todo += [f["path"] for f in folders]
    return total, True


def _entries(client, folder):
    folders, files = client.list_dir(folder)
    return ([dict(f, folder=True) for f in folders] + [dict(f, folder=False) for f in files])


def scan(clients, now=None):
    """Look once. Returns plain data for the page. Raises ArrError when it cannot be sure."""
    now = time.time() if now is None else now
    if not clients:
        raise ArrError("Radarr and Sonarr are not set up yet")
    records = _Records()
    for client in clients:
        records.read(client)  # every app must answer, or something in use could look left over
    if not records.downloads:
        raise ArrError("Radarr and Sonarr do not show a download folder (a folder ending in \"downloads\")")

    result = {"looked": [], "leftover": [], "kept": [], "total": 0, "checked": now}
    budget = [MAX_FOLDERS]
    for client, root in records.downloads:
        found = _entries(client, root)
        complete = [e for e in found if e["folder"] and e["name"].lower() == "complete"]
        for entry in complete:
            found.remove(entry)
            found += _entries(client, entry["path"])
        result["looked"].append(root)
        for entry in found:
            if entry["name"].startswith((".", "@")) or entry["name"].lower() == "incomplete":
                continue  # the NAS's own folders, and SABnzbd's part-downloads
            if any(_under(entry["path"], b) or _under(b, entry["path"]) for b in records.bins):
                continue  # the recycle bin empties itself
            left, why = records.judge(entry, now)
            size, whole = _measure(client, entry, budget)
            row = {"name": entry["name"], "path": entry["path"], "folder": entry["folder"],
                   "size": size, "whole": whole, "why": why}
            result["leftover" if left else "kept"].append(row)
            if left:
                result["total"] += size
    for key in ("leftover", "kept"):
        result[key].sort(key=lambda row: -row["size"])
    return result
