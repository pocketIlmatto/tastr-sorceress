"""The Tastr app on this machine: the one place the helper reaches over plain http."""

import socket

import pytest

from tastr_sorceress import api
from tastr_sorceress.api import Client, NetworkError
from tastr_sorceress.config import ConfigError, Settings, check_site_url, is_local_app
from tastr_sorceress.pairing import pair


@pytest.mark.parametrize("raw,want", [
    ("http://127.0.0.1:47815", "http://127.0.0.1:47815"),
    ("http://localhost:47815/", "http://localhost:47815"),
    ("http://host.docker.internal:47815", "http://host.docker.internal:47815"),
    ("http://HOST.DOCKER.INTERNAL:47815", "http://host.docker.internal:47815"),
])
def test_the_local_apps_addresses_are_taken(raw, want):
    assert check_site_url(raw) == want
    assert is_local_app(want)


@pytest.mark.parametrize("raw", [
    "http://tastr.example.com",  # a site: https only, as before
    "http://tastr.example.com:47815",
    "http://192.168.1.20:47815",  # another machine on the home network
    "http://10.0.0.5:47815",
    "http://[::1]:47815",
    "http://0.0.0.0:47815",
    "http://127.0.0.1.evil.example:47815",
    "http://host.docker.internal.evil.example:47815",
    "http://localhost.evil.example:47815",
    "http://127.0.0.1",  # no port
    "http://127.0.0.1:47815/somewhere",
    "http://user:pw@127.0.0.1:47815",
    "http://127.0.0.1:47815?x=1",
    "http://127.0.0.1@evil.example:47815",
    "ftp://127.0.0.1:47815",
])
def test_plain_http_to_anything_else_is_refused(raw):
    with pytest.raises(ConfigError):
        check_site_url(raw)


def test_https_sites_are_unchanged():
    assert check_site_url("https://tastr.example.com/") == "https://tastr.example.com"
    assert not is_local_app("https://tastr.example.com")


def test_pairing_with_the_app_names_the_app_not_a_link(site, rec, tmp_path):
    settings = Settings.from_env({"TASTR_URL": site.url, "SORCERESS_DATA": str(tmp_path)})
    site.poll_script.extend(["paired"])
    key = pair(Client(settings.url), settings, sleep=rec.sleep, out=rec.out, poll_interval=0.0)
    assert key.startswith("sor_")
    shown = "\n".join(rec.lines)
    assert "Pair this helper with the Tastr app" in shown and "Settings, then Fetchers" in shown
    assert "HXKM-4TQR" in shown
    assert site.url not in shown and "/bank/sorceress" not in shown


def _resolves_to(monkeypatch, *ips):
    real = socket.getaddrinfo

    def fake(host, port, *a, **kw):
        if host != "host.docker.internal":
            return real(host, port, *a, **kw)
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]
    monkeypatch.setattr(api.socket, "getaddrinfo", fake)


def test_the_key_never_goes_to_a_public_address(monkeypatch):
    """A network whose DNS answers for host.docker.internal with a public address gets no connection at all."""
    tried = []
    monkeypatch.setattr(api.socket, "create_connection", lambda addr, *a, **kw: tried.append(addr) or (_ for _ in ()).throw(OSError("no")))
    for ips in (("93.184.216.34",), ("2606:2800:220:1:248:1893:25c8:1946",), ("169.254.169.254",)):
        _resolves_to(monkeypatch, *ips)
        with pytest.raises(NetworkError) as e:
            Client("http://host.docker.internal:47815", key="sor_secret").call("POST", "/heartbeat", {})
        assert "not an address on this machine" in str(e.value)
        assert "sor_secret" not in str(e.value)
    assert tried == []


def test_a_private_address_is_used_and_a_public_one_beside_it_is_skipped(site, monkeypatch):
    port = int(site.url.rsplit(":", 1)[1])
    real = socket.create_connection
    tried = []

    def connect(addr, *a, **kw):
        tried.append(addr[0])
        return real(("127.0.0.1", addr[1]), *a, **kw)  # Docker Desktop's host address stands in for the fake site
    monkeypatch.setattr(api.socket, "create_connection", connect)
    _resolves_to(monkeypatch, "93.184.216.34", "192.168.65.254")
    site.valid_keys.add("sor_good")
    resp = Client(f"http://host.docker.internal:{port}", key="sor_good").call("POST", "/heartbeat", {"version": "0.3.0"})
    assert resp.status == 200
    assert tried == ["192.168.65.254"]


def test_no_proxy_is_used_for_the_app(site, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")  # nothing listens there
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    site.valid_keys.add("sor_good")
    assert Client(site.url, key="sor_good").call("POST", "/heartbeat", {"version": "0.3.0"}).status == 200


def test_the_app_is_never_followed_somewhere_else(site):
    site.override["POST /heartbeat"] = (307, {})
    site.valid_keys.add("sor_good")
    resp = Client(site.url, key="sor_good").call("POST", "/heartbeat", {})
    assert resp.status == 307
    assert [r["path"] for r in site.requests] == ["/pub/sorceress/v1/heartbeat"]


def test_a_closed_app_says_refused_not_the_unreachable_second_address(monkeypatch):
    """Docker Desktop's host has an IPv4 and an IPv6 address; a container can't route to the IPv6 one."""
    errors = {"192.168.65.254": ConnectionRefusedError(111, "Connection refused"),
              "fdc4:f303:9324::254": OSError(101, "Network is unreachable")}

    def connect(addr, *a, **kw):
        raise errors[addr[0]]
    monkeypatch.setattr(api.socket, "create_connection", connect)
    _resolves_to(monkeypatch, "192.168.65.254", "fdc4:f303:9324::254")
    with pytest.raises(NetworkError) as e:
        Client("http://host.docker.internal:47815", key="sor_x").call("POST", "/heartbeat", {})
    assert "refused" in str(e.value) and "unreachable" not in str(e.value)


def test_the_app_is_tried_again_soon_and_named_in_the_log(tmp_path, rec, caplog):
    """A closed app: the helper asks again within seconds, however long it has been closed, and says what to do."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]  # nothing listens here once the socket is gone
    settings = Settings.from_env({"TASTR_URL": f"http://127.0.0.1:{closed}", "SORCERESS_DATA": str(tmp_path)})

    class Enough(Exception):
        pass

    def sleep(seconds):
        rec.sleep(seconds)
        if len(rec.sleeps) >= 12:
            raise Enough

    with caplog.at_level("WARNING"), pytest.raises(Enough):
        pair(Client(settings.url), settings, sleep=sleep, out=rec.out, poll_interval=0.0)
    assert max(rec.sleeps) <= 15.0
    assert "the Tastr app at" in caplog.text and "is it open?" in caplog.text


def test_a_site_still_backs_off_to_five_minutes():
    from tastr_sorceress.backoff import for_site
    assert for_site(False).cap == 300.0 and for_site(True).cap == 15.0


def test_an_app_that_answers_with_errors_still_backs_off(site, rec, tmp_path):
    """Open but failing is not closed: answered errors keep the long backoff, as for a site."""
    settings = Settings.from_env({"TASTR_URL": site.url, "SORCERESS_DATA": str(tmp_path)})
    site.override["POST /pair/start"] = (503, {"error": "busy"})

    class Enough(Exception):
        pass

    def sleep(seconds):
        rec.sleep(seconds)
        if len(rec.sleeps) >= 8:
            raise Enough

    with pytest.raises(Enough):
        pair(Client(settings.url), settings, sleep=sleep, out=rec.out, poll_interval=0.0)
    assert max(rec.sleeps) > 60.0
