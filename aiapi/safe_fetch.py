"""Fetching links that users give us, without letting them reach our own network (SSRF)."""

import ipaddress
import socket

import httpx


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


def fetch_public(url, timeout, schemes=("https",)):
    """GET a user-supplied link, following redirects. Use this for every link a user gives us.

    Raises UnsafeUrlError if the link, or a redirect, isn't at a public address we can look up.
    """
    with httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": "Recap/1.0 (article bookmarking service)"},
        transport=PublicOnlyTransport(schemes),
    ) as client:
        return client.get(url)
