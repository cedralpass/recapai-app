from datetime import datetime, timezone
from logging.config import dictConfig
from logging.handlers import RotatingFileHandler

import rq
from flask import Flask, flash, redirect, render_template, request, url_for
from flask_cors import CORS
from flask_login import LoginManager, current_user, login_url
from flask_mail import Mail
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect
from redis import Redis

from recap.config import Config

db = SQLAlchemy()
migrate = Migrate()
login_manager = LoginManager()
mail = Mail()
csrf = CSRFProtect()


@login_manager.unauthorized_handler
def ask_to_log_in():
    """Go to the login page, then back to the page that was asked for. A button press has no page to go back to."""
    flash(login_manager.login_message)
    return redirect(login_url(login_manager.login_view, request.url if request.method == "GET" else None))


def create_app(env="dev"):
    app = Flask(__name__)

    if env == "prod":
        print("Configuring app for production environment")
    elif env == "test":
        print("Configuring app for testing environment")
    else:
        print("Configuring app for development environment")

    configure_app(app, env)

    # configure DB
    # set the pool timeout to 10 seconds
    if env != "test":
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
            "pool_timeout": 27,  # Set your desired timeout value in seconds,
            "pool_pre_ping": True,  # Set to True to enable pre-ping
        }
    db.init_app(app)
    migrate.init_app(app, db)
    from recap.models import Article, User

    configure_loggging()
    # configure login manager
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"  # view for required login

    # every POST needs the page's token, so another site can't act as a logged-in user
    csrf.init_app(app)

    # configure redis
    app.redis = Redis.from_url(Config.RECAP_REDIS_URL)
    app.task_queue = rq.Queue(Config.RECAP_RQ_QUEUE, connection=app.redis)

    # configure mail
    mail.init_app(app)

    # Add context processor for current year
    @app.context_processor
    def inject_year():
        return {"current_year": datetime.now(timezone.utc).year}

    @app.context_processor
    def inject_digest_state():
        # current_user is a Werkzeug LocalProxy — it is never None itself, so
        # `current_user is None` always returns False. In an RQ worker (app context
        # but no request context) accessing .is_authenticated raises AttributeError.
        # Use try/except to handle both the unauthenticated and no-request-context cases.
        try:
            authenticated = current_user.is_authenticated
        except AttributeError:
            return {"has_unread_digest": False, "latest_digest": None}
        if not authenticated:
            return {"has_unread_digest": False, "latest_digest": None}
        import sqlalchemy as sa

        from recap.models import DigestRun

        latest = db.session.scalar(
            sa.select(DigestRun)
            .where(DigestRun.user_id == current_user.id, DigestRun.status == "completed")
            .order_by(DigestRun.created_at.desc())
        )
        return {
            "has_unread_digest": latest is not None and latest.opened_at is None,
            "latest_digest": latest,
        }

    from . import routes

    app.register_blueprint(routes.bp)  # register the routes blueprint
    # from . import errors
    # app.register_blueprint(errors.bp) #register the errors blueprint
    from recap.errors import bp as errors_bp

    app.register_blueprint(errors_bp)

    from recap.auth import bp as auth_bp

    app.register_blueprint(auth_bp, url_prefix="/auth")

    from recap.profile import bp as profile_bp

    app.register_blueprint(profile_bp)

    from recap.api_v1 import bp as api_v1_bp

    app.register_blueprint(api_v1_bp)
    csrf.exempt(api_v1_bp)  # its callers send a bearer token, never the login cookie
    CORS(app, resources={r"/api/v1/*": {"origins": "*"}})

    from recap.cli import digest_cli

    app.cli.add_command(digest_cli)

    return app


def configure_app(app, env="dev"):
    if env == "prod":
        print("Configuring app for production environment")
    elif env == "test":
        print("Configuring app for testing environment")
    else:
        print("Configuring app for development environment")

    app.config["API_KEY"] = Config.RECAP_SECRET_KEY
    app.config["SECRET_KEY"] = Config.RECAP_SECRET_KEY  # set the key to secure Flask App
    app.config["SQLALCHEMY_DATABASE_URI"] = Config.SQLALCHEMY_DATABASE_URI

    # Largest request body we read. Page HTML from the extension is ~0.5–1.5 MB on Medium.
    app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024

    # A form token lasts as long as the login session, so a tab left open still works.
    app.config["WTF_CSRF_TIME_LIMIT"] = None

    # The session cookie, and the "remember me" cookie that can stand in for it
    for cookie in ("SESSION_COOKIE", "REMEMBER_COOKIE"):
        app.config[f"{cookie}_SAMESITE"] = "Lax"
        app.config[f"{cookie}_SECURE"] = Config.RECAP_SECURE_COOKIES

    if env == "test":
        print("\nSetting up test database...")
        app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        print("Database configured for testing")

    # setup app.config for mail server variables
    app.config["MAIL_SERVER"] = Config.MAIL_SERVER
    app.config["MAIL_PORT"] = Config.MAIL_PORT
    app.config["MAIL_USE_TLS"] = Config.MAIL_USE_TLS
    app.config["MAIL_USERNAME"] = Config.MAIL_USERNAME
    app.config["MAIL_PASSWORD"] = Config.MAIL_PASSWORD


def maybe_ping_aiapi():
    from flask import current_app

    key = "aiapi:ping:last"
    if not current_app.redis.exists(key):
        current_app.logger.debug("maybe_ping_aiapi: throttle key absent — enqueuing ping_aiapi")
        current_app.redis.setex(key, 600, "1")
        current_app.task_queue.enqueue("recap.tasks.ping_aiapi")
    else:
        current_app.logger.debug("maybe_ping_aiapi: throttle key present — skipping")


def configure_loggging():
    log_level = Config.RECAP_Log_Level

    # good example of logging from here: https://betterstack.com/community/guides/logging/how-to-start-logging-with-flask/
    # this must be configured before loading the app context
    dictConfig(
        {
            "version": 1,
            "formatters": {
                "default": {
                    "format": "[%(asctime)s] %(process)d %(levelname)s in %(module)s: %(message)s",
                }
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stdout",
                    "formatter": "default",
                },
                "file": {
                    "class": "logging.handlers.RotatingFileHandler",
                    "filename": "recap.log",
                    "maxBytes": 1024 * 1024,
                    "backupCount": 2,
                    "formatter": "default",
                },
            },
            "root": {"level": log_level, "handlers": ["console", "file"]},
        }
    )
