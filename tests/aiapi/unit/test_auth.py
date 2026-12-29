"""Every AI path refuses a request unless it carries AI_API_SECRET_KEY, and never calls OpenAI for one it refuses."""

import json
from unittest.mock import MagicMock, patch

import pytest

from aiapi import create_app
from aiapi.config import AIAPIConfig

SECRET = "test-secret-key"  # what the aiapi_app fixture configures

PATHS = {
    "/classify_url": {"url": "https://example.com/a", "ref_key": "1", "content": "Article text."},
    "/process_task": {"context": "c", "prompt": "p", "format": "f", "ref_key": "1"},
    "/embed": {"text": "some text"},
}


@pytest.fixture
def openai_calls():
    """Stand in for OpenAI on all three paths; the list grows by one each time a client is made."""
    calls = []

    def make_client(**_kwargs):
        calls.append(1)
        client = MagicMock()
        client.chat.completions.create.return_value.choices = [
            MagicMock(message=MagicMock(content=json.dumps({"ok": True})))
        ]
        client.embeddings.create.return_value.data = [MagicMock(embedding=[0.1])]
        return client

    with (
        patch("aiapi.classify.OpenAI", make_client),
        patch("aiapi.task_processor.OpenAI", make_client),
        patch("aiapi.embeddings.OpenAI", make_client),
    ):
        yield calls


@pytest.mark.unit
@pytest.mark.aiapi
@pytest.mark.parametrize("path", PATHS)
class TestSecretRequired:
    def test_right_secret_is_accepted(self, path, aiapi_client, openai_calls):
        response = aiapi_client.post(path, data={**PATHS[path], "secret": SECRET})
        assert response.status_code == 200
        assert len(openai_calls) == 1

    @pytest.mark.parametrize(
        "secret",
        ["", " ", "definitely-wrong", "abc123", SECRET[:-1], SECRET + "x", SECRET.upper(), "clé"],
    )
    def test_wrong_or_empty_secret_is_refused(self, path, secret, aiapi_client, openai_calls):
        response = aiapi_client.post(path, data={**PATHS[path], "secret": secret})
        assert response.status_code == 401
        assert openai_calls == []

    def test_missing_secret_is_refused(self, path, aiapi_client, openai_calls):
        assert aiapi_client.post(path, data=PATHS[path]).status_code == 401
        assert openai_calls == []

    @pytest.mark.parametrize("blank_key", ["", "  ", None])
    def test_blank_key_refuses_everything(self, path, blank_key, aiapi_app, openai_calls):
        aiapi_app.config["AI_API_SECRET_KEY"] = blank_key
        client = aiapi_app.test_client()
        for secret in ["", "  ", "None", SECRET]:
            assert client.post(path, data={**PATHS[path], "secret": secret}).status_code == 401
        assert client.post(path, data=PATHS[path]).status_code == 401
        assert openai_calls == []


@pytest.mark.unit
@pytest.mark.aiapi
def test_app_takes_the_key_from_its_environment():
    """The aiapi_app fixture overrides the key, so check the real startup path here."""
    assert create_app().config["AI_API_SECRET_KEY"] == AIAPIConfig.AI_API_SECRET_KEY
