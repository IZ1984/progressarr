"""Tests for the Settings page: what is saved, what is kept secret, and the live switch."""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from progressarr.core import ArrClient, Tracker  # noqa: E402
from progressarr.settings import Settings, SettingsError, clean_url  # noqa: E402
from progressarr.web import serve  # noqa: E402

ENV = {"RADARR_URL": "http://radarr:7878/", "RADARR_API_KEY": "envkey123", "POLL_SECONDS": "20"}
SECRET = "typedsecretkey456"


def pretend_app(test, app_name="Radarr", key=None):
    """A tiny server that answers like Radarr or Sonarr. Returns its address and the keys it was sent."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("X-Api-Key"))
            if self.path.startswith("/initialize.json"):
                status, body = 200, {"apiKey": "itsownkey", "version": "9.9"}
            elif key is not None and self.headers.get("X-Api-Key") != key:
                status, body = 401, {}
            else:
                status, body = 200, {"appName": app_name, "version": "9.9"}
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return "http://127.0.0.1:%d" % server.server_address[1], seen


class AddressTests(unittest.TestCase):
    def test_good_addresses_are_tidied(self):
        self.assertEqual(clean_url(" http://nas:7878/ "), ("http://nas:7878", ""))
        self.assertEqual(clean_url("https://example.org/radarr/"), ("https://example.org/radarr", ""))
        self.assertEqual(clean_url(""), ("", ""))

    def test_bad_addresses_are_refused_with_a_reason(self):
        for bad in ("nas:7878", "ftp://nas/", "http://", "http://user:pw@nas:7878", "http://nas:7878/?a=1",
                    "http://nas:7878/#x", "http://nas:port", "http://na s:7878", "file:///etc/passwd"):
            url, problem = clean_url(bad)
            self.assertEqual(url, "", bad)
            self.assertTrue(problem, bad)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)

    def make(self, env=ENV):
        return Settings(env=env, config_dir=self.folder.name)

    def app(self, settings, kind):
        return [a for a in settings.public()["apps"] if a["kind"] == kind][0]

    def test_the_container_settings_are_the_starting_values(self):
        settings = self.make()
        self.assertEqual(settings.poll_seconds, 20)
        self.assertEqual(self.app(settings, "radarr"), {"kind": "radarr", "name": "Radarr", "url": "http://radarr:7878", "key": "container"})
        self.assertEqual(self.app(settings, "sonarr")["key"], "none")
        self.assertFalse(settings.public()["saved"])
        self.assertEqual([(c.kind, c.url, c._given) for c in settings.clients()], [("radarr", "http://radarr:7878", "envkey123")])

    def test_what_is_saved_wins_and_survives_a_restart(self):
        settings = self.make()
        kept = settings.update({"poll_seconds": 30, "radarr": {"url": "http://radarr:7878"},
                                "sonarr": {"url": "http://sonarr:8989/", "api_key": SECRET}})
        self.assertTrue(kept)
        again = self.make()  # the same folder, as after a restart
        self.assertEqual(again.poll_seconds, 30)
        self.assertTrue(again.public()["saved"])
        self.assertEqual([(c.kind, c.url, c._given) for c in again.clients()],
                         [("radarr", "http://radarr:7878", "envkey123"), ("sonarr", "http://sonarr:8989", SECRET)])
        self.assertEqual(self.app(again, "sonarr")["key"], "saved")

    def test_an_address_can_be_switched_off(self):
        settings = self.make()
        settings.update({"radarr": {"url": ""}})
        self.assertEqual(self.make().clients(), [])

    def test_a_key_is_never_given_back(self):
        settings = self.make()
        settings.update({"sonarr": {"url": "http://sonarr:8989", "api_key": SECRET}})
        text = json.dumps(settings.public())
        self.assertNotIn(SECRET, text)
        self.assertNotIn("envkey123", text)

    def test_an_empty_key_box_keeps_the_saved_key(self):
        settings = self.make()
        settings.update({"sonarr": {"url": "http://sonarr:8989", "api_key": SECRET}})
        settings.update({"sonarr": {"url": "http://sonarr:8989/sonarr", "api_key": ""}})  # same machine and port
        self.assertEqual(settings.clients()[1]._given, SECRET)

    def test_a_saved_key_does_not_follow_the_address_to_another_machine(self):
        settings = self.make()
        settings.update({"sonarr": {"url": "http://sonarr:8989", "api_key": SECRET}})
        settings.update({"sonarr": {"url": "http://somewhere-else:8989"}, "radarr": {"url": "http://radarr:9999"}})
        self.assertEqual([c._given for c in settings.clients()], ["", ""])
        self.assertEqual(self.app(settings, "sonarr")["key"], "auto")
        with open(os.path.join(self.folder.name, "settings.json"), encoding="utf-8") as handle:
            self.assertNotIn(SECRET, handle.read())

    def test_forget_the_saved_key(self):
        settings = self.make()
        settings.update({"sonarr": {"url": "http://sonarr:8989", "api_key": SECRET}})
        settings.update({"sonarr": {"url": "http://sonarr:8989", "forget_key": True}})
        self.assertEqual(self.app(settings, "sonarr")["key"], "auto")

    def test_bad_values_are_refused_and_nothing_changes(self):
        settings = self.make()
        with self.assertRaises(SettingsError) as caught:
            settings.update({"poll_seconds": 2, "radarr": {"url": "radarr:7878"}, "sonarr": {"api_key": SECRET}})
        self.assertEqual(sorted(caught.exception.errors), ["poll_seconds", "radarr.url", "sonarr.url"])
        self.assertFalse(settings.public()["saved"])
        self.assertFalse(os.path.exists(os.path.join(self.folder.name, "settings.json")))

    def test_reset_goes_back_to_the_container_settings(self):
        settings = self.make()
        settings.update({"poll_seconds": 60, "radarr": {"url": ""}})
        settings.reset()
        self.assertEqual((settings.poll_seconds, len(settings.clients())), (20, 1))
        self.assertFalse(os.path.exists(os.path.join(self.folder.name, "settings.json")))

    def test_locked_settings_cannot_be_changed(self):
        settings = self.make(dict(ENV, PROGRESSARR_LOCK_SETTINGS="true"))
        for change in (lambda: settings.update({"poll_seconds": 30}), settings.reset):
            with self.assertRaises(SettingsError) as caught:
                change()
            self.assertTrue(caught.exception.locked)
        self.assertEqual(settings.poll_seconds, 20)

    def test_a_damaged_file_is_ignored(self):
        with open(os.path.join(self.folder.name, "settings.json"), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual(self.make().poll_seconds, 20)
        with open(os.path.join(self.folder.name, "settings.json"), "w", encoding="utf-8") as handle:
            json.dump({"poll_seconds": "soon", "radarr": {"url": "javascript:alert(1)", "api_key": 5}, "sonarr": "x"}, handle)
        settings = self.make()
        self.assertEqual((settings.poll_seconds, settings.clients()), (20, []))

    def test_without_a_folder_it_still_works_but_says_it_is_not_kept(self):
        settings = Settings(env=ENV, config_dir=None)
        self.assertFalse(settings.update({"poll_seconds": 30}))
        self.assertEqual(settings.poll_seconds, 30)
        self.assertFalse(settings.public()["kept"])


class TestConnectionTests(unittest.TestCase):
    def test_a_good_address_connects_and_reads_the_key_itself(self):
        url, seen = pretend_app(self, "Radarr", key="itsownkey")
        answer = Settings(env={}).test({"kind": "radarr", "url": url})
        self.assertEqual(answer, {"ok": True, "message": "Connected to Radarr 9.9"})
        self.assertEqual(seen, [None, "itsownkey"])

    def test_the_wrong_app_is_spotted(self):
        url, _ = pretend_app(self, "Sonarr")
        answer = Settings(env={}).test({"kind": "radarr", "url": url, "api_key": "k"})
        self.assertEqual(answer, {"ok": False, "message": "That address is Sonarr, not Radarr."})

    def test_a_wrong_key_and_a_dead_address_are_reported(self):
        url, _ = pretend_app(self, "Radarr", key="right")
        self.assertIn("refused the API key", Settings(env={}).test({"kind": "radarr", "url": url, "api_key": "wrong"})["message"])
        self.assertFalse(Settings(env={}).test({"kind": "radarr", "url": "http://127.0.0.1:9"})["ok"])
        self.assertFalse(Settings(env={}).test({"kind": "radarr", "url": "nonsense"})["ok"])
        self.assertFalse(Settings(env={}).test({"kind": "plex", "url": url})["ok"])

    def test_the_saved_key_is_only_tried_on_its_own_machine(self):
        home, seen_home = pretend_app(self, "Radarr")
        other, seen_other = pretend_app(self, "Radarr")
        settings = Settings(env={})
        settings.update({"radarr": {"url": home, "api_key": SECRET}})
        settings.test({"kind": "radarr", "url": home})
        settings.test({"kind": "radarr", "url": other})
        self.assertEqual(seen_home, [SECRET])
        self.assertNotIn(SECRET, seen_other)


class SwitchTests(unittest.TestCase):
    def test_the_tracker_switches_apps_at_the_next_poll(self):
        radarr = ArrClient("radarr", "http://127.0.0.1:9", "k", timeout=1)
        sonarr = ArrClient("sonarr", "http://127.0.0.1:9", "k", timeout=1)
        tracker = Tracker([radarr, sonarr])
        tracker._items["Sonarr:q:abc"] = {"key": "Sonarr:q:abc", "state": "moving"}
        tracker._items["Radarr:q:def"] = {"key": "Radarr:q:def", "state": "moving"}
        tracker._waiting["Sonarr"] = [{"key": "Sonarr:q:xyz"}]

        tracker.set_clients([ArrClient("radarr", "http://127.0.0.1:9", "k", timeout=1)])
        self.assertEqual([a["name"] for a in tracker.snapshot()["apps"]], ["Radarr"])  # the page sees it at once
        self.assertEqual(tracker.clients, [radarr, sonarr])  # the running list changes at the next poll
        tracker._apply_pending()
        self.assertEqual(tracker.clients, [radarr])  # the unchanged app keeps its client
        self.assertEqual(list(tracker._items), ["Radarr:q:def"])
        self.assertEqual(tracker._waiting, {})
        self.assertEqual(tracker.snapshot()["recent"], [])  # nothing is reported as finished or failed

    def test_a_changed_address_starts_fresh(self):
        old = ArrClient("radarr", "http://127.0.0.1:9", "k", timeout=1)
        tracker = Tracker([old])
        tracker._items["Radarr:q:def"] = {"key": "Radarr:q:def", "state": "moving"}
        tracker.set_clients([ArrClient("radarr", "http://127.0.0.1:10", "k", timeout=1)])
        tracker._apply_pending()
        self.assertIsNot(tracker.clients[0], old)
        self.assertEqual(list(tracker._items), [])


class SettingsPageTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.settings = Settings(env=ENV, config_dir=self.folder.name, info={"port": 9797, "config": "/config", "timezone": "UTC"})
        self.tracker = Tracker(self.settings.clients())
        self.woken = []
        self.server = serve(self.tracker, 0, settings=self.settings, on_change=lambda: self.woken.append(1))
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def call(self, path, body=None, headers=None):
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        request = urllib.request.Request(self.base + path, data=data, headers=headers or {}, method="GET" if data is None else "POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as reply:
                return reply.status, reply.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    PAGE = {"X-Progressarr": "settings"}

    def test_the_page_has_a_settings_tab_and_the_boxes_start_empty_of_keys(self):
        _, page = self.call("/")
        self.assertIn('href="#settings"', page)
        self.assertIn('id="view-settings"', page)
        self.assertNotIn("envkey123", page)

    def test_reading_the_settings_never_shows_a_key(self):
        self.call("/api/settings", {"sonarr": {"url": "http://sonarr:8989", "api_key": SECRET}}, self.PAGE)
        status, body = self.call("/api/settings")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["container"], {"port": 9797, "config": "/config", "timezone": "UTC"})
        self.assertEqual([(a["kind"], a["key"]) for a in data["apps"]], [("radarr", "container"), ("sonarr", "saved")])
        self.assertNotIn(SECRET, body)
        self.assertNotIn("envkey123", body)

    def test_saving_from_the_page_switches_the_apps_and_the_speed(self):
        status, body = self.call("/api/settings", {"poll_seconds": 45, "sonarr": {"url": "http://sonarr:8989", "api_key": SECRET}}, self.PAGE)
        answer = json.loads(body)
        self.assertEqual((status, answer["ok"], answer["kept"]), (200, True, True))
        self.assertNotIn(SECRET, body)
        self.assertEqual(self.woken, [1])
        status_data = json.loads(self.call("/api/status")[1])
        self.assertEqual(status_data["poll_seconds"], 45)
        self.assertEqual([a["name"] for a in status_data["apps"]], ["Radarr", "Sonarr"])
        self.assertEqual(Settings(env=ENV, config_dir=self.folder.name).poll_seconds, 45)

    def test_another_website_cannot_save_test_or_reset(self):
        for path in ("/api/settings", "/api/settings/test", "/api/settings/reset"):
            for headers in ({}, {"X-Progressarr": "clear-finished"}):
                status, _ = self.call(path, {"poll_seconds": 45, "radarr": {"url": ""}}, headers)
                self.assertEqual(status, 403, path)
        self.assertEqual((self.settings.poll_seconds, len(self.settings.clients()), self.woken), (20, 1, []))

    def test_bad_values_come_back_with_reasons(self):
        status, body = self.call("/api/settings", {"poll_seconds": 1000, "radarr": {"url": "radarr"}}, self.PAGE)
        self.assertEqual(status, 400)
        self.assertEqual(sorted(json.loads(body)["errors"]), ["poll_seconds", "radarr.url"])
        self.assertEqual(self.call("/api/settings", b"{oops", self.PAGE)[0], 400)
        self.assertEqual(self.call("/api/settings", b"x" * 20000, self.PAGE)[0], 413)
        self.assertEqual(self.woken, [])

    def test_the_test_button_and_reset_work_from_the_page(self):
        url, _ = pretend_app(self, "Sonarr")
        status, body = self.call("/api/settings/test", {"kind": "sonarr", "url": url, "api_key": "k"}, self.PAGE)
        self.assertEqual((status, json.loads(body)), (200, {"ok": True, "message": "Connected to Sonarr 9.9"}))
        self.call("/api/settings", {"poll_seconds": 45}, self.PAGE)
        status, body = self.call("/api/settings/reset", {}, self.PAGE)
        self.assertEqual((status, json.loads(body)["settings"]["poll_seconds"]), (200, 20))

    def test_locked_settings_refuse_every_change(self):
        locked = Settings(env=dict(ENV, PROGRESSARR_LOCK_SETTINGS="1"), config_dir=self.folder.name)
        server = serve(self.tracker, 0, settings=locked)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % server.server_address[1]
        self.assertTrue(json.loads(self.call("/api/settings")[1])["locked"])
        for path in ("/api/settings", "/api/settings/test", "/api/settings/reset"):
            self.assertEqual(self.call(path, {"poll_seconds": 45}, self.PAGE)[0], 403, path)


if __name__ == "__main__":
    unittest.main()
