from __future__ import annotations

from typing import TYPE_CHECKING

from sentry_sdk.traces import SpanStatus

if TYPE_CHECKING:
    from sentry_sdk.traces import Span

APPLICATION_ERROR_ATTRIBUTE = 'kausal.request.application_error'
"""Set on a request's span when the application failed behind a successful HTTP status."""


def mark_application_error(request_span: Span) -> None:
    """
    Record that the request failed although its HTTP status will say it succeeded.

    A GraphQL operation that fails is still answered with HTTP 200. The ASGI integration sets the
    request span's status from the HTTP status when the response starts, which is after the
    application has noticed the failure, so setting the status here would be overwritten. The
    ASGI middleware applies it with `apply_application_error_status()` once the response is sent.
    """
    request_span.set_attributes({APPLICATION_ERROR_ATTRIBUTE: True})


def apply_application_error_status(request_span: Span) -> None:
    if request_span.get_attributes().get(APPLICATION_ERROR_ATTRIBUTE):
        request_span.status = SpanStatus.ERROR
