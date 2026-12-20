"""Open unsubscribe pages in an isolated browser."""

from __future__ import annotations

import ipaddress
import re
import socket
import sys
import threading
import time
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


def _email_candidates(page) -> list:
    fields = page.locator(EMAIL_FIELDS)
    return [fields.nth(i) for i in range(fields.count()) if fields.nth(i).is_editable()]


def _fill_email(page, email_address: str) -> tuple[bool, str]:
    """Fill the single email field. Return (filled, problem)."""
    candidates = _email_candidates(page)
    if not candidates:
        return False, ""
    if len(candidates) != 1:
        return False, "The page has more than one email field."
    field = candidates[0]
    current = field.input_value().strip()
    if current and current.lower() != email_address.lower():
        return False, ("The page already contains a different email address. "
                       "Check it before you continue.")
    if current.lower() != email_address.lower():
        field.fill(email_address)
    return True, ""


CONFIRMED_TEXT = re.compile("|".join((
    r"\byou(?:'ve|\s+have)\s+(?:now\s+)?(?:been\s+)?(?:successfully\s+)?unsubscribed\b",
    r"\byou(?:'re|\s+are)\s+(?:now\s+)?(?:successfully\s+)?unsubscribed\b",
    r"\b(?:successfully|now)\s+unsubscribed\b",
    r"\bunsubscribed?\s+successful(?:ly)?\b",
    r"\bunsubscription\s+(?:was\s+|is\s+)?(?:successful|confirmed|complete)",
    r"\byou(?:'ve|\s+have)\s+(?:been\s+)?(?:successfully\s+)?(?:removed|opted\s+out)\b",
    r"\b(?:has|have)\s+been\s+(?:removed|unsubscribed)\s+from\b",
    r"\b(?:preferences|settings)\s+(?:have\s+been|has\s+been|were|are)\s+(?:saved|updated)\b",
    r"\b(?:unsubscribe|opt[\s-]?out)\s+request\s+(?:has\s+been|was|is)\s+"
    r"(?:received|processed|confirmed|complete)",
    r"\bwe(?:'ve|\s+have)\s+(?:received|processed)\s+your\s+(?:unsubscribe|opt[\s-]?out)\b",
    r"\b(?:successfully\s+opted\s+out|opted\s+out\s+successfully)\b",
)), re.I)
ERROR_TEXT = re.compile("|".join((
    r"\b(?:link|token|request)\s+(?:has\s+|is\s+)?(?:expired|invalid)\b",
    r"\binvalid\s+(?:link|token|request|unsubscribe)\b",
    r"\bsomething\s+went\s+wrong\b",
    r"\ban?\s+(?:unexpected\s+)?error\s+(?:has\s+)?occurred\b",
)), re.I)
PAGE_CONTEXT = re.compile(
    r"unsubscrib|opt[\s-]?out|preferences|subscription|mailing\s+list", re.I)
UNSUBSCRIBE_LABEL = re.compile(
    r"\b(?:unsubscribe|opt[\s-]?out|remove\s+me|stop\s+(?:all\s+)?(?:e-?mails?|messages))\b",
    re.I)
CONFIRM_LABEL = re.compile(
    r"^\s*(?:confirm(?:\s+unsubscribe)?|yes(?:[,!.]?\s*(?:unsubscribe(?:\s+me)?|please"
    r"|i'?m\s+sure|remove\s+me))?|continue|i'?m\s+sure)\s*[.!]?\s*$", re.I)
SAVE_LABEL = re.compile(
    r"^\s*(?:save|update|submit|apply)(?:\s+(?:my\s+)?(?:email\s+)?(?:preferences|changes"
    r"|settings|selections?|choices))?\s*[.!]?\s*$", re.I)
NEGATIVE_LABEL = re.compile(
    r"\b(?:keep|stay|cancel|don'?t|do\s+not|resubscribe|re-subscribe|subscribe\s+again"
    r"|undo|sign\s*(?:in|up)|log\s*in|back|manage)\b", re.I)
