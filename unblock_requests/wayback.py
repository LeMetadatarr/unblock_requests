"""Fetch the latest snapshot of a page from the Wayback Machine."""
import re
import time
from typing import Callable

import requests
from requests.models import Response

from unblock_requests.base import LOG, _DEFAULT_HEADERS
from unblock_requests.credentials import _has_secret


# the only request headers that the archive gets
_ARCHIVE_HEADERS = frozenset({"user-agent", "accept", "accept-encoding", "accept-language"})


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


def wayback_html(url: str, *, timeout: float | tuple | None = 30.0,
                 headers: dict | None = None,
                 get: Callable[..., Response] | None = None) -> str | None:
    """Return the latest Wayback Machine snapshot of *url* as raw HTML, or
    ``None`` if the archive has no usable capture. archive.org is not
    Cloudflare-gated, so plain ``requests`` is used, or *get* (a
    ``requests.get`` work-alike) when the caller routes the fetches itself.
    A *url* or *headers* with a credential give ``None``: nothing is sent.
    Of *headers*, only the user agent and the ``Accept`` ones are sent.
    When https cannot connect, the request is sent again over plain http."""
    # callers patch the endpoint on the session module, which imports this one
    from unblock_requests.session import _WAYBACK_AVAILABLE_API

    if _has_secret(url, headers or {}):
        return None
    headers = {k: v for k, v in (headers or {}).items()
               if isinstance(k, str) and k.lower() in _ARCHIVE_HEADERS}
    headers = headers or _DEFAULT_HEADERS
    get = get or requests.get
    # None: not tried yet. True: plain http answered. False: it failed too.
    http = None
    read_limit = timeout[1] if isinstance(timeout, tuple) else timeout

    def fetch(address: str, **kwargs) -> Response:
        nonlocal http
        plain = "http://" + address.removeprefix("https://")
        if not address.startswith("https://") or http:
            return get(plain if http else address, headers=headers, timeout=timeout, **kwargs)
        start = time.monotonic()
        try:
            return get(address, headers=headers, timeout=timeout, **kwargs)
        except requests.ConnectionError as exc:  # a ConnectTimeout is one too
            # after a read timeout the archive is not waited for a second time
            read_out = (not isinstance(exc, requests.ConnectTimeout)
                        and read_limit is not None
                        and time.monotonic() - start >= read_limit)
            if http is False or read_out:
                raise
            LOG.warning("archive.org is asked over plain http: https failed (%s)",
                        type(exc).__name__)
            http = False
            resp = get(plain, headers=headers, timeout=timeout, **kwargs)
            http = True
            return resp

    snap = None
    for candidate in _url_variants(url):
        try:
            meta = fetch(_WAYBACK_AVAILABLE_API, params={"url": candidate}).json()
        except Exception:
            continue
        snap = (meta.get("archived_snapshots", {}) or {}).get("closest")
        if snap and snap.get("available") and snap.get("url"):
            break
        snap = None
    if not snap:
        return None
    # the answer names the snapshot with plain http
    address = re.sub(r"^http://web\.archive\.org/", "https://web.archive.org/", snap["url"])
    try:
        r = fetch(wayback_raw_url(address))
        r.raise_for_status()
    except Exception:
        return None
    return r.text
