"""Retry a request through rotating proxies, with ``anon_requests``."""
import requests
from requests.models import Response

from unblock_requests.base import LOG


def fetch(method: str, url: str, *, headers: dict, tries: int, send: dict) -> Response | None:
    """The first reply that is not a 429, or ``None`` if there is none. A warning
    names why the retry could not start. Plain ``requests`` sessions
    are behind the proxies (no recursion back into CloudflareSession). *send* holds
    the keyword arguments of the request."""
    try:
        from anon_requests import ProxyType, RotatingProxySession
    except ImportError as error:
        LOG.warning("429 not retried through proxies: anon_requests cannot be "
                    "imported (%s)", error)
        return None
    try:
        rps = RotatingProxySession(proxy_type=ProxyType.SOCKS5, validate=True,
                                   session_factory=requests.Session)
        rps.headers.update(headers)
    except (TypeError, AttributeError):  # before 1.0.2a1: no session_factory or headers
        LOG.warning("429 not retried through proxies: the installed anon_requests "
                    "is too old, install anon_requests>=1.0.2a1")
        return None
    except Exception as error:
        # the type only: the text of a proxy error can quote its password
        LOG.warning("429 not retried through proxies: no proxy found (%s)",
                    type(error).__name__)
        return None
    try:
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
