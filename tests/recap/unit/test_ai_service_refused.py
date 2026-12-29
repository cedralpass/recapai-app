"""When the AI service refuses Recap's key (401), the logs say so and the job fails instead of looking fine."""

import logging
from unittest.mock import patch

import httpx
import pytest

from recap import db, tasks
from recap.aiapi_helper import AiApiHelper, AiServiceRefusedError
from recap.config import Config
from recap.models import Article

KEY = "recaps-private-key"


@pytest.fixture
def refused(recap_app, monkeypatch):
    """The AI service answers every call as aiapi/auth.py does for a wrong key. Yields the logged errors."""
    monkeypatch.setattr(Config, "AI_API_SECRET_KEY", KEY)
    records = []
    handler = logging.Handler(level=logging.ERROR)
    handler.emit = lambda record: records.append(record.getMessage())
    logger = recap_app.logger
    monkeypatch.setattr(logger, "disabled", False)
    logger.addHandler(handler)
    with (
        recap_app.app_context(),
        patch("recap.aiapi_helper.httpx.post", return_value=httpx.Response(401, json="Not Authorized")),
    ):
        yield records
    logger.removeHandler(handler)


def assert_logged_once(errors, path):
    [error] = errors
    assert f"AI service refused {path} (401)" in error
    assert "AI_API_SECRET_KEY" in error
    assert KEY not in error


@pytest.mark.unit
@pytest.mark.recap
class TestHelper:
    @pytest.mark.parametrize("page", ["Article text.", False], ids=["page read", "site down"])
    def test_classify_raises(self, page, refused):
        with patch("recap.aiapi_helper.fetch_article_content", return_value=page):
            with pytest.raises(AiServiceRefusedError):
                AiApiHelper.ClassifyUrl("https://example.com/a", 1)
        assert_logged_once(refused, "/classify_url")

    def test_perform_task_raises(self, refused):
        with pytest.raises(AiServiceRefusedError):
            AiApiHelper.PerformTask("c", "p", "f", 1)
        assert_logged_once(refused, "/process_task")

    def test_embed_logs_and_returns_none(self, refused):
        assert AiApiHelper.EmbedText("text") is None
        assert_logged_once(refused, "/embed")


@pytest.mark.unit
@pytest.mark.recap
class TestCallers:
    def test_classify_job_fails(self, refused, test_user):
        article = Article(url_path="https://example.com/a", user_id=test_user.id, content_text="Text.")
        db.session.add(article)
        db.session.commit()
        with pytest.raises(AiServiceRefusedError):
            tasks.classify_url(article.url_path, test_user.id, article_id=article.id)
        assert article.classified is None

    def test_category_job_fails(self, refused, test_user):
        with patch("recap.taxonomy_helpers.build_rich_organize_context", return_value="context"):
            with pytest.raises(AiServiceRefusedError):
                tasks.organize_taxonomy_task(test_user.id)

    def test_search_page_still_loads(self, refused, authenticated_client):
        assert authenticated_client.get("/search?q=flask").status_code == 200
        assert_logged_once(refused, "/embed")
