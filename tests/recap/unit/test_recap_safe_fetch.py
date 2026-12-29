"""Saving a link must never make Recap's own page fetcher connect to an internal address."""

import socket
from unittest.mock import patch

import httpx
import pytest

from recap.aiapi_helper import AiApiHelper, fetch_article_content

DNS = {"public.example": "93.184.216.34", "internal.example": "10.0.0.5"}
ARTICLE = "<html><body><article>" + "<p>A long enough paragraph of article text.</p>" * 20 + "</article></body></html>"
UNSAFE = [
    "http://internal.example/admin",
    "https://internal.example/admin",
    "http://localhost:6379/",
    "http://127.0.0.1:8000/health",
    "http://169.254.169.254/latest/meta-data/",
    "http://100.64.0.1/",
    "http://[::1]/",
    "http://2130706433/",  # 127.0.0.1 written as one number
    "file:///etc/passwd",
]


@pytest.fixture
def web(recap_app):
    """A fake internet: `pages` maps URL to response, `connections` lists the addresses connected to."""

    class Web:
        pages = {}
        connections = []

        def handle(self, _transport, request):
            self.connections.append(request.url.host)
            return self.pages[str(request.url.copy_with(host=request.extensions["sni_hostname"]))]

    def getaddrinfo(host, *_args, **_kwargs):
        if host.endswith(".example") and host not in DNS:
            raise socket.gaierror("Name not found")
        address = {"localhost": "127.0.0.1", "2130706433": "127.0.0.1", **DNS}.get(host, host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, 0))]

    web = Web()
    web.pages, web.connections = {}, []
    with (
        recap_app.app_context(),
        patch("aiapi.safe_fetch.socket.getaddrinfo", getaddrinfo),
        patch.object(httpx.HTTPTransport, "handle_request", lambda t, r: web.handle(t, r)),
    ):
        yield web


@pytest.mark.unit
@pytest.mark.recap
class TestRecapFetchIsPublicOnly:
    @pytest.mark.parametrize("scheme", ["http", "https"])
    def test_public_page_is_read(self, scheme, web):
        web.pages = {f"{scheme}://public.example/a": httpx.Response(200, html=ARTICLE)}
        assert "article text" in fetch_article_content(f"{scheme}://public.example/a")
        assert web.connections == ["93.184.216.34"]

    def test_http_to_https_redirect_is_followed(self, web):
        web.pages = {
            "http://public.example/a": httpx.Response(301, headers={"location": "https://public.example/a"}),
            "https://public.example/a": httpx.Response(200, html=ARTICLE),
        }
        assert "article text" in fetch_article_content("http://public.example/a")

    @pytest.mark.parametrize("url", UNSAFE)
    def test_internal_link_is_never_connected_to(self, url, web):
        assert fetch_article_content(url) is False
        assert web.connections == []

    @pytest.mark.parametrize("url", UNSAFE)
    def test_redirect_to_internal_address_is_never_connected_to(self, url, web):
        web.pages = {"https://public.example/a": httpx.Response(302, headers={"location": url})}
        assert not fetch_article_content("https://public.example/a")
        assert web.connections == ["93.184.216.34"]

    def test_internal_and_nonexistent_sites_look_the_same(self, web):
        assert fetch_article_content("https://internal.example/") is False
        assert fetch_article_content("https://missing.example/") is False

    def test_refused_link_is_classified_from_its_url_alone(self, web):
        with patch("recap.aiapi_helper.httpx.post") as post:
            post.return_value.json.return_value = {"summary": "s"}
            result = AiApiHelper.ClassifyUrl("https://internal.example/admin", 1)
        assert result["site_down"] is True
        assert "content" not in post.call_args[1]["data"]
        assert post.call_args[1]["data"]["skip_fetch"] == "1"  # and the AI service won't try it either
