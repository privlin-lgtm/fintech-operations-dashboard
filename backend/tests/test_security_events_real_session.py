"""End-to-end check of security events through the app's real database
session: no dependency overrides, so get_db_session commits or rolls back for
real, against committed rows. The rest of the suite runs inside one rolled-back
transaction per test; this file instead commits and deletes its own rows.

This is the check that would have caught lockout and login_failed /
access_denied rows being rolled back along with the failed request."""

import asyncio
import random
import threading
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, or_, select, update

from app.core.config import get_settings
from app.core.rate_limit import limiter
from app.core.security import hash_password, hash_token
from app.db.session import AsyncSessionLocal, engine
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.refresh_token import RefreshToken
from app.models.role import Role
from app.models.user import User
from app.repositories.refresh_token import RefreshTokenRepository
from app.repositories.user import UserRepository
from app.services.auth import AuthService
from tests.helpers import DEFAULT_PASSWORD as PASSWORD
from tests.helpers import LOCKOUT_THRESHOLD, auth_headers_from_tokens, fail_login, login

# These tests commit real rows, so only run them against a test database.
pytestmark = pytest.mark.skipif(
    not (get_settings().database_url.path or "").rstrip("/").endswith("_test"),
    reason="commits real rows; DATABASE_URL must name a *_test database",
)

# Requests come from an address in the benchmarking range (RFC 2544), unique
# per test run, so cleanup can delete exactly the audit rows this file made.
CLIENT_IP = f"198.18.{random.randint(0, 255)}.{random.randint(1, 254)}"


@pytest_asyncio.fixture
async def real_client() -> AsyncGenerator[AsyncClient, None]:
    # The app's engine is module-level; its pooled connections belong to the
    # event loop that opened them, and each test has its own loop.
    await engine.dispose()
    limiter.reset()
    transport = ASGITransport(app=create_app(), client=(CLIENT_IP, 50000))
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    await engine.dispose()


@asynccontextmanager
async def _committed_user() -> AsyncGenerator[User, None]:
    email = f"lockout-{uuid4().hex[:12]}@example.com"
    async with AsyncSessionLocal() as session:
        role = (
            await session.execute(
                select(Role).where(Role.name == "analyst", Role.deleted_at.is_(None))
            )
        ).scalar_one_or_none()
        created_role = role is None
        if created_role:
            role = Role(name="analyst", permissions={})
            session.add(role)
            await session.flush()
        user = User(
            role_id=role.id,
            email=email,
            full_name="Lockout Test",
            hashed_password=hash_password(PASSWORD),
        )
        session.add(user)
        await session.commit()
        role_id, user_id = role.id, user.id

    yield user

    async with AsyncSessionLocal() as session:
        await session.execute(
            delete(AuditLog).where(
                or_(
                    AuditLog.actor_id == user_id,
                    AuditLog.resource_id == user_id,
                    AuditLog.log_metadata["email"].astext == email,
                )
            )
        )
        await session.execute(delete(RefreshToken).where(RefreshToken.user_id == user_id))
        await session.execute(delete(User).where(User.id == user_id))
        if created_role:
            await session.execute(delete(Role).where(Role.id == role_id))
        await session.commit()


@pytest_asyncio.fixture
async def committed_user(real_client) -> AsyncGenerator[User, None]:
    async with _committed_user() as user:
        yield user


@pytest_asyncio.fixture
async def other_user(committed_user) -> AsyncGenerator[User, None]:
    async with _committed_user() as user:
        yield user


async def _audit_reasons(session, user_id, action: str = "login_failed") -> list[str]:
    rows = await session.execute(
        select(AuditLog).where(AuditLog.action == action, AuditLog.actor_id == user_id)
    )
    return sorted(row.log_metadata["reason"] for row in rows.scalars())


