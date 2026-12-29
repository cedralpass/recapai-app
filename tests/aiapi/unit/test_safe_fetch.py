"""fetch_article_content only ever connects to public addresses: the ones it checked, on every hop."""

import socket
from unittest.mock import patch

import httpx
import pytest

from aiapi.classify import fetch_article_content
from aiapi.safe_fetch import public_addresses

START = "https://public.example/start"
ARTICLE = "<html><body><article>" + "<p>A long enough paragraph of article text.</p>" * 20 + "</article></body></html>"
PUBLIC, PUBLIC_2, PUBLIC_V6 = "93.184.216.34", "93.184.216.35", "2606:2800:220:1::1"


def resolver(dns):
    """A getaddrinfo that answers from {host: [address, ...]}; IP literals resolve to themselves."""

    def getaddrinfo(host, *_args, **_kwargs):
        addresses = dns.get(host, [] if host.endswith(".example") else [host])
        if not addresses:
            raise socket.gaierror("Name not found")
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, 0)) for address in addresses]

    return getaddrinfo


@pytest.mark.unit
@pytest.mark.aiapi
class TestPublicAddresses:
    def check(self, *addresses):
        with patch("aiapi.safe_fetch.socket.getaddrinfo", resolver({"site.example": list(addresses)})):
            return public_addresses("site.example")

    def test_public_addresses_are_returned_in_order(self):
        assert self.check(PUBLIC_V6, PUBLIC, PUBLIC) == [PUBLIC_V6, PUBLIC]

    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",  # cloud metadata
            "100.64.0.1",  # shared range, used inside some hosting networks
            "0.0.0.0",
            "224.0.0.1",
            "240.0.0.1",
            "::1",
            "::",
            "fe80::1",
            "fd00::1",
            "ff02::1",
            "::ffff:10.0.0.1",  # private IPv4 written as IPv6
            "64:ff9b::a00:1",  # and through NAT64
        ],
    )
    def test_internal_address_is_refused_even_beside_a_public_one(self, address):
        assert self.check(address) == []
        assert self.check(PUBLIC, address) == []

    def test_unresolvable_name_is_refused(self):
        assert self.check() == []


@pytest.fixture
def web(aiapi_app):
    """A fake internet. `connections` lists (address, Host header, TLS name) for every connection made."""

    class Web:
        dns = {"public.example": [PUBLIC], "other.example": [PUBLIC_2], "internal.example": ["10.0.0.5"]}
        pages = {}  # url as the site sees it -> response
        down = set()  # addresses that don't answer
        connections = []

        def handle(self, _transport, request):
            tls_name = request.extensions["sni_hostname"]
            self.connections.append((request.url.host, request.headers["host"], tls_name))
            if request.url.host in self.down:
                raise httpx.ConnectError("no route")
            return self.pages[str(request.url.copy_with(host=tls_name))]()

        def fetch(self, url=START, getaddrinfo=None):
            web = self
            with (
                aiapi_app.app_context(),
                patch("aiapi.safe_fetch.socket.getaddrinfo", getaddrinfo or resolver(self.dns)),
                patch.object(httpx.HTTPTransport, "handle_request", lambda t, r: web.handle(t, r)),
            ):
                return fetch_article_content(url)

    web = Web()
    web.pages, web.down, web.connections = {START: lambda: httpx.Response(200, html=ARTICLE)}, set(), []
    return web


def redirect_to(url):
    return lambda: httpx.Response(302, headers={"location": url})


@pytest.mark.unit
@pytest.mark.aiapi
class TestFetch:
    def test_connects_to_the_checked_address_under_the_sites_own_name(self, web):
        assert "article text" in web.fetch()
        assert web.connections == [(PUBLIC, "public.example", "public.example")]

    def test_name_is_looked_up_once_per_request(self, web):
        """An attacker's DNS that turns private after the check never gets asked again."""
        answers = iter([[PUBLIC], ["10.0.0.5"]])
        lookups = []

        def changing_dns(host, *_args, **_kwargs):
            lookups.append(host)
            return resolver({host: next(answers)})(host)

        assert "article text" in web.fetch(getaddrinfo=changing_dns)
        assert lookups == ["public.example"]
        assert [address for address, *_ in web.connections] == [PUBLIC]

    def test_tries_the_next_address_when_one_is_unreachable(self, web):
        web.dns = {"public.example": [PUBLIC_V6, PUBLIC]}
        web.down = {PUBLIC_V6}
        assert "article text" in web.fetch()
        assert [address for address, *_ in web.connections] == [PUBLIC_V6, PUBLIC]

    def test_unreachable_site_returns_none(self, web):
        web.down = {PUBLIC}
        assert web.fetch() is None

    @pytest.mark.parametrize("location", ["https://other.example/article", "/moved"])
    def test_public_redirect_is_followed(self, location, web):
        target = str(httpx.URL(START).join(location))
        web.pages = {START: redirect_to(location), target: lambda: httpx.Response(200, html=ARTICLE)}
        assert "article text" in web.fetch()
        assert web.connections[1][1] == httpx.URL(target).host

    @pytest.mark.parametrize(
        "target",
        [
            "https://internal.example/admin",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/",
            "http://other.example/article",  # same rule as the first link: https only
        ],
    )
    def test_unsafe_address_is_never_connected_to(self, target, web):
        assert web.fetch(target) is None
        assert web.connections == []

        web.pages = {
            START: redirect_to("https://other.example/hop"),
            "https://other.example/hop": redirect_to(target),
        }
        assert web.fetch() is None
        assert [host for _address, host, _name in web.connections] == ["public.example", "other.example"]

    @pytest.mark.parametrize("url", ["file:///etc/passwd", "https://", "not a url", "https://missing.example/"])
    def test_unusable_link_returns_none(self, url, web):
        assert web.fetch(url) is None
        assert web.connections == []
