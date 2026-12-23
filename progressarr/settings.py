"""Progressarr's own settings: where Radarr and Sonarr are, and how often to ask them.

The environment variables the container was started with are the starting values.
Whatever is saved on the Settings page is written to settings.json in the config
folder and wins from then on, also after a restart.

API keys are never sent back to the page. A saved key belongs to the address it was
saved for: change the address to another machine and the key is dropped, so it can
never be sent somewhere it was not meant for.
"""

import json
import logging
import os
import threading
from urllib.parse import urlsplit

from . import notify
from .core import ArrClient, ArrError

KINDS = ("radarr", "sonarr")
POLL_MIN, POLL_MAX, POLL_DEFAULT = 5, 300, 15
LOW_MIN, LOW_MAX, LOW_DEFAULT = 1, 5000, 50  # GB free below which a drive shows red
LOCKED = "Settings are locked (PROGRESSARR_LOCK_SETTINGS). They can be read here but not changed."

log = logging.getLogger("progressarr")


class SettingsError(Exception):
    """What was typed cannot be saved. `errors` maps a field to a plain-language reason."""

    def __init__(self, errors, locked=False):
        Exception.__init__(self, "; ".join(errors.values()))
        self.errors = errors
        self.locked = locked


def clean_url(value):
    """Tidy an address. Returns (url, problem); url is "" when nothing was typed."""
    url = str(value or "").strip()
    if not url:
        return "", ""
    if len(url) > 300 or any(ord(c) < 33 or ord(c) == 127 for c in url):
        return "", "That address has spaces or odd characters in it."
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError when the port is not a number
    except ValueError:
        return "", "That is not a web address."
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "", "Start with http:// or https://, for example http://192.168.1.10:7878"
    if parts.username is not None or parts.password is not None:
        return "", "Leave the user name and password out of the address."
    if parts.query or parts.fragment:
        return "", "Leave out everything after a ? or #."
    return url.rstrip("/"), ""


def origin(url):
    """The machine and port an address points at, or None."""
    try:
        parts = urlsplit(url or "")
        if not parts.hostname:
            return None
        return parts.scheme.lower(), parts.hostname.lower(), parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        return None


def _clean_key(value):
    key = str(value or "").strip()
    if len(key) > 200 or any(ord(c) < 33 or ord(c) > 126 for c in key):
        return "", "That does not look like an API key."
    return key, ""


def _number(value, default, lowest, highest):
    try:
        return min(highest, max(lowest, int(str(value).strip())))
    except (TypeError, ValueError):
        return default


def _poll(value, default=POLL_DEFAULT):
    return _number(value, default, POLL_MIN, POLL_MAX)


