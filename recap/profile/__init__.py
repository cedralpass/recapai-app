import json

import sqlalchemy as sa
from flask import Blueprint, current_app, flash, g, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required

from recap import db, maybe_ping_aiapi
from recap.aiapi_helper import AiApiHelper
from recap.config import Config
from recap.jobs import enqueue_for_user, suggestions_key
from recap.models import Article, User
from recap.profile.forms import EditProfileForm
from recap.taxonomy_helpers import build_rich_organize_context, build_split_context

bp = Blueprint("profile", __name__)


@bp.route("/user/<username>")
@login_required
def user(username):
    maybe_ping_aiapi()
    user = db.first_or_404(sa.select(User).where(User.username == username))
    return render_template("profile/user.html", user=user)


@bp.route("/edit_profile", methods=["GET", "POST"])
@login_required
def edit_profile():
    form = EditProfileForm(current_user.username)
    if form.validate_on_submit():
        current_user.username = form.username.data
        current_user.phone = form.phone.data
        current_user.email = form.email.data
        current_user.taxonomy_preferences = form.taxonomy_preferences.data or None
        current_user.digest_enabled = form.digest_enabled.data
        db.session.commit()
        flash("Your changes have been saved.")
        return redirect(url_for("profile.edit_profile"))
    elif request.method == "GET":
        form.username.data = current_user.username
        form.phone.data = current_user.phone
        form.email.data = current_user.email
        form.taxonomy_preferences.data = current_user.taxonomy_preferences
        form.digest_enabled.data = current_user.digest_enabled
    return render_template("profile/edit_profile.html", title="Edit Profile", form=form)


@bp.route("/organize_taxonomy", methods=["POST"])
@login_required
def organize_taxonomy():
    job = enqueue_for_user(
        current_user.id,
        "recap.tasks.organize_taxonomy_task",
        current_user.id,
        job_timeout=300,
    )
    return redirect(url_for("profile.organize_taxonomy_processing", job_id=job.id))


@bp.route("/organize_taxonomy/processing/<uuid:job_id>")
@login_required
def organize_taxonomy_processing(job_id):
    """Waiting page. It has its own address, so refreshing it doesn't start another paid job."""
    return render_template(
        "profile/taxonomy_processing.html",
        job_id=job_id,
        result_url=url_for("profile.organize_taxonomy_result", job_id=job_id),
        retry_url=url_for("profile.organize_taxonomy"),
        title="Organising Taxonomy…",
        show_progress=False,
    )


@bp.route("/organize_taxonomy/result/<job_id>")
@login_required
def organize_taxonomy_result(job_id):
    redis = current_app.redis
    data = redis.get(suggestions_key("organize", current_user.id, job_id))
    if not data:
        flash("Result expired or not found. Please try again.")
        return redirect(url_for("profile.user", username=current_user.username))

    json_response = json.loads(data)
    categories = current_user.get_categories()
    description = json_response.get("description", "")
    mappings = json_response.get("mappings", [])

    category_mapping = create_category_mapping(mappings)
    current_counts = {cat.category: cat.count for cat in categories}

    from_groups = {}
    for m in mappings:
        if "new_category" in m and "old_category" in m:
            from_groups.setdefault(m["new_category"], []).append(m["old_category"])

    suggestions = []
    suggestion_mappings = {}
    for i, (new_cat, old_cats) in enumerate(from_groups.items()):
        if len(old_cats) == 1 and old_cats[0] == new_cat:
            continue
        sid = f"merge_{i}"
        to_count = sum(current_counts.get(old, 0) for old in old_cats)
        suggestions.append(
            {
                "id": sid,
                "type": "merge",
                "from_categories": old_cats,
                "from_counts": {old: current_counts.get(old, 0) for old in old_cats},
                "to_category": new_cat,
                "to_count": to_count,
                "reason": description,
            }
        )
        suggestion_mappings[sid] = {old: new_cat for old in old_cats}

    merging_from = {cat for s in suggestions for cat in s["from_categories"]}
    current_annotated = []
    for cat in categories:
        cat_type = "merging" if cat.category in merging_from else "unchanged"
        merge_id = next((s["id"] for s in suggestions if cat.category in s["from_categories"]), None)
        current_annotated.append(
            {
                "name": cat.category,
                "count": cat.count,
                "type": cat_type,
                "merge_id": merge_id,
                "is_new": cat.category.startswith("New Category:"),
            }
        )

    unchanged_cats = [c for c in current_annotated if c["type"] == "unchanged"]
    merged_results = [
        {
            "name": s["to_category"],
            "count": s["to_count"],
            "type": "merged",
            "merge_id": s["id"],
            "from_categories": s["from_categories"],
            "from_counts": s["from_counts"],
        }
        for s in suggestions
    ]
    proposed_annotated = unchanged_cats + merged_results

    suggested_counts = {}
    for old, new in category_mapping.items():
        suggested_counts[new] = suggested_counts.get(new, 0) + current_counts.get(old, 0)
    new_categories = sorted(suggested_counts.items(), key=lambda x: x[1], reverse=True)

    session["category_mapping"] = category_mapping
    session["suggestion_mappings"] = suggestion_mappings

    return render_template(
        "profile/organize_taxonomy.html",
        title="Organise Taxonomy",
        categories=categories,
        suggested=new_categories,
        description=description,
        category_mapping=category_mapping,
        current_annotated=current_annotated,
        proposed_annotated=proposed_annotated,
        suggestions=suggestions,
    )


