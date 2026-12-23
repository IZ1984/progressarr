"""Phone messages: a plain-text POST to the address typed on the Settings page (ntfy style)."""

import logging
import threading
import urllib.error
import urllib.request

from . import __version__

log = logging.getLogger("progressarr")


def send(url, title, message, timeout=10):
    """Send one message now. Returns (ok, what happened)."""
    request = urllib.request.Request(url, data=message.encode("utf-8"), method="POST", headers={
        "Content-Type": "text/plain; charset=utf-8", "User-Agent": "Progressarr/" + __version__,
        "Title": title.encode("ascii", "replace").decode("ascii"),
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(1000)
    except urllib.error.HTTPError as error:
        return False, "That address answered with error %d" % error.code
    except (urllib.error.URLError, OSError, ValueError) as error:
        return False, "Could not reach that address: %s" % getattr(error, "reason", error)
    return True, "Sent. Check your phone."


def sender(settings):
    """A notify function that does nothing until an address is set, and never holds up a poll."""
    def notify(title, message):
        url = settings.notify_url
        if not url:
            return

        def go():
            ok, what = send(url, title, message)
            if not ok:
                log.warning("phone message not sent: %s", what)

        threading.Thread(target=go, daemon=True).start()

    return notify
