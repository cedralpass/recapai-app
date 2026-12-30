"""Saved links can't put code in the page, and links Recap can't read are saved with the reason."""

import json
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
import pytest

from aiapi.safe_fetch import UnreadablePageError
from recap import db, tasks
from recap.links import link_problem
from recap.models import Article

pytestmark = [pytest.mark.integration, pytest.mark.recap]
PAYLOAD = "<img src=x onerror=alert(1)>"
GOOD_LINKS = [
    "https://example.com/article",
    "  https://example.com/article\n",
    "https://example.com/a?q=one two&x=%3Cb%3E",
    "https://example.com/a?q=<b>",  # queries are encoded before saving
    "https://ja.wikipedia.org/wiki/日本語",
    "https://en.wikipedia.org/wiki/Python_(programming_language)",
    "https://example.com/it's-fine;v=1,2/~me/@you/a+b/%22",
]
BAD_LINKS = [
    f"https://example.com/{PAYLOAD}",
    'https://example.com/"onclick',
    "https://example.com/a b",
    "https://example.com/a\\b",
    "https://example.com/a\x00b",
    "https://example.com/a\u2028b",
    "http://example.com/a",
    "javascript:alert(1)",
    "https://",
    "https://[broken/",
    "not-a-url",
]


@pytest.fixture
def token(test_user, recap_app):
    with recap_app.app_context():
        return test_user.get_or_create_api_token()


@pytest.fixture
def enqueue(recap_app, mocker):
    job = mocker.MagicMock(id="job-1")
    job.get_status.return_value = "queued"
    return mocker.patch.object(recap_app.task_queue, "enqueue", return_value=job)


def saved_links(app):
    with app.app_context():
        return list(db.session.scalars(db.select(Article.url_path)))


class TestLinkRules:
    @pytest.mark.parametrize("url", GOOD_LINKS)
    def test_good_link_is_accepted_everywhere(self, url, authenticated_client, token, recap_app, enqueue):
        assert link_problem(url) is None
        authenticated_client.post("/", data={"url_path": url})
        assert len(saved_links(recap_app)) == 1
        api = authenticated_client.post(
            "/api/v1/articles", json={"url": url}, headers={"Authorization": f"Bearer {token}"}
        )
        assert api.get_json()["status"] == "exists"

    @pytest.mark.parametrize("path", ["/", "/add_article"])
    def test_both_pages_save_the_link_that_was_checked(self, path, authenticated_client, recap_app, enqueue):
        for _ in range(2):  # the second save finds the first
            authenticated_client.post(path, data={"url_path": f"https://example.com/a?q={PAYLOAD}#<script>"})
        [saved] = saved_links(recap_app)
        assert saved.startswith("https://example.com/a?q=%3Cimg")
        assert enqueue.call_args[1]["kwargs"]["url"] == saved

    @pytest.mark.parametrize("url", BAD_LINKS)
    def test_bad_link_is_refused_everywhere(self, url, authenticated_client, token, recap_app, enqueue):
        authenticated_client.post("/", data={"url_path": url})
        api = authenticated_client.post(
            "/api/v1/articles", json={"url": url}, headers={"Authorization": f"Bearer {token}"}
        )
        authenticated_client.post("/add_article", data={"url_path": url})
        assert api.status_code == 400
        assert api.get_json()["error"] == link_problem(url)
        assert saved_links(recap_app) == []


class TestMessages:
    def test_message_from_a_worker_is_shown_as_text(self, authenticated_client, test_user, recap_app):
        with recap_app.app_context():
            recap_app.redis.setex(f"user_flash:{test_user.id}", 60, f"The site at https://x.example/{PAYLOAD} is down")
        html = authenticated_client.get("/").get_data(as_text=True)
        assert "The site at https://x.example/&lt;img" in html
        assert PAYLOAD not in html

    def test_reclassify_message_has_no_markup(self, authenticated_client, test_user, recap_app, enqueue):
        with recap_app.app_context():
            article = Article(url_path="https://example.com/a", user_id=test_user.id)
            db.session.add(article)
            db.session.commit()
            article_id = article.id
        html = authenticated_client.post(f"/{article_id}/reclassify", follow_redirects=True).get_data(as_text=True)
        assert "Article is being reclassified." in html
        assert "&lt;a" not in html


