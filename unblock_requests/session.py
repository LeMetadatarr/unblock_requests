"""The ``CloudflareSession`` drop-in and its transport helpers."""
import html
import io
import ipaddress
import json
import logging
import os
import re
import socket
import time
from http.client import responses
from http.cookiejar import CookieJar
from urllib.parse import parse_qsl, unquote, unquote_plus, urljoin, urlsplit
from urllib.request import getproxies
from typing import Any, Callable, Iterable

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from requests.models import PreparedRequest, Response
from requests.structures import CaseInsensitiveDict
from requests.utils import (get_encoding_from_headers, requote_uri, resolve_proxies,
                            select_proxy)

_WAYBACK_AVAILABLE_API = "http://archive.org/wayback/available"
_VALID_MODES = {"requests", "curl_cffi", "wayback", "flaresolverr", "browserless"}

_DIRECT_MODES = {"requests", "curl_cffi"}

_SECRET_WORDS = frozenset("""key keys apikey accesskey secretkey appkey authkey consumerkey
privatekey clientkey userkey token tokens secret secrets password passwd pwd passkey auth
authorization oauth credential credentials jwt sig signature session sid cookie pass passphrase
bearer""".split())
_SECRET_ENDINGS = ("apikey", "token", "secret", "password", "passwd", "signature",
                   "sessionid", "sessid")
_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+")
# the other reading of a run of capitals: APIkey is API + key
_CAPS_WORD = re.compile(r"[A-Z]+(?=[a-z])|[a-z]+|[A-Z]+")
_TOKEN = re.compile(r"[A-Za-z0-9]{24,}={0,2}")
_HEX = re.compile(r"[0-9A-Fa-f]+")
_YOUTUBE_CHANNEL = re.compile(r"UC[A-Za-z0-9_-]{22}")
# the only request headers that the archive gets
_ARCHIVE_HEADERS = frozenset({"user-agent", "accept", "accept-encoding", "accept-language"})
# The only cookies that may go through the free proxies: consent and age answers.
# A list of secret names can never be complete, so every other cookie is secret.
_PUBLIC_COOKIES = frozenset("""consent socs cookieconsent cookieconsent_status cookie_consent
cookies_accepted cookiesbannerseen optanonconsent optanonalertboxclosed euconsent-v2 gdpr
gdpr_consent age_verified age_gate over18 accessagedisclaimerph
accessagedisclaimeruk""".split())
# image servers put signed, random-looking parts in a path that is public
_IMAGE = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg")
# a second cookie can hide behind a comma, a space or a control character
_COOKIE_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_COOKIE_VALUE = re.compile(r"[^\x00-\x20\x7f-\x9f,;]*")
LOG = logging.getLogger("unblock_requests")


def is_secret_name(name: str | bytes, extra: frozenset = frozenset()) -> bool:
    """Whether a parameter, header or field called *name* holds a credential.
    The name is split into words at punctuation, digits and capitals; *extra*
    adds whole names in lower case."""
    if isinstance(name, bytes):
        name = name.decode("latin-1")
    return name.lower() in extra or any(
        w in _SECRET_WORDS or w.endswith(_SECRET_ENDINGS)
        for w in (word.lower() for word in _WORD.findall(name) + _CAPS_WORD.findall(name)))


def _random_token(text: str) -> bool:
    """Whether *text* looks like a generated token. The guess is narrow, so that
    titles, slugs, file names and hashes are not taken for one: 24 or more
    letters and digits with no separator, with small and capital letters and
    digits, and not only hex."""
    return bool(_TOKEN.fullmatch(text) and not _HEX.fullmatch(text)
                and not _YOUTUBE_CHANNEL.fullmatch(text)
                and re.search("[a-z]", text) and re.search("[A-Z]", text)
                and re.search("[0-9]", text))


def _has_secret(url: str, headers: dict, names: frozenset = frozenset()) -> bool:
    """Whether *url* or *headers* carry a credential: userinfo, a parameter or
    header with a secret name, or a path segment that looks like a token."""
    parts = urlsplit(url)
    if parts.username is not None:
        return True
    for piece in re.split("[&;]", f"{parts.query}&{parts.fragment}"):
        name, equals, _ = piece.partition("=")
        if is_secret_name(unquote_plus(name), names) or (not equals and _random_token(name)):
            return True
    image = parts.path.lower().endswith(_IMAGE)
    for segment in parts.path.split("/"):
        head, *params = unquote(segment).split(";")
        if (not image and _random_token(head)) or any(is_secret_name(p.partition("=")[0], names)
                                      for p in params):
            return True
    # a Cookie header is judged by the names of its cookies, and never goes to the archive
    return any(v is not None and k.lower() not in ("cookie", b"cookie")
               and is_secret_name(k, names) for k, v in headers.items())


def _body_has_secret(data: Any, json_body: Any, files: Any, names: frozenset) -> bool:
    """Whether a request body may carry a credential. A body that cannot be
    read, such as a file or a stream, counts as one."""
    def walk(value: Any) -> bool:
        if isinstance(value, dict):
            return any(is_secret_name(k if isinstance(k, bytes) else str(k), names)
                       or walk(v) for k, v in value.items())
        return isinstance(value, (list, tuple)) and any(walk(v) for v in value)

    if files or walk(json_body):
        return True
    if not data:
        return False
    if isinstance(data, (str, bytes)):
        text = data.decode("latin-1") if isinstance(data, bytes) else data
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = dict(parse_qsl(text, keep_blank_values=True, strict_parsing=False))
            return "=" not in text or walk(parsed)
        return not isinstance(parsed, (dict, list)) or walk(parsed)
    if isinstance(data, (list, tuple)):
        return any(is_secret_name(k, names) for k, _ in data)
    return not isinstance(data, dict) or walk(data)


