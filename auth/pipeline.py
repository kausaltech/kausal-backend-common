from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

import sentry_sdk
from loguru import logger
from sentry_sdk import capture_exception
from social_core.backends.oauth import OAuthAuth
from social_core.backends.okta_openidconnect import OktaOpenIdConnect
from social_core.exceptions import AuthAssociationError, AuthCredentialError

from kausal_common.auth.msgraph import get_user_photo_with_etag
from kausal_common.deployment import env_bool
from kausal_common.users.models import uuid_to_username

from users.models import User

if TYPE_CHECKING:
    from social_core.backends.base import BaseAuth
    from social_django.models import UserSocialAuth
    from social_django.storage import BaseDjangoStorage
    from social_django.strategy import DjangoStrategy

logger = logger.bind(name='auth.pipeline')


def log_login_attempt(backend: BaseAuth, details: dict[str, Any], *args, **kwargs):
    response = kwargs.get('response', {})
    request = cast('DjangoStrategy', backend.strategy).request
    assert request is not None

    host = request.get_host()
    id_parts = ['backend=%s' % backend.name, 'host=%s' % host]
    email = response.get('email')
    if email:
        id_parts.append('email=%s' % email)
    tid = response.get('tid')
    if tid:
        id_parts.append('tid=%s' % tid)

    oid = response.get('oid')
    if oid:
        id_parts.append('oid=%s' % oid)
    else:
        sub = response.get('sub')
        if sub:
            id_parts.append('sub=%s' % sub)

    logger.info('Login attempt (%s)' % ', '.join(id_parts))
    if 'id_token' in response and env_bool('SSO_DEBUG_LOG', default=False):
        logger.debug('ID token: %s' % response['id_token'])

    response_data = {key: val for key, val in response.items() if not key.endswith('token')}
    sentry_sdk.set_context('response', response_data)
    logger.info('Response data', **response_data)

    if isinstance(backend, OAuthAuth):
        try:
            backend.validate_state()
        except Exception as e:
            logger.warning('Login failed with invalid state: %s' % str(e))


def get_username(details: dict[str, Any], backend, response, *args, **kwargs):
    """
    Set the `username` argument.

    If the user exists already, use the existing username. Otherwise
    generate username from the `new_uuid` using the
    `uuid_to_username` function.
    """
    if backend.name == 'password':
        return {'username': kwargs.get('uid')}

    user = details.get('user')
    if not user:
        user_uuid = kwargs.get('uid')
        if not user_uuid:
            return None
        try:
            user_uuid = UUID(user_uuid)
        except ValueError:
            user_uuid = None

        if user_uuid is None:
            user_uuid = response.get('sub')
            if not user_uuid:
                return None
        username = uuid_to_username(user_uuid)
    else:
        username = user.username

    return {
        'username': username,
    }


def associate_existing_social_user(backend: BaseAuth, uid: str, response: dict[str, Any], user: User | None = None, **_kwargs):
    provider = backend.name
    social: UserSocialAuth | None = None
    storage = cast('BaseDjangoStorage', backend.strategy.storage)
    social = storage.user.get_social_auth(provider, uid)
    save_new_uid = False
    username = response.get('preferred_username')
    if social is None and isinstance(backend, OktaOpenIdConnect) and username and username != uid:
        # Okta OpenID Connect used to have the preferred_username as the unique identifier, so we check
        # for that too.
        social = cast('UserSocialAuth | None', backend.strategy.storage.user.get_social_auth(provider, username))
        if social is not None and uid != username:
            save_new_uid = True
    if social:
        if user and social.user != user:
            raise AuthAssociationError(backend)
        if not user:
            user = social.user
        elif save_new_uid:
            social.uid = uid
            social.save()

    return {
        'social': social,
        'user': user,
        'is_new': user is None,
        'new_association': social is None,
    }


def find_user_by_email(backend, details, user=None, social=None, *args, **kwargs) -> dict[str, Any] | None:
    if user is not None:
        return None

    details['email'] = details['email'].lower().strip()
    try:
        user = User.objects.get(email__iexact=details['email'])
    except User.DoesNotExist:
        return None

    return {
        'user': user,
        'is_new': False,
    }


def create_or_update_user(backend, details, user, *args, **kwargs):
    if backend.name == 'password':
        return None

    if user is None:
        uuid = cast('str', details.get('uuid') or kwargs.get('uid'))
        user = User(uuid=uuid)
        msg = 'Created new user'
    else:
        msg = 'Existing user found'
        uuid = user.uuid
    logger.info('%s (uuid=%s, email=%s)' % (msg, uuid, details.get('email')))

    changed = False
    for field in ('first_name', 'last_name', 'email'):
        old_val = getattr(user, field)
        new_val = details.get(field)
        if field in ('first_name', 'last_name'):
            if old_val is None:
                old_val = ''
            if new_val is None:
                new_val = ''

        if new_val != old_val:
            setattr(user, field, new_val)
            changed = True

    if user.has_usable_password():
        user.set_unusable_password()
        changed = True

    if changed:
        logger.info('User saved (uuid=%s, email=%s)' % (uuid, details.get('email')))
        user.save()

    return {
        'user': user,
    }


def update_avatar(backend, details, user, *args, **kwargs):
    """Set the user's person image from their Entra ID profile photo."""
    if backend.name != 'azure_ad':
        return
    if user is None:
        return
    person = user.get_corresponding_person()
    if person is None:
        return
    # An image without an ETag was uploaded by hand or came from Gravatar;
    # don't replace it.
    if person.image and not person.image_msgraph_etag:
        return

    old_etag = person.image_msgraph_etag if person.image else None
    try:
        photo = get_user_photo_with_etag(user, old_etag=old_etag)
    except Exception as e:
        logger.exception('Failed to get user photo (uuid=%s)' % user.uuid)
        capture_exception(e)
        return

    if photo is None or photo.value is None:
        return

    logger.info('Updating person photo from Entra ID (uuid=%s, person=%s)' % (user.uuid, person.pk))
    person.set_avatar(photo.value.content, msgraph_etag=photo.etag)


def store_end_session_url(details, backend, response, user=None, *args, **kwargs):
    if not user or not user.is_authenticated:
        return

    if not hasattr(backend, 'get_end_session_url'):
        return
    request = kwargs['request']
    if not request:
        return

    end_session_url = backend.get_end_session_url(request, response['id_token'])
    if not end_session_url:
        return

    request.session['social_auth_end_session_url'] = end_session_url
    if 'id_token' in response:
        request.session['social_auth_id_token'] = response['id_token']


def validate_user_password(strategy, backend, user, *args, **kwargs):
    if backend.name != 'password':
        return

    password = strategy.request_data()['password']
    if user is None or not user.check_password(password) or not user.is_active:
        raise AuthCredentialError(backend)
