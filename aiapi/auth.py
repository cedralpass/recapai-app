"""The one check that a request to the AI service comes from Recap."""

import functools
import hmac

from flask import current_app, jsonify, request


def secret_required(view):
    """Refuse the request with a 401 unless its `secret` form field is AI_API_SECRET_KEY."""

    @functools.wraps(view)
    def wrapped_view(**kwargs):
        if not _secret_is_valid(request.form.get("secret")):
            return jsonify("Not Authorized"), 401
        return view(**kwargs)

    return wrapped_view


def _secret_is_valid(sent):
    expected = current_app.config.get("AI_API_SECRET_KEY") or ""
    if not expected.strip():
        current_app.logger.error("AI_API_SECRET_KEY is blank: refusing every request")
        return False
    if sent is None:
        current_app.logger.warning("refused %s: missing form field secret", request.path)
        return False
    # Compare bytes: compare_digest raises on non-ASCII strings.
    if not hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8")):
        current_app.logger.warning("refused %s: secret doesn't match AI_API_SECRET_KEY", request.path)
        return False
    return True
