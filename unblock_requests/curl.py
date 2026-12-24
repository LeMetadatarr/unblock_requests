"""Fetch with curl_cffi, which has the TLS fingerprint of a browser."""
import io
import ipaddress
import json
import numbers
import os
import time
from http.cookiejar import CookieJar, parse_ns_headers
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies

import requests
from requests.cookies import RequestsCookieJar, cookiejar_from_dict, merge_cookies
from requests.hooks import dispatch_hook
from requests.models import PreparedRequest, Response
from requests.sessions import merge_hooks, merge_setting
from requests.structures import CaseInsensitiveDict
from requests.utils import get_netrc_auth, requote_uri, resolve_proxies, select_proxy

from unblock_requests.base import LOG, SessionJar, _full_url, _make_response, _with_scheme
from unblock_requests.credentials import is_secret_name, redact_url_secrets
from unblock_requests.curl_errors import as_requests


class _CurlBody(io.RawIOBase):
    """``raw`` of a streamed curl_cffi reply. libcurl has already undone the
    ``Content-Encoding``, so these are the decoded bytes."""

    decode_content = True

    def __init__(self, reply: Any, names: frozenset, patterns: tuple) -> None:
        self._reply, self._names, self._patterns = reply, names, patterns
        self._chunks = reply.iter_content()
        self._held = b""

    def _next(self) -> bytes | None:
        try:
            return next(self._chunks, None)
        except Exception as error:  # as requests reports a cut or stalled body
            from curl_cffi import CurlError  # type: ignore[import]
            if not isinstance(error, CurlError):
                raise requests.ConnectionError(str(error)) from None
            message = redact_url_secrets(str(error), self._names, patterns=self._patterns)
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


def _body(body: Any) -> bytes | str | None:
    """The body of a prepared request in one piece: curl_cffi takes no file
    object and no generator."""
    if body is None or isinstance(body, (str, bytes)):
        return body
    if hasattr(body, "read"):
        return body.read()
    return b"".join(part.encode() if isinstance(part, str) else part for part in body)


# the options of requests.Session.request
_OPTIONS = frozenset({"params", "data", "headers", "cookies", "files", "auth", "timeout",
                      "allow_redirects", "proxies", "hooks", "stream", "verify", "cert", "json"})


def _require_target(target: str) -> None:
    """``ImportError``, so that requests sends, when curl_cffi does not know *target*."""
    from curl_cffi import Curl  # type: ignore[import]
    from curl_cffi.requests.impersonate import normalize_browser_type  # type: ignore[import]
    probe = Curl()
    try:
        if probe.impersonate(normalize_browser_type(target)) != 0:
            raise ImportError(f"it does not know the impersonate target {target}")
    finally:
        probe.close()


def _header_value(value: Any) -> Any:
    """*value* as ``requests`` takes it; curl_cffi also takes numbers and
    leading spaces."""
    if isinstance(value, numbers.Number):
        return str(value)
    if isinstance(value, str):
        return value.lstrip(" \t")
    if isinstance(value, bytes):
        return value.lstrip(b" \t")
    return value


