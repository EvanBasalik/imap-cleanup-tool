"""Tests for the web API. Skipped unless the [web] extra (+httpx) is installed."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import httpx  # noqa: F401  (required by fastapi TestClient)
    from fastapi.testclient import TestClient

    from imap_cleanup_tool import llm, notifications, profiles, scheduler
    from imap_cleanup_tool.webapp import create_app
    _HAVE_WEB = True
except Exception:  # pragma: no cover - depends on optional deps
    _HAVE_WEB = False

_RULE = {"type": "condition", "field": "sender",
         "operator": "contains", "value": "amazon.com"}


@unittest.skipUnless(_HAVE_WEB, "web extra (fastapi + httpx) not installed")
class WebApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(create_app())

    def setUp(self):
        # never read the user's real saved Exclude list (ui_state.json)
        from imap_cleanup_tool import webapp
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(webapp.scheduler, "config_dir",
                                    return_value=Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_meta(self):
        data = self.client.get("/api/meta").json()
        names = [p["name"] for p in data["providers"]]
        self.assertIn("Gmail", names)
        self.assertGreater(len(names), 20)        # loaded from providers.json
        self.assertIn("date", data["operators"])
        # The Microsoft providers are flagged password-deprecated (modern auth only)
        # so the UI hides the password field and points to OAuth sign-in.
        ms = next(p for p in data["providers"]
                  if p.get("oauth_provider") == "microsoft")
        self.assertTrue(ms.get("pass_deprecated"))
        # Exactly one Microsoft IMAP preset (the two old Outlook/Hotmail rows merged).
        self.assertEqual(sum(1 for p in data["providers"]
                             if p.get("oauth_provider") == "microsoft"), 1)

    def test_index_served(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("IMAP Cleanup Tool", r.text)

    def test_validate_rule_ok(self):
        r = self.client.post("/api/validate-rule", json={"tree": _RULE})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["search"], 'FROM "amazon.com"')

    def test_validate_rule_rejects_empty_group(self):
        r = self.client.post("/api/validate-rule",
                             json={"tree": {"type": "group", "op": "AND",
                                            "children": []}})
        self.assertEqual(r.status_code, 400)

    def test_run_without_session_is_rejected(self):
        r = self.client.post("/api/run", json={
            "sid": "does-not-exist", "match_mode": "rule", "rule_tree": _RULE})
        self.assertEqual(r.status_code, 440)

    def test_log_without_session_is_rejected(self):
        self.assertEqual(self.client.get("/api/log/nope").status_code, 440)

    def test_reaper_keeps_profile_session_dormant(self):
        from imap_cleanup_tool import webapp

        old = webapp.time.monotonic() - webapp.SESSION_IDLE_LIMIT - 5
        prof = webapp.Session("sid-dorm", mock.Mock(), "h", 993, "u@x.com")
        prof.reconnect = mock.Mock()
        plain = webapp.Session("sid-plain", mock.Mock(), "h", 993, "u@x.com")
        busy = webapp.Session("sid-busy", mock.Mock(), "h", 993, "u@x.com")
        for s in (prof, plain, busy):
            s.last_seen = old
        sessions = {s.sid: s for s in (prof, plain, busy)}
        with mock.patch.dict(webapp._SESSIONS, sessions, clear=True):
            with busy.lock:
                for sid, s in list(sessions.items()):
                    webapp.reap_session(sid, s, webapp.time.monotonic())
            self.assertIn("sid-dorm", webapp._SESSIONS)
            self.assertTrue(prof.dormant)           # closed, not dropped
            self.assertNotIn("sid-plain", webapp._SESSIONS)
            self.assertIn("sid-busy", webapp._SESSIONS)   # a job holds the lock
            self.assertFalse(busy.dormant)

    def test_dormant_session_reconnects_on_next_call(self):
        from imap_cleanup_tool import webapp

        sess = webapp.Session("sid-wake", mock.Mock(), "h", 993, "u@x.com")
        sess.reconnect = webapp.profile_reconnect("Main", "pw")
        sess.dormant = True
        fresh = mock.Mock()
        fresh.list.return_value = ("OK", [])
        with mock.patch.dict(webapp._SESSIONS, {"sid-wake": sess}):
            with mock.patch.object(webapp, "open_profile_conn",
                                   return_value=(fresh, {})) as opener:
                self.client.post("/api/refresh-folders", json={"sid": "sid-wake"})
        opener.assert_called_once_with("Main", "pw")
        self.assertIs(sess.conn, fresh)
        self.assertTrue(any("Reconnected" in line for line in sess.log))

    def test_ensure_conn_replaces_dead_connection(self):
        from imap_cleanup_tool import webapp

        dead = mock.Mock()
        dead.noop.side_effect = OSError("10054 forcibly closed")
        sess = webapp.Session("sid-dead", dead, "h", 993, "u@x.com")
        fresh = mock.Mock()
        with mock.patch.object(webapp, "open_profile_conn",
                               return_value=(fresh, {})):
            webapp.ensure_conn(sess)               # no saved login: untouched
            self.assertIs(sess.conn, dead)
            sess.reconnect = webapp.profile_reconnect("Main")
            webapp.ensure_conn(sess)
        self.assertIs(sess.conn, fresh)

    def test_with_reconnect_retries_once_after_drop(self):
        from imap_cleanup_tool import webapp

        sess = webapp.Session("sid-retry", mock.Mock(), "h", 993, "u@x.com")
        fresh = mock.Mock()
        sess.reconnect = mock.Mock(return_value=fresh)
        seen = []

        def step():
            seen.append(sess.conn)
            if len(seen) == 1:
                raise webapp.core.imaplib.IMAP4.abort(
                    "command: EXAMINE => Connection closed.")
            return 7

        self.assertEqual(webapp.with_reconnect(sess, step), 7)
        self.assertIs(seen[1], fresh)
        sess.reconnect = None                      # no login: error goes up
        with self.assertRaises(OSError):
            webapp.with_reconnect(sess, mock.Mock(side_effect=OSError("x")))

    def test_password_connect_can_reconnect(self):
        from imap_cleanup_tool import webapp

        with mock.patch.object(webapp.core, "connect",
                               return_value=mock.Mock()) as login:
            with mock.patch.object(webapp, "_folder_dicts", return_value=[]):
                r = self.client.post("/api/connect", json={
                    "host": "h", "port": 993, "user": "u@x.com",
                    "password": "pw"})
            sess = webapp._SESSIONS.pop(r.json()["sid"])
            sess.reconnect()
        self.assertEqual(login.call_count, 2)
        self.assertEqual(login.call_args[0][:4], ("h", 993, "u@x.com", "pw"))

    def test_spam_flag_handles_disconnected_mailbox(self):
        from imap_cleanup_tool import webapp

        conn = mock.Mock()
        conn.list.side_effect = ConnectionResetError(
            "[WinError 10054] An existing connection was forcibly closed")
        sess = webapp.Session("sid-spam-reset", conn, "imap.x.com", 993, "u@x.com")
        with mock.patch.dict(webapp._SESSIONS, {"sid-spam-reset": sess}):
            with mock.patch.object(webapp.core, "flag_senders_as_spam") as move:
                r = self.client.post("/api/spam-flag", json={
                    "sid": sess.sid, "addresses": ["spam@x.com"], "mode": "move"})
        self.assertEqual(r.status_code, 502)
        self.assertIn("reconnects automatically", r.json()["detail"])
        move.assert_not_called()

    def test_spam_flag_move_keeps_success_response(self):
        from imap_cleanup_tool import webapp

        sess = webapp.Session("sid-spam-move", mock.Mock(), "imap.x.com", 993,
                              "u@x.com")
        with mock.patch.dict(webapp._SESSIONS, {"sid-spam-move": sess}):
            with mock.patch.object(webapp.core, "special_folder", return_value="Junk"):
                with mock.patch.object(webapp.core, "flag_senders_as_spam",
                                       return_value=(3, {"spam@x.com"})) as move:
                    with mock.patch.object(webapp.core, "process_folder") as delete:
                        r = self.client.post("/api/spam-flag", json={
                            "sid": sess.sid, "addresses": ["spam@x.com"],
                            "mode": "move"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["moved"], 3)
        self.assertEqual(r.json()["deleted"], 0)
        self.assertIsNone(move.call_args.kwargs["per_sender"])
        delete.assert_not_called()

    def test_spam_delete_mail_ignores_exclude_and_spam(self):
        from imap_cleanup_tool import webapp

        sess = webapp.Session("sid-spam-trash", mock.Mock(), "imap.x.com", 993,
                              "u@x.com")
        addrs = ["news@uncc.edu", "promo@x.com"]
        with mock.patch.dict(webapp._SESSIONS, {sess.sid: sess}), \
                mock.patch.object(webapp.core, "special_folder",
                                  return_value="Junk") as junk, \
                mock.patch.object(webapp.core, "flag_senders_as_spam",
                                  return_value=(1, {"promo@x.com"})) as flag, \
                mock.patch.object(webapp.core, "process_folder",
                                  return_value=4) as delete:
            trash = self.client.post("/api/spam-flag", json={
                "sid": sess.sid, "addresses": addrs, "mode": "trash",
                "exclude": "uncc.edu"})
            self.assertEqual(trash.status_code, 200)
            self.assertEqual(trash.json()["deleted"], 4)
            junk.assert_not_called()
            flag.assert_not_called()
            self.assertEqual(delete.call_args.kwargs["addresses"], set(addrs))
            # Flag as spam skips the excluded sender
            spam = self.client.post("/api/spam-flag", json={
                "sid": sess.sid, "addresses": addrs, "mode": "delete",
                "exclude": "uncc.edu"})
        self.assertEqual(spam.json()["excluded"], 1)
        self.assertEqual(flag.call_args.args[2], {"promo@x.com"})

    def test_spam_count_compares_live_mail_with_report(self):
        from imap_cleanup_tool import spamstore, webapp

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sess = webapp.Session("sid-spam-count", mock.Mock(), "imap.x.com", 993,
                              "u@x.com")
        with mock.patch.object(spamstore, "db_path",
                               return_value=Path(tmp.name) / "spam.sqlite"), \
                mock.patch.dict(webapp._SESSIONS, {sess.sid: sess}), \
                mock.patch.object(webapp.core, "process_folder",
                                  return_value=0) as count:
            spamstore.record_from_report("u@x.com", {"senders": [
                {"sender": "coach@x.com", "flagged": True, "count": 3794},
                {"sender": "promo@x.com", "flagged": True, "count": 6}]})
            r = self.client.post("/api/spam-count", json={
                "sid": sess.sid, "addresses": ["coach@x.com", "promo@x.com"],
                "folders": ["INBOX"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["found"], 0)
        self.assertEqual(r.json()["reported"], 3800)
        # read-only: a dry-run count, nothing is deleted
        self.assertTrue(count.call_args.kwargs["dry_run"])
        self.assertTrue(count.call_args.kwargs["count_only"])

    def test_spam_delete_mail_reconnects_after_drop(self):
        from imap_cleanup_tool import webapp

        dead, fresh = mock.Mock(), mock.Mock()
        dead.noop.side_effect = ConnectionResetError("idle drop")
        fresh.noop.return_value = ("OK", [b""])
        sess = webapp.Session("sid-spam-drop", dead, "imap.x.com", 993, "u@x.com")
        sess.reconnect = mock.Mock(return_value=fresh)
        calls: list = []

        def fake_delete(conn, folder, **kwargs):
            calls.append(conn)
            if len(calls) == 1:
                kwargs["progress"]({"phase": "move", "index": 2, "total": 5})
                raise ConnectionResetError("[WinError 10054] reset")
            return 3

        with mock.patch.dict(webapp._SESSIONS, {sess.sid: sess}), \
                mock.patch.object(webapp.core, "process_folder",
                                  side_effect=fake_delete):
            r = self.client.post("/api/spam-flag", json={
                "sid": sess.sid, "addresses": ["news@x.com"], "mode": "trash"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["deleted"], 5)   # 2 before the drop + 3 after
        self.assertEqual(sess.reconnect.call_count, 2)
        self.assertEqual(len(calls), 2)

    def test_spam_flag_progress_shows_current_sender(self):
        from imap_cleanup_tool import webapp

        sess = webapp.Session("sid-spam-prog", mock.Mock(), "imap.x.com", 993,
                              "u@x.com")
        seen: dict = {}

        def fake_flag(*args, **kwargs):
            kwargs["progress"]({"phase": "report", "index": 1, "total": 1,
                                "sender": "spam@x.com", "moved": 0, "with_mail": 0})
            seen.update(self.client.get(
                "/api/spam-flag-progress/" + sess.sid).json())
            return 1, {"spam@x.com"}

        with mock.patch.dict(webapp._SESSIONS, {sess.sid: sess}):
            with mock.patch.object(webapp.core, "special_folder", return_value="Junk"):
                with mock.patch.object(webapp.core, "flag_senders_as_spam",
                                       side_effect=fake_flag):
                    r = self.client.post("/api/spam-flag", json={
                        "sid": sess.sid, "addresses": ["spam@x.com"],
                        "mode": "move"})
                    done = self.client.get("/api/spam-flag-progress/" + sess.sid).json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(seen["active"])
        self.assertEqual((seen["phase"], seen["sender"], seen["index"], seen["total"]),
                         ("report", "spam@x.com", 1, 1))
        self.assertIn("elapsed", seen)
        self.assertFalse(done["active"])
        self.assertEqual(done["moved"], 1)

    def test_browser_unsubscribe_starts_and_records_submission(self):
        from imap_cleanup_tool import webapp, unsubscribe_browser

        sess = webapp.Session("sid-browser", None, "imap.x.com", 993, "u@x.com")
        job = unsubscribe_browser.BrowserJob(sess.user)
        with mock.patch.dict(webapp._SESSIONS, {sess.sid: sess}):
            with mock.patch.object(unsubscribe_browser, "open_page", return_value=job) as opened:
                with mock.patch.object(webapp.spamstore, "mark_unsubscribed") as mark:
                    response = self.client.post("/api/unsubscribe-page", json={
                        "sid": sess.sid, "address": "news@x.com",
                        "url": "https://newsletter.example/unsubscribe",
                        "browser_control": True, "auto_submit": True})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["job_id"], job.id)
                    self.assertTrue(opened.call_args.args[3])
                    mark.assert_not_called()
                    opened.call_args.kwargs["on_confirmed"]()
                    self.assertEqual(mark.call_args.args[:3],
                                     (sess.user, "news@x.com", "browser"))

    def test_browser_unsubscribe_works_without_live_imap_session(self):
        from imap_cleanup_tool import webapp, unsubscribe_browser

        job = unsubscribe_browser.BrowserJob("u@x.com")
        with mock.patch.object(webapp.spamstore, "count", return_value=1):
            with mock.patch.object(unsubscribe_browser, "open_page", return_value=job):
                response = self.client.post("/api/unsubscribe-page", json={
                    "account": "u@x.com", "url": "https://newsletter.example/",
                    "browser_control": True})
                self.assertEqual(response.status_code, 200)
            with mock.patch.dict(unsubscribe_browser._JOBS, {job.id: job}):
                self.assertEqual(self.client.get(
                    f"/api/unsubscribe-page/-/{job.id}?account=u%40x.com").status_code, 200)
                self.assertEqual(self.client.get(
                    f"/api/unsubscribe-page/-/{job.id}?account=other%40x.com").status_code, 404)

    def test_browser_unsubscribe_requires_explicit_browser_control(self):
        from imap_cleanup_tool import webapp, unsubscribe_browser

        sess = webapp.Session("sid-browser-opt", None, "imap.x.com", 993, "u@x.com")
        with mock.patch.dict(webapp._SESSIONS, {sess.sid: sess}):
            with mock.patch.object(unsubscribe_browser, "open_page") as opened:
                response = self.client.post("/api/unsubscribe-page", json={
                    "sid": sess.sid, "url": "https://newsletter.example/",
                    "auto_submit": True})
                self.assertEqual(response.status_code, 400)
                opened.assert_not_called()

    def test_spam_unsubscribe_reports_progress(self):
        from imap_cleanup_tool import webapp, unsubscribe

        sess = webapp.Session("sid-unsub-progress", None, "imap.x.com", 993, "u@x.com")
        targets = [{"address": "news@x.com", "mailto": "", "oneclick": True,
                    "http": "https://x.com/u"}]
        seen = []

        def one_click(_url):
            seen.append(self.client.get(
                f"/api/spam-unsubscribe-progress/{sess.sid}").json())
            return True

        with mock.patch.dict(webapp._SESSIONS, {sess.sid: sess}), \
                mock.patch.object(webapp.spamstore, "unsub_targets", return_value=targets), \
                mock.patch.object(webapp.spamstore, "mark_unsubscribed"), \
                mock.patch.object(webapp.notifications, "has_active_profile",
                                  return_value=False), \
                mock.patch.object(unsubscribe, "http_one_click", side_effect=one_click):
            response = self.client.post("/api/spam-unsubscribe", json={
                "sid": sess.sid, "addresses": ["news@x.com"]})
            self.assertEqual(response.json()["unsubscribed"], ["news@x.com"])
            final = self.client.get(f"/api/spam-unsubscribe-progress/{sess.sid}").json()
        self.assertEqual((seen[0]["active"], seen[0]["index"], seen[0]["total"],
                          seen[0]["address"], seen[0]["step"]),
                         (True, 1, 1, "news@x.com", "Sending the one-click request"))
        self.assertEqual((final["active"], final["auto"], final["step"]),
                         (False, 1, "Done"))
        self.assertEqual(self.client.get(
            "/api/spam-unsubscribe-progress/other-sid").status_code, 440)

    def test_spam_unsubscribe_reports_smtp_login_failure(self):
        from imap_cleanup_tool import webapp, unsubscribe

        sess = webapp.Session("sid-unsub-smtp", None, "imap.x.com", 993, "u@x.com")
        targets = [{"address": "news@x.com", "mailto": "mailto:u@x.com", "oneclick": True,
                    "http": "https://x.com/u"}]
        error = webapp.notifications.NotifyError(
            "SMTP connection failed: (535, b'5.7.139 Authentication unsuccessful')")
        with mock.patch.dict(webapp._SESSIONS, {sess.sid: sess}), \
                mock.patch.object(webapp.spamstore, "unsub_targets", return_value=targets), \
                mock.patch.object(webapp.spamstore, "mark_unsubscribed"), \
                mock.patch.object(webapp.notifications, "has_active_profile",
                                  return_value=True), \
                mock.patch.object(webapp.notifications, "open_active_sender",
                                  side_effect=error), \
                mock.patch.object(unsubscribe, "http_one_click", return_value=True):
            body = self.client.post("/api/spam-unsubscribe", json={
                "sid": sess.sid, "addresses": ["news@x.com"]}).json()
        self.assertEqual(body["unsubscribed"], ["news@x.com"])
        self.assertEqual(body["emails_sent"], 0)
        self.assertIn("5.7.139", body["smtp_error"])
        self.assertIn("OAuth", body["smtp_error"])

    def test_spam_unsubscribe_skips_excluded_senders(self):
        from imap_cleanup_tool import webapp

        sess = webapp.Session("sid-unsub-excl", None, "imap.x.com", 993, "u@x.com")
        addrs = ["keep@a.com", "boss@work.com", "news@mail.bank.com"]
        exclude = "boss@work.com\n@bank.com\n# comment"
        with mock.patch.dict(webapp._SESSIONS, {sess.sid: sess}), \
                mock.patch.object(webapp.spamstore, "unsub_targets",
                                  return_value=[]) as targets, \
                mock.patch.object(webapp.spamstore, "done_addresses",
                                  return_value=[]), \
                mock.patch.object(webapp, "load_ui_state",
                                  return_value={"exclude": exclude}):
            pre = self.client.post("/api/spam-unsub-precheck", json={
                "sid": sess.sid, "addresses": addrs, "exclude": exclude}).json()
            # no "exclude" in the request: the saved Exclude box applies
            body = self.client.post("/api/spam-unsubscribe", json={
                "sid": sess.sid, "addresses": addrs}).json()
        self.assertEqual(pre["excluded"], 2)
        targets.assert_called_once_with("u@x.com", ["keep@a.com"])
        self.assertEqual((body["excluded"], body["requested"]), (2, 1))

    def test_browser_ai_help_needs_a_local_model(self):
        from imap_cleanup_tool import webapp, unsubscribe_browser

        sess = webapp.Session("sid-browser-ai", None, "imap.x.com", 993, "u@x.com")
        request = {"sid": sess.sid, "url": "https://newsletter.example/",
                   "browser_control": True, "auto_submit": True, "ai_model": "m"}
        job = unsubscribe_browser.BrowserJob(sess.user)
        with mock.patch.dict(webapp._SESSIONS, {sess.sid: sess}), \
                mock.patch.object(unsubscribe_browser, "open_page", return_value=job) as opened:
            with mock.patch.object(webapp.llm, "load_model",
                                   return_value={"model": "openai/gpt-4o-mini"}):
                response = self.client.post("/api/unsubscribe-page", json=request)
                self.assertEqual(response.status_code, 400)
                self.assertIn("local", response.json()["detail"])
                opened.assert_not_called()
            with mock.patch.object(webapp.llm, "load_model",
                                   return_value={"model": "ollama/llama3"}):
                response = self.client.post("/api/unsubscribe-page", json=request)
                self.assertEqual(response.status_code, 200)
                self.assertIsNotNone(opened.call_args.kwargs["chooser"])
            response = self.client.post("/api/unsubscribe-page", json={
                **request, "auto_submit": False})
            self.assertEqual(response.status_code, 400)

    def test_refresh_folders_without_session_is_rejected(self):
        r = self.client.post("/api/refresh-folders", json={"sid": "nope"})
        self.assertEqual(r.status_code, 440)

    def test_count_without_session_is_rejected(self):
        r = self.client.post("/api/count", json={
            "sid": "nope", "match_mode": "rule", "rule_tree": _RULE})
        self.assertEqual(r.status_code, 440)

    def test_adopt_profile_attaches_matching_profile(self):
        from imap_cleanup_tool import webapp
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                profiles.save_profile("mine", "imap.x.com", 993, "u@x.com", "pw")
                profiles.save_profile("other", "imap.y.com", 993, "v@y.com", "pw")
                sess = webapp.Session("sid-adopt", None, "imap.x.com", 993,
                                      "u@x.com")
                webapp._SESSIONS["sid-adopt"] = sess
                try:
                    # matching host+user -> adopted
                    r = self.client.post("/api/session/adopt-profile",
                                         json={"sid": "sid-adopt", "profile": "mine"})
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.json()["profile"], "mine")
                    self.assertEqual(sess.profile, "mine")
                    # different connection -> refused (409)
                    r2 = self.client.post("/api/session/adopt-profile",
                                          json={"sid": "sid-adopt", "profile": "other"})
                    self.assertEqual(r2.status_code, 409)
                    # unknown profile -> 404
                    r3 = self.client.post("/api/session/adopt-profile",
                                          json={"sid": "sid-adopt", "profile": "nope"})
                    self.assertEqual(r3.status_code, 404)
                finally:
                    webapp._SESSIONS.pop("sid-adopt", None)

    def test_adopt_profile_without_session_is_rejected(self):
        r = self.client.post("/api/session/adopt-profile",
                             json={"sid": "nope", "profile": "x"})
        self.assertEqual(r.status_code, 440)

    def test_deleting_connected_profile_detaches_session(self):
        from imap_cleanup_tool import webapp
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                profiles.save_profile("mine", "imap.x.com", 993, "u@x.com", "pw")
                sess = webapp.Session("sid-del", None, "imap.x.com", 993,
                                      "u@x.com")
                sess.profile = "mine"               # connected via this profile
                webapp._SESSIONS["sid-del"] = sess
                try:
                    r = self.client.delete("/api/profiles/mine")
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(sess.profile, "")   # detached on delete
                finally:
                    webapp._SESSIONS.pop("sid-del", None)

    def test_senders_csv_without_session_is_rejected(self):
        self.assertEqual(
            self.client.get("/api/senders.csv/nope").status_code, 440)

    def test_profiles_crud(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                self.assertEqual(
                    self.client.get("/api/profiles").json()["profiles"], [])
                r = self.client.post("/api/profiles", json={
                    "name": "p", "host": "h", "user": "u", "password": "pw"})
                self.assertEqual(r.status_code, 200)
                names = [p["name"]
                         for p in self.client.get("/api/profiles").json()["profiles"]]
                self.assertIn("p", names)
                loaded = self.client.post("/api/profiles/load",
                                          json={"name": "p"}).json()
                self.assertEqual(loaded["password"], "pw")
                self.client.delete("/api/profiles/p")
                self.assertEqual(
                    self.client.get("/api/profiles").json()["profiles"], [])

    def test_profile_save_provider_safeguard(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                # a built-in provider host without the matching provider -> 400
                bad = self.client.post("/api/profiles", json={
                    "name": "x", "host": "imap.gmail.com", "user": "u",
                    "provider": "Custom"})
                self.assertEqual(bad.status_code, 400)
                # same host with the Gmail provider selected -> allowed
                ok = self.client.post("/api/profiles", json={
                    "name": "g", "host": "imap.gmail.com", "user": "u",
                    "provider": "Gmail"})
                self.assertEqual(ok.status_code, 200)
                # a truly custom host -> allowed
                cust = self.client.post("/api/profiles", json={
                    "name": "c", "host": "imap.mycompany.local", "user": "u"})
                self.assertEqual(cust.status_code, 200)
                self.client.delete("/api/profiles/g")
                self.client.delete("/api/profiles/c")

    def test_job_requires_profile(self):
        r = self.client.post("/api/jobs", json={
            "name": "x", "match_mode": "rule", "rule_tree": _RULE})
        self.assertEqual(r.status_code, 400)

    def test_ui_state_round_trip_keeps_known_keys_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "config_dir",
                                   return_value=Path(tmp)):
                self.assertEqual(self.client.get("/api/ui-state").json(), {})
                self.client.post("/api/ui-state", json={"values": {
                    "exclude": "@charlotte.edu\nme@x.com", "bogus": "x"}})
                self.client.post("/api/ui-state", json={"values": {
                    "targets": "a@b.com"}})
                self.assertEqual(self.client.get("/api/ui-state").json(), {
                    "exclude": "@charlotte.edu\nme@x.com", "targets": "a@b.com"})

    def test_jobs_crud(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "config_dir",
                                   return_value=Path(tmp)), \
                 mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                # scheduled jobs connect via a non-encrypted profile
                self.client.post("/api/profiles", json={
                    "name": "prof1", "host": "imap.gmail.com",
                    "user": "u", "password": "pw", "provider": "Gmail"})
                save = self.client.post("/api/jobs", json={
                    "name": "t1", "profile": "prof1",
                    "match_mode": "rule", "rule_tree": _RULE,
                    "kind": "daily", "time": "03:00"})
                self.assertEqual(save.status_code, 200)
                # The OS command runs the job by name; details live in job.args.
                self.assertIn("--run-job", save.json()["command"])
                self.assertIn("t1", save.json()["command"])
                jobs = self.client.get("/api/jobs").json()["jobs"]
                t1 = next(j for j in jobs if j["label"] == "t1")
                jid = t1["name"]                       # unique id (label + suffix)
                self.assertTrue(jid.startswith("t1_"))
                self.assertIn("--profile", t1["args"])
                self.assertIn("prof1", t1["args"])
                self.assertIn("--rule", t1["args"])
                # the job's log can be fetched (empty until it runs)
                log = self.client.get(f"/api/jobs/{jid}/log")
                self.assertEqual(log.status_code, 200)
                self.assertEqual(log.json()["log"], "")
                self.client.delete(f"/api/jobs/{jid}")
                self.assertNotIn("t1", [j["label"]
                                        for j in self.client.get("/api/jobs").json()["jobs"]])
                # log endpoint for a missing job is a 404
                self.assertEqual(
                    self.client.get(f"/api/jobs/{jid}/log").status_code, 404)

    def test_jobs_carry_exclude_and_ai_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "config_dir",
                                   return_value=Path(tmp)), \
                 mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                self.client.post("/api/profiles", json={
                    "name": "prof1", "host": "imap.gmail.com",
                    "user": "u", "password": "pw", "provider": "Gmail"})
                common = {"profile": "prof1", "match_mode": "rule",
                          "rule_tree": _RULE, "kind": "daily", "time": "03:00",
                          "exclude_text": "keep@x.com\n@uncc.edu"}
                self.client.post("/api/jobs", json={"name": "man", **common})
                self.client.post("/api/jobs", json={
                    "name": "ai", "ai_cleanup": True, "ai_skip_llm": True,
                    "ai_report_only": True,
                    **common})
                jobs = {j["label"]: j["args"]
                        for j in self.client.get("/api/jobs").json()["jobs"]}
                for label in ("man", "ai"):
                    args = jobs[label]
                    self.assertIn("--rule", args, label)
                    pairs = {args[i + 1] for i, a in enumerate(args)
                             if a == "--exclude"}
                    self.assertEqual(pairs, {"keep@x.com", "@uncc.edu"}, label)
                self.assertIn("--ai-cleanup", jobs["ai"])

    def test_same_label_distinct_per_profile_and_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "config_dir",
                                   return_value=Path(tmp)), \
                 mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                for p in ("pa", "pb"):
                    self.client.post("/api/profiles", json={
                        "name": p, "host": "imap.gmail.com", "user": "u",
                        "password": "pw", "provider": "Gmail"})

                def body(prof):
                    return {"name": "nightly", "profile": prof,
                            "match_mode": "rule", "rule_tree": _RULE,
                            "kind": "daily", "time": "03:00"}
                a1 = self.client.post("/api/jobs", json=body("pa")).json()["saved"]
                b1 = self.client.post("/api/jobs", json=body("pb")).json()["saved"]
                # same label on two profiles -> two distinct ids, both kept
                self.assertNotEqual(a1, b1)
                jobs = self.client.get("/api/jobs").json()["jobs"]
                self.assertEqual(
                    sum(1 for j in jobs if j["label"] == "nightly"), 2)
                # re-saving the same label for the same profile UPDATES (no dup)
                a2 = self.client.post("/api/jobs", json=body("pa")).json()["saved"]
                self.assertEqual(a2, a1)
                self.assertEqual(
                    len(self.client.get("/api/jobs").json()["jobs"]), 2)

    def test_rename_job_changes_label_keeps_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "config_dir",
                                   return_value=Path(tmp)), \
                 mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                self.client.post("/api/profiles", json={
                    "name": "pf", "host": "imap.gmail.com", "user": "u",
                    "password": "pw", "provider": "Gmail"})

                def mk(nm):
                    return self.client.post("/api/jobs", json={
                        "name": nm, "profile": "pf", "match_mode": "rule",
                        "rule_tree": _RULE, "kind": "daily",
                        "time": "03:00"}).json()["saved"]
                jid = mk("old")
                r = self.client.post(f"/api/jobs/{jid}/rename",
                                     json={"label": "new"})
                self.assertEqual(r.status_code, 200)
                jobs = self.client.get("/api/jobs").json()["jobs"]
                self.assertEqual(len(jobs), 1)
                self.assertEqual(jobs[0]["name"], jid)      # id unchanged
                self.assertEqual(jobs[0]["label"], "new")   # label changed
                # renaming to a label another job already uses is rejected
                jid2 = mk("other")
                clash = self.client.post(f"/api/jobs/{jid2}/rename",
                                         json={"label": "new"})
                self.assertEqual(clash.status_code, 400)

    def test_move_job_builds_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "config_dir",
                                   return_value=Path(tmp)), \
                 mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                self.client.post("/api/profiles", json={
                    "name": "pf", "host": "imap.gmail.com",
                    "user": "u", "password": "pw", "provider": "Gmail"})
                r = self.client.post("/api/jobs", json={
                    "name": "mv", "profile": "pf", "match_mode": "rule",
                    "rule_tree": _RULE, "move": True, "dest_folder": "Archive",
                    "kind": "daily", "time": "03:00"})
                self.assertEqual(r.status_code, 200)
                mv = next(j for j in self.client.get("/api/jobs").json()["jobs"]
                          if j["label"] == "mv")
                self.assertIn("--move", mv["args"])
                self.assertIn("--dest-folder", mv["args"])
                self.assertIn("Archive", mv["args"])
                self.assertNotIn("--gmail-trash", mv["args"])

    def test_move_job_requires_dest(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "config_dir",
                                   return_value=Path(tmp)), \
                 mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                self.client.post("/api/profiles", json={
                    "name": "pf", "host": "h", "user": "u", "password": "pw"})
                r = self.client.post("/api/jobs", json={
                    "name": "mv2", "profile": "pf", "match_mode": "rule",
                    "rule_tree": _RULE, "move": True, "dest_folder": "",
                    "kind": "daily"})
                self.assertEqual(r.status_code, 400)

    def test_move_all_job_builds_without_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "config_dir",
                                   return_value=Path(tmp)), \
                 mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)):
                self.client.post("/api/profiles", json={
                    "name": "pf", "host": "h", "user": "u", "password": "pw"})
                # move + no targets + no rule => move ALL (no --targets/--rule)
                r = self.client.post("/api/jobs", json={
                    "name": "mvall", "profile": "pf", "match_mode": "targets",
                    "targets_text": "", "move": True, "dest_folder": "Archive",
                    "kind": "daily", "time": "03:00"})
                self.assertEqual(r.status_code, 200)
                j = next(x for x in self.client.get("/api/jobs").json()["jobs"]
                         if x["label"] == "mvall")
                self.assertIn("--move", j["args"])
                self.assertIn("Archive", j["args"])
                self.assertNotIn("--targets", j["args"])
                self.assertNotIn("--rule", j["args"])

    def test_create_folder_without_session_is_rejected(self):
        r = self.client.post("/api/create-folder",
                             json={"sid": "nope", "name": "X"})
        self.assertEqual(r.status_code, 440)

    def test_delete_folder_without_session_is_rejected(self):
        r = self.client.post("/api/delete-folder",
                             json={"sid": "nope", "name": "X"})
        self.assertEqual(r.status_code, 440)

    def test_ai_report_without_session_is_rejected(self):
        r = self.client.post("/api/ai-report", json={"sid": "nope"})
        self.assertEqual(r.status_code, 440)
        r2 = self.client.get("/api/ai-report.json/nope")
        self.assertEqual(r2.status_code, 440)

    def test_ai_run_without_session_is_rejected(self):
        r = self.client.post("/api/ai-run", json={"sid": "nope", "model": "m"})
        self.assertEqual(r.status_code, 440)

    def test_smtp_profiles_and_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(notifications, "config_dir",
                                   return_value=Path(tmp)):
                self.assertEqual(
                    self.client.get("/api/smtp-profiles").json()["profiles"], [])
                r = self.client.post("/api/smtp-profiles", json={
                    "name": "ses", "host": "email-smtp.x.amazonaws.com",
                    "port": 587, "user": "AKIA", "password": "pw",
                    "from_addr": "a@b.com"})
                self.assertEqual(r.status_code, 200)
                data = self.client.get("/api/smtp-profiles").json()
                self.assertEqual(data["profiles"][0]["name"], "ses")
                s = self.client.post("/api/notify-settings", json={
                    "active": "ses", "notify_to": "me@x.com",
                    "notify_jobs": True}).json()
                self.assertEqual(s["active"], "ses")
                self.assertTrue(s["notify_jobs"])
                # missing host is a 400
                bad = self.client.post("/api/smtp-profiles", json={
                    "name": "x", "host": ""})
                self.assertEqual(bad.status_code, 400)

    def test_saved_reports_download_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "config_dir",
                                   return_value=Path(tmp)):
                name = "ai_report_me_at_gmail.com_2026-06-15_10-00-00.csv"
                d = Path(tmp) / "ai_reports"
                d.mkdir()
                (d / name).write_text("sender,score\nx@y.com,9\n",
                                      encoding="utf-8")
                got = self.client.get("/api/ai-reports/" + name)
                self.assertEqual(got.status_code, 200)
                self.assertIn("x@y.com", got.text)
                # delete it
                self.assertEqual(self.client.delete(
                    "/api/ai-reports/" + name).status_code, 200)
                self.assertFalse((d / name).exists())
                # the per-account list needs a session -> 440 without one
                self.assertEqual(self.client.get(
                    "/api/ai-reports/list/nope").status_code, 440)
                # path traversal / bad names rejected
                self.assertEqual(self.client.get(
                    "/api/ai-reports/passwd.txt").status_code, 400)
                self.assertEqual(self.client.get(
                    "/api/ai-reports/ai_report_missing.csv").status_code, 404)

    def test_account_slug(self):
        self.assertEqual(scheduler.account_slug("Giulio@Gmail.com"),
                         "giulio_at_gmail.com")
        self.assertEqual(scheduler.account_slug(""), "unknown")

    def test_ai_job_builds_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scheduler, "config_dir",
                                   return_value=Path(tmp)), \
                 mock.patch.object(profiles, "config_dir",
                                   return_value=Path(tmp)), \
                 mock.patch.object(llm, "config_dir", return_value=Path(tmp)):
                self.client.post("/api/profiles", json={
                    "name": "pf", "host": "h", "user": "u", "password": "pw"})
                self.client.post("/api/llm-models", json={
                    "name": "gpt", "model": "gpt-4o-mini", "api_key": "sk-x"})
                r = self.client.post("/api/jobs", json={
                    "name": "aij", "profile": "pf", "ai_cleanup": True,
                    "ai_model": "gpt", "ai_threshold": 7, "ai_sample": 3,
                    "kind": "daily", "time": "03:00"})
                self.assertEqual(r.status_code, 200)
                j = next(x for x in self.client.get("/api/jobs").json()["jobs"]
                         if x["label"] == "aij")
                self.assertIn("--ai-cleanup", j["args"])
                self.assertIn("--ai-model", j["args"])
                self.assertIn("gpt", j["args"])
                self.assertNotIn("--targets", j["args"])

                # report-only + skip-llm: heuristic only, no model, report-only flag
                r2 = self.client.post("/api/jobs", json={
                    "name": "aij2", "profile": "pf", "ai_cleanup": True,
                    "ai_report_only": True, "ai_skip_llm": True,
                    "kind": "daily", "time": "03:00"})
                self.assertEqual(r2.status_code, 200)
                j2 = next(x for x in self.client.get("/api/jobs").json()["jobs"]
                          if x["label"] == "aij2")
                self.assertIn("--ai-report-only", j2["args"])
                self.assertNotIn("--ai-model", j2["args"])

                # skip-llm WITHOUT report-only is rejected (can't decide deletes)
                bad = self.client.post("/api/jobs", json={
                    "name": "aij3", "profile": "pf", "ai_cleanup": True,
                    "ai_skip_llm": True, "kind": "daily", "time": "03:00"})
                self.assertEqual(bad.status_code, 400)

    def test_llm_models_crud(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(llm, "config_dir", return_value=Path(tmp)):
                r = self.client.post("/api/llm-models", json={
                    "name": "m1", "model": "gpt-4o-mini", "api_key": "sk-x"})
                self.assertEqual(r.status_code, 200)
                models = self.client.get("/api/llm-models").json()["models"]
                self.assertTrue(any(m["name"] == "m1" for m in models))
                self.client.delete("/api/llm-models/m1")
                self.assertFalse(any(
                    m["name"] == "m1"
                    for m in self.client.get("/api/llm-models").json()["models"]))


if __name__ == "__main__":
    unittest.main()