async def test_lockout_persists_through_real_session(real_client, committed_user):
    email = committed_user.email
    await fail_login(real_client, email, LOCKOUT_THRESHOLD)

    locked = await real_client.post(
        "/api/v1/auth/login", json={"email": email, "password": PASSWORD}
    )
    assert locked.status_code == 401
    assert "sign-in is paused" in locked.json()["detail"]

    async with AsyncSessionLocal() as session:
        user = await session.get(User, committed_user.id)
        assert user.failed_login_attempts == LOCKOUT_THRESHOLD
        assert user.locked_until is not None
        reasons = await _audit_reasons(session, committed_user.id)
        assert reasons == ["account_locked"] + ["bad_credentials"] * LOCKOUT_THRESHOLD


async def test_parallel_wrong_passwords_cannot_slip_past_the_lockout(real_client, committed_user):
    """Guesses sent at the same time must be counted as strictly as guesses
    sent one by one: only LOCKOUT_THRESHOLD of them get their password checked."""
    attempts = LOCKOUT_THRESHOLD * 2  # stays within the login rate limit
    responses = await asyncio.gather(
        *(
            real_client.post(
                "/api/v1/auth/login",
                json={"email": committed_user.email, "password": f"wrong-password-{n}"},
            )
            for n in range(attempts)
        )
    )

    assert {response.status_code for response in responses} == {401}

    async with AsyncSessionLocal() as session:
        user = await session.get(User, committed_user.id)
        assert user.failed_login_attempts == LOCKOUT_THRESHOLD
        reasons = await _audit_reasons(session, committed_user.id)
    assert reasons == ["account_locked"] * (attempts - LOCKOUT_THRESHOLD) + [
        "bad_credentials"
    ] * LOCKOUT_THRESHOLD


async def test_login_gives_up_when_the_account_row_stays_locked(
    real_client, committed_user, monkeypatch
):
    """A waiting login holds a pooled connection, so the wait must be bounded."""
    monkeypatch.setattr("app.repositories.base.LOCK_TIMEOUT_MS", 200)
    async with AsyncSessionLocal() as holder:
        await holder.get(User, committed_user.id, with_for_update=True)
        response = await asyncio.wait_for(
            real_client.post(
                "/api/v1/auth/login",
                json={"email": committed_user.email, "password": PASSWORD},
            ),
            timeout=5,
        )
    # Same answer as any other rejection: only a real account can be busy.
    assert response.status_code == 401
    assert "Invalid email or password" in response.json()["detail"]


async def test_parallel_logins_queue_for_unknown_emails_too(real_client, monkeypatch):
    """If only real accounts made parallel logins wait their turn, the total
    time would reveal which emails are registered."""
    in_progress = most_at_once = 0
    counter = threading.Lock()

    def slow_verify(plain, hashed, **kwargs):
        nonlocal in_progress, most_at_once
        with counter:
            in_progress += 1
            most_at_once = max(most_at_once, in_progress)
        time.sleep(0.05)
        with counter:
            in_progress -= 1
        return False

    monkeypatch.setattr("app.services.auth.verify_password", slow_verify)
    try:
        await asyncio.gather(
            *(fail_login(real_client, email, 1) for email in ["Nobody@example.com", "nobody@example.com"] * 2)
        )
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(delete(AuditLog).where(AuditLog.ip_address == CLIENT_IP))
            await session.commit()
    assert most_at_once == 1


async def test_failed_login_is_audited_even_if_the_counter_cannot_be_saved(
    real_client, committed_user, monkeypatch
):
    async def broken_commit(session):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("app.repositories.user.commit_before_error", broken_commit)
    with pytest.raises(RuntimeError):
        await fail_login(real_client, committed_user.email, 1)

    async with AsyncSessionLocal() as session:
        reasons = await _audit_reasons(session, committed_user.id)
    assert reasons == ["bad_credentials"]


