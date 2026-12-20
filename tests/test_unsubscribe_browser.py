import socket
import unittest
from unittest import mock

from imap_cleanup_tool import unsubscribe_browser as browser


class PublicURLTests(unittest.TestCase):
    def test_private_destinations_and_unsafe_schemes_are_rejected(self):
        for url in ("http://example.com/", "https://localhost/",
                    "https://127.0.0.1/", "https://[::1]/",
                    "https://10.0.0.1/", "https://169.254.169.254/",
                    "https://user:pass@example.com/", "file:///private"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                browser.validate_public_url(url, resolve=False)
        address = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))
        with mock.patch.object(socket, "getaddrinfo", return_value=[address]):
            with self.assertRaisesRegex(ValueError, "public server"):
                browser.validate_public_url("https://newsletter.example/")

    def test_public_server_is_allowed_and_mixed_dns_is_rejected(self):
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        private = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.1", 443))
        with mock.patch.object(socket, "getaddrinfo", return_value=[public]):
            browser.validate_public_url("https://newsletter.example/")
        with mock.patch.object(socket, "getaddrinfo", return_value=[public, private]):
            with self.assertRaises(ValueError):
                browser.validate_public_url("https://newsletter.example/")


URL = "https://newsletter.example/unsubscribe"


def button(idx, label, **extra):
    return {"idx": idx, "kind": "button", "label": label, "checked": False,
            "href": "", "form": 0, "form_action": URL, **extra}


class TextAndRuleTests(unittest.TestCase):
    def test_confirmation_text_needs_a_completed_result(self):
        for text in ("You have been unsubscribed.", "You're unsubscribed from Deals",
                     "Your preferences have been updated", "Successfully unsubscribed!",
                     "Your opt-out request has been received."):
            with self.subTest(text=text):
                self.assertEqual(browser.classify_text(text), "confirmed")
        for text in ("Are you sure you want to unsubscribe? You will no longer receive offers.",
                     "Manage your subscription"):
            with self.subTest(text=text):
                self.assertIsNone(browser.classify_text(text))
        self.assertEqual(browser.classify_text("This link has expired."), "error")

    def test_rules_prefer_unsubscribe_and_skip_unsafe_labels(self):
        controls = [button(0, "Keep me subscribed"), button(1, "Cancel"),
                    button(2, "Confirm"), button(3, "Unsubscribe")]
        control, _ = browser.pick_action(controls, URL, changed=False)
        self.assertEqual(control["idx"], 3)
        control, _ = browser.pick_action(controls[:3], URL, changed=False)
        self.assertEqual(control["idx"], 2)
        save = [button(0, "Save preferences")]
        self.assertIsNone(browser.pick_action(save, URL, changed=False)[0])
        self.assertEqual(browser.pick_action(save, URL, changed=True)[0]["idx"], 0)
        link = {"idx": 0, "kind": "link", "label": "Unsubscribe", "checked": False,
                "href": "https://other.example/u", "form": -1, "form_action": ""}
        self.assertIsNone(browser.pick_action([link], URL, changed=False)[0])
        twins = [button(0, "Unsubscribe"), button(1, "Unsubscribe")]
        self.assertEqual(browser.pick_action(twins, URL, changed=False)[0]["idx"], 0)
        mixed = [button(0, "Unsubscribe"), button(1, "Unsubscribe me", form=1)]
        self.assertIsNone(browser.pick_action(mixed, URL, changed=False)[0])
        self.assertEqual(browser.pick_action(mixed, URL, False, email_form=1)[0]["idx"], 1)


class FakeFlow:
    """Pages for run_steps. Each page has text, controls, and the next page."""

    def __init__(self, test, pages, *, email=(False, ""), manual=False, responds=True):
        self.pages, self.current, self.acted = pages, 0, []
        self.page = mock.Mock()
        self.page.url = URL
        self.responds = responds
        for name, value in (
                ("_page_text", lambda _p: self.pages[self.current]["text"]),
                ("_collect_controls", lambda _p: self.pages[self.current]["controls"]),
                ("_fill_email", mock.Mock(return_value=email)),
                ("_email_candidates", lambda _p: []),
                ("_needs_manual_step", lambda _p: manual),
                ("_act", self.act)):
            patcher = mock.patch.object(browser, name, value)
            patcher.start()
            test.addCleanup(patcher.stop)

    def act(self, _page, control):
        self.acted.append(control["label"])
        if control["kind"] in ("checkbox", "radio"):
            control["checked"] = True
            return True
        nxt = self.pages[self.current].get("next")
        if nxt is not None:
            self.current = nxt
        return self.responds


