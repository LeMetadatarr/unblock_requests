"""Fetch a page that Browserless renders."""
from __future__ import annotations

import requests
from requests.models import Response

from unblock_requests.base import _make_response


def fetch(url: str, *, endpoint: str, timeout_ms: int, wait: str) -> Response:
    """The HTML of *url* after the browser ran its scripts."""
    body = {"url": url, "gotoOptions": {"waitUntil": wait, "timeout": timeout_ms}}
    resp = requests.post(f"{endpoint.rstrip('/')}/content", json=body,
                         timeout=timeout_ms / 1000 + 30)
    resp.raise_for_status()
    return _make_response(url, content=resp.content)
