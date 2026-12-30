"""Another site can't act as a logged-in user.

conftest.py turns forgery protection off for the other tests, so these turn it back on.
"""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import lxml.html
import pytest
import sqlalchemy as sa

import recap
from recap import configure_app, db
from recap.jobs import suggestions_key
from recap.models import Article, DigestRun, User

pytestmark = [pytest.mark.integration, pytest.mark.recap]
JOB_ID = "11111111-2222-4333-8444-555555555555"
TEMPLATES = Path(recap.__file__).parent / "templates"


@pytest.fixture
def enqueue(recap_app, mocker):
    mocker.patch("recap.routes.maybe_ping_aiapi")
    mocker.patch("recap.auth.maybe_ping_aiapi")
    mocker.patch("recap.profile.maybe_ping_aiapi")
    job = mocker.MagicMock(id=JOB_ID)
    job.get_status.return_value = "queued"
    return mocker.patch.object(recap_app.task_queue, "enqueue", return_value=job)


@pytest.fixture
def data(recap_app, enqueue, mocker):
    """Alice has an article, a digest and category suggestions; Bob has an article."""
    mocker.patch("recap.routes.clean_worker_registry")
    mocker.patch("recap.routes.Worker.all", return_value=[])
    keys = []
    with recap_app.app_context():
        now = datetime.now(timezone.utc)
        ids = {}
        for name in ("alice", "bob"):
            user = User(username=name, email=f"{name}@example.com", api_token=f"{name}-token")
            user.set_password("testpass123")
            db.session.add(user)
            db.session.flush()
            article = Article(
                url_path=f"https://example.com/{name}", user_id=user.id, title=name, category="Tech", classified=now
            )
            db.session.add(article)
            db.session.flush()
            ids[name], ids[f"{name}_article"] = user.id, article.id
        # enough new articles since the digest for the page to offer Regenerate
        db.session.add_all(
            Article(
                url_path=f"https://example.com/{n}", user_id=ids["alice"], title=str(n), category="Tech", classified=now
            )
            for n in range(5)
        )
        run = DigestRun(
            user_id=ids["alice"],
            status="completed",
            week_start=now - timedelta(days=9),
            week_end=now - timedelta(days=2),
            completed_at=now - timedelta(days=2),
            digest_html="<p>Digest</p>",
            digest_text="Digest",
            article_count=1,
            sent=False,
        )
        db.session.add(run)
        db.session.commit()
        ids["digest"] = run.id
    split = {
        "original_count": 1,
        "description": "",
        "assignments": {"1": "Web"},
        "sub_counts": [["Web", 1]],
    }
    merge = {"description": "", "mappings": [{"old_category": "Tech", "new_category": "Technology"}]}
    for kind, value in (("organize", merge), ("splits", {"Tech": split})):
        keys.append(suggestions_key(kind, ids["alice"], JOB_ID))
        recap_app.redis.setex(keys[-1], 60, json.dumps(value))
    yield ids
    recap_app.redis.delete(*keys)


@pytest.fixture
def browser(recap_app, data, monkeypatch):
    """Alice's logged-in browser, with forgery protection on."""
    client = recap_app.test_client()
    client.post("/auth/login", data={"username": "alice", "password": "testpass123"})
    monkeypatch.setitem(recap_app.config, "WTF_CSRF_ENABLED", True)
    return client


def everything(app):
    """All rows, to show that nothing changed."""
    with app.app_context():
        return [db.session.execute(sa.select(m.__table__)).all() for m in (User, Article, DigestRun)]


def post_forms(html):
    return [form for form in lxml.html.fromstring(html).forms if form.method == "POST"]


def submit(client, form, page):
    return client.post(form.action or page, data=dict(form.form_values()))


def post_addresses(app):
    """Every address outside the API that accepts a POST."""
    return [
        re.sub(r"<[^>]+>", "1", rule.rule)
        for rule in app.url_map.iter_rules()
        if "POST" in rule.methods and not rule.rule.startswith("/api/v1/")
    ]


def test_every_post_address_refuses_a_missing_or_wrong_token(browser, recap_app, enqueue):
    addresses = post_addresses(recap_app)
    assert len(addresses) > 15 and "/articles/1/delete" in addresses
    before = everything(recap_app)
    for address in addresses:
        for body in ({}, {"csrf_token": "wrong"}):
            response = browser.post(address, data=body)
            assert response.status_code == 400, address
            assert "This page is out of date" in response.text
    assert everything(recap_app) == before
    enqueue.assert_not_called()


def test_a_token_from_another_session_is_refused(browser, recap_app, data):
    """An attacker can load the login page too, but the token there is only good for their own session."""
    [form] = post_forms(recap_app.test_client().get("/auth/login").text)
    path = f"/articles/{data['alice_article']}/delete"
    assert browser.post(path, data={"csrf_token": form.fields["csrf_token"]}).status_code == 400