def redact_url_secrets(text: str, names: frozenset = frozenset(),
                       private: bool = False) -> str:
    """*text* with the credentials of the URLs in it masked: userinfo, secret
    parameters and token-like path segments. *private* masks all that follows
    the host."""
    def param(m: re.Match) -> str:
        secret = is_secret_name(unquote_plus(m[2]), names) or _random_token(m[3])
        return f"{m[1]}{m[2]}=***" if secret and m[3] else m[0]

    text = re.sub(r"(://)[^/?#\s'\"]+@", r"\1***@", text)
    if private:
        return re.sub(r"(https?://[^/?#\s'\"]+|url: )[/?#][^\s'\"]*", r"\1/***", text)
    text = re.sub(r"([?&;#])([^=&;#?/\s'\"]+)=([^&;#\s'\"]*)", param, text)
    return re.sub(r"(?<=[^/]/)[^/?#;\s'\"()]+",
                  lambda m: "***" if _random_token(unquote(m[0])) else m[0], text)


def _scrub(exc: BaseException, names: frozenset, private: bool, secret: bool) -> None:
    """Mask credentials in the text of *exc*. ``exc.request`` and
    ``exc.response`` stay as they are, for the caller."""
    text = str(exc)
    clean = redact_url_secrets(text, names, private)
    if clean != text:
        exc.args = (clean,)
        if isinstance(exc, OSError) and exc.strerror is not None:
            # it prints these instead of args
            del exc.errno, exc.strerror, exc.filename, exc.filename2
    if secret or clean != text:  # the chained errors quote the URL too
        exc.__cause__ = exc.__context__ = None


_FASTLY_TITLE = "client challenge"
# the time that the browser of FlareSolverr gets to pass a Fastly challenge
_FASTLY_WAIT_SECONDS = 3

# A socket bound to one family's wildcard address cannot connect over the other,
# so urllib3 skips every address of the wrong family while resolving.
_SOURCE_ADDRESSES = {"ipv4": ("0.0.0.0", 0), "ipv6": ("::", 0)}


class _FamilyAdapter(HTTPAdapter):
    """``HTTPAdapter`` whose connections use one IP family only."""

    __attrs__ = HTTPAdapter.__attrs__ + ["_source_address"]

    def __init__(self, family: str, *args: Any, **kwargs: Any) -> None:
        self._source_address = _SOURCE_ADDRESSES[family]
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, *args: Any, **pool_kwargs: Any) -> None:
        pool_kwargs["source_address"] = self._source_address
        if self._source_address[0] == "::":
            # keep a v4-mapped literal (::ffff:a.b.c.d) from reaching IPv4
            pool_kwargs["socket_options"] = HTTPConnection.default_socket_options + [
                (socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)]
        super().init_poolmanager(*args, **pool_kwargs)

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        proxy_kwargs["source_address"] = self._source_address
        if self._source_address[0] == "::":
            proxy_kwargs["socket_options"] = HTTPConnection.default_socket_options + [
                (socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)]
        return super().proxy_manager_for(proxy, **proxy_kwargs)


_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


# ---------------------------------------------------------------------------
# stateless helpers
# ---------------------------------------------------------------------------

# markup that only a vendor's challenge or error page carries
_ERROR_PAGE_MARKERS = (
    "cf_chl_opt", "/challenge-platform/h/", "cf-challenge", "cf-error-details", "cf.errors.css",
    "/_fs-ch-", "errors.edgesuite.net", "sucuri website firewall", "generated by wordfence",
    "incapsula incident id",
)
# the captcha page of DataDome or PerimeterX: it loads or holds the captcha, where a normal
# page only names the host in a script
_CAPTCHA_PAGE = re.compile(
    # the host comes before any "=" or "?" of the address; without them a run of "src=" is slow
    r"""\bsrc\s*=\s*["']?[^"'\s<>=?]*(?:captcha-delivery\.com|captcha\.px-cdn\.net)"""
    r"""|\bid\s*=\s*["']?px-captcha""")
# reCAPTCHA, Turnstile and hCaptcha: a wall under a block title, else a form's widget
_CAPTCHA_WIDGETS = ("g-recaptcha", "recaptcha/api.js", "cf-turnstile",
                    "challenges.cloudflare.com/turnstile", "h-captcha")
# the reference line of an Akamai error page, which can be the only sign of a branded one
_AKAMAI_REFERENCE = re.compile(r"reference\s*#\s*\d+\.[0-9a-f]+\.\d+\.[0-9a-f]+")
# what a page about something tells a search engine or a link preview
_CONTENT_METADATA = re.compile(r"""<meta[^<>]+property\s*=\s*["']?og:|application/ld\+json""")
# a page with less visible text than this has almost no content
_ALMOST_EMPTY = 500


def _lower(text: str) -> str:
    """*text* in lower case, for substring tests, with its entities read: Akamai
    writes its reference line in them."""
    # unescape first: "&#65;" is a capital letter
    return (html.unescape(text) if "&" in text else text).lower().replace("\xa0", " ")


def _visible_text(text: str, limit: int) -> str:
    """The start of the text of a page, without tags, scripts, styles and title.
    It reads no further than the first *limit* characters of that text."""
    hidden, shown, size = "", [], 0
    for match in re.finditer(r"<[^<>]*>|[^<]+|<", text):
        part = match.group()
        if part.startswith("<") and part.endswith(">"):
            words = part[1:40].rstrip(">").split()
            tag = words[0].lower().rstrip("/") if words else ""
            if not hidden and tag in ("script", "style", "title"):
                hidden = tag
            elif tag == f"/{hidden}":
                hidden = ""
        elif not hidden:
            words = html.unescape(part).split()
            shown.extend(words)
            size += sum(len(w) + 1 for w in words)
            if size > limit:
                break
    return " ".join(shown)[:limit].lower()


def _has(text: str, markers: tuple) -> bool:
    return any(m in text for m in markers)


def _about_something(lower: str) -> bool:
    return ("og:" in lower or "ld+json" in lower) and bool(_CONTENT_METADATA.search(lower))


def _captcha_page(lower: str) -> bool:
    return "captcha" in lower and bool(_CAPTCHA_PAGE.search(lower))