class StepTests(unittest.TestCase):
    def run_flow(self, flow, auto_submit=True, chooser=None):
        return browser.run_steps(flow.page, "mailbox@example.com", auto_submit, chooser=chooser)

    def test_confirm_page_without_email_field_is_confirmed(self):
        flow = FakeFlow(self, [
            {"text": "Confirm that you want to unsubscribe.",
             "controls": [button(0, "Unsubscribe")], "next": 1},
            {"text": "You have been unsubscribed.", "controls": []}])
        notes = []
        self.assertEqual(browser.run_steps(flow.page, "mailbox@example.com", True,
                                           report=notes.append)[0], "confirmed")
        self.assertEqual(flow.acted, ["Unsubscribe"])
        self.assertEqual(notes, ["Step 1: reading the page", 'Step 1: clicking "Unsubscribe"',
                                 "Step 2: reading the page"])

    def test_preference_center_selects_all_option_then_saves(self):
        option = {"idx": 1, "kind": "checkbox", "label": "Unsubscribe from all emails",
                  "checked": False, "href": "", "form": 0, "form_action": URL}
        topic = {"idx": 2, "kind": "checkbox", "label": "Weekly deals",
                 "checked": True, "href": "", "form": 0, "form_action": URL}
        flow = FakeFlow(self, [
            {"text": "Email preferences", "controls": [
                option, topic, button(0, "Save preferences")], "next": 1},
            {"text": "Your preferences have been saved.", "controls": []}])
        self.assertEqual(self.run_flow(flow)[0], "confirmed")
        self.assertEqual(flow.acted, ["Unsubscribe from all emails", "Save preferences"])

    def test_multistep_flow_and_missing_confirmation(self):
        flow = FakeFlow(self, [
            {"text": "Unsubscribe from Deals?", "controls": [button(0, "Unsubscribe")],
             "next": 1},
            {"text": "Are you sure you want to unsubscribe?",
             "controls": [button(0, "Yes, unsubscribe me")], "next": 2},
            {"text": "Thanks. Unsubscribe requests can take a few days.", "controls": []}])
        status, _ = self.run_flow(flow)
        self.assertEqual(status, "submitted")
        self.assertEqual(flow.acted, ["Unsubscribe", "Yes, unsubscribe me"])

    def test_same_button_is_not_clicked_twice(self):
        flow = FakeFlow(self, [{"text": "Unsubscribe from Deals",
                                "controls": [button(0, "Unsubscribe")]}])
        self.assertEqual(self.run_flow(flow)[0], "submitted")
        self.assertEqual(flow.acted, ["Unsubscribe"])

    def test_fill_only_mode_does_not_click(self):
        flow = FakeFlow(self, [{"text": "Unsubscribe", "controls": [button(0, "Unsubscribe")]}],
                        email=(True, ""))
        self.assertEqual(self.run_flow(flow, auto_submit=False)[0], "filled")
        self.assertEqual(flow.acted, [])

    def test_fill_only_mode_names_the_button_when_email_is_prefilled(self):
        flow = FakeFlow(self, [{"text": "Unsubscribe", "controls": [button(0, "Unsubscribe")]}])
        status, message = self.run_flow(flow, auto_submit=False)
        self.assertEqual(status, "manual")
        self.assertIn('Click "Unsubscribe"', message)
        self.assertIn("Submit the unsubscribe form automatically", message)
        self.assertEqual(flow.acted, [])

    def test_manual_and_ambiguous_pages_never_click(self):
        cases = {
            "captcha": dict(manual=True),
            "different-email": dict(email=(False, "different address")),
            "not-unsubscribe": dict(text="Welcome to our store"),
            "cross-origin": dict(controls=[button(0, "Unsubscribe",
                                                 form_action="https://other.example/x")]),
            "ambiguous": dict(controls=[button(0, "Unsubscribe"),
                                        button(1, "Opt out", form=1)]),
            "error": dict(text="Unsubscribe failed: this link has expired."),
            "no-response": dict(responds=False),
        }
        for case, args in cases.items():
            with self.subTest(case=case):
                page = {"text": args.pop("text", "Unsubscribe from Deals"),
                        "controls": args.pop("controls", [button(0, "Unsubscribe")])}
                flow = FakeFlow(self, [page], **args)
                self.assertEqual(self.run_flow(flow)[0], "manual")
                if case != "no-response":
                    self.assertEqual(flow.acted, [])

    def test_model_chooses_only_from_allowed_controls(self):
        controls = [button(0, "Sign in"), button(1, "Unsubscribe"),
                    button(2, "Opt out", form=1)]
        seen = []

        def chooser(text, candidates):
            seen.append(([c["label"] for c in candidates], text))
            return 1

        flow = FakeFlow(self, [
            {"text": "Unsubscribe mailbox@example.com https://x.example/t?k=1",
             "controls": controls, "next": 1},
            {"text": "You have been unsubscribed.", "controls": []}])
        self.assertEqual(self.run_flow(flow, chooser=chooser)[0], "confirmed")
        self.assertEqual(seen[0][0], ["Unsubscribe", "Opt out"])
        self.assertNotIn("mailbox@example.com", seen[0][1])
        self.assertNotIn("https://", seen[0][1])
        self.assertEqual(flow.acted, ["Opt out"])
        flow = FakeFlow(self, [{"text": "Unsubscribe", "controls": controls}])
        self.assertEqual(self.run_flow(flow, chooser=lambda *_: None)[0], "manual")
        self.assertEqual(flow.acted, [])

    def test_job_status_is_owned_by_its_session(self):
        job = browser.BrowserJob("session")
        with mock.patch.dict(browser._JOBS, {"job": job}, clear=True):
            self.assertIs(browser.get_job("session", "job"), job)
            self.assertIsNone(browser.get_job("other-session", "job"))
