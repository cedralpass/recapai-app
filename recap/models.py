import json
import secrets
import uuid
from datetime import datetime, timezone
from time import time
from typing import Optional

import jwt
import sqlalchemy as sa
import sqlalchemy.orm as so
from flask import current_app
from flask_login import UserMixin  # flask_login has a user mixin that implements the 4 required methods
from pgvector.sqlalchemy import Vector
from sqlalchemy import Uuid
from werkzeug.security import check_password_hash, generate_password_hash

from recap import Config, db, login_manager

# Summary prefixes marking a classification made from the URL alone (site blocked or down, or a link we can't read).
# Phase 1 of tech_design/extension-content-capture.md replaces these with a fetch_status column.
URL_ONLY_BLOCKED_PREFIX = "[URL only – site blocked] "
URL_ONLY_DOWN_PREFIX = "[URL only – site unreachable] "
URL_ONLY_FILE_PREFIX = "[URL only – not a readable page] "
_URL_ONLY_PREFIXES = {
    URL_ONLY_BLOCKED_PREFIX: "blocked",
    URL_ONLY_DOWN_PREFIX: "down",
    URL_ONLY_FILE_PREFIX: "unreadable",
}
# Placeholder summaries written by earlier versions of classify_url.
_LEGACY_URL_ONLY_SUMMARIES = {
    "Bot Blocked – Classifying by URL Only": "blocked",
    "Site Down – Classifying by URL Only": "down",
}


def url_only_reason(summary):
    """Return 'blocked', 'down' or 'unreadable' when a summary marks a URL-only classification, else None."""
    if not isinstance(summary, str):
        return None
    if summary in _LEGACY_URL_ONLY_SUMMARIES:
        return _LEGACY_URL_ONLY_SUMMARIES[summary]
    return next((reason for prefix, reason in _URL_ONLY_PREFIXES.items() if summary.startswith(prefix)), None)