def _second_sign(text: str, lower: str) -> bool:
    """A song or a book can have the title of a block page, so on a 200 the words
    need more: a vendor's markup, or a page that is not about anything."""
    if _has(lower, _ERROR_PAGE_MARKERS) or _AKAMAI_REFERENCE.search(lower):
        return True
    if _about_something(lower):
        return False
    title = _title(text)
    return (_captcha_page(lower)
            or (_has(lower, _CAPTCHA_WIDGETS)
                and (_has(title, _BLOCK_TITLE_MARKERS) or "just a moment" in title))
            or len(_visible_text(text, _ALMOST_EMPTY)) < _ALMOST_EMPTY)


def _title(text: str) -> str:
    return html.unescape(_page_title(text)).replace("\xa0", " ").strip().lower()


def _challenge_words(text: str) -> bool:
    title = _title(text)
    return (title == _FASTLY_TITLE or "just a moment" in title
            or "just a moment" in _visible_text(text, 1500))


def is_challenge(text: str) -> bool:
    """Heuristically detect a Cloudflare or Fastly interstitial in a response body."""
    # Cloudflare puts its "jsd" script on normal pages too
    head = (text or "")[:1500].lower().replace("challenge-platform/scripts/jsd", "")
    if "cf-mitigated" in head or "challenge-platform" in head or "cf_chl_opt" in head:
        return True
    lower = _lower(text or "")
    if "moment" not in lower and _FASTLY_TITLE not in lower:
        return False
    # Fastly serves its interstitial with HTTP 200 and no header of its own
    return _challenge_words(text) and _second_sign(text, lower)


_BLOCK_TITLE_MARKERS = (
    "access denied", "403 forbidden", "403 - blocked", "error 403",
    "you have been blocked", "request blocked", "attention required",
    "verify you are human", "permission denied", "- 403",
    "your access to this site has been limited", "access to this page has been",
)
# every block phrase holds one of these words
_BLOCK_HINTS = ("access", "403", "blocked", "attention", "verify", "permission")


def _page_title(text: str) -> str:
    # stops at the next tag, so a page of unclosed titles is read in linear time
    m = re.search(r"<title[^<>]*>([^<]*)", text or "", re.IGNORECASE)
    return (m.group(1) if m else "").strip().lower()


def _block_words(text: str) -> bool:
    """A block phrase in the <title>, or near the start of the visible text."""
    return (_has(_title(text), _BLOCK_TITLE_MARKERS)
            or _has(_visible_text(text, 2000), _BLOCK_TITLE_MARKERS))


def is_blocked(text: str) -> bool:
    """Detect a soft block: an access-denied / "403"-style page or a captcha wall
    served with a normal HTTP 200 body (so neither raise_for_status nor
    is_challenge catch it). A block phrase alone is not enough: see
    :func:`_second_sign`. Some vendor pages have no phrase and are known by their
    markup."""
    if not text:
        return False
    lower = _lower(text)
    # markup can split a phrase, so look for its words before the text is read
    if _has(lower, _BLOCK_HINTS) and _block_words(text) and _second_sign(text, lower):
        return True
    akamai = "reference" in lower and _AKAMAI_REFERENCE.search(lower)
    captcha = _captcha_page(lower)
    incapsula = "incapsula incident id" in lower
    if not (akamai or captcha or incapsula) or _about_something(lower):
        return False
    # an article can quote a reference line
    if akamai and "<article" not in lower:
        return True
    return bool(captcha or incapsula) and len(_visible_text(text, _ALMOST_EMPTY)) < _ALMOST_EMPTY


_PEEK = 32768  # block pages are smaller than this


def _html(resp: Response) -> bool:
    """An HTML reply, or one with no content type: the only kind a block page comes as."""
    content_type = resp.headers.get("Content-Type", "").lower()
    return not content_type or "html" in content_type


def _block_page(resp: Response) -> bool:
    """A challenge or block page instead of the reply. Of a streamed curl_cffi
    body only the first bytes are looked at, and they stay unread; a streamed
    requests body is judged by its headers alone."""
    if resp.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    if not _html(resp):
        return False
    whole = True
    if isinstance(resp.raw, _CurlBody) and not resp._content_consumed:
        head, whole = resp.raw.peek(_PEEK)
        text = head.decode(resp.encoding or "utf-8", "replace")
    elif resp.raw is not None and not resp._content_consumed:
        return False
    else:
        text = resp.text
    # the start of a long page looks empty, so is_blocked needs the whole page
    if is_challenge(text) or (whole and is_blocked(text)):
        return True
    # a refusing status is the second sign that the words need
    return resp.status_code in (403, 429, 503) and (_challenge_words(text) or _block_words(text))


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _full_url(url: str, params: Any) -> str:
    """Bake query *params* into *url* using requests' own encoder."""
    if not params:
        return url
    pr = PreparedRequest()
    pr.prepare_url(url, params)
    return pr.url


def wayback_raw_url(snapshot_url: str) -> str:
    """``.../web/<ts>/<original>`` → ``.../web/<ts>id_/<original>`` (raw bytes,
    no Wayback toolbar or link rewriting)."""
    return re.sub(r"(/web/\d+)/", r"\1id_/", snapshot_url, count=1)


def _url_variants(url: str):
    seen = set()
    bare = re.sub(r"^https?://", "", url)
    for candidate in (url, "http://" + bare, "https://" + bare, bare):
        if candidate not in seen:
            seen.add(candidate)
            yield candidate


class _CurlBody(io.RawIOBase):
    """``raw`` of a streamed curl_cffi reply. libcurl has already undone the
    ``Content-Encoding``, so these are the decoded bytes."""

    decode_content = True

    def __init__(self, reply: Any) -> None:
        self._reply = reply
        self._chunks = reply.iter_content()
        self._held = b""

    def _next(self) -> bytes | None:
        try:
            return next(self._chunks, None)
        except Exception as error:  # as requests reports a cut or stalled body
            raise requests.ConnectionError(str(error)) from None

    def peek(self, size: int) -> tuple[bytes, bool]:
        """The first bytes, and whether they are the whole body. They stay unread."""
        while len(self._held) < size:
            chunk = self._next()
            if chunk is None:
                return self._held, True
            self._held += chunk
        return self._held, False

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        while not self._held:
            chunk = self._next()
            if chunk is None:
                self._reply.close()
                return 0
            self._held = chunk
        size = min(len(buffer), len(self._held))
        buffer[:size], self._held = self._held[:size], self._held[size:]
        return size

    def stream(self, amt: int | None = None, decode_content: bool | None = None):
        """As urllib3: ``iter_content`` gets each block when it arrives."""
        while data := self.read(amt or 65536):
            yield data

    def close(self) -> None:
        self._reply.close()
        super().close()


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


