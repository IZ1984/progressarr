"""Reads the running imports from Radarr and Sonarr and works out how far each has got.

Radarr and Sonarr only say that an import has "started". They do not say how much of
the file has been moved. Progressarr fills that gap by comparing the size of the file
that is arriving in the library folder with the size of the file in the download
folder. Every request it makes is a read (HTTP GET). It never changes anything.
"""

import json
import logging
import ntpath
import os
import posixpath
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from . import __version__

VIDEO_EXT = frozenset(
    ".mkv .mp4 .m4v .avi .mov .wmv .ts .m2ts .mpg .mpeg .webm .iso .divx .flv".split()
)
PARTIAL = ".partial~"  # suffix some versions give a file while it is being copied
RECENT_SECONDS = 120  # a library file changed this recently may be the one arriving
SPEED_WINDOW = 180  # seconds of history used for the speed and time-left figures
WAITING_STATES = ("importPending", "importBlocked", "failedPending")
GENERIC = re.compile(r"^(Failed to import (episode|movie)|Import failed.*)$", re.I)  # says nothing about why
# what the apps write in their log, and what it means
PLAIN_REASONS = (
    ("read-only file system", "%s is read-only, so nothing can be written to it. Check that drive on the machine that holds it."),
    ("no space left", "%s is full."),
    ("not enough free space", "%s does not have enough free space."),
    ("could not find a part of the path", "The folder on %s could not be found or made."),
    ("access to the path", "No permission to write to %s."),
    ("permission denied", "No permission to write to %s."),
    ("input/output error", "%s gave a read or write error. Check that drive."),
)
# Moving a movie or series to another folder or drive: command name -> where its list is
MOVE_COMMANDS = {"MoveMovie": None, "MoveSeries": None, "BulkMoveMovie": "movies", "BulkMoveSeries": "series"}
MOVING_MESSAGE = re.compile(r"from '(.+)' to '(.+)'(?: \((\d+)/(\d+)\))?$")

_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?$")


class ArrError(Exception):
    """Radarr or Sonarr could not be read."""


def parse_time(value):
    """Turn an ISO time from the API into seconds since 1970, or None."""
    match = _TIME.match(value or "")
    if not match:
        return None
    stamp = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    zone, offset = match.group(2), 0
    if zone and zone != "Z":
        digits = zone[1:].replace(":", "")
        offset = (int(digits[:2]) * 3600 + int(digits[2:]) * 60) * (1 if zone[0] == "+" else -1)
    return stamp.timestamp() - offset


def _paths(path):
    """Path helper for the app's own file system (Windows or anything else)."""
    return ntpath if "\\" in path and "/" not in path else posixpath


def is_video(name):
    if name.endswith(PARTIAL):
        name = name[: -len(PARTIAL)]
    return posixpath.splitext(name)[1].lower() in VIDEO_EXT


def is_sample(entry):
    return "sample" in entry["name"].lower() and entry["size"] < 300 * 1024 * 1024


class ArrClient:
    """A read-only client for one Radarr or Sonarr."""

    def __init__(self, kind, url, api_key="", name=None, timeout=20):
        self.kind = kind  # "radarr" or "sonarr"
        self.name = name or kind.capitalize()
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.version = None
        self.server_time = None  # the app's own clock, from its last answer
        self._key = (api_key or "").strip()
        self._given = self._key  # what it was set up with; `_key` may later hold a key it read itself

    def same_as(self, other):
        """True when the other client points at the same app, set up the same way."""
        return (self.kind, self.url, self._given) == (
            getattr(other, "kind", None), getattr(other, "url", None), getattr(other, "_given", None))

    def _request(self, path, params=None, use_key=True):
        url = self.url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            url, headers={"Accept": "application/json", "User-Agent": "Progressarr/" + __version__}
        )
        if use_key:
            request.add_header("X-Api-Key", self._api_key())
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                try:
                    self.server_time = parsedate_to_datetime(response.headers.get("Date")).timestamp()
                except (TypeError, ValueError):
                    self.server_time = None
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise ArrError("%s refused the API key" % self.name)
            raise ArrError("%s answered with error %d" % (self.name, error.code))
        except ValueError:
            raise ArrError("%s sent an answer that is not JSON (is a login page in the way?)" % self.name)
        except (urllib.error.URLError, OSError) as error:
            raise ArrError("cannot reach %s: %s" % (self.name, getattr(error, "reason", error)))

    def _api_key(self):
        if not self._key:
            # No key given: ask the app the way its own web page does. This only works
            # when the app does not ask for a login from this address.
            try:
                info = self._request("/initialize.json", use_key=False)
            except ArrError:
                info = {}
            self._key = (info.get("apiKey") or "").strip()
            self.version = info.get("version") or self.version
            if not self._key:
                raise ArrError("%s needs an API key: add it in Settings" % self.name)
        return self._key

    def get(self, path, params=None):
        return self._request(path, params)

    def list_dir(self, path):
        """List one folder as the app sees it. Returns (folders, files)."""
        data = self.get(
            "/api/v3/filesystem",
            {"path": path, "includeFiles": "true", "allowFoldersWithoutTrailingSlashes": "true"},
        )

        tools = _paths(path)
        wanted = path.rstrip("/\\")

        def clean(entries):
            # When the folder no longer exists the app answers with a different folder
            # (the nearest one that does exist), so keep only what is really inside `path`.
            return [
                {
                    "name": entry.get("name") or "",
                    "path": entry.get("path") or "",
                    "size": int(entry.get("size") or 0),
                    "modified": parse_time(entry.get("lastModified")),
                }
                for entry in entries or []
                if tools.dirname((entry.get("path") or "").rstrip("/\\")) == wanted
            ]

        return clean(data.get("directories")), clean(data.get("files"))