async def test_a_refresh_token_works_once_even_when_used_in_parallel(real_client, committed_user):
    login = await real_client.post(
        "/api/v1/auth/login", json={"email": committed_user.email, "password": PASSWORD}
    )
    cookie = {"Cookie": f"refresh_token={login.cookies['refresh_token']}"}
    real_client.cookies.clear()

    responses = await asyncio.gather(
        *(real_client.post("/api/v1/auth/refresh", headers=cookie) for _ in range(5))
    )
    assert sorted(response.status_code for response in responses) == [200] + [401] * 4


async def _login_session(client, email) -> tuple[dict[str, str], str]:
    """Signs in; returns the bearer header and the refresh token."""
    bearer = auth_headers_from_tokens(await login(client, email=email))
    refresh_token = client.cookies["refresh_token"]
    client.cookies.clear()  # each test sends the cookie it means to
    return bearer, refresh_token


async def _refresh(client, refresh_token: str):
    response = await client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"refresh_token={refresh_token}"}
    )
    client.cookies.clear()
    return response


async def _login_over(client, email, refresh_token: str, password: str = PASSWORD):
    """Signs in from a browser that still holds refresh_token."""
    response = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
        headers={"Cookie": f"refresh_token={refresh_token}"},
    )
    client.cookies.clear()
    return response


async def _logout(client, bearer: dict[str, str], refresh_token: str):
    return await client.post(
        "/api/v1/auth/logout", headers={**bearer, "Cookie": f"refresh_token={refresh_token}"}
    )


async def test_logout_ends_a_session_that_was_refreshed_meanwhile(real_client, committed_user):
    """The logout request left the browser before the refresh's new cookie arrived."""
    bearer, first = await _login_session(real_client, committed_user.email)
    second = (await _refresh(real_client, first)).cookies["refresh_token"]

    assert (await _logout(real_client, bearer, first)).status_code == 204

    assert (await _refresh(real_client, second)).status_code == 401


async def test_logout_waits_for_a_refresh_in_progress(real_client, committed_user, monkeypatch):
    """The replacement token isn't visible to logout until the refresh commits."""
    bearer, first = await _login_session(real_client, committed_user.email)
    old_token_used, finish_refresh = asyncio.Event(), asyncio.Event()
    issue_tokens = AuthService._issue_tokens

    async def paused_issue_tokens(self, *args, **kwargs):
        issued = await issue_tokens(self, *args, **kwargs)
        old_token_used.set()
        await finish_refresh.wait()
        return issued

    monkeypatch.setattr(AuthService, "_issue_tokens", paused_issue_tokens)
    refresh = asyncio.create_task(_refresh(real_client, first))
    await asyncio.wait_for(old_token_used.wait(), timeout=5)
    logout = asyncio.create_task(_logout(real_client, bearer, first))
    await asyncio.sleep(0.3)  # long enough for logout to reach the database
    finish_refresh.set()
    refreshed, logged_out = await asyncio.gather(refresh, logout)
    monkeypatch.undo()

    assert (refreshed.status_code, logged_out.status_code) == (200, 204)
    second = refreshed.cookies["refresh_token"]
    assert (await _refresh(real_client, second)).status_code == 401


async def test_logout_leaves_other_sessions_of_the_user_alone(real_client, committed_user):
    bearer, laptop = await _login_session(real_client, committed_user.email)
    _, phone = await _login_session(real_client, committed_user.email)

    assert (await _logout(real_client, bearer, laptop)).status_code == 204

    assert (await _refresh(real_client, laptop)).status_code == 401
    assert (await _refresh(real_client, phone)).status_code == 200


async def test_overlapping_logouts_each_end_the_access_tokens_issued_before(
    real_client, committed_user
):
    """Both requests loaded the user before either had saved. A sign-in between
    them would otherwise get a token that the second logout doesn't end."""
    async with AsyncSessionLocal() as first, AsyncSessionLocal() as second:
        user_in_first = await first.get(User, committed_user.id)
        user_in_second = await second.get(User, committed_user.id)
        before = user_in_first.token_version
        for session, user in ((first, user_in_first), (second, user_in_second)):
            await UserRepository(session).bump_token_version(user)
            await session.commit()
        assert user_in_second.token_version == before + 2


