import json
import time
from datetime import datetime, timezone

import sqlalchemy as sa
from flask_mail import Mail, Message
from rq import get_current_job

from recap import create_app, db
from recap.aiapi_helper import AiApiHelper, AiServiceRefusedError
from recap.article_text import build_article_text
from recap.auth.email import send_password_reset_email
from recap.config import Config
from recap.jobs import enqueue_for_user, suggestions_key
from recap.models import (
    URL_ONLY_BLOCKED_PREFIX,
    URL_ONLY_DOWN_PREFIX,
    URL_ONLY_FILE_PREFIX,
    Article,
    User,
    url_only_reason,
)

app = create_app()
app.app_context().push()
app.config["SERVER_NAME"] = Config.TASK_SERVER_NAME

SPARSE_THRESHOLD = 8
CATEGORY_CAP = 10
DEFAULT_CATEGORIES = [
    "Technology",
    "Software Engineering",
    "Artificial Intelligence",
    "Business Strategy",
    "Leadership & Management",
    "Science",
    "Design",
    "Health & Wellness",
    "Finance & Economics",
    "Culture & Society",
    "History & Politics",
    "Philosophy",
]


def _build_category_list(user_id):
    # Order by article count so the cap keeps the most-used categories.
    rows = db.session.execute(
        sa.select(Article.category, sa.func.count(Article.id).label("cnt"))
        .where(Article.user_id == user_id)
        .where(Article.category.isnot(None))
        .group_by(Article.category)
        .order_by(sa.func.count(Article.id).desc())
    ).all()
    user_categories = [cat for cat, _cnt in rows if cat]
    if len(user_categories) < SPARSE_THRESHOLD:
        merged = list(user_categories)
        for cat in DEFAULT_CATEGORIES:
            if cat not in merged:
                merged.append(cat)
        return merged[:CATEGORY_CAP]
    return user_categories[:CATEGORY_CAP]


# sample task
def example(seconds=20):
    app.logger.info("Running example Task for seconds %s ", seconds)
    job = get_current_job()
    print("Starting task")
    for i in range(seconds):
        job.meta["progress"] = 100.0 * i / seconds
        job.save_meta()
        print(i)
        time.sleep(1)
    job.meta["progress"] = 100
    job.save_meta()
    print("Task completed")


def send_password_reset_email_task(user_id):
    app.app_context().push()
    user = User.query.get(user_id)
    send_password_reset_email(user)


def classify_url(url, user_id, article_id=None):
    app.logger.debug("inside classify_url")
    classify_result = None
    try:
        # Look up by id when given: with duplicate saves of the same URL, a URL lookup returns the
        # newest row, so reclassifying an older copy would update the wrong article. Jobs queued
        # before article_id existed still fall back to the URL lookup.
        app.logger.debug("finding article to classify for %s (article_id=%s)", url, article_id)
        if article_id is not None:
            article = db.session.get(Article, article_id)
            if article is None or article.user_id != user_id:
                app.logger.warning("classify_url: article %s not found for user %s", article_id, user_id)
                return None
        else:
            article = Article.get_article_by_url_path(url, user_id)
        print(article)
        # classify artitle using  AiAPIHelper
        categories = _build_category_list(user_id)
        # Stored text (from the extension or an earlier crawl) is classified directly — no crawl.
        stored_content = article.content_text if isinstance(article.content_text, str) else None
        classify_result = AiApiHelper.ClassifyUrl(url, user_id, categories=categories, content=stored_content)
        fetch_problem = _fetch_problem(classify_result)
        # Keep the crawled text out of the RQ job result (it can be up to 100k characters).
        fetched_content = classify_result.pop("fetched_content", None)
        # If we couldn't read the page and the article is already classified, keep the existing
        # data rather than overwriting with a URL-only guess — unless the existing data is itself a
        # URL-only placeholder, which a fresh guess can only improve.
        if fetch_problem and article.classified is not None and not _is_url_only_placeholder(article):
            if fetch_problem == "blocked":
                reason = f"The site at {url} is blocking our bot"
            elif fetch_problem == "down":
                reason = f"The site at {url} appears to be down"
            else:
                reason = f"The link {url} is a file or too large for Recap to read"
            msg = f"{reason} — your existing classification has been kept."
            app.logger.warning(
                "classify_url: %s for already-classified article %s",
                fetch_problem,
                article.id,
            )
            app.redis.setex(f"user_flash:{user_id}", 300, msg)
            return None
        # Content couldn't be fetched: keep the model's URL-based title and summary, but mark
        # the summary so users understand it is a guess from the URL alone.
        if fetch_problem:
            _apply_url_only_result(classify_result, url, fetch_problem)
        _record_content_source(article, stored_content, fetched_content, fetch_problem)
        # save results to article found
        app.logger.debug("saving results to article")
        app.logger.debug(classify_result["summary"])
        save_classification_result(classify_result, article)
        text = build_article_text(article)
        if text:
            embedding = AiApiHelper.EmbedText(text)
            if embedding:
                article.embedding = embedding
                app.logger.debug("embedding generated and stored for article %s", article.id)
            else:
                app.logger.warning("embedding returned None for article %s", article.id)
        app.logger.debug("saving article")
        db.session.add(article)
        db.session.commit()
        app.logger.debug("article saved")
    except AiServiceRefusedError:
        raise  # fail the job, so it doesn't look like a success in the worker logs
    except Exception as e:
        app.logger.debug("Error in Classification Service: %s", e)
    return classify_result


