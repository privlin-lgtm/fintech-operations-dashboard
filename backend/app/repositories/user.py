from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import Integer, cast, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.exceptions import ConflictError
from app.db.session import commit_before_error
from app.models.role import Role
from app.models.user import User
from app.repositories.base import BaseRepository

settings = get_settings()

LOGIN_LOCK_TIMEOUT_MS = 5000
_LOCK_NOT_AVAILABLE = "55P03"  # PostgreSQL error code when lock_timeout expires


class UserRepository(BaseRepository[User]):
    model = User

    async def get_for_login(self, email: str) -> User | None:
        """Loads the user and locks the row until this transaction ends, so
        login attempts on one account are checked one at a time. Without the
        lock, parallel guesses all read the counter before any of them has
        raised it, and every one gets its password checked.

        key_share: other transactions can still insert rows that reference
        the user (audit entries, refresh tokens) while the lock is held.

        The wait is bounded because a waiting login keeps its pooled
        connection: a row lock that never clears must not drain the pool."""
        stmt = (
            self._base_query()
            .options(selectinload(User.role))
            .where(User.email == email)
            .with_for_update(of=User, key_share=True)
        )
        await self.session.execute(
            text(f"SET LOCAL lock_timeout = {int(LOGIN_LOCK_TIMEOUT_MS)}")
        )
        try:
            # Taken for every email, registered or not: if only real accounts
            # had to queue, timing parallel logins would reveal them.
            await self._advisory_lock(f"login:{email.lower()}")
            result = await self.session.execute(stmt)
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
                raise ConflictError(
                    "Timed out waiting for another login to the same email"
                ) from exc
            raise
        return result.scalar_one_or_none()

    async def highest_password_rounds(self) -> int:
        """The most bcrypt rounds of any stored password: the setting, or more
        if it was lowered since a password was hashed."""
        # "$2b$12$..." has 12 rounds; anything that isn't a bcrypt hash gives null.
        rounds = func.substring(User.hashed_password, r"^\$2[a-z]?\$(\d\d)\$")
        result = await self.session.execute(
            select(func.max(cast(rounds, Integer))).where(User.deleted_at.is_(None))
        )
        return max(result.scalar_one() or 0, settings.bcrypt_rounds)

    async def get_active_by_id(self, user_id: UUID) -> User | None:
        stmt = (
            select(User)
            .options(selectinload(User.role))
            .where(
                User.id == user_id,
                User.deleted_at.is_(None),
                User.status == "active",
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_active_by_roles(self, role_names: tuple[str, ...]) -> list[User]:
        """Active, non-deleted users whose (non-deleted) role is one of role_names, by name."""
        stmt = (
            select(User)
            .join(User.role)
            .options(selectinload(User.role))
            .where(
                User.deleted_at.is_(None),
                User.status == "active",
                Role.deleted_at.is_(None),
                Role.name.in_(role_names),
            )
            .order_by(User.full_name, User.id)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def update_last_login(self, user: User) -> User:
        user.last_login_at = datetime.now(UTC)
        await self.session.flush()
        await self.session.refresh(user)
        return user

    async def bump_token_version(self, user: User) -> User:
        """Invalidates every access token already issued to this user — the
        'tv' claim they carry stops matching on the very next request."""
        # Added in the database, so overlapping logouts can't write the same number.
        user.token_version = User.token_version + 1
        await self.session.flush()
        await self.session.refresh(user)
        return user

    async def record_failed_login(self, user: User) -> None:
        """Exponential backoff once the threshold is crossed: base * 2^(n -
        threshold), capped — a few failures behave normally, sustained
        guessing gets slower with every additional attempt instead of a flat
        lockout window an attacker can just wait out.

        Expects the row locked by get_for_login. Commits the session, because
        the count must be saved before the lock is released: otherwise the
        next waiting attempt would read the old one."""
        user.failed_login_attempts += 1
        if user.failed_login_attempts >= settings.login_lockout_threshold:
            overage = user.failed_login_attempts - settings.login_lockout_threshold
            delay = min(
                settings.login_lockout_base_seconds * (2**overage),
                settings.login_lockout_max_seconds,
            )
            user.locked_until = datetime.now(UTC) + timedelta(seconds=delay)
        await commit_before_error(self.session)

    async def reset_failed_login(self, user: User) -> None:
        if user.failed_login_attempts or user.locked_until:
            user.failed_login_attempts = 0
            user.locked_until = None
            await self.session.flush()