async def test_use_of_a_revoked_refresh_token_is_audited(real_client, committed_user):
    """With why it was revoked: only one that was already exchanged for a new
    token points to a stolen copy."""
    bearer, first = await _login_session(real_client, committed_user.email)
    second = (await _refresh(real_client, first)).cookies["refresh_token"]
    for _ in range(3):  # recorded once, or a loop could flood the audit log
        assert (await _refresh(real_client, first)).status_code == 401

    assert (await _logout(real_client, bearer, second)).status_code == 204
    assert (await _refresh(real_client, second)).status_code == 401

    async with AsyncSessionLocal() as session:
        reasons = await _audit_reasons(session, committed_user.id, "refresh_rejected")
    assert reasons == ["reused", "signed_out"]


async def _login_failure_reasons_by_email(email: str) -> list[str]:
    async with AsyncSessionLocal() as session:
        rows = await session.execute(
            select(AuditLog.log_metadata).where(
                AuditLog.action == "login_failed",
                AuditLog.log_metadata["email"].astext == email,
            )
        )
        return [metadata["reason"] for metadata in rows.scalars()]


async def _age_revocations(user_id) -> None:
    """As if every revoked token had been revoked a minute earlier."""
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id)
            .values(revoked_at=RefreshToken.revoked_at - timedelta(minutes=1))
        )
        await session.commit()


async def test_reuse_of_a_refresh_token_ends_its_session(real_client, committed_user):
    """Whoever holds the replacement, the user or a thief, has to sign in again."""
    _, first = await _login_session(real_client, committed_user.email)
    _, phone = await _login_session(real_client, committed_user.email)
    refreshed = await _refresh(real_client, first)
    assert (await _refresh(real_client, first)).status_code == 401  # recorded, too soon to act on
    await _age_revocations(committed_user.id)

    assert (await _refresh(real_client, first)).status_code == 401

    second = refreshed.cookies["refresh_token"]
    assert (await _refresh(real_client, second)).status_code == 401
    bearer = auth_headers_from_tokens(refreshed.json())
    assert (await real_client.get("/api/v1/auth/me", headers=bearer)).status_code == 401
    assert (await _refresh(real_client, phone)).status_code == 200


async def test_repeating_a_reuse_does_not_disturb_other_sessions(real_client, committed_user):
    _, first = await _login_session(real_client, committed_user.email)
    await _refresh(real_client, first)
    await _age_revocations(committed_user.id)
    await _refresh(real_client, first)

    bearer, _ = await _login_session(real_client, committed_user.email)
    assert (await _refresh(real_client, first)).status_code == 401
    assert (await real_client.get("/api/v1/auth/me", headers=bearer)).status_code == 200


async def test_reuse_is_recorded_even_if_the_session_cannot_be_ended(
    real_client, committed_user, monkeypatch
):
    monkeypatch.setattr("app.repositories.base.LOCK_TIMEOUT_MS", 200)
    _, first = await _login_session(real_client, committed_user.email)
    second = (await _refresh(real_client, first)).cookies["refresh_token"]
    await _age_revocations(committed_user.id)
    async with AsyncSessionLocal() as holder:
        await holder.get(User, committed_user.id, with_for_update={"key_share": True})
        assert (await _refresh(real_client, first)).status_code == 401

    async with AsyncSessionLocal() as session:
        reasons = await _audit_reasons(session, committed_user.id, "refresh_rejected")
    assert reasons == ["reused"]
    assert (await _refresh(real_client, first)).status_code == 401  # tries again
    assert (await _refresh(real_client, second)).status_code == 401