def _is_unknown(value):
    return not value or str(value).strip().lower() in ("unknown", "n/a", "none")


def _is_url_only_placeholder(article):
    """True when the article's current classification was made from the URL alone."""
    # Older files that gave no text have no marker on their summary, only this content_source.
    return url_only_reason(article.summary) is not None or article.content_source == "url_only"


def _fetch_problem(classify_result):
    """Why the page couldn't be read: "blocked", "down", "too_large" or "not_a_page". None if it could."""
    if classify_result.get("site_blocked"):
        return "blocked"
    if classify_result.get("site_down"):
        return "down"
    return classify_result.get("unreadable")


def _apply_url_only_result(classify_result, url, fetch_problem):
    """Mark a URL-only classification and make sure it has a readable title."""
    from recap.aiapi_helper import _site_name_from_url, title_from_url

    prefixes = {"blocked": URL_ONLY_BLOCKED_PREFIX, "down": URL_ONLY_DOWN_PREFIX}
    prefix = prefixes.get(fetch_problem, URL_ONLY_FILE_PREFIX)
    summary = classify_result.get("summary")
    if _is_unknown(summary):
        summary = "Recap couldn't read this page, so this entry is based on its URL."
    classify_result["summary"] = prefix + summary

    if _is_unknown(classify_result.get("blog_title")):
        slug_title = title_from_url(url)
        if slug_title:
            classify_result["blog_title"] = slug_title.capitalize()
        elif fetch_problem == "blocked":
            classify_result["blog_title"] = f"{_site_name_from_url(url)} Blocked – {url}"[:255]
        else:
            classify_result["blog_title"] = url[:255]


def _record_content_source(article, stored_content, fetched_content, fetch_problem):
    """Store crawled text and record where the classified text came from and how the fetch went."""
    if stored_content:
        return  # extension/earlier crawl text was used; nothing new was fetched
    if fetched_content:
        article.content_text = fetched_content
        article.content_source = "crawl"
        article.fetch_status = "ok"
    else:
        article.content_source = "url_only"
        article.fetch_status = fetch_problem or "empty"


def save_classification_result(classify_result, article):
    article.summary = classify_result["summary"]
    article.title = classify_result["blog_title"]
    article.author_name = classify_result["author"]
    article.category = classify_result["category"]
    if "key_topics" not in classify_result.keys():
        classify_result["key_topics"] = []
    if "sub_categories" not in classify_result.keys():
        classify_result["sub_categories"] = []
    article.key_topics = json.dumps(classify_result["key_topics"])
    article.sub_categories = json.dumps(classify_result["sub_categories"])
    # set classified to datetime now in utc timezone
    article.classified = datetime.now(timezone.utc)


