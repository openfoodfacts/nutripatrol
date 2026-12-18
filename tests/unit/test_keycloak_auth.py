"""Authentication with a Keycloak (openfoodfacts-auth) access token.

The tokens are signed here with a throwaway key standing in for the realm's,
and Open Food Facts' answer about the user is faked: what is under test is
which tokens get in, who they are reported as, and what is forwarded to Open
Food Facts on their behalf.
"""

import asyncio
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from starlette.requests import Request

from app.config import settings
from app.middleware import auth
from app.middleware.auth import UserStatus
from app.off_api import OFFCredentials

ISSUER = "https://auth.openfoodfacts.net/realms/openfoodfacts"
REALM_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def make_token(key=REALM_KEY, **overrides):
    claims = {
        "iss": ISSUER,
        "aud": "account",
        "azp": "nutripatrol-public",
        "preferred_username": "Alice",
        "exp": int(time.time()) + 300,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256")


class FakeJWKSClient:
    """Always hands out the realm's public key, as the real realm would."""

    def get_signing_key_from_jwt(self, token):
        return REALM_KEY.public_key()


def make_request(headers=None, cookies=None):
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookies:
        raw_headers.append(
            (b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode())
        )
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": b"",
            "headers": raw_headers,
            "scheme": "https",
            "server": ("nutripatrol.openfoodfacts.net", 443),
        }
    )


def bearer(token):
    return make_request(headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
def keycloak(monkeypatch):
    """Keycloak configured, and Open Food Facts answering for the token.

    `permissions` is what Open Food Facts reports about the user; the asked
    URLs are recorded in `asked`.
    """
    monkeypatch.setattr(settings, "keycloak_issuer", ISSUER)
    monkeypatch.setattr(settings, "keycloak_audience", "account")
    monkeypatch.setattr(settings, "keycloak_jwks_url", None)
    monkeypatch.setattr(settings, "auth_dev_users", False)
    monkeypatch.setenv("AUTH_BEARER_TOKEN_ROBOTOFF", "robotoff-token")
    monkeypatch.delenv("AUTH_SERVER_STATIC", raising=False)
    monkeypatch.setattr(auth, "_jwks_client", lambda url: FakeJWKSClient())

    class State:
        permissions = {"user": {"userid": "alice", "moderator": 0}}
        asked = []

    async def fake_permissions(access_token, permissions_url):
        State.asked.append((access_token, permissions_url))
        return State.permissions

    monkeypatch.setattr(auth, "_get_permissions_cached", fake_permissions)
    return State


def authenticate(request, user_status=UserStatus.isLoggedIn):
    return asyncio.run(auth._authenticate(request, user_status))


def status_of(request, user_status=UserStatus.isLoggedIn):
    with pytest.raises(HTTPException) as excinfo:
        authenticate(request, user_status)
    return excinfo.value.status_code


def test_a_valid_token_signs_the_user_in(keycloak):
    token = make_token()

    user = authenticate(bearer(token))

    # Recorded under Open Food Facts' user id, the one the cookie flow records
    # flags under too - not the token's display-cased username.
    assert user == auth.AuthenticatedUser("alice", is_moderator=False)
    assert keycloak.asked == [
        (
            token,
            "https://world.openfoodfacts.net/api/v3/current-user/permissions",
        )
    ]


def test_moderator_status_comes_from_open_food_facts(keycloak):
    keycloak.permissions = {"user": {"userid": "alice", "moderator": 1}}

    user = authenticate(bearer(make_token()), UserStatus.isModerator)

    assert user.is_moderator


def test_a_non_moderator_is_turned_away_from_moderator_endpoints(keycloak):
    assert status_of(bearer(make_token()), UserStatus.isModerator) == 403


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(make_token(exp=int(time.time()) - 10), id="expired"),
        pytest.param(
            make_token(iss="https://evil.example/realms/x"), id="other-issuer"
        ),
        pytest.param(make_token(aud="some-other-client"), id="other-audience"),
        pytest.param(make_token(exp=None), id="no-expiry"),
        pytest.param(make_token(key=OTHER_KEY), id="forged-signature"),
        pytest.param("not.a.jwt", id="garbage"),
    ],
)
def test_a_bad_token_is_rejected_without_asking_open_food_facts(keycloak, token):
    assert status_of(bearer(token)) == 401
    assert keycloak.asked == []


def test_robotoff_token_still_works_alongside_keycloak(keycloak):
    user = authenticate(bearer("robotoff-token"), UserStatus.isModerator)

    assert user == auth.AuthenticatedUser("robotoff", is_moderator=True)
    assert keycloak.asked == []