def wayback_html(url: str, *, timeout: float = 30.0,
                 headers: dict | None = None,
                 get: Callable[..., Response] | None = None) -> str | None:
    """Return the latest Wayback Machine snapshot of *url* as raw HTML, or
    ``None`` if the archive has no usable capture. archive.org is not
    Cloudflare-gated, so plain ``requests`` is used, or *get* (a
    ``requests.get`` work-alike) when the caller routes the fetches itself.
    A *url* or *headers* with a credential give ``None``: nothing is sent.
    Of *headers*, only the user agent and the ``Accept`` ones are sent."""
    if _has_secret(url, headers or {}):
        return None
    headers = {k: v for k, v in (headers or {}).items()
               if isinstance(k, str) and k.lower() in _ARCHIVE_HEADERS}
    headers = headers or _DEFAULT_HEADERS
    get = get or requests.get
    snap = None
    for candidate in _url_variants(url):
        try:
            meta = get(_WAYBACK_AVAILABLE_API, params={"url": candidate},
                                headers=headers, timeout=timeout).json()
        except Exception:
            continue
        snap = (meta.get("archived_snapshots", {}) or {}).get("closest")
        if snap and snap.get("available") and snap.get("url"):
            break
        snap = None
    if not snap:
        return None
    try:
        r = get(wayback_raw_url(snap["url"]), headers=headers, timeout=timeout)
        r.raise_for_status()
    except Exception:
        return None
    return r.text


def _solver_proxy(proxy: str) -> dict[str, str]:
    """The ``proxy`` field of a FlareSolverr request. Its browser takes the
    credentials apart from the URL, and has no ``socks5h`` scheme (its
    ``socks5`` already resolves names at the proxy)."""
    parts = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    scheme = "socks5" if parts.scheme == "socks5h" else parts.scheme
    field = {"url": f"{scheme}://{parts.netloc.rpartition('@')[2]}"}
    if parts.username is not None:
        field["username"] = unquote(parts.username)
        field["password"] = unquote(parts.password or "")
    return field


def _flaresolverr_extract(data: dict) -> str:
    if data.get("status") != "ok":
        raise RuntimeError(f"FlareSolverr error: {data.get('message') or data.get('status')}")
    return (data.get("solution") or {}).get("response", "")


# ---------------------------------------------------------------------------
# the Session subclass
# ---------------------------------------------------------------------------

