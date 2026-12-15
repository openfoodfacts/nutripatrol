import asyncio
import hashlib
import hmac
import os
from enum import StrEnum, auto
from functools import lru_cache
from typing import NamedTuple
from urllib.parse import urlparse, urlunparse

import httpx
import jwt
from fastapi import HTTPException, Request
from fastapi_cache.decorator import cache
from openfoodfacts.utils import get_logger

from app.config import settings
from app.off_api import OFFCredentials

logger = get_logger(__name__)

# Local development only, and only when AUTH_DEV_USERS is set: the headers a
# request uses to say who it acts as. The Open Food Facts session cookie is
# set on an openfoodfacts host, so a front end served from localhost has no
# way to obtain one - and without one every request here is anonymous, which
# leaves the parts of the API that tell users apart (a moderator sees every
# flag and ticket, anyone else only their own) impossible to exercise.
DEV_USER_ID_HEADER = "X-Dev-User-Id"
DEV_MODERATOR_HEADER = "X-Dev-Moderator"


class UserStatus(StrEnum):
    isModerator = auto()
    isLoggedIn = auto()


def generate_cache_key(func, namespace: str = "", *, args=(), kwargs=None, **_) -> str:
    """Key a cached auth verdict by the credential it was derived from.

    fastapi-cache calls a key builder as `key_builder(func, namespace,
    request=..., response=..., args=..., kwargs=...)`: the cached function's
    own arguments come in `args`, not as positional arguments. Reading them
    positionally keys every entry on the function and namespace alone, so the
    first verdict cached would be served for every session cookie - including
    made-up ones - until it expires.

    Shared by the auth.pl verdict (keyed by session cookie) and the Keycloak
    permissions (keyed by access token); the namespace keeps them apart.
    """
    try:
        credential = args[0]  # the session cookie, or the access token
        auth_base_url = args[1]
    except IndexError:
        raise ValueError("Missing required parameters for cache key (positional args)")

    key_raw = f"{auth_base_url}:{credential}"
    return f"{namespace or 'user-data'}:" + hashlib.sha256(key_raw.encode()).hexdigest()


def get_auth_server(request: Request):
    """
    Get auth server URL from request
    """
    # For dev purposes, we can use a static auth server with AUTH_SERVER_STATIC
    auth_server_static = os.getenv("AUTH_SERVER_STATIC")
    if auth_server_static:
        return auth_server_static
    url = str(request.base_url)  # e.g. 'https://nutripatrol.openfoodfacts.net/'
    parsed_url = urlparse(url)

    # Replace the subdomain 'nutripatrol' with 'world' in the netloc
    new_netloc = parsed_url.netloc.replace("nutripatrol", "world")

    # Rebuild the URL with the new netloc and original scheme
    base_url = urlunparse(
        (
            "https",  # Use 'https' scheme, as auth server is always secure
            new_netloc,
            "",
            "",
            "",
            "",
        )
    )

    return base_url


# Usage example:
# auth_url = get_auth_base_url(request)
# auth_url would be something like 'https://world.openfoodfacts.net/'


class AuthenticatedUser(NamedTuple):
    """The user a request acts as, and whether they moderate."""

    user_id: str
    is_moderator: bool


def get_auth_dependency(user_status: UserStatus):
    async def wrapper(request: Request) -> str:
        return await auth_dependency(request, user_status)

    return wrapper


async def authenticated_user(request: Request) -> AuthenticatedUser:
    """Authenticate any logged-in user, and report whether they moderate.

    Used by the endpoints that serve both kinds of user rather than turning
    one of them away: a moderator sees every flag and ticket, while a plain
    user only sees the flags they raised themselves, and the tickets those
    flags are attached to.
    """
    return await _authenticate(request, UserStatus.isLoggedIn)


async def auth_dependency(request: Request, user_status: UserStatus) -> str:
    """Authenticate the request and return the acting user's id."""
    return (await _authenticate(request, user_status)).user_id


def _dev_user(request: Request) -> AuthenticatedUser | None:
    """The user a dev-mode request claims to be, or None.

    None both when the escape hatch is off and when the request does not use
    it, so that the usual authentication runs unchanged - a dev stack still
    serves Robotoff its bearer token, and a real session cookie still works.
    """
    if not settings.auth_dev_users:
        return None
    user_id = request.headers.get(DEV_USER_ID_HEADER)
    if not user_id:
        return None
    return AuthenticatedUser(
        user_id, is_moderator=request.headers.get(DEV_MODERATOR_HEADER) == "1"
    )


