from __future__ import annotations

import contextlib
import os
import re
from functools import wraps
from typing import TYPE_CHECKING, Any, cast

import sentry_sdk
import sentry_sdk.integrations
from sentry_sdk.consts import DEFAULT_MAX_VALUE_LENGTH

from kausal_common.context import get_project_id
from kausal_common.deployment import coerce_bool, env_bool
from kausal_common.deployment.types import is_development_environment
from kausal_common.sentry.startup import STARTUP_SPAN_OP
from kausal_common.telemetry.traces import init_django_telemetry

if TYPE_CHECKING:
    from collections.abc import Callable

    from sentry_sdk.consts import Experiments
    from sentry_sdk.envelope import Envelope
    from sentry_sdk.integrations import Integration
    from sentry_sdk.types import Event, Hint


_in_interactive_mode: bool | None = None


def suppress_send(value: bool):
    global _in_interactive_mode  # noqa: PLW0603
    _in_interactive_mode = value


def is_in_interactive_mode():
    global _in_interactive_mode  # noqa: PLW0603
    if _in_interactive_mode is not None:
        return _in_interactive_mode

    try:
        get_ipython().__class__.__name__  # type: ignore  # noqa: B018, F821
    except Exception:
        _in_interactive_mode = False
    else:
        _in_interactive_mode = True
    return _in_interactive_mode


# Health checks are polled constantly and say nothing about the application, so their
# request spans are dropped. The server span is named after the request path, or, behind
# some ASGI servers, after the full URL; ignore_spans matches the name at span start.
HEALTH_CHECK_SPAN_NAME = re.compile(r'(?:[a-z]+://[^/]+)?/(?:livez|readyz|healthz)/?')


def before_send(event: Event, hint: Hint):
    if is_in_interactive_mode():
        return None
    return event


def _get_spotlight_url() -> str | None:
    from sentry_sdk.spotlight import DEFAULT_SPOTLIGHT_URL

    if not is_development_environment() and not env_bool('SENTRY_SPOTLIGHT_FORCE', default=False):
        return None

    spotlight_env = os.getenv('SENTRY_SPOTLIGHT', None)
    if spotlight_env is None:
        return None
    enabled = coerce_bool(spotlight_env)
    if enabled is None:
        return spotlight_env
    return DEFAULT_SPOTLIGHT_URL if enabled else None


def is_spotlight_enabled() -> bool:
    return _get_spotlight_url() is not None


def _wrap_method[F: Callable](func: F, op: str, get_desc: Callable | None = None) -> F:
    if getattr(func, '_sentry_wrapped', False):
        return func

    @wraps(func)
    def wrap_with_span(*args, **kwargs):  # noqa: ANN202
        if get_desc is not None:
            desc = get_desc(*args, **kwargs)
        else:
            desc = None
        with sentry_sdk.start_span(name=desc or op, attributes={'sentry.op': op}):
            return func(*args, **kwargs)

    setattr(wrap_with_span, '_sentry_wrapped', True)  # noqa: B010
    return cast('F', wrap_with_span)


def _patch_django_init() -> None:
    from django.apps.config import AppConfig
    from django.apps.registry import apps

    def get_app_label(*args, **kwargs):  # noqa: ANN202
        return args[0]

    def get_self_app(self):  # noqa: ANN202
        return self.name

    apps.populate = _wrap_method(apps.populate, op='populate apps')  # type: ignore[method-assign]
    AppConfig.create = _wrap_method(AppConfig.create, op='create appconfig', get_desc=get_app_label)  # type: ignore[method-assign]
    AppConfig.import_models = _wrap_method(AppConfig.import_models, op='import models', get_desc=get_self_app)  # type: ignore[method-assign]


class NullTransport(sentry_sdk.Transport):
    def capture_envelope(self, envelope: Envelope):
        client = sentry_sdk.get_client()
        if not client.spotlight:
            return
        has_non_log_items = False
        for item in envelope.items:
            if item.type != 'log':
                has_non_log_items = True
                break
        if has_non_log_items:
            return
        client.spotlight.capture_envelope(envelope)


# Since sentry-sdk 3.0 the logging, Loguru and Strawberry integrations are no longer defaults.
DISABLED_DEFAULT_INTEGRATIONS = {'modules', 'argv'}