class CloudflareSession(requests.Session):
    """A :class:`requests.Session` that transparently bypasses Cloudflare.

    Args:
        mode:                    ``"requests"`` / ``"curl_cffi"`` / ``"wayback"``
                                 / ``"flaresolverr"`` / ``"browserless"``. ``None`` → resolve from
                                 the environment, then auto (FlareSolverr if a
                                 URL is configured, browserless if a URL is set, else curl_cffi).
        flaresolverr_url:        FlareSolverr base URL (e.g.
                                 ``"http://localhost:8191"``).
        flaresolverr_timeout_ms: per-request solve budget (default 60000).
        browserless_url:         Browserless base URL (e.g.
                                 ``"http://localhost:3600"``).
        browserless_timeout_ms:  per-request render timeout (default 60000).
        wayback_fallback:        fall back to the Wayback Machine when a live
                                 GET is blocked. ``None`` → read the env flag.
        flaresolverr_fallback:   keep the fast (curl_cffi) path, but escalate a
                                 blocked GET (challenge / 403 / 503) to a one-off
                                 FlareSolverr solve. Needs ``flaresolverr_url``.
                                 ``None`` → read the env flag.
        impersonate:             curl_cffi browser target (default ``"chrome"``).
        curl_options:            ``{CurlOpt: value}`` passed to the curl_cffi
                                 session this object creates.
        ip_family:               ``"ipv4"`` / ``"ipv6"`` / ``None``. Restricts
                                 every connection of this session to one IP
                                 family: curl's IP resolve option in curl_cffi
                                 mode, a source-address adapter in requests
                                 mode. A pinned session never leaves the family,
                                 so the Wayback, FlareSolverr and proxy
                                 fallbacks are off and the ``wayback``,
                                 ``flaresolverr`` and ``browserless`` modes are
                                 refused. The connection is bound to the family's
                                 wildcard address, so a literal IP of the other
                                 family fails in either mode, redirects included;
                                 only http(s) redirects are followed.
        env_prefix:              namespace for the env fallbacks (default
                                 ``"UNBLOCK_REQUESTS"``): ``<PREFIX>_TRANSPORT``,
                                 ``<PREFIX>_FLARESOLVERR_URL``,
                                 ``<PREFIX>_FLARESOLVERR_TIMEOUT``,
                                 ``<PREFIX>_BROWSERLESS_URL``,
                                 ``<PREFIX>_BROWSERLESS_TIMEOUT``,
                                 ``<PREFIX>_WAYBACK_FALLBACK``,
                                 ``<PREFIX>_FLARESOLVERR_FALLBACK``.
        timeout:                 default ``timeout`` in seconds for
                                 ``request()``. A per-request ``timeout``
                                 wins. ``send()`` and the wayback and solver
                                 fetches do not use it.
        secret_names:            more query parameter and header names that mark
                                 a request as carrying a credential. Such a
                                 request is never sent to the Wayback Machine or
                                 through rotating proxies. Names are matched by
                                 word: ``key``, ``token``, ``auth`` and the like.
        private:                 treat every request as carrying a credential,
                                 for a key in the path that no name shows. Also
                                 an argument of one request:
                                 ``get(url, private=True)``.
        proxy_secrets:           let a request with a credential go through the
                                 rotating free proxies of ``PROXY_ON_429``.
    """

    def __init__(self, *, mode: str | None = None,
                 flaresolverr_url: str | None = None,
                 flaresolverr_timeout_ms: int | None = None,
                 browserless_url: str | None = None,
                 browserless_timeout_ms: int | None = None,
                 wayback_fallback: bool | None = None,
                 flaresolverr_fallback: bool | None = None,
                 impersonate: str = "chrome",
                 env_prefix: str = "UNBLOCK_REQUESTS",
                 curl_options: dict | None = None,
                 ip_family: str | None = None,
                 timeout: float | None = None,
                 secret_names: Iterable[str] = (),
                 private: bool = False,
                 proxy_secrets: bool = False) -> None:
        super().__init__()
        if mode is not None and mode.lower() not in _VALID_MODES:
            raise ValueError(f"mode must be one of {sorted(_VALID_MODES)} or None, got {mode!r}")
        if ip_family is not None and ip_family not in _SOURCE_ADDRESSES:
            raise ValueError(f"ip_family must be 'ipv4', 'ipv6' or None, got {ip_family!r}")
        if ip_family and mode and mode.lower() not in _DIRECT_MODES:
            raise ValueError(f"ip_family cannot be combined with mode {mode!r}")
        self.ip_family = ip_family
        self.curl_options = dict(curl_options) if curl_options else None
        if ip_family:
            adapter = _FamilyAdapter(ip_family)
            self.mount("https://", adapter)
            self.mount("http://", adapter)
        self.cf_mode = mode.lower() if mode else None
        self.flaresolverr_url = flaresolverr_url
        self.flaresolverr_timeout_ms = flaresolverr_timeout_ms
        self.browserless_url = browserless_url
        self.browserless_timeout_ms = browserless_timeout_ms
        self.wayback_fallback = wayback_fallback
        self.flaresolverr_fallback = flaresolverr_fallback
        self.impersonate = impersonate
        self.secret_names = frozenset(n.lower() for n in secret_names)
        self.private = private
        self.proxy_secrets = proxy_secrets
        self.env_prefix = env_prefix
        self.timeout = timeout
        self.headers.update(_DEFAULT_HEADERS)
        self._curl: Any = None

    def close(self) -> None:
        """Close the underlying ``requests`` adapters *and* the lazily-created
        curl_cffi session (a separate native curl handle that ``Session.close()``
        does not know about and would otherwise leak)."""
        if self._curl is not None:
            self._curl.close()
            self._curl = None
        super().close()

    # -- config resolution (explicit kwarg > env > default) ----------------

    def _env(self, suffix: str) -> str:
        return os.environ.get(f"{self.env_prefix}_{suffix}", "").strip()

    def _fs_url(self) -> str:
        return self.flaresolverr_url or self._env("FLARESOLVERR_URL")

    def _fs_timeout(self) -> int:
        if self.flaresolverr_timeout_ms is not None:
            return self.flaresolverr_timeout_ms
        return int(self._env("FLARESOLVERR_TIMEOUT") or "60000")

    def _bl_url(self) -> str:
        return self.browserless_url or self._env("BROWSERLESS_URL")

    def _bl_timeout(self) -> int:
        if self.browserless_timeout_ms is not None:
            return self.browserless_timeout_ms
        return int(self._env("BROWSERLESS_TIMEOUT") or "60000")

    def _resolved_mode(self) -> str:
        if self.cf_mode:
            return self.cf_mode
        env = self._env("TRANSPORT").lower()
        if env:
            if self.ip_family and env not in _DIRECT_MODES:
                raise ValueError(f"ip_family cannot be combined with transport {env!r}")
            return env
        if self.ip_family:
            return "curl_cffi"
        # A solver URL normally selects flaresolverr mode — UNLESS the fallback
        # flag is set, in which case the URL is escalation-only and the fast
        # curl_cffi path stays the default.
        if self._fs_url() and not self._flaresolverr_fallback_flag():
            return "flaresolverr"
        if self._bl_url():
            return "browserless"
        return "curl_cffi"

    def _do_wayback_fallback(self) -> bool:
        if self.ip_family:
            return False
        if self.wayback_fallback is not None:
            return self.wayback_fallback
        return _truthy(self._env("WAYBACK_FALLBACK"))

    def _flaresolverr_fallback_flag(self) -> bool:
        """The escalate-on-block opt-in (kwarg or ``<PREFIX>_FLARESOLVERR_FALLBACK``
        env), independent of whether a solver URL is configured."""
        if self.flaresolverr_fallback is not None:
            return self.flaresolverr_fallback
        return _truthy(self._env("FLARESOLVERR_FALLBACK"))

    def _do_flaresolverr_fallback(self) -> bool:
        """Whether a blocked GET (challenge / 403 / 503) should escalate to a
        one-off FlareSolverr solve — needs both the flag and a solver URL."""
        if self.ip_family:
            return False
        return bool(self._fs_url()) and self._flaresolverr_fallback_flag()

    def _carries_secret(self, url: str, kwargs: dict) -> bool:
        """Whether the URL, the authentication or a header holds a credential.
        Cookies do not count here: the archive never gets them."""
        headers = {**self.headers, **(kwargs.get("headers") or {})}
        return bool(kwargs.get("auth") or self.auth
                    or _has_secret(_full_url(url, self.params), headers, self.secret_names))

    def _private_cookie(self, kwargs: dict) -> str | None:
        """The name of a cookie that goes through a free proxy with this request
        and is not a consent or age answer, or ``None``. A proxied request
        takes the ``Cookie`` header and ``cookies=``, never the session jar."""
        pairs: list[tuple[Any, ...]] = []
        for headers in (self.headers, kwargs.get("headers") or {}):
            for key, value in headers.items():
                if key.lower() not in ("cookie", b"cookie") or value is None:
                    continue
                if isinstance(value, bytes):
                    value = value.decode("latin-1")
                parts = str(value).removesuffix(";").split(";")
                for n, part in enumerate(parts):
                    pairs.append(tuple((part[1:] if n and part[:1] == " " else part)
                                       .partition("=")))
        given = kwargs.get("cookies") or {}
        items = ([(c.name, c.value) for c in given] if isinstance(given, CookieJar)
                 else dict(given).items())
        pairs += [(name, "=", value) for name, value in items]
        for name, equals, value in pairs:
            if isinstance(name, bytes):
                name = name.decode("latin-1")
            if isinstance(value, bytes):
                value = value.decode("latin-1")
            # what is no name may be a value, so it is not shown
            if not equals or not _COOKIE_NAME.fullmatch(str(name)):
                return "(not a name=value pair)"
            if (name.lower() not in _PUBLIC_COOKIES or name.lower() in self.secret_names
                    or not _COOKIE_VALUE.fullmatch(str(value))):
                return name
        return None

    def _may_use_free_proxies(self, secret: bool, kwargs: dict) -> bool:
        if self.proxy_secrets:
            return True
        if secret or _body_has_secret(kwargs.get("data"), kwargs.get("json"),
                                      kwargs.get("files"), self.secret_names):
            return False
        cookie = self._private_cookie(kwargs)
        if cookie is not None:
            LOG.warning("not retried through the free proxies: cookie %r is not a "
                        "consent or age cookie (proxy_secrets=True allows it)", cookie)
        return cookie is None

    def _proxy_on_429(self) -> bool:
        """Opt-in (env ``<PREFIX>_PROXY_ON_429``): on a rate-limit, retry through
        rotating proxies via anon_requests."""
        if self.ip_family:
            return False
        return _truthy(self._env("PROXY_ON_429"))

    def _via_proxies(self, method: str, url: str, **kwargs) -> Response | None:
        """Retry a rate-limited request through rotating proxies (anon_requests).

        Returns the first non-429 response, or ``None`` if there is none (the
        caller then keeps the original 429). A warning names why the retry could
        not start. Uses plain ``requests`` sessions behind the proxies (no
        recursion back into CloudflareSession).
        """
        try:
            from anon_requests import ProxyType, RotatingProxySession
        except ImportError as error:
            LOG.warning("429 not retried through proxies: anon_requests cannot be "
                        "imported (%s)", error)
            return None
        import requests as _rq
        try:
            tries = int(self._env("PROXY_RETRIES") or "5")
        except ValueError:
            tries = 5
        try:
            rps = RotatingProxySession(proxy_type=ProxyType.SOCKS5, validate=True,
                                       session_factory=_rq.Session)
        except TypeError:  # before 1.0 it has no session_factory
            LOG.warning("429 not retried through proxies: the installed anon_requests "
                        "is too old, install anon_requests>=2.0.0a1")
            return None
        except Exception as error:
            # the type only: the text of a proxy error can quote its password
            LOG.warning("429 not retried through proxies: no proxy found (%s)",
                        type(error).__name__)
            return None
        try:
            rps.headers.update(self.headers)
            for _ in range(max(1, tries)):
                try:
                    r = rps.request(method, url, **kwargs)
                except Exception:
                    continue
                if r.status_code != 429:
                    return r
        finally:
            try:
                rps.close()
            except Exception:
                pass
        return None

    # -- per-mode fetchers (all return requests.Response) ------------------

    def _curl_session(self):
        if self._curl is None:
            from curl_cffi import requests as cffi  # type: ignore[import]
            from curl_cffi.const import CurlIpResolve, CurlOpt  # type: ignore[import]
            options = dict(self.curl_options or {})
            if self.ip_family:
                v4 = self.ip_family == "ipv4"
                # Name resolution is restricted by IPRESOLVE; the local bind makes
                # the kernel refuse any connection of the other family, whatever
                # form the target address is written in (decimal, hex, mapped...),
                # including redirect targets. http(s) only, as for any redirect.
                options[CurlOpt.IPRESOLVE] = CurlIpResolve.V4 if v4 else CurlIpResolve.V6
                options[CurlOpt.INTERFACE] = "host!0.0.0.0" if v4 else "host!::"
                options[CurlOpt.PROTOCOLS_STR] = "http,https"
                options[CurlOpt.REDIR_PROTOCOLS_STR] = "http,https"
            # NO_PROXY is applied by the requests rules in _via_curl, so libcurl's
            # own reading of it must not drop a proxy chosen there
            options.setdefault(CurlOpt.NOPROXY, "")
            self._curl = cffi.Session(impersonate=self.impersonate, curl_options=options)
            self._curl.headers.update(self.headers)
        return self._curl

    def _refuse_mapped_literal(self, url: str) -> None:
        """libcurl cannot make an IPv6 socket v6-only, so a v4-mapped literal
        (``::ffff:a.b.c.d``) in the request URL is refused here. Redirect targets
        are followed by libcurl and are not checked."""
        if self.ip_family != "ipv6":
            return
        try:
            ip = ipaddress.ip_address((urlsplit(url).hostname or "").split("%")[0])
        except ValueError:
            return
        if ip.version == 6 and ip.ipv4_mapped is not None:
            raise requests.ConnectionError(
                f"{url} is an IPv4-mapped address; this session is pinned to ipv6")

    def _via_curl(self, method: str, url: str, **kwargs) -> Response:
        self._refuse_mapped_literal(url)
        allowed = {"params", "data", "json", "headers", "cookies", "timeout",
                   "allow_redirects"}
        send = {k: v for k, v in kwargs.items() if k in allowed}
        stream = kwargs.get("stream")
        if self.stream if stream is None else stream:
            send["stream"] = True
        per_request = kwargs.get("proxies") or {}
        full = _full_url(url, send.get("params"))
        proxies = self.merge_environment_settings(
            full, dict(per_request), None, None, None)["proxies"]
        configured = (any(per_request.values()) or any(self.proxies.values())
                      or (self.trust_env and any(k != "no" for k in getproxies())))
        if configured:
            cr = self._follow_through_proxies(method, url, proxies, send)
        else:
            # an empty proxy keeps libcurl from reading the environment itself
            cr = self._curl_request(method, url, "", **send)
        resp = _make_response(
            getattr(cr, "url", url), content=b"" if "stream" in send else cr.content,
            status=cr.status_code, headers=dict(cr.headers),
            reason=getattr(cr, "reason", "") or "OK")
        if "stream" in send:
            resp._content, resp._content_consumed = False, False
            resp.raw = _CurlBody(cr)
        return resp

    def _curl_request(self, method: str, url: str, proxy: str, **kwargs) -> Any:
        """One curl_cffi request. An empty *proxy* means a direct connection."""
        try:
            return self._curl_session().request(method, url, proxies={"all": proxy}, **kwargs)
        except Exception as error:
            secret = proxy.split("://")[-1].rpartition("@")[0]
            if secret:  # libcurl quotes a proxy URL that it cannot use
                error.args = tuple(a.replace(secret, "***") if isinstance(a, str) else a
                                   for a in error.args)
                error.__cause__, error.__suppress_context__ = None, True
            raise

    def _follow_through_proxies(self, method: str, url: str, proxies: dict, send: dict) -> Any:
        """Send with curl_cffi, following redirects here: libcurl keeps one proxy
        for every hop, and requests chooses one for each hop."""
        follow = send.pop("allow_redirects", True)
        url = _full_url(url, send.pop("params", None))
        # as in libcurl, one time limit covers the whole chain of redirects
        timeout = send.pop("timeout", self._curl_session().timeout)
        total = sum(timeout) if isinstance(timeout, tuple) else timeout
        deadline = time.monotonic() + total if total else None
        for hop in range(self.max_redirects + 1):
            if hop:
                proxies = resolve_proxies(requests.Request(url=url), proxies, self.trust_env)
            if deadline:
                left = deadline - time.monotonic()
                if left < 0.001:  # libcurl reads 0 ms as "no limit"
                    raise requests.Timeout(f"timed out after {total} s of redirects")
                if isinstance(timeout, tuple):
                    connect = min(timeout[0], left)
                    send["timeout"] = (connect, left - connect)
                else:
                    send["timeout"] = left
            else:
                send["timeout"] = timeout
            cr = self._curl_request(method, url, select_proxy(url, proxies) or "",
                                    allow_redirects=False, **send)
            location = cr.headers.get("location")
            if not (follow and location and cr.status_code in (301, 302, 303, 307, 308)):
                return cr
            target = urljoin(url, requote_uri(location))
            if urlsplit(target).scheme not in ("http", "https"):
                raise requests.exceptions.InvalidSchema(f"redirect to {target} refused")
            self._refuse_mapped_literal(target)
            # the headers that requests does not carry over a redirect
            drop = ["Cookie", "Proxy-Authorization"]
            if cr.status_code not in (307, 308):
                if (cr.status_code == 301 and method.upper() == "POST") \
                        or (cr.status_code != 301 and method.upper() != "HEAD"):
                    method = "GET"
                send.pop("data", None)
                send.pop("json", None)
                drop += ["Content-Length", "Content-Type", "Transfer-Encoding"]
            if self.should_strip_auth(url, target):
                drop.append("Authorization")
            if "stream" in send:
                cr.close()
            headers = CaseInsensitiveDict(send.get("headers") or {})
            for name in drop:
                headers.pop(name, None)
                if name in self._curl_session().headers:
                    headers[name] = None  # no value: the session's header is not sent
            if urlsplit(target).hostname != urlsplit(url).hostname:
                send.pop("cookies", None)
            send["headers"] = dict(headers)
            url = target
        raise requests.TooManyRedirects(f"Exceeded {self.max_redirects} redirects.")

    def _via_flaresolverr(self, url: str, proxy: str | None = None) -> Response:
        endpoint = (self._fs_url() or "http://localhost:8191").rstrip("/")
        timeout_ms = self._fs_timeout()
        payload = {"cmd": "request.get", "url": url, "maxTimeout": timeout_ms}
        if proxy:
            # FlareSolverr drives the headless browser through this proxy — so a
            # rotated proxy (e.g. from anon_requests) reaches the solved request.
            payload["proxy"] = _solver_proxy(proxy)

        def solve(**extra: Any) -> tuple[str, int, list[dict]]:
            resp = requests.post(f"{endpoint}/v1", json={**payload, **extra},
                                 timeout=timeout_ms / 1000 + 30)
            resp.raise_for_status()
            data = resp.json()
            html = _flaresolverr_extract(data)
            solution = data.get("solution") or {}
            return html, solution.get("status") or 200, solution.get("cookies") or []

        html, status, cookies = solve()
        if _page_title(html) == _FASTLY_TITLE:
            # FlareSolverr does not know the Fastly page and returns it before the
            # browser has passed it
            html, status, cookies = solve(waitInSeconds=_FASTLY_WAIT_SECONDS)
        jar = self.cookies if self._curl is None else self._curl.cookies
        for cookie in cookies:
            # the pass is valid for each page of the site, so the next request needs no solver
            if cookie["name"].startswith("_fs_ch_"):
                jar.set(cookie["name"], cookie["value"], domain=cookie["domain"])
        return _make_response(url, content=html.encode("utf-8"), status=status,
                              reason=responses.get(status, ""))

    def _via_browserless(self, url: str) -> Response:
        endpoint = (self._bl_url() or "http://localhost:3600").rstrip("/")
        timeout_ms = self._bl_timeout()
        # "networkidle2" never settles on ad/CF-heavy pages and 408s; default to
        # "load" (still runs the page JS). Override per env <PREFIX>_BROWSERLESS_WAIT
        # (e.g. "domcontentloaded" / "networkidle0").
        wait = self._env("BROWSERLESS_WAIT") or "load"
        body = {"url": url, "gotoOptions": {"waitUntil": wait, "timeout": timeout_ms}}
        resp = requests.post(f"{endpoint}/content", json=body, timeout=timeout_ms / 1000 + 30)
        resp.raise_for_status()
        return _make_response(url, content=resp.content)

    def _curl_option_proxy(self) -> str | None:
        """The proxy the caller put in ``curl_options``; it beats every other one."""
        if not self.curl_options:
            return None
        from curl_cffi.const import CurlOpt  # type: ignore[import]
        proxy = self.curl_options.get(CurlOpt.PROXY)
        return (proxy.decode() if isinstance(proxy, bytes) else proxy) or None

    def _proxy_for(self, url: str, proxies: dict | None = None) -> str | None:
        """The proxy for *url*: ``curl_options``, else what requests would choose
        from the per-request *proxies*, the environment and ``self.proxies``."""
        merged = self.merge_environment_settings(
            url, dict(proxies or {}), None, None, None)["proxies"]
        return self._curl_option_proxy() or select_proxy(url, merged) or None

    def _proxy_for_either_scheme(self, url: str, proxies: dict | None = None) -> str | None:
        """The one proxy for a browser, which follows a page from http to https and
        back: the proxy for the scheme of *url*, else the one for the other scheme."""
        scheme, _, rest = url.partition("://")
        other = "http" if scheme.lower() == "https" else "https"
        return self._proxy_for(url, proxies) or self._proxy_for(f"{other}://{rest}", proxies)

    def send(self, request: PreparedRequest, **kwargs: Any) -> Response:
        own = self._curl_option_proxy()
        if own:
            kwargs["proxies"] = {"http": own, "https": own}
        return super().send(request, **kwargs)

    def _via_wayback(self, url: str, proxies: dict | None = None) -> Response | None:
        def get(archive_url: str, **kwargs: Any) -> Response:
            # a proxied request stays proxied on its way to the archive, also when
            # no proxy is set for the archive's own scheme or host
            proxy = (self._proxy_for(archive_url, proxies)
                     or self._proxy_for_either_scheme(url, proxies))
            verify = self.merge_environment_settings(
                archive_url, {}, None, None, None)["verify"]
            with requests.Session() as session:
                session.trust_env = False  # the proxy choice is already made
                return session.get(archive_url, verify=verify,
                                   proxies={"all": proxy} if proxy else None, **kwargs)

        html = wayback_html(url, headers=dict(self.headers), get=get)
        if html is None:
            return None
        return _make_response(url, content=html.encode("utf-8"))

    # -- the one override that makes the whole Session cloudflare-aware ----

    def request(self, method: str, url: str, *, private: bool = False,
                **kwargs) -> Response:  # type: ignore[override]
        private = private or self.private
        secret = private
        try:
            full = _full_url(url, kwargs.get("params"))
            secret = private or self._carries_secret(full, kwargs)
            resp = self._dispatch(method, url, secret, **kwargs)
            stream = kwargs.get("stream")
            if (self.stream if stream is None else stream) and resp.raw is None:
                resp.raw = io.BytesIO(resp.content)  # a solver or archive page
            return resp
        except Exception as exc:
            _scrub(exc, self.secret_names, private, secret)
            raise

    def _dispatch(self, method: str, url: str, secret: bool, **kwargs) -> Response:
        if self.timeout is not None:
            kwargs.setdefault("timeout", self.timeout)
        mode = self._resolved_mode()
        full = _full_url(url, kwargs.get("params"))
        is_get = method.upper() == "GET"
        proxies = kwargs.get("proxies")

        if mode == "browserless" and is_get and self._proxy_for_either_scheme(full, proxies):
            # its /content call has no proxy field, so the browser would go direct
            raise requests.exceptions.ProxyError(
                f"browserless mode cannot send {full} through the configured proxy; "
                "use another mode, or remove the proxy for this host (NO_PROXY, "
                "trust_env=False or proxies)")

        if mode == "wayback":
            if secret:
                raise RuntimeError("the request carries a credential, so it is not "
                                   "sent to the Wayback Machine")
            resp = self._via_wayback(full, proxies)
            if resp is None:
                raise RuntimeError(f"no Wayback Machine snapshot available for {full}")
            return resp

        try:
            if mode == "flaresolverr" and is_get:
                resp = self._via_flaresolverr(
                    full, proxy=self._proxy_for_either_scheme(full, proxies))
            elif mode == "browserless" and is_get:
                resp = self._via_browserless(full)
            elif mode == "curl_cffi":
                try:
                    resp = self._via_curl(method, url, **kwargs)
                except ImportError:
                    resp = super().request(method, url, **kwargs)  # curl_cffi absent
            else:
                resp = super().request(method, url, **kwargs)
            # a blocked GET (a challenge, or an HTML 403 / 503) can escalate to the
            # solver (opt-in), keeping the happy path fast; a served challenge then
            # falls through to the Wayback fallback. A JSON 403 / 503 is a real
            # reply of the service, so it keeps its status.
            blocked = is_get and mode != "flaresolverr" and _block_page(resp)
            if is_get and mode != "flaresolverr" \
                    and (blocked or (resp.status_code in (403, 503) and _html(resp))):
                if self._do_flaresolverr_fallback():
                    try:
                        solved = self._via_flaresolverr(
                            full, proxy=self._proxy_for_either_scheme(full, proxies))
                        if not is_challenge(solved.text) and not is_blocked(solved.text):
                            resp.close()
                            return solved
                    except Exception:
                        pass
                if blocked:
                    resp.close()
                    raise RuntimeError("bot challenge served")
            # rate-limited → optionally retry through rotating proxies (opt-in)
            # a proxy of the caller is never swapped for a rotated one
            if resp.status_code == 429 and self._proxy_on_429() \
                    and not self._proxy_for_either_scheme(full, proxies) \
                    and self._may_use_free_proxies(secret, kwargs):
                proxied = self._via_proxies(method, url, **kwargs)
                if proxied is not None:
                    return proxied
            return resp
        except Exception:
            if is_get and not secret and self._do_wayback_fallback():
                resp = self._via_wayback(full, proxies)
                if resp is not None:
                    return resp
            raise
