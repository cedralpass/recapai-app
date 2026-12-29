"""One user must never see another user's job, even when they know its ID.

Jobs here are real RQ jobs on a throwaway queue (no worker runs them), so the owner has to survive
the round trip through Redis.
"""

import json
import uuid

import pytest
from rq import Queue
from rq.job import JobStatus

from recap import db
from recap.jobs import enqueue_for_user, get_user_job, suggestions_key
from recap.models import Article, User

DIGEST = "recap.tasks.weekly_digest_task"
CLASSIFY = "recap.tasks.classify_url"
PRIVATE_URL = "https://example.com/private-topic"


@pytest.fixture
def queue(recap_app, monkeypatch):
    queue = Queue(f"test-{uuid.uuid4()}", connection=recap_app.redis)
    monkeypatch.setattr(recap_app, "task_queue", queue)
    yield queue
    queue.delete(delete_jobs=True)


@pytest.fixture
def users(recap_app):
    """{"alice": id, "bob": id}"""
    with recap_app.app_context():
        ids = {}
        for name in ("alice", "bob"):
            user = User(username=name, email=f"{name}@example.com", api_token=f"{name}-token")
            user.set_password("testpass123")
            db.session.add(user)
            db.session.commit()
            ids[name] = user.id
        return ids


@pytest.fixture
def clients(recap_app, users):
    """A logged-in browser for each user."""
    result = {}
    for name in users:
        result[name] = recap_app.test_client()
        result[name].post("/auth/login", data={"username": name, "password": "testpass123"})
    return result


@pytest.fixture
def queue_job(recap_app, queue):
    def run(user_id, task, *args, **options):
        with recap_app.app_context():
            return enqueue_for_user(user_id, task, *args, **options)

    return run


@pytest.mark.integration
@pytest.mark.recap
class TestJobStatusPages:
    def test_job_show(self, clients, users, queue_job):
        job = queue_job(users["alice"], CLASSIFY, PRIVATE_URL, users["alice"])

        mine = clients["alice"].get(f"/job/{job.id}/show")
        assert mine.status_code == 200
        assert mine.get_json() == {"status": "queued", "progress": None}

        theirs = clients["bob"].get(f"/job/{job.id}/show")
        assert theirs.status_code == 404
        assert theirs.get_json() == {"status": "not_found"}

    def test_job_show_reports_progress(self, clients, users, queue_job):
        job = queue_job(users["alice"], "recap.tasks.suggest_splits_task", users["alice"])
        job.meta["progress"] = "1 of 2 categories processed"  # as the task itself does
        job.save_meta()
        job.set_status(JobStatus.STARTED)
        response = clients["alice"].get(f"/job/{job.id}/show")
        assert response.get_json() == {"status": "started", "progress": "1 of 2 categories processed"}

    def test_digest_job(self, clients, users, queue_job):
        job = queue_job(users["alice"], DIGEST, users["alice"], False)
        assert clients["alice"].get(f"/digest/job/{job.id}").get_json() == {"status": "queued", "view_url": "/digest"}
        theirs = clients["bob"].get(f"/digest/job/{job.id}")
        assert theirs.status_code == 404
        assert theirs.get_json() == {"status": "not_found"}

    def test_api_digest_job(self, recap_client, users, queue_job):
        job = queue_job(users["alice"], DIGEST, users["alice"], False)

        def get(name):
            return recap_client.get(f"/api/v1/digest/job/{job.id}", headers={"Authorization": f"Bearer {name}-token"})

        assert get("alice").get_json() == {"status": "queued"}
        assert get("bob").status_code == 404

    @pytest.mark.parametrize("path", ["/job/{}/show", "/digest/job/{}"])
    def test_unknown_job_is_404(self, path, clients, queue):
        response = clients["alice"].get(path.format(uuid.uuid4()))
        assert response.status_code == 404
        assert response.get_json() == {"status": "not_found"}

    def test_job_without_an_owner_is_nobodys(self, clients, users, queue):
        """System jobs, and jobs queued before owners were recorded."""
        job = queue.enqueue(CLASSIFY, PRIVATE_URL, users["alice"])
        assert clients["alice"].get(f"/job/{job.id}/show").status_code == 404

    def test_digest_page_only_answers_for_digest_jobs(self, clients, users, queue_job):
        job = queue_job(users["alice"], CLASSIFY, PRIVATE_URL, users["alice"])
        assert clients["alice"].get(f"/digest/job/{job.id}").status_code == 404


