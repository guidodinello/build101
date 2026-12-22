"""Settles, at boot and then every few minutes, the Posts a dead process left halfway (#181)."""

import asyncio
import logging
from contextlib import suppress

from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.db.session import get_sessionmaker
from app.storage import get_storage

from .db_store import DbPosts

logger = logging.getLogger(__name__)

# Not only at boot: on a deploy the old process may die after the new one has started.
CHECK_EVERY_S = 300.0


class PostRecovery:
    def __init__(self, posts: DbPosts, every_s: float = CHECK_EVERY_S) -> None:
        self._posts = posts
        self._every_s = every_s
        self._stopping = asyncio.Event()

    async def at_boot(self) -> None:
        await self._check(at_boot=True)

    async def run(self) -> None:
        while not self._stopping.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), self._every_s)
                return
            await self._check(at_boot=False)

    def stop(self) -> None:
        self._stopping.set()

    async def _check(self, *, at_boot: bool) -> None:
        try:
            await self._posts.recover(at_boot=at_boot)
        except (SQLAlchemyError, OSError):
            # The next check tries again; the app must start without the database too.
            logger.warning("recovering interrupted posts failed", exc_info=True)


def build_post_recovery(settings: Settings) -> PostRecovery | None:
    """None where Posts live in memory: they die with the process, so none is left halfway."""
    if not (settings.database_url and settings.supabase_url and settings.supabase_service_role_key):
        return None
    return PostRecovery(DbPosts(get_sessionmaker(), get_storage()))
