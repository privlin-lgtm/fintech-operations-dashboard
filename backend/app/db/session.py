import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings

settings = get_settings()

logger = logging.getLogger(__name__)

# Key in AsyncSession.info for writes that must outlive a rolled-back request.
_KEEP_ON_ROLLBACK = "keep_on_rollback"

KeptWrite = Callable[[AsyncSession], Awaitable[None]]


def keep_on_rollback(session: AsyncSession, write: KeptWrite) -> None:
    """Register a write that must be persisted even if the request fails.

    A failed login, a lockout and an access_denied all end in an exception,
    and session_scope rolls the request back on an exception, so writes made
    the normal way on those paths vanish. Callers make the write as usual (so
    it commits with the request when nothing goes wrong) and also register it
    here; if the request rolls back, session_scope runs it again on a clean
    transaction and commits just that.
    """
    session.info.setdefault(_KEEP_ON_ROLLBACK, []).append(write)

engine: AsyncEngine = create_async_engine(
    str(settings.database_url),
    echo=settings.database_echo,
    pool_pre_ping=True,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


@asynccontextmanager
async def session_scope(
    session_factory: Callable[[], AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """One request = one unit of work: commit if the request succeeds, roll
    back if anything raises. Shared by get_db_session and the test client so
    tests exercise the same commit/rollback rules as the running app."""
    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            await _persist_kept_writes(session)
            raise


async def _persist_kept_writes(session: AsyncSession) -> None:
    writes: list[KeptWrite] = session.info.pop(_KEEP_ON_ROLLBACK, [])
    if not writes:
        return
    try:
        for write in writes:
            await write(session)
        await session.commit()
    except Exception:
        # Never let a failed security-event write replace the request's own
        # error; log it loudly instead.
        await session.rollback()
        logger.exception("Could not persist security events after a rolled-back request")


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    async with session_scope(AsyncSessionLocal) as session:
        yield session