def organize_taxonomy_task(user_id):
    from recap.taxonomy_helpers import build_rich_organize_context

    app.logger.info("organize_taxonomy_task starting for user_id=%s", user_id)

    user = db.session.get(User, user_id)
    context_string = build_rich_organize_context(user_id)
    if user and user.taxonomy_preferences:
        context_string += f"\n\nUser preferences: {user.taxonomy_preferences}"

    PROMPT = (
        "Can you recommend a consolidated category list? "
        "Merge similar or related categories, especially small ones with 1-3 articles. "
        "Keep category names concise and understandable to a human reader."
    )
    FORMAT = (
        "Respond with JSON in this exact structure:\n"
        "{\n"
        '  "description": "A concise summary of the changes made.",\n'
        '  "mappings": [\n'
        '    {"new_category": "New Name", "old_category": "Old Name"},\n'
        '    {"new_category": "New Name", "old_category": "Old Name"}\n'
        "  ]\n"
        "}"
    )

    json_response = AiApiHelper.PerformTask(context_string, PROMPT, FORMAT, user_id)
    app.logger.info(
        "organize_taxonomy_task AI response keys: %s", list(json_response.keys()) if json_response else "empty"
    )

    if not json_response or "mappings" not in json_response:
        raise RuntimeError("AI did not return a usable taxonomy response — mappings key missing")

    job = get_current_job()
    app.redis.setex(suggestions_key("organize", user_id, job.id), 3600, json.dumps(json_response))


def suggest_splits_task(user_id, threshold=12):
    from recap.taxonomy_helpers import build_split_context

    app.logger.info("suggest_splits_task starting for user_id=%s threshold=%s", user_id, threshold)

    job = get_current_job()

    rows = db.session.execute(
        sa.select(Article.category, sa.func.count(Article.id).label("cnt"))
        .where(Article.user_id == user_id)
        .where(Article.classified.isnot(None))
        .group_by(Article.category)
        .having(sa.func.count(Article.id) >= threshold)
        .order_by(sa.func.count(Article.id).desc())
    ).all()
    large_categories = [(cat, cnt) for cat, cnt in rows if cat]

    if not large_categories:
        app.redis.setex(suggestions_key("splits", user_id, job.id), 3600, json.dumps({}))
        return

    user = db.session.get(User, user_id)
    user_prefs = user.taxonomy_preferences if user and user.taxonomy_preferences else None

    SPLIT_PROMPT = (
        "Split these articles into 2-4 distinct, meaningful groups based on their themes. "
        "Name each group clearly (2-4 words). "
        "Assign every article to exactly one group."
    )
    SPLIT_FORMAT = (
        "Respond with JSON in this exact structure:\n"
        "{\n"
        '  "description": "Brief rationale for the groupings",\n'
        '  "assignments": [\n'
        '    {"article_id": 42, "new_category": "Group Name"},\n'
        '    {"article_id": 43, "new_category": "Group Name"}\n'
        "  ]\n"
        "}"
    )

    total = len(large_categories)
    suggestions = {}

    for done, (category_name, count) in enumerate(large_categories):
        article_rows = db.session.execute(
            sa.select(Article.id, Article.title, Article.sub_categories, Article.summary)
            .where(Article.user_id == user_id)
            .where(Article.category == category_name)
            .order_by(Article.id)
        ).all()

        context = build_split_context(category_name, article_rows)
        if user_prefs:
            context += f"\n\nUser preferences: {user_prefs}"
        result = AiApiHelper.PerformTask(context, SPLIT_PROMPT, SPLIT_FORMAT, user_id)

        if result and "assignments" in result:
            assignments = {
                str(a["article_id"]): a["new_category"]
                for a in result["assignments"]
                if "article_id" in a and "new_category" in a
            }
            sub_counts = {}
            for new_cat in assignments.values():
                sub_counts[new_cat] = sub_counts.get(new_cat, 0) + 1

            suggestions[category_name] = {
                "original_count": count,
                "description": result.get("description", ""),
                "assignments": assignments,
                "sub_counts": sorted(sub_counts.items(), key=lambda x: x[1], reverse=True),
            }

        job.meta["progress"] = f"{done + 1} of {total} categories processed"
        job.save_meta()

    app.redis.setex(suggestions_key("splits", user_id, job.id), 3600, json.dumps(suggestions))


