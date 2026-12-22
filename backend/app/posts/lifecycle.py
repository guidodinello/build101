"""The Post lifecycle: the one module that changes a Post's status and applies the Approval rule.

Allowed moves (ADR 0007 keeps the publisher behind the Owner's explicit approval):

    generating -> pending_approval               (it reached the Owner)
    pending_approval -> approved -> publishing   ([Aprobar], then [Publicar ahora])
    pending_approval | approved -> publishing    (the Owner's words: a plain "subilo")
    publishing -> published | failed | publish_pending
    publish_pending -> published | failed | publish_unconfirmed   (the follow-up checks)
    pending_approval | approved -> discarded | replaced
    pending_approval | approved -> revising -> replaced   (a change was asked; the new one arrived)
    revising -> pending_approval | approved              (the new version failed: back as it was)
    discarded -> replaced                                ([Sí, otro] made another video)
    failed -> publishing   ([Reintentar])

Nothing else calls `PostStore.move` or `deliver`, the writes of a Post's status, and the publisher
takes only an `ApprovedPost`, which only this module mints. A move names the statuses it may start
from and the store checks them as it writes, so two concurrent approvals can't both start a
publish. The one exception is `DbPosts.recover`, which settles what a dead process left halfway.

The Approval inputs (`listed`, `offered`, `has_photos`) live here too, so the
chat asks "what may this message publish?" instead of computing it.
"""

import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Unpack

from app.conversation.approval import YES_EMOJI, Approval, Offer, decide, publish_offer
from app.conversation.photos import Photo, local_now

from .approval_context import (
    ApprovalContext,
    ApprovalContexts,
    InMemoryApprovalContexts,
    delivered,
)
from .store import (
    APPROVABLE,
    BUSY,
    ApprovalSource,
    InMemoryPosts,
    Post,
    PostChanges,
    PostStatus,
    PostStore,
)

logger = logging.getLogger(__name__)

_MINT = object()
AWAITING: frozenset[PostStatus] = frozenset({"pending_approval"})
REVISING: frozenset[PostStatus] = frozenset({"revising"})
DISCARDED: frozenset[PostStatus] = frozenset({"discarded"})
# What a newer version may stand in for.
RETIRABLE: frozenset[PostStatus] = APPROVABLE | REVISING


@dataclass(frozen=True, slots=True)
class ApprovedPost:
    """A Post the Owner approved, or one whose publish failed and may be retried (ADR 0007).

    `PostPublisher` starts a publish only from one of these. Only `PostLifecycle` builds them.
    """

    post: Post
    allowed: frozenset[PostStatus]  # the statuses this approval may start a publish from
    # Set when this message is the approval; None when it was given and stored before.
    source: ApprovalSource | None
    _mint: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint is not _MINT:
            raise TypeError("an ApprovedPost comes from PostLifecycle.authorize_*")


