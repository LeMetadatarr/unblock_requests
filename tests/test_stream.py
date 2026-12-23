"""``stream=True`` with the real curl_cffi against a local server."""
import gzip
import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from unblock_requests import CloudflareSession
from unblock_requests import session as session_module

pytest.importorskip("curl_cffi")

FIRST, REST = b"first line\n" + b"x" * 100_000, b"\nlast line\n" + b"y" * 100_000
CSV = b"Text#,Title\n1,Frankenstein\n" * 2000
CHALLENGE = b"<html><head><title>Just a moment...</title></head><body>" \
            b"<script src='/cdn-cgi/challenge-platform/h/g/orchestrate'></script></body></html>"
ARTICLE = b"<html><body><p>" + b"an ordinary sentence. " * 5000 + b"</p></body></html>"


class Handler(BaseHTTPRequestHandler):
    gate = threading.Event()
    waited = []

    def log_message(self, *args):
        pass

    def reply(self, body, status=200, **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("/")[-1]
        if path == "gated":  # the rest is sent only after the client has the start
            self.reply(FIRST, Content_Type="text/plain")
            self.wfile.flush()
            self.waited.append(self.gate.wait(20))
            self.wfile.write(REST)
        elif path == "endless":
            self.reply(b"", Content_Type="text/plain")
            try:
                while True:
                    self.wfile.write(b"z" * 65536)
            except OSError:
                pass
        elif path == "catalog.gz":
            self.reply(gzip.compress(CSV), Content_Type="application/gzip")
        elif path == "encoded":
            self.reply(gzip.compress(CSV), Content_Type="text/csv", Content_Encoding="gzip")
        elif path == "challenge":
            self.reply(CHALLENGE, Content_Type="text/html")
        elif path == "article":
            self.reply(ARTICLE, Content_Type="text/html")
        elif path == "cut":
            self.reply(b"short", Content_Type="text/plain", Content_Length="1000")
        elif path == "moved":
            self.reply(b"elsewhere", 302, Location="encoded")


@pytest.fixture(scope="module")
def base():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture(autouse=True)
def no_environment_proxy(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def session():
    return CloudflareSession(mode="curl_cffi", timeout=10)


def test_the_start_arrives_before_the_server_sends_the_rest(base, session):
    Handler.gate.clear()
    Handler.waited.clear()
    with session.get(f"{base}/gated", stream=True) as resp:
        chunks = resp.iter_content(chunk_size=1024)
        body = next(chunks)
        Handler.gate.set()
        body += b"".join(chunks)
    assert body == FIRST + REST
    assert Handler.waited == [True]


def test_iter_lines(base, session):
    Handler.gate.set()
    resp = session.get(f"{base}/gated", stream=True)
    assert list(resp.iter_lines()) == (FIRST + REST).splitlines()


def test_raw_is_a_file_as_pygutenberg_reads_it(base, session):
    resp = session.get(f"{base}/catalog.gz", stream=True)
    resp.raw.decode_content = True
    assert gzip.GzipFile(fileobj=resp.raw).read() == CSV
    resp.close()
    assert resp.raw.closed


def test_raw_gives_decoded_bytes(base, session):
    resp = session.get(f"{base}/encoded", stream=True)
    assert io.BufferedReader(resp.raw).read() == CSV


def test_content_and_text_still_work(base, session):
    assert session.get(f"{base}/encoded", stream=True).content == CSV
    assert session.get(f"{base}/encoded", stream=True).text == CSV.decode()


def test_the_session_attribute_streams_too(base, session):
    session.stream = True
    resp = session.get(f"{base}/encoded")
    assert resp._content is False
    assert resp.content == CSV


def test_an_unfinished_body_can_be_closed(base, session):
    with session.get(f"{base}/endless", stream=True) as resp:
        assert next(resp.iter_content(10)) == b"z" * 10
    assert resp.raw.closed
    assert session.get(f"{base}/encoded").content == CSV


@pytest.mark.parametrize("stream", [True, False])
def test_a_challenge_page_is_recognised(base, session, stream):
    with pytest.raises(RuntimeError, match="bot challenge"):
        session.get(f"{base}/challenge", stream=stream)


def test_a_long_page_keeps_all_of_its_bytes(base, session):
    resp = session.get(f"{base}/article", stream=True)
    assert resp._content is False
    assert b"".join(resp.iter_content(1000)) == ARTICLE


def test_a_cut_body_raises_as_requests_does(base, session):
    resp = session.get(f"{base}/cut", stream=True)
    with pytest.raises(requests.ConnectionError):
        list(resp.iter_content(1000))


def test_redirects_through_a_proxy_stream(base, session):
    resp = session.get("http://site.invalid/moved", stream=True, proxies={"http": base})
    assert resp._content is False
    assert b"".join(resp.iter_content(1000)) == CSV


def test_without_stream_nothing_changes(base, session):
    resp = session.get(f"{base}/encoded")
    assert (resp.content, resp.raw) == (CSV, None)


def test_an_archive_page_has_a_raw_too(monkeypatch):
    monkeypatch.setattr(session_module, "wayback_html", lambda *a, **k: "<p>archived</p>")
    resp = CloudflareSession(mode="wayback").get("https://example.invalid/x", stream=True)
    resp.raw.decode_content = True
    assert resp.raw.read() == b"<p>archived</p>"