def weekly_digest_task(user_id: int, send_email_flag: bool = False):
    from datetime import timedelta

    from langgraph.checkpoint.memory import MemorySaver

    from aiapi.agents.synthesis.graph import build_synthesis_graph
    from recap.models import DigestRun

    user = db.session.get(User, user_id)
    if not user or not user.email:
        return

    now = datetime.now(timezone.utc)
    week_start = (now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)

    job = get_current_job()
    run = DigestRun(
        user_id=user_id,
        week_start=week_start,
        week_end=now,
        status="running",
        job_id=job.id if job else None,
    )
    db.session.add(run)
    db.session.commit()

    initial_state = {
        "user_id": user_id,
        "user_email": user.email,
        "user_name": user.username,
        "week_start": week_start,
        "week_end": now,
        "articles": [],
        "clusters": [],
        "clustering_strategy": "category",
        "skip_reason": None,
        "retry_count": 0,
        "quality_verdict": "",
        "quality_notes": "",
        "digest_html": "",
        "digest_text": "",
        "sent": False,
        "sent_at": None,
        "send_email_flag": send_email_flag,
        "run_id": run.id,
    }

    try:
        checkpointer = MemorySaver()
        graph = build_synthesis_graph(checkpointer=checkpointer)
        thread = {"configurable": {"thread_id": f"digest:{user_id}:{week_start.date()}"}}
        final_state = graph.invoke(initial_state, config=thread)

        run.status = "completed" if final_state.get("digest_html") else "skipped"
        run.article_count = len(final_state.get("articles", []))
        run.clustering_strategy = final_state.get("clustering_strategy")
        run.skip_reason = final_state.get("skip_reason")
        run.retry_count = final_state.get("retry_count", 0)
        run.quality_verdict = final_state.get("quality_verdict")
        run.quality_notes = final_state.get("quality_notes")
        run.digest_html = final_state.get("digest_html")
        run.digest_text = final_state.get("digest_text")
        run.sent = final_state.get("sent", False)
        run.cluster_count = len(final_state.get("clusters", []))
        run.completed_at = datetime.now(timezone.utc)
        db.session.commit()
    except Exception:
        app.logger.exception("weekly_digest_task: exception for user_id=%s run_id=%s", user_id, run.id)
        run.status = "failed"
        run.completed_at = datetime.now(timezone.utc)
        db.session.commit()
        raise

    app.logger.info("weekly_digest_task: completed for user_id=%s run_id=%s", user_id, run.id)


def schedule_weekly_digests_task():
    """Coordinator: enqueue weekly_digest_task for all opted-in users.

    Triggered daily by the bash scheduler loop in initialize_render_run.sh
    (or manually via `flask digest run-now`).  Does NOT self-reschedule — the
    bash loop is the sole scheduling mechanism, which avoids dependence on
    RQ's --with-scheduler flag and its Redis lock-acquisition quirks.
    """
    from datetime import timedelta

    import sqlalchemy as sa

    from recap.models import DigestRun, User

    app.logger.info("schedule_weekly_digests_task: starting coordinator run")

    # Clean up DigestRun rows stuck in "running" state.  RQ kills timed-out
    # workers with SIGKILL, which bypasses except blocks, so the status never
    # gets flipped to "failed" automatically.  Any run still "running" after
    # 35 minutes is assumed dead and marked failed here.
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=35)
    stuck = db.session.scalars(
        sa.select(DigestRun).where(DigestRun.status == "running").where(DigestRun.created_at < cutoff)
    ).all()
    for run in stuck:
        run.status = "failed"
        run.completed_at = datetime.now(timezone.utc)
        app.logger.warning(
            "schedule_weekly_digests_task: marked stuck run_id=%s (user_id=%s) as failed",
            run.id,
            run.user_id,
        )
    if stuck:
        db.session.commit()

    users = db.session.scalars(
        sa.select(User).where(User.digest_enabled == True)  # noqa: E712
    ).all()

    app.logger.info("schedule_weekly_digests_task: enqueuing digest for %d users", len(users))
    for user in users:
        job = enqueue_for_user(
            user.id,
            "recap.tasks.weekly_digest_task",
            user.id,
            True,  # send_email_flag
            queue=app.task_queue,
            job_timeout=1800,  # 30 min — large accounts with many articles need more time
        )
        app.logger.info(
            "schedule_weekly_digests_task: enqueued user_id=%s job_id=%s",
            user.id,
            job.id,
        )
    app.logger.info("schedule_weekly_digests_task: completed coordinator run for %d users", len(users))


def ping_aiapi():
    import urllib.request

    url = Config.RECAP_AI_API_URL.rstrip("/") + "/hello"
    app.logger.debug("ping_aiapi: pinging %s", url)
    try:
        response = urllib.request.urlopen(url, timeout=30)
        app.logger.debug("ping_aiapi: success — HTTP %s from %s", response.status, url)
    except Exception as e:
        app.logger.debug("ping_aiapi: failed — %s — url=%s", e, url)