@bp.route("/apply_taxonomy", methods=["POST"])
@login_required
def apply_taxonomy():
    """
    Apply accepted taxonomy suggestions to all articles.

    The new UI submits accepted_<id>=1 for each accepted suggestion and
    accepted_<id>=0 for rejected ones.  When those fields are present we only
    apply the accepted subset.  When they are absent (e.g. older form or tests
    that POST without form data) we fall back to the full category_mapping
    stored in session.
    """
    category_mapping = session.get("category_mapping")
    if not category_mapping:
        flash("No category mapping found. Please generate suggestions first.")
        return redirect(url_for("profile.user", username=current_user.username))

    # Distinguish between the new form (has accepted_* fields) and old callers
    # (tests that POST with no form data).  When the new form is present we
    # apply ONLY the explicitly accepted suggestions — rejecting all is valid
    # and should result in no changes being made.
    has_suggestion_fields = any(k.startswith("accepted_") for k in request.form)

    if has_suggestion_fields:
        accepted_ids = [
            key.replace("accepted_", "")
            for key, val in request.form.items()
            if key.startswith("accepted_") and val == "1"
        ]
        if not accepted_ids:
            flash("No changes applied — all suggestions were rejected.")
            return redirect(url_for("profile.user", username=current_user.username))
        suggestion_mappings = session.get("suggestion_mappings", {})
        mapping_to_apply = {}
        for sid in accepted_ids:
            mapping_to_apply.update(suggestion_mappings.get(sid, {}))
    else:
        # Backward-compat: tests POST without accepted_* fields
        mapping_to_apply = category_mapping

    for old_category, new_category in mapping_to_apply.items():
        articles = Article.query.filter_by(user_id=current_user.id, category=old_category).all()
        for article in articles:
            article.category = new_category
            db.session.add(article)

    db.session.commit()
    session.pop("category_mapping", None)
    session.pop("suggestion_mappings", None)

    flash("Categories have been updated successfully.")
    return redirect(url_for("profile.user", username=current_user.username))


@bp.route("/user/<username>/suggest_splits", methods=["POST"])
@login_required
def suggest_splits(username):
    threshold = request.args.get("threshold", 12, type=int)
    job = enqueue_for_user(
        current_user.id,
        "recap.tasks.suggest_splits_task",
        current_user.id,
        threshold,
        job_timeout=1800,
    )
    return redirect(url_for("profile.suggest_splits_processing", job_id=job.id))


@bp.route("/suggest_splits/processing/<uuid:job_id>")
@login_required
def suggest_splits_processing(job_id):
    """Waiting page, like organize_taxonomy_processing."""
    return render_template(
        "profile/taxonomy_processing.html",
        job_id=job_id,
        result_url=url_for("profile.suggest_splits_result", job_id=job_id),
        retry_url=url_for("profile.suggest_splits", username=current_user.username),
        title="Splitting Categories…",
        show_progress=True,
    )


