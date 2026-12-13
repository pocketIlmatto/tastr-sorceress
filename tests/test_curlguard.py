"""yt-dlp's browser-imitating requests (curl_cffi) stay under the private-address guard: libcurl resolves names and
follows redirects on its own, so curlguard.py checks each host through the guard, pins libcurl to the checked
address and follows redirects itself."""
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("curl_cffi")

from yt_dlp import YoutubeDL  # noqa: E402
from yt_dlp.networking import Request  # noqa: E402
from yt_dlp.networking.exceptions import HTTPError, TransportError  # noqa: E402
from yt_dlp.networking.impersonate import ImpersonateTarget  # noqa: E402

from tastr_sorceress import fetch as fetch_mod  # noqa: E402
from tastr_sorceress.fetch import PRIVATE_REFUSED, public_addresses_only  # noqa: E402


@pytest.fixture
def server():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.headers.get("Host", "").split(":")[0], self.path))
            port = self.server.server_address[1]
            if self.path == "/ok":
                body = b"hello"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            target = {"/to-private": f"http://bad.test:{port}/secret", "/hop": "/ok", "/loop": "/loop"}.get(self.path)
            if target:
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], hits
    httpd.shutdown()


@pytest.fixture
def lan_dns(monkeypatch):
    """good.test and bad.test exist only here, both on this machine: libcurl can reach them only at the address the
    guard checked and pinned."""
    def resolve(host, port, *a, **kw):
        addr = "127.0.0.1" if host.rstrip(".").lower() in ("good.test", "bad.test") else host
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, port or 0))]

    monkeypatch.setattr(fetch_mod, "_real_getaddrinfo", resolve)


def fetch(url):
    with YoutubeDL({"quiet": True, "no_warnings": True, "proxy": ""}) as ydl:
        with ydl.urlopen(Request(url, extensions={"impersonate": ImpersonateTarget("chrome")})) as r:
            assert r.extensions.get("impersonate"), "not sent through curl_cffi"
            return r.read()


def test_outside_a_fetch_curl_requests_are_untouched(server):
    port, hits = server
    assert fetch(f"http://127.0.0.1:{port}/ok") == b"hello"
    assert hits == [("127.0.0.1", "/ok")]


def test_a_private_address_is_refused_before_curl_connects(server):
    port, hits = server
    with public_addresses_only():
        with pytest.raises(TransportError, match=PRIVATE_REFUSED):
            fetch(f"http://127.0.0.1:{port}/ok")
    assert hits == []


def test_curl_uses_only_the_address_the_guard_checked(server, lan_dns):
    port, hits = server
    with public_addresses_only({("good.test", None)}):
        assert fetch(f"http://good.test:{port}/ok") == b"hello"  # no DNS knows good.test: curl used the pin
        with public_addresses_only():  # yt-dlp's own guard: no exemptions
            with pytest.raises(TransportError, match=PRIVATE_REFUSED):
                fetch(f"http://good.test:{port}/ok")
    assert hits == [("good.test", "/ok")]


def test_each_redirect_is_checked_again(server, lan_dns):
    port, hits = server
    with public_addresses_only({("good.test", None)}):
        assert fetch(f"http://good.test:{port}/hop") == b"hello"
        with pytest.raises(TransportError, match=PRIVATE_REFUSED):
            fetch(f"http://good.test:{port}/to-private")
    assert hits == [("good.test", "/hop"), ("good.test", "/ok"), ("good.test", "/to-private")]  # never /secret


def test_redirects_stop_where_curl_would(server, lan_dns):
    port, hits = server
    with public_addresses_only({("good.test", None)}):
        with pytest.raises(HTTPError) as caught:
            fetch(f"http://good.test:{port}/loop")
    assert caught.value.status == 302 and caught.value.redirect_loop
    assert len(hits) == 6  # the first request and 5 redirects


def test_the_pin_matches_the_name_curl_looks_up(server, lan_dns):
    """curl keys "good.test." apart from "good.test", and might rewrite a name that isn't plain ASCII: the pin must be
    for the exact name, or curl would look it up itself."""
    port, hits = server
    with public_addresses_only({("good.test", None)}):
        assert fetch(f"http://good.test.:{port}/ok") == b"hello"  # pinned as "good.test.", so curl used it
        assert fetch(f"http://GOOD.Test:{port}/ok") == b"hello"
        for url in (f"http://g%6Fod.test:{port}/ok",):
            with pytest.raises(TransportError):
                fetch(url)
    assert hits == [("good.test.", "/ok"), ("GOOD.Test", "/ok")]
