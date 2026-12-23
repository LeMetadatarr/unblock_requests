"""Each option of ``requests.Session.request``, and each attribute of the
session, has in ``curl_cffi`` mode the meaning that it has in ``requests``: one
table, and each case sends the same with both."""
import copy
import io
import pickle
import shutil
import ssl
import subprocess
import threading
import warnings
from hashlib import md5
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
import requests
from requests.auth import AuthBase, HTTPDigestAuth

from unblock_requests import CloudflareSession

pytest.importorskip("curl_cffi")

SEEN = ("authorization", "x-own", "x-key", "cookie", "content-type", "user-agent")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "requests_ca_bundle",
                 "curl_ca_bundle"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("NETRC", str(tmp_path / "no-netrc"))


class Handler(BaseHTTPRequestHandler):
    """Writes down each request. ``/to/<url>`` redirects with the code in the
    query, ``/digest`` asks for digest authentication. As a proxy it serves all."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self):
        if self.headers.get("Transfer-Encoding") == "chunked":
            body = b""
            while size := int(self.rfile.readline(), 16):
                body += self.rfile.read(size + 2)[:-2]
            self.rfile.readline()
        else:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        url = urlsplit(self.path)
        sent = {k: self.headers[k] for k in SEEN if self.headers[k] is not None}
        if "multipart" in sent.get("content-type", ""):
            boundary = sent["content-type"].split("boundary=")[1]
            body = body.replace(boundary.encode(), b"B")
            sent["content-type"] = "multipart/form-data"
        if sent.get("authorization", "").startswith("Digest"):
            sent["authorization"] = "Digest"  # its nonces differ on each run
        host = (self.headers["Host"] or "").split(":")[0]
        self.server.seen.append((self.command, host, url.path, url.query, sent, body))
        status, headers = 200, {}
        if url.path.startswith("/to/"):
            status, headers = int(url.query or 302), {"Location": url.path[4:]}
        elif url.path == "/busy":
            status = 429
        elif url.path == "/digest" and sent.get("authorization") != "Digest":
            status = 401
            headers = {"WWW-Authenticate": 'Digest realm="r", nonce="n", qop="auth"'}
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", "2")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b"ok")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = answer


def serve(wrap=None):
    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            pass

    server = Server(("127.0.0.1", 0), Handler)
    server.seen = []
    if wrap:
        server.socket = wrap(server.socket)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    return server


@pytest.fixture
def web():
    server = serve()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    server.other = f"http://localhost:{server.server_address[1]}"
    yield server
    server.shutdown()
    server.server_close()


class Key(AuthBase):
    def __call__(self, request):
        request.headers["X-Key"] = "k"
        return request


def _netrc(monkeypatch, tmp_path):
    (tmp_path / "netrc").write_text("machine 127.0.0.1 login n password p\n")
    (tmp_path / "netrc").chmod(0o600)
    monkeypatch.setenv("NETRC", str(tmp_path / "netrc"))


def plain(method="GET", path="/x", **kwargs):
    def case(session, web, monkeypatch, tmp_path):
        return session.request(method, web.url + path, timeout=5, **kwargs)
    return case


def body(make):
    """A body that can be read one time: *make* gives the arguments."""
    def case(session, web, monkeypatch, tmp_path):
        return session.post(web.url + "/x", timeout=5, **make())
    return case


def attribute(name, value, method="GET", **kwargs):
    def case(session, web, monkeypatch, tmp_path):
        if name in ("headers", "params"):
            getattr(session, name).update(value)
        else:
            setattr(session, name, value)
        return session.request(method, web.url + "/x", timeout=5, **kwargs)
    return case


def header_changes_after_a_request(session, web, monkeypatch, tmp_path):
    session.headers["X-Own"] = "one"
    session.get(web.url + "/x", timeout=5)
    del session.headers["X-Own"]
    return session.get(web.url + "/x", timeout=5)


def netrc(session, web, monkeypatch, tmp_path):
    _netrc(monkeypatch, tmp_path)
    return session.get(web.url + "/x", timeout=5)


def netrc_without_trust_env(session, web, monkeypatch, tmp_path):
    _netrc(monkeypatch, tmp_path)
    session.trust_env = False
    return session.get(web.url + "/x", timeout=5)


def redirect(kwargs, where="other", method="GET", code=302, **attributes):
    def case(session, web, monkeypatch, tmp_path):
        for name, value in attributes.items():
            if name == "headers":
                session.headers.update(value)
            else:
                setattr(session, name, value)
        target = getattr(web, where) + "/end"
        return session.request(method, f"{web.url}/to/{target}?{code}", timeout=5, **kwargs)
    return case


def proxy_and_auth(session, web, monkeypatch, tmp_path):
    session.proxies = {"http": web.url}
    return session.get(f"http://site.invalid/to/http://other.invalid/end", auth=("u", "p"),
                       timeout=5)


def too_many_redirects(session, web, monkeypatch, tmp_path):
    session.max_redirects = 1
    return session.get(f"{web.url}/to/{web.url}/to/{web.url}/to/{web.url}/end", timeout=5)


def hook(response, **kwargs):
    response.reason = response.reason + " hooked"
    return response


TABLE = {
    "params": plain(params={"a": "1"}),
    "session-params": attribute("params", {"s": "1"}, params={"a": "1"}),
    "headers": plain(headers={"X-Own": "1"}),
    "session-headers": attribute("headers", {"X-Own": "s"}),
    "header-removed": attribute("headers", {"X-Own": "s"}, headers={"X-Own": None}),
    "header-changes": header_changes_after_a_request,
    "cookies": plain(cookies={"c": "1"}),
    "auth-tuple": plain(auth=("u", "p")),
    "auth-object": plain(auth=Key()),
    "auth-digest": lambda s, web, m, t: s.get(web.url + "/digest", timeout=5,
                                              auth=HTTPDigestAuth("u", "p")),
    "auth-in-url": lambda s, web, m, t: s.get(web.url.replace("//", "//u:p@") + "/x", timeout=5),
    "session-auth": attribute("auth", ("u", "p")),
    "netrc": netrc,
    "netrc-no-trust-env": netrc_without_trust_env,
    "data-dict": plain("POST", data={"a": "1", "b": ["2", "3"]}),
    "data-pairs": plain("POST", data=[("a", "1"), ("a", "2")]),
    "data-str": plain("POST", data="a=1", headers={"Content-Type": "x/y"}),
    "data-bytes": plain("POST", data=b"\0\1", headers={"Content-Type": "x/y"}),
    "data-file": body(lambda: {"data": io.BytesIO(b"file"), "headers": {"Content-Type": "x/y"}}),
    "data-generator": body(lambda: {"data": iter([b"a", b"b"]), "headers": {"Content-Type": "x/y"}}),
    "data-empty-post": plain("POST", headers={"Content-Type": "x/y"}),
    "json": plain("POST", json={"a": [1]}),
    "files": body(lambda: {"files": {"f": ("n.txt", io.BytesIO(b"file"))}, "data": {"a": "1"}}),
    "put": plain("PUT", data=b"x", headers={"Content-Type": "x/y"}),
    "patch": plain("PATCH", data=b"x", headers={"Content-Type": "x/y"}),
    "delete": plain("DELETE"),
    "head": plain("HEAD"),
    "options": plain("OPTIONS"),
    "stream": plain(stream=True),
    "session-stream": attribute("stream", True),
    "hooks": plain(hooks={"response": hook}),
    "session-hooks": attribute("hooks", {"response": [hook]}),
    "no-redirect": redirect({"allow_redirects": False}),
    "redirect-auth-other-host": redirect({"auth": ("u", "p")}),
    "redirect-session-auth-other-host": redirect({}, auth=("u", "p")),
    "redirect-header-auth-other-host": redirect({"headers": {"Authorization": "t"}}),
    "redirect-session-header-other-host": redirect({}, headers={"Authorization": "t"}),
    "redirect-auth-same-host": redirect({"auth": ("u", "p")}, where="url"),
    "redirect-post": redirect({"data": {"a": "1"}, "auth": ("u", "p")}, method="POST"),
    "redirect-post-307": redirect({"data": b"x", "auth": ("u", "p"),
                                   "headers": {"Content-Type": "x/y"}}, method="POST", code=307),
    "proxy-auth": proxy_and_auth,
    "max-redirects": too_many_redirects,
}


def outcome(mode, case, web, monkeypatch, tmp_path):
    del web.seen[:]
    session = CloudflareSession(mode=mode)
    try:
        response = case(session, web, monkeypatch, tmp_path)
    except requests.RequestException as error:
        return "TooManyRedirects" if "redirect" in str(error).lower() else repr(error), None
    except Exception as error:
        return type(error).__name__, None
    return (response.status_code, response.reason, response.content), list(web.seen)


@pytest.mark.parametrize("name", TABLE)
def test_the_option_means_what_it_means_in_requests(web, monkeypatch, tmp_path, name):
    expected = outcome("requests", TABLE[name], web, monkeypatch, tmp_path)
    assert outcome("curl_cffi", TABLE[name], web, monkeypatch, tmp_path) == expected


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.fail("openssl is needed for the TLS cases")
    where = tmp_path_factory.mktemp("tls")
    for name in ("server", "client"):
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
             "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
             "-keyout", str(where / f"{name}.key"), "-out", str(where / f"{name}.pem")],
            check=True, capture_output=True)
    (where / "both.pem").write_text((where / "client.pem").read_text()
                                    + (where / "client.key").read_text())
    (where / "dir").mkdir()
    shutil.copy(where / "server.pem", where / "dir" / "server.pem")
    subprocess.run(["openssl", "rehash", str(where / "dir")], check=True)
    return where


@pytest.fixture
def secure(certificates):
    """A TLS server that asks for the client certificate and writes down whether
    it got it."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificates / "server.pem", certificates / "server.key")
    context.verify_mode = ssl.CERT_OPTIONAL
    context.load_verify_locations(certificates / "client.pem")
    server = serve(lambda sock: context.wrap_socket(sock, server_side=True,
                                                    do_handshake_on_connect=False))
    server.url = f"https://127.0.0.1:{server.server_address[1]}"
    yield server
    server.shutdown()
    server.server_close()