@bp.route("/suggest_splits/result/<job_id>")
@login_required
def suggest_splits_result(job_id):
    redis = current_app.redis
    data = redis.get(suggestions_key("splits", current_user.id, job_id))
    if not data:
        flash("Result expired or not found. Please try again.")
        return redirect(url_for("profile.user", username=current_user.username))

    suggestions = json.loads(data)

    if not suggestions:
        flash("AI did not return usable split suggestions. Try again.")
        return redirect(url_for("profile.user", username=current_user.username))

    suggestion_list = [
        {
            "id": f"split_{i}",
            "category": cat_name,
            "original_count": data["original_count"],
            "description": data["description"],
            "sub_counts": data["sub_counts"],
        }
        for i, (cat_name, data) in enumerate(suggestions.items())
    ]
    large_cats = {s["category"]: s for s in suggestion_list}

    session["split_assignments"] = {
        f"split_{i}": suggestions[cat_name]["assignments"] for i, cat_name in enumerate(suggestions.keys())
    }

    all_categories = current_user.get_categories()

    return render_template(
        "profile/suggest_splits.html",
        title="Split Large Categories",
        suggestion_list=suggestion_list,
        all_categories=all_categories,
        large_cats=large_cats,
        threshold=12,
    )


@bp.route("/apply_splits", methods=["POST"])
@login_required
def apply_splits():
    """
    Phase 2: Apply the per-article category reassignments stored in the session
    by the suggest_splits route.

    Each entry in split_assignments is {str(article_id): new_category}.
    Only articles owned by the current user are updated (ownership check).
    """
    split_assignments = session.get("split_assignments")
    if not split_assignments:
        flash("No split assignments found. Please generate suggestions first.")
        return redirect(url_for("profile.user", username=current_user.username))

    # Selective apply: form submits accepted_split_N=1 for each accepted suggestion.
    # When those fields are absent (e.g. tests that POST with no form data) apply all.
    has_decision_fields = any(k.startswith("accepted_") for k in request.form)
    if has_decision_fields:
        accepted_sids = [
            k[len("accepted_") :] for k, v in request.form.items() if k.startswith("accepted_") and v == "1"
        ]
        if not accepted_sids:
            flash("No splits applied — all suggestions were rejected.")
            return redirect(url_for("profile.user", username=current_user.username))
        to_apply = {sid: split_assignments[sid] for sid in accepted_sids if sid in split_assignments}
    else:
        to_apply = split_assignments

    updated_count = 0
    for _sid, assignments in to_apply.items():
        for article_id_str, new_category in assignments.items():
            article = db.session.get(Article, int(article_id_str))
            if article and article.user_id == current_user.id:
                article.category = new_category
                db.session.add(article)
                updated_count += 1

    db.session.commit()
    session.pop("split_assignments", None)

    flash(f"Split complete — {updated_count} articles reassigned.")
    return redirect(url_for("profile.user", username=current_user.username))


@bp.route("/settings/digest-runs")
@login_required
def digest_runs():
    from recap.models import DigestRun

    page = request.args.get("page", 1, type=int)
    stmt = sa.select(DigestRun).where(DigestRun.user_id == current_user.id).order_by(DigestRun.created_at.desc())
    pagination = db.paginate(stmt, page=page, per_page=10, error_out=False)
    return render_template("profile/digest_runs.html", title="Digest Runs", pagination=pagination)


@bp.route("/settings/digest-runs/<int:run_id>")
@login_required
def digest_run_detail(run_id):
    from recap.models import DigestRun

    run = db.first_or_404(
        sa.select(DigestRun).where(DigestRun.id == run_id).where(DigestRun.user_id == current_user.id)
    )
    return render_template("profile/digest_run_detail.html", title="Digest Run", run=run)


def create_category_mapping(mappings):
    """
    Convert a list of category mappings to a dictionary where keys are old categories
    and values are new categories.

    Args:
        mappings (list): List of dictionaries containing 'old_category' and 'new_category' pairs

    Returns:
        dict: Dictionary mapping old categories to new categories
    """
    return {
        mapping["old_category"]: mapping["new_category"]
        for mapping in mappings
        if "old_category" in mapping and "new_category" in mapping
    }