class PostLifecycle:
    """Posts sent to the Owner, their state changes and the Approval inputs, per sender.

    Callers never touch the `PostStore` behind it, so where Posts are kept is not their concern.
    """

    def __init__(
        self, store: PostStore | None = None, contexts: ApprovalContexts | None = None
    ) -> None:
        self._store = store or InMemoryPosts()
        # What the Owner was last shown or asked, which decides what "sí" or "la segunda" means.
        self._contexts = contexts or InMemoryApprovalContexts()
        # The posts arriving right now, as (sender, post id). In memory: a restart cuts that send
        # off too.
        self._arriving: set[tuple[str, str]] = set()

    # Reading

    async def add(self, post: Post) -> None:
        await self._store.add(post)

    async def get(self, sender: str, post_id: str) -> Post | None:
        return await self._store.get(sender, post_id)

    async def all(self, sender: str) -> list[Post]:
        return await self._store.all(sender)

    async def images(self, post: Post) -> list[bytes]:
        return await self._store.images(post)

    async def photos(self, post: Post) -> list[Photo]:
        """The photos the post was made from, for another version of it."""
        return await self._store.photos(post)

    async def pending(self, sender: str) -> list[Post]:
        """The posts "subilo" can publish, oldest first: the numbering the Owner sees."""
        return [post for post in await self._store.all(sender) if post.status in APPROVABLE]

    async def revising(self, sender: str, post_id: str) -> bool:
        """Whether the post's new version is being made, so nothing may approve it."""
        post = await self.get(sender, post_id)
        return post is not None and post.status == "revising"

    def awaiting_approval(self, post: Post) -> bool:
        """Still as the Owner first saw it: not approved, discarded, replaced or published."""
        return post.status == "pending_approval"

    async def approvable_post(self, sender: str, post_id: str) -> Post | dict[str, Any]:
        """The post a revision or a video may start from, or the error to give the model."""
        post = await self.get(sender, post_id)
        if post is None:
            return {"error": "unknown_post"}
        if post.status == "revising":
            return {"error": "revision_in_progress"}
        if post.status not in APPROVABLE:
            return {"error": "post_not_pending", "status": post.status}
        return post

    # Buttons: each returns the post the tap applies to, or None for a stale button

    async def approve(self, sender: str, post_id: str) -> Post | None:
        """[Aprobar]: the tap is the approval, and only of a post still waiting for it."""
        return await self._store.move(
            sender,
            post_id,
            AWAITING,
            "approved",
            approved_at=datetime.now(UTC),
            approval_source="button",
        )

    async def discard(self, sender: str, post_id: str) -> Post | None:
        return await self._store.move(sender, post_id, APPROVABLE, "discarded")

    async def pending_post(self, sender: str, post_id: str) -> Post | None:
        """The post if it can still be approved, changed or discarded."""
        post = await self.get(sender, post_id)
        return post if post is not None and post.status in APPROVABLE else None

    async def discarded_post(self, sender: str, post_id: str) -> Post | None:
        """The post if the Owner discarded it ([Sí, otro] makes another from the same request)."""
        post = await self.get(sender, post_id)
        return post if post is not None and post.status == "discarded" else None

    async def replace(self, post: Post) -> None:
        """Retire a post a newer one stands in for: no longer approvable."""
        await self._store.move(
            post.sender, post.id, RETIRABLE | DISCARDED, "replaced", before_revision=None
        )

    async def deliver(self, sender: str, post_id: str, replaces: str | None = None) -> bool:
        """The post reached the Owner, so it may be approved; the one it `replaces` no longer may.

        False if there was nothing to replace, or it was no longer pending or being revised.
        """
        return await self._store.deliver(sender, post_id, replaces, RETIRABLE)

    async def drop(self, sender: str, post_id: str) -> None:
        """The post didn't reach the Owner: nothing may list it or approve it."""
        await self._store.drop(sender, post_id)

    async def begin_revision(self, sender: str, post_id: str) -> bool:
        """Lock a pending post while its new version is made: no path may approve it (BUG-3).

        False if it was no longer pending, so nothing is locked.
        """
        # One move per status, in the order a post goes through them: the one that succeeds is
        # what a failed revision gives back, and an [Aprobar] in between is caught by the second.
        statuses: tuple[PostStatus, ...] = ("pending_approval", "approved")
        for before in statuses:
            locked = await self._store.move(
                sender, post_id, frozenset({before}), "revising", before_revision=before
            )
            if locked is not None:
                return True
        return False

    async def cancel_revision(self, sender: str, post_id: str) -> bool:
        """The new version failed: the post gets back its status. False if it wasn't locked."""
        post = await self.get(sender, post_id)
        if post is None or post.before_revision is None:
            return False
        restored = await self._store.move(
            sender,
            post_id,
            REVISING,
            post.before_revision,
            before_revision=None,
        )
        return restored is not None

    # Publishing: the publisher takes an ApprovedPost and reports how it ended

    async def authorize_text(
        self, sender: str, post_id: str, approval: Approval
    ) -> ApprovedPost | dict[str, Any]:
        """The Owner's words approved `post_id`: this turn's `Approval` names it (ADR 0007)."""
        post = await self.get(sender, post_id)
        if post is None:
            return {"error": "unknown_post"}
        if post.status == "revising":
            return {"error": "revision_in_progress"}
        if post.status not in APPROVABLE:
            return {"error": "post_not_pending", "status": post.status}
        if approval.post_id != post.id:
            result: dict[str, Any] = {"error": approval.reason}
            if approval.pending:
                result["pending"] = approval.pending
            return result
        return ApprovedPost(post, APPROVABLE, approval.source, _MINT)

    async def authorize_tap(self, sender: str, post_id: str) -> ApprovedPost | None:
        """[Publicar ahora]: the post was approved with [Aprobar], and that was the approval."""
        post = await self.get(sender, post_id)
        if post is None or post.status != "approved":
            return None
        return ApprovedPost(post, frozenset({"approved"}), None, _MINT)

    async def authorize_retry(self, sender: str, post_id: str) -> ApprovedPost | None:
        """[Reintentar] after a definite failure."""
        post = await self.get(sender, post_id)
        if post is None or post.status != "failed":
            return None
        return ApprovedPost(post, frozenset({"failed"}), None, _MINT)

    async def begin_publish(self, approved: ApprovedPost) -> Post | None:
        """Busy before the task starts, so a second "subilo" finds the post taken.

        None if the post's status changed since it was authorized: nothing may be published.
        """
        post = approved.post
        approval: PostChanges = {}
        if approved.source is not None:
            approval = {"approved_at": datetime.now(UTC), "approval_source": approved.source}
        # With the status, before the provider is called: no publish without its Approval on record
        return await self._store.move(
            post.sender, post.id, approved.allowed, "publishing", count_attempt=True, **approval
        )

    async def published(
        self, post: Post, permalink: str | None, external_post_id: str | None
    ) -> None:
        await self._end_publish(
            post, "published", permalink=permalink, external_post_id=external_post_id
        )

    async def failed(self, post: Post) -> None:
        await self._end_publish(post, "failed")

    async def publish_pending(self, post: Post, external_post_id: str | None) -> None:
        """Not final or not known: the post may be live, so no failure and no re-publish."""
        await self._end_publish(post, "publish_pending", external_post_id=external_post_id)

    async def awaiting_outcome(self, post: Post) -> Post | None:
        """The post as it is now while nobody knows if it is live, which the follow-up checks
        resolve; None once that is settled."""
        current = await self.get(post.sender, post.id)
        return current if current is not None and current.status == "publish_pending" else None

    async def unconfirmed(self, post: Post) -> None:
        """The follow-up ran out with no final answer: never republished, no longer on its way."""
        await self._end_publish(post, "publish_unconfirmed")

    async def _end_publish(
        self, post: Post, to: PostStatus, **changes: Unpack[PostChanges]
    ) -> None:
        if await self._store.move(post.sender, post.id, BUSY, to, **changes) is None:
            logger.error("post %s was not publishing, so it is not marked %s", post.id, to)

    # Approval inputs

    async def approval_for(
        self, sender: str, words: str, *, attached: bool, recent_photos: list[Photo]
    ) -> Approval:
        """What this turn's message allows `approve_post` to publish, computed in code (ADR 0007).

        Photos came with it, or arrived after the pending posts: the Owner is asking for a post,
        not approving one.
        """
        posts = await self._store.all(sender)
        pending = [post for post in posts if post.status in APPROVABLE]
        context = await self._contexts.get(sender)
        approval, listed = decide(
            words,
            pending,
            context.listed,
            has_photos=attached or bool(photos_after(recent_photos, pending)),
            offered=context.offered,
            revising=frozenset(post.id for post in posts if post.status == "revising"),
            arriving=any(to == sender for to, _ in self._arriving),
            incomplete=after_incomplete(context, pending),
        )
        await self._save(sender, context, replace(context, listed=tuple(listed or ())))
        return approval

    async def note_reply(self, sender: str, text: str, post_id: str | None = None) -> None:
        """Remember which post the reply asked to publish, so the next "sí" approves it.

        `post_id` is the post the reply is about; otherwise it is the only pending post, unless
        the question may be about a newer one that arrived incomplete.
        """
        posts = await self.pending(sender)
        pending = [post.id for post in posts]
        context = await self._contexts.get(sender)
        target = post_id
        if target is None and len(posts) == 1 and not after_incomplete(context, posts):
            target = posts[0].id
        offer = publish_offer(text)
        offered = None
        if target in pending and offer != "none":
            offered = Offer(target, later=offer == "approve_later")
        incomplete_at = None if offered else context.incomplete_at
        await self._save(
            sender, context, replace(context, offered=offered, incomplete_at=incomplete_at)
        )

    async def note_incomplete(self, sender: str) -> None:
        """Part of a post reached the Owner: "subilo" may mean that one, which can't be approved,
        so no older post is approved by it until a reply asks about that post."""
        context = await self._contexts.get(sender)
        await self._save(sender, context, ApprovalContext(incomplete_at=local_now()))

    def begin_arriving(self, sender: str, post_id: str) -> None:
        """A post's images start going out: until the Owner is told about it, their "subilo" may
        mean a post that can't be approved yet."""
        self._arriving.add((sender, post_id))

    def end_arriving(self, sender: str, post_id: str) -> None:
        self._arriving.discard((sender, post_id))

    async def note_sent(self, sender: str, message_id: str) -> None:
        """Bind the publish question to the exact WhatsApp message that was delivered."""
        context = await self._contexts.get(sender)
        await self._save(sender, context, delivered(context, message_id))

    async def _save(self, sender: str, before: ApprovalContext, after: ApprovalContext) -> None:
        if after != before:
            await self._contexts.save(sender, after)

    async def reaction_approval(
        self,
        sender: str,
        emoji: str | None,
        target_message_id: str | None,
        recent_photos: list[Photo],
    ) -> Approval:
        """A yes reaction approves only the Post asked about in that exact delivered message."""
        offer = (await self._contexts.get(sender)).offered
        if (
            offer is None
            or emoji not in YES_EMOJI
            or not target_message_id
            or target_message_id != offer.message_id
        ):
            return Approval()
        if offer.later:
            # Same answer as a typed "sí" to "¿Lo subo mañana?": scheduling isn't built.
            return Approval(reason="scheduling_not_available")
        if await self.revising(sender, offer.post_id):
            # Same answer as a typed "sí" while its new version is being made.
            return Approval(reason="revision_in_progress")
        pending = await self.pending(sender)
        if offer.post_id not in {post.id for post in pending} or photos_after(
            recent_photos, pending
        ):
            return Approval()
        return Approval(post_id=offer.post_id, source="reaction")


def after_incomplete(context: ApprovalContext, pending: list[Post]) -> bool:
    """A post arrived incomplete after every pending one, and the Owner wasn't asked since."""
    return context.incomplete_at is not None and all(
        post.created_at <= context.incomplete_at for post in pending
    )


def photos_after(photos: list[Photo], pending: list[Post]) -> list[Photo]:
    """The photos sent after every pending post: with them, "subilas" asks for a new post."""
    latest = max((post.created_at for post in pending), default=None)
    return [photo for photo in photos if latest is None or photo.received_at > latest]
