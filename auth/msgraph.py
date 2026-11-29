from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import requests
from loguru import logger

if TYPE_CHECKING:
    from users.models import User


logger = logger.bind(name='kausal_common.auth.msgraph')


def _get_token(user: User) -> str | None:
    auth = user.social_auth.filter(provider='azure_ad').first()
    if not auth:
        backends = [x.provider for x in user.social_auth.all()]
        logger.error('User logged in with %s, not with Azure AD' % ', '.join(backends))
        return None

    return auth.extra_data['access_token']


def graph_get(resource: str, token: str) -> requests.Response:
    headers = dict(authorization='Bearer %s' % token)
    return requests.get('https://graph.microsoft.com/v1.0/%s' % resource, headers=headers, timeout=5)


# Statuses that mean "no photo for this user right now" rather than a fault on our side:
# 404 when the user has no photo, 401 when the stored token has expired or lacks consent.
PHOTO_UNAVAILABLE_STATUSES = frozenset({401, 404})


@dataclass
class UserPhoto:
    value: requests.Response | None
    """The photo, or None if it has not changed since `old_etag`."""
    etag: str | None


def _photo_unavailable(res: requests.Response, user: User) -> bool:
    if res.status_code not in PHOTO_UNAVAILABLE_STATUSES:
        return False
    logger.info('No Graph photo available (HTTP %d) for user %s' % (res.status_code, user.uuid))
    return True


def get_user_photo_with_etag(user: User, old_etag: str | None = None) -> UserPhoto | None:
    """
    Fetch the user's Entra ID profile photo from Microsoft Graph.

    Returns None if the user has no photo or Graph refuses the token. Any other
    HTTP error is raised.
    """
    token = _get_token(user)
    if not token:
        return None

    res = graph_get('me/photo', token)
    if _photo_unavailable(res, user):
        return None
    res.raise_for_status()
    etag = res.json().get('@odata.mediaEtag', None)
    logger.debug('New ETag: %s; old ETag: %s' % (etag, old_etag))
    if old_etag and old_etag == etag:
        return UserPhoto(value=None, etag=etag)

    out = graph_get('me/photo/$value', token)
    if _photo_unavailable(out, user):
        return None
    out.raise_for_status()
    return UserPhoto(value=out, etag=etag)
