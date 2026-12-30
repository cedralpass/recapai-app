"""fetch_public stops early on responses that are too big, too slow, or not web pages.

These run against a real local web server, so streaming and unpacking are the real thing.
"""

import gzip
import threading
import time
import tracemalloc
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpcore
import httpx
import pytest

from aiapi import safe_fetch
from aiapi.safe_fetch import MAX_PAGE_BYTES, UnreadablePageError, fetch_public

pytestmark = [pytest.mark.unit, pytest.mark.aiapi]
HTML = {"Content-Type": "text/html; charset=utf-8"}


@pytest.fixture
def site():
    """A local site. Set `status`, `headers` and `chunks`; `sent` counts the body bytes it got to send."""

    class Site:
        status, headers, chunks, sent, requests = 200, HTML, (b"<p>hi</p>",), 0, []
        slow_headers = False
        addresses = ("127.0.0.1",)

        def get(self, path="/"):
            with patch.object(safe_fetch, "public_addresses", return_value=list(self.addresses)):
                return fetch_public(self.url + path, timeout=5, schemes=("http",))

    site = Site()
    site.requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            site.requests.append(dict(self.headers))
            if site.slow_headers:
                self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                return self.send_chunks(endless(b"x", delay=0.05))
            self.send_response(302 if self.path == "/redirect" else site.status)
            if self.path == "/redirect":
                self.send_header("Location", "/")
            for name, value in site.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.send_chunks(site.chunks)

        def send_chunks(self, chunks):
            try:
                for chunk in chunks:
                    self.wfile.write(chunk)
                    site.sent += len(chunk)
            except OSError:
                pass  # the fetcher hung up, as it should

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    site.url = f"http://site.example:{server.server_port}"
    yield site
    server.shutdown()
    server.server_close()


def endless(chunk=b"x" * 65536, delay=0):
    while True:
        yield chunk
        time.sleep(delay)


def test_ordinary_page_is_read_whole(site):
    site.chunks = ["<p>caf\u00e9</p>".encode()] * 1000
    response = site.get()
    assert response.text == "<p>caf\u00e9</p>" * 1000
    assert response.status_code == 200


def test_charset_from_the_header_is_used(site):
    site.headers, site.chunks = {"Content-Type": "text/html; charset=iso-8859-1"}, ["caf\u00e9".encode("latin-1")]
    assert site.get().text == "caf\u00e9"


def test_gzipped_page_is_unpacked(site):
    packed = gzip.compress(b"<p>hello</p>" * 5000)
    site.headers = {**HTML, "Content-Encoding": "gzip"}
    site.chunks = [packed[:10], packed[10:]]
    assert site.get().text == "<p>hello</p>" * 5000
    assert site.requests[0]["Accept-Encoding"] == "gzip"


def test_page_at_the_limit_is_read_and_one_byte_more_is_not(site):
    site.chunks = [b"x" * MAX_PAGE_BYTES]
    assert len(site.get().content) == MAX_PAGE_BYTES
    site.chunks = [b"x" * MAX_PAGE_BYTES, b"x"]
    with pytest.raises(UnreadablePageError) as error:
        site.get()
    assert error.value.reason == "too_large"


def test_endless_page_is_dropped_at_the_limit(site):
    site.chunks = endless()
    with pytest.raises(UnreadablePageError, match="too_large"):
        site.get()
    assert site.sent < 4 * MAX_PAGE_BYTES  # the extra is what the sockets buffered


def test_tiny_file_that_unpacks_to_a_huge_one_uses_little_memory(site):
    packer = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    packed = b"".join(packer.compress(bytes(1024 * 1024)) for _ in range(200)) + packer.flush()
    site.headers, site.chunks = {**HTML, "Content-Encoding": "gzip"}, [packed]
    tracemalloc.start()
    try:
        with pytest.raises(UnreadablePageError, match="too_large"):
            site.get()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 4 * MAX_PAGE_BYTES  # unpacked, it is 200 MB


@pytest.mark.parametrize("encoding, body", [("br", b"abc"), ("gzip", b"not gzip at all")])
def test_unusable_encoding_is_an_error(encoding, body, site):
    site.headers, site.chunks = {**HTML, "Content-Encoding": encoding}, [body]
    with pytest.raises(httpx.DecodingError):
        site.get()


@pytest.mark.parametrize("slow_headers", [False, True])
def test_slow_drip_is_cut_off(slow_headers, site):
    site.slow_headers = slow_headers
    site.chunks = endless(b"x", delay=0.05)  # never idle long enough for the per-read timeout
    started = time.monotonic()
    with patch.object(safe_fetch, "MAX_FETCH_SECONDS", 0.5), pytest.raises(httpx.TimeoutException):
        site.get()
    assert time.monotonic() - started < 3


def test_many_dead_addresses_share_one_time_limit(site):
    site.addresses = [f"93.184.216.{n}" for n in range(50)]
    waits = []

    def never_connects(_self, _host, _port, timeout=None, **_kwargs):
        waits.append(timeout)
        time.sleep(min(timeout, 0.2))
        raise httpcore.ConnectTimeout("no answer")

    with (
        patch.object(safe_fetch, "MAX_FETCH_SECONDS", 0.5),
        patch.object(httpcore.SyncBackend, "connect_tcp", never_connects),
        pytest.raises(httpx.TimeoutException),
    ):
        site.get()
    assert len(waits) <= 4


@pytest.mark.parametrize("content_type", ["video/mp4", "application/pdf", "image/png", "APPLICATION/PDF; x=y"])
def test_file_is_refused_without_reading_it(content_type, site):
    site.headers, site.chunks = {"Content-Type": content_type}, endless()
    with pytest.raises(UnreadablePageError) as error:
        site.get()
    assert error.value.reason == "not_a_page"


@pytest.mark.parametrize("headers", [{}, {"Content-Type": "Text/HTML"}, {"Content-Type": "application/xhtml+xml"}])
def test_page_types_are_read(headers, site):
    site.headers = headers
    assert site.get().text == "<p>hi</p>"


@pytest.mark.parametrize("status", [403, 404, 503])
def test_error_status_wins_over_type_and_size(status, site):
    site.status, site.headers, site.chunks = status, {"Content-Type": "application/json"}, endless()
    response = site.get()
    assert response.status_code == status
    with pytest.raises(httpx.HTTPStatusError):
        response.raise_for_status()


def test_redirect_body_is_not_read(site):
    """httpx's own redirect handling reads the whole body of each redirect first."""
    site.chunks = endless()
    with pytest.raises(UnreadablePageError, match="too_large"):  # from the final page, so the redirect was passed
        site.get("/redirect")
    assert len(site.requests) == 2


def test_redirect_loop_ends(site):
    site.status, site.headers, site.chunks = 302, {"Location": "/"}, ()
    with pytest.raises(httpx.TooManyRedirects):
        site.get()
    assert len(site.requests) == safe_fetch.MAX_REDIRECTS + 1
