"""What the session and the fetch ways share."""
import logging
import re
from contextlib import contextmanager
from http.cookiejar import CookieJar
from typing import Any, Iterator

from requests.cookies import CookieConflictError, RequestsCookieJar
from requests.models import PreparedRequest, Response
from requests.structures import CaseInsensitiveDict
from requests.utils import get_encoding_from_headers

LOG = logging.getLogger("unblock_requests")

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


@contextmanager
def marking_replies(jar: CookieJar) -> Iterator[None]:
    """Mark the cookies that the block puts into *jar* as cookies of a reply."""
    with jar._cookies_lock:
        before = {(c.domain, c.path, c.name): c for c in jar}
        yield
        for cookie in jar:
            old = before.get((cookie.domain, cookie.path, cookie.name))
            # curl_cffi before 0.16 writes back also the cookies that it only sent
            echo = old and old.value == cookie.value and not getattr(old, "from_reply", False)
            if cookie is not old and not echo:
                cookie.from_reply = True


class SessionJar(RequestsCookieJar):
    """``session.cookies``. Where a name is in the jar more than once, one
    cookie of that name that no reply set is the program's, so it is the answer."""

    def make_cookies(self, response, request):
        cookies = super().make_cookies(response, request)
        for cookie in cookies:
            cookie.from_reply = True
        return cookies

    def copy(self):
        jar = type(self)()
        jar.set_policy(self.get_policy())
        jar.update(self)
        return jar

    def _find_no_duplicates(self, name, domain=None, path=None):
        try:
            return super()._find_no_duplicates(name, domain, path)
        except CookieConflictError:
            own = [c.value for c in self if c.name == name and path in (None, c.path)
                   and not getattr(c, "from_reply", False)]
            if domain is None and len(own) == 1:
                return own[0]
            raise


def _with_scheme(url: str) -> str:
    """*url* with ``http://`` when it has no scheme, as libcurl reads it."""
    return url if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*://", url) else f"http://{url}"


def _full_url(url: str, params: Any) -> str:
    """Bake query *params* into *url* using requests' own encoder."""
    if not params:
        return url
    pr = PreparedRequest()
    pr.prepare_url(url, params)
    return pr.url


def _make_response(url: str, *, content: bytes, status: int = 200,
                   headers: dict | None = None, reason: str = "OK",
                   request: PreparedRequest | None = None) -> Response:
    """Build a genuine :class:`requests.Response` from raw bytes."""
    r = Response()
    r.status_code = status
    r._content = content
    r._content_consumed = True     # the body is in memory: iter_content and close never touch raw
    r.url = url
    r.reason = reason
    r.headers = CaseInsensitiveDict(headers or {"Content-Type": "text/html; charset=utf-8"})
    # Mirror requests' own Session.send(): only trust an *explicitly declared*
    # charset from the Content-Type header. get_encoding_from_headers() falls
    # back to ISO-8859-1 for any text/* response with no charset param (per
    # RFC 2616 §3.7.1) — that default is wrong for the modern web, where
    # Cloudflare-fronted sites routinely serve UTF-8 with no charset in the
    # header. Leaving .encoding as None makes requests' Response.text property
    # fall back to chardet-based apparent_encoding instead of mojibake-ing
    # every undeclared-charset UTF-8 page as Latin-1.
    content_type = r.headers.get("Content-Type", "")
    if "charset=" in content_type.lower():
        r.encoding = get_encoding_from_headers(r.headers)
    else:
        r.encoding = None
    if request is not None:
        r.request = request
    return r
