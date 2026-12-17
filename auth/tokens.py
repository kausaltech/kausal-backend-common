from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Literal, cast

from loguru import logger
from social_core.exceptions import AuthResponseError

from kausal_common.const import IS_PATHS, IS_WATCH

if TYPE_CHECKING:
    from typing import type_check_only

    from django.http.request import HttpRequest
    from rest_framework.authentication import TokenAuthentication
    from rest_framework.request import Request

    from oauth2_provider.contrib.rest_framework import OAuth2Authentication
    from oauth2_provider.models import AccessToken, IDToken

    from kausal_common.deployment.types import LoggedHttpRequest

    from users.models import User


type TokenType = IDToken | AccessToken


@cache
def get_id_token_authenticator() -> type[TokenAuthentication] | None:
    if IS_PATHS:
        try:
            from kausal_paths_extensions.auth.authentication import (  # type: ignore[import-not-found]
                IDTokenAuthentication,
            )
        except ImportError:
            pass
        else:
            return IDTokenAuthentication
    if IS_WATCH:
        try:
            from kausal_watch_extensions.auth.authentication import IDTokenAuthentication  # type: ignore[import-not-found]
        except ImportError:
            pass
        else:
            return IDTokenAuthentication
    return None


if TYPE_CHECKING:

    @type_check_only
    class AccessTokenAuthentication(OAuth2Authentication):
        def __init__(self, realm: str) -> None: ...


@cache
def get_access_token_authenticator() -> type[AccessTokenAuthentication] | None:
    if IS_PATHS:
        try:
            from kausal_paths_extensions.auth.authentication import (
                AccessTokenAuthentication as PathsAccessTokenAuth,
            )
        except ImportError:
            pass
        else:
            return cast('type[AccessTokenAuthentication]', PathsAccessTokenAuth)
    if IS_WATCH:
        try:
            from kausal_watch_extensions.auth.authentication import (
                AccessTokenAuthentication as WatchAccessTokenAuth,
            )
        except ImportError:
            pass
        else:
            return cast('type[AccessTokenAuthentication]', WatchAccessTokenAuth)
    return None


@dataclass
class TokenAuthError:
    id: str
    description: str | None = None

    def __str__(self) -> str:
        if self.description:
            return f'{self.id}: {self.description}'
        return self.id


@dataclass
class TokenAuthResult:
    user: User | None = None
    token: TokenType | None = None
    error: TokenAuthError | None = None

    @property
    def token_type(self) -> Literal['id_token', 'access_token'] | None:
        if self.token is None:
            return None
        if 'IDToken' in self.token.__class__.__name__:
            return 'id_token'
        return 'access_token'


def dangerously_force_authenticated_user(email: str) -> TokenAuthResult:
    """Force authentication for a user with the given email address. Only works in development environment."""
    from django.conf import settings

    from kausal_common.deployment.types import is_development_environment

    from users.models import User

    if not is_development_environment() or not settings.DEBUG:
        raise ValueError('Nope, not today')
    user = User.objects.get(email=email.lower())
    return TokenAuthResult(user=user, token=None)


def authenticate_devtool_id_token(authorization: str) -> TokenAuthResult | None:
    """
    Validate a Kausal SSO devtool ID token presented as an API bearer token.

    Returns ``None`` whenever this authenticator does not apply — no devtool
    client configured, the bearer is not a JWT, or the issuer is some other
    AS — so the caller falls through to the other token authenticators. A
    token that claims our issuer is handled fully here: either a user or an
    error, never a fall-through.

    Users are never created on this path. The token's ``sub`` must already be
    associated with a user (``UserSocialAuth`` row created by a web login
    through the Kausal SSO backend); ``sub`` is realm-scoped in Keycloak, so
    the association matches regardless of which client minted the token.
    """
    from django.conf import settings

    import jwt as pyjwt

    endpoint = cast('str', getattr(settings, 'SOCIAL_AUTH_KAUSAL_DEVTOOL_OIDC_ENDPOINT', '') or '')
    client_id = getattr(settings, 'SOCIAL_AUTH_KAUSAL_DEVTOOL_KEY', '') or ''
    if not endpoint or not client_id:
        return None

    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != 'bearer':
        return None
    token = parts[1]
    try:
        unverified_claims = pyjwt.decode(token, options={'verify_signature': False})
    except pyjwt.exceptions.PyJWTError:
        # Not a JWT (e.g. an opaque oauth2_provider access token).
        return None
    issuer = str(unverified_claims.get('iss', ''))
    if issuer.rstrip('/') != endpoint.rstrip('/'):
        return None

    from social_django.models import UserSocialAuth
    from social_django.utils import load_strategy

    from kausal_common.auth.backends import KausalAuth, KausalDevtoolAuth

    backend = KausalDevtoolAuth(load_strategy())
    try:
        claims = backend.decode_and_validate_id_token(token, None)
        backend.validate_temporal_claims(claims)
    except AuthResponseError as e:
        error = TokenAuthError(id='invalid_token', description=str(e))
        logger.warning(f'Devtool token rejected: {error}')
        return TokenAuthResult(error=error)

    sub = claims.get('sub')
    if not sub:
        return TokenAuthResult(error=TokenAuthError(id='invalid_token', description='Token has no sub claim'))
    social = UserSocialAuth.objects.filter(provider=KausalAuth.name, uid=sub).select_related('user').first()
    user = cast('User | None', social.user if social is not None else None)
    if user is None or not user.is_active:
        return TokenAuthResult(
            error=TokenAuthError(
                id='unknown_user',
                description='No active user is associated with this identity. Sign in to the admin site first.',
            ),
        )
    return TokenAuthResult(user=user)