async def _authenticate(request: Request, user_status: UserStatus) -> AuthenticatedUser:
    """Authenticate the request against `user_status`, or raise.

    Returns who the request acts as, so that a caller which accepts several
    kinds of user can tell them apart afterwards.
    """
    dev_user = _dev_user(request)
    if dev_user is not None:
        # Deliberately still subject to `user_status`: the point of naming a
        # non-moderator is to be turned away exactly where a real one would
        # be, so a dev stack answers "not a moderator" rather than serving
        # every ticket to whoever asks.
        if user_status == UserStatus.isModerator and not dev_user.is_moderator:
            raise HTTPException(status_code=403, detail="User is not a moderator")
        return dev_user

    # A bearer token is either a Keycloak access token, from a user signed in
    # through openfoodfacts-auth, or Robotoff's static token.
    token = _bearer_token(request)
    if token is not None and _is_keycloak_token(token):
        user = await _keycloak_user(token, get_auth_server(request))
        _check_user_status(user, user_status)
        return user
    if token is not None:
        robotoff_token = os.getenv("AUTH_BEARER_TOKEN_ROBOTOFF")
        # An unset token must turn every bearer token away, not crash.
        if not robotoff_token or not hmac.compare_digest(
            token.encode(), robotoff_token.encode()
        ):
            raise HTTPException(status_code=403, detail="Invalid bearer token")
        # The bearer token skips the `user_status` check entirely, so it has
        # always satisfied `isModerator` as well: it is reported as a
        # moderator so that the endpoints which filter on that keep serving
        # Robotoff everything, as they did before they could tell.
        return AuthenticatedUser("robotoff", is_moderator=True)

    # If no bearer token is provided, we check for session cookie
    # Check for session cookie
    session_cookie = request.cookies.get("session")
    auth_base_url = get_auth_server(request) + "/cgi/auth.pl"

    if not session_cookie:
        raise HTTPException(status_code=401, detail="Missing session token")

    if user_status not in UserStatus:
        raise HTTPException(
            status_code=400, detail=f"Invalid user status : {user_status}"
        )

    auth_response = await _get_user_data_cached(session_cookie, auth_base_url)
    user_data = auth_response.get("user", {})
    is_moderator = user_data.get("moderator") == 1

    if user_status == UserStatus.isModerator:
        if not is_moderator:
            raise HTTPException(status_code=403, detail="User is not a moderator")

    elif user_status == UserStatus.isLoggedIn:
        if user_data.get("moderator") is None:
            raise HTTPException(status_code=403, detail="User is not logged in")

    user_id = auth_response.get("user_id", "")
    if not user_id:
        logger.warning("auth.pl returned no user_id for an authenticated session")
    return AuthenticatedUser(user_id, is_moderator)


def _check_user_status(user: AuthenticatedUser, user_status: UserStatus) -> None:
    """Turn away a signed-in user who is not allowed in, or raise."""
    if user_status == UserStatus.isModerator and not user.is_moderator:
        raise HTTPException(status_code=403, detail="User is not a moderator")


def _bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        return auth_header.removeprefix("Bearer ").strip()
    return None


def _is_keycloak_token(token: str) -> bool:
    """Whether `token` is to be checked as a Keycloak access token.

    Keycloak access tokens are JWTs - three dot-separated parts - and
    Robotoff's static token is not. Only when Keycloak is configured: without
    it, a JWT is just a bearer token that is not Robotoff's, and is turned away
    as such.
    """
    return bool(settings.keycloak_issuer) and token.count(".") == 2


class ModeratorSession(NamedTuple):
    """A moderator, and the credentials we act on their behalf with."""

    user_id: str
    credentials: OFFCredentials


async def moderator_session(request: Request) -> ModeratorSession:
    """Authenticate a moderator and return their Open Food Facts credentials.

    Used by the endpoints that write to Open Food Facts on the moderator's
    behalf: they need the moderator's own credentials, not just the user id,
    so that Open Food Facts applies its own permission checks and attributes
    the edit to the moderator. That is either their session cookie or their
    Keycloak access token, which Open Food Facts accepts just the same. This
    rules out the Robotoff bearer token, which authenticates a machine with no
    Open Food Facts account behind it.
    """
    user_id = await auth_dependency(request, UserStatus.isModerator)
    token = _bearer_token(request)
    if token is not None and _is_keycloak_token(token):
        return ModeratorSession(user_id, OFFCredentials(access_token=token))
    session_cookie = request.cookies.get("session")
    if not session_cookie or token is not None:
        raise HTTPException(
            status_code=401,
            detail="This action is performed on Open Food Facts on your behalf, "
            "and requires an Open Food Facts session cookie or Keycloak access "
            "token",
        )
    return ModeratorSession(user_id, OFFCredentials(session_cookie=session_cookie))


async def _keycloak_user(token: str, auth_server: str) -> AuthenticatedUser:
    """Authenticate a Keycloak access token, and report whether it moderates.

    The token is checked here, against the realm's signing keys - expiry
    included, which matters because the permissions below are cached. Who the
    user is and whether they moderate is then asked of Open Food Facts, with
    the same token: the moderator flag still lives in Product Opener, not in
    Keycloak (openfoodfacts/openfoodfacts-auth#52), and Product Opener's user
    id is the one every flag and ticket action is recorded under.
    """
    claims = await asyncio.to_thread(_decode_keycloak_token, token)
    permissions_url = auth_server.rstrip("/") + "/api/v3/current-user/permissions"
    permissions = await _get_permissions_cached(token, permissions_url)
    user_data = permissions.get("user") or {}
    user_id = user_data.get("userid") or claims.get("preferred_username", "")
    if not user_id:
        logger.warning("No user id for an authenticated Keycloak token")
    return AuthenticatedUser(user_id, is_moderator=user_data.get("moderator") == 1)


