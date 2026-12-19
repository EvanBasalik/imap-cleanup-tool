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


class FillTests(unittest.TestCase):
    def page_fixture(self):
        page = mock.Mock()
        page.url = "https://newsletter.example/unsubscribe"
        fields = mock.Mock()
        field = mock.Mock()
        field.is_editable.return_value = True
        field.input_value.return_value = ""
        fields.count.return_value = 1
        fields.nth.return_value = field
        form = mock.Mock()
        form.count.return_value = 1
        form.evaluate.return_value = page.url
        field.locator.return_value = form
        buttons = mock.Mock()
        button = mock.Mock()
        button.is_visible.return_value = True
        button.is_enabled.return_value = True
        buttons.count.return_value = 1
        buttons.nth.return_value = button
        form.get_by_role.return_value = buttons
        page.locator.return_value = fields
        return page, fields, field, form, buttons, button

    def test_fill_only_does_not_click(self):
        page, _, field, _, _, button = self.page_fixture()
        with mock.patch.object(browser, "_needs_manual_step", return_value=False):
            status, _ = browser.fill_page(page, "mailbox@example.com", False)
        self.assertEqual(status, "filled")
        field.fill.assert_called_once_with("mailbox@example.com")
        button.click.assert_not_called()

    def test_auto_submit_requires_an_observed_request(self):
        page, _, _, _, _, button = self.page_fixture()
        request = mock.Mock()
        request.url = page.url
        request.method = "POST"
        request.post_data = "email=mailbox%40example.com"

        def click(**_kwargs):
            page.on.call_args.args[1](request)

        button.click.side_effect = click
        with mock.patch.object(browser, "_needs_manual_step", return_value=False):
            status, _ = browser.fill_page(page, "mailbox@example.com", True)
            self.assertEqual(status, "submitted")
            button.click.side_effect = None
            status, _ = browser.fill_page(page, "mailbox@example.com", True)
            self.assertEqual(status, "manual")

    def test_manual_and_ambiguous_steps_never_submit(self):
        for case in ("captcha", "multiple-fields", "different-email",
                     "cross-origin", "multiple-buttons", "missing-form"):
            page, fields, field, form, buttons, button = self.page_fixture()
            if case == "multiple-fields":
                fields.count.return_value = 2
            elif case == "different-email":
                field.input_value.return_value = "other@example.com"
            elif case == "cross-origin":
                form.evaluate.return_value = "https://different.example/submit"
            elif case == "multiple-buttons":
                buttons.count.return_value = 2
            elif case == "missing-form":
                form.count.return_value = 0
            with self.subTest(case=case), mock.patch.object(
                    browser, "_needs_manual_step", return_value=case == "captcha"):
                status, _ = browser.fill_page(page, "mailbox@example.com", True)
                self.assertEqual(status, "manual")
                button.click.assert_not_called()

    def test_job_status_is_owned_by_its_session(self):
        job = browser.BrowserJob("session")
        with mock.patch.dict(browser._JOBS, {"job": job}, clear=True):
            self.assertIs(browser.get_job("session", "job"), job)
            self.assertIsNone(browser.get_job("other-session", "job"))
