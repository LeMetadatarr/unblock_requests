"""``session.cookies`` as the cookie jar of curl_cffi, so libcurl applies the
domain, path, secure and expiry rules on each request."""
from typing import Any
from urllib.parse import urlsplit

from curl_cffi.requests import Cookies  # type: ignore[import]
from curl_cffi.requests.cookies import CurlMorsel  # type: ignore[import]
from requests.cookies import RequestsCookieJar

from unblock_requests.base import marking_replies


def covers(domain: str, host: str) -> bool:
    """Whether a cookie of *domain* goes to *host*."""
    return f".{host}".endswith(f".{domain.lstrip('.')}")


class SessionCookies(Cookies):
    """A view of ``session.cookies``. libcurl gives a cookie without a domain to
    the host of each request, so this view leaves such a cookie out on a hop to
    another host. What a request needs to know is on ``session._hop``, one for
    each thread."""

    def __init__(self, session: Any) -> None:
        self._session = session
        # name of a cookie without a domain -> the hosts that it went to
        self._hosts: dict[str, set[str]] = {}

    @property
    def jar(self):
        return self._session.cookies

    def get_cookies_for_curl(self, request):
        hop = self._session._hop
        with self.jar._cookies_lock:
            jar = list(self.jar)
        if hop.foreign:
            bound = RequestsCookieJar()
            for cookie in jar:
                if cookie.domain:
                    bound.set_cookie(cookie)
            hop.sent = {}
            return Cookies(bound).get_cookies_for_curl(request)
        host = urlsplit(request.url).hostname or ""
        hop.sent = {c.name: host for c in jar if not c.domain}
        for name in hop.sent:
            self._hosts.setdefault(name, set()).add(host)
        return super().get_cookies_for_curl(request)

    def _replaced(self, name: str, domain: str, path: str | None = None) -> None:
        """A reply set or deleted *name* for *domain* and *path*: the cookie
        without a domain of that path, which went to such a host, goes. No
        *path* stands for any path."""
        if not any(covers(domain, host) for host in tuple(self._hosts.get(name, ()))):
            return
        jar = self.jar
        with jar._cookies_lock:
            for cookie in [c for c in jar if c.name == name and not c.domain
                           and path in (None, c.path)]:
                jar.clear(cookie.domain, cookie.path, cookie.name)

    def update_cookies_from_curl_changes(self, changes):
        """curl_cffi 0.16 and later: what the replies changed."""
        with marking_replies(self.jar):
            super().update_cookies_from_curl_changes(changes)
        for change in changes:
            morsel = CurlMorsel.from_curl_format(change.partition(b"\t")[2])
            self._replaced(morsel.name, morsel.hostname, morsel.path)

    def update_cookies_from_curl(self, morsels):
        """curl_cffi before 0.16: each cookie that libcurl holds after the
        request, also those that it only sent."""
        hop = self._session._hop
        loose = {c.name: c.value for c in self.jar if not c.domain}
        known = {(c.domain, c.path, c.name) for c in self.jar}
        # libcurl writes a domain cookie back with a dot before the domain
        dotted = {(f".{c.domain}", c.path, c.name, c.value) for c in self.jar if c.domain}
        replies = [m for m in morsels
                   if not (loose.get(m.name) == m.value and m.hostname == hop.sent.get(m.name))
                   and (m.hostname, m.path, m.name, m.value) not in dotted]
        with marking_replies(self.jar):
            super().update_cookies_from_curl(replies)
        for morsel in replies:
            if (morsel.hostname, morsel.path, morsel.name) not in known:
                hop.added.append((morsel.hostname, morsel.path, morsel.name))
                self._replaced(morsel.name, morsel.hostname, morsel.path)
        held = {m.name for m in morsels}
        for name, host in hop.sent.items():
            if name not in held:  # the reply deleted it
                self._replaced(name, host)
