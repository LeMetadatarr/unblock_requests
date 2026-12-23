"""An error of curl_cffi is also the error that requests raises for the same failure."""
import copy
import pickle
import socket
import struct
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from unblock_requests import CloudflareSession

curl = pytest.importorskip("curl_cffi.requests.exceptions")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0].rsplit("/", 1)[-1]
        if path == "reset":
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                       struct.pack("ii", 1, 0))
            self.connection.close()
        elif path == "slow":
            time.sleep(1)
        elif path == "loop":
            self.reply(302, Location="/loop", Content_Length="0")
        elif path == "encoding":
            self.reply(200, b"not gzip at all", Content_Encoding="gzip")
        elif path == "late-encoding":  # the error comes after the first data
            packer = zlib.compressobj(wbits=31)
            start = packer.compress(b"x" * 1000) + packer.flush(zlib.Z_SYNC_FLUSH)
            self.reply(200, start, Content_Encoding="gzip", Content_Type="text/csv")
            self.wfile.flush()
            time.sleep(0.3)
            self.wfile.write(b"\xff" * 100)
        elif path == "cut":
            self.reply(200, b"short", Content_Length="1000")
        elif path == "stall":
            self.reply(200, b"short", Content_Length="1000")
            self.wfile.flush()
            time.sleep(4)


@pytest.fixture(scope="module")
def base():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def closed():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{s.getsockname()[1]}"


@pytest.fixture(autouse=True)
def no_environment_proxy(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


E = requests.exceptions
# failure: (URL, arguments, class of curl_cffi (all that dev raises), class of requests)
CASES = {
    "refused": ("http://{closed}/", {}, curl.ConnectionError, E.ConnectionError),
    "reset": ("{base}/reset", {}, curl.ConnectionError, E.ConnectionError),
    "no-reply": ("{base}/none", {}, curl.ConnectionError, E.ConnectionError),
    "dns": ("http://name.invalid/", {}, curl.DNSError, E.ConnectionError),
    "ssl": ("https://{host}/", {}, curl.SSLError, E.SSLError),
    "proxy-refused": ("{base}/x", {"proxies": {"http": "http://{closed}"}},
                      curl.ConnectionError, E.ProxyError),
    "proxy-dns": ("{base}/x", {"proxies": {"http": "http://proxy.invalid:1"}},
                  curl.ProxyError, E.ProxyError),
    "read-timeout": ("{base}/slow", {"timeout": 0.3}, curl.Timeout, E.ReadTimeout),
    "redirect-loop": ("{base}/loop", {}, curl.TooManyRedirects, E.TooManyRedirects),
    "bad-encoding": ("{base}/encoding", {}, curl.HTTPError, E.ContentDecodingError),
    "cut-body": ("{base}/cut", {}, curl.IncompleteRead, E.ChunkedEncodingError),
    "bad-scheme": ("foo://site.invalid/", {}, curl.InvalidSchema, E.InvalidSchema),
}


def check(error, original, expected):
    assert isinstance(error, expected), type(error).__mro__
    assert isinstance(error, original), type(error).__mro__
    assert isinstance(error.__cause__, original)
    assert not isinstance(error.__cause__, requests.RequestException)
    for twin in (copy.copy(error), pickle.loads(pickle.dumps(error))):
        assert type(twin) is type(error)
        assert str(twin) == str(error)
        assert twin.code == error.code


@pytest.mark.parametrize("name", CASES)
def test_the_error_is_both(base, closed, name):
    url, kwargs, original, expected = CASES[name]
    where = {"base": base, "host": base.split("//")[1], "closed": closed}
    url = url.format(**where)
    if "proxies" in kwargs:
        kwargs = {"proxies": {k: v.format(**where) for k, v in kwargs["proxies"].items()}}
    with pytest.raises(Exception) as caught:
        CloudflareSession(mode="curl_cffi").get(url, **{"timeout": 5, **kwargs})
    check(caught.value, original, expected)
    assert type(caught.value.__cause__) is original
    assert caught.value.request.url == url
    if name == "redirect-loop":
        assert caught.value.response.status_code == 302


# failure: (path, class of requests); dev raises a plain requests.ConnectionError
BODIES = {
    "cut": ("cut", {}, E.ChunkedEncodingError),
    "bad-encoding": ("late-encoding", {}, E.ContentDecodingError),
    # libcurl counts a stall of a stream in whole seconds
    "stall": ("stall", {"timeout": 1}, E.ReadTimeout),
}


@pytest.mark.parametrize("name", BODIES)
def test_the_error_of_a_streamed_body(base, name):
    path, kwargs, expected = BODIES[name]
    with pytest.raises(Exception) as caught:
        response = CloudflareSession(mode="curl_cffi").get(
            f"{base}/{path}", stream=True, **{"timeout": 5, **kwargs})
        list(response.iter_content(100))
    error = caught.value
    assert isinstance(error, E.ConnectionError)  # as before: nothing narrows
    check(error, curl.RequestException.__base__, expected)  # CurlError


def test_a_secret_stays_out_of_the_error(closed):
    with pytest.raises(E.ConnectionError) as caught:
        CloudflareSession(mode="curl_cffi").get(
            f"http://name:hunter2@{closed}/?token=s3cr3t", timeout=5)
    error = caught.value
    assert isinstance(error, curl.RequestException)
    seen = f"{error} {error!r} {error.__cause__} {error.__context__}"
    assert "hunter2" not in seen and "s3cr3t" not in seen


def test_a_proxy_password_stays_out_of_the_error(closed):
    with pytest.raises(E.ProxyError) as caught:
        CloudflareSession(mode="curl_cffi").get(
            "http://site.invalid/", proxies={"http": f"http://name:hunter2@{closed}"}, timeout=5)
    error = caught.value
    seen = f"{error} {error.__cause__} {error.__cause__.__context__}"
    assert "hunter2" not in seen