class Tracker:
    """Keeps the list of imports that are moving, waiting and finished."""

    def __init__(self, clients, config_dir=None, log_every=60, clock=time.time, notify=None):
        self.clients = list(clients)
        self.notify = notify  # called with (title, message) when something finishes or fails
        self._drives = {}  # app name -> (when read, list of drives)
        self._bins = {}  # app name -> (when read, recycle bin folder)
        self._told = {}  # app name -> blocked downloads already seen
        self._logs = {}  # app name -> (when read, "Couldn't import" lines)
        self._reasons = {}  # (app name, download) -> why its import failed
        self.clock = clock
        self.log_every = log_every
        self.log = logging.getLogger("progressarr")
        self._lock = threading.Lock()
        self._items = OrderedDict()  # key -> import being followed
        self._waiting = {}  # app name -> downloads waiting to be imported
        self._recent = deque(maxlen=100)  # finished imports, newest first
        self._cache = {}  # movies, series and episodes already looked up
        self._apps = OrderedDict(
            (c.name, {"name": c.name, "kind": c.kind, "ok": None, "error": "", "version": None, "checked": None})
            for c in self.clients
        )
        self._pending = None  # a new list of apps, waiting for the next poll to pick it up
        self._history_path = os.path.join(config_dir, "history.json") if config_dir else None
        self._load_history()

    # ----------------------------------------------------------- changing apps

    def set_clients(self, clients):
        """Watch a different set of apps (the Settings page was saved).

        The page shows the new list at once. The switch itself happens at the start of
        the next poll, so a poll that is running is never changed under its feet.
        """
        with self._lock:
            current = {c.name: c for c in (self.clients if self._pending is None else self._pending)}
            new, apps = [], OrderedDict()
            for client in clients:
                old = current.get(client.name)
                if old is not None and client.same_as(old):
                    new.append(old)
                    apps[old.name] = self._apps[old.name]
                else:
                    new.append(client)
                    apps[client.name] = {"name": client.name, "kind": client.kind, "ok": None, "error": "",
                                         "version": None, "checked": None}
            self._apps = apps
            self._pending = new

    def _apply_pending(self):
        with self._lock:
            pending, self._pending = self._pending, None
            if pending is None:
                return
            kept = {id(c) for c in pending}
            gone = [c.name for c in self.clients if id(c) not in kept]
            self.clients = pending
            for name in gone:
                # What was being followed belonged to the old address. Drop it quietly:
                # it did not finish, and it did not fail.
                self._waiting.pop(name, None)
                for store in (self._drives, self._bins, self._told, self._logs):
                    store.pop(name, None)
                for key in [k for k in self._items if k.startswith(name + ":")]:
                    del self._items[key]
                for key in [k for k in self._cache if k[0] == name]:
                    del self._cache[key]
        self.log.info("Now watching %s", " and ".join(c.name for c in pending) or "nothing: no address is set")

    # ------------------------------------------------------------------ polling

    def poll(self):
        """Read every app once. Never raises."""
        self._apply_pending()
        for client in list(self.clients):
            with self._lock:
                if self._pending is not None and all(client is not c for c in self._pending):
                    continue  # Settings were saved a moment ago and this one is on its way out
                app = self._apps.get(client.name) or {"ok": None, "error": ""}
            try:
                self._read_drives(client)
                self._poll_app(client)
                problem = ""
            except ArrError as error:
                problem = str(error)
            except Exception:  # a bug here must not stop the other app or the next poll
                self.log.exception("unexpected error while reading %s", client.name)
                problem = "unexpected error, see the log"
            with self._lock:
                if problem and app["error"] != problem:
                    self.log.warning("%s", problem)
                if not problem and app["ok"] is False:
                    self.log.info("%s is answering again", client.name)
                app.update(ok=not problem, error=problem, version=client.version, checked=self.clock())

    def _poll_app(self, client):
        now = self.clock()
        commands = client.get("/api/v3/command")
        unknown = "includeUnknownMovieItems" if client.kind == "radarr" else "includeUnknownSeriesItems"
        wanted = "includeMovie" if client.kind == "radarr" else "includeSeries"
        queue = client.get("/api/v3/queue", {"pageSize": 1000, unknown: "true", wanted: "true"}).get("records") or []
        if client.version is None:
            try:
                client.version = client.get("/api/v3/system/status").get("version")
            except ArrError:
                pass
        server_now = client.server_time or now
        prefix = client.name + ":"
        seen, busy = set(), set()

        # 1. Manual imports. These are commands, each with a list of files.
        for command in commands:
            if command.get("name") != "ManualImport":
                continue
            files = (command.get("body") or {}).get("files") or []
            status = command.get("status")
            match = re.search(r"(\d+) of (\d+)", command.get("message") or "")
            current = int(match.group(1)) if match else 1
            for index, entry in enumerate(files):
                key = "%scmd:%s:%d" % (prefix, command.get("id"), index)
                if status not in ("queued", "started"):
                    if key in self._items:
                        self._finish(key, status == "completed", now, command.get("message"))
                    continue
                if entry.get("downloadId"):
                    busy.add(entry["downloadId"])
                if status == "started" and index + 1 < current:
                    if key in self._items:
                        self._finish(key, True, now)
                    continue
                seen.add(key)
                item = self._item(key, client, now)
                item["release"] = _paths(entry.get("path") or "").basename(entry.get("path") or "")
                if status == "queued" or index + 1 > current:
                    folders, _ = self._describe(client, item, entry)
                    folder = folders[0] if folders else ""
                    drive = self._drive_of(client, folder)
                    self._set(item, state="waiting", messages=["Queued in %s" % client.name],
                              to=folder, drive=drive["name"] if drive else "")
                    continue
                item["started"] = parse_time(command.get("started")) or item["started"]
                self._measure(client, item, entry, server_now, now, source_file=entry.get("path"))

        # 2. Downloads the app is importing by itself, grouped by download.
        groups = OrderedDict()
        for record in queue:
            download = record.get("downloadId") or "queue-%s" % record.get("id")
            groups.setdefault(download, []).append(record)
        waiting = []
        failures = None  # what the app's log says went wrong, read once and only if needed
        for download, records in groups.items():
            if download in busy:
                continue
            states = {r.get("trackedDownloadState") for r in records}
            first = records[0]
            if "importing" in states:
                key = prefix + "q:" + download
                seen.add(key)
                item = self._item(key, client, now)
                item["release"] = first.get("title") or ""
                target = {
                    "movieId": first.get("movieId"),
                    "seriesId": first.get("seriesId"),
                    "episodeIds": [r.get("episodeId") for r in records if r.get("episodeId")],
                    "seasonNumbers": [r.get("seasonNumber") for r in records if r.get("seasonNumber") is not None],
                }
                self._measure(
                    client, item, target, server_now, now,
                    source_dir=first.get("outputPath"), fallback_total=int(first.get("size") or 0),
                )
            elif states & set(WAITING_STATES):
                reasons = []
                for record in records:
                    for block in record.get("statusMessages") or []:
                        for message in block.get("messages") or []:
                            if message not in reasons:
                                reasons.append(message)
                fix = self._space_fix(client, first, reasons, sum(int(r.get("size") or 0) for r in records[:1]))
                folder = self._library_folder(client, first)
                drive = self._drive_of(client, folder)
                if failures is None:
                    failures = self._failures(client)
                why = self._why(client, download, first.get("outputPath"), failures, drive)
                if why:
                    reasons = [why] + [r for r in reasons if not GENERIC.match(r)]
                waiting.append(
                    {
                        "fix": fix,
                        "to": folder,
                        "drive": drive["name"] if drive else "",
                        "key": prefix + "q:" + download,
                        "app": client.name,
                        "kind": client.kind,
                        "title": first.get("title") or "",
                        "size": int(first.get("size") or 0),
                        "blocked": "importBlocked" in states or "failedPending" in states,
                        "reasons": reasons or ["Waiting for %s to import it" % client.name],
                    }
                )

        self._poll_moves(client, commands, now, seen)

        # 3. Anything followed before that the app no longer lists has ended.
        back = {entry["key"]: entry for entry in waiting}
        for key in [k for k in self._items if k.startswith(prefix) and k not in seen]:
            if key in back:
                self._finish(key, False, now, "; ".join(back[key]["reasons"]))
            else:
                self._finish(key, None, now)
        with self._lock:
            self._waiting[client.name] = waiting
        self._tell_blocked(client, waiting)

    # ------------------------------------------------- moves to another folder

    def _poll_moves(self, client, commands, now, seen):
        """A movie or series being moved to another folder or drive (started in the app)."""
        prefix = client.name + ":mv:"
        running, ended = set(), {}
        for command in commands:
            name = command.get("name")
            if name not in MOVE_COMMANDS:
                continue
            body = command.get("body") or {}
            status = command.get("status")
            listed = MOVE_COMMANDS[name]
            entries = (body.get(listed) or []) if listed else [body]
            number = command.get("id")
            if status not in ("queued", "started"):
                ended[number] = status
                continue
            if status == "queued":
                key = "%s%s:0" % (prefix, number)
                running.add(key)
                item = self._item(key, client, now)
                what = "%d titles" % len(entries) if listed else (self._move_title(client, body) or "A title")
                self._set(item, title="Move of " + what, state="waiting", messages=["Queued in %s" % client.name])
                continue
            # The app says which title it is on in the command's message.
            match = MOVING_MESSAGE.search(command.get("message") or "")
            index = int(match.group(3)) - 1 if match and match.group(3) else 0
            entry = entries[index] if index < len(entries) else {}
            source = entry.get("sourcePath") or (match.group(1) if match else "")
            target = entry.get("destinationPath") or (match.group(2) if match else "")
            if not source or not target or source.rstrip("/\\") == target.rstrip("/\\"):
                continue
            key = "%s%s:%d" % (prefix, number, index)
            # a bulk move that was queued a moment ago used entry 0 as its placeholder
            placeholder = self._items.get(key)
            if placeholder and placeholder["state"] == "waiting":
                with self._lock:
                    del self._items[key]
            running.add(key)
            item = self._item(key, client, now)
            item["_move"] = (source.rstrip("/\\"), target.rstrip("/\\"))
            item["title"] = self._move_title(client, entry) or _paths(source).basename(source.rstrip("/\\"))
            item["release"] = "Moving from %s to %s" % (_folder_name(source), _folder_name(target))
            if listed and len(entries) - index - 1 > 0:
                item["release"] += " · %d more after this" % (len(entries) - index - 1)
            self._measure_move(client, item, now)
        seen.update(running)
        for key in [k for k in self._items if k.startswith(prefix) and k not in running]:
            item = self._items[key]
            if item["state"] == "waiting":
                self._finish(key, None, now)
                continue
            number = int(key[len(prefix):].split(":")[0])
            source, target = item["_move"]
            try:
                left = self._tree(client, source)
                arrived = self._tree(client, target)
            except ArrError:
                continue  # look again next time
            stuck = [name for name in left if is_video(name)]
            if ended.get(number) == "failed" or stuck or not arrived:
                self._finish(key, False, now, "Files are still in the old folder. Look in %s's log." % client.name
                             if stuck else "The move did not finish. Look in %s's log." % client.name)
            else:
                item["total"] = max(item["total"], sum(arrived.values()))
                self._finish(key, True, now)

    def _move_title(self, client, entry):
        kind, ident = ("movie", entry.get("movieId")) if client.kind == "radarr" else ("series", entry.get("seriesId"))
        found = self._cached(client, kind, ident) or {}
        title = found.get("title") or ""
        if title and kind == "movie" and found.get("year"):
            title += " (%s)" % found["year"]
        return title

    def _tree(self, client, folder, depth=3):
        """Every file under a folder, as {name inside the folder: size}."""
        found, todo, looked = {}, [(folder, "", 0)], 0
        while todo and looked < 200:
            path, inside, level = todo.pop()
            folders, files = client.list_dir(path)
            looked += 1
            for entry in files:
                name = entry["name"]
                if name.endswith(PARTIAL):
                    name = name[: -len(PARTIAL)]
                found[inside + name] = found.get(inside + name, 0) + entry["size"]
            if level < depth:
                todo += [(f["path"], inside + f["name"] + "/", level + 1) for f in folders]
        return found

    def _measure_move(self, client, item, now):
        source, target = item["_move"]
        try:
            left = self._tree(client, source)
            arrived = self._tree(client, target)
        except ArrError as error:
            self._set(item, messages=[str(error)], updated=now)
            return
        # Everything still to go, plus what has already gone. A file half copied is in both.
        whole = sum(left.values()) + sum(size for name, size in arrived.items() if name not in left)
        total = max(item["_src_max"], whole)
        item["_src_max"] = total
        self._progress(item, min(sum(arrived.values()), total), total, now,
                       stage="Waiting for %s to start copying." % client.name)

    # ----------------------------------------------------------------- drives

    def _read_drives(self, client, every=60):
        """Free space on the drives the app keeps films or shows on, and its download folder."""
        now = self.clock()
        if client.name in self._drives and now - self._drives[client.name][0] < every:
            return
        try:
            roots = client.get("/api/v3/rootfolder") or []
            disks = client.get("/api/v3/diskspace") or []
        except ArrError:
            return  # older app, or it is down: the rest of the poll reports that
        found = []
        wanted = [r.get("path") or "" for r in roots]
        wanted += [d.get("path") for d in disks if (d.get("path") or "").rstrip("/\\").lower().endswith("downloads")]
        for path in wanted:
            clean = path.rstrip("/\\")
            best = None
            for disk in disks:
                mount = (disk.get("path") or "").rstrip("/\\")
                if clean == mount or clean.startswith(mount + "/") or clean.startswith(mount + "\\"):
                    if best is None or len(mount) > len((best.get("path") or "").rstrip("/\\")):
                        best = disk
            if best and best.get("totalSpace"):
                found.append({"path": clean, "name": re.split(r"[\\/]", clean)[-1] or clean,
                              "free": int(best.get("freeSpace") or 0), "total": int(best["totalSpace"])})
        with self._lock:
            self._drives[client.name] = (now, found)

    def _all_drives(self):
        """One entry per real drive, also when both apps (or two folders) use it. Caller holds the lock."""
        drives = []
        for _, found in self._drives.values():
            for entry in found:
                for drive in drives:
                    if drive["total"] == entry["total"] and abs(drive["free"] - entry["free"]) < 5e8:
                        if entry["name"] not in drive["names"]:
                            drive["names"].append(entry["name"])
                        break
                else:
                    drives.append({"names": [entry["name"]], "free": entry["free"], "total": entry["total"]})
        return sorted(drives, key=lambda d: d["free"])

    def _space_fix(self, client, record, reasons, size):
        """For "not enough free space": which drive, and how much to clear."""
        if not any("free space" in reason.lower() for reason in reasons):
            return ""
        best = self._drive_of(client, self._library_folder(client, record))
        if not best:
            return ""
        short = size + 100_000_000 - best["free"]  # the apps keep 100 MB spare by default
        text = "Drive %s has %s free and this needs %s." % (best["name"], _size(best["free"]) if best["free"] else "nothing", _size(size))
        if short > 0:
            return text + " Clear at least %s on it." % _size(short)
        return text + " There is room now: try the import again."

    # ------------------------------------------------------ why and where

    def _library_folder(self, client, record):
        """The folder this download is meant to end up in."""
        kind = "movie" if client.kind == "radarr" else "series"
        title = record.get(kind) or self._cached(client, kind, record.get(kind + "Id"))
        return (title or {}).get("path") or ""

    def _drive_of(self, client, folder):
        best = None
        for drive in self._drives.get(client.name, (0, []))[1]:
            if folder.startswith(drive["path"] + "/") or folder.startswith(drive["path"] + "\\"):
                if best is None or len(drive["path"]) > len(best["path"]):
                    best = drive
        return best

    def _failures(self, client):
        """The app's newest "Couldn't import" log lines. The queue only says that it failed."""
        now = self.clock()
        if client.name not in self._logs or now - self._logs[client.name][0] >= 60:
            try:
                records = client.get("/api/v3/log", {"page": 1, "pageSize": 1000, "level": "warn",
                                                     "sortKey": "time", "sortDirection": "descending"}).get("records")
            except (ArrError, AttributeError):
                records = []
            lines = [r.get("message") or "" for r in records or []]
            self._logs[client.name] = (now, [m for m in lines if m.startswith("Couldn't import ")])
        return self._logs[client.name][1]

    def _why(self, client, download, source, failures, drive):
        """The real reason an import failed, in plain words, or "" if the log does not say."""
        source = (source or "").rstrip("/\\")
        key = (client.name, download)
        if source:
            for line in failures:  # newest first
                at = line.find(source)
                if at < 0:
                    continue
                rest = line[at + len(source):]
                if rest and rest[0] not in "/\\:":
                    continue  # another download whose name only starts the same way
                reason = rest.partition(": ")[2]
                if reason:
                    self._reasons[key] = _plain_reason(reason, drive["name"] if drive else "")
                    break
        return self._reasons.get(key, "")  # remembered after the line has scrolled away

    def _tell_blocked(self, client, waiting):
        blocked = {w["key"]: w for w in waiting if w["blocked"]}
        before = self._told.get(client.name)
        self._told[client.name] = set(blocked)
        if before is None:
            return  # just started: do not repeat what was already stuck
        for key, entry in blocked.items():
            if key not in before:
                self._send("%s: import is stuck" % client.name,
                           "%s\n%s" % (entry["title"], entry["fix"] or "; ".join(entry["reasons"])))

    def _send(self, title, message):
        if self.notify:
            try:
                self.notify(title, message)
            except Exception:
                self.log.exception("could not send a phone message")

    # ------------------------------------------------------------ before moving

    def _old_files(self, client, target):
        """The file or files this import is going to replace, as the app knows them now."""
        found = []
        try:
            if client.kind == "radarr":
                movie = client.get("/api/v3/movie/%s" % target.get("movieId")) if target.get("movieId") else {}
                if movie.get("movieFile"):
                    found.append((movie["movieFile"], movie.get("path") or ""))
            else:
                for ident in (target.get("episodeIds") or [])[:30]:
                    episode = client.get("/api/v3/episode/%s" % ident)
                    if episode.get("episodeFileId"):
                        entry = client.get("/api/v3/episodefile/%s" % episode["episodeFileId"])
                        series = self._cached(client, "series", target.get("seriesId"))
                        found.append((entry, series.get("path") or ""))
        except (ArrError, AttributeError):
            return []
        return [{"path": f["path"], "size": int(f.get("size") or 0), "root": root}
                for f, root in found if f.get("path")]

    def _recycle_bin(self, client):
        now = self.clock()
        if client.name not in self._bins or now - self._bins[client.name][0] > 600:
            try:
                folder = client.get("/api/v3/config/mediamanagement").get("recycleBin") or ""
            except (ArrError, AttributeError):
                folder = ""
            self._bins[client.name] = (now, folder.rstrip("/\\"))
        return self._bins[client.name][1]

    def _stage(self, client, item, library):
        """Plain words for what is happening while nothing has arrived yet."""
        old = item["_old"] or []
        present = {f["path"] for f in library}
        here = [f for f in old if f["path"] in present]
        if not old:
            return "Waiting for %s to start writing the file. It may still be checking it." % client.name
        if not here:
            return "The old file is out of the way. Waiting for the new one to appear."
        first = here[0]
        bin_folder = self._recycle_bin(client)
        if not bin_folder:
            return "Removing the old file (%s) first." % _size(first["size"])
        tools = _paths(first["path"])
        # The bin keeps the movie or series folder name, then the same layout under it.
        inside = first["path"][len(tools.dirname(first["root"].rstrip("/\\"))):].lstrip("/\\")
        wanted = tools.join(bin_folder, inside) if inside else ""
        copied = 0
        if wanted:
            try:
                _, files = client.list_dir(tools.dirname(wanted))
            except ArrError:
                files = []
            stem = tools.splitext(tools.basename(wanted))[0]
            copied = max([f["size"] for f in files if f["name"].startswith(stem) and is_video(f["name"])] or [0])
        if copied and first["size"]:
            return "Moving the old file to the recycle bin first: %s of %s (%d%%)." % (
                _size(copied), _size(first["size"]), min(100, copied * 100 // first["size"]))
        return "Moving the old file (%s) to the recycle bin first. This can take a few minutes." % _size(first["size"])

    # ------------------------------------------------------------- one import

    def _item(self, key, client, now):
        item = self._items.get(key)
        if item is None:
            item = {
                "key": key, "app": client.name, "kind": client.kind, "title": "", "release": "",
                "state": "starting", "percent": None, "done": 0, "total": 0, "speed": None, "eta": None,
                "started": now, "updated": now, "changed": now, "file": "", "messages": [], "stage": "", "_old": None,
                "_src_max": 0, "_src_last": None, "_sizes": None, "_growing": None, "_done_paths": set(),
                "_samples": deque(maxlen=64), "_logged": 0, "_announced": False,
            }
            with self._lock:
                self._items[key] = item
        return item

    def _set(self, item, **values):
        with self._lock:
            item.update(values)

    def _cached(self, client, what, ident):
        if not ident:
            return {}
        key = (client.name, what, ident)
        if key not in self._cache:
            if len(self._cache) > 5000:
                self._cache.clear()
            try:
                self._cache[key] = client.get("/api/v3/%s/%s" % (what, ident))
            except ArrError:
                return {}
        return self._cache[key]

    def _describe(self, client, item, target):
        """Fill in the title and return (library folders, season numbers)."""
        if client.kind == "radarr":
            movie = self._cached(client, "movie", target.get("movieId"))
            if movie:
                title = movie.get("title") or ""
                if movie.get("year"):
                    title += " (%s)" % movie["year"]
                self._set(item, title=title)
                return [movie.get("path")] if movie.get("path") else [], None
            self._set(item, title=item["release"])
            return [], None
        series = self._cached(client, "series", target.get("seriesId"))
        episodes = [e for e in (self._cached(client, "episode", i) for i in target.get("episodeIds") or []) if e]
        seasons = {e.get("seasonNumber") for e in episodes if e.get("seasonNumber") is not None}
        seasons.update(target.get("seasonNumbers") or [])
        if not series:
            self._set(item, title=item["release"])
            return [], sorted(seasons)
        label = ""
        if episodes:
            episodes.sort(key=lambda e: (e.get("seasonNumber") or 0, e.get("episodeNumber") or 0))
            first = episodes[0]
            label = "S%02dE%02d" % (first.get("seasonNumber") or 0, first.get("episodeNumber") or 0)
            if len(episodes) == 1 and first.get("title"):
                label += " · " + first["title"]
            elif len(episodes) > 1:
                label += " + %d more" % (len(episodes) - 1)
        self._set(item, title=" · ".join(part for part in (series.get("title"), label) if part))
        return [series.get("path")] if series.get("path") else [], sorted(seasons)

    def _source_files(self, client, source_file, source_dir):
        """The video files still sitting in the download folder."""
        def one_file(path):
            tools = _paths(path)
            _, files = client.list_dir(tools.dirname(path))
            return [f for f in files if f["name"] == tools.basename(path)]

        if source_file:
            return one_file(source_file)
        if not source_dir:
            return []
        path = source_dir.rstrip("/\\") or source_dir
        try:
            folders, files = client.list_dir(path)
        except ArrError:
            folders, files = [], []
        videos = [f for f in files if is_video(f["name"]) and not is_sample(f)]
        for folder in folders[:20]:
            try:
                _, inner = client.list_dir(folder["path"])
            except ArrError:
                continue
            videos += [f for f in inner if is_video(f["name"]) and not is_sample(f)]
        if not videos and not folders and not files and is_video(path):
            return one_file(path)  # the download is a single file, not a folder
        return videos

    def _library_files(self, client, folders, seasons):
        """The video files in the movie folder, or in the series and season folders."""
        found = []
        for folder in folders:
            try:
                subfolders, files = client.list_dir(folder)
            except ArrError:
                continue
            found += [f for f in files if is_video(f["name"])]
            if seasons is None:
                continue
            wanted = []
            for sub in subfolders:
                name = sub["name"].lower()
                for season in seasons:
                    if re.search(r"(?<!\d)0*%d(?!\d)" % season, name) or (season == 0 and "special" in name):
                        wanted.append(sub)
                        break
            for sub in (wanted or subfolders)[:40]:
                try:
                    _, files = client.list_dir(sub["path"])
                except ArrError:
                    continue
                found += [f for f in files if is_video(f["name"])]
        return found

    def _pick_growing(self, item, library, server_now, limit):
        """Find the library file that is being written right now, if any."""
        before = item["_sizes"]
        best, best_rank = None, None
        for entry in library:
            path = entry["path"]
            if path in item["_done_paths"]:
                continue
            if limit and entry["size"] > limit * 1.02 + 1048576:
                continue  # bigger than anything being imported: an older file
            changed = before is not None and before.get(path) != entry["size"]
            partial = entry["name"].endswith(PARTIAL)
            recent = entry["modified"] is not None and server_now - entry["modified"] <= RECENT_SECONDS
            if not (changed or partial or recent or path == item["_growing"]):
                continue
            rank = (changed, partial, entry["modified"] or 0)
            if best is None or rank > best_rank:
                best, best_rank = entry, rank
        item["_sizes"] = {entry["path"]: entry["size"] for entry in library}
        item["_growing"] = best["path"] if best else None
        return best

    def _measure(self, client, item, target, server_now, now, source_file=None, source_dir=None, fallback_total=0):
        try:
            folders, seasons = self._describe(client, item, target)
            if item["_old"] is None:
                item["_old"] = self._old_files(client, target)
            sources = self._source_files(client, source_file, source_dir)
            source_now = sum(f["size"] for f in sources)
            biggest = max([f["size"] for f in sources] or [0])
            if item["_src_last"] is not None and source_now < item["_src_last"] and item["_growing"]:
                # A file has left the download folder: the one that was arriving is complete.
                item["_done_paths"].add(item["_growing"])
                item["_growing"] = None
            item["_src_last"] = source_now
            item["_src_max"] = max(item["_src_max"], source_now)
            total = item["_src_max"] or fallback_total
            library = self._library_files(client, folders, seasons)
            growing = self._pick_growing(item, library, server_now, biggest or total)
        except ArrError as error:
            self._set(item, messages=[str(error)], updated=now)
            return

        done = max(0, item["_src_max"] - source_now) + (growing["size"] if growing else 0)
        if total:
            done = min(done, total)
        stage = "" if done else self._stage(client, item, library)
        name = growing["name"] if growing else ""
        if name.endswith(PARTIAL):
            name = name[: -len(PARTIAL)]
        self._progress(item, done, total, now, stage=stage, name=name, moving=bool(growing))

    def _progress(self, item, done, total, now, stage="", name="", moving=False):
        """Work out speed and time left from how much has arrived, and log it."""
        samples = item["_samples"]
        if samples and done < samples[-1][1]:
            samples.clear()
        if not samples or done != samples[-1][1]:
            item["changed"] = now
        samples.append((now, done))
        while len(samples) > 2 and now - samples[0][0] > SPEED_WINDOW:
            samples.popleft()
        speed = eta = None
        span = now - samples[0][0]
        if span >= 5:
            speed = (done - samples[0][1]) / span
            if speed > 0 and total:
                eta = (total - done) / speed
        self._set(
            item, done=done, total=total, speed=speed, eta=eta, updated=now, messages=[], stage="" if done else stage,
            percent=round(done * 100.0 / total, 1) if total else None,
            state="moving" if moving or done else "starting", file=name or item["file"],
        )
        if not item["_announced"]:
            item["_announced"] = True
            self.log.info("%s | STARTED | %s | %s", item["app"], item["title"], _size(total))
        if now - item["_logged"] >= self.log_every:
            item["_logged"] = now
            self.log.info(
                "%s | %s | %s | %s of %s | %s | %s", item["app"], item["title"],
                "%5.1f%%" % item["percent"] if item["percent"] is not None else "   ?  ",
                _size(done), _size(total), _speed(speed), _left(eta),
            )

    def _finish(self, key, ok, now, note=None):
        with self._lock:
            item = self._items.pop(key, None)
        if item is None:
            return
        if ok is None:
            # The app no longer lists it and it has not gone back to waiting, so the import
            # is over. (A move within one drive is instant and never shows a percentage.)
            if item["state"] == "waiting":
                return  # it was only queued, and was taken off the queue
            ok = True
        seconds = max(0, now - item["started"])
        record = {
            "key": key, "app": item["app"], "kind": item["kind"], "title": item["title"], "release": item["release"],
            "ok": bool(ok), "total": item["total"], "started": item["started"], "ended": now, "seconds": seconds,
            "percent": 100.0 if ok else item["percent"],
            "note": "" if ok else (note or "Stopped before the end"),
        }
        with self._lock:
            self._recent.appendleft(record)
        if ok:
            self.log.info("%s | FINISHED | %s | %s in %s", item["app"], item["title"], _size(item["total"]), _span(seconds))
        else:
            self.log.warning("%s | STOPPED | %s | %s", item["app"], item["title"], record["note"])
        self._save_history()
        what = "move" if ":mv:" in key else "import"
        if ok:
            self._send("%s: %s finished" % (item["app"], what), "%s\n%s in %s" % (item["title"], _size(item["total"]), _span(seconds)))
        else:
            self._send("%s: %s failed" % (item["app"], what), "%s\n%s" % (item["title"], record["note"]))

    def clear_recent(self):
        """Empty the Finished list. It is Progressarr's own list: nothing is sent to the apps."""
        with self._lock:
            count = len(self._recent)
            self._recent.clear()
        if count:
            self.log.info("Finished list cleared from the page (%d removed). The log keeps its lines.", count)
            self._save_history()
        return count

    # ----------------------------------------------------------------- output

    def snapshot(self):
        """Everything the web page shows, as plain data."""
        with self._lock:
            active = [{k: v for k, v in item.items() if not k.startswith("_")} for item in self._items.values()]
            waiting = [entry for entries in self._waiting.values() for entry in entries]
            return {
                "version": __version__,
                "now": self.clock(),
                "apps": [dict(app) for app in self._apps.values()],
                "active": [i for i in active if i["state"] != "waiting"],
                "queued": [i for i in active if i["state"] == "waiting"],
                "waiting": waiting,
                "recent": list(self._recent),
                "drives": self._all_drives(),
            }

    def _load_history(self):
        try:
            with open(self._history_path, "r", encoding="utf-8") as handle:
                for record in json.load(handle)[:100]:
                    self._recent.append(record)
        except (TypeError, OSError, ValueError):
            pass

    def _save_history(self):
        if not self._history_path:
            return
        try:
            with open(self._history_path + ".tmp", "w", encoding="utf-8") as handle:
                json.dump(list(self._recent), handle)
            os.replace(self._history_path + ".tmp", self._history_path)
        except OSError as error:
            self.log.debug("could not save history: %s", error)


def _folder_name(path):
    """The name of the folder a title sits in (usually the drive's root folder)."""
    tools = _paths(path)
    return tools.basename(tools.dirname(path.rstrip("/\\"))) or path


def _plain_reason(reason, drive):
    name = "Drive " + drive if drive else "The drive"
    for words, plain in PLAIN_REASONS:
        if words in reason.lower():
            text = plain % (name if plain.startswith("%s") else name[0].lower() + name[1:])
            return text
    return reason if len(reason) <= 200 else reason[:197] + "..."


def _size(value):
    if not value:
        return "? GB"
    return "%.2f GB" % (value / 1e9) if value >= 1e9 else "%.0f MB" % (value / 1e6)


def _speed(value):
    return "%.1f MB/s" % (value / 1e6) if value and value > 0 else "- MB/s"


def _span(seconds):
    minutes = int(round(seconds / 60.0))
    return "%d h %02d min" % divmod(minutes, 60) if minutes >= 60 else "%d min" % max(minutes, 1)


def _left(seconds):
    return "about %s left" % _span(seconds) if seconds is not None else "time left unknown"
