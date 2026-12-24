"""The ``CloudflareSession`` drop-in, which chooses how to fetch each request."""
import io
import os
import re
import threading
from http.cookiejar import CookieJar
from importlib import metadata
from typing import Any, Iterable

import requests
from requests.cookies import RequestsCookieJar
from requests.models import PreparedRequest, Response
from requests.utils import get_netrc_auth, select_proxy

from unblock_requests import browserless, flaresolverr, rotation
from unblock_requests.base import LOG, SessionJar, _DEFAULT_HEADERS, _full_url, _make_response, _with_scheme
from unblock_requests.credentials import (_COOKIE_NAME, _COOKIE_VALUE, _PUBLIC_COOKIES,
                                          _body_has_secret, _has_secret, _scrub,
                                          is_secret_name, redact_url_secrets)  # noqa: F401
from unblock_requests.curl import _CurlFetch
from unblock_requests.detection import (_block_page, _html, _solver_blocked, is_blocked,
                                        is_challenge)
from unblock_requests.ip_family import _SOURCE_ADDRESSES, _FamilyAdapter
from unblock_requests.wayback import _Snapshot, wayback_html, wayback_raw_url  # noqa: F401

# wayback_html reads the endpoint here, where callers patch it
_WAYBACK_AVAILABLE_API = "https://archive.org/wayback/available"
_VALID_MODES = {"requests", "curl_cffi", "wayback", "flaresolverr", "browserless"}

_DIRECT_MODES = {"requests", "curl_cffi"}


def _warn_fallback(error: ImportError) -> None:
    """Warn when an installed ``curl_cffi`` cannot be used."""
    if isinstance(error, ModuleNotFoundError) and error.name == "curl_cffi":
        return  # not installed: requests is the expected way
    try:
        version = metadata.version("curl_cffi")
    except metadata.PackageNotFoundError:
        return
    LOG.warning("curl_cffi %s cannot be used (%s): the request goes out with requests, "
                "without the browser fingerprint", version, error)


class _Hop(threading.local):
    """The request of this thread, as the cookie jar of curl_cffi sees it."""

    def __init__(self) -> None:
        self.foreign = False  # a redirect has led to another host than the first
        self.sent: dict = {}  # cookies without a domain that went out, name -> host
        self.added: list = []  # keys that curl_cffi before 0.16 added to the jar


# name an archived copy also where the attributes are lost: pickle and copy
_ARCHIVE_URL_HEADER = "X-Unblock-Archive-Url"
_ARCHIVE_TIMESTAMP_HEADER = "X-Unblock-Archive-Timestamp"


def _mark_live(resp: Response) -> Response:
    """Give a reply and its history the archive marks, ``None`` and no header
    unless the archive set them."""
    for reply in (*resp.history, resp):
        if vars(reply).setdefault("archive_url", None) is None:
            reply.headers.pop(_ARCHIVE_URL_HEADER, None)  # only the archive sets it
            reply.headers.pop(_ARCHIVE_TIMESTAMP_HEADER, None)
        vars(reply).setdefault("archive_timestamp", None)
    return resp


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


# taken at import: a program can replace requests.Session with CloudflareSession
_ORIGINAL_SESSION = requests.sessions.Session


def _own_session() -> requests.Session:
    """A session for a request of the library itself. ``requests.Session`` makes it,
    so that a class of the caller, such as a proxy or a mock, still applies, unless
    it makes a :class:`CloudflareSession` with no ``request()`` or ``get()`` of its
    own, which would call the library again."""
    session = requests.Session()
    cls = type(session)  # a mock with a spec passes isinstance(), not issubclass()
    if not (issubclass(cls, CloudflareSession) and cls.request is CloudflareSession.request
            and cls.get is CloudflareSession.get):
        return session
    session.close()
    return _ORIGINAL_SESSION()


