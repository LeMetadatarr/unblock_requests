"""Fetch with curl_cffi, which has the TLS fingerprint of a browser."""
import io
import ipaddress
import time
from http.client import HTTPMessage
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies

import requests
from requests.cookies import (MockRequest, MockResponse, RequestsCookieJar,
                              get_cookie_header, merge_cookies)
from requests.models import Response
from requests.structures import CaseInsensitiveDict
from requests.utils import requote_uri, resolve_proxies, select_proxy

from unblock_requests.base import _full_url, _make_response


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


class _CurlFetch:
    """The curl_cffi mode of :class:`~unblock_requests.CloudflareSession`."""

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
        (``::ffff:a.b.c.d``) is refused here, in the request URL and in each
        redirect target."""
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
        if send.get("allow_redirects") == "safe" and not configured:
            cr = self._curl_request(method, url, "", **send)  # libcurl has this check
        else:
            cr = self._follow_redirects(method, url, proxies if configured else {}, send)
        resp = _make_response(
            cr.url, content=b"" if "stream" in send else cr.content,
            status=cr.status_code, headers=dict(cr.headers),
            reason=cr.reason or "OK")
        if "stream" in send:
            resp._content, resp._content_consumed = False, False
            resp.raw = _CurlBody(cr)
        return resp

    def _curl_request(self, method: str, url: str, proxy: str, **kwargs) -> Any:
        """One curl_cffi request. An empty *proxy* means a direct connection, and it
        keeps libcurl from reading the environment itself. The cookies are those of
        ``self.cookies``, so curl_cffi keeps none."""
        try:
            return self._curl_session().request(method, url, proxies={"all": proxy},
                                                discard_cookies=True, **kwargs)
        except Exception as error:
            secret = proxy.split("://")[-1].rpartition("@")[0]
            if secret:  # libcurl quotes a proxy URL that it cannot use
                error.args = tuple(a.replace(secret, "***") if isinstance(a, str) else a
                                   for a in error.args)
                error.__cause__, error.__suppress_context__ = None, True
            raise

    def _follow_redirects(self, method: str, url: str, proxies: dict, send: dict) -> Any:
        """Send with curl_cffi, following redirects here: libcurl keeps one proxy
        for every hop and has its own cookie rules, and requests chooses the proxy
        and the cookies of each hop."""
        follow = send.pop("allow_redirects", True)
        url = _full_url(url, send.pop("params", None))
        jar = merge_cookies(merge_cookies(RequestsCookieJar(), self.cookies),
                            send.pop("cookies", None))
        sent = CaseInsensitiveDict(self.headers)
        sent.update(send.get("headers") or {})
        first_host, host = urlsplit(url).hostname, sent.get("Host")
        proxied = bool(proxies)
        if isinstance(send.get("data"), io.BytesIO):
            send["data"] = send["data"].read()  # a 307 or 308 sends it again
        start = time.monotonic()
        for hop in range(self.max_redirects + 1):
            kwargs = dict(send)
            if hop:
                proxies = resolve_proxies(requests.Request(url=url), proxies, self.trust_env)
                # as in libcurl, one time limit covers the whole chain of redirects
                timeout = send["timeout"] if "timeout" in send else self._curl_session().timeout
                total = sum(timeout) if isinstance(timeout, tuple) else timeout
                if total:
                    left = start + total - time.monotonic()
                    if left < 0.001:  # libcurl reads 0 ms as "no limit"
                        raise requests.Timeout(f"timed out after {total} s of redirects")
                    if isinstance(timeout, tuple):
                        connect = min(timeout[0], left)
                        kwargs["timeout"] = (connect, left - connect)
                    else:
                        kwargs["timeout"] = left
            proxy = select_proxy(url, proxies) or ""
            if not proxy and self._anon_guarded:
                raise requests.exceptions.ProxyError(f"no proxy for {url}: nothing was sent")
            prepared = requests.Request(method, url,
                                        headers={"Host": host} if host else {}).prepare()
            if jar:
                cookies = jar
                if urlsplit(url).hostname != first_host:
                    # a cookie without a domain belongs to the host of the request
                    cookies = RequestsCookieJar()
                    for cookie in jar:
                        if cookie.domain:
                            cookies.set_cookie(cookie)
                value = get_cookie_header(cookies, prepared)
                if value:
                    headers = CaseInsensitiveDict(self.headers)
                    headers.update(send.get("headers") or {})
                    own = headers.get("Cookie")
                    headers = CaseInsensitiveDict(send.get("headers") or {})
                    headers["Cookie"] = f"{own}; {value}" if own else value
                    kwargs["headers"] = dict(headers)
            cr = self._curl_request(method, url, proxy, allow_redirects=False, **kwargs)
            if "set-cookie" in cr.headers:
                message = HTTPMessage()
                for value in cr.headers.get_list("set-cookie"):
                    message["Set-Cookie"] = value
                for store in (self.cookies, jar):
                    store.extract_cookies(MockResponse(message), MockRequest(prepared))
            location = cr.headers.get("location")
            if not (follow and location and cr.status_code in (301, 302, 303, 307, 308)):
                return cr
            target = urljoin(url, requote_uri(location))
            if urlsplit(target).scheme not in ("http", "https"):
                raise requests.exceptions.InvalidSchema(f"redirect to {target} refused")
            self._refuse_mapped_literal(target)
            # the headers that requests does not carry over a redirect
            drop = ["Proxy-Authorization"]
            # without a proxy, a Cookie header of the caller stays on its host
            if proxied or urlsplit(target).hostname != urlsplit(url).hostname:
                drop.append("Cookie")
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
                if name in self._curl_session().headers or name in self.headers:
                    headers[name] = None  # no value: the session's header is not sent
            send["headers"] = dict(headers)
            url = target
        raise requests.TooManyRedirects(f"Exceeded {self.max_redirects} redirects.")
