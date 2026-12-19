"""Tests for the web API. Skipped unless the [web] extra (+httpx) is installed."""

import tempfile
import unittest
from pathlib import Path
from datetime import date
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

    def test_background_run_resets_idle_timer_on_success_and_failure(self):
        import threading
        from imap_cleanup_tool import webapp

        for fail in (False, True):
            with self.subTest(fail=fail):
                session = webapp.Session("idle-test", None, "host", 993, "user")
                session.last_seen = 0
                touched = threading.Event()

                def touch():
                    webapp.Session.touch(session)
                    touched.set()

                def work(_run):
                    if fail:
                        raise RuntimeError("test failure")

                with mock.patch.object(session, "touch", side_effect=touch):
                    run = webapp._start_run(session, "test", work)
                    self.assertTrue(touched.wait(5))
                self.assertGreater(session.last_seen, 0)
                self.assertEqual(run.status, "error" if fail else "done")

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

    def test_coach_link_uses_connected_email_without_submitting(self):
        from urllib.parse import parse_qs, urlsplit
        from imap_cleanup_tool import spamstore, unsubscribe, webapp
        sid = "coach-link-test"
        webapp._SESSIONS[sid] = webapp.Session(
            sid, None, "imap.example.com", 993, "mailbox@example.com")
        try:
            with mock.patch.object(spamstore, "mark_unsubscribed") as mark, \
                    mock.patch.object(unsubscribe, "http_one_click") as submit:
                response = self.client.post("/api/unsubscribe-page", json={
                    "sid": sid, "url":
                        "https://d.mk.emna.coach.com/optout/index.php?mcID=sample"})
                self.assertEqual(response.status_code, 200)
                query = parse_qs(urlsplit(response.json()["url"]).query)
                self.assertEqual(query["email"], ["mailbox@example.com"])
                mark.assert_not_called()
                submit.assert_not_called()
                response = self.client.post("/api/unsubscribe-page", json={
                    "sid": sid, "url": "http://unrelated.example/unsubscribe"})
                self.assertEqual(response.status_code, 400)
            self.assertEqual(self.client.post("/api/unsubscribe-page", json={
                "sid": "nope", "url": "https://unrelated.example/"}).status_code, 440)
        finally:
            webapp._SESSIONS.pop(sid, None)

    def test_unsubscribe_prefers_one_click_then_falls_back_to_email(self):
        from imap_cleanup_tool import spamstore, unsubscribe, webapp
        sid = "one-click-first-test"
        webapp._SESSIONS[sid] = webapp.Session(
            sid, None, "imap.example.com", 993, "mailbox@example.com")
        targets = [{"address": "both@x.com", "mailto": "mailto:u@x.com",
                    "http": "https://x.example/one", "oneclick": True}]
        sender = mock.Mock()
        try:
            for oneclick_ok, method in ((True, "oneclick"), (False, "email")):
                with mock.patch.object(spamstore, "unsub_targets",
                                       return_value=targets), \
                        mock.patch.object(spamstore, "mark_unsubscribed") as mark, \
                        mock.patch.object(unsubscribe, "http_one_click",
                                          return_value=oneclick_ok) as post, \
                        mock.patch.object(notifications, "has_active_profile",
                                          return_value=True), \
                        mock.patch.object(notifications, "open_active_sender",
                                          return_value=sender) as open_sender, \
                        mock.patch("time.sleep"):
                    r = self.client.post("/api/spam-unsubscribe", json={
                        "sid": sid, "addresses": ["both@x.com"]})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["unsubscribed"], ["both@x.com"])
                post.assert_called_once_with("https://x.example/one")
                self.assertEqual(mark.call_args.args[2], method)
                self.assertEqual(open_sender.called, not oneclick_ok)
            with mock.patch.object(spamstore, "unsub_targets",
                                   return_value=targets), \
                    mock.patch.object(spamstore, "mark_unsubscribed") as mark, \
                    mock.patch.object(unsubscribe, "http_one_click",
                                      return_value=False), \
                    mock.patch.object(notifications, "open_active_sender") as open_sender:
                r = self.client.post("/api/spam-unsubscribe", json={
                    "sid": sid, "addresses": ["both@x.com"], "oneclick_only": True})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["unsubscribed"], [])
            self.assertEqual(r.json()["failed"][0]["reason"], "one-click request failed")
            mark.assert_not_called()
            open_sender.assert_not_called()
        finally:
            webapp._SESSIONS.pop(sid, None)

    def test_one_click_unsubscribe_works_without_live_session(self):
        from imap_cleanup_tool import spamstore, unsubscribe
        targets = [{"address": "news@x.com", "mailto": None,
                    "http": "https://x.example/one", "oneclick": True}]
        with mock.patch.object(spamstore, "count", return_value=3), \
                mock.patch.object(spamstore, "unsub_targets",
                                  return_value=targets) as tgt, \
                mock.patch.object(spamstore, "mark_unsubscribed") as mark, \
                mock.patch.object(unsubscribe, "http_one_click", return_value=True):
            r = self.client.post("/api/spam-unsubscribe", json={
                "sid": None, "account": " Me@Example.com ",
                "addresses": ["news@x.com"], "oneclick_only": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["unsubscribed"], ["news@x.com"])
        self.assertEqual(r.json()["oneclick"], ["news@x.com"])
        self.assertEqual(tgt.call_args.args[0], "me@example.com")
        self.assertEqual(mark.call_args.args[0], "me@example.com")
        with mock.patch.object(spamstore, "count", return_value=0):
            r = self.client.post("/api/spam-unsubscribe", json={
                "account": "nobody@example.com", "addresses": ["news@x.com"]})
        self.assertEqual(r.status_code, 440)

    def test_target_list_persists_on_server_without_session(self):
        import tempfile
        from pathlib import Path
        from imap_cleanup_tool import scheduler
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(scheduler, "config_dir", return_value=Path(d)):
            self.assertIsNone(self.client.get("/api/targets").json()["text"])
            r = self.client.post("/api/targets", json={"text": "a.com\nb.com"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(self.client.get("/api/targets").json()["text"],
                             "a.com\nb.com")
            self.client.post("/api/targets", json={"text": ""})
            self.assertEqual(self.client.get("/api/targets").json()["text"], "")

    def test_generic_browser_control_and_auto_submit_are_explicit(self):
        from imap_cleanup_tool import unsubscribe_browser, webapp
        sid = "generic-browser-test"
        webapp._SESSIONS[sid] = webapp.Session(
            sid, None, "imap.example.com", 993, "mailbox@example.com")
        job = mock.Mock()
        job.snapshot.return_value = {"job_id": "job", "status": "opening"}
        try:
            with mock.patch.object(unsubscribe_browser, "open_page",
                                   return_value=job) as open_page:
                response = self.client.post("/api/unsubscribe-page", json={
                    "sid": sid, "url": "https://newsletter.example/unsubscribe",
                    "browser_control": True, "auto_submit": True,
                    "email_address": "wrong@example.com"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(open_page.call_args.args, (
                    "mailbox@example.com", "https://newsletter.example/unsubscribe",
                    "mailbox@example.com", True))
                open_page.call_args.kwargs["on_submitted"]()  # no address: no-op
                open_page.reset_mock()
                response = self.client.post("/api/unsubscribe-page", json={
                    "sid": sid, "browser_control": True, "url":
                        "https://na01.safelinks.protection.outlook.com/?url="
                        "https%3A%2F%2Fclick.example%2F%3Fqs%3Dabc&data=x"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(open_page.call_args.args[1],
                                 "https://click.example/?qs=abc")
                response = self.client.post("/api/unsubscribe-page", json={
                    "sid": sid, "url": "https://newsletter.example/unsubscribe",
                    "auto_submit": True})
                self.assertEqual(response.status_code, 400)
                open_page.assert_called_once()
            with mock.patch.object(unsubscribe_browser, "get_job", return_value=job):
                response = self.client.get("/api/unsubscribe-page/" + sid + "/job")
                self.assertEqual(response.status_code, 200)
            with mock.patch.object(unsubscribe_browser, "get_job", return_value=None):
                self.assertEqual(self.client.get(
                    "/api/unsubscribe-page/" + sid + "/other").status_code, 404)
        finally:
            webapp._SESSIONS.pop(sid, None)

    def test_browser_unsubscribe_works_offline_and_marks_sender_done(self):
        from imap_cleanup_tool import spamstore, unsubscribe_browser
        job = mock.Mock()
        job.snapshot.return_value = {"job_id": "job", "status": "opening"}
        with mock.patch.object(spamstore, "count", return_value=2), \
                mock.patch.object(spamstore, "mark_unsubscribed") as mark, \
                mock.patch.object(unsubscribe_browser, "open_page",
                                  return_value=job) as open_page:
            r = self.client.post("/api/unsubscribe-page", json={
                "account": "Me@Example.com", "address": "News@Shop.example",
                "url": "https://shop.example/unsub", "browser_control": True})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(open_page.call_args.args[0], "me@example.com")
            open_page.call_args.kwargs["on_submitted"]()
            self.assertEqual(mark.call_args.args[:3],
                             ("me@example.com", "news@shop.example", "browser"))
            with mock.patch.object(unsubscribe_browser, "get_job",
                                   return_value=job) as get_job:
                r = self.client.get("/api/unsubscribe-page/-/job",
                                    params={"account": "me@example.com"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(get_job.call_args.args, ("me@example.com", "job"))

    def test_spam_list_prefills_only_supported_links(self):
        from urllib.parse import parse_qs, urlsplit
        from imap_cleanup_tool import spamstore, webapp
        sid = "coach-list-test"
        webapp._SESSIONS[sid] = webapp.Session(
            sid, None, "imap.example.com", 993, "mailbox@example.com")
        items = [
            {"unsub_url": "https://d.mk.emna.coach.com/optout/index.php?mcID=sample"},
            {"unsub_url": "https://unrelated.example/unsubscribe"},
        ]
        try:
            with mock.patch.object(spamstore, "list_addresses",
                                   return_value={"items": items}), \
                    mock.patch.object(spamstore, "count_unsub_email", return_value=0), \
                    mock.patch.object(notifications, "has_active_profile", return_value=False):
                response = self.client.get("/api/spam/" + sid)
                self.assertEqual(response.status_code, 200)
                rows = response.json()["items"]
                self.assertEqual(parse_qs(urlsplit(rows[0]["unsub_prefill_url"]).query)["email"],
                                 ["mailbox@example.com"])
                self.assertNotIn("unsub_prefill_url", rows[1])
        finally:
            webapp._SESSIONS.pop(sid, None)

    def test_refresh_folders_without_session_is_rejected(self):
        r = self.client.post("/api/refresh-folders", json={"sid": "nope"})
        self.assertEqual(r.status_code, 440)

    def test_count_without_session_is_rejected(self):
        r = self.client.post("/api/count", json={
            "sid": "nope", "match_mode": "rule", "rule_tree": _RULE})
        self.assertEqual(r.status_code, 440)

    def test_ai_scan_limits_reject_invalid_requests(self):
        from imap_cleanup_tool import webapp
        sid = "sid-ai-invalid"
        webapp._SESSIONS[sid] = webapp.Session(sid, None, "imap.x.com", 993, "u@x.com")
        try:
            for fields, expected in (
                    ({"max_messages": 0}, 422),
                    ({"max_messages": -1}, 422),
                    ({"max_messages": 1.5}, 422),
                    ({"cycle_size": 0}, 422),
                    ({"start_date": "bad"}, 422),
                    ({"start_date": "2026-12-12", "end_date": "2026-12-11"}, 400)):
                with self.subTest(fields=fields), \
                        mock.patch.object(webapp, "_start_run") as start:
                    response = self.client.post("/api/ai-report", json={
                        "sid": sid, "skip_llm": True, **fields})
                    self.assertEqual(response.status_code, expected)
                    start.assert_not_called()
        finally:
            webapp._SESSIONS.pop(sid, None)

    def test_ai_report_forwards_limits_and_default(self):
        from imap_cleanup_tool import core, spamstore, webapp
        sid = "sid-ai-bounds"
        session = webapp.Session(sid, None, "imap.x.com", 993, "u@x.com")
        webapp._SESSIONS[sid] = session
        report = {"folders": ["INBOX"], "senders": [], "flagged_count": 0,
                  "total_senders": 0}

        def run_sync(sess, kind, work):
            run = webapp.RunState("test", kind, sess)
            sess.run = run
            work(run)
            run.status = "done"
            return run

        def build_report(*_args, **kwargs):
            kwargs["progress"]({
                "total": 200000, "completed": 50, "downloaded": 50, "cached": 0,
                "cycle": 1, "cycles": 10, "cycle_size": 20000, "processed": 0})
            return report

        try:
            with mock.patch.object(webapp, "_start_run", side_effect=run_sync), \
                    mock.patch.object(core, "build_ai_report", side_effect=build_report) as build, \
                    mock.patch("imap_cleanup_tool.headercache.HeaderCache") as cache, \
                    mock.patch.object(scheduler, "save_ai_report", return_value=Path("report.csv")), \
                    mock.patch.object(spamstore, "record_from_report"), \
                    mock.patch.object(notifications, "send_notification", return_value=False):
                response = self.client.post("/api/ai-report", json={
                    "sid": sid, "skip_llm": True, "max_messages": 11,
                    "cycle_size": 5,
                    "start_date": "2026-12-10", "end_date": "2026-12-11"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(build.call_args.kwargs["max_messages"], 11)
                self.assertEqual(build.call_args.kwargs["cycle_size"], 5)
                self.assertTrue(build.call_args.kwargs["resume_downloads"])
                self.assertIs(build.call_args.kwargs["cache"], cache.return_value)
                self.assertEqual(build.call_args.kwargs["start_date"], date(2026, 12, 10))
                self.assertEqual(build.call_args.kwargs["end_date"], date(2026, 12, 11))
                response = self.client.post("/api/ai-report", json={
                    "sid": sid, "skip_llm": True})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(build.call_args.kwargs["max_messages"], 200000)
                self.assertEqual(build.call_args.kwargs["cycle_size"], 20000)
                progress = self.client.get("/api/log/" + sid).json()["progress"]
                self.assertEqual(progress["completed"], 50)
                self.assertEqual(progress["cycles"], 10)
        finally:
            webapp._SESSIONS.pop(sid, None)

    def test_ollama_routes_report_status_and_errors(self):
        from imap_cleanup_tool import ollama_setup
        with mock.patch.object(ollama_setup, "status", return_value={"running": False}) as st:
            r = self.client.get("/api/ollama/status?model=ollama/llama3&api_base=")
        self.assertEqual(r.json(), {"running": False})
        self.assertEqual(st.call_args.args, ("ollama/llama3", ""))
        with mock.patch.object(ollama_setup, "start_pull",
                               side_effect=RuntimeError("Start it first")):
            r = self.client.post("/api/ollama/pull", json={"model": "ollama/llama3"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.client.get("/api/ollama/job/nope").status_code, 404)

    def test_spam_exclude_works_offline_and_flag_skips_excluded(self):
        from imap_cleanup_tool import core, spamstore, webapp
        with mock.patch.object(spamstore, "count", return_value=2), \
                mock.patch.object(spamstore, "set_excluded", return_value=1) as setx:
            r = self.client.post("/api/spam-exclude", json={
                "account": "Me@x.com", "addresses": ["a@x.com"], "excluded": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(setx.call_args.args, ("me@x.com", ["a@x.com"], True))
        sid = "sid-flag-excl"
        webapp._SESSIONS[sid] = webapp.Session(sid, None, "imap.x.com", 993, "u@x.com")
        try:
            with mock.patch.object(spamstore, "excluded_addresses",
                                   return_value=["a@x.com"]), \
                    mock.patch.object(core, "flag_senders_as_spam") as flag:
                r = self.client.post("/api/spam-flag", json={
                    "sid": sid, "addresses": ["A@x.com"], "mode": "move"})
            self.assertEqual(r.status_code, 400)
            flag.assert_not_called()
        finally:
            webapp._SESSIONS.pop(sid, None)

    def test_spam_recount_needs_live_session_and_sums_folders(self):
        from imap_cleanup_tool import core, spamstore, webapp
        r = self.client.post("/api/spam-recount", json={"sid": "nope"})
        self.assertEqual(r.status_code, 440)
        sid = "sid-recount"
        webapp._SESSIONS[sid] = webapp.Session(sid, None, "imap.x.com", 993, "U@x.com")
        per_folder = {"INBOX": {"a@x.com": (2, 1), "b@x.com": (0, 0)},
                      "Junk": {"a@x.com": (1, 0), "b@x.com": (0, 0)}}
        try:
            with mock.patch.object(spamstore, "all_addresses",
                                   return_value=["b@x.com", "a@x.com", "c@x.com"]), \
                    mock.patch.object(core, "count_from_senders",
                                      side_effect=lambda c, f, a: {x: per_folder[f][x] for x in a}) as cnt, \
                    mock.patch.object(spamstore, "update_counts") as upd:
                r = self.client.post("/api/spam-recount", json={
                    "sid": sid, "folders": ["INBOX", "Junk"], "limit": 2})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["next"], 2)
            self.assertEqual(r.json()["with_mail"], 1)
            self.assertEqual(cnt.call_count, 2)
            self.assertEqual(upd.call_args.args[1],
                             {"a@x.com": (3, 1), "b@x.com": (0, 0)})
        finally:
            webapp._SESSIONS.pop(sid, None)

    def test_ai_run_passes_scanned_uids_to_delete_and_spam(self):
        from imap_cleanup_tool import ai, core, spamstore, webapp
        sid = "sid-ai-actions"
        session = webapp.Session(sid, None, "imap.x.com", 993, "u@x.com")
        webapp._SESSIONS[sid] = session
        report = {"folders": ["INBOX"], "senders": [
            {"sender": "shop@x.com", "flagged": True}],
            "flagged_count": 1, "total_senders": 1,
            "scope_uids": {"INBOX": ["2"]}, "scope_uidvalidity": {"INBOX": "7"}}

        def run_sync(sess, kind, work):
            run = webapp.RunState("test", kind, sess)
            work(run)
            return run

        try:
            with mock.patch.object(webapp, "_start_run", side_effect=run_sync), \
                    mock.patch.object(core, "build_ai_report", return_value=report), \
                    mock.patch.object(core, "process_folder", return_value=1) as delete, \
                    mock.patch.object(core, "special_folder", return_value="Junk"), \
                    mock.patch.object(core, "flag_senders_as_spam", return_value=(1, set())) as spam, \
                    mock.patch.object(llm, "load_model", return_value={"model": "test"}), \
                    mock.patch.object(ai, "check_model_ready"), \
                    mock.patch.object(ai, "evaluate", return_value={
                        "verdicts": {"shop@x.com": {"delete": True}},
                        "prompt_tokens": 0, "completion_tokens": 0, "cost": 0}) as evaluate, \
                    mock.patch.object(scheduler, "save_ai_report", return_value=Path("report.csv")), \
                    mock.patch.object(spamstore, "all_addresses", return_value=[]), \
                    mock.patch.object(spamstore, "excluded_addresses",
                                      return_value=["Keep@x.com"]), \
                    mock.patch.object(spamstore, "record_from_report"), \
                    mock.patch.object(notifications, "send_notification", return_value=False):
                response = self.client.post("/api/ai-run", json={
                    "sid": sid, "model": "test", "flag_spam": True,
                    "resume_downloads": False})
                self.assertEqual(response.status_code, 200)
                self.assertIn("Keep@x.com", core.build_ai_report.call_args.kwargs["exclude"])
                self.assertIsNone(evaluate.call_args.kwargs["resume_account"])
                for action in (delete, spam):
                    self.assertEqual(action.call_args.kwargs["uid_scope"], {b"2"})
                    self.assertEqual(action.call_args.kwargs["scope_uidvalidity"], "7")
                with mock.patch("imap_cleanup_tool.headercache.HeaderCache"):
                    response = self.client.post("/api/ai-run", json={
                        "sid": sid, "model": "test", "flag_spam": True,
                        "resume_downloads": True})
                self.assertEqual(response.status_code, 200)
                import json
                self.assertEqual(json.loads(evaluate.call_args.kwargs["resume_account"]),
                                 ["imap.x.com", 993, "u@x.com"])
        finally:
            webapp._SESSIONS.pop(sid, None)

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
                    "ai_max_messages": 123,
                    "ai_cycle_size": 50, "ai_resume_downloads": False,
                    "ai_start_date": "2026-12-10", "ai_end_date": "2026-12-11",
                    "kind": "daily", "time": "03:00"})
                self.assertEqual(r.status_code, 200)
                j = next(x for x in self.client.get("/api/jobs").json()["jobs"]
                         if x["label"] == "aij")
                self.assertIn("--ai-cleanup", j["args"])
                self.assertIn("--ai-model", j["args"])
                self.assertIn("gpt", j["args"])
                self.assertNotIn("--targets", j["args"])
                for flag, value in (("--ai-max-messages", "123"),
                                    ("--ai-cycle-size", "50"),
                                    ("--ai-start-date", "2026-12-10"),
                                    ("--ai-end-date", "2026-12-11")):
                    self.assertEqual(j["args"][j["args"].index(flag) + 1], value)
                self.assertIn("--ai-no-resume", j["args"])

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