@bp.route("/user/<username>/weekly-digest", methods=["POST"])
@login_required
def trigger_weekly_digest(username):
    if current_user.username != username:
        from flask import abort

        abort(403)
    job = enqueue_for_user(
        current_user.id,
        "recap.tasks.weekly_digest_task",
        current_user.id,
        False,  # send_email_flag — False for manual/debug runs
        job_timeout=1800,
    )
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        from flask import jsonify

        return jsonify({"job_id": job.id})
    flash("Digest run queued — it will appear below once complete.")
    return redirect(url_for("profile.digest_runs"))


@bp.route("/user/<username>/weekly-digest-send", methods=["POST"])
@login_required
def trigger_weekly_digest_send(username):
    if current_user.username != username:
        from flask import abort

        abort(403)
    job = enqueue_for_user(
        current_user.id,
        "recap.tasks.weekly_digest_task",
        current_user.id,
        True,  # send_email_flag — True: sends the real email
        job_timeout=1800,
    )
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        from flask import jsonify

        return jsonify({"job_id": job.id})
    flash("Digest run queued — email will be sent once complete.")
    return redirect(url_for("profile.digest_runs"))


@bp.route("/settings/digest-runs/poll/<job_id>")
@login_required
def digest_run_poll(job_id):
    from flask import jsonify

    from recap.models import DigestRun

    run = db.session.execute(
        sa.select(DigestRun).where(DigestRun.job_id == job_id).where(DigestRun.user_id == current_user.id)
    ).scalar_one_or_none()
    if run is None:
        return jsonify({"status": "queued"})
    view_url = None
    if run.status in ("completed", "skipped", "failed"):
        view_url = url_for("profile.digest_run_detail", run_id=run.id)
    return jsonify(
        {
            "status": run.status,
            "run_id": run.id,
            "article_count": run.article_count,
            "quality_verdict": run.quality_verdict,
            "week_start": run.week_start.strftime("%b %d"),
            "week_end": run.week_end.strftime("%b %d, %Y"),
            "created_at": run.created_at.strftime("%b %d, %H:%M"),
            "view_url": view_url,
        }
    )


@bp.route("/settings/api-token", methods=["GET", "POST"])
@login_required
def api_token():
    """Display and optionally regenerate the current user's API token."""
    if request.method == "POST":
        import secrets

        current_user.api_token = secrets.token_urlsafe(32)
        db.session.commit()
        flash("API token regenerated.")
        return redirect(url_for("profile.api_token"))

    token = current_user.get_or_create_api_token()
    return render_template("profile/api_token.html", title="API Token", token=token)


@bp.route("/settings/reclassify", methods=["GET"])
@login_required
def reclassify_articles():
    page = request.args.get("page", 1, type=int)
    sort = request.args.get("sort", "oldest")
    show = "attention" if request.args.get("show") == "attention" else "all"
    stmt = sa.select(Article).where(Article.user_id == current_user.id)
    if show == "attention":
        # Blocked/down (classified from the URL alone) or never successfully classified
        stmt = stmt.where(sa.or_(Article.url_only_clause(), Article.classified.is_(None)))
    stmt = stmt.order_by(
        Article.classified.asc().nulls_first() if sort == "oldest" else Article.classified.desc().nulls_first()
    )
    pagination = db.paginate(stmt, page=page, per_page=20, error_out=False)
    return render_template(
        "profile/reclassify_articles.html",
        pagination=pagination,
        sort=sort,
        show=show,
    )


@bp.route("/settings/reclassify", methods=["POST"])
@login_required
def reclassify_articles_post():
    article_ids = request.form.getlist("article_ids")
    if not article_ids:
        flash("No articles selected.", "error")
        return redirect(url_for("profile.reclassify_articles"))

    queued = 0
    for raw_id in article_ids:
        try:
            article_id = int(raw_id)
        except ValueError:
            continue
        article = db.session.get(Article, article_id)
        if not article or article.user_id != current_user.id:
            continue
        enqueue_for_user(
            current_user.id,
            "recap.tasks.classify_url",
            article.url_path,
            current_user.id,
            article_id=article.id,
            job_timeout=120,
        )
        queued += 1

    flash(
        f"{queued} article{'s' if queued != 1 else ''} queued for reclassification. "
        "Results will appear in your article list shortly."
    )
    return redirect(url_for("profile.reclassify_articles"))