class User(UserMixin, db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    username: so.Mapped[str] = so.mapped_column(sa.String(64), index=True, unique=True)
    email: so.Mapped[str] = so.mapped_column(sa.String(120), index=True, unique=True)
    password_hash: so.Mapped[Optional[str]] = so.mapped_column(sa.String(256))
    phone: so.Mapped[str] = so.mapped_column(sa.String(15), nullable=True)
    api_token: so.Mapped[Optional[str]] = so.mapped_column(sa.String(64), nullable=True, unique=True, index=True)
    taxonomy_preferences: so.Mapped[Optional[str]] = so.mapped_column(sa.Text(), nullable=True)
    digest_enabled: so.Mapped[bool] = so.mapped_column(sa.Boolean, default=True, server_default="true", nullable=False)
    # Last request from the Chrome extension (X-Recap-Client header); tailors the blocked-site prompt.
    extension_last_seen: so.Mapped[Optional[datetime]] = so.mapped_column(sa.DateTime(), nullable=True)

    articles: so.WriteOnlyMapped["Article"] = so.relationship(back_populates="user")
    digest_runs: so.WriteOnlyMapped["DigestRun"] = so.relationship(back_populates="user")

    def __repr__(self):
        return "<User {}>".format(self.username)

    # set password_hash
    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    # check password
    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @login_manager.user_loader
    def load_user(id):
        return db.session.get(User, int(id))

    # get articles for user
    def get_articles(self, page=1, per_page=2, category=None, include_read=True, unread_first=True):
        """Paginate the user's articles. The web list puts unread first; the API passes
        unread_first=False for a plain newest-first list."""
        stmt = sa.select(Article).where(Article.user_id == self.id)
        if unread_first:
            stmt = stmt.order_by(Article.is_read.asc(), Article.id.desc())
        else:
            stmt = stmt.order_by(Article.created.desc(), Article.id.desc())
        if category:
            stmt = stmt.where(Article.category == category)
        if not include_read:
            stmt = stmt.where(Article.is_read == False)  # noqa: E712
        articles = db.paginate(stmt, page=page, per_page=per_page, error_out=False)
        return articles

    def get_reset_password_token(self, expires_in=600):
        return jwt.encode(
            {"reset_password": self.id, "exp": time() + expires_in}, Config.RECAP_SECRET_KEY, algorithm="HS256"
        )

    def search_articles(self, query_embedding, limit=20, category=None):
        stmt = (
            sa.select(Article)
            .where(Article.user_id == self.id)
            .where(Article.embedding.isnot(None))
            .order_by(Article.embedding.cosine_distance(query_embedding))
            .limit(limit)
        )
        if category:
            stmt = stmt.where(Article.category == category)
        return db.session.execute(stmt).scalars().all()

    def get_categories(self):
        groupings = (
            db.session.query(Article.category, sa.func.count(Article.id).label("count"))
            .filter(Article.user_id == self.id)
            .group_by(Article.category)
            .order_by(sa.desc("count"))
            .all()
        )

        current_app.logger.debug(groupings)
        return groupings

    def get_or_create_api_token(self):
        """Return the user's API token, generating and persisting one if it doesn't exist."""
        if not self.api_token:
            self.api_token = secrets.token_urlsafe(32)
            db.session.commit()
        return self.api_token

    @staticmethod
    def verify_reset_password_token(token):
        try:
            id = jwt.decode(token, Config.RECAP_SECRET_KEY, algorithms=["HS256"])["reset_password"]
        except Exception:
            return
        return db.session.get(User, id)


class Article(db.Model):
    # Declared so Alembic autogenerate knows about the pgvector HNSW index (created in raw SQL by
    # migration a1b2c3d4e5f6) and doesn't drop it again, as 72b0938ea777 did. On SQLite (tests)
    # the postgresql_* options are ignored and a plain index is created.
    __table_args__ = (
        sa.Index(
            "article_embedding_hnsw_idx",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id), index=True)
    created: so.Mapped[datetime] = so.mapped_column(index=True, default=lambda: datetime.now(timezone.utc))
    url_path: so.Mapped[str] = so.mapped_column(sa.String(255))
    title: so.Mapped[str] = so.mapped_column(sa.String(255), nullable=True)
    summary: so.Mapped[str] = so.mapped_column(sa.Text(), nullable=True)
    author_name: so.Mapped[str] = so.mapped_column(sa.String(255), nullable=True)
    category: so.Mapped[str] = so.mapped_column(sa.String(140), nullable=True)
    key_topics: so.Mapped[str] = so.mapped_column(sa.TEXT(), nullable=True)
    sub_categories: so.Mapped[str] = so.mapped_column(sa.TEXT(), nullable=True)
    user: so.Mapped[User] = so.relationship(back_populates="articles")
    classified: so.Mapped[datetime] = so.mapped_column(sa.DateTime(), nullable=True)
    is_viewed: so.Mapped[bool] = so.mapped_column(sa.Boolean, default=False, server_default="0")
    is_read: so.Mapped[bool] = so.mapped_column(sa.Boolean, default=False, server_default="0")
    embedding: so.Mapped[Optional[list]] = so.mapped_column(Vector(1536), nullable=True)
    # Extracted article text. Private: never include it in shared views or API responses.
    content_text: so.Mapped[Optional[str]] = so.mapped_column(sa.Text(), nullable=True)
    content_source: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(20), nullable=True
    )  # crawl/extension/url_only
    # ok/blocked/down/empty/too_large/not_a_page
    fetch_status: so.Mapped[Optional[str]] = so.mapped_column(sa.String(20), nullable=True)

    def __repr__(self):
        return "<Article {}>".format(self.url_path)

    @staticmethod
    def upsert_for_user(url, user):
        """Find this user's article for `url` (ignoring tracking params) or create it.

        Returns (article, created). New articles store the normalized URL. The caller commits.
        """
        from recap.aiapi_helper import normalize_url

        normalized = normalize_url(url)
        existing = (
            db.session.execute(
                sa.select(Article)
                .where(Article.user_id == user.id, Article.url_path.in_({normalized, url}))
                .order_by(Article.id.desc())
            )
            .scalars()
            .first()
        )
        if existing is not None:
            return existing, False
        article = Article(url_path=normalized, user=user)
        db.session.add(article)
        return article, True

    @staticmethod
    def get_article_by_url_path(url_path, user_id):
        # select all articles of the current_user
        stmt = (
            sa.select(Article)
            .where(Article.user_id == user_id)
            .where(Article.url_path == url_path)
            .order_by(Article.id.desc())
        )
        article = db.session.execute(stmt).scalar()
        return article

    @staticmethod
    def url_only_clause():
        """SQL filter matching articles classified from their URL alone (see url_only_reason)."""
        return sa.or_(
            Article.summary.in_(list(_LEGACY_URL_ONLY_SUMMARIES)),
            *(Article.summary.startswith(prefix) for prefix in _URL_ONLY_PREFIXES),
        )

    @property
    def url_only_reason(self):
        """'blocked' / 'down' / 'unreadable' when this article was classified from its URL alone, else None."""
        return url_only_reason(self.summary)

    @property
    def url_guess_summary(self):
        """The model's URL-based guess with the marker prefix removed (None for legacy placeholders)."""
        for prefix in _URL_ONLY_PREFIXES:
            if self.summary and self.summary.startswith(prefix):
                return self.summary[len(prefix) :]
        return None

    @property
    def site_name(self):
        """Human-readable site name for the article's URL, e.g. 'Medium'."""
        from recap.aiapi_helper import _site_name_from_url

        return _site_name_from_url(self.url_path)

    def get_sub_categories_json(self):
        sub_categories_json = None
        if self.sub_categories is not None:
            sub_categories_json = json.loads(self.sub_categories)
        return sub_categories_json

    def get_key_topics_json(self):
        key_topics_json = None
        if self.key_topics is not None:
            key_topics_json = json.loads(self.key_topics)
        return key_topics_json


