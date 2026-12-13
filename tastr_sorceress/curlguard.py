"""Keep the private-address guard in force for yt-dlp's browser-imitating requests.

Some sites (Bandcamp, for one) only answer yt-dlp when it imitates a browser, which it does through curl_cffi.
curl_cffi connects with its own copy of libcurl, which looks up names itself and follows redirects itself, so the
guard in `fetch.public_addresses_only` (which wraps Python's socket.getaddrinfo) would never see those connections.

While a thread is guarded, every curl_cffi request from yt-dlp goes through `_guarded_send` instead:

- the host is looked up here, through the guarded getaddrinfo, so a private, loopback or link-local answer refuses
  the request exactly as it would for any other connection;
- libcurl is told to use that checked address for that host and port (CURLOPT_RESOLVE), so it never asks DNS itself
  and a second answer can't differ from the one that was checked;
- libcurl follows no redirects (CURLOPT_FOLLOWLOCATION off); each redirect comes back here and its new host is
  checked and pinned the same way, at most MAX_REDIRECTS times, as libcurl would have.

Outside a guard the request is sent unchanged. Without curl_cffi installed there is nothing to wrap.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
from urllib.parse import urljoin, urlsplit

MAX_REDIRECTS = 5  # what yt-dlp asks of libcurl
_REDIRECTS = (301, 302, 303, 307, 308)

_installed = False
_install_lock = threading.Lock()


def install(guarded) -> bool:
    """Wrap yt-dlp's curl_cffi handler once. `guarded()` says whether the calling thread is inside a guard.
    False when curl_cffi (or yt-dlp's handler for it) isn't available."""
    global _installed
    with _install_lock:
        if _installed:
            return True
        try:
            from yt_dlp.networking import _curlcffi
        except Exception:  # curl_cffi missing or too old: yt-dlp doesn't register the handler, nothing to wrap
            return False
        handler = getattr(_curlcffi, "CurlCFFIRH", None)
        if handler is None:
            return False
        original = handler._send

        def _send(self, request):
            if not guarded():
                return original(self, request)
            return _guarded_send(self, request, original)

        _send.__wrapped__ = original
        handler._send = _send
        _installed = True
        return True


def pinned_address(host: str, port: int) -> str:
    """The address libcurl is to use for host:port, looked up through socket.getaddrinfo as it stands (the guarded
    one inside a fetch, which raises for a private answer)."""
    results = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for family, _type, _proto, _canon, sockaddr in results:
        if family in (socket.AF_INET, socket.AF_INET6):
            ip = str(sockaddr[0]).split("%", 1)[0]
            return f"[{ip}]" if family == socket.AF_INET6 else ip
    raise socket.gaierror(f"no address for {host}")


_NAME = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.?")


def _target(url: str) -> tuple[str, int, bool]:
    """(host, port, is_ip) exactly as libcurl will see the host: lower case (curl's cache is), a trailing dot kept
    (curl keys "name." and "name" apart, so a pin for one doesn't serve the other). A name that is anything but
    plain ASCII letters, digits, hyphens and dots (which libcurl might rewrite before looking it up) is refused."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    try:
        ipaddress.ip_address(host)
        return host, port, True
    except ValueError:
        pass
    if not _NAME.fullmatch(host):
        raise socket.gaierror(f"refused to look up {host!r}")
    return host, port, False


def _session_for(handler, request):
    # the same instance yt-dlp's own _send picks (instances are kept by these arguments)
    jar = handler._get_cookiejar(request) if "cookie" not in request.headers else None
    return handler._get_instance(cookiejar=jar)


def _guarded_send(handler, request, original):
    from curl_cffi.const import CurlOpt
    from yt_dlp.networking._helper import get_redirect_method
    from yt_dlp.networking.exceptions import HTTPError, TransportError

    for hop in range(MAX_REDIRECTS + 1):
        try:
            host, port, is_ip = _target(request.url)
            address = pinned_address(host, port)  # an address literal is checked too; curl looks nothing up for it
        except socket.gaierror as e:  # as urllib reports a refused lookup: a network error, not a crash
            raise TransportError(cause=e) from e
        session = _session_for(handler, request)
        before = session.curl_options
        pin = {} if is_ip else {CurlOpt.RESOLVE: [f"-{host}:{port}", f"{host}:{port}:{address}"]}
        session.curl_options = {**before, **pin, CurlOpt.FOLLOWLOCATION: 0}
        try:
            return original(handler, request)
        except HTTPError as e:
            location = e.response.headers.get("Location") if e.status in _REDIRECTS else None
            if not location or hop == MAX_REDIRECTS:
                if location:
                    e.redirect_loop = True
                raise
            e.response.close()
            request = _redirected(request, urljoin(request.url, location), get_redirect_method(request.method, e.status))
        finally:
            session.curl_options = before
    raise AssertionError("unreachable")


def _redirected(request, url: str, method: str):
    """The next request of a redirect, as a browser (and libcurl) would send it."""
    new = request.copy()
    same_host = urlsplit(url).hostname == urlsplit(request.url).hostname
    new.url = url
    if method != request.method:
        new.method = method
        if method in ("GET", "HEAD"):
            new.data = None
            for name in ("Content-Type", "Content-Length"):
                new.headers.pop(name, None)
    if not same_host:
        for name in ("Authorization", "Cookie"):
            new.headers.pop(name, None)
    return new