@pytest.mark.parametrize(
    "page, actions",
    [
        ("/", {"", "/articles/{alice_article}/toggle-read"}),
        ("/add_article", {""}),
        ("/search?q=x", {"/articles/{alice_article}/toggle-read"}),
        ("/{alice_article}/show", {"/articles/{alice_article}/toggle-read", "/articles/{alice_article}/delete"}),
        ("/health", {"/health/workers/clean"}),
        ("/user/alice", {"/organize_taxonomy", "/user/alice/suggest_splits"}),
        ("/edit_profile", {""}),
        ("/settings/api-token", {"/settings/api-token"}),
        ("/settings/reclassify", {"/settings/reclassify"}),
        (f"/organize_taxonomy/processing/{JOB_ID}", {"/organize_taxonomy"}),
        (f"/suggest_splits/processing/{JOB_ID}", {"/user/alice/suggest_splits"}),
        (f"/organize_taxonomy/result/{JOB_ID}", {"/apply_taxonomy"}),
        (f"/suggest_splits/result/{JOB_ID}", {"/apply_splits"}),
    ],
)
def test_every_form_works(page, actions, browser, data, mocker):
    mocker.patch(
        "recap.routes.semantic_search",
        side_effect=lambda user, *a, **k: list(db.session.scalars(sa.select(Article).where(Article.title == "alice"))),
    )
    page = page.format(**data)
    forms = post_forms(browser.get(page).text)
    assert {action.format(**data) for action in actions} <= {form.action or "" for form in forms}
    for form in forms:
        assert submit(browser, form, page).status_code in (200, 302), form.action


@pytest.mark.parametrize("page", ["/", "/auth/login", "/auth/register", "/auth/reset_password_request"])
def test_logged_out_forms_work(page, recap_client, enqueue, recap_app, monkeypatch):
    monkeypatch.setitem(recap_app.config, "WTF_CSRF_ENABLED", True)
    forms = post_forms(recap_client.get(page).text)
    assert forms
    for form in forms:
        assert submit(recap_client, form, page).status_code == 200


@pytest.mark.parametrize(
    "page, address",
    [
        ("/", "/digest/generate"),
        ("/digest", "/digest/{digest}/regenerate"),
        ("/settings/digest-runs", "/user/alice/weekly-digest"),
        ("/settings/digest-runs", "/user/alice/weekly-digest-send"),
    ],
)
def test_scripts_send_a_token_that_works(page, address, browser, data):
    [token] = re.findall(r"'X-CSRFToken': '([^']+)'", browser.get(page).text)
    headers = {"X-CSRFToken": token, "X-Requested-With": "XMLHttpRequest"}
    response = browser.post(address.format(**data), headers=headers)
    assert response.status_code == 200
    assert response.get_json()["job_id"] == JOB_ID


@pytest.mark.parametrize("path", sorted(TEMPLATES.rglob("*.html")), ids=lambda p: str(p.relative_to(TEMPLATES)))
def test_no_template_posts_without_a_token(path):
    """Catches a new form or script that the page tests above don't know about."""
    source = path.read_text()
    for form in re.findall(r"<form\b.*?</form>", source, re.S | re.I):
        if re.search(r"""method=["']?post""", form, re.I):
            assert "csrf_token()" in form or "hidden_tag()" in form, form[:200]
    for call in re.finditer(r"method:\s*['\"]POST['\"]", source):
        assert "X-CSRFToken" in source[call.start() : call.start() + 200]


def test_token_still_works_in_a_tab_left_open(recap_app, data, mocker, monkeypatch):
    monkeypatch.setitem(recap_app.config, "WTF_CSRF_ENABLED", True)
    client = recap_app.test_client()
    a_week_ago = int((datetime.now() - timedelta(days=7)).timestamp())
    clock = mocker.patch("itsdangerous.TimestampSigner.get_timestamp", return_value=a_week_ago)
    [login] = post_forms(client.get("/auth/login").text)
    login.fields["username"], login.fields["password"] = "alice", "testpass123"
    submit(client, login, "/auth/login")
    form = post_forms(client.get(f"/{data['alice_article']}/show").text)[0]
    mocker.stop(clock)
    assert submit(client, form, None).status_code == 302


def test_api_needs_no_token(browser, data):
    """The Chrome extension and the iPhone app only send a bearer token."""
    headers = {"Authorization": "Bearer alice-token"}
    article = f"/api/v1/articles/{data['alice_article']}"
    assert browser.post("/api/v1/articles", json={"url": "https://example.com/n"}, headers=headers).status_code < 300
    assert browser.post(f"{article}/read", headers=headers).status_code == 200
    assert browser.post("/api/v1/digest/generate", headers=headers).status_code < 300
    assert browser.delete(article, headers=headers).status_code < 300


