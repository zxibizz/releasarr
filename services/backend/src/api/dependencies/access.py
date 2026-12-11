"""Guards keeping a route's request or release within the caller's scope.

Each is declared on the route itself (``dependencies=[Depends(...)]``) and runs
before the handler. A caller with no restriction is let through without a lookup,
which leaves a missing row to the use case, as it was.
"""

from __future__ import annotations

import base64
import binascii
from typing import Annotated
from urllib.parse import unquote

from fastapi import Depends, Path

from src.api.dependencies.auth import require_user
from src.application.use_cases.auth import Principal
from src.application.use_cases.requests.access import RequestAccess
from src.core.container import get_container

RequestIdParam = Annotated[str, Path(..., alias="requestId")]
ReleaseIdParam = Annotated[str, Path(..., alias="releaseId")]


def get_request_access() -> RequestAccess:
    return get_container().use_cases.media_requests.access


def decode_release_id(encoded_id: str) -> str:
    """Decode a URL-encoded Base64 release ID, falling back to the raw value."""

    decoded_str = unquote(encoded_id)
    try:
        return base64.b64decode(decoded_str).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return decoded_str


async def require_visible_request(
    request_id: RequestIdParam,
    principal: Principal = Depends(require_user),
    access: RequestAccess = Depends(get_request_access),
) -> None:
    """The caller sees the request in the path, or gets the 404 a missing one gets."""

    if principal.scope.is_restricted:
        await access.require_request(principal.scope, request_id)


async def require_request_change(
    request_id: RequestIdParam,
    principal: Principal = Depends(require_user),
    access: RequestAccess = Depends(get_request_access),
) -> None:
    """The caller may change the request in the path, or gets a 404."""

    if principal.change_scope.is_restricted:
        await access.require_request(principal.change_scope, request_id)


async def require_visible_release(
    release_id: ReleaseIdParam,
    principal: Principal = Depends(require_user),
    access: RequestAccess = Depends(get_request_access),
) -> None:
    """The caller sees one of the release's requests, or gets a 404."""

    if principal.scope.is_restricted:
        await access.require_release(principal.scope, decode_release_id(release_id))


async def require_release_change(
    release_id: ReleaseIdParam,
    principal: Principal = Depends(require_user),
    access: RequestAccess = Depends(get_request_access),
) -> None:
    """The caller may change the release: a 404 if they cannot see it, a 403 if
    another user's request shares it."""

    if principal.change_scope.is_restricted:
        await access.require_release_change(principal.change_scope, decode_release_id(release_id))


__all__ = [
    "ReleaseIdParam",
    "RequestIdParam",
    "decode_release_id",
    "get_request_access",
    "require_release_change",
    "require_request_change",
    "require_visible_release",
    "require_visible_request",
]
