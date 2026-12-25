import re
from pathlib import Path

import pyotp
import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.core.config import _DEFAULT_ENCRYPTION_KEY, _DEFAULT_JWT_SECRET, Settings
from app.core.security import (
    create_access_token,
    create_refresh_token,
    generate_mfa_secret,
    hash_password,
    hash_token,
    verify_mfa_code,
    verify_password,
    verify_token,
)


def test_password_hash_roundtrip():
    hashed = hash_password("correct-horse-battery")
    assert verify_password("correct-horse-battery", hashed)
    assert not verify_password("wrong-password", hashed)


def test_access_token_roundtrip_and_claims():
    token = create_access_token("user-123", extra_claims={"role": "analyst", "tv": 2})
    payload = verify_token(token, expected_type="access")

    assert payload["sub"] == "user-123"
    assert payload["type"] == "access"
    assert payload["role"] == "analyst"
    assert payload["tv"] == 2


def test_refresh_token_has_unique_jti_and_hashable():
    token_a, jti_a, _ = create_refresh_token("user-123")
    token_b, jti_b, _ = create_refresh_token("user-123")

    assert jti_a != jti_b
    assert token_a != token_b
    assert hash_token(token_a) != hash_token(token_b)
    # hashing is deterministic — needed to look a token up by its hash later
    assert hash_token(token_a) == hash_token(token_a)


def test_verify_token_rejects_wrong_type():
    access = create_access_token("user-123")
    with pytest.raises(ValueError):
        verify_token(access, expected_type="refresh")


def test_verify_token_rejects_expired_token():
    from datetime import timedelta

    token = create_access_token("user-123", expires_delta=timedelta(seconds=-1))
    with pytest.raises(ValueError):
        verify_token(token, expected_type="access")


def test_verify_token_rejects_bad_signature():
    token = create_access_token("user-123")
    header, payload, signature = token.split(".")
    # Flip a character in the middle of the signature, not the last one — the
    # last base64url character can decode to the same byte after a flip
    # (padding-bit redundancy), which made this test flaky.
    mid = len(signature) // 2
    flipped = "A" if signature[mid] != "A" else "B"
    tampered_signature = signature[:mid] + flipped + signature[mid + 1 :]
    tampered = f"{header}.{payload}.{tampered_signature}"

    with pytest.raises(ValueError):
        verify_token(tampered, expected_type="access")


def test_mfa_code_roundtrip():
    secret = generate_mfa_secret()
    code = pyotp.TOTP(secret).now()
    assert verify_mfa_code(secret, code)
    assert not verify_mfa_code(secret, "000000" if code != "000000" else "111111")


def test_jwt_algorithm_is_restricted():
    with pytest.raises(ValidationError):
        Settings(jwt_algorithm="none", jwt_secret_key="x" * 40)


def test_jwt_algorithm_allows_hmac_variants():
    settings = Settings(jwt_algorithm="HS512", jwt_secret_key="x" * 40)
    assert settings.jwt_algorithm == "HS512"


# Staging is a real deployment too: it must not boot on the secrets committed
# in config.py, or anyone reading the repo could mint an admin token for it.
DEPLOYED_ENVS = pytest.mark.parametrize("env", ["staging", "production"])
REAL_JWT_SECRET = "a-real-random-secret-value-not-default"


@DEPLOYED_ENVS
def test_deployed_env_rejects_default_jwt_secret(env):
    with pytest.raises(ValidationError, match="JWT_SECRET_KEY"):
        Settings(
            app_env=env,
            jwt_secret_key=_DEFAULT_JWT_SECRET,
            encryption_key=Fernet.generate_key().decode(),
        )


@DEPLOYED_ENVS
def test_deployed_env_rejects_the_env_example_jwt_secret(env):
    example = Path(__file__).parents[1] / ".env.example"
    secret = re.search(r"^JWT_SECRET_KEY=(.+)$", example.read_text(), re.MULTILINE).group(1)
    with pytest.raises(ValidationError, match="JWT_SECRET_KEY"):
        Settings(
            app_env=env,
            jwt_secret_key=secret,
            encryption_key=Fernet.generate_key().decode(),
        )


@DEPLOYED_ENVS
def test_deployed_env_rejects_default_encryption_key(env):
    with pytest.raises(ValidationError, match="ENCRYPTION_KEY"):
        Settings(
            app_env=env,
            jwt_secret_key=REAL_JWT_SECRET,
            encryption_key=_DEFAULT_ENCRYPTION_KEY,
        )


@DEPLOYED_ENVS
def test_deployed_env_accepts_real_secrets_and_debug_off(env):
    settings = Settings(
        app_env=env,
        debug=False,
        jwt_secret_key=REAL_JWT_SECRET,
        encryption_key=Fernet.generate_key().decode(),
    )
    assert settings.app_env == env


def test_production_env_rejects_debug_true():
    with pytest.raises(ValidationError, match="DEBUG"):
        Settings(
            app_env="production",
            debug=True,
            jwt_secret_key=REAL_JWT_SECRET,
            encryption_key=Fernet.generate_key().decode(),
        )


def test_development_env_still_allows_default_secrets():
    settings = Settings(
        app_env="development",
        jwt_secret_key=_DEFAULT_JWT_SECRET,
        encryption_key=_DEFAULT_ENCRYPTION_KEY,
    )
    assert settings.is_development
