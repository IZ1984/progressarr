"""A kept record of films and shows that moved from one drive to another.

Radarr and Sonarr keep no history of these moves, only a log that is thrown away after
a few days. Progressarr reads the move lines out of that log and writes each finished
move into its own file, so the record stays. Because it reads the log, it also finds
moves made while Progressarr was switched off, and the ones still in the log from
before it was installed. Every request is a read (HTTP GET).
"""

import json
import logging
import os
import re
import threading
import time

from .core import ArrError, _folder_name, _paths, parse_time

LOGGERS = ("MoveMovieService", "MoveSeriesService")
STARTED = re.compile(r"^Moving .*? from '(.+)' to '(.+)'(?: \(\d+/\d+\))?$")
FINISHED = re.compile(r"^(.+?) moved successfully to (.+?)$")
FAILED = re.compile(r"^Unable to move \w+ from '(.+)' to '(.+?)'")
FIRST_PAGE = 10000  # reading the whole log, the first time
NEXT_PAGE = 1000  # catching up
MAX_PAGES = 100
GIVE_UP = 24 * 3600  # a move that started this long ago and never reported back
KEEP = 5000


def _clean(path):
    return path.rstrip("/\\")


def _root(path):
    """The library folder a title sits in. One per drive on a normal set-up."""
    path = _clean(path)
    return _paths(path).dirname(path)


class MoveRecord:
    def __init__(self, config_dir=None, clock=time.time):
        self.clock = clock
        self.log = logging.getLogger("progressarr")
        self._path = os.path.join(config_dir, "moves.json") if config_dir else None
        self._lock = threading.Lock()
        self._moves = []  # newest first
        self._seen = {}  # app address -> last log line read
        self._open = {}  # app address -> {new folder: move that has started}
        self._errors = {}  # app name -> why its log could not be read
        self._checked = None
        self._load()

    # ---------------------------------------------------------------- reading

    def update(self, clients):
        """Read what each app has logged since last time. Never raises."""
        errors = {}
        for client in list(clients):
            try:
                self._read(client)
            except ArrError as error:
                errors[client.name] = str(error)
            except Exception:
                self.log.exception("could not read the move lines from %s", client.name)
                errors[client.name] = "unexpected error, see the log"
        with self._lock:
            self._errors = errors
            self._checked = self.clock()

    def _new_lines(self, client, since):
        """Log lines newer than `since`, oldest first, and the newest line number."""
        lines, newest = {}, None
        size = NEXT_PAGE if since else FIRST_PAGE
        for page in range(1, MAX_PAGES + 1):
            answer = client.get("/api/v3/log", {"page": page, "pageSize": size,
                                                "sortKey": "time", "sortDirection": "descending"})
            records = answer.get("records") or []
            if records and newest is None:
                newest = max(r.get("id") or 0 for r in records)
                if since and newest < since:
                    return self._new_lines(client, 0)  # the app's log was emptied and started again
            for record in records:
                if (record.get("id") or 0) > since and record.get("logger") in LOGGERS:
                    lines[record["id"]] = record
            if len(records) < size or any((r.get("id") or 0) <= since for r in records):
                break
        return [lines[number] for number in sorted(lines)], newest

    def _read(self, client):
        source = client.url
        lines, newest = self._new_lines(client, self._seen.get(source, 0))
        open_moves = dict(self._open.get(source, {}))
        found = []
        for line in lines:
            message = line.get("message") or ""
            when = parse_time(line.get("time"))
            if when is None:
                continue
            started, finished, failed = STARTED.match(message), FINISHED.match(message), FAILED.match(message)
            if started:
                old, new = _clean(started.group(1)), _clean(started.group(2))
                if _root(old) != _root(new):  # a rename on the same drive is not a move
                    open_moves[new] = {"from": old, "started": when}
            elif finished:
                new = _clean(finished.group(2))
                begun = open_moves.pop(new, None)
                if begun:
                    found.append(self._entry(client, finished.group(1), begun, new, when, True))
            elif failed:
                old, new = _clean(failed.group(1)), _clean(failed.group(2))
                begun = open_moves.pop(new, None)
                if begun:
                    found.append(self._entry(client, "", begun, new, when, False))
        for new, begun in list(open_moves.items()):
            if self.clock() - begun["started"] > GIVE_UP:
                del open_moves[new]
                found.append(self._entry(client, "", begun, new, None, False))
        if found:
            self._add_details(client, found)
        with self._lock:
            have = {(m["app"], m["to_path"], m["started"]) for m in self._moves}
            added = [m for m in found if (m["app"], m["to_path"], m["started"]) not in have]
            self._moves = sorted(added + self._moves, key=lambda m: m["ended"] or m["started"], reverse=True)[:KEEP]
            changed = bool(added) or open_moves != self._open.get(source, {}) or newest != self._seen.get(source)
            self._open[source] = open_moves
            if newest is not None:
                self._seen[source] = newest
        for move in added:
            self.log.info("%s | %s | %s | %s to %s", client.name,
                          "MOVE RECORDED" if move["ok"] else "MOVE NOT FINISHED",
                          move["title"], move["from"], move["to"])
        if changed:
            self._save()

    def _entry(self, client, title, begun, new, ended, ok):
        return {"app": client.name, "kind": client.kind, "title": title or _paths(new).basename(new),
                "from": _folder_name(begun["from"]), "to": _folder_name(new),
                "from_path": begun["from"], "to_path": new, "started": begun["started"], "ended": ended,
                "seconds": max(0, ended - begun["started"]) if ended else None, "size": 0, "ok": ok}

    def _add_details(self, client, found):
        """Add the year and the size on disk, when the app still has the title."""
        try:
            titles = client.get("/api/v3/%s" % ("movie" if client.kind == "radarr" else "series")) or []
            by_path = {_clean(t.get("path") or ""): t for t in titles}
        except (ArrError, AttributeError):
            return
        for move in found:
            title = by_path.get(move["to_path"] if move["ok"] else move["from_path"])
            if not title:
                continue
            name = title.get("title") or move["title"]
            if client.kind == "radarr" and title.get("year"):
                name += " (%s)" % title["year"]
            move["title"] = name
            size = title.get("sizeOnDisk") or (title.get("statistics") or {}).get("sizeOnDisk")
            move["size"] = int(size or 0)

    # ----------------------------------------------------------------- output

    def public(self):
        with self._lock:
            return {"ok": True, "moves": list(self._moves), "checked": self._checked,
                    "errors": ["%s" % message for message in self._errors.values()]}

    # ------------------------------------------------------------------- file

    def _load(self):
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            self._moves, self._seen, self._open = data["moves"], data["seen"], data["open"]
        except (TypeError, KeyError):
            pass
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            # keep the unreadable file: it is the only copy of the older moves
            try:
                os.replace(self._path, self._path + ".damaged")
            except OSError:
                pass
            self.log.warning("could not read the move record, kept it as moves.json.damaged: %s", error)

    def _save(self):
        if not self._path:
            return
        with self._lock:
            data = {"moves": self._moves, "seen": self._seen, "open": self._open}
            try:
                with open(self._path + ".tmp", "w", encoding="utf-8") as handle:
                    json.dump(data, handle)
                os.replace(self._path + ".tmp", self._path)
            except OSError as error:
                self.log.warning("could not save the move record: %s", error)
