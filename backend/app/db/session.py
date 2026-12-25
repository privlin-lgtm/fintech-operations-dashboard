import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import anyio
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings

settings = get_settings()

logger = logging.getLogger(__name__)

# Key in AsyncSession.info for queued security writes (see add_security_write).
_SECURITY_WRITES = "security_writes"

SecurityWrite = Callable[[AsyncSession], Awaitable[None]]


def add_security_write(session: AsyncSession, write: SecurityWrite) -> None:
    """Queue a write that must be saved whether or not the request succeeds.

    A login_failed and an access_denied audit row are recorded on the way to
    an exception, and session_scope rolls a failed request back, so a write
    made the normal way on those paths would vanish. A queued write runs once,
    in its own transaction after the request's commit or rollback. Only
    sessions opened through session_scope run the queue.
    """
    session.info.setdefault(_SECURITY_WRITES, []).append(write)


async def commit_before_error(session: AsyncSession) -> None:
    """Commit now, for a caller about to raise whose write must be saved while
    it still holds a row lock (a queued security write runs too late for that).

    Commits everything pending on the session and releases its locks, so use
    it only where nothing else has been written. Shielded so a client that
    hangs up can't stop the commit.
    """
    with anyio.CancelScope(shield=True):
        await session.commit()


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
    back if anything raises (except what commit_before_error already saved).
    Shared by get_db_session and the test client so tests exercise the same
    commit/rollback rules as the running app."""
    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            # BaseException so a cancelled request (client hung up) still
            # rolls back and still saves its security writes; the shield
            # stops the cancellation from interrupting that cleanup.
            with anyio.CancelScope(shield=True):
                await session.rollback()
                await _save_security_writes(session)
            raise
        await _save_security_writes(session)


async def _save_security_writes(session: AsyncSession) -> None:
    """Run the queued security writes in their own transaction, after the
    request's own commit or rollback, so neither can undo the other. Each
    write gets a savepoint: one failing write is logged and skipped without
    losing the rest, and nothing here replaces the request's own error."""
    writes: list[SecurityWrite] = session.info.pop(_SECURITY_WRITES, [])
    if not writes:
        return
    try:
        for write in writes:
            try:
                async with session.begin_nested():
                    await write(session)
            except Exception:
                logger.exception("Could not save a security write")
        await session.commit()
    except Exception:
        logger.exception("Could not commit security writes")
        with contextlib.suppress(Exception):
            await session.rollback()


async def get_db_session() -> AsyncIterator[AsyncSession]:
    async with session_scope(AsyncSessionLocal) as session:
        yield session
