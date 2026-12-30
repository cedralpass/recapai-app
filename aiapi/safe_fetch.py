"""Fetching links that users give us, without letting them reach our own network (SSRF)."""

import ipaddress
import socket
import time
import zlib

import httpx

MAX_PAGE_BYTES = 5 * 1024 * 1024  # after unpacking; the same limit as page HTML sent to Recap's API
MAX_FETCH_SECONDS = 30
MAX_REDIRECTS = 20
PAGE_TYPES = ("text/html", "application/xhtml+xml", "text/plain")


def public_addresses(hostname):
    """The IP addresses `hostname` resolves to, or [] unless every one of them is on the public internet.

    Refuses loopback, private and shared (100.64/10) ranges, link-local (169.254/16, cloud metadata),
    multicast and reserved addresses.
    """
    try:
        results = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(sockaddr[0] for *_rest, sockaddr in results))
        ips = [ipaddress.ip_address(address) for address in addresses]
    except (OSError, ValueError):  # doesn't resolve, or isn't a usable name or address
        return []
    if any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ips):
        return []
    return addresses


class UnsafeUrlError(Exception):
    """A request, or a redirect it led to, points at an address we must not fetch."""


class PublicOnlyTransport(httpx.BaseTransport):
    """Sends requests to public addresses only (SSRF guard), and only over the given schemes.

    httpx calls this for the first request and for every redirect. It connects to the exact address
    it checked: letting httpx look the name up again would give an attacker's DNS server the chance
    to answer with a private address the second time.
    """

    def __init__(self, schemes=("https",)):
        self._schemes = schemes
        # No kept-alive connections: they are matched by address, so two sites sharing one address
        # would share a connection that was set up for the first site's name.
        self._transport = httpx.HTTPTransport(limits=httpx.Limits(max_keepalive_connections=0))

    def handle_request(self, request):
        hostname = request.url.raw_host.decode("ascii")
        addresses = public_addresses(hostname) if request.url.scheme in self._schemes else []
        if not addresses:
            raise UnsafeUrlError(f"not a public {' or '.join(self._schemes)} address: {request.url}")
        for address in addresses:
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=address),
                headers=request.headers,  # already carries the site's own name as Host
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": hostname},  # the certificate must match the name
            )
            try:
                return self._transport.handle_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                error = e  # e.g. an IPv6 address where there is no IPv6 route: try the next one
        raise error

    def close(self):
        self._transport.close()


class UnreadablePageError(Exception):
    """The link works, but it isn't a page we can read. `reason` is "too_large" or "not_a_page"."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _read_body(response, deadline):
    """The response's body, unpacked. Stops as soon as it passes MAX_PAGE_BYTES or the deadline."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in ("", "identity", "gzip", "x-gzip"):
        raise httpx.DecodingError(f"unexpected content encoding: {encoding}")
    # We unpack it ourselves: httpx unpacks a whole chunk at once, and a 64 KB chunk can hold 66 MB.
    unzip = zlib.decompressobj(16 + zlib.MAX_WBITS) if "gzip" in encoding else None
    body = bytearray()
    for chunk in response.stream:
        if time.monotonic() > deadline:
            raise httpx.ReadTimeout("page took too long to download")
        if unzip:
            try:
                chunk = unzip.decompress(chunk, MAX_PAGE_BYTES + 1 - len(body))
            except zlib.error as e:
                raise httpx.DecodingError(str(e)) from e
        body += chunk
        if len(body) > MAX_PAGE_BYTES:
            raise UnreadablePageError("too_large")
        if unzip and unzip.eof:
            break
    return bytes(body)


def _read_page(response, deadline):
    """A finished copy of a streamed response. The body is read only if it is a page that loaded."""
    body = b""
    if response.is_success:  # checked first, so a 403 is reported as a 403 whatever its type
        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type and content_type not in PAGE_TYPES:
            raise UnreadablePageError("not_a_page")
        body = _read_body(response, deadline)
    headers = [
        (name, value)
        for name, value in response.headers.multi_items()
        if name.lower() not in ("content-encoding", "content-length", "transfer-encoding")
    ]
    return httpx.Response(response.status_code, headers=headers, content=body, request=response.request)


def fetch_public(url, timeout, schemes=("https",)):
    """GET a user-supplied link, following redirects. Use this for every link a user gives us.

    `timeout` covers each network step, and MAX_FETCH_SECONDS the whole download. The total is checked
    between steps, so a fetch can run over it by about one `timeout`.

    Raises UnsafeUrlError if the link, or a redirect, isn't at a public address we can look up, and
    UnreadablePageError if it's too large or not a web page.
    """
    deadline = time.monotonic() + MAX_FETCH_SECONDS
    with httpx.Client(
        timeout=timeout,
        headers={"User-Agent": "Recap/1.0 (article bookmarking service)", "Accept-Encoding": "gzip"},
        transport=PublicOnlyTransport(schemes),
    ) as client:
        request = client.build_request("GET", url)
        # Redirects are followed here because httpx would read each one's whole body, however large.
        for _ in range(MAX_REDIRECTS + 1):
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout("too long spent following redirects")
            response = client.send(request, stream=True)
            try:
                if response.next_request is None:
                    return _read_page(response, deadline)
                request = response.next_request
            finally:
                response.close()
    raise httpx.TooManyRedirects("too many redirects", request=request)
