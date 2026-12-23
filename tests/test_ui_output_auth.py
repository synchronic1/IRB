"""Regression tests for the dashboard's task-document action.

The control plane protects `/api/...` with a bearer token. A plain link cannot
carry that header, so the old "open document" anchor failed with 401 once a
token was configured. The dashboard now fetches the document through
`apiFetch` and hands the browser a local blob URL. These tests pin that shape
and that the token never appears in a URL.
"""

from __future__ import annotations

from irb.ui import DASHBOARD_HTML


def test_document_action_uses_the_token_aware_fetch() -> None:
    assert 'data-output-task="' in DASHBOARD_HTML
    assert "openTaskOutput" in DASHBOARD_HTML
    assert (
        'apiFetch(api("/api/tasks/" + encodeURIComponent(taskId) + "/output"))'
        in DASHBOARD_HTML
    )


def test_document_action_opens_a_local_blob_not_a_raw_link() -> None:
    assert "URL.createObjectURL" in DASHBOARD_HTML
    assert "URL.revokeObjectURL" in DASHBOARD_HTML
    # The old anchor navigated straight to the protected endpoint.
    assert 'target="_blank"' not in DASHBOARD_HTML


def test_document_action_keeps_the_token_out_of_urls() -> None:
    for leak in ("?token=", "&token=", "Authorization=", "apiToken+"):
        assert leak not in DASHBOARD_HTML
