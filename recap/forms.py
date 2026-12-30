import sqlalchemy as sa
from flask_wtf import FlaskForm
from wtforms import StringField, SubmitField
from wtforms.validators import DataRequired, Email, Length, ValidationError

from recap import db
from recap.links import link_problem
from recap.models import User


class ArticleForm(FlaskForm):
    url_path = StringField(
        "Let AI summarize an article for reading later",
        validators=[DataRequired()],
        render_kw={"placeholder": "https://good.blog.com/interesting-article"},
    )
    submit = SubmitField("Submit")

    def validate_url_path(self, field):
        problem = link_problem(field.data or "")
        if problem:
            raise ValidationError(problem)
