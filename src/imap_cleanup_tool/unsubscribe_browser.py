"""Open unsubscribe pages in an isolated browser."""

from __future__ import annotations

import ipaddress
import re
import socket
import sys
import threading
import uuid
from urllib.parse import unquote_plus, urlsplit

from .unsubscribe import prefill_coach_url, validate_email_address

_JOBS: dict[str, "BrowserJob"] = {}
_LOCK = threading.Lock()
MAX_WINDOWS = 3
EMAIL_FIELDS = (
    "input[type=email]:visible, input[autocomplete=email]:visible, "
    "input[name*='email' i]:visible, input[id*='email' i]:visible, "
    "input[placeholder*='email' i]:visible, input[placeholder*='e-mail' i]:visible")


def validate_public_url(url: str, *, resolve: bool = True) -> None:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or not host or parsed.username or parsed.password
            or any(c in url for c in "\r\n\t")):
        raise ValueError("Use an HTTPS unsubscribe URL.")
    if parsed.port == 0:
        raise ValueError("Invalid port in the unsubscribe URL.")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("The unsubscribe URL must use a public server.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("The unsubscribe URL must use a public server.")
    if resolve:
        try:
            addresses = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError("Could not resolve the unsubscribe server.") from exc
        if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global
                                for a in addresses):
            raise ValueError("The unsubscribe URL must use a public server.")


def _origin(url: str):
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or 443


def _needs_manual_step(page) -> bool:
    selectors = (
        "input[type=password]:visible, input[type=file]:visible, "
        "iframe[src*='recaptcha']:visible, iframe[src*='hcaptcha']:visible, "
        "iframe[src*='challenges.cloudflare.com']:visible, "
        ".g-recaptcha:visible, .h-captcha:visible, .cf-turnstile:visible")
    if page.locator(selectors).count() > 0:
        return True
    headings = page.get_by_role("heading", name=re.compile(
        r"^\s*(sign\s*in|log\s*in|verify\s+(?:your\s+)?identity)\s*$", re.I))
    return any(headings.nth(i).is_visible() for i in range(headings.count()))


def fill_page(page, email_address: str, auto_submit: bool) -> tuple[str, str]:
    if _needs_manual_step(page):
        return "manual", "The page needs a login, CAPTCHA, or another manual step."
    fields = page.locator(EMAIL_FIELDS)
    candidates = [fields.nth(i) for i in range(fields.count())
                  if fields.nth(i).is_editable()]
    if not candidates:
        return "manual", "The page has no clear email field."
    if len(candidates) != 1:
        return "manual", "The page has more than one email field."
    field = candidates[0]
    current = field.input_value().strip()
    if current and current.lower() != email_address.lower():
        return "manual", (
            "The page already contains a different email address. "
            "Check it before you continue.")
    field.fill(email_address)
    if not auto_submit:
        return "filled", "The email field is filled. Submit the form on the page."
    form = field.locator("xpath=ancestor::form[1]")
    if form.count() != 1:
        return "manual", "The page has no clear unsubscribe form."
    action = form.evaluate("(f) => f.action")
    if _origin(action) != _origin(page.url):
        return "manual", "The form sends data to another site. Submit it manually."
    if _needs_manual_step(page):
        return "manual", "The page needs a login, CAPTCHA, or another manual step."
    buttons = form.get_by_role("button", name=re.compile(
        r"^\s*(unsubscribe(?:\s+(?:me|now|from\s+(?:all\s+)?(?:emails?|messages?)))?"
        r"|opt[\s-]?out|remove\s+me)\s*$", re.I))
    candidates = [buttons.nth(i) for i in range(buttons.count())
                  if buttons.nth(i).is_visible() and buttons.nth(i).is_enabled()]
    if not candidates:
        return "manual", "The page has no clear unsubscribe button."
    if len(candidates) != 1:
        return "manual", "The page has more than one unsubscribe button."
    submissions = []

    def sent(request):
        data = (request.post_data or "") + request.url
        if (_origin(request.url) == _origin(page.url)
                and (request.method == "POST" or request.is_navigation_request())
                and (email_address.lower() in unquote_plus(data).lower()
                     or email_address.lower() in data.lower())):
            submissions.append(request)

    page.on("request", sent)
    try:
        candidates[0].click(timeout=15000)
        for _ in range(20):
            if submissions:
                break
            page.wait_for_timeout(100)
    finally:
        page.remove_listener("request", sent)
    if not submissions:
        return "manual", (
            "The page did not send an unsubscribe request. "
            "Check required fields on the page.")
    return "submitted", "The unsubscribe request was submitted. Check the page for confirmation."


