"""Start Progressarr: `python -m progressarr`. All settings come from environment variables."""

import logging
import logging.handlers
import os
import signal
import sys
import threading

from . import __version__
from .core import ArrClient, Tracker
from .web import serve

HELP = """Progressarr needs to know where Radarr and/or Sonarr are. Set at least one of:

  RADARR_URL       for example http://radarr:7878
  SONARR_URL       for example http://sonarr:8989

and their keys (Settings > General > API Key in each app):

  RADARR_API_KEY
  SONARR_API_KEY

Optional: PROGRESSARR_PORT (9797), POLL_SECONDS (15), PROGRESSARR_CONFIG (/config), TZ.
"""


def _number(name, default, lowest):
    try:
        return max(lowest, int(os.environ.get(name, default)))
    except ValueError:
        return default


def main():
    config_dir = os.environ.get("PROGRESSARR_CONFIG") or ("/config" if os.path.isdir("/config") else "config")
    port = _number("PROGRESSARR_PORT", 9797, 1)
    poll_seconds = _number("POLL_SECONDS", 15, 5)

    handlers = [logging.StreamHandler(sys.stdout)]
    log_file = None
    try:
        os.makedirs(os.path.join(config_dir, "logs"), exist_ok=True)
        log_file = os.path.join(config_dir, "logs", "progressarr.log")
        handlers.append(
            logging.handlers.RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
        )
    except OSError as error:
        print("Cannot write to %s (%s): logging to the screen only." % (config_dir, error))
        config_dir, log_file = None, None
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S", handlers=handlers)
    log = logging.getLogger("progressarr")

    clients = []
    for kind in ("radarr", "sonarr"):
        url = os.environ.get(kind.upper() + "_URL", "").strip()
        if url:
            clients.append(ArrClient(kind, url, os.environ.get(kind.upper() + "_API_KEY", "")))
    if not clients:
        print(HELP)
        return 2

    tracker = Tracker(clients, config_dir=config_dir)
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            tracker.poll()
            stop.wait(poll_seconds)

    threading.Thread(target=loop, name="poll", daemon=True).start()
    server = serve(tracker, port, log_file, poll_seconds)
    for name in ("SIGTERM", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: threading.Thread(target=server.shutdown).start())
    log.info("Progressarr %s is watching %s. Page: http://localhost:%d", __version__, " and ".join(c.name for c in clients), port)
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
