import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pyotp
from cryptography.fernet import Fernet, InvalidToken
from jose import JWTError, jwt
from passlib.context import CryptContext
from passlib.exc import PasswordSizeError, PasswordValueError
from passlib.hash import bcrypt
from pyotp.exceptions import OTPVerificationError

from app.core.config import get_settings

settings = get_settings()

pwd_context = CryptContext(
    schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=settings.bcrypt_rounds
)

_fernet = Fernet(settings.encryption_key.encode())


def hash_password(plain_password: str) -> str:
    return pwd_context.hash(plain_password)


def _spend_check(plain_password: str, rounds: int) -> None:
    """The work of checking a password against a hash with this many rounds.
    The hash is a well-formed placeholder that belongs to nobody."""
    pwd_context.verify(plain_password, f"$2b${rounds:02d}${'.' * 53}")


def verify_password(
    plain_password: str, hashed_password: str | None, *, rounds: int | None = None
) -> bool:
    """Always does the work of one check at `rounds` (default: the BCRYPT_ROUNDS
    setting), so response time tells the caller nothing about the account. Pass
    None when no account matched.

    A hash keeps the rounds it was made with. One with fewer is topped up:
    each round doubles the work, so a check at n rounds plus one each at n,
    n+1, ... m-1 equals one at m. One with more can't be made cheaper, so
    `rounds` must be at least the highest in use."""
    if rounds is None:
        rounds = settings.bcrypt_rounds
    try:
        if hashed_password is None:
            _spend_check(plain_password, rounds)
            return False
        matches = pwd_context.verify(plain_password, hashed_password)
        for step in range(bcrypt.from_string(hashed_password).rounds, rounds):
            _spend_check(plain_password, step)
    except (PasswordSizeError, PasswordValueError):
        # Input bcrypt refuses to hash can't be anyone's password.
        return False
    return matches


def create_access_token(
    subject: UUID | str,
    *,
    extra_claims: dict[str, Any] | None = None,
    expires_delta: timedelta | None = None,
) -> str:
    expire = datetime.now(UTC) + (
        expires_delta
        if expires_delta is not None
        else timedelta(minutes=settings.jwt_access_token_expire_minutes)
    )
    payload: dict[str, Any] = {
        "sub": str(subject),
        "exp": expire,
        "iat": datetime.now(UTC),
        "type": "access",
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def create_refresh_token(
    subject: UUID | str,
    *,
    expires_delta: timedelta | None = None,
) -> tuple[str, str, datetime]:
    """Returns (token, jti, expires_at). The caller persists a hash of the
    token keyed by jti so it can be looked up and revoked server-side — the
    JWT signature alone can't be un-issued once minted."""
    jti = str(uuid4())
    expire = datetime.now(UTC) + (
        expires_delta
        if expires_delta is not None
        else timedelta(days=settings.jwt_refresh_token_expire_days)
    )
    payload = {
        "sub": str(subject),
        "exp": expire,
        "iat": datetime.now(UTC),
        "type": "refresh",
        "jti": jti,
    }
    token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return token, jti, expire


def hash_token(token: str) -> str:
    """One-way hash for persisting a refresh token server-side. Not for
    passwords — the token is 128+ bits of random signed entropy, not a
    low-entropy secret a user picked, so a per-token salt isn't needed."""
    return hashlib.sha256(token.encode()).hexdigest()


def decode_token(token: str) -> dict[str, Any]:
    return jwt.decode(
        token,
        settings.jwt_secret_key,
        algorithms=[settings.jwt_algorithm],
    )


def verify_token(token: str, *, expected_type: str = "access") -> dict[str, Any]:
    try:
        payload = decode_token(token)
    except JWTError as exc:
        raise ValueError("Invalid or expired token") from exc

    token_type = payload.get("type")
    if token_type != expected_type:
        raise ValueError(f"Expected {expected_type} token, got {token_type!r}")

    subject = payload.get("sub")
    if not subject:
        raise ValueError("Token missing subject claim")

    return payload


def generate_mfa_secret() -> str:
    """A plaintext base32 TOTP secret for enrollment — shown to the user once
    (e.g. as a QR code) and then only ever stored via encrypt_mfa_secret().
    No enrollment endpoint exists yet; this is here so adding one later
    doesn't require touching this module."""
    return pyotp.random_base32()


def encrypt_mfa_secret(plain_secret: str) -> str:
    """What actually gets written to users.mfa_secret — the raw TOTP seed is
    never persisted. Fernet (AES-128-CBC + HMAC) with a key separate from
    jwt_secret_key, so rotating one doesn't force rotating the other."""
    return _fernet.encrypt(plain_secret.encode()).decode()


def decrypt_mfa_secret(encrypted_secret: str) -> str:
    try:
        return _fernet.decrypt(encrypted_secret.encode()).decode()
    except InvalidToken as exc:
        raise ValueError("MFA secret could not be decrypted") from exc


def verify_mfa_code(secret: str, code: str, *, last_used_step: int | None = None) -> int | None:
    """Returns the time step the code belongs to, or None if it is wrong. The
    previous and next steps are accepted too, to allow for clock drift. Steps
    up to last_used_step are refused: store the returned step and pass it back
    next time, so that a code can't be used twice."""
    try:
        step = pyotp.TOTP(secret).verify_and_get_timecode(code, valid_window=1)
    except OTPVerificationError:
        return None
    if last_used_step is not None and step <= last_used_step:
        return None
    return step


def generate_opaque_token() -> str:
    return secrets.token_urlsafe(32)