async def test_reuse_is_recorded_even_if_the_request_fails(
    real_client, committed_user, monkeypatch
):
    """The caller may also hang up while the session is being ended."""

    async def fail(*args):
        raise RuntimeError("connection lost")

    _, first = await _login_session(real_client, committed_user.email)
    await _refresh(real_client, first)
    await _age_revocations(committed_user.id)
    monkeypatch.setattr(AuthService, "_end_session", fail)
    with pytest.raises(RuntimeError, match="connection lost"):
        await _refresh(real_client, first)

    async with AsyncSessionLocal() as session:
        reasons = await _audit_reasons(session, committed_user.id, "refresh_rejected")
    assert reasons == ["reused"]


async def test_requests_that_overlap_a_refresh_do_not_end_the_session(real_client, committed_user):
    """Browsers without Web Locks can send the same token from two tabs."""
    _, first = await _login_session(real_client, committed_user.email)
    second = (await _refresh(real_client, first)).cookies["refresh_token"]
    assert (await _refresh(real_client, first)).status_code == 401
    assert (await _refresh(real_client, second)).status_code == 200


async def test_sign_in_ends_the_session_whose_cookie_it_replaces(
    real_client, committed_user, other_user
):
    _, replaced = await _login_session(real_client, committed_user.email)

    failed = await _login_over(real_client, other_user.email, replaced, "not-the-password")
    assert failed.status_code == 401
    refreshed = await _refresh(real_client, replaced)
    assert refreshed.status_code == 200  # a failed sign-in replaces nothing

    signed_in = await _login_over(
        real_client, other_user.email, refreshed.cookies["refresh_token"]
    )
    assert signed_in.status_code == 200
    assert (await _refresh(real_client, refreshed.cookies["refresh_token"])).status_code == 401
    assert (await _refresh(real_client, signed_in.cookies["refresh_token"])).status_code == 200


async def test_sign_in_over_a_session_is_audited(real_client, committed_user, other_user):
    """Otherwise nothing would explain why the first user's session ended."""
    _, replaced = await _login_session(real_client, committed_user.email)
    await _login_over(real_client, other_user.email, replaced)
    await _login_over(real_client, other_user.email, replaced)  # already over
    async with AsyncSessionLocal() as session:
        rows = await session.execute(
            select(AuditLog.actor_id, AuditLog.resource_id).where(
                AuditLog.action == "session_replaced", AuditLog.resource_id == committed_user.id
            )
        )
        assert rows.all() == [(other_user.id, committed_user.id)]


async def test_sign_out_during_a_sign_in_leaves_the_new_cookie_alone(
    real_client, committed_user, other_user, monkeypatch
):
    """The sign-out left the browser with the old cookie, but is answered after
    the sign-in in another tab has set a new one."""
    bearer, old = await _login_session(real_client, committed_user.email)
    old_session_ended, finish_sign_in = asyncio.Event(), asyncio.Event()
    issue_tokens = AuthService._issue_tokens

    async def paused_issue_tokens(self, *args, **kwargs):
        old_session_ended.set()
        await finish_sign_in.wait()
        return await issue_tokens(self, *args, **kwargs)

    monkeypatch.setattr(AuthService, "_issue_tokens", paused_issue_tokens)
    sign_in = asyncio.create_task(_login_over(real_client, other_user.email, old))
    await asyncio.wait_for(old_session_ended.wait(), timeout=5)
    sign_out = asyncio.create_task(_logout(real_client, bearer, old))
    await asyncio.sleep(0.3)  # long enough for the sign-out to reach the database
    finish_sign_in.set()
    signed_in, signed_out = await asyncio.gather(sign_in, sign_out)

    assert (signed_in.status_code, signed_out.status_code) == (200, 204)
    assert "set-cookie" not in signed_out.headers


async def test_sign_in_ends_the_access_token_of_the_session_it_replaces(
    real_client, committed_user
):
    bearer, replaced = await _login_session(real_client, committed_user.email)
    signed_in = await _login_over(real_client, committed_user.email, replaced)
    assert signed_in.status_code == 200
    assert (await real_client.get("/api/v1/auth/me", headers=bearer)).status_code == 401


