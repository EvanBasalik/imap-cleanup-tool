"""Parse ``List-Unsubscribe`` headers and perform one-click unsubscribes.

A bulk sender's ``List-Unsubscribe`` header (RFC 2369) holds one or more URIs in
angle brackets, e.g.::

    <mailto:unsub@list.example?subject=unsubscribe>, <https://example/u?id=abc>

There are three cases, with different automation levels:

* **mailto:** - unsubscribe by **sending an email** to that address (we use the
  active SMTP profile). Fully automatic.
* **https + ``List-Unsubscribe-Post: List-Unsubscribe=One-Click``** (RFC 8058) -
  unsubscribe with a single **HTTPS POST**. Fully automatic.
* **https without one-click** - usually a confirmation page; it **can't be
  automated** reliably, so we just hand back the link to open.

Standard library only (``urllib`` for the POST; the e-mail send lives in
``notifications``). No third-party deps.
"""

from __future__ import annotations

import base64
import binascii
import email.header
import json
import re
import urllib.parse
import urllib.request

_URI_RE = re.compile(r"<([^>]+)>")


def validate_email_address(email_address: str) -> None:
    if not re.fullmatch(r"[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+",
                        email_address or ""):
        raise ValueError("The connected account must have a valid email address.")


def unwrap_safelinks(url: str) -> str:
    """Return the destination of an Outlook Safe Links URL, else ``url``."""
    for _ in range(3):
        if not isinstance(url, str):
            return url
        parsed = urllib.parse.urlsplit(url.strip())
        host = (parsed.hostname or "").lower()
        if (parsed.scheme != "https" or parsed.path not in ("", "/")
                or not host.endswith(".safelinks.protection.outlook.com")):
            return url
        urls = urllib.parse.parse_qs(parsed.query).get("url", [])
        if len(urls) != 1 or not urls[0].strip():
            return url
        url = urls[0].strip()
    return url


def prefill_coach_url(url: str, email_address: str) -> str:
    """Open a Coach unsubscribe page with the connected email address."""
    validate_email_address(email_address)
    error = "Paste a supported Coach unsubscribe URL."
    for _ in range(3):
        if not isinstance(url, str) or len(url) > 16384 or any(
                c in url for c in "\r\n\t"):
            raise ValueError(error)
        parsed = urllib.parse.urlsplit(url.strip())
        if (parsed.scheme != "https" or parsed.username or parsed.password
                or parsed.port not in (None, 443)):
            raise ValueError(error)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        host = parsed.hostname or ""
        if host.endswith(".safelinks.protection.outlook.com") and parsed.path == "/":
            urls = query.get("url", [])
            if len(urls) != 1:
                raise ValueError(error)
            url = urls[0]
        elif host == "e.mk.emna.coachoutlet.com" and parsed.path.startswith("/c2/"):
            tokens = query.get("jwtP", [])
            if len(tokens) != 1:
                raise ValueError(error)
            try:
                # The payload supplies a candidate URL, not a trusted destination.
                token = tokens[0]
                payload = json.loads(base64.b64decode(
                    token + "=" * (-len(token) % 4), altchars=b"-_", validate=True))
                url = payload["linkUrl"]
            except (ValueError, binascii.Error, KeyError, TypeError) as exc:
                raise ValueError(error) from exc
        elif host == "d.mk.emna.coach.com" and parsed.path == "/optout/index.php":
            ids = query.get("mcID", [])
            if len(ids) != 1 or not re.fullmatch(r"[A-Za-z0-9:._-]+", ids[0]):
                raise ValueError(error)
            params = {
                "mcID": ids[0],
                "style": "https://assets.coach.com/na/cordial/crdl_unsubscribe_coh.css",
                "email": email_address,
            }
            return urllib.parse.urlunsplit((
                "https", "d.mk.emna.coach.com", "/optout/index.php",
                urllib.parse.urlencode(params), ""))
        else:
            raise ValueError(error)
    raise ValueError(error)


