"""``curl_cffi`` mode with a release that lacks a name, or that does not import."""
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata

import pytest

from unblock_requests import CloudflareSession

curl_cffi = pytest.importorskip("curl_cffi")


@pytest.fixture
def server():
    """Records the names of the headers of each request."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append({name.lower() for name in self.headers})
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
    yield f"http://127.0.0.1:{http.server_address[1]}/", seen
    http.shutdown()
    http.server_close()


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "unblock_requests" and r.levelno == logging.WARNING]


def test_a_release_without_curlipresolve_keeps_the_browser_headers(server, monkeypatch, caplog):
    url, seen = server
    monkeypatch.delattr("curl_cffi.const.CurlIpResolve", raising=False)  # absent before 0.11
    assert CloudflareSession(mode="curl_cffi").get(url, timeout=5).status_code == 200
    assert "sec-ch-ua" in seen[0]
    assert not _warnings(caplog)


def test_a_release_that_does_not_import_is_logged(server, monkeypatch, caplog):
    url, seen = server
    monkeypatch.delattr(curl_cffi, "requests", raising=False)
    monkeypatch.setitem(sys.modules, "curl_cffi.requests", None)
    assert CloudflareSession(mode="curl_cffi").get(url, timeout=5).status_code == 200
    assert "sec-ch-ua" not in seen[0]
    (warning,) = _warnings(caplog)
    assert metadata.version("curl_cffi") in warning


def test_no_curl_cffi_gives_no_warning(server, monkeypatch, caplog):
    url, seen = server
    monkeypatch.setitem(sys.modules, "curl_cffi", None)
    assert CloudflareSession(mode="curl_cffi").get(url, timeout=5).status_code == 200
    assert not _warnings(caplog)


@pytest.mark.parametrize("version", ["0.7.4", "0.8.0b7"])
def test_a_release_that_leaks_credentials_is_not_used(server, monkeypatch, caplog, version):
    """Releases before 0.9 send a header that a redirect dropped to the next host."""
    url, seen = server
    monkeypatch.setattr(curl_cffi, "__version__", version)
    assert CloudflareSession(mode="curl_cffi").get(url, timeout=5).status_code == 200
    assert "sec-ch-ua" not in seen[0]
    (warning,) = _warnings(caplog)
    assert "0.9.0" in warning


def test_the_fallback_is_said_once_for_a_session(server, monkeypatch, caplog):
    url, seen = server
    monkeypatch.setattr(curl_cffi, "__version__", "0.8.0b7")
    session = CloudflareSession(mode="curl_cffi")
    for _ in range(3):
        session.get(url, timeout=5)
    assert len(seen) == 3 and len(_warnings(caplog)) == 1
