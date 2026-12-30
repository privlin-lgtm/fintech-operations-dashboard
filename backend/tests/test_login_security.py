"""Covers the security-audit remediation items that don't fit test_auth.py's
happy-path shape: login lockout, audit-log IP capture, and access_denied
logging on both unauthenticated and under-privileged requests."""

import threading
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
from passlib.hash import bcrypt
from sqlalchemy import select

from app.core import security
from app.core.rate_limit import limiter
from app.core.security import verify_password
from app.models.audit_log import AuditLog
from tests.helpers import DEFAULT_PASSWORD, LOCKOUT_THRESHOLD
from tests.helpers import fail_login as _fail_login

WRONG_PASSWORD_ATTEMPTS = LOCKOUT_THRESHOLD


async def test_account_locks_out_after_repeated_failed_logins(client, make_user):
    await make_user(email="ava@example.com", password="correct-horse-battery")

    await _fail_login(client, "ava@example.com", WRONG_PASSWORD_ATTEMPTS)

    # Even the *correct* password is now rejected — the account is locked,
    # not just still failing on bad credentials.
    locked_attempt = await client.post(
        "/api/v1/auth/login",
        json={"email": "ava@example.com", "password": "correct-horse-battery"},
    )
    assert locked_attempt.status_code == 401
    assert "sign-in is paused" in locked_attempt.json()["detail"]


async def test_successful_login_resets_failed_attempt_counter(client, make_user, db_session):
    user = await make_user(email="ava@example.com", password="correct-horse-battery")

    await _fail_login(client, "ava@example.com", WRONG_PASSWORD_ATTEMPTS - 1)

    ok = await client.post(
        "/api/v1/auth/login",
        json={"email": "ava@example.com", "password": "correct-horse-battery"},
    )
    assert ok.status_code == 200

    await db_session.refresh(user)
    assert user.failed_login_attempts == 0
    assert user.locked_until is None


async def test_audit_log_captures_client_ip(client, make_user, db_session):
    await make_user(email="ava@example.com", password="correct-horse-battery")

    response = await client.post(
        "/api/v1/auth/login",
        json={"email": "ava@example.com", "password": "correct-horse-battery"},
    )
    assert response.status_code == 200

    result = await db_session.execute(
        select(AuditLog).where(AuditLog.action == "login").order_by(AuditLog.created_at.desc())
    )
    entry = result.scalars().first()
    assert entry is not None
    assert entry.ip_address is not None


async def test_missing_token_logs_access_denied(client, db_session):
    response = await client.get("/api/v1/auth/me")
    assert response.status_code == 401

    result = await db_session.execute(
        select(AuditLog).where(AuditLog.action == "access_denied")
    )
    entry = result.scalars().first()
    assert entry is not None
    assert entry.log_metadata["reason"] == "not_authenticated"


async def test_insufficient_role_logs_access_denied(client, make_user, db_session):
    from uuid import uuid4

    from tests.helpers import bearer_headers

    analyst = await make_user(email="ava@example.com", role_name="analyst")

    # Case reassignment is restricted to team_lead/admin; require_roles(...)
    # runs before the handler body, so a made-up case_id still 403s here
    # rather than 404ing on a lookup that never happens.
    response = await client.post(
        f"/api/v1/cases/{uuid4()}/reassign",
        json={"owner_id": str(uuid4()), "reason": "test"},
        headers=bearer_headers(analyst),
    )
    assert response.status_code == 403

    result = await db_session.execute(
        select(AuditLog).where(AuditLog.action == "access_denied")
    )
    entry = result.scalars().first()
    assert entry is not None
    assert entry.log_metadata["reason"] == "insufficient_role"
    assert entry.log_metadata["actual_role"] == "analyst"


# ---------------------------------------------------------------------------
# Security events must survive the request's rollback. A failed login, a
# lockout and an access_denied all end in an exception, and the request's
# unit of work rolls back on an exception — these tests pin that the audit
# rows and the lockout counter are still there afterwards.
# ---------------------------------------------------------------------------


async def _audit_rows(db_session, action: str) -> list[AuditLog]:
    result = await db_session.execute(
        select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.created_at)
    )
    return list(result.scalars().all())


