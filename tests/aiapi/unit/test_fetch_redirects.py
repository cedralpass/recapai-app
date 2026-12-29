"""fetch_article_content checks the address of every hop, not just the link it was given."""

import socket
from unittest.mock import patch

import httpx
import pytest
import respx

from aiapi.classify import fetch_article_content

START = "https://public.example/start"
ARTICLE = "<html><body><article>" + "<p>A long enough paragraph of article text.</p>" * 20 + "</article></body></html>"
ADDRESSES = {
    "public.example": "93.184.216.34",
    "other-public.example": "93.184.216.35",
    "internal.example": "10.0.0.5",
    "metadata.example": "169.254.169.254",
}


@pytest.fixture
def fetch(aiapi_app):
    def resolve(host, *_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ADDRESSES.get(host, host), 0))]

    def run(url=START):
        with aiapi_app.app_context(), patch("aiapi.classify.socket.getaddrinfo", resolve):
            return fetch_article_content(url)

    return run


def redirect_to(url):
    return httpx.Response(302, headers={"location": url})


@pytest.mark.unit
@pytest.mark.aiapi
class TestRedirects:
    @respx.mock
    def test_public_redirect_is_followed(self, fetch):
        respx.get(START).mock(return_value=redirect_to("https://other-public.example/article"))
        respx.get("https://other-public.example/article").mock(return_value=httpx.Response(200, html=ARTICLE))
        assert "article text" in fetch()

    @respx.mock
    @pytest.mark.parametrize(
        "target",
        [
            "https://internal.example/admin",
            "https://metadata.example/latest/meta-data/",
            "https://127.0.0.1/",
            "http://other-public.example/article",  # same rule as the first link: https only
        ],
    )
    def test_unsafe_redirect_is_never_requested(self, target, fetch):
        respx.get(START).mock(return_value=redirect_to(target))
        private = respx.get(target).mock(return_value=httpx.Response(200, html=ARTICLE))
        assert fetch() is None
        assert not private.called

    @respx.mock
    def test_unsafe_address_after_a_public_hop_is_never_requested(self, fetch):
        respx.get(START).mock(return_value=redirect_to("https://other-public.example/hop"))
        respx.get("https://other-public.example/hop").mock(return_value=redirect_to("https://internal.example/"))
        private = respx.get("https://internal.example/").mock(return_value=httpx.Response(200, html=ARTICLE))
        assert fetch() is None
        assert not private.called

    @respx.mock
    def test_unsafe_first_link_is_never_requested(self, fetch):
        private = respx.get("https://internal.example/").mock(return_value=httpx.Response(200, html=ARTICLE))
        assert fetch("https://internal.example/") is None
        assert not private.called
