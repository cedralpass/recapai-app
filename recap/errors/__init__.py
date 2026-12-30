from flask import Blueprint, render_template
from flask_wtf.csrf import CSRFError

from recap import db

bp = Blueprint("errors", __name__)


@bp.app_errorhandler(
    404
)  # app_errorhandler allows the blueprint to overide app methods vs scoped methods to the blueprint
def not_found_error(error):
    return render_template("errors/404.html"), 404


@bp.app_errorhandler(CSRFError)
def form_expired(error):
    return (
        render_template(
            "errors/message.html",
            heading="This page is out of date",
            message="Nothing was changed. Go back, reload the page and try again. You may need to log in first.",
        ),
        400,
    )


@bp.app_errorhandler(405)
def method_not_allowed(error):
    """For example, an old link to an address that now only accepts a form."""
    return (
        render_template(
            "errors/message.html",
            heading="This page can't be opened from a link",
            message="Nothing was changed. Use the button in Recap instead.",
        ),
        405,
        {"Allow": ", ".join(error.valid_methods or [])},
    )


@bp.app_errorhandler(500)
def internal_error(error):
    db.session.rollback()
    return render_template("errors/500.html"), 500