async def test_bad_password_writes_login_failed_audit_row(client, make_user, db_session):
    user = await make_user(email="ava@example.com", password="correct-horse-battery")

    await _fail_login(client, "ava@example.com", 1)

    rows = await _audit_rows(db_session, "login_failed")
    assert len(rows) == 1
    assert rows[0].actor_id == user.id
    assert rows[0].log_metadata["reason"] == "bad_credentials"
    assert rows[0].ip_address is not None


async def test_unknown_email_writes_login_failed_audit_row(client, db_session):
    await _fail_login(client, "nobody@example.com", 1)

    rows = await _audit_rows(db_session, "login_failed")
    assert len(rows) == 1
    assert rows[0].actor_id is None
    assert rows[0].log_metadata["email"] == "nobody@example.com"


async def test_lockout_counter_and_audit_rows_are_persisted(client, make_user, db_session):
    user = await make_user(email="ava@example.com", password="correct-horse-battery")
    await _fail_login(client, "ava@example.com", WRONG_PASSWORD_ATTEMPTS)

    await db_session.refresh(user)
    assert user.failed_login_attempts == WRONG_PASSWORD_ATTEMPTS
    assert user.locked_until is not None

    locked = await client.post(
        "/api/v1/auth/login",
        json={"email": "ava@example.com", "password": "correct-horse-battery"},
    )
    assert locked.status_code == 401

    rows = await _audit_rows(db_session, "login_failed")
    reasons = [row.log_metadata["reason"] for row in rows]
    assert reasons == ["bad_credentials"] * WRONG_PASSWORD_ATTEMPTS + ["account_locked"]


async def test_bad_mfa_code_counts_and_is_audited(client, make_user, db_session):
    secret = pyotp.random_base32()
    user = await make_user(
        email="ava@example.com",
        password="correct-horse-battery",
        mfa_enabled=True,
        mfa_secret=secret,
    )

    response = await client.post(
        "/api/v1/auth/login",
        json={"email": "ava@example.com", "password": "correct-horse-battery", "mfa_code": "000000"},
    )
    assert response.status_code == 401

    await db_session.refresh(user)
    assert user.failed_login_attempts == 1
    rows = await _audit_rows(db_session, "login_failed")
    assert [row.log_metadata["reason"] for row in rows] == ["bad_mfa_code"]


async def test_failed_request_does_not_commit_its_other_writes(client, make_user, db_session):
    """The fix keeps security events, not the whole failed request: the
    failed login's last_login stamp or tokens must not leak through."""
    from app.models.refresh_token import RefreshToken

    user = await make_user(email="ava@example.com", password="correct-horse-battery")
    await _fail_login(client, "ava@example.com", 1)

    await db_session.refresh(user)
    assert user.last_login_at is None
    tokens = await db_session.execute(select(RefreshToken).where(RefreshToken.user_id == user.id))
    assert tokens.scalars().first() is None


# ---------------------------------------------------------------------------
# Login must not reveal which emails are registered, and every rejection after
# a correct password must leave a trace.
# ---------------------------------------------------------------------------


async def _login(client, email: str, password: str = DEFAULT_PASSWORD, **extra):
    return await client.post(
        "/api/v1/auth/login", json={"email": email, "password": password, **extra}
    )


@pytest.mark.parametrize("password", ["null-byte\x00", "x" * 5000])
async def test_password_the_hasher_refuses_is_an_ordinary_failure(
    client, make_user, db_session, password
):
    user = await make_user(email="ava@example.com")

    known = await _login(client, "ava@example.com", password)
    unknown = await _login(client, "nobody@example.com", password)

    assert known.status_code == unknown.status_code == 401
    assert known.json()["detail"] == unknown.json()["detail"]
    await db_session.refresh(user)
    assert user.failed_login_attempts == 1


async def test_responses_do_not_reveal_whether_an_email_is_registered(client, make_user):
    await make_user(email="ava@example.com")

    known, unknown = [], []
    for seen, email in ((known, "ava@example.com"), (unknown, "nobody@example.com")):
        limiter.reset()
        for _ in range(LOCKOUT_THRESHOLD + 1):  # the last one hits the lock
            response = await _login(client, email, "not-the-password")
            seen.append((response.status_code, response.json()["detail"]))
    assert known == unknown