class TestDelete:
    def test_delete_button_then_back(self, browser, data, recap_app):
        page = f"/{data['alice_article']}/show"
        [form] = [f for f in post_forms(browser.get(page).text) if f.action.endswith("/delete")]
        assert "confirm(" in form.get("onsubmit")
        response = submit(browser, form, page)
        assert response.headers["Location"] == "/index"
        assert "Article deleted." in browser.get("/").text
        with recap_app.app_context():
            assert db.session.get(Article, data["alice_article"]) is None
        assert browser.get(page).status_code == 404  # the Back button
        assert submit(browser, form, page).status_code == 404  # a second click

    @pytest.mark.parametrize("action", ["articles/{}/delete", "articles/{}/toggle-read", "{}/reclassify"])
    def test_someone_elses_article_is_not_found(self, action, browser, data, recap_app, enqueue):
        token = post_forms(browser.get("/add_article").text)[0].fields["csrf_token"]
        before = everything(recap_app)
        response = browser.post("/" + action.format(data["bob_article"]), data={"csrf_token": token})
        assert response.status_code == 404
        assert everything(recap_app) == before
        enqueue.assert_not_called()


@pytest.mark.parametrize(
    "address, status",
    [
        ("/{alice_article}/delete", 404),
        ("/articles/{alice_article}/delete", 405),
        ("/{alice_article}/reclassify", 405),
        ("/organize_taxonomy", 405),
        ("/user/alice/suggest_splits", 405),
        ("/job", 404),
    ],
)
def test_opening_a_link_changes_nothing(address, status, browser, data, recap_app, enqueue):
    before = everything(recap_app)
    response = browser.get(address.format(**data))
    assert response.status_code == status
    if status == 405:
        assert "can&#39;t be opened from a link" in response.text or "can't be opened from a link" in response.text
        assert "POST" in response.headers["Allow"]
    assert everything(recap_app) == before
    enqueue.assert_not_called()


def test_logging_in_after_a_button_press_or_a_link(browser, data):
    """Logged out in another tab: the token is still good, but a button's address can't be opened after login."""
    page = f"/{data['alice_article']}/show"
    delete = post_forms(browser.get(page).text)[-1]
    browser.get("/auth/logout")

    def log_in(address):
        [login] = post_forms(browser.get(address).text)
        login.fields["username"], login.fields["password"] = "alice", "testpass123"
        return submit(browser, login, address).headers["Location"]

    assert log_in(submit(browser, delete, page).headers["Location"]) == "/index"
    browser.get("/auth/logout")
    assert log_in(browser.get(page).headers["Location"]) == page


def test_health_workers_link_no_longer_cleans(browser):
    assert browser.get("/health/workers?clean=true").status_code == 200
    recap.routes.clean_worker_registry.assert_not_called()


class TestCookies:
    @pytest.mark.parametrize("secure", [True, False])
    def test_login_cookies(self, secure, recap_app, data, monkeypatch):
        monkeypatch.setattr("recap.Config.RECAP_SECURE_COOKIES", secure)
        for name in ("SESSION_COOKIE", "REMEMBER_COOKIE"):
            for setting in ("SAMESITE", "SECURE"):
                monkeypatch.setitem(recap_app.config, f"{name}_{setting}", None)  # restored afterwards
        settings = type("App", (), {"config": {}})
        configure_app(settings, "test")
        recap_app.config.update({k: v for k, v in settings.config.items() if "_COOKIE_" in k})

        login = {"username": "alice", "password": "testpass123", "remember_me": "y"}
        cookies = recap_app.test_client().post("/auth/login", data=login).headers.getlist("Set-Cookie")
        assert {cookie.split("=")[0] for cookie in cookies} == {"session", "remember_token"}
        for cookie in cookies:
            assert "SameSite=Lax" in cookie
            assert "HttpOnly" in cookie
            assert ("Secure" in cookie) == secure

    @pytest.mark.parametrize(
        "env, secure",
        [({}, False), ({"RENDER": "true"}, True), ({"RENDER": "true", "RECAP_SECURE_COOKIES": "false"}, False)],
    )
    def test_secure_by_default_on_render(self, env, secure):
        base = {k: v for k, v in os.environ.items() if k not in ("RENDER", "RECAP_SECURE_COOKIES")}
        code = "from recap.config import Config; print(Config.RECAP_SECURE_COOKIES)"
        out = subprocess.run([sys.executable, "-c", code], env=base | env, capture_output=True, text=True, check=True)
        assert out.stdout.strip() == str(secure)
