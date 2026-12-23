"""Retry a request through rotating proxies, with ``anon_requests``."""
from typing import Mapping

import requests
from requests.models import Response
from requests.utils import guess_filename

from unblock_requests.base import LOG


def keep_bodies(send: dict) -> None:
    """Replace each body that can be read one time, in ``data`` or ``files``
    of *send*, with its bytes."""
    data = send.get("data")
    if hasattr(data, "read"):
        send["data"] = data.read()
    elif hasattr(data, "__next__"):
        send["data"] = b"".join(p.encode() if isinstance(p, str) else p for p in data)
    files = send.get("files")
    if not files:
        return
    kept = []
    for key, value in files.items() if isinstance(files, Mapping) else files:
        if isinstance(value, (tuple, list)):
            name, content, *rest = value
        else:
            name, content, rest = guess_filename(value) or key, value, []
        if hasattr(content, "read"):
            content = content.read()
        kept.append((key, (name, content, *rest)))
    send["files"] = kept


def fetch(method: str, url: str, *, headers: dict, tries: int, send: dict) -> Response | None:
    """The first reply that is not a 429, or ``None`` if there is none. A warning
    names why the retry could not start. Plain ``requests`` sessions
    are behind the proxies (no recursion back into CloudflareSession). *send* holds
    the keyword arguments of the request."""
    from unblock_requests.session import _own_session  # session imports this module
    try:
        from anon_requests import ProxyType, RotatingProxySession
    except ImportError as error:
        LOG.warning("429 not retried through proxies: anon_requests cannot be "
                    "imported (%s)", error)
        return None
    try:
        rps = RotatingProxySession(proxy_type=ProxyType.SOCKS5, validate=True,
                                   session_factory=_own_session)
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