async def test_waits_for_a_session_lock_are_bounded(real_client, committed_user, monkeypatch):
    """Each waiting request holds a pooled connection."""
    monkeypatch.setattr("app.repositories.base.LOCK_TIMEOUT_MS", 200)
    bearer, token = await _login_session(real_client, committed_user.email)
    async with AsyncSessionLocal() as holder:
        repo = RefreshTokenRepository(holder)
        await repo.lock_session(await repo.get_by_hash(hash_token(token)))
        signed_in = _login_over(real_client, committed_user.email, token)
        responses = await asyncio.wait_for(
            asyncio.gather(
                signed_in, _refresh(real_client, token), _logout(real_client, bearer, token)
            ),
            timeout=5,
        )
    # Not a 401 for the last two: the browser would take the session as over.
    assert [response.status_code for response in responses] == [401, 409, 409]
    assert (await _refresh(real_client, token)).status_code == 200


async def test_ending_a_session_gives_up_when_its_users_row_stays_locked(
    real_client, committed_user, other_user, monkeypatch
):
    monkeypatch.setattr("app.repositories.base.LOCK_TIMEOUT_MS", 200)
    bearer, token = await _login_session(real_client, committed_user.email)
    async with AsyncSessionLocal() as holder:
        await holder.get(User, committed_user.id, with_for_update=True)
        signed_out = await _logout(real_client, bearer, token)
        signed_in = await _login_over(real_client, other_user.email, token)
    assert [signed_out.status_code, signed_in.status_code] == [409, 401]
    assert await _login_failure_reasons_by_email(other_user.email) == ["account_busy"]
    assert (await _refresh(real_client, token)).status_code == 200


async def test_sign_ins_that_replace_each_others_sessions_get_an_answer(
    real_client, committed_user, other_user
):
    """Each holds its own user's row and needs the other's, so PostgreSQL
    cancels one of them."""
    _, one = await _login_session(real_client, committed_user.email)
    _, two = await _login_session(real_client, other_user.email)
    responses = await asyncio.gather(
        _login_over(real_client, other_user.email, one),
        _login_over(real_client, committed_user.email, two),
    )
    assert sorted(response.status_code for response in responses) == [200, 401]


async def test_sign_out_leaves_another_users_cookie_alone(real_client, committed_user, other_user):
    """The cookie is theirs once they have signed in from another tab."""
    bearer, _ = await _login_session(real_client, committed_user.email)
    _, others = await _login_session(real_client, other_user.email)

    signed_out = await _logout(real_client, bearer, others)
    assert signed_out.status_code == 204
    assert "set-cookie" not in signed_out.headers
    assert (await _refresh(real_client, others)).status_code == 200
    assert (await real_client.get("/api/v1/auth/me", headers=bearer)).status_code == 401

    bearer, own = await _login_session(real_client, committed_user.email)
    assert "refresh_token=" in (await _logout(real_client, bearer, own)).headers["set-cookie"]


async def test_expiry_of_a_stored_refresh_token_is_enforced(real_client, committed_user):
    """Also when it was shortened after the token was issued."""
    _, token = await _login_session(real_client, committed_user.email)
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == committed_user.id)
            .values(expires_at=datetime.now(UTC))
        )
        await session.commit()
    assert (await _refresh(real_client, token)).status_code == 401


async def test_access_denied_persists_through_real_session(real_client):
    try:
        response = await real_client.get("/api/v1/auth/me")
        assert response.status_code == 401

        async with AsyncSessionLocal() as session:
            rows = (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == "access_denied",
                        AuditLog.ip_address == CLIENT_IP,
                    )
                )
            ).scalars().all()
        assert [row.log_metadata["reason"] for row in rows] == ["not_authenticated"]
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(delete(AuditLog).where(AuditLog.ip_address == CLIENT_IP))
            await session.commit()