def test_without_keycloak_configured_a_jwt_is_just_a_wrong_bearer_token(
    keycloak, monkeypatch
):
    monkeypatch.setattr(settings, "keycloak_issuer", None)

    assert status_of(bearer(make_token())) == 403
    assert keycloak.asked == []


def test_an_unset_robotoff_token_rejects_rather_than_crashes(keycloak, monkeypatch):
    monkeypatch.delenv("AUTH_BEARER_TOKEN_ROBOTOFF")

    # Not Robotoff's, so checked as a Keycloak token - and not one.
    assert status_of(bearer("anything")) == 401
    monkeypatch.setattr(settings, "keycloak_issuer", None)
    assert status_of(bearer("anything")) == 403


def test_robotoff_token_is_recognised_whatever_it_looks_like(keycloak, monkeypatch):
    """Robotoff's token is compared first, so even one shaped like a JWT is
    never mistaken for a Keycloak token."""
    monkeypatch.setenv("AUTH_BEARER_TOKEN_ROBOTOFF", "looks.like.ajwt")

    user = authenticate(bearer("looks.like.ajwt"), UserStatus.isModerator)

    assert user == auth.AuthenticatedUser("robotoff", is_moderator=True)
    assert keycloak.asked == []


def test_a_moderator_acts_on_open_food_facts_with_their_token(keycloak):
    keycloak.permissions = {"user": {"userid": "alice", "moderator": 1}}
    token = make_token()

    session = asyncio.run(auth.moderator_session(bearer(token)))

    assert session == auth.ModeratorSession("alice", OFFCredentials(access_token=token))


def test_a_moderator_with_a_cookie_still_acts_with_their_cookie(monkeypatch):
    monkeypatch.setattr(settings, "auth_dev_users", False)

    async def user_data(session_cookie, auth_base_url):
        return {"user_id": "bob", "user": {"moderator": 1}}

    monkeypatch.setattr(auth, "_get_user_data_cached", user_data)

    session = asyncio.run(
        auth.moderator_session(make_request(cookies={"session": "a-cookie"}))
    )

    assert session == auth.ModeratorSession(
        "bob", OFFCredentials(session_cookie="a-cookie")
    )


def test_the_robotoff_token_cannot_borrow_a_cookie_to_act_on_open_food_facts(
    keycloak,
):
    request = make_request(
        headers={"Authorization": "Bearer robotoff-token"},
        cookies={"session": "someone-elses-cookie"},
    )

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(auth.moderator_session(request))

    assert excinfo.value.status_code == 401


def fake_open_food_facts(monkeypatch, handler):
    """Route the permissions call to `handler` instead of the network."""
    real_client = auth.httpx.AsyncClient
    monkeypatch.setattr(
        auth.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=auth.httpx.MockTransport(handler)),
    )


PERMISSIONS_URL = "https://world.openfoodfacts.net/api/v3/current-user/permissions"


def test_open_food_facts_is_asked_with_the_token(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.headers["Authorization"])
        return auth.httpx.Response(
            200, json={"user": {"userid": "alice", "moderator": 1}}
        )

    fake_open_food_facts(monkeypatch, handler)

    payload = asyncio.run(auth._fetch_permissions("a.jwt.token", PERMISSIONS_URL))

    assert seen == ["Bearer a.jwt.token"]
    assert payload["user"]["moderator"] == 1


@pytest.mark.parametrize("status, expected", [(401, 401), (403, 401), (500, 502)])
def test_open_food_facts_refusing_or_failing(monkeypatch, status, expected):
    """A refusal is the user's problem; an outage must not log everyone out."""
    fake_open_food_facts(monkeypatch, lambda request: auth.httpx.Response(status))

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(auth._fetch_permissions("a.jwt.token", PERMISSIONS_URL))

    assert excinfo.value.status_code == expected


def test_permissions_are_cached_per_token(monkeypatch):
    from fastapi_cache import FastAPICache
    from fastapi_cache.backends.inmemory import InMemoryBackend

    fetched = []

    async def fake_fetch(access_token, permissions_url):
        fetched.append(access_token)
        return {"user": {"userid": access_token, "moderator": 0}}

    monkeypatch.setattr(auth, "_fetch_permissions", fake_fetch)

    async def scenario():
        FastAPICache.init(InMemoryBackend(), prefix="test-keycloak-cache")
        await FastAPICache.clear()
        first = await auth._get_permissions_cached("token-a", PERMISSIONS_URL)
        second = await auth._get_permissions_cached("token-b", PERMISSIONS_URL)
        await auth._get_permissions_cached("token-a", PERMISSIONS_URL)
        return first, second

    first, second = asyncio.run(scenario())

    assert first["user"]["userid"] == "token-a"
    assert second["user"]["userid"] == "token-b"
    assert fetched == ["token-a", "token-b"]
