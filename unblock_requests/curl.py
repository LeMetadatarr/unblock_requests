"""Fetch with curl_cffi, which has the TLS fingerprint of a browser."""
import io
import ipaddress
import time
from http.cookiejar import CookieJar, parse_ns_headers
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies

import requests
from requests.cookies import cookiejar_from_dict
from requests.models import Response
from requests.structures import CaseInsensitiveDict
from requests.utils import requote_uri, resolve_proxies, select_proxy

from unblock_requests.base import SessionJar, _full_url, _make_response
from unblock_requests.credentials import redact_url_secrets
from unblock_requests.curl_errors import as_requests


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
            from curl_cffi import CurlError  # type: ignore[import]
            if not isinstance(error, CurlError):
                raise requests.ConnectionError(str(error)) from None
            message = redact_url_secrets(str(error))
            translated = as_requests(error, message=message, body=True)
            raise translated from (error if message == str(error) else None)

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


def _set_cookies(reply: Any) -> list:
    """The ``Set-Cookie`` headers of *reply*, each as a list of pairs."""
    if "set-cookie" not in reply.headers:
        return []
    return parse_ns_headers(reply.headers.get_list("set-cookie"))


def _without_replaced(cookies: Any, reply: Any, url: str, target: str) -> Any:
    """``cookies=`` for the next hop, without the names that *reply* set for it."""
    from curl_cffi.requests import Cookies  # type: ignore[import]
    from unblock_requests.curl_cookies import covers
    here, there = urlsplit(url), urlsplit(target)
    names = set()
    for pairs in _set_cookies(reply):
        attributes = dict(pairs[1:])
        path = attributes.get("path") or here.path.rpartition("/")[0] or "/"
        if covers(attributes.get("domain") or here.hostname, there.hostname) \
                and f"{there.path or '/'}/".startswith(f"{path.rstrip('/')}/"):
            names.add(pairs[0][0])
    if not names:
        return cookies
    kept = Cookies()
    kept.update(cookies)  # a copy: the jar of the caller stays
    for name in names:
        kept.delete(name)
    return kept


class _CurlFetch:
    """The curl_cffi mode of :class:`~unblock_requests.CloudflareSession`."""

    def _curl_session(self):
        with self._curl_lock:
            if self._curl is not None:
                return self._curl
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
            from unblock_requests.curl_cookies import SessionCookies
            curl = cffi.Session(impersonate=self.impersonate, curl_options=options)
            curl._cookies = SessionCookies(self)  # the setter would copy the jar
            curl.headers.update(self.headers)
            self._curl = curl  # last: another thread uses it at once
            return curl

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
        # a session of anon_requests has to see each hop, also with no proxy set
        if configured or self._anon_guarded:
            cr = self._follow_through_proxies(method, url, proxies, send)
        else:
            # an empty proxy keeps libcurl from reading the environment itself
            cr = self._curl_request(method, url, "", **send)
        resp = _make_response(
            cr.url, content=b"" if "stream" in send else cr.content,
            status=cr.status_code, headers=dict(cr.headers),
            reason=cr.reason or "OK")
        if "stream" in send:
            resp._content, resp._content_consumed = False, False
            resp.raw = _CurlBody(cr)
        return resp

    def _curl_request(self, method: str, url: str, proxy: str, *, foreign: bool = False,
                      **kwargs) -> Any:
        """One curl_cffi request. An empty *proxy* means a direct connection.
        *foreign* marks a redirect to another host than the first."""
        if not isinstance(self.cookies, CookieJar):
            self.cookies = cookiejar_from_dict(self.cookies, SessionJar())
        self._hop.foreign, self._hop.sent, self._hop.added = foreign, {}, []
        try:
            reply = self._curl_session().request(method, url, proxies={"all": proxy}, **kwargs)
            if self._hop.added and kwargs.get("cookies"):
                self._forget_request_cookies(reply, kwargs["cookies"])
            return reply
        except Exception as error:
            secret = proxy.split("://")[-1].rpartition("@")[0]
            if secret:  # libcurl quotes a proxy URL that it cannot use
                error.args = tuple(a.replace(secret, "***") if isinstance(a, str) else a
                                   for a in error.args)
                error.__cause__, error.__context__ = None, None
            if isinstance(error, ImportError):
                raise
            from curl_cffi import CurlError  # type: ignore[import]
            if not isinstance(error, CurlError):
                raise
            raise as_requests(
                error, message=str(error), proxy=proxy,
                response=self._reply_of(error),
                request=self._request_of(method, url, kwargs)) from error

    def _request_of(self, method: str, url: str, sent: dict):
        """The request of an error, without its body."""
        headers = {**self.headers, **(sent.get("headers") or {})}
        headers = {k: v for k, v in headers.items() if v is not None}
        try:
            return requests.Request(method.upper(), url, headers=headers,
                                    params=sent.get("params")).prepare()
        except (requests.RequestException, ValueError):
            return requests.Request(method.upper(), url, headers=headers)

    @staticmethod
    def _reply_of(error: Exception) -> Response | None:
        reply = getattr(error, "response", None)
        if reply is None or not reply.status_code:
            return None
        return _make_response(reply.url, content=reply.content, status=reply.status_code,
                              headers=dict(reply.headers), reason=reply.reason or "")

    def _forget_request_cookies(self, reply: Any, given: Any) -> None:
        """curl_cffi before 0.16 writes ``cookies=`` into the jar. Drop them,
        except where the reply set the name itself."""
        from curl_cffi.requests import Cookies  # type: ignore[import]
        sent = {(c.name, c.value) for c in Cookies(given).jar}
        named = {pairs[0][0] for pairs in _set_cookies(reply)}
        for cookie in [c for c in self.cookies if (c.domain, c.path, c.name) in self._hop.added]:
            if (cookie.name, cookie.value) in sent and cookie.name not in named:
                self.cookies.clear(cookie.domain, cookie.path, cookie.name)

    def _follow_through_proxies(self, method: str, url: str, proxies: dict, send: dict) -> Any:
        """Send with curl_cffi, following redirects here: libcurl keeps one proxy
        for every hop, and requests chooses one for each hop."""
        follow = send.pop("allow_redirects", True)
        url = _full_url(url, send.pop("params", None))
        first_host = urlsplit(url).hostname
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
            proxy = select_proxy(url, proxies) or ""
            if not proxy and self._anon_guarded:
                raise requests.exceptions.ProxyError(f"no proxy for {url}: nothing was sent")
            cr = self._curl_request(method, url, proxy, allow_redirects=False,
                                    foreign=urlsplit(url).hostname != first_host, **send)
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
                if CaseInsensitiveDict({**self.headers, **headers}).get("Host"):
                    headers["Host"] = urlsplit(target).netloc.rpartition("@")[2]
            elif send.get("cookies"):
                send["cookies"] = _without_replaced(send["cookies"], cr, url, target)
            send["headers"] = dict(headers)
            url = target
        raise requests.TooManyRedirects(f"Exceeded {self.max_redirects} redirects.")
