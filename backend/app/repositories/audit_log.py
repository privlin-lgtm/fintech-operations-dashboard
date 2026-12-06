from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import keep_on_rollback
from app.models.audit_log import AuditLog
from app.repositories.base import BaseRepository


class AuditLogRepository(BaseRepository[AuditLog]):
    model = AuditLog

    def __init__(self, session: AsyncSession, *, ip_address: str | None = None) -> None:
        super().__init__(session)
        # Captured once per request (see core/dependencies.get_audit_log_repository)
        # so every record() call in a request gets it without threading a
        # Request object through every service method.
        self.ip_address = ip_address

    async def record(
        self,
        *,
        actor_id: UUID | None,
        action: str,
        resource_type: str,
        resource_id: UUID,
        metadata: dict[str, Any] | None = None,
        ip_address: str | None = None,
    ) -> AuditLog:
        entry = AuditLog(
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            log_metadata=metadata or {},
            ip_address=ip_address or self.ip_address,
        )
        return await self.add(entry)

    async def record_security_event(
        self,
        *,
        actor_id: UUID | None,
        action: str,
        resource_type: str,
        resource_id: UUID,
        metadata: dict[str, Any] | None = None,
    ) -> AuditLog:
        """record(), but the row survives the request rolling back. Use it for
        events written on the way to an error (login_failed, access_denied),
        which are exactly the ones a plain record() would lose."""
        fields: dict[str, Any] = {
            "actor_id": actor_id,
            "action": action,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "metadata": metadata,
            "ip_address": self.ip_address,
        }

        async def _write_again(session: AsyncSession) -> None:
            await AuditLogRepository(session).record(**fields)

        keep_on_rollback(self.session, _write_again)
        return await self.record(**fields)
