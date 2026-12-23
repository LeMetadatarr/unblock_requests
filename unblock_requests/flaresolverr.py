"""Fetch a page through a FlareSolverr solver."""
import time
from http.client import responses
from typing import Any
from urllib.parse import unquote, urlsplit

import requests
from requests.models import Response

from unblock_requests.base import _make_response, marking_replies
from unblock_requests.detection import _FASTLY_TITLE, _page_title

# the time that the browser of FlareSolverr gets to pass a Fastly challenge
_FASTLY_WAIT_SECONDS = 3


def _solver_proxy(proxy: str) -> dict[str, str]:
    """The ``proxy`` field of a FlareSolverr request. Its browser takes the
    credentials apart from the URL, and has no ``socks5h`` scheme (its
    ``socks5`` already resolves names at the proxy)."""
    parts = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    scheme = "socks5" if parts.scheme == "socks5h" else parts.scheme
    field = {"url": f"{scheme}://{parts.netloc.rpartition('@')[2]}"}
    if parts.username is not None:
        field["username"] = unquote(parts.username)
        field["password"] = unquote(parts.password or "")
    return field


def _flaresolverr_extract(data: dict) -> str:
    if data.get("status") != "ok":
        raise RuntimeError(f"FlareSolverr error: {data.get('message') or data.get('status')}")
    return (data.get("solution") or {}).get("response", "")


def fetch(url: str, *, endpoint: str, timeout_ms: int, proxy: str | None,
          jar: Any, timeout: Any = None) -> Response:
    """Solve *url* in the browser of the solver. The Fastly pass goes into *jar*.
    *timeout* is the limit of the caller, in seconds or as ``(connect, read)``: it
    caps the solves together, and never extends *timeout_ms*."""
    endpoint = endpoint.rstrip("/")
    payload = {"cmd": "request.get", "url": url, "maxTimeout": timeout_ms}
    if proxy:
        # FlareSolverr drives the headless browser through this proxy — so a
        # rotated proxy (e.g. from anon_requests) reaches the solved request.
        payload["proxy"] = _solver_proxy(proxy)
    connect, limit = timeout if isinstance(timeout, tuple) else (None, timeout)
    deadline = time.monotonic() + limit if isinstance(limit, (int, float)) and limit > 0 else None

    def solve(**extra: Any) -> tuple[str, int, list[dict]]:
        body, wait = {**payload, **extra}, timeout_ms / 1000 + 30
        if deadline is not None:
            left = max(deadline - time.monotonic(), 0.001)
            body["maxTimeout"] = max(1, min(timeout_ms, int(left * 1000)))
            wait = min(wait, left)
            if connect is not None:
                wait = (min(connect, wait), wait)
        resp = requests.post(f"{endpoint}/v1", json=body, timeout=wait)
        resp.raise_for_status()
        data = resp.json()
        html = _flaresolverr_extract(data)
        solution = data.get("solution") or {}
        return html, solution.get("status") or 200, solution.get("cookies") or []

    html, status, cookies = solve()
    if _page_title(html) == _FASTLY_TITLE:
        # FlareSolverr does not know the Fastly page and returns it before the
        # browser has passed it
        html, status, cookies = solve(waitInSeconds=_FASTLY_WAIT_SECONDS)
    for cookie in cookies:
        # the pass is valid for each page of the site, so the next request needs no solver
        if cookie["name"].startswith("_fs_ch_"):
            with marking_replies(jar):
                jar.set(cookie["name"], cookie["value"], domain=cookie["domain"])
    return _make_response(url, content=html.encode("utf-8"), status=status,
                          reason=responses.get(status, ""))