@pytest.mark.integration
@pytest.mark.recap
class TestSuggestionPages:
    """The two result pages read suggestions that only their owner can load."""

    @pytest.fixture
    def store(self, recap_app, users):
        keys = []

        def run(kind, job_id, data):
            keys.append(suggestions_key(kind, users["alice"], job_id))
            recap_app.redis.setex(keys[-1], 60, json.dumps(data))

        yield run
        recap_app.redis.delete(*keys)

    def _check(self, clients, path, session_key, private_text):
        theirs = clients["bob"].get(path, follow_redirects=True)
        assert private_text not in theirs.data
        assert b"Result expired or not found" in theirs.data
        with clients["bob"].session_transaction() as session:
            assert session_key not in session

        mine = clients["alice"].get(path)
        assert mine.status_code == 200
        assert private_text in mine.data

    def test_organize_result(self, clients, users, recap_app, store):
        with recap_app.app_context():
            db.session.add(Article(url_path=PRIVATE_URL, user_id=users["alice"], category="Alice Secret"))
            db.session.commit()
        job_id = str(uuid.uuid4())
        mappings = [{"old_category": "Alice Secret", "new_category": "Alice Merged"}]
        store("organize", job_id, {"description": "Merged them.", "mappings": mappings})
        self._check(clients, f"/organize_taxonomy/result/{job_id}", "category_mapping", b"Alice Merged")

    def test_splits_result(self, clients, store):
        job_id = str(uuid.uuid4())
        split = {
            "original_count": 1,
            "description": "Two themes.",
            "assignments": {"1": "Alice Group"},
            "sub_counts": [["Alice Group", 1]],
        }
        store("splits", job_id, {"Alice Secret": split})
        self._check(clients, f"/suggest_splits/result/{job_id}", "split_assignments", b"Alice Group")

    @pytest.mark.parametrize(
        "kind, ai_result, run",
        [
            ("organize", {"mappings": [], "description": "ok"}, lambda tasks, uid: tasks.organize_taxonomy_task(uid)),
            ("splits", None, lambda tasks, uid: tasks.suggest_splits_task(uid)),
        ],
        ids=["organize", "splits"],
    )
    def test_task_stores_under_owner_and_job(self, kind, ai_result, run, mocker):
        """The worker writes the same key that the page reads."""
        from recap import tasks

        mocker.patch.object(tasks, "db")
        mocker.patch("recap.taxonomy_helpers.build_rich_organize_context", return_value="context")
        mocker.patch.object(tasks.AiApiHelper, "PerformTask", return_value=ai_result)
        mocker.patch.object(tasks, "get_current_job").return_value.id = "job-1"
        redis = mocker.patch.object(tasks.app, "redis")
        run(tasks, 42)
        assert redis.setex.call_args[0][0] == suggestions_key(kind, 42, "job-1") == f"taxonomy:{kind}:42:job-1"


@pytest.mark.integration
@pytest.mark.recap
class TestHealthPages:
    @pytest.mark.parametrize("state", ["busy", "idle"])
    def test_state_is_shown_without_the_job_id(self, state, clients, users, queue_job, mocker):
        job = queue_job(users["alice"], CLASSIFY, PRIVATE_URL, users["alice"])
        worker = mocker.MagicMock()
        worker.name = "worker-0"
        worker.get_state.return_value = state
        worker.get_current_job_id.return_value = job.id
        worker.queue_names.return_value = ["q"]
        mocker.patch("recap.routes.Worker.all", return_value=[worker])

        for path in ("/health", "/health/workers"):
            response = clients["bob"].get(path)
            assert response.status_code == 200
            assert state in response.text
            assert job.id[:8] not in response.text


@pytest.mark.integration
@pytest.mark.recap
class TestEveryUserJobHasAnOwner:
    @pytest.mark.parametrize(
        "method, path, data",
        [
            ("post", "/index", {"url_path": "https://example.com/new"}),
            ("post", "/add_article", {"url_path": "https://example.com/new"}),
            ("get", "/{article}/reclassify", None),
            ("post", "/settings/reclassify", {"article_ids": "{article}"}),
            ("get", "/job", None),
            ("post", "/digest/generate", None),
            ("get", "/organize_taxonomy", None),
            ("get", "/user/alice/suggest_splits", None),
            ("post", "/user/alice/weekly-digest", None),
            ("post", "/user/alice/weekly-digest-send", None),
        ],
    )
    def test_web(self, method, path, data, clients, users, recap_app, queue, mocker):
        mocker.patch("recap.routes.maybe_ping_aiapi")  # queues a system job, which has no owner
        with recap_app.app_context():
            article = Article(url_path=PRIVATE_URL, user_id=users["alice"])
            db.session.add(article)
            db.session.commit()
            article_id = str(article.id)
        data = {k: v.replace("{article}", article_id) for k, v in (data or {}).items()}

        getattr(clients["alice"], method)(path.replace("{article}", article_id), data=data)

        [job] = queue.jobs
        with recap_app.app_context():
            assert get_user_job(users["alice"], job.id).id == job.id
            assert get_user_job(users["bob"], job.id) is None

    @pytest.mark.parametrize("path, body", [("articles", {"url": "https://example.com/new"}), ("digest/generate", {})])
    def test_api(self, path, body, recap_client, users, queue):
        recap_client.post(f"/api/v1/{path}", json=body, headers={"Authorization": "Bearer alice-token"})
        [job] = queue.jobs
        assert job.meta == {"user_id": users["alice"]}