class Settings:
    def __init__(self, env=None, config_dir=None, info=None):
        env = os.environ if env is None else env
        self._lock = threading.Lock()
        self._path = os.path.join(config_dir, "settings.json") if config_dir else None
        self._info = dict(info or {})
        self.locked = str(env.get("PROGRESSARR_LOCK_SETTINGS", "")).strip().lower() in ("1", "true", "yes", "on")
        url, problem = clean_url(env.get("NOTIFY_URL"))
        if problem:
            log.warning("NOTIFY_URL is not used: %s", problem)
        self._base = {"poll_seconds": _poll(env.get("POLL_SECONDS")), "notify_url": url,
                      "low_gb": _number(env.get("LOW_SPACE_GB"), LOW_DEFAULT, LOW_MIN, LOW_MAX)}
        for kind in KINDS:
            url, problem = clean_url(env.get(kind.upper() + "_URL"))
            if problem:
                log.warning("%s_URL is not used: %s", kind.upper(), problem)
            key, problem = _clean_key(env.get(kind.upper() + "_API_KEY"))
            if problem:
                log.warning("%s_API_KEY is not used: %s", kind.upper(), problem)
            self._base[kind] = {"url": url, "key": key}
        self._saved = self._load()

    # ------------------------------------------------------------------ reading

    def _load(self):
        """What was saved from the page, or None. A damaged file is ignored, not fatal."""
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (TypeError, OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        saved = {"poll_seconds": _poll(data.get("poll_seconds"), self._base["poll_seconds"]),
                 "low_gb": _number(data.get("low_gb"), self._base["low_gb"], LOW_MIN, LOW_MAX),
                 "notify_url": clean_url(data["notify_url"])[0] if "notify_url" in data else self._base["notify_url"]}
        for kind in KINDS:
            entry = data.get(kind) if isinstance(data.get(kind), dict) else {}
            url, _ = clean_url(entry.get("url"))
            key, _ = _clean_key(entry.get("api_key"))
            saved[kind] = {"url": url}
            if url and key:
                saved[kind]["api_key"] = key
        return saved

    def _app(self, kind):
        """(address, key, where the key comes from) in use for one app. Caller holds the lock."""
        base = self._base[kind]
        if self._saved is None:
            return base["url"], base["key"], "container" if base["key"] else "auto"
        entry = self._saved[kind]
        url = entry["url"]
        if entry.get("api_key"):
            return url, entry["api_key"], "saved"
        if url and base["key"] and origin(url) == origin(base["url"]):
            return url, base["key"], "container"
        return url, "", "auto"

    @property
    def poll_seconds(self):
        with self._lock:
            return (self._saved or self._base)["poll_seconds"]

    @property
    def low_gb(self):
        with self._lock:
            return (self._saved or self._base)["low_gb"]

    @property
    def notify_url(self):
        with self._lock:
            return (self._saved or self._base)["notify_url"]

    def clients(self):
        """One read-only client for each app that has an address."""
        with self._lock:
            apps = [(kind,) + self._app(kind) for kind in KINDS]
        return [ArrClient(kind, url, key) for kind, url, key, _ in apps if url]

    def public(self):
        """Everything the Settings page shows. Never a key: only where the key comes from."""
        with self._lock:
            apps = []
            for kind in KINDS:
                url, _, source = self._app(kind)
                apps.append({"kind": kind, "name": kind.capitalize(), "url": url, "key": source if url else "none"})
            return {
                "locked": self.locked,
                "kept": bool(self._path),
                "saved": self._saved is not None,
                "poll_seconds": (self._saved or self._base)["poll_seconds"],
                "poll_min": POLL_MIN,
                "poll_max": POLL_MAX,
                "low_gb": (self._saved or self._base)["low_gb"],
                "notify_url": (self._saved or self._base)["notify_url"],
                "apps": apps,
                "container": dict(self._info),
            }

    # ----------------------------------------------------------------- changing

    def update(self, payload):
        """Save what the page sent. Raises SettingsError with a reason for each bad field."""
        if self.locked:
            raise SettingsError({"": LOCKED}, locked=True)
        if not isinstance(payload, dict):
            raise SettingsError({"": "Nothing to save."})
        errors = {}
        with self._lock:
            current = self._saved or self._base
            new = {key: current[key] for key in ("poll_seconds", "low_gb", "notify_url")}
            if "low_gb" in payload:
                try:
                    low = int(str(payload["low_gb"]).strip())
                except (TypeError, ValueError):
                    low = None
                if low is None or not LOW_MIN <= low <= LOW_MAX:
                    errors["low_gb"] = "Use a whole number from %d to %d." % (LOW_MIN, LOW_MAX)
                else:
                    new["low_gb"] = low
            if "notify_url" in payload:
                url, problem = clean_url(payload["notify_url"])
                if problem:
                    errors["notify_url"] = problem
                else:
                    new["notify_url"] = url
            if "poll_seconds" in payload:
                try:
                    seconds = int(str(payload["poll_seconds"]).strip())
                except (TypeError, ValueError):
                    seconds = None
                if seconds is None or not POLL_MIN <= seconds <= POLL_MAX:
                    errors["poll_seconds"] = "Use a whole number from %d to %d." % (POLL_MIN, POLL_MAX)
                else:
                    new["poll_seconds"] = seconds
            for kind in KINDS:
                entry = payload.get(kind) if isinstance(payload.get(kind), dict) else {}
                now_url, _, _ = self._app(kind)
                url, problem = clean_url(entry["url"]) if "url" in entry else (now_url, "")
                if problem:
                    errors[kind + ".url"] = problem
                typed, problem = _clean_key(entry.get("api_key"))
                if problem:
                    errors[kind + ".api_key"] = problem
                elif typed and not url and kind + ".url" not in errors:
                    errors[kind + ".url"] = "Type %s's address as well." % kind.capitalize()
                kept_key = ((self._saved or {}).get(kind) or {}).get("api_key", "")
                if typed:
                    key = typed
                elif entry.get("forget_key") or not url or origin(url) != origin(now_url):
                    key = ""  # a saved key never follows the address to another machine
                else:
                    key = kept_key
                new[kind] = {"url": url}
                if key:
                    new[kind]["api_key"] = key
            if errors:
                raise SettingsError(errors)
            self._saved = new
            kept = self._write()
            summary = ", ".join("%s %s" % (k.capitalize(), new[k]["url"] or "off") for k in KINDS)
        log.info("Settings saved from the page: %s, checking every %d s%s", summary, new["poll_seconds"],
                 "" if kept else " (NOT kept after a restart: the config folder cannot be written)")
        return kept

    def reset(self):
        """Forget what was saved and go back to what the container was started with."""
        if self.locked:
            raise SettingsError({"": LOCKED}, locked=True)
        with self._lock:
            self._saved = None
            try:
                os.remove(self._path)
            except (TypeError, OSError):
                pass
        log.info("Saved settings removed from the page: back to the container's own settings")

    def _write(self):
        if not self._path:
            return False
        try:
            with open(self._path + ".tmp", "w", encoding="utf-8") as handle:
                json.dump(self._saved, handle, indent=2)
            try:
                os.chmod(self._path + ".tmp", 0o600)  # it can hold API keys
            except OSError:
                pass
            os.replace(self._path + ".tmp", self._path)
            return True
        except OSError as error:
            log.warning("could not save settings: %s", error)
            return False

    # ------------------------------------------------------------------ testing

    def test_notify(self, payload):
        """Send one test message to the address in the box."""
        url, problem = clean_url(payload.get("notify_url") if isinstance(payload, dict) else "")
        if problem or not url:
            return {"ok": False, "message": problem or "Type the address first."}
        ok, message = notify.send(url, "Progressarr test", "Phone messages are working.", timeout=8)
        return {"ok": ok, "message": message}

    def test(self, payload):
        """Try an address (and key) before saving it. Returns {"ok": bool, "message": str}."""
        if not isinstance(payload, dict) or payload.get("kind") not in KINDS:
            return {"ok": False, "message": "Nothing to test."}
        kind = payload["kind"]
        name = kind.capitalize()
        url, problem = clean_url(payload.get("url"))
        if problem or not url:
            return {"ok": False, "message": problem or "Type the address first."}
        key, problem = _clean_key(payload.get("api_key"))
        if problem:
            return {"ok": False, "message": problem}
        if not key and not payload.get("forget_key"):
            with self._lock:
                now_url, now_key, _ = self._app(kind)
            if origin(url) == origin(now_url):
                key = now_key
        try:
            status = ArrClient(kind, url, key, timeout=8).get("/api/v3/system/status")
        except ArrError as error:
            text = str(error)
            return {"ok": False, "message": text[:1].upper() + text[1:]}
        if not isinstance(status, dict):
            return {"ok": False, "message": "That address did not answer like %s." % name}
        app = str(status.get("appName") or "")[:40]
        if app and app.lower() != kind:
            return {"ok": False, "message": "That address is %s, not %s." % (app, name)}
        return {"ok": True, "message": ("Connected to %s %s" % (name, str(status.get("version") or "")[:40])).strip()}
