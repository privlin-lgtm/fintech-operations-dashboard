from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import exists, select, update

from app.models.refresh_token import RefreshToken
from app.repositories.base import BaseRepository


class RefreshTokenRepository(BaseRepository[RefreshToken]):
    model = RefreshToken

    async def get_by_hash(self, token_hash: str) -> RefreshToken | None:
        result = await self.session.execute(
            self._base_query().where(RefreshToken.token_hash == token_hash)
        )
        return result.scalar_one_or_none()

    async def revoke(self, token: RefreshToken) -> bool:
        """False if the token was already revoked. The check and the write are
        one statement, so of several parallel calls only one gets True."""
        result = await self.session.execute(
            update(RefreshToken)
            .where(RefreshToken.id == token.id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC))
            .returning(RefreshToken.id)
        )
        return result.scalar_one_or_none() is not None

    async def lock_session(self, token: RefreshToken) -> None:
        """Held until this transaction ends. Refresh, logout and a login that
        replaces the session take it: otherwise the last two can't see, and so
        can't revoke, the new token of a refresh that hasn't committed yet."""
        await self._advisory_lock(f"session:{token.session_id}")

    async def was_replaced(self, token: RefreshToken) -> bool:
        """Whether this token was exchanged for a newer one, rather than only
        revoked by a logout."""
        result = await self.session.execute(
            select(
                exists().where(
                    RefreshToken.user_id == token.user_id,
                    RefreshToken.session_id == token.session_id,
                    RefreshToken.created_at > token.created_at,
                )
            )
        )
        return result.scalar_one()

    async def revoke_session(self, token: RefreshToken) -> bool:
        """Revokes every token of the login this one came from; False if none
        was still active. Call lock_session first."""
        result = await self.session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.user_id == token.user_id,
                RefreshToken.session_id == token.session_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=datetime.now(UTC))
            .returning(RefreshToken.id)
        )
        return result.first() is not None

    async def revoke_all_for_user(self, user_id: UUID) -> None:
        await self.session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC))
        )
