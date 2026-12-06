from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.db.session import keep_on_rollback
from app.models.role import Role
from app.models.user import User
from app.repositories.base import BaseRepository

settings = get_settings()


class UserRepository(BaseRepository[User]):
    model = User

    async def get_by_email(self, email: str) -> User | None:
        stmt = (
            select(User)
            .options(selectinload(User.role))
            .where(User.email == email, User.deleted_at.is_(None))
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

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
        user.token_version += 1
        await self.session.flush()
        await self.session.refresh(user)
        return user

    async def record_failed_login(self, user: User) -> None:
        """Exponential backoff once the threshold is crossed: base * 2^(n -
        threshold), capped — a few failures behave normally, sustained
        guessing gets slower with every additional attempt instead of a flat
        lockout window an attacker can just wait out.

        The login request that calls this always fails, and a failed request
        is rolled back, so the counter is also registered with
        keep_on_rollback; otherwise lockout would never trigger."""
        # Read the id now: after a rollback every attribute on `user` is
        # expired, and reloading one lazily is not allowed under asyncio.
        user_id = user.id
        await self._apply_failed_login(user)

        async def _apply_again(session: AsyncSession) -> None:
            fresh = await session.get(
                User, user_id, populate_existing=True, with_for_update=True
            )
            if fresh is not None:
                await UserRepository(session)._apply_failed_login(fresh)

        keep_on_rollback(self.session, _apply_again)

    async def _apply_failed_login(self, user: User) -> None:
        user.failed_login_attempts += 1
        if user.failed_login_attempts >= settings.login_lockout_threshold:
            overage = user.failed_login_attempts - settings.login_lockout_threshold
            delay = min(
                settings.login_lockout_base_seconds * (2**overage),
                settings.login_lockout_max_seconds,
            )
            user.locked_until = datetime.now(UTC) + timedelta(seconds=delay)
        await self.session.flush()

    async def reset_failed_login(self, user: User) -> None:
        if user.failed_login_attempts or user.locked_until:
            user.failed_login_attempts = 0
            user.locked_until = None
            await self.session.flush()