class _CurlFetch:
    """The curl_cffi mode of :class:`~unblock_requests.CloudflareSession`."""

    def _curl_session(self):
        with self._curl_lock:
            curl = self._curl  # one look: close() of another thread does not wait
            if curl is not None:
                return curl
            from curl_cffi import __version__ as version  # type: ignore[import]
            from curl_cffi import requests as cffi  # type: ignore[import]
            from curl_cffi.const import CurlOpt  # type: ignore[import]
            release = tuple(int(part) for part in version.split(".")[:2])
            if release < (0, 9):
                raise ImportError("curl_cffi 0.9.0 or later is needed")
            if release < (0, 11) and self.impersonate:
                _require_target(self.impersonate)
            options = dict(self.curl_options or {})
            if self.ip_family:
                # older releases do not have it, so only a pinned session asks
                from curl_cffi.const import CurlIpResolve  # type: ignore[import]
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
            # each request brings its headers, so a change of self.headers counts
            curl = cffi.Session(impersonate=self.impersonate, curl_options=options)
            curl._cookies = SessionCookies(self)  # the setter would copy the jar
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

    def _prepare(self, method: str, url: str, kwargs: dict) -> PreparedRequest:
        """The request as ``requests.Session`` would send it, without cookies:
        the jar of curl_cffi and ``cookies=`` give those."""
        url = _with_scheme(url)
        auth = kwargs.get("auth")
        if self.trust_env and not auth and not self.auth:
            auth = get_netrc_auth(url)
        headers = merge_setting(kwargs.get("headers"), self.headers,
                                dict_class=CaseInsensitiveDict)
        headers = CaseInsensitiveDict({k: _header_value(v) for k, v in headers.items()})
        rest = dict(method=method.upper(), url=url,
                    params=merge_setting(kwargs.get("params"), self.params),
                    auth=merge_setting(auth, self.auth),
                    hooks=merge_hooks(kwargs.get("hooks"), self.hooks))
        prepared = PreparedRequest()
        try:
            prepared.prepare(headers=headers, files=kwargs.get("files"),
                             data=kwargs.get("data"), json=kwargs.get("json"), **rest)
        except requests.exceptions.InvalidJSONError:  # NaN, which curl_cffi sends
            headers.setdefault("Content-Type", "application/json")
            prepared.prepare(headers=headers, data=json.dumps(kwargs["json"]), **rest)
        return prepared

    def _beyond_curl(self, prepared: PreparedRequest, kwargs: dict, verify: Any) -> str | None:
        """What of this request curl_cffi cannot do, or ``None``."""
        given = (merge_hooks(kwargs.get("hooks"), self.hooks) or {}).get("response") or []
        given = [given] if callable(given) else list(given)
        if any(hook not in given for hook in prepared.hooks["response"]):
            return "an auth that answers the reply, such as digest auth"
        if isinstance(verify, str) and os.path.isdir(verify):
            return "a directory of CA certificates"
        return None

    def _via_curl(self, method: str, url: str, **kwargs) -> Response:
        self._refuse_mapped_literal(url)
        self._curl_session()  # before the body is read: without curl_cffi, requests sends
        for name in sorted(set(kwargs) - _OPTIONS - self._beyond_warned):
            self._beyond_warned.add(name)
            LOG.warning("%s is not an option of a request: it is not used", name)
        prepared = self._prepare(method, url, kwargs)
        per_request = kwargs.get("proxies") or {}
        settings = self.merge_environment_settings(
            prepared.url, dict(per_request), kwargs.get("stream"),
            kwargs.get("verify"), kwargs.get("cert"))
        proxies, verify, cert = settings["proxies"], settings["verify"], settings["cert"]
        beyond = self._beyond_curl(prepared, kwargs, verify)
        if beyond:
            return self._send_with_requests(prepared, beyond, kwargs, settings)

        data = _body(prepared.body)
        for name in ("Content-Length", "Transfer-Encoding"):  # libcurl counts the body
            prepared.headers.pop(name, None)
        headers = dict(prepared.headers)
        # no value: a header that the program removed is not sent by curl_cffi either
        for name, value in (kwargs.get("headers") or {}).items():
            if value is None:
                headers[name] = None
        # the content type of a body is the one that curl_cffi gives to what the
        # caller passed; a header, so that it also stays after a redirect
        given = kwargs.get("data")
        if data is None and given is not None and not kwargs.get("files") \
                and kwargs.get("json") is None:
            data = given  # "" or {}: curl_cffi gives these a content type too
        if "content-type" not in CaseInsensitiveDict(headers):
            if isinstance(given, (str, bytes)) and given:
                headers["Content-Type"] = "application/octet-stream"
            elif isinstance(given, io.BytesIO):
                headers["Content-Type"] = "application/x-www-form-urlencoded"
        send = {k: v for k, v in kwargs.items()
                if k in ("cookies", "timeout", "allow_redirects")}
        send["headers"] = headers
        if data is not None:
            send["data"] = data
        if verify is False or isinstance(verify, str):
            send["verify"] = verify
        if cert:
            send["cert"] = cert
        if settings["stream"]:
            send["stream"] = True
        configured = (any(per_request.values()) or any(self.proxies.values())
                      or (self.trust_env and any(k != "no" for k in getproxies())))
        # libcurl would send credentials on to another host, so this follows then
        credentials = "Authorization" in prepared.headers
        # a session of anon_requests has to see each hop, also with no proxy set
        if configured or credentials or self._anon_guarded:
            cr = self._follow_through_proxies(
                prepared.method, prepared.url, proxies if configured else {}, send,
                as_libcurl=not (configured or self._anon_guarded))
        else:
            # an empty proxy keeps libcurl from reading the environment itself
            cr = self._curl_request(prepared.method, prepared.url, "",
                                    max_redirects=self.max_redirects, **send)
        resp = _make_response(
            cr.url, content=b"" if "stream" in send else cr.content,
            status=cr.status_code, headers=dict(cr.headers),
            reason=cr.reason or "OK")
        if "stream" in send:
            resp._content, resp._content_consumed = False, False
            resp.raw = _CurlBody(cr, self._hidden_names, self.masked_patterns)
        resp.request = prepared
        return dispatch_hook("response", prepared.hooks, resp, **settings)

    def _send_with_requests(self, prepared: PreparedRequest, reason: str, kwargs: dict,
                            settings: dict) -> Response:
        """Send with plain ``requests``, with a warning the first time."""
        if reason not in self._beyond_warned:
            self._beyond_warned.add(reason)
            LOG.warning("curl_cffi cannot do %s: such a request goes out with requests, "
                        "without the browser fingerprint and without curl_options", reason)
        jar = merge_cookies(merge_cookies(RequestsCookieJar(), self.cookies),
                            kwargs.get("cookies") or {})
        prepared.prepare_cookies(jar)
        return self.send(prepared, timeout=kwargs.get("timeout", self._curl_session().timeout),
                         allow_redirects=kwargs.get("allow_redirects", True), **settings)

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
        """The request of an error: the headers that were sent, without those
        that hold a credential, with the credentials of URLs in the others
        masked, and no body."""
        names = self._hidden_names
        headers = {k: redact_url_secrets(v.decode("latin-1") if isinstance(v, bytes) else v,
                                         names, patterns=self.masked_patterns)
                   for k, v in (sent.get("headers") or {}).items() if v is not None
                   and k.lower() not in ("authorization", "cookie", "proxy-authorization")
                   and not is_secret_name(k, names)}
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

    def _follow_through_proxies(self, method: str, url: str, proxies: dict, send: dict,
                                *, as_libcurl: bool = False) -> Any:
        """Send with curl_cffi, following redirects here: libcurl keeps one proxy
        for every hop, and requests chooses one for each hop."""
        follow = send.pop("allow_redirects", True)
        url = _full_url(url, send.pop("params", None))
        first_host = urlsplit(url).hostname
        first, given = url, CaseInsensitiveDict(send.get("headers") or {})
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
                # libcurl turns only a POST into a GET; requests also PUT and others
                turns = method.upper() == "POST" or (
                    not as_libcurl and cr.status_code != 301 and method.upper() != "HEAD")
                if turns:
                    method = "GET"
                send.pop("data", None)
                send.pop("json", None)
                drop += ["Content-Length", "Transfer-Encoding"]
                # libcurl keeps the content type, but not the one of a form on a GET
                form = CaseInsensitiveDict(send.get("headers") or {}).get("Content-Type") \
                    == "application/x-www-form-urlencoded"
                if not as_libcurl or (turns and form):
                    drop.append("Content-Type")
            if self.should_strip_auth(url, target):
                drop.append("Authorization")
            if "stream" in send:
                cr.close()
            headers = CaseInsensitiveDict(send.get("headers") or {})
            for name in drop:
                headers.pop(name, None)
            if urlsplit(target).hostname != urlsplit(url).hostname:
                send.pop("cookies", None)
                if CaseInsensitiveDict({**self.headers, **headers}).get("Host"):
                    headers["Host"] = urlsplit(target).netloc.rpartition("@")[2]
            elif send.get("cookies"):
                send["cookies"] = _without_replaced(send["cookies"], cr, url, target)
            # libcurl, which this stands in for, gives them again to the first host
            if as_libcurl and not self.should_strip_auth(first, target):
                for name in ("Authorization", "Cookie"):
                    if name in given:
                        headers[name] = given[name]
            send["headers"] = dict(headers)
            url = target
        raise requests.TooManyRedirects(f"Exceeded {self.max_redirects} redirects.")
