"""What reading a form field logs: the name of a missing field, and nothing for one that is there."""

import json
import logging
from unittest.mock import MagicMock, patch

import pytest

from aiapi import classify, task_processor


@pytest.fixture
def app_log(aiapi_app, caplog, monkeypatch):
    """caplog, listening to the app.

    Each create_app() resets logging: that drops caplog's own handler, and switches off the logger
    that an earlier test's app made.
    """
    monkeypatch.setattr(aiapi_app.logger, "disabled", False)
    monkeypatch.setattr(aiapi_app.logger, "propagate", False)  # so each line is caught once
    aiapi_app.logger.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG, logger=aiapi_app.logger.name)
    yield caplog
    aiapi_app.logger.removeHandler(caplog.handler)


@pytest.mark.unit
@pytest.mark.aiapi
@pytest.mark.parametrize("module", [classify, task_processor])
class TestExtractFromRequestLogging:
    def test_a_missing_field_is_named(self, module, aiapi_app, app_log):
        with aiapi_app.test_request_context(method="POST", data={"secret": "s3cret-value"}):
            assert module.extract_from_request("ref_key") is None
        [record] = app_log.records
        assert record.levelno == logging.WARNING
        assert "ref_key" in record.getMessage()
        assert "s3cret-value" not in app_log.text

    def test_a_field_that_is_there_logs_nothing(self, module, aiapi_app, app_log):
        with aiapi_app.test_request_context(method="POST", data={"secret": "s3cret-value"}):
            assert module.extract_from_request("secret") == "s3cret-value"
        assert app_log.records == []


@pytest.mark.unit
@pytest.mark.aiapi
@patch("aiapi.task_processor.OpenAI")
def test_a_task_without_prompt_history_logs_no_warning(mock_openai, aiapi_app, app_log):
    """recap never sends prompt_history, so its absence is normal."""
    completion = MagicMock()
    completion.choices = [MagicMock()]
    completion.choices[0].message.content = json.dumps({"result": "ok"})
    mock_openai.return_value.chat.completions.create.return_value = completion

    response = aiapi_app.test_client().post(
        "/process_task",
        data={"context": "c", "prompt": "p", "format": "f", "secret": "test-secret-key", "ref_key": "1"},
    )

    assert response.status_code == 200
    assert app_log.records  # the app's log is being caught
    assert [r.getMessage() for r in app_log.records if r.levelno >= logging.WARNING] == []
