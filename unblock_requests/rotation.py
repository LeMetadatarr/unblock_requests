"""Retry a request through rotating proxies, with ``anon_requests``."""
import requests
from requests.models import Response


def fetch(method: str, url: str, *, headers: dict, tries: int, send: dict) -> Response | None:
    """The first reply that is not a 429, each attempt from another source IP. ``None``
    if anon_requests is unavailable or no proxy succeeds. Plain ``requests`` sessions
    are behind the proxies (no recursion back into CloudflareSession). *send* holds
    the keyword arguments of the request."""
    try:
        from anon_requests import ProxyType, RotatingProxySession
    except ImportError:
        return None
    try:
        rps = RotatingProxySession(proxy_type=ProxyType.SOCKS5, validate=True,
                                   session_factory=requests.Session)
    except Exception:
        return None
    try:
        rps.headers.update(headers)
        for _ in range(max(1, tries)):
            try:
                r = rps.request(method, url, **send)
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
