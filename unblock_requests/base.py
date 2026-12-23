"""What the session and the fetch ways share."""
import logging
from typing import Any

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


class SessionJar(RequestsCookieJar):
    """``session.cookies``. Where a name is in the jar more than once, one
    cookie of that name without a domain is the program's, so it is the answer."""

    def _find_no_duplicates(self, name, domain=None, path=None):
        try:
            return super()._find_no_duplicates(name, domain, path)
        except CookieConflictError:
            own = [c.value for c in self
                   if c.name == name and not c.domain and path in (None, c.path)]
            if domain is None and len(own) == 1:
                return own[0]
            raise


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
