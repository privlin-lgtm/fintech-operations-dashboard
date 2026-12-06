import pyotp

# pytest-asyncio runs in "auto" mode (pyproject.toml) — every async def test
# here is collected and awaited without needing an explicit marker.


async def test_login_succeeds_with_correct_credentials(client, make_user):
    await make_user(email="ava@example.com", password="correct-horse-battery")

    response = await client.post(
        "/api/v1/auth/login",
        json={"email": "ava@example.com", "password": "correct-horse-battery"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["access_token"]
    assert body["token_type"] == "bearer"
    assert "refresh_token" not in body
    assert client.cookies.get("refresh_token") is not None


async def test_login_rejects_wrong_password(client, make_user):
    await make_user(email="ava@example.com", password="correct-horse-battery")

    response = await client.post(
        "/api/v1/auth/login",
        json={"email": "ava@example.com", "password": "wrong-password"},
    )

    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"


async def test_deactivated_user_cannot_login(client, make_user, db_session):
    user = await make_user(email="ava@example.com", password="correct-horse-battery")
    user.status = "deactivated"
    await db_session.flush()

    response = await client.post(
        "/api/v1/auth/login",
        json={"email": "ava@example.com", "password": "correct-horse-battery"},
    )

    assert response.status_code == 401


async def test_mfa_enabled_user_must_supply_code(client, make_user):
    secret = pyotp.random_base32()
    await make_user(
        email="marcus@example.com",
        password="correct-horse-battery",
        mfa_enabled=True,
        mfa_secret=secret,
    )

    response = await client.post(
        "/api/v1/auth/login",
        json={"email": "marcus@example.com", "password": "correct-horse-battery"},
    )

    assert response.status_code == 401
    assert "MFA" in response.json()["detail"]


async def test_mfa_enabled_user_rejects_wrong_code(client, make_user):
    secret = pyotp.random_base32()
    await make_user(
        email="marcus@example.com",
        password="correct-horse-battery",
        mfa_enabled=True,
        mfa_secret=secret,
    )

    response = await client.post(
        "/api/v1/auth/login",
        json={
            "email": "marcus@example.com",
            "password": "correct-horse-battery",
            "mfa_code": "000000",
        },
    )

    assert response.status_code == 401


async def test_mfa_enabled_user_logs_in_with_correct_code(client, make_user):
    secret = pyotp.random_base32()
    await make_user(
        email="marcus@example.com",
        password="correct-horse-battery",
        mfa_enabled=True,
        mfa_secret=secret,
    )
    code = pyotp.TOTP(secret).now()

    response = await client.post(
        "/api/v1/auth/login",
        json={
            "email": "marcus@example.com",
            "password": "correct-horse-battery",
            "mfa_code": code,
        },
    )

    assert response.status_code == 200


async def test_refresh_rotates_token_and_old_one_becomes_unusable(client, make_user):
    await make_user(email="ava@example.com", password="correct-horse-battery")
    await client.post(
        "/api/v1/auth/login",
        json={"email": "ava@example.com", "password": "correct-horse-battery"},
    )
    old_refresh = client.cookies.get("refresh_token")

    first_refresh = await client.post("/api/v1/auth/refresh")
    assert first_refresh.status_code == 200
    assert client.cookies.get("refresh_token") != old_refresh

    # Replaying the now-rotated-out token must fail — this is what makes a
    # stolen-and-replayed refresh token detectable instead of silently working.
    client.cookies.set("refresh_token", old_refresh, path="/api/v1/auth")
    reuse_attempt = await client.post("/api/v1/auth/refresh")
    assert reuse_attempt.status_code == 401


async def test_refresh_without_cookie_is_rejected(client):
    response = await client.post("/api/v1/auth/refresh")
    assert response.status_code == 401


async def test_logout_invalidates_the_access_token_immediately(client, make_user):
    await make_user(email="ava@example.com", password="correct-horse-battery")
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "ava@example.com", "password": "correct-horse-battery"},
    )
    access_token = login.json()["access_token"]
    headers = {"Authorization": f"Bearer {access_token}"}

    me_before = await client.get("/api/v1/auth/me", headers=headers)
    assert me_before.status_code == 200

    logout = await client.post("/api/v1/auth/logout", headers=headers)
    assert logout.status_code == 204
    assert client.cookies.get("refresh_token") is None

    # Same access token, still within its 30-minute expiry — but token_version
    # was bumped, so it must be rejected on the very next request.
    me_after = await client.get("/api/v1/auth/me", headers=headers)
    assert me_after.status_code == 401


async def test_unauthenticated_request_is_rejected(client):
    response = await client.get("/api/v1/auth/me")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def _refresh_cookie_header(client, make_user) -> str:
    await make_user(email="cookie@example.com", password="correct-horse-battery")
    response = await client.post(
        "/api/v1/auth/login",
        json={"email": "cookie@example.com", "password": "correct-horse-battery"},
    )
    assert response.status_code == 200
    return next(
        value
        for value in response.headers.get_list("set-cookie")
        if value.startswith("refresh_token=")
    )


async def test_refresh_cookie_is_secure_on_staging(client, make_user, monkeypatch):
    from app.api.v1.endpoints import auth as auth_endpoints

    monkeypatch.setattr(auth_endpoints.settings, "app_env", "staging")
    cookie = await _refresh_cookie_header(client, make_user)
    assert "secure" in cookie.lower()


async def test_refresh_cookie_is_not_secure_in_development(client, make_user, monkeypatch):
    from app.api.v1.endpoints import auth as auth_endpoints

    monkeypatch.setattr(auth_endpoints.settings, "app_env", "development")
    cookie = await _refresh_cookie_header(client, make_user)
    assert "secure" not in cookie.lower()
