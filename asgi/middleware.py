from __future__ import annotations

import os
from typing import TYPE_CHECKING, cast

import sentry_sdk
from channels.auth import AuthMiddlewareStack
from channels.db import sync_to_async  # pyright: ignore[reportAttributeAccessIssue]
from channels.middleware import BaseMiddleware
from channels.security.websocket import AllowedHostsOriginValidator
from sentry_sdk.integrations.asgi import SentryAsgiMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from kausal_common.auth.tokens import authenticate_from_authorization_header, dangerously_force_authenticated_user
from kausal_common.sentry.spans import apply_application_error_status

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from asgiref.typing import ASGIReceiveCallable, ASGISendCallable, Scope as ASGIScope
    from channels.consumer import _ASGIApplicationProtocol
    from starlette.types import ASGIApp as StarletteASGIApp
    from uvicorn._types import ASGIApplication as UvicornASGIApplication

    from kausal_common.asgi.types import ASGICommonScope

    type ASGIAppCallable = Callable[[ASGIScope, ASGIReceiveCallable, ASGISendCallable], Awaitable[None]]
    type ASGIApplication = UvicornASGIApplication | _ASGIApplicationProtocol | StarletteASGIApp | ASGIAppCallable


DEFAULT_PORTS = {'http': 80, 'https': 443, 'ws': 80, 'wss': 443}


def build_request_uri(scope: ASGICommonScope) -> str:
    """
    Reconstruct the absolute URI of an ASGI request.

    Access tokens carrying an RFC 8707 resource indicator are only accepted for the
    resource they were issued for, so token authentication needs the externally visible
    URL rather than just the path. Returns an empty string if the host is unknown.
    """
    scheme = scope.get('scheme') or 'http'
    headers = dict(scope.get('headers') or [])
    host_header = headers.get(b'host')
    if host_header:
        host = host_header.decode('latin-1')
    else:
        server = scope.get('server')
        if not server:
            return ''
        hostname, port = server
        host = hostname if port is None or port == DEFAULT_PORTS.get(scheme) else f'{hostname}:{port}'
    path = f'{scope.get("root_path") or ""}{scope.get("path") or ""}'
    return f'{scheme}://{host}{path}'


class GeneralRequestMiddleware(BaseMiddleware):
    """General request middleware that performs token auth and log context setup."""

    async def __call__(self, scope: ASGICommonScope, receive, send):
        from kausal_common.logging.request import RequestCommonMeta

        headers = dict(scope['headers'])
        forced_auth = os.getenv('DANGEROUSLY_FORCE_AUTHENTICATED_USER')
        if forced_auth:
            ret = await sync_to_async(dangerously_force_authenticated_user)(forced_auth)
            scope['token_auth'] = ret
            if ret.user:
                scope['user'] = ret.user
        auth_header = headers.get(b'authorization')
        if auth_header:
            token = auth_header.decode('utf-8')
            ret = await sync_to_async(authenticate_from_authorization_header)(
                token,
                'graphql',
                build_request_uri(scope),
            )
            scope['token_auth'] = ret
            if ret.user:
                scope['user'] = ret.user

        rc_meta = RequestCommonMeta.from_scope(scope)
        with rc_meta.start_request(scope=scope) as sentry_scope:
            _rich_traceback_omit = True
            scope['sentry_scope'] = sentry_scope
            # The span the Sentry ASGI middleware opened for this request; it ends only after
            # this middleware returns, by which time the response has been sent.
            request_span = sentry_sdk.get_current_span()
            try:
                return await super().__call__(scope, receive, send)  # pyright: ignore[reportArgumentType]
            finally:
                if request_span is not None:
                    apply_application_error_status(request_span)


def HTTPMiddleware(inner: ASGIApplication) -> ASGIApplication:  # noqa: N802
    from django.conf import settings

    from asgi_cors import asgi_cors  # type: ignore[import-untyped]

    return cast(
        'ASGIApplication',
        SentryAsgiMiddleware(
            ProxyHeadersMiddleware(
                AuthMiddlewareStack(  # pyright: ignore[reportArgumentType]
                    GeneralRequestMiddleware(asgi_cors(inner, allow_all=True, headers=settings.CORS_ALLOW_HEADERS))
                ),
                trusted_hosts='*',
            ),
            asgi_version=3,
        ),
    )


def WebSocketMiddleware(inner: ASGIApplication) -> ASGIApplication:  # noqa: N802
    return cast(
        'ASGIApplication',
        SentryAsgiMiddleware(
            ProxyHeadersMiddleware(
                AllowedHostsOriginValidator(  # pyright: ignore[reportArgumentType]
                    AuthMiddlewareStack(GeneralRequestMiddleware(inner))
                ),
                trusted_hosts='*',
            ),
            asgi_version=3,
        ),
    )
