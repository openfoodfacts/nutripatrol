"""The cached auth.pl verdict is per session cookie, not shared."""

import asyncio

from fastapi_cache import FastAPICache
from fastapi_cache.backends.inmemory import InMemoryBackend

from app.middleware import auth

AUTH_URL = "https://world.openfoodfacts.net/cgi/auth.pl"


def test_each_session_cookie_gets_its_own_verdict(monkeypatch):
    """A verdict cached for one session must never answer for another: the
    second user would be authenticated as the first, moderator rights
    included."""
    fetched = []

    async def fake_fetch(session_cookie, auth_base_url):
        fetched.append(session_cookie)
        return {
            "user_id": session_cookie,
            "user": {"moderator": int(session_cookie == "a-moderator")},
        }

    monkeypatch.setattr(auth, "_fetch_user_data", fake_fetch)

    async def scenario():
        FastAPICache.init(InMemoryBackend(), prefix="test-auth-cache")
        await FastAPICache.clear()
        moderator = await auth._get_user_data_cached("a-moderator", AUTH_URL)
        other = await auth._get_user_data_cached("someone-else", AUTH_URL)
        again = await auth._get_user_data_cached("a-moderator", AUTH_URL)
        return moderator, other, again

    moderator, other, again = asyncio.run(scenario())

    assert moderator["user_id"] == "a-moderator"
    assert other["user_id"] == "someone-else"
    assert other["user"]["moderator"] == 0
    assert again == moderator
    # The cache still does its job: the repeated cookie is not fetched again.
    assert fetched == ["a-moderator", "someone-else"]