class TestBodyLimit:
    BODY = json.dumps({"url": "https://example.com/a", "html": "x" * (5 * 1024 * 1024)}).encode()

    def post(self, client, token, **environ):
        return client.post(
            "/api/v1/articles",
            data=self.BODY,
            content_type="application/json",
            headers={"Authorization": f"Bearer {token}"},
            environ_overrides=environ,
        )

    def test_large_body_is_refused_with_json(self, recap_client, token):
        response = self.post(recap_client, token)
        assert response.status_code == 413
        assert response.get_json() == {"error": "Request too large (max 5 MB)"}

    def test_large_chunked_body_is_cut_off(self, recap_client, token, recap_app, enqueue):
        """There's no Content-Length to check, so reading stops at the limit and the partial JSON is refused."""
        chunked = {"CONTENT_LENGTH": "", "HTTP_TRANSFER_ENCODING": "chunked", "wsgi.input_terminated": True}
        assert self.post(recap_client, token, **chunked).status_code == 400
        assert saved_links(recap_app) == []


class TestUnreadableLinks:
    AI = {"author": "Unknown", "blog_title": "Annual Report", "category": "Finance", "summary": "A report."}

    def classify(self, app, user, fetch_error, **fields):
        """Run the real task and helper; only the download and the AI service are faked."""
        with app.app_context():
            article = Article(url_path="https://example.com/report.pdf", user_id=user.id, **fields)
            db.session.add(article)
            db.session.commit()
            with (
                patch.object(tasks, "app", app),  # the task has its own app; use the test's Redis and logger
                patch("recap.aiapi_helper.fetch_public", side_effect=fetch_error),
                patch("recap.aiapi_helper.httpx.post", return_value=httpx.Response(200, json=self.AI)) as post,
                patch("recap.tasks.AiApiHelper.EmbedText", return_value=None),
            ):
                tasks.classify_url(article.url_path, user.id, article.id)
            return article.id, post.call_args[1]["data"]

    @pytest.mark.parametrize("reason", ["too_large", "not_a_page"])
    def test_link_is_saved_with_the_reason(self, reason, authenticated_client, test_user, recap_app, token):
        article_id, sent = self.classify(recap_app, test_user, UnreadablePageError(reason))
        assert sent["skip_fetch"] == "1"  # the AI service doesn't try the link again
        with recap_app.app_context():
            article = db.session.get(Article, article_id)
            assert (article.title, article.category) == ("Annual Report", "Finance")
            assert (article.fetch_status, article.content_source) == (reason, "url_only")
            assert (article.url_only_reason, article.url_guess_summary) == ("unreadable", "A report.")

        notice = "this link is a file or too large for Recap to read"
        assert notice in authenticated_client.get("/").get_data(as_text=True)
        assert notice in authenticated_client.get(f"/{article_id}/show").get_data(as_text=True)
        attention = authenticated_client.get("/settings/reclassify?show=attention")
        assert "Not a readable page" in attention.get_data(as_text=True)
        api = authenticated_client.get(f"/api/v1/articles/{article_id}", headers={"Authorization": f"Bearer {token}"})
        assert api.get_json()["summary_available"] is False

    def test_existing_summary_is_kept(self, authenticated_client, test_user, recap_app):
        article_id, _sent = self.classify(
            recap_app,
            test_user,
            UnreadablePageError("not_a_page"),
            title="Real title",
            summary="Real summary",
            classified=datetime.now(timezone.utc),
        )
        with recap_app.app_context():
            assert db.session.get(Article, article_id).summary == "Real summary"
        html = authenticated_client.get("/").get_data(as_text=True)
        assert "is a file or too large for Recap to read — your existing classification has been kept" in html

    def test_older_unmarked_guess_gets_the_note(self, test_user, recap_app):
        """Files saved before this check existed: the summary is a guess, but nothing in it says so."""
        article_id, _sent = self.classify(
            recap_app,
            test_user,
            UnreadablePageError("not_a_page"),
            title="Old guess",
            summary="Old guess",
            content_source="url_only",
            fetch_status="empty",
            classified=datetime.now(timezone.utc),
        )
        with recap_app.app_context():
            article = db.session.get(Article, article_id)
            assert (article.url_only_reason, article.fetch_status) == ("unreadable", "not_a_page")
