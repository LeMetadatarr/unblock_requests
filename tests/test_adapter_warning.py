"""curl_cffi mode does not use a mounted adapter, and says so once."""
import logging

import pytest
from requests.adapters import BaseAdapter, HTTPAdapter

from unblock_requests import CloudflareSession
from unblock_requests.base import _make_response

pytest.importorskip("curl_cffi")

URL = "http://a.example/x"
WARNING = "the Counting mounted on this session is not used in curl_cffi mode"


class Counting(BaseAdapter):
    def send(self, request, **kwargs):
        return _make_response(request.url, content=b"adapter", request=request)

    def close(self):
        pass


def session(monkeypatch, **kwargs):
    made = CloudflareSession(**{"mode": "curl_cffi", **kwargs})
    monkeypatch.setattr(made, "_via_curl",
                        lambda method, url, **kw: _make_response(url, content=b"curl"))
    return made


def warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_a_mounted_adapter_gets_one_warning_per_session(monkeypatch, caplog):
    for _ in range(2):
        s = session(monkeypatch)
        s.mount("http://", Counting())
        assert [s.get(URL).text, s.get(URL).text] == ["curl", "curl"]
    assert warnings(caplog) == [WARNING, WARNING]


@pytest.mark.parametrize("kwargs, prefix", [
    ({}, None),
    ({"ip_family": "ipv4"}, None),
    ({}, "http://other.example/"),
    ({"mode": "requests"}, "http://"),
])
def test_no_warning_without_an_unused_adapter(monkeypatch, caplog, kwargs, prefix):
    s = session(monkeypatch, **kwargs)
    if prefix:
        s.mount(prefix, Counting())
    s.get(URL)
    assert warnings(caplog) == []


def test_the_adapters_of_requests_give_no_warning_after_a_new_mount(monkeypatch, caplog):
    s = session(monkeypatch)
    s.mount("http://other.example/", HTTPAdapter())
    s.get(URL)
    assert warnings(caplog) == []


def test_no_warning_without_curl_cffi(monkeypatch, caplog):
    s = session(monkeypatch)

    def absent(*args, **kwargs):
        raise ModuleNotFoundError("No module named 'curl_cffi'", name="curl_cffi")

    monkeypatch.setattr(s, "_curl_session", absent)
    monkeypatch.setattr(s, "_via_curl", absent)
    s.mount("http://", Counting())
    assert s.get(URL).text == "adapter"
    assert warnings(caplog) == []