ALL_OPTION_LABEL = re.compile("|".join((
    r"\b(?:unsubscribe|opt[\s-]?out|remove\s+me)\b.*\ball\b",
    r"\ball\b.*\b(?:unsubscribe|opt[\s-]?out)\b",
    r"\bno\s+longer\s+(?:wish\s+to\s+|want\s+to\s+)?receive\b",
    r"\b(?:do\s+not|don'?t)\s+(?:wish\s+to\s+|want\s+to\s+)?(?:receive|send\s+me|e-?mail\s+me)\b",
)), re.I)
MAX_STEPS = 5
TIME_LIMIT = 90
MODEL_TIME_LIMIT = 300

_CONTROLS_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const clean = t => (t || '').replace(/\s+/g, ' ').trim().slice(0, 160);
  const labelOf = e => {
    let t = e.labels && e.labels.length ? [...e.labels].map(l => l.innerText).join(' ') : '';
    if (!t) t = e.getAttribute('aria-label') || '';
    if (!t) { const l = e.closest('label'); if (l) t = l.innerText; }
    if (!t && e.parentElement) t = e.parentElement.innerText;
    return clean(t); };
  document.querySelectorAll('[data-icw-idx]').forEach(e => e.removeAttribute('data-icw-idx'));
  const forms = [...document.forms];
  const sel = 'button, input[type=submit], input[type=button], input[type=image], [role=button], '
    + 'a[href], input[type=checkbox], input[type=radio], [role=checkbox], [role=radio], [role=switch]';
  const out = [];
  for (const e of document.querySelectorAll(sel)) {
    const tag = e.tagName.toLowerCase(), type = (e.getAttribute('type') || '').toLowerCase();
    const role = (e.getAttribute('role') || '').toLowerCase();
    let kind = 'button';
    if (type === 'checkbox' || role === 'checkbox' || role === 'switch') kind = 'checkbox';
    else if (type === 'radio' || role === 'radio') kind = 'radio';
    else if (tag === 'a' && !role) kind = 'link';
    const shown = vis(e) || (kind !== 'button' && kind !== 'link' && e.labels
      && [...e.labels].some(vis));
    if (!shown || e.disabled || e.getAttribute('aria-disabled') === 'true') continue;
    const label = kind === 'checkbox' || kind === 'radio' ? labelOf(e)
      : clean(e.innerText || e.value || e.getAttribute('aria-label') || e.title || e.alt);
    const form = e.form || e.closest('form');
    const idx = out.length;
    e.setAttribute('data-icw-idx', String(idx));
    out.push({idx, kind, label,
      checked: !!(e.checked || e.getAttribute('aria-checked') === 'true'),
      href: kind === 'link' ? e.href : '',
      form: form ? forms.indexOf(form) : -1,
      form_action: form ? form.action : ''});
  }
  return out; }"""


def classify_text(text: str) -> str | None:
    if CONFIRMED_TEXT.search(text or ""):
        return "confirmed"
    if ERROR_TEXT.search(text or ""):
        return "error"
    return None


def _page_text(page) -> str:
    try:
        return page.inner_text("body", timeout=5000)[:20000]
    except Exception:  # noqa: BLE001 - the page can navigate while we read it
        return ""


def _collect_controls(page) -> list[dict]:
    try:
        return list(page.evaluate(_CONTROLS_JS) or [])
    except Exception:  # noqa: BLE001 - the page can navigate while we read it
        return []


def _control(page, control: dict):
    return page.locator(f"[data-icw-idx='{int(control['idx'])}']")


def _is_all_option(control: dict) -> bool:
    if control["kind"] not in ("checkbox", "radio"):
        return False
    label = control["label"]
    return bool(ALL_OPTION_LABEL.search(label) or (
        control["kind"] == "radio" and UNSUBSCRIBE_LABEL.search(label)
        and not NEGATIVE_LABEL.search(label)))


def _allowed_action(control: dict, page_url: str) -> str | None:
    """Return the label tier of an allowed button or link, or None."""
    if control["kind"] not in ("button", "link"):
        return None
    label = control["label"]
    if not label or len(label) > 60 or NEGATIVE_LABEL.search(label):
        return None
    if control["kind"] == "link":
        href = control.get("href") or ""
        if not href.lower().startswith("https:") or _origin(href) != _origin(page_url):
            return None
    if UNSUBSCRIBE_LABEL.search(label):
        return "unsubscribe"
    if CONFIRM_LABEL.match(label):
        return "confirm"
    if control["kind"] == "button" and SAVE_LABEL.match(label):
        return "save"
    return None


def pick_action(controls: list[dict], page_url: str, changed: bool,
                email_form: int = -1) -> tuple[dict | None, str]:
    """Pick the next control with fixed rules. Return (control, problem)."""
    tiers = {"unsubscribe": [], "confirm": [], "save": []}
    for control in controls:
        tier = _allowed_action(control, page_url)
        if tier is not None:
            tiers[tier].append(control)
    if not changed:
        tiers["save"] = []
    for name in ("unsubscribe", "confirm", "save"):
        found = tiers[name]
        if len(found) > 1 and email_form >= 0:
            found = [c for c in found if c.get("form") == email_form] or found
        if len(found) > 1:
            labels = {c["label"].lower() for c in found}
            forms = {c.get("form") for c in found}
            if len(labels) == 1 and len(forms) == 1:
                found = found[:1]
        if len(found) == 1:
            return found[0], ""
        if found:
            return None, "The page has more than one possible unsubscribe button."
    return None, "The page has no clear unsubscribe button."


def model_candidates(controls: list[dict], page_url: str) -> list[dict]:
    """Controls that the model can choose. The label rules still apply."""
    out = []
    for control in controls:
        if _is_all_option(control) or _allowed_action(control, page_url) is not None:
            out.append(control)
    return out[:20]


def _model_text(text: str, email_address: str) -> str:
    text = re.sub(r"https?://\S+", "[link]", text or "")
    text = re.sub(re.escape(email_address), "[mailbox address]", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip()[:3000]


def _act(page, control: dict) -> bool:
    """Do one action. Return True when the page sent a request or changed."""
    locator = _control(page, control)
    if control["kind"] in ("checkbox", "radio"):
        if not control.get("checked"):
            try:
                locator.check(timeout=5000)
            except Exception:  # noqa: BLE001 - styled inputs can hide the native control
                locator.evaluate("(e) => { if (!e.checked) e.click(); }")
        return True
    requests = []

    def sent(request):
        if request.method == "POST" or request.is_navigation_request():
            requests.append(request)

    before = page.url
    page.on("request", sent)
    try:
        locator.click(timeout=15000)
        for _ in range(20):
            if requests:
                break
            page.wait_for_timeout(100)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:  # noqa: BLE001 - a page without navigation is normal
            pass
        page.wait_for_timeout(1500)
    finally:
        page.remove_listener("request", sent)
    return bool(requests) or page.url != before


def run_steps(page, email_address: str, auto_submit: bool, chooser=None,
              max_steps: int = MAX_STEPS, clock=time.monotonic,
              report=None) -> tuple[str, str]:
    """Work through an unsubscribe page. Return (status, message).

    Statuses: confirmed, submitted (request sent, no confirmation), filled,
    and manual. ``report`` gets a short text for each action, for the UI.
    """
    def note(text: str) -> None:
        if report is not None:
            report(text)

    deadline = clock() + (TIME_LIMIT if chooser is None else MODEL_TIME_LIMIT)
    sent = False
    clicked = set()
    for number in range(1, max_steps + 1):
        note(f"Step {number}: reading the page")
        text = _page_text(page)
        state = classify_text(text)
        if state == "confirmed":
            return "confirmed", "The page confirms the unsubscribe request."
        if state == "error":
            return "manual", "The page shows an error. Check the page."
        if _needs_manual_step(page):
            return "manual", "The page needs a login, CAPTCHA, or another manual step."
        if not auto_submit:
            filled, problem = _fill_email(page, email_address)
            if problem:
                return "manual", problem
            if filled:
                return "filled", "The email field is filled. Submit the form on the page."
            control, _ = pick_action(_collect_controls(page), page.url, False)
            if control is not None:
                return "manual", (
                    f'The page is ready. Click "{control["label"]}" on the page, or turn on '
                    '"Submit the unsubscribe form automatically" so the app clicks it.')
            return "manual", "Use the controls on the page to unsubscribe."
        if clock() > deadline:
            break
        if not PAGE_CONTEXT.search(text):
            if sent:
                break
            return "manual", "The page does not look like an unsubscribe page."
        filled, problem = _fill_email(page, email_address)
        if problem:
            return "manual", problem
        controls = _collect_controls(page)
        email_form = -1
        if filled:
            try:
                email_form = int(_email_candidates(page)[0].evaluate(
                    "(e) => { const f = e.form || e.closest('form');"
                    " return f ? [...document.forms].indexOf(f) : -1; }"))
            except Exception:  # noqa: BLE001 - use the page-level rules
                email_form = -1
        options = [c for c in controls if _is_all_option(c)]
        changed = filled
        if len(options) > 1 and chooser is None:
            return "manual", "The page has more than one unsubscribe option."
        if len(options) == 1:
            if not options[0].get("checked"):
                note(f'Step {number}: selecting "{options[0]["label"]}"')
                _act(page, options[0])
            changed = True
        control, problem = pick_action(controls, page.url, changed, email_form)
        if control is None and chooser is not None:
            candidates = model_candidates(controls, page.url)
            if not candidates:
                return "manual", problem
            note(f"Step {number}: asking the local AI model which control to use")
            try:
                choice = chooser(_model_text(text, email_address), candidates)
            except RuntimeError as exc:
                return "manual", f"The AI model could not choose a control: {exc}"
            if choice is None or not 0 <= choice < len(candidates):
                return "manual", "The AI model found no clear unsubscribe control."
            control = candidates[choice]
        if control is None:
            if sent:
                break
            return "manual", problem
        if control.get("form_action") and _origin(control["form_action"]) != _origin(page.url):
            return "manual", "The form sends data to another site. Submit it manually."
        if _needs_manual_step(page):
            return "manual", "The page needs a login, CAPTCHA, or another manual step."
        if control["kind"] in ("checkbox", "radio"):
            note(f'Step {number}: selecting "{control["label"]}"')
            _act(page, control)
            continue
        key = (page.url, control["label"].lower())
        if key in clicked:
            break
        clicked.add(key)
        note(f'Step {number}: clicking "{control["label"]}"')
        if not _act(page, control):
            return "manual", "The page did not respond to the unsubscribe button."
        sent = True
    if sent:
        if classify_text(_page_text(page)) == "confirmed":
            return "confirmed", "The page confirms the unsubscribe request."
        return "submitted", ("The page got the request, but it shows no confirmation. "
                             "Check the page.")
    return "manual", "The page needs more steps than the app allows. Finish it manually."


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
              on_confirmed=None, chooser=None) -> BrowserJob:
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
                    job.message = "Loading the unsubscribe page"
                    page.goto(target, wait_until="domcontentloaded", timeout=30000)
                    try:
                        page.wait_for_load_state("load", timeout=10000)
                    except PlaywrightTimeoutError:
                        pass
                    page.wait_for_timeout(1000)
                    if blocked:
                        job.status, job.message = "manual", blocked[-1]
                    else:
                        def report(text):
                            job.message = text

                        job.status, job.message = run_steps(
                            page, email_address, auto_submit, chooser=chooser,
                            report=report)
                        if blocked and job.status != "confirmed":
                            job.status, job.message = "manual", blocked[-1]
                    ticks = 0
                    while not job.stop.is_set() and not page.is_closed():
                        if job.status == "confirmed":
                            if on_confirmed is not None:
                                try:
                                    on_confirmed()
                                except Exception as exc:  # noqa: BLE001 - keep the window state
                                    job.message += f" Could not mark the sender as done: {exc}"
                            # Show the confirmation briefly, then close the window
                            # so that the next unsubscribe page can open.
                            for _ in range(16):
                                if job.stop.is_set() or page.is_closed():
                                    break
                                page.wait_for_timeout(250)
                            job.stop.set()
                            break
                        try:
                            page.wait_for_timeout(250)
                        except PlaywrightError:
                            if not page.is_closed():
                                raise
                            break
                        ticks += 1
                        # The user can finish the page by hand. Record the result
                        # only when the page shows a confirmation.
                        if ticks % 4 == 0 and classify_text(_page_text(page)) == "confirmed":
                            job.status = "confirmed"
                            job.message = "The page confirms the unsubscribe request."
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
