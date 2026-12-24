"""Start Progressarr: `python -m progressarr`.

Settings start from environment variables. Whatever is saved on the Settings page wins."""

import logging
import logging.handlers
import os
import signal
import sys
import threading

from . import __version__
from .core import Tracker
from .moves import MoveRecord
from .notify import sender
from .settings import Settings
from .web import serve

HELP = """Progressarr does not know where Radarr or Sonarr is yet.
Open its page and go to Settings, or start it with RADARR_URL and/or SONARR_URL
(for example http://radarr:7878) and, if the apps ask for one, RADARR_API_KEY and SONARR_API_KEY."""


def _number(name, default, lowest):
    try:
        return max(lowest, int(os.environ.get(name, default)))
    except ValueError:
        return default


def main():
    config_dir = os.environ.get("PROGRESSARR_CONFIG") or ("/config" if os.path.isdir("/config") else "config")
    port = _number("PROGRESSARR_PORT", 9797, 1)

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

    settings = Settings(config_dir=config_dir, info={
        "port": port, "config": config_dir or "", "timezone": os.environ.get("TZ", "")})
    clients = settings.clients()
    if not clients:
        log.info(HELP)

    tracker = Tracker(clients, config_dir=config_dir, notify=sender(settings))
    stop, wake = threading.Event(), threading.Event()
    moves = MoveRecord(config_dir)

    def loop():
        while not stop.is_set():
            tracker.poll()
            wake.wait(settings.poll_seconds)  # a save on the Settings page ends the wait early
            wake.clear()

    def record():
        # On its own thread: the first read of a long log takes a while.
        while not stop.is_set():
            moves.update(tracker.clients)
            stop.wait(60)

    threading.Thread(target=loop, name="poll", daemon=True).start()
    threading.Thread(target=record, name="moves", daemon=True).start()
    server = serve(tracker, port, log_file, settings=settings, on_change=wake.set, moves=moves)
    for name in ("SIGTERM", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: threading.Thread(target=server.shutdown).start())
    log.info("Progressarr %s is watching %s. Page: http://localhost:%d", __version__,
             " and ".join(c.name for c in clients) or "nothing yet", port)
    try:
        server.serve_forever()
    finally:
        stop.set()
        wake.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