def authenticate_from_authorization_header(
    authorization: str,
    api_type: Literal['graphql', 'rest-api'],
    request_uri: str = '',
) -> TokenAuthResult:
    """
    Authenticate a request from its `Authorization` header.

    `request_uri` must be the absolute URI of the resource being accessed. Access tokens
    carrying an RFC 8707 resource indicator are only valid for the resource they were
    issued for, and such a token is rejected when the URI is missing.

    Only the `Bearer` scheme carries a token we can validate. Any other scheme (e.g. an
    HTTP `Basic` header forwarded from an edge access gate) carries no bearer token, so
    the request is treated as anonymous rather than being rejected as UNAUTHENTICATED.
    """
    from oauth2_provider.oauth2_backends import get_oauthlib_core

    if TYPE_CHECKING:
        from oauth2_provider.oauth2_backends import OAuthLibCore
        from oauthlib.oauth2 import Server

    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != 'bearer':
        return TokenAuthResult()

    devtool_result = authenticate_devtool_id_token(authorization)
    if devtool_result is not None:
        return devtool_result

    oauthlib_core = cast('OAuthLibCore', get_oauthlib_core())
    server = cast('Server', oauthlib_core.server)
    valid, r = server.verify_request(
        request_uri,
        'GET',
        body=None,
        headers=dict(
            Authorization=authorization,
        ),
        scopes=[],
    )
    error_dict: dict[str, str] | None = getattr(r, 'oauth2_error', None) or None
    error: TokenAuthError | None = None
    if not valid:
        error = TokenAuthError(id='unknown', description='Unknown error')
        log_ctx = {}
        if error_dict:
            error.id = error_dict.get('error', 'unknown')
            error.description = error_dict.get('error_description')
            log_ctx['oauth2.error'] = error.id
            if error.description:
                log_ctx['oauth2.error_description'] = error.description
        logger.error(f'Invalid token: {error}', **log_ctx)
        return TokenAuthResult(error=error)

    token = cast('TokenType | None', r.access_token)
    return TokenAuthResult(user=cast('User', r.user), token=token)


def authenticate_api_request(request: HttpRequest, api_type: Literal['graphql', 'rest-api']) -> TokenAuthResult | None:
    if 'authorization' not in request.headers:
        return None
    request = cast('LoggedHttpRequest', request)
    id_token_auth = get_id_token_authenticator()
    if id_token_auth is not None:
        from oauth2_provider.views.oidc import InvalidJWSObject

        auth = id_token_auth()
        try:
            ret = auth.authenticate(cast('Request', request))  # pyright: ignore[reportInvalidCast]
        except InvalidJWSObject:
            ret = None
        if ret is not None:
            request.user = ret[0]
            request.token_auth = TokenAuthResult(user=ret[0], token=ret[1])
            return request.token_auth

    access_token_auth = get_access_token_authenticator()
    if access_token_auth is None:
        return None
    auth = access_token_auth(api_type)
    ret = auth.authenticate(cast('Request', request))  # pyright: ignore[reportInvalidCast]
    if ret is not None:
        request.user = ret[0]
        request.token_auth = TokenAuthResult(user=ret[0], token=ret[1])
        return request.token_auth
    oauth2_error = getattr(request, 'oauth2_error', None)
    if oauth2_error is None:
        return None

    error = TokenAuthError(id='unknown', description='Unknown error')
    if oauth2_error:
        error.id = oauth2_error.get('error', 'unknown')
        error.description = oauth2_error.get('error_description')
    return TokenAuthResult(error=error)
