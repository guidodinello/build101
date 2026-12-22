"""The Post lifecycle: the one module that changes a Post's status and applies the Approval rule.

Allowed moves (ADR 0007 keeps the publisher behind the Owner's explicit approval):

    pending_approval -> approved -> publishing   ([Aprobar], then [Publicar ahora])
    pending_approval | approved -> publishing    (the Owner's words: a plain "subilo")
    publishing -> published | failed | publish_pending
    publish_pending -> published | failed | publish_unconfirmed   (the follow-up checks)
    pending_approval | approved -> discarded | replaced
    pending_approval | approved -> revising -> replaced   (a change was asked; the new one arrived)
    revising -> pending_approval | approved              (the new version failed: back as it was)
    discarded -> replaced                                ([Sí, otro] made another video)
    failed -> publishing   ([Reintentar])

Nothing else calls `PostStore.move`, the one write of a Post's status, and the publisher takes only
an `ApprovedPost`, which only this module mints. A move names the statuses it may start from and the
store checks them as it writes, so two concurrent approvals can't both start a publish.

The Approval inputs (`listed`, `offered`, `has_photos`) live here too, so the
chat asks "what may this message publish?" instead of computing it.
"""

import logging
from dataclasses import dataclass, field, replace
from typing import Any, Unpack

from app.conversation.approval import YES_EMOJI, Approval, Offer, decide, publish_offer
from app.conversation.photos import Photo

from .store import APPROVABLE, BUSY, InMemoryPosts, Post, PostChanges, PostStatus, PostStore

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
    _mint: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint is not _MINT:
            raise TypeError("an ApprovedPost comes from PostLifecycle.authorize_*")


class PostLifecycle:
    """Posts sent to the Owner, their state changes and the Approval inputs, per sender.

    Callers never touch the `PostStore` behind it, so where Posts are kept is not their concern.
    """

    def __init__(self, store: PostStore | None = None) -> None:
        self._store = store or InMemoryPosts()
        # Set when "subilo" met several pending posts: the ids of the numbered list the Owner was
        # shown, which the next turn may name by number.
        self._listed: dict[str, list[str]] = {}
        # The post the assistant's last message asked to publish, which a bare "sí" approves.
        self._offered: dict[str, Offer] = {}

    # Reading

    async def add(self, post: Post) -> None:
        await self._store.add(post)

    async def get(self, sender: str, post_id: str) -> Post | None:
        return await self._store.get(sender, post_id)

    async def all(self, sender: str) -> list[Post]:
        return await self._store.all(sender)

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
        return await self._store.move(sender, post_id, AWAITING, "approved")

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

    async def retire(self, sender: str, post_id: str) -> bool:
        """`replace` for the post a remake replaces, if it is still pending or being revised."""
        return (
            await self._store.move(sender, post_id, RETIRABLE, "replaced", before_revision=None)
            is not None
        )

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
        return ApprovedPost(post, APPROVABLE, _MINT)

    async def authorize_tap(self, sender: str, post_id: str) -> ApprovedPost | None:
        """[Publicar ahora]: the post was approved with [Aprobar], and that was the approval."""
        post = await self.get(sender, post_id)
        if post is None or post.status != "approved":
            return None
        return ApprovedPost(post, frozenset({"approved"}), _MINT)

    async def authorize_retry(self, sender: str, post_id: str) -> ApprovedPost | None:
        """[Reintentar] after a definite failure."""
        post = await self.get(sender, post_id)
        if post is None or post.status != "failed":
            return None
        return ApprovedPost(post, frozenset({"failed"}), _MINT)

    async def begin_publish(self, approved: ApprovedPost) -> Post | None:
        """Busy before the task starts, so a second "subilo" finds the post taken.

        None if the post's status changed since it was authorized: nothing may be published.
        """
        post = approved.post
        return await self._store.move(
            post.sender,
            post.id,
            approved.allowed,
            "publishing",
            publish_attempts=post.publish_attempts + 1,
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
        approval, listed = decide(
            words,
            pending,
            self._listed.get(sender),
            has_photos=attached or bool(photos_after(recent_photos, pending)),
            offered=self._offered.get(sender),
            revising=frozenset(post.id for post in posts if post.status == "revising"),
        )
        if listed:
            self._listed[sender] = listed
        else:
            self._listed.pop(sender, None)
        return approval

    async def note_reply(self, sender: str, text: str, post_id: str | None = None) -> None:
        """Remember which post the reply asked to publish, so the next "sí" approves it.

        `post_id` is the post an event was about; otherwise it is the only pending post.
        """
        pending = [post.id for post in await self.pending(sender)]
        target = post_id or (pending[0] if len(pending) == 1 else None)
        offer = publish_offer(text)
        if target in pending and offer != "none":
            self._offered[sender] = Offer(target, later=offer == "approve_later")
        else:
            self._offered.pop(sender, None)

    async def note_sent(self, sender: str, message_id: str) -> None:
        """Bind the publish question to the exact WhatsApp message that was delivered."""
        if offer := self._offered.get(sender):
            self._offered[sender] = replace(offer, message_id=message_id)

    async def reaction_approval(
        self,
        sender: str,
        emoji: str | None,
        target_message_id: str | None,
        recent_photos: list[Photo],
    ) -> Approval:
        """A yes reaction approves only the Post asked about in that exact delivered message."""
        offer = self._offered.get(sender)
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
        return Approval(post_id=offer.post_id)


def photos_after(photos: list[Photo], pending: list[Post]) -> list[Photo]:
    """The photos sent after every pending post: with them, "subilas" asks for a new post."""
    latest = max((post.created_at for post in pending), default=None)
    return [photo for photo in photos if latest is None or photo.received_at > latest]
