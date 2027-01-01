import httpx

from custom_components.codex_assist.error_formatting import request_failure_text


def test_request_failure_text_reports_transport_failure_even_without_detail():
    assert request_failure_text("Codex Assist AI Task", httpx.ReadTimeout("")) == (
        "Codex Assist AI Task failed while communicating with Codex. Try again later."
    )


def test_request_failure_text_omits_backend_detail():
    assert request_failure_text("Codex Assist AI Task", RuntimeError("backend failed")) == (
        "Codex Assist AI Task failed during the model request. Try again later."
    )