def _keycloak_jwks_url() -> str:
    if settings.keycloak_jwks_url:
        return settings.keycloak_jwks_url
    return settings.keycloak_issuer.rstrip("/") + "/protocol/openid-connect/certs"


@lru_cache
def _jwks_client(jwks_url: str) -> jwt.PyJWKClient:
    """One client per key set, so that its key cache outlives a request."""
    return jwt.PyJWKClient(jwks_url, timeout=5)


def _decode_keycloak_token(token: str) -> dict:
    """Check a Keycloak access token and return its claims, or raise.

    Blocking - it may fetch the realm's signing keys - so run it in a thread.
    """
    jwks_url = _keycloak_jwks_url()
    try:
        signing_key = _jwks_client(jwks_url).get_signing_key_from_jwt(token)
    except jwt.PyJWKClientConnectionError as exc:
        raise _auth_server_error(
            jwks_url, f"could not fetch its signing keys ({exc})"
        ) from exc
    except jwt.PyJWTError as exc:
        # A malformed token, or one signed by a key the realm does not have.
        raise HTTPException(status_code=401, detail="Invalid access token") from exc
    try:
        return jwt.decode(
            token,
            key=signing_key,
            algorithms=["RS256"],
            audience=settings.keycloak_audience,
            issuer=settings.keycloak_issuer.rstrip("/"),
            options={"require": ["exp", "iss", "aud"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status_code=401, detail="Expired access token") from exc
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid access token") from exc


# Keycloak access tokens live five minutes, and the token is part of the key,
# so an entry cannot outlive its token by much - and the token's expiry is
# checked before the cache is consulted.
@cache(key_builder=generate_cache_key, namespace="user-permissions", expire=5 * 60)
async def _get_permissions_cached(access_token: str, permissions_url: str) -> dict:
    return await _fetch_permissions(access_token, permissions_url)


async def _fetch_permissions(access_token: str, permissions_url: str) -> dict:
    """Ask Open Food Facts who owns `access_token`, and if they moderate."""
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                permissions_url, headers={"Authorization": f"Bearer {access_token}"}
            )
    except httpx.HTTPError as exc:
        reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        raise _auth_server_error(
            permissions_url, f"could not reach it ({reason})"
        ) from exc

    # The token passed our own check, so a refusal here means Open Food Facts
    # does not know the account behind it.
    if response.status_code in (401, 403):
        raise HTTPException(status_code=401, detail="Invalid access token")
    if response.status_code != 200:
        raise _auth_server_error(
            permissions_url, f"it answered HTTP {response.status_code}"
        )
    try:
        return response.json()
    except ValueError as exc:
        raise _auth_server_error(
            permissions_url,
            "it answered with something other than JSON "
            f"({response.headers.get('content-type', 'no content type')})",
        ) from exc


@cache(key_builder=generate_cache_key, namespace="user-data", expire=60 * 60)
async def _get_user_data_cached(session_cookie: str, auth_base_url: str) -> dict:
    return await _fetch_user_data(session_cookie, auth_base_url)


async def _fetch_user_data(session_cookie: str, auth_base_url: str) -> dict:
    """Fetch the full auth.pl response body.

    Kept as the full body (not just the nested "user" object) because the
    acting user's id is only available at the top level, as "user_id".
    """
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                auth_base_url, cookies={"session": session_cookie}, params={"body": "1"}
            )
    except httpx.HTTPError as exc:
        # Locally this is almost always a missing AUTH_SERVER_STATIC: the auth
        # server is then derived from the request host, which on localhost
        # points back at nothing.
        reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        raise _auth_server_error(
            auth_base_url, f"could not reach it ({reason})"
        ) from exc

    # Open Food Facts' verdict on the session itself. The delay slows down
    # anyone guessing session tokens.
    if response.status_code in (401, 403):
        await asyncio.sleep(2)
        raise HTTPException(status_code=401, detail="Invalid session token")

    # Anything else says nothing about the session - Open Food Facts being
    # down or rate limiting us must not log everybody out.
    if response.status_code != 200:
        raise _auth_server_error(
            auth_base_url, f"it answered HTTP {response.status_code}"
        )

    try:
        return response.json()
    except ValueError as exc:
        raise _auth_server_error(
            auth_base_url,
            "it answered with something other than JSON "
            f"({response.headers.get('content-type', 'no content type')})",
        ) from exc


def _auth_server_error(auth_base_url: str, problem: str) -> HTTPException:
    """A 502 for an auth server that failed us, logged with what went wrong.

    502 rather than 401 or 500: the session was never judged, and the failure
    is upstream - the same status the Open Food Facts write calls answer with
    (see app.off_api.OFFAPIError).
    """
    message = (
        "Could not check your Open Food Facts sign-in: the auth server at "
        f"{auth_base_url} failed - {problem}"
    )
    logger.error(message)
    return HTTPException(status_code=502, detail=message)