class CloudflareSession(_CurlFetch, requests.Session):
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
        wayback_timeout:         timeout in seconds of each request to the
                                 archive. ``None`` → 30.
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
        masked_names:            more names that are masked in logs and errors,
                                 and change nothing else, such as a public
                                 ``client_id``.
        masked_patterns:         regular expressions; each match is masked in
                                 logs and errors, also percent-encoded, such as
                                 a token in a path. They change nothing else.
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
                 wayback_timeout: float | None = None,
                 flaresolverr_fallback: bool | None = None,
                 impersonate: str = "chrome",
                 env_prefix: str = "UNBLOCK_REQUESTS",
                 curl_options: dict | None = None,
                 ip_family: str | None = None,
                 timeout: float | None = None,
                 secret_names: Iterable[str] = (),
                 masked_names: Iterable[str] = (),
                 private: bool = False,
                 proxy_secrets: bool = False,
                 masked_patterns: Iterable[str | re.Pattern] = ()) -> None:
        super().__init__()
        if mode is not None and mode.lower() not in _VALID_MODES:
            raise ValueError(f"mode must be one of {sorted(_VALID_MODES)} or None, got {mode!r}")
        if ip_family is not None and ip_family not in _SOURCE_ADDRESSES:
            raise ValueError(f"ip_family must be 'ipv4', 'ipv6' or None, got {ip_family!r}")
        if ip_family and mode and mode.lower() not in _DIRECT_MODES:
            raise ValueError(f"ip_family cannot be combined with mode {mode!r}")
        for option, value in (("secret_names", secret_names), ("masked_names", masked_names),
                              ("masked_patterns", masked_patterns)):
            # a string would be read letter by letter, and hide nothing
            if isinstance(value, (str, bytes, re.Pattern)):
                raise TypeError(f"{option} takes a list or tuple, not one value: "
                                f"write {option}=({value!r},)")
        self.masked_patterns = tuple(re.compile(p) for p in masked_patterns)
        if not all(isinstance(p.pattern, str) for p in self.masked_patterns):
            raise TypeError("masked_patterns takes text patterns, not bytes")
        self.ip_family = ip_family
        self.curl_options = dict(curl_options) if curl_options else None
        if ip_family:
            adapter = _FamilyAdapter(ip_family)
            self.mount("https://", adapter)
            self.mount("http://", adapter)
        self._own_adapters = list(self.adapters.values())
        self._adapter_warned = False
        self._fallback_warned = False
        self._beyond_warned: set = set()
        self.cf_mode = mode.lower() if mode else None
        self.flaresolverr_url = flaresolverr_url
        self.flaresolverr_timeout_ms = flaresolverr_timeout_ms
        self.browserless_url = browserless_url
        self.browserless_timeout_ms = browserless_timeout_ms
        self.wayback_fallback = wayback_fallback
        self.wayback_timeout = wayback_timeout
        self.flaresolverr_fallback = flaresolverr_fallback
        self.impersonate = impersonate
        self.secret_names = frozenset(n.lower() for n in secret_names)
        self.masked_names = frozenset(n.lower() for n in masked_names)
        self.private = private
        self.proxy_secrets = proxy_secrets
        self.env_prefix = env_prefix
        self.timeout = timeout
        self.headers.update(_DEFAULT_HEADERS)
        self._curl: Any = None
        self._curl_lock = threading.Lock()
        self._hop = _Hop()
        self.cookies = SessionJar()

    @property
    def _hidden_names(self) -> frozenset:
        """The names whose values are masked in logs and errors."""
        return self.secret_names | self.masked_names

    #: the wrong ``<PREFIX>_TRANSPORT`` value that was warned about
    _bad_transport: str | None = None

    #: ``anon_requests`` sets it on a session that must send nothing without a proxy
    _anon_guarded = False

    def __getstate__(self) -> dict:
        state = dict(vars(self))
        for name in ("_curl", "_curl_lock", "_hop"):  # they belong to this process
            del state[name]
        return state

    def __setstate__(self, state: dict) -> None:
        state.setdefault("masked_patterns", ())  # pickled by 1.2.5a1 or older
        vars(self).update(state)
        self._curl, self._curl_lock, self._hop = None, threading.Lock(), _Hop()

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
            if env not in _VALID_MODES and env != self._bad_transport:
                self._bad_transport = env
                LOG.warning("%s_TRANSPORT is %r, which is not a mode (%s): the request goes out "
                            "with requests", self.env_prefix,
                            redact_url_secrets(self._env("TRANSPORT")),
                            ", ".join(sorted(_VALID_MODES)))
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
        return bool(kwargs.get("auth") or self.auth or kwargs.get("cert") or self.cert
                    or (self.trust_env and get_netrc_auth(_with_scheme(url)))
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
        """Retry a rate-limited request through rotating proxies; ``None`` keeps the 429."""
        try:
            tries = int(self._env("PROXY_RETRIES") or "5")
        except ValueError:
            tries = 5
        return rotation.fetch(method, url, headers=self.headers, tries=tries, send=kwargs)

    # -- the fetch ways; curl_cffi is in _CurlFetch -----------------------

    def _via_flaresolverr(self, url: str, proxy: str | None = None) -> Response:
        return flaresolverr.fetch(
            url, endpoint=self._fs_url() or "http://localhost:8191",
            timeout_ms=self._fs_timeout(), proxy=proxy,
            jar=self.cookies)

    def _via_browserless(self, url: str) -> Response:
        # "networkidle2" never settles on ad/CF-heavy pages and 408s; default to
        # "load" (still runs the page JS). Override per env <PREFIX>_BROWSERLESS_WAIT
        # (e.g. "domcontentloaded" / "networkidle0").
        return browserless.fetch(
            url, endpoint=self._bl_url() or "http://localhost:3600",
            timeout_ms=self._bl_timeout(), wait=self._env("BROWSERLESS_WAIT") or "load")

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
        return _mark_live(super().send(request, **kwargs))

    def _warn_unused_adapter(self, url: str) -> None:
        """Say once that curl_cffi leaves the caller's adapter for *url* unused."""
        adapter = next((a for prefix, a in self.adapters.items()
                        if url.lower().startswith(prefix.lower())), None)
        if self._adapter_warned or adapter is None or adapter in self._own_adapters:
            return
        self._curl_session()  # ImportError: requests sends, and the adapter applies
        self._adapter_warned = True
        LOG.warning("the %s mounted on this session is not used in curl_cffi mode",
                    type(adapter).__name__)

    def _via_wayback(self, url: str, proxies: dict | None = None) -> Response | None:
        def get(archive_url: str, **kwargs: Any) -> Response:
            # a proxied request stays proxied on its way to the archive, also when
            # no proxy is set for the archive's own scheme or host
            proxy = (self._proxy_for(archive_url, proxies)
                     or self._proxy_for_either_scheme(url, proxies))
            verify = self.merge_environment_settings(
                archive_url, {}, None, None, None)["verify"]
            with _own_session() as session:
                session.trust_env = False  # the proxy choice is already made
                return session.get(archive_url, verify=verify,
                                   proxies={"all": proxy} if proxy else None, **kwargs)

        html = wayback_html(url, headers=dict(self.headers), get=get,
                            timeout=30.0 if self.wayback_timeout is None
                            else self.wayback_timeout)
        if html is None:
            return None
        resp = _make_response(url, content=html.encode("utf-8"))
        if isinstance(html, _Snapshot):
            resp.archive_url = html.archive_url
            resp.archive_timestamp = html.archive_timestamp
            resp.headers[_ARCHIVE_URL_HEADER] = html.archive_url
            if html.archive_timestamp:
                resp.headers[_ARCHIVE_TIMESTAMP_HEADER] = html.archive_timestamp
        return resp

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
            return _mark_live(resp)
        except Exception as exc:
            _scrub(exc, self._hidden_names, private, secret, self.masked_patterns)
            raise

    def _dispatch(self, method: str, url: str, secret: bool, **kwargs) -> Response:
        if type(self.cookies) is RequestsCookieJar:  # one that the program assigned
            self.cookies.__class__ = SessionJar
        if self.timeout is not None:
            kwargs.setdefault("timeout", self.timeout)
        if self.proxy_secrets and self._proxy_on_429():
            rotation.keep_bodies(kwargs)  # the retry sends them a second time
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
            if not (is_get or method.upper() == "HEAD"):
                raise RuntimeError(f"wayback mode sends only GET and HEAD, not {method.upper()}: "
                                   "the archive cannot take it, and the live site is not asked")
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
                    self._warn_unused_adapter(full)
                    resp = self._via_curl(method, url, **kwargs)
                except ImportError as error:
                    if self._curl is not None:
                        raise  # curl_cffi works: a response hook of the program raised
                    if not self._fallback_warned:
                        self._fallback_warned = True
                        _warn_fallback(error)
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
            if mode == "flaresolverr" and is_get and _solver_blocked(resp.text):
                error = RuntimeError("bot challenge served")
                error.response = resp  # for a page that the check takes for a block by mistake
                raise error
            return resp
        except Exception:
            if is_get and not secret and self._do_wayback_fallback():
                resp = self._via_wayback(full, proxies)
                if resp is not None:
                    LOG.warning("the live request failed, so an archived page answers "
                                "for %s", redact_url_secrets(full, self._hidden_names,
                                                           patterns=self.masked_patterns))
                    return resp
            raise
