"""What the Owner's next "sí" or "la segunda" means, kept between turns (ADR 0007, ADR 0038)."""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol, override

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.conversation.approval import Offer
from app.db.models import Business


@dataclass(frozen=True, slots=True)
class ApprovalContext:
    # The ids of the numbered list the Owner was shown when "subilo" met several pending posts,
    # which the next turn may name by number.
    listed: tuple[str, ...] = ()
    # The post the assistant's last message asked to publish, which a bare "sí" approves.
    offered: Offer | None = None
    # When a post arrived incomplete, until the Owner is asked about an older one: "subilo" may
    # mean the incomplete one, so it doesn't approve a post that was already there by then.
    incomplete_at: datetime | None = None


class ApprovalContexts(Protocol):
    async def get(self, sender: str) -> ApprovalContext: ...

    async def save(self, sender: str, context: ApprovalContext) -> None: ...


class InMemoryApprovalContexts(ApprovalContexts):
    """Lost on restart (local runs without a database, tests)."""

    def __init__(self) -> None:
        self._contexts: dict[str, ApprovalContext] = {}

    @override
    async def get(self, sender: str) -> ApprovalContext:
        return self._contexts.get(sender, ApprovalContext())

    @override
    async def save(self, sender: str, context: ApprovalContext) -> None:
        self._contexts[sender] = context


class DbApprovalContexts(ApprovalContexts):
    """In `businesses.approval_context`, so a "sí" after a deploy still answers "¿Lo subo?"."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    @override
    async def get(self, sender: str) -> ApprovalContext:
        async with self._sessions() as db:
            stored = await db.scalar(
                select(Business.approval_context).where(Business.owner_phone == sender)
            )
        return _from_json(stored) if stored else ApprovalContext()

    @override
    async def save(self, sender: str, context: ApprovalContext) -> None:
        async with self._sessions() as db:
            await db.execute(
                update(Business)
                .where(Business.owner_phone == sender)
                .values(approval_context=_to_json(context))
            )
            await db.commit()


def delivered(context: ApprovalContext, message_id: str) -> ApprovalContext:
    """The context with its publish question bound to the WhatsApp message that carried it."""
    if context.offered is None:
        return context
    return replace(context, offered=replace(context.offered, message_id=message_id))


def _to_json(context: ApprovalContext) -> dict[str, Any]:
    offered = context.offered
    return {
        "listed": list(context.listed),
        "offered": offered
        and {
            "post_id": offered.post_id,
            "later": offered.later,
            "message_id": offered.message_id,
        },
        "incomplete_at": context.incomplete_at and context.incomplete_at.isoformat(),
    }


def _from_json(stored: dict[str, Any]) -> ApprovalContext:
    offered = stored.get("offered")
    incomplete_at = stored.get("incomplete_at")
    return ApprovalContext(
        tuple(stored.get("listed") or ()),
        Offer(**offered) if offered else None,
        datetime.fromisoformat(incomplete_at) if incomplete_at else None,
    )