def _get_integrations() -> list[Integration]:
    from django.db.models.signals import post_init, pre_init

    from sentry_sdk.integrations import iter_default_integrations
    from sentry_sdk.integrations.boto3 import Boto3Integration
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.redis import RedisIntegration

    integrations: list[Integration] = []
    for integration_cls in iter_default_integrations(False):  # noqa: FBT003
        if integration_cls.identifier in DISABLED_DEFAULT_INTEGRATIONS:
            continue
        integration = integration_cls()
        integrations.append(integration)
    integrations.append(DjangoIntegration(middleware_spans=False, signals_denylist=[pre_init, post_init]))
    integrations.append(Boto3Integration())
    integrations.append(CeleryIntegration())
    integrations.append(RedisIntegration())
    return integrations


def _get_traces_sample_rate(spotlight_enabled: bool) -> float:
    """
    Return the transaction trace sample rate.

    Explicitly overridable via the ``SENTRY_TRACES_SAMPLE_RATE`` env var. With no
    override we trace everything locally (spotlight/development) so developers see
    all traces, but sample conservatively elsewhere: tracing every request produces
    one transaction per request, and at full volume this floods the self-hosted
    Sentry ingestion pipeline (Redis event-processing store, taskworker queue).
    """
    raw = os.getenv('SENTRY_TRACES_SAMPLE_RATE')
    if raw is not None and raw.strip():
        with contextlib.suppress(ValueError):
            return float(raw)
    if spotlight_enabled or is_development_environment():
        return 1.0
    return 0.1


# Span ops that are never the root of a meaningful trace. A database query or cache
# access outside any request or task (Django's startup checks, a management command)
# would otherwise start a segment of its own, and all of them share the process's
# default trace. sentry-sdk 2.x dropped spans that had no transaction around them.
ORPHAN_SEGMENT_OP_PREFIXES = ('db', 'cache')


def _make_traces_sampler(sample_rate: float) -> Callable[[dict[str, Any]], float]:
    def traces_sampler(sampling_context: dict[str, Any]) -> float:
        # Only called when a span starts a new segment.
        parent_sampled: bool | None = sampling_context['parent_sampled']
        if parent_sampled is not None:
            return float(parent_sampled)
        op = sampling_context['transaction_context']['op']
        if op == STARTUP_SPAN_OP:
            # A process starts rarely, and a slow start is worth seeing every time.
            return 1.0
        if isinstance(op, str) and op.startswith(ORPHAN_SEGMENT_OP_PREFIXES):
            return 0.0
        return sample_rate

    return traces_sampler


def init_sentry(dsn: str | None, deployment_type: str | None = None):
    from kausal_common.telemetry import init_telemetry
    from kausal_common.telemetry.metrics import init_django_metrics

    if sentry_sdk.is_initialized():
        return
    spotlight_url = _get_spotlight_url()
    if spotlight_url and not dsn:
        # We need to set a DSN to enable spotlight
        dsn = 'http://abcd@localhost/1'
        transport = NullTransport()
    else:
        transport = None

    if spotlight_url:
        from rich import print

        spotlight_view_url = spotlight_url.removesuffix('/stream')
        print(f'🔦 Spotlight enabled at: [link={spotlight_view_url}]{spotlight_view_url}')

    if is_development_environment() and not os.getenv('SENTRY_RELEASE'):
        release = '%s@dev' % get_project_id()
    else:
        release = None

    integrations = _get_integrations()

    experiments: Experiments = {'transport_http2': not bool(spotlight_url)}

    sentry_sdk.init(
        dsn=dsn,
        debug=env_bool('SENTRY_DEBUG', default=False),
        spotlight=spotlight_url,
        transport=transport,
        traces_sampler=_make_traces_sampler(_get_traces_sample_rate(spotlight_url is not None)),
        profile_session_sample_rate=1.0 if env_bool('SENTRY_PROFILING', default=False) else 0.0,
        profile_lifecycle='trace',
        release=release,
        integrations=integrations,
        default_integrations=False,
        environment=os.getenv('SENTRY_ENVIRONMENT', None) or deployment_type,
        server_name=os.getenv('NODE_NAME', None),
        ignore_spans=[HEALTH_CHECK_SPAN_NAME],
        before_send=before_send,
        max_value_length=4096 if spotlight_url else DEFAULT_MAX_VALUE_LENGTH,
        max_request_body_size='always' if spotlight_url else 'medium',
        _experiments=experiments,
    )
    if env_bool('SENTRY_TRACE_DJANGO_INIT', default=False):
        _patch_django_init()

    init_telemetry()
    init_django_metrics()
    init_django_telemetry()