class Peer(Handler):
    def answer(self):
        self.server.seen.append(bool(self.connection.getpeercert()))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    do_GET = answer


# case: (arguments of the request, attributes of the session, environment)
TLS = {
    "untrusted": ({}, {}, {}),
    "verify-false": ({"verify": False}, {}, {}),
    "verify-path": ({"verify": "{}/server.pem"}, {}, {}),
    "verify-directory": ({"verify": "{}/dir"}, {}, {}),
    "session-verify": ({}, {"verify": "{}/server.pem"}, {}),
    "session-verify-false": ({}, {"verify": False}, {}),
    "environment-bundle": ({}, {}, {"REQUESTS_CA_BUNDLE": "{}/server.pem"}),
    "cert-file": ({"verify": False, "cert": "{}/both.pem"}, {}, {}),
    "cert-pair": ({"verify": False, "cert": ("{}/client.pem", "{}/client.key")}, {}, {}),
    "session-cert": ({"verify": False}, {"cert": "{}/both.pem"}, {}),
}


@pytest.mark.parametrize("name", TLS)
def test_tls_options(secure, certificates, monkeypatch, name):
    def place(value):
        if isinstance(value, str):
            return value.format(certificates)
        return tuple(map(place, value)) if isinstance(value, tuple) else value

    secure.RequestHandlerClass = Peer
    kwargs, attributes, environment = ({k: place(v) for k, v in part.items()}
                                       for part in TLS[name])
    for key, value in environment.items():
        monkeypatch.setenv(key, value)

    def send(mode):
        del secure.seen[:]
        session = CloudflareSession(mode=mode)
        for key, value in attributes.items():
            setattr(session, key, value)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                status = session.get(secure.url, timeout=5, **kwargs).status_code
        except Exception:
            status = "refused"
        return status, list(secure.seen)

    expected = send("requests")
    assert expected[0] == ("refused" if name == "untrusted" else 200)
    assert send("curl_cffi") == expected