class DigestRun(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id), index=True)
    job_id: so.Mapped[Optional[str]] = so.mapped_column(sa.String(64), nullable=True)
    created_at: so.Mapped[datetime] = so.mapped_column(index=True, default=lambda: datetime.now(timezone.utc))
    completed_at: so.Mapped[Optional[datetime]] = so.mapped_column(sa.DateTime(timezone=True), nullable=True)
    week_start: so.Mapped[datetime] = so.mapped_column(sa.DateTime(timezone=True))
    week_end: so.Mapped[datetime] = so.mapped_column(sa.DateTime(timezone=True))
    status: so.Mapped[str] = so.mapped_column(sa.String(16), default="running")
    article_count: so.Mapped[Optional[int]] = so.mapped_column(sa.Integer(), nullable=True)
    clustering_strategy: so.Mapped[Optional[str]] = so.mapped_column(sa.String(16), nullable=True)
    skip_reason: so.Mapped[Optional[str]] = so.mapped_column(sa.Text(), nullable=True)
    retry_count: so.Mapped[int] = so.mapped_column(sa.Integer(), default=0)
    quality_verdict: so.Mapped[Optional[str]] = so.mapped_column(sa.String(16), nullable=True)
    quality_notes: so.Mapped[Optional[str]] = so.mapped_column(sa.Text(), nullable=True)
    digest_html: so.Mapped[Optional[str]] = so.mapped_column(sa.Text(), nullable=True)
    digest_text: so.Mapped[Optional[str]] = so.mapped_column(sa.Text(), nullable=True)
    sent: so.Mapped[bool] = so.mapped_column(sa.Boolean(), default=False)
    opened_at: so.Mapped[Optional[datetime]] = so.mapped_column(sa.DateTime(timezone=True), nullable=True)
    cluster_count: so.Mapped[Optional[int]] = so.mapped_column(sa.Integer(), nullable=True)

    user: so.Mapped[User] = so.relationship(back_populates="digest_runs")

    def __repr__(self):
        return f"<DigestRun {self.id} user={self.user_id} status={self.status}>"


class Topic(db.Model):
    id: so.Mapped[Uuid] = so.mapped_column(sa.Uuid(), primary_key=True, default=lambda: uuid.uuid4())
    name: so.Mapped[str] = so.mapped_column(sa.String(140))
    definition: so.Mapped[str] = so.mapped_column(sa.String(4000), nullable=True)

    def __repr__(self):
        return "<Topic {}>".format(self.name)