def _decode_mime_words(value: str) -> str:
    """Decode RFC 2047 encoded-words in a header value.

    Some senders MIME-encode their ``List-Unsubscribe`` (e.g.
    ``=?us-ascii?Q?=3Cmailto=3A...?=``), which hides the ``<...>`` URIs from a
    plain regex. Returns the input unchanged if it isn't encoded or on any error.
    """
    if not value or "=?" not in value:
        return value or ""
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except Exception:  # pylint: disable=broad-exception-caught
        return value


def parse_list_unsubscribe(value: str, post: str = "") -> dict:
    """Parse a ``List-Unsubscribe`` (+ ``List-Unsubscribe-Post``) into parts.

    Returns ``{"mailto": str|None, "http": str|None, "oneclick": bool}`` -
    the first mailto: URI, the first http(s) URI, and whether RFC 8058 one-click
    POST is advertised (``post`` contains ``List-Unsubscribe=One-Click``).
    """
    value = _decode_mime_words(value)
    mailto = http = None
    for uri in _URI_RE.findall(value or ""):
        # A folded header can put a line break inside <...>. RFC 2369 says to
        # ignore whitespace there.
        u = re.sub(r"\s+", "", uri)
        low = u.lower()
        if low.startswith("mailto:") and mailto is None:
            mailto = u
        elif (low.startswith("http://") or low.startswith("https://")) \
                and http is None:
            http = u
    oneclick = "one-click" in (post or "").lower()
    return {"mailto": mailto, "http": http, "oneclick": bool(oneclick and http)}


def parse_mailto(uri: str) -> tuple[str, str, str]:
    """Split a ``mailto:addr?subject=..&body=..`` URI into (to, subject, body)."""
    rest = uri[len("mailto:"):] if uri.lower().startswith("mailto:") else uri
    addr, _, query = rest.partition("?")
    params = urllib.parse.parse_qs(query)
    subject = (params.get("subject") or ["unsubscribe"])[0]
    body = (params.get("body") or ["unsubscribe"])[0]
    # Header values cannot hold line breaks. Old saved links can have them.
    to = re.sub(r"\s+", "", urllib.parse.unquote(addr))
    subject = " ".join(subject.split()) or "unsubscribe"
    return to, subject, body


_ONE_CLICK_BODY = b"List-Unsubscribe=One-Click"
_ONE_CLICK_HEADERS = {"Content-Type": "application/x-www-form-urlencoded",
                      "User-Agent": "imap-cleanup-tool"}


class _RepostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects while keeping the One-Click **POST + body**.

    urllib's default downgrades a 301/302/303 POST to a bodyless GET (which
    would drop ``List-Unsubscribe=One-Click`` and silently no-op the
    unsubscribe), and won't auto-follow a 307/308 that carries a body. Some
    RFC 8058 endpoints sit behind a redirect, so we re-issue the same POST to
    the new location instead. The parent still enforces the redirect-count caps.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = newurl.replace(" ", "%20")
        if not newurl.lower().startswith(("http://", "https://")):
            return None                         # don't follow to other schemes
        return urllib.request.Request(
            newurl, data=_ONE_CLICK_BODY, method="POST",
            headers=dict(_ONE_CLICK_HEADERS),
            origin_req_host=req.origin_req_host, unverifiable=True)


def http_one_click(url: str, timeout: int = 15) -> bool:
    """RFC 8058 one-click unsubscribe: POST ``List-Unsubscribe=One-Click``.

    Follows redirects **as POST** (keeping the body) via ``_RepostRedirect``.
    Returns True on a 2xx response, False otherwise. Never raises - any network
    error is reported as a failure to the caller.
    """
    req = urllib.request.Request(
        url, data=_ONE_CLICK_BODY, method="POST",
        headers=dict(_ONE_CLICK_HEADERS))
    opener = urllib.request.build_opener(_RepostRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:  # pylint: disable=broad-exception-caught
        return False
