from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

import sentry_sdk

if TYPE_CHECKING:
    from collections.abc import Generator

STARTUP_SPAN_OP = 'app.startup'


@contextmanager
def server_startup_span(name: str) -> Generator[None]:
    """
    Trace a server process's start until its application is ready to serve requests.

    Sentry is initialised while the Django settings load, and a span started before that would
    be a no-op, so the settings are loaded first and their own loading is not part of the span.
    What Django does while starting (the app registry, model imports, the database queries of its
    checks) then becomes children of this span; without it, each such query is a root span of its
    own, and `traces_sampler` drops it.

    The span is ended when the block exits, so the process's scope has no active span left when
    it starts serving.
    """
    from django.conf import settings

    settings.INSTALLED_APPS  # noqa: B018  (accessing a setting loads the settings, which initialises Sentry)
    sentry_sdk.new_trace()
    with sentry_sdk.start_span(name=name, attributes={'sentry.op': STARTUP_SPAN_OP}, parent_span=None):
        yield