async def test_every_rejected_login_costs_one_password_check(client, make_user, monkeypatch):
    """Skipping the slow hash for an unknown or locked account would reveal by
    response time which emails are registered."""
    check_threads = []

    def recording_verify(plain, hashed, **kwargs):
        check_threads.append(threading.get_ident())
        return verify_password(plain, hashed, **kwargs)

    monkeypatch.setattr("app.services.auth.verify_password", recording_verify)
    await make_user(email="ava@example.com")

    await _fail_login(client, "nobody@example.com", 1)
    assert len(check_threads) == 1
    await _fail_login(client, "ava@example.com", LOCKOUT_THRESHOLD + 1)
    assert len(check_threads) == 1 + LOCKOUT_THRESHOLD + 1
    # And it runs off the event loop, which it would block for every request.
    assert threading.get_ident() not in check_threads


async def test_missing_mfa_code_is_audited(client, make_user, db_session):
    user = await make_user(
        email="ava@example.com", mfa_enabled=True, mfa_secret=pyotp.random_base32()
    )
    assert (await _login(client, "ava@example.com")).status_code == 401

    rows = await _audit_rows(db_session, "login_failed")
    assert [(r.actor_id, r.log_metadata["reason"]) for r in rows] == [
        (user.id, "mfa_code_missing")
    ]
    # The normal first step of an MFA sign-in, so it must not lock anyone out.
    await db_session.refresh(user)
    assert user.failed_login_attempts == 0


async def test_deactivated_account_login_is_audited(client, make_user, db_session):
    user = await make_user(email="ava@example.com")
    user.status = "deactivated"
    await db_session.flush()
    assert (await _login(client, "ava@example.com")).status_code == 401

    rows = await _audit_rows(db_session, "login_failed")
    assert [(r.actor_id, r.log_metadata["reason"]) for r in rows] == [
        (user.id, "account_deactivated")
    ]


async def test_mfa_code_works_only_once(client, make_user, db_session):
    secret = pyotp.random_base32()
    user = await make_user(email="ava@example.com", mfa_enabled=True, mfa_secret=secret)
    totp = pyotp.TOTP(secret)
    now = datetime.now(UTC)
    code = totp.at(now)

    assert (await _login(client, "ava@example.com", mfa_code=code)).status_code == 200
    assert (await _login(client, "ava@example.com", mfa_code=code)).status_code == 401
    # Nor does an older code that is still inside the accepted window.
    older = totp.at(now - timedelta(seconds=totp.interval))
    assert (await _login(client, "ava@example.com", mfa_code=older)).status_code == 401
    # The next code does.
    assert (
        await _login(client, "ava@example.com", mfa_code=totp.at(now + timedelta(seconds=totp.interval)))
    ).status_code == 200

    rows = await _audit_rows(db_session, "login_failed")
    assert [r.log_metadata["reason"] for r in rows] == ["bad_mfa_code"] * 2
    assert user.id == rows[0].actor_id


@pytest.mark.parametrize("cost_change", [-1, 1])
async def test_login_costs_the_same_after_bcrypt_rounds_changes(
    client, make_user, monkeypatch, cost_change
):
    """Stored hashes keep the cost they were made with. A login must take the
    same work for them as for an unknown email, whichever way the setting moved."""
    old_cost = security.settings.bcrypt_rounds + cost_change
    user = await make_user(email="ava@example.com")
    user.hashed_password = bcrypt.using(rounds=old_cost).hash(DEFAULT_PASSWORD)
    await make_user(email="new@example.com")

    work = 0
    real_verify = security.pwd_context.verify

    def measured_verify(secret, hashed):
        nonlocal work
        work += 2 ** bcrypt.from_string(hashed).rounds
        return real_verify(secret, hashed)

    monkeypatch.setattr(security.pwd_context, "verify", measured_verify)

    work_by_email = {}
    for email in ("ava@example.com", "new@example.com", "nobody@example.com"):
        work = 0
        await _fail_login(client, email, 1)
        work_by_email[email] = work
    assert len(set(work_by_email.values())) == 1, work_by_email


async def test_reuse_of_a_refresh_token_is_audited(client, make_user, db_session):
    user = await make_user(email="ava@example.com")
    await _login(client, "ava@example.com")
    used = client.cookies.get("refresh_token")
    assert (await client.post("/api/v1/auth/refresh")).status_code == 200
    assert await _audit_rows(db_session, "refresh_token_reused") == []

    client.cookies.set("refresh_token", used, path="/api/v1/auth")
    assert (await client.post("/api/v1/auth/refresh")).status_code == 401

    rows = await _audit_rows(db_session, "refresh_token_reused")
    assert [(r.actor_id, r.resource_id) for r in rows] == [(user.id, user.id)]
