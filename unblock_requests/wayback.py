"""Fetch the latest snapshot of a page from the Wayback Machine."""
import re
from typing import Callable

import requests
from requests.models import Response

from unblock_requests.base import _DEFAULT_HEADERS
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


def wayback_html(url: str, *, timeout: float = 30.0,
                 headers: dict | None = None,
                 get: Callable[..., Response] | None = None) -> str | None:
    """Return the latest Wayback Machine snapshot of *url* as raw HTML, or
    ``None`` if the archive has no usable capture. archive.org is not
    Cloudflare-gated, so plain ``requests`` is used, or *get* (a
    ``requests.get`` work-alike) when the caller routes the fetches itself.
    A *url* or *headers* with a credential give ``None``: nothing is sent.
    Of *headers*, only the user agent and the ``Accept`` ones are sent."""
    # callers patch the endpoint on the session module, which imports this one
    from unblock_requests.session import _WAYBACK_AVAILABLE_API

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
    # the answer names the snapshot with plain http
    address = re.sub(r"^http://web\.archive\.org/", "https://web.archive.org/", snap["url"])
    try:
        r = get(wayback_raw_url(address), headers=headers, timeout=timeout)
        r.raise_for_status()
    except Exception:
        return None
    return r.text