@pytest.mark.parametrize("kwargs, reason", [
    ({"auth": HTTPDigestAuth("u", "p")}, "auth"), ({"verify": "/"}, "directory")])
def test_what_curl_cffi_cannot_do_is_said_once(web, caplog, kwargs, reason):
    session = CloudflareSession(mode="curl_cffi")
    for _ in range(3):
        session.get(web.url + "/digest", timeout=5, **kwargs)
    (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert reason in warning
    assert "sec-ch-ua" not in str(web.seen)


def test_the_request_that_goes_to_requests_keeps_the_proxy_rule(web):
    session = CloudflareSession(mode="curl_cffi")
    session._anon_guarded = True  # as anon_requests does, which also wraps send
    session.trust_env = False
    session.proxies = {"http": web.url}
    assert session.get("http://site.invalid/digest", auth=HTTPDigestAuth("u", "p"),
                       timeout=5).status_code == 200
    assert {host for _, host, *_ in web.seen} == {"site.invalid"}


def test_the_way_through_requests_keeps_the_time_limit(web, monkeypatch):
    limits, send = [], requests.adapters.HTTPAdapter.send

    def record(adapter, request, **kwargs):
        limits.append(kwargs["timeout"])
        return send(adapter, request, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", record)
    session = CloudflareSession(mode="curl_cffi")
    session.get(web.url + "/digest", auth=HTTPDigestAuth("u", "p"))
    session.get(web.url + "/digest", auth=HTTPDigestAuth("u", "p"), timeout=7)
    assert set(limits) == {30, 7} and limits[0] == 30


# what curl_cffi took and requests refuses
def test_an_address_without_a_scheme(web):
    session = CloudflareSession(mode="curl_cffi")
    assert session.get(web.url.removeprefix("http://") + "/x", timeout=5).status_code == 200
    assert [path for _, _, path, *_ in web.seen] == ["/x"]


def test_a_number_and_a_leading_space_in_a_header(web):
    session = CloudflareSession(mode="curl_cffi")
    session.headers["X-Key"] = 1.5
    session.get(web.url + "/x", headers={"X-Own": 5}, timeout=5)
    session.get(web.url + "/x", headers={"X-Own": " v"}, timeout=5)
    assert [(sent["x-own"], sent["x-key"]) for *_, sent, _ in web.seen] == [
        ("5", "1.5"), ("v", "1.5")]


def test_json_with_nan(web):
    session = CloudflareSession(mode="curl_cffi")
    session.post(web.url + "/x", json={"a": float("nan")}, timeout=5)
    ((*_, sent, body),) = web.seen
    assert (sent["content-type"], body) == ("application/json", b'{"a": NaN}')


@pytest.mark.parametrize("where", ["request", "session"])
def test_the_headers_come_back_with_the_redirect_to_the_first_host(web, where):
    session = CloudflareSession(mode="curl_cffi")
    headers = {"Authorization": "t", "Cookie": "c=1"}
    if where == "session":
        session.headers.update(headers)
        headers = {}
    session.get(f"{web.url}/to/{web.other}/to/{web.url}/end", headers=headers, timeout=5)
    assert [(host, sent.get("authorization"), sent.get("cookie"))
            for _, host, *_, sent, _ in web.seen] == [
        ("127.0.0.1", "t", "c=1"), ("localhost", None, None), ("127.0.0.1", "t", "c=1")]


@pytest.mark.parametrize("secret", ["netrc", "cert", "session-cert"])
def test_a_netrc_login_and_a_client_certificate_are_secrets(monkeypatch, tmp_path, secret):
    session = CloudflareSession(mode="wayback")
    kwargs = {}
    if secret == "netrc":
        _netrc(monkeypatch, tmp_path)
    elif secret == "cert":
        kwargs["cert"] = "client.pem"
    else:
        session.cert = "client.pem"
    monkeypatch.setattr(session, "_via_wayback",
                        lambda *args: pytest.fail("the archive was asked"))
    with pytest.raises(RuntimeError, match="credential"):
        session.get("http://127.0.0.1/x", **kwargs)


def test_an_unknown_option_is_said(web, caplog):
    CloudflareSession(mode="curl_cffi").get(web.url + "/x", impersonate="safari", timeout=5)
    (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert "impersonate" in warning


@pytest.mark.parametrize("option", ["data", "files"])
def test_a_file_body_is_there_for_the_retry_after_429(web, monkeypatch, option):
    from unblock_requests import rotation
    sent = []

    def fetch(method, url, *, headers, tries, send):
        sent.append(requests.Request(method, url, data=send.get("data"),
                                     files=send.get("files")).prepare().body)

    monkeypatch.setattr(rotation, "fetch", fetch)
    monkeypatch.setenv("UNBLOCK_REQUESTS_PROXY_ON_429", "1")
    session = CloudflareSession(mode="curl_cffi", proxy_secrets=True)
    given = io.BytesIO(b"the file")
    given.name = "n.txt"
    value = given if option == "data" else {"f": given}
    session.post(web.url + "/busy", timeout=5, **{option: value})
    assert b"the file" in web.seen[0][-1]
    assert b"the file" in sent[0]
    assert option == "data" or b'filename="n.txt"' in sent[0]


def test_the_warning_names_curl_options(web, caplog):
    CloudflareSession(mode="curl_cffi").get(web.url + "/digest", timeout=5,
                                            auth=HTTPDigestAuth("u", "p"))
    (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert "curl_options" in warning


def test_a_close_in_another_thread_does_not_take_the_curl_session_away():
    class Closed(CloudflareSession):
        """``close()`` of another thread comes right after the first look."""
        looks = 0

        @property
        def _curl(self):
            self.looks += 1
            return vars(self).get("_made") if self.looks < 2 else None

        @_curl.setter
        def _curl(self, value):
            vars(self)["_made"] = value

    session = Closed(mode="curl_cffi")
    vars(session)["_made"] = made = object()
    session.looks = 0
    assert session._curl_session() is made


@pytest.mark.parametrize("twin", [copy.copy, lambda s: pickle.loads(pickle.dumps(s))],
                         ids=["copy", "pickle"])
@pytest.mark.parametrize("ip_family", [None, "ipv4"])
def test_a_copy_of_the_session_sends(web, twin, ip_family):
    session = CloudflareSession(mode="curl_cffi", ip_family=ip_family)
    session.headers["X-Own"] = "1"
    session.get(web.url + "/x", timeout=5)
    assert twin(session).get(web.url + "/x", timeout=5).status_code == 200
    assert [sent["x-own"] for *_, sent, _ in web.seen] == ["1", "1"]


# method and body after a redirect without a proxy, as libcurl sends them
@pytest.mark.parametrize("auth", [{}, {"Authorization": "t"}], ids=["plain", "auth"])
@pytest.mark.parametrize("code", [301, 302, 303, 307])
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_the_method_and_body_after_a_redirect(web, method, code, auth):
    session = CloudflareSession(mode="curl_cffi")
    session.request(method, f"{web.url}/to/{web.url}/end?{code}", data="a=1", headers=auth,
                    timeout=5)
    command, *_, sent, body = web.seen[-1]
    assert sent["content-type"] == "application/octet-stream"
    if code == 307:
        assert (command, body) == (method, b"a=1")
    else:
        assert (command, body) == ("GET" if method == "POST" else method, b"")


BODIES = {"str": lambda: "a=1", "bytes": lambda: b"a=1", "empty-str": lambda: "",
          "none": lambda: None, "bytesio": lambda: io.BytesIO(b"a=1"), "empty-dict": dict}


@pytest.mark.parametrize("body", BODIES)
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_the_content_type_is_the_one_of_curl_cffi(web, method, body):
    from curl_cffi import requests as curl_requests
    curl_requests.request(method, web.url + "/x", data=BODIES[body](), timeout=5)
    session = CloudflareSession(mode="curl_cffi")
    session.request(method, web.url + "/x", data=BODIES[body](), timeout=5)
    session.request(method, web.url + "/x", data=BODIES[body](), headers={"content-type": "x/y"},
                    timeout=5)
    of_curl, of_session, of_caller = (sent.get("content-type") for *_, sent, _ in web.seen)
    assert (of_session, of_caller) == (of_curl, "x/y")
    if body in ("str", "bytes"):
        assert of_session == "application/octet-stream"


def test_a_url_in_the_query_of_an_address_without_a_scheme(web):
    session = CloudflareSession(mode="curl_cffi")
    address = web.url.removeprefix("http://") + "/x?next=http://a.test/"
    session.get(address, params={"a": "1"}, timeout=5)
    ((*_, query, _, _),) = web.seen
    assert query == "next=http://a.test/&a=1"