class BrowserJob:
    def __init__(self, sid: str):
        self.id = uuid.uuid4().hex
        self.sid = sid
        self.status = "opening"
        self.message = ""
        self.closed = False
        self.stop = threading.Event()

    def snapshot(self):
        return {"job_id": self.id, "status": self.status,
                "message": self.message, "closed": self.closed}


def open_page(sid: str, url: str, email_address: str, auto_submit: bool,
              on_submitted=None) -> BrowserJob:
    validate_email_address(email_address)
    validate_public_url(url, resolve=False)
    try:
        from playwright.sync_api import (
            sync_playwright, Error as PlaywrightError,
            TimeoutError as PlaywrightTimeoutError)
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            'Browser automation needs the browser extra: '
            'pip install "imap-cleanup-tool[browser]"') from exc
    with _LOCK:
        if len(_JOBS) >= 64:
            for key, value in list(_JOBS.items()):
                if value.closed:
                    del _JOBS[key]
                    break
        if sum(not value.closed for value in _JOBS.values()) >= MAX_WINDOWS:
            raise RuntimeError("Close an unsubscribe window before you open another.")
        job = BrowserJob(sid)
        _JOBS[job.id] = job

    def worker():
        try:
            with sync_playwright() as playwright:
                options = {"headless": False}
                if sys.platform.startswith("win"):
                    options["channel"] = "msedge"
                browser = playwright.chromium.launch(**options)
                try:
                    context = browser.new_context(
                        service_workers="block", accept_downloads=False)
                    page = context.new_page()
                    checked = set()
                    blocked = []

                    def guard(route):
                        request = route.request
                        try:
                            host_key = _origin(request.url)
                            if host_key not in checked:
                                validate_public_url(request.url)
                                checked.add(host_key)
                            if (request.method not in ("GET", "HEAD", "OPTIONS")
                                    and _origin(request.url) != _origin(page.url)):
                                raise ValueError(
                                    "The form sends data to another site. Submit it manually.")
                        except ValueError as exc:
                            blocked.append(str(exc))
                            route.abort()
                            return
                        route.continue_()

                    context.route("**/*", guard)
                    context.set_default_timeout(15000)
                    target = url
                    try:
                        target = prefill_coach_url(url, email_address)
                    except ValueError:
                        pass
                    page.goto(target, wait_until="domcontentloaded", timeout=30000)
                    if blocked:
                        job.status, job.message = "manual", blocked[-1]
                    else:
                        if not _needs_manual_step(page):
                            try:
                                page.locator(EMAIL_FIELDS).first.wait_for(
                                    state="visible", timeout=10000)
                            except PlaywrightTimeoutError:
                                job.status, job.message = (
                                    "manual", "The page has no clear email field.")
                        if job.status == "opening":
                            job.status, job.message = fill_page(
                                page, email_address, auto_submit)
                        if blocked:
                            job.status, job.message = "manual", blocked[-1]
                    if job.status == "submitted":
                        if on_submitted is not None:
                            try:
                                on_submitted()
                            except Exception as exc:  # noqa: BLE001 - keep the window state
                                job.message += f" Could not mark the sender as done: {exc}"
                        # Leave the confirmation on screen briefly, then close the
                        # window so that the next unsubscribe page can open.
                        for _ in range(16):
                            if job.stop.is_set() or page.is_closed():
                                break
                            page.wait_for_timeout(250)
                        job.stop.set()
                    while not job.stop.is_set() and not page.is_closed():
                        try:
                            page.wait_for_timeout(250)
                        except PlaywrightError:
                            if not page.is_closed():
                                raise
                finally:
                    browser.close()
        except (PlaywrightError, ValueError, OSError) as exc:
            job.status = "error"
            job.message = f"Could not open or fill the unsubscribe page: {exc}"
        finally:
            job.closed = True

    threading.Thread(target=worker, daemon=True).start()
    return job


def get_job(sid: str, job_id: str) -> BrowserJob | None:
    with _LOCK:
        job = _JOBS.get(job_id)
        return job if job is not None and job.sid == sid else None


def shutdown() -> None:
    with _LOCK:
        for job in _JOBS.values():
            job.stop.set()
