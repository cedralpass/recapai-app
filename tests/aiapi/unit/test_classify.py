import json
import socket
from unittest.mock import MagicMock, patch

import pytest


def _dns_returning(ip):
    """Return a socket.getaddrinfo side_effect that resolves to a single IP."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, 0))]


@pytest.mark.unit
@pytest.mark.aiapi
class TestIsSafeUrl:
    """Unit tests for the SSRF guard in aiapi.classify._is_safe_url."""

    def test_valid_https_public_url(self):
        from aiapi.classify import _is_safe_url

        with patch("socket.getaddrinfo", return_value=_dns_returning("93.184.216.34")):
            assert _is_safe_url("https://example.com/article") is True

    def test_http_scheme_rejected(self):
        from aiapi.classify import _is_safe_url

        assert _is_safe_url("http://example.com/article") is False

    def test_file_scheme_rejected(self):
        from aiapi.classify import _is_safe_url

        assert _is_safe_url("file:///etc/passwd") is False

    def test_empty_string_rejected(self):
        from aiapi.classify import _is_safe_url

        assert _is_safe_url("") is False

    def test_no_hostname_rejected(self):
        from aiapi.classify import _is_safe_url

        assert _is_safe_url("https://") is False

    def test_loopback_rejected(self):
        from aiapi.classify import _is_safe_url

        with patch("socket.getaddrinfo", return_value=_dns_returning("127.0.0.1")):
            assert _is_safe_url("https://localhost/secret") is False

    def test_private_10_block_rejected(self):
        from aiapi.classify import _is_safe_url

        with patch("socket.getaddrinfo", return_value=_dns_returning("10.0.0.1")):
            assert _is_safe_url("https://internal.corp/data") is False

    def test_private_192_168_block_rejected(self):
        from aiapi.classify import _is_safe_url

        with patch("socket.getaddrinfo", return_value=_dns_returning("192.168.1.1")):
            assert _is_safe_url("https://router.local/") is False

    def test_link_local_aws_metadata_rejected(self):
        """169.254.169.254 is the cloud instance metadata endpoint — must be blocked."""
        from aiapi.classify import _is_safe_url

        with patch("socket.getaddrinfo", return_value=_dns_returning("169.254.169.254")):
            assert _is_safe_url("https://metadata.internal/") is False

    def test_unresolvable_hostname_rejected(self):
        from aiapi.classify import _is_safe_url

        with patch("socket.getaddrinfo", side_effect=socket.gaierror("Name not found")):
            assert _is_safe_url("https://does-not-exist.invalid/") is False


@pytest.mark.unit
@pytest.mark.aiapi
class TestClassify:
    def test_unauthorized_access(self, aiapi_client):
        """Test that unauthorized requests are rejected."""
        print("\nTesting unauthorized access to classify endpoint")
        response = aiapi_client.post("/classify_url", data={"url": "http://example.com", "ref_key": "test-ref-key"})
        print(f"Response status code: {response.status_code}")
        print(f"Response data: {response.data}")
        assert response.status_code == 401

    # assert b"Not Authorized" in response.data

    @patch("aiapi.classify.OpenAI")
    def test_classify_endpoint(self, mock_openai, aiapi_client):
        """Test the classification endpoint with mocked OpenAI."""
        mock_completion = MagicMock()
        mock_response = {
            "author": "Better Stack Community",
            "blog_title": "How to Start Logging with Flask",
            "category": "Software Architecture",
            "key_topics": [
                "Flask logging setup",
                "Importance of logging in applications",
                "Use of third-party logging tools",
            ],
            "sub_categories": ["Flask Framework", "Application Monitoring", "Debugging Techniques"],
            "summary": "This blog post provides a comprehensive guide on implementing logging in Flask applications. It covers the basics of logging, setting up a simple logging configuration, and using third-party logging tools for better log management. The guide emphasizes the importance of logging for monitoring and debugging Flask applications and provides code examples to help developers get started.",
            "url": "https://betterstack.com/community/guides/logging/how-to-start-logging-with-flask/",
        }
        # Convert mock_response to a JSON string since that's what the API would return
        mock_completion.choices = [MagicMock()]
        mock_completion.choices[0].message = MagicMock()
        mock_completion.choices[0].message.content = json.dumps(mock_response)
        mock_openai.return_value.chat.completions.create.return_value = mock_completion

        response = aiapi_client.post(
            "/classify_url",
            data={
                "url": "https://betterstack.com/community/guides/logging/how-to-start-logging-with-flask/",
                "secret": "test-secret-key",
                "ref_key": "2",
            },
        )

        print(f"Response status code: {response.status_code}")
        print(f"Response data: {response.data}")
        assert response.status_code == 200

        response_data = json.loads(response.data)
        assert response_data["category"] == "Software Architecture"
        assert response_data["author"] == "Better Stack Community"
        assert response_data["blog_title"] == "How to Start Logging with Flask"
        assert len(response_data["key_topics"]) == 3
        assert len(response_data["sub_categories"]) == 3
        assert response_data["ref_key"] == "2"

    def test_build_prompt_url_only(self, aiapi_client):
        """build_prompt with no content uses URL-only instructions."""
        from aiapi.classify import build_prompt

        with aiapi_client.application.app_context():
            messages = build_prompt("https://example.com/post", content=None)
        assert len(messages) == 2
        assert messages[0]["role"] == "system"
        assert "ONLY the URL" in messages[0]["content"] or "only the URL" in messages[0]["content"]
        assert messages[1]["role"] == "user"
        assert "https://example.com/post" in messages[1]["content"]

    def test_build_prompt_with_content(self, aiapi_client):
        """build_prompt with content includes article text and instructs to use only provided text."""
        from aiapi.classify import build_prompt

        with aiapi_client.application.app_context():
            messages = build_prompt("https://example.com/post", content="Full article body here.")
        assert len(messages) == 2
        assert messages[0]["role"] == "system"
        assert "provided" in messages[0]["content"].lower()
        assert (
            "only on the provided text" in messages[0]["content"].lower()
            or "only on the provided" in messages[0]["content"].lower()
        )
        assert messages[1]["role"] == "user"
        assert "Full article body here." in messages[1]["content"]
        assert "https://example.com/post" in messages[1]["content"]

    def test_build_prompt_with_categories_prefers_existing(self, aiapi_client):
        """When categories are provided they appear in the system prompt as preferred choices."""
        from aiapi.classify import build_prompt

        cats = ["Machine Learning", "DevOps", "Product Management"]
        with aiapi_client.application.app_context():
            messages = build_prompt("https://example.com/post", content="Some article text.", categories=cats)
        system = messages[0]["content"]
        assert "Machine Learning" in system
        assert "DevOps" in system
        assert "Product Management" in system
        assert "genuinely covers that domain" in system

    def test_build_prompt_no_categories_generic_instruction(self, aiapi_client):
        """When no categories are provided the prompt uses a generic category instruction."""
        from aiapi.classify import build_prompt

        with aiapi_client.application.app_context():
            messages = build_prompt("https://example.com/post", content="Some article text.", categories=None)
        system = messages[0]["content"]
        assert "Software Architecture" not in system
        assert "Leadership" not in system
        assert "category" in system.lower()

    def test_build_prompt_empty_categories_generic_instruction(self, aiapi_client):
        """An empty categories list falls back to the generic instruction."""
        from aiapi.classify import build_prompt

        with aiapi_client.application.app_context():
            messages = build_prompt("https://example.com/post", content="Some text.", categories=[])
        assert "genuinely covers that domain" not in messages[0]["content"]

    @patch("aiapi.classify.OpenAI")
    def test_classify_endpoint_with_content(self, mock_openai, aiapi_client):
        """Classify endpoint with content in request uses content in prompt."""
        mock_completion = MagicMock()
        mock_response = {
            "author": "Blog Author",
            "blog_title": "MCP and Render",
            "category": "Artificial Intelligence",
            "key_topics": ["MCP", "Render", "Agents"],
            "sub_categories": ["AI Tools", "DevOps", "MCP"],
            "summary": "Article about Model Context Protocol and Render.",
            "url": "https://example.com/mcp-render",
        }
        mock_completion.choices = [MagicMock()]
        mock_completion.choices[0].message = MagicMock()
        mock_completion.choices[0].message.content = json.dumps(mock_response)
        mock_openai.return_value.chat.completions.create.return_value = mock_completion

        response = aiapi_client.post(
            "/classify_url",
            data={
                "url": "https://example.com/mcp-render",
                "secret": "test-secret-key",
                "ref_key": "3",
                "content": "This article explains Model Context Protocol (MCP) and how to use it with Render.",
            },
        )
        assert response.status_code == 200
        create_call = mock_openai.return_value.chat.completions.create
        messages = create_call.call_args[1]["messages"]
        user_msg = next((m["content"] for m in messages if m["role"] == "user"), "")
        assert "Model Context Protocol" in user_msg or "MCP" in user_msg
        assert "This article explains" in user_msg


class TestClassifySkipFetchAndTitleHint:
    def _mock_completion(self, mock_openai):
        mock_completion = MagicMock()
        mock_completion.choices = [MagicMock()]
        mock_completion.choices[0].message.content = json.dumps(
            {
                "author": "Unknown",
                "blog_title": "T",
                "category": "C",
                "summary": "S",
                "key_topics": [],
                "sub_categories": [],
            }
        )
        mock_openai.return_value.chat.completions.create.return_value = mock_completion

    @patch("aiapi.classify.fetch_article_content")
    @patch("aiapi.classify.OpenAI")
    def test_skip_fetch_skips_fallback_fetch(self, mock_openai, mock_fetch, aiapi_client):
        self._mock_completion(mock_openai)
        response = aiapi_client.post(
            "/classify_url",
            data={
                "url": "https://medium.com/x/some-post",
                "secret": "test-secret-key",
                "ref_key": "1",
                "skip_fetch": "1",
            },
        )
        assert response.status_code == 200
        mock_fetch.assert_not_called()

    @patch("aiapi.classify.fetch_article_content", return_value=None)
    @patch("aiapi.classify.OpenAI")
    def test_without_skip_fetch_still_falls_back(self, mock_openai, mock_fetch, aiapi_client):
        self._mock_completion(mock_openai)
        aiapi_client.post(
            "/classify_url",
            data={"url": "https://example.com/some-post", "secret": "test-secret-key", "ref_key": "1"},
        )
        mock_fetch.assert_called_once()

    @patch("aiapi.classify.OpenAI")
    def test_title_hint_reaches_url_only_prompt(self, mock_openai, aiapi_client):
        self._mock_completion(mock_openai)
        aiapi_client.post(
            "/classify_url",
            data={
                "url": "https://medium.com/blogflyer/12-claude-code-techniques-3f1ab92cc301",
                "secret": "test-secret-key",
                "ref_key": "1",
                "skip_fetch": "1",
                "title_hint": "12 claude code techniques",
            },
        )
        messages = mock_openai.return_value.chat.completions.create.call_args[1]["messages"]
        assert "'12 claude code techniques'" in messages[0]["content"]

    def test_title_hint_ignored_when_content_present(self, aiapi_client):
        from aiapi.classify import build_prompt

        with aiapi_client.application.app_context():
            messages = build_prompt("https://example.com/post", content="Body.", title_hint="some hint")
        assert "some hint" not in messages[0]["content"]
