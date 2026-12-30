from typing import Any, NotRequired, TypedDict, Unpack
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import add_security_write
from app.models.audit_log import AuditLog
from app.repositories.base import BaseRepository


class AuditFields(TypedDict):
    actor_id: UUID | None
    action: str
    resource_type: str
    resource_id: UUID
    metadata: NotRequired[dict[str, Any] | None]
    ip_address: NotRequired[str | None]


class AuditLogRepository(BaseRepository[AuditLog]):
    model = AuditLog

    def __init__(self, session: AsyncSession, *, ip_address: str | None = None) -> None:
        super().__init__(session)
        # Captured once per request (see core/dependencies.get_audit_log_repository)
        # so every record() call in a request gets it without threading a
        # Request object through every service method.
        self.ip_address = ip_address

    def _entry(self, fields: AuditFields) -> AuditLog:
        return AuditLog(
            actor_id=fields["actor_id"],
            action=fields["action"],
            resource_type=fields["resource_type"],
            resource_id=fields["resource_id"],
            log_metadata=fields.get("metadata") or {},
            ip_address=fields.get("ip_address") or self.ip_address,
        )

    async def record(self, **fields: Unpack[AuditFields]) -> AuditLog:
        """Written with the request: rolled back if the request fails."""
        return await self.add(self._entry(fields))

    async def has_refresh_rejected(self, token_id: UUID) -> bool:
        """Whether this token's rejection is already on record for this address."""
        result = await self.session.execute(
            select(
                exists().where(
                    AuditLog.action == "refresh_rejected",
                    AuditLog.resource_type == "refresh_token",
                    AuditLog.resource_id == token_id,
                    AuditLog.ip_address.is_not_distinct_from(self.ip_address),
                )
            )
        )
        return result.scalar_one()

    def record_security_event(self, **fields: Unpack[AuditFields]) -> None:
        """Saved whether or not the request succeeds: use
        it for events recorded on the way to an error (login_failed,
        access_denied), which record() would lose with the rollback."""
        entry = self._entry(fields)

        async def _save(session: AsyncSession) -> None:
            session.add(entry)

        add_security_write(self.session, _save)
