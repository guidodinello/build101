import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.background import BackgroundWork
from app.channels.base import ChannelPort
from app.channels.inbound import mask
from app.conversation.approval import Approval
from app.conversation.events import (
    Event,
    Notify,
    Published,
    PublishFailed,
    PublishPending,
    PublishUnconfirmed,
)
from app.media.public import PublicImages, PublicVideos
from app.publishing.base import (
    PublisherError,
    PublisherPort,
    PublishInProgress,
    PublishMedia,
    PublishResult,
    PublishRetryable,
)

from .lifecycle import ApprovedPost, PostLifecycle
from .shared_account import SharedAccountGuard
from .store import Post

logger = logging.getLogger(__name__)

# The first attempt, one retry after a timeout/5xx, and one wait for a request still in flight.
MAX_PUBLISH_ATTEMPTS = 3
DEFAULT_RETRY_AFTER_S = 5.0
MAX_RETRY_AFTER_S = 30.0
# A publish still processing is checked again after each of these waits (about 2 h in all), then
# the Owner is asked to look at their account. Zernio replays a key's post for 24 h, so asking
# again with the same key, for a post it never gave an id for, can't publish it twice.
FOLLOW_UP_WAITS_S = (60.0, 180.0, 600.0, 1800.0, 3600.0)

Sleep = Callable[[float], Awaitable[None]]


class ApprovePostArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    post_id: str = Field(min_length=1)
    next: Literal["publish_now"]


class PostPublisher:
    """`approve_post`: guards in code, then a background publish.

    The Owner's explicit approval is computed from their message (`approval.decide`), never by
    the model: only the post named by this turn's `Approval` can be published. The publish runs on
    `BackgroundWork`; scheduling it durably is T30.
    """

    def __init__(
        self,
        publisher: PublisherPort,
        posts: PostLifecycle,
        images: PublicImages,
        public_base_url: str,
        account_id: str | None,
        sleep: Sleep = asyncio.sleep,
        *,
        background: BackgroundWork,
        videos: PublicVideos,
        shared_account: SharedAccountGuard | None = None,
    ) -> None:
        self._publisher = publisher
        self._posts = posts
        self._images = images
        self._videos = videos
        self._public_base_url = public_base_url.rstrip("/")
        self._account_id = account_id
        self._sleep = sleep
        self._background = background
        self._shared_account = shared_account
        self._following: set[tuple[str, str]] = set()  # (sender, post id) being followed up

    async def approve(
        self,
        sender: str,
        arguments: dict[str, Any],
        approval: Approval,
        channel: ChannelPort,
        notify: Notify,
    ) -> dict[str, Any]:
        """Check the guards and start the publish; the result goes back to the model."""
        try:
            args = ApprovePostArgs.model_validate(arguments)
        except ValidationError as exc:
            return {"error": "invalid_arguments", "detail": str(exc)}
        approved = await self._posts.authorize_text(sender, args.post_id, approval)
        if isinstance(approved, dict):
            return approved
        return await self._start(approved, channel, notify)

    async def publish_approved(
        self, sender: str, post_id: str, channel: ChannelPort, notify: Notify
    ) -> dict[str, Any]:
        """[Publicar ahora]: the tap is the Owner's explicit approval (ADR 0007)."""
        approved = await self._posts.authorize_tap(sender, post_id)
        if approved is None and await self._posts.revising(sender, post_id):
            return {"error": "revision_in_progress"}
        if approved is None:
            return {"error": "post_not_approved"}
        return await self._start(approved, channel, notify)

    async def retry(
        self, sender: str, post_id: str, channel: ChannelPort, notify: Notify
    ) -> dict[str, Any]:
        """[Reintentar] after a definite failure, under a new idempotency key."""
        approved = await self._posts.authorize_retry(sender, post_id)
        if approved is None:
            return {"error": "post_not_failed"}
        return await self._start(approved, channel, notify)

    async def _start(
        self, approved: ApprovedPost, channel: ChannelPort, notify: Notify
    ) -> dict[str, Any]:
        account_id = self._account_id
        if account_id is None:
            logger.warning("cannot publish post %s: ZERNIO_ACCOUNT_ID is not set", approved.post.id)
            return {"error": "need_ig"}
        if self._shared_account and not self._shared_account.allows(approved.post.sender):
            logger.warning(
                "cannot publish post %s: %s is not the Owner of the shared account (ADR 0024)",
                approved.post.id,
                mask(approved.post.sender),
            )
            return {"error": "need_ig"}
        post = await self._posts.begin_publish(approved)
        if post is None:  # another approval of it got there first
            return {"error": "post_not_pending"}
        self._background.start(
            self._publish(post, account_id, channel, notify),
            f"publish {post.id} for {mask(post.sender)}",
        )
        return {"post_id": post.id, "status": "publishing"}

    async def _publish(
        self, post: Post, account_id: str, channel: ChannelPort, notify: Notify
    ) -> None:
        try:
            result = await self._attempt(post, account_id)
        except Exception:
            # The task's boundary: nobody awaits it, so log and tell the Owner.
            logger.exception("publishing post %s failed for %s", post.id, mask(post.sender))
            result = PublishResult(status="failed", error="unexpected error")
        await self._finish(post, result, channel, notify)
        try:
            pending = await self._posts.awaiting_outcome(post)
        except SQLAlchemyError:
            logger.exception("post %s: can't tell if it needs a follow-up", post.id)
            return
        if pending:
            self._start_follow_up(pending, account_id, channel, notify)

    def _start_follow_up(
        self, post: Post, account_id: str, channel: ChannelPort, notify: Notify
    ) -> None:
        """One follow-up per Post: it lives as long as the in-memory Post does (BUG-10)."""
        key = (post.sender, post.id)
        if key in self._following:
            return
        self._following.add(key)
        self._background.start(
            self._follow_up(post, account_id, channel, notify),
            f"follow up publish {post.id} for {mask(post.sender)}",
        )

    async def _follow_up(
        self, post: Post, account_id: str, channel: ChannelPort, notify: Notify
    ) -> None:
        """Ask the provider again at growing intervals until the outcome is final.

        A check that errors is tried again at the next interval and never reports a failure.
        A post the provider never gave an id for is asked for with its own idempotency key, which
        replays the original post instead of publishing another. A post the provider reported
        live but whose permalink never came back ends published without a link, not unconfirmed.
        """
        live: PublishResult | None = None
        try:
            for check, wait_s in enumerate(FOLLOW_UP_WAITS_S, start=1):
                await self._sleep(wait_s)
                try:
                    current = await self._posts.awaiting_outcome(post)
                    if current is None:
                        return
                    post = current
                    result = await self._check(post, account_id)
                except Exception as exc:
                    logger.warning("follow-up %d of post %s failed: %s", check, post.id, exc)
                    continue
                if result.status in ("published", "failed"):
                    logger.info("follow-up %d of post %s: %s", check, post.id, result.status)
                    await self._finish(post, result, channel, notify)
                    return
                if result.live:
                    live = result
                if result.external_post_id:
                    await self._record(
                        post, self._posts.publish_pending(post, result.external_post_id)
                    )
            if live is not None:
                logger.info("post %s live, but no permalink after the last follow-up", post.id)
                published = PublishResult(
                    status="published", external_post_id=live.external_post_id
                )
                await self._finish(post, published, channel, notify)
                return
            logger.warning("post %s still unconfirmed after the last follow-up", post.id)
            await self._record(post, self._posts.unconfirmed(post))
            await notify(post.sender, PublishUnconfirmed(post.id), channel)
        finally:
            self._following.discard((post.sender, post.id))

    async def _check(self, post: Post, account_id: str) -> PublishResult:
        # Every check, not only a replay: Instagram may still fetch the media while it processes.
        self._serve(post)
        if post.external_post_id:
            return await self._publisher.status(post.external_post_id)
        return await self._publisher.publish(
            account_id, post.caption, self._media(post), idempotency_key=post.idempotency_key
        )

    def _serve(self, post: Post) -> None:
        """Keep the media served, however many images came after it: Instagram fetches it."""
        for image in post.images:
            if image.data is not None:  # else `/media` reads it from storage
                self._images.keep(image.path, image.data)
        if post.video is not None:
            self._videos.keep(post.video.path, post.video.data)

    def _media(self, post: Post) -> PublishMedia:
        if post.video is not None:
            return PublishMedia(
                format="reel",
                url=self._public_base_url + post.video.path,
                cover_offset_ms=post.video_cover_offset_ms,
                ai_generated=True,  # every Post.video is a Veo clip (ADR 0033): Instagram labels it
            )
        urls = [self._public_base_url + image.path for image in post.images]
        alt_texts = _alt_texts(post)
        ai_generated = post.style == "design"  # AI-made scenes: Instagram labels it (ADR 0037)
        if post.format == "image":
            return PublishMedia(
                format="image", url=urls[0], alt_texts=alt_texts, ai_generated=ai_generated
            )
        return PublishMedia(
            format="carousel", urls=urls, alt_texts=alt_texts, ai_generated=ai_generated
        )

    async def _attempt(self, post: Post, account_id: str) -> PublishResult:
        """Publish with the same idempotency key every time, so a retry can't post twice.

        Only a definite failure comes back as `failed`. When the outcome stays unknown (timeouts,
        5xx, a request still in flight) the post may be live, so that is `pending`.
        """
        media = self._media(post)
        uncertain: PublisherError | None = None
        retried = False
        for attempt in range(1, MAX_PUBLISH_ATTEMPTS + 1):
            self._serve(post)
            try:
                return await self._publisher.publish(
                    account_id, post.caption, media, idempotency_key=post.idempotency_key
                )
            except PublishInProgress as exc:
                uncertain = exc
                wait_s = min(exc.retry_after_s or DEFAULT_RETRY_AFTER_S, MAX_RETRY_AFTER_S)
                logger.info(
                    "post %s in flight (attempt %d), waiting %.0fs", post.id, attempt, wait_s
                )
                await self._sleep(wait_s)
            except PublishRetryable as exc:
                uncertain = exc
                logger.warning("post %s outcome unknown (attempt %d): %s", post.id, attempt, exc)
                if retried:
                    break
                retried = True
            except (PublisherError, ValueError) as exc:
                logger.warning("post %s was not published: %s", post.id, exc)
                return PublishResult(status="failed", error=str(exc))
        return PublishResult(status="pending", error=str(uncertain))

    async def _finish(
        self, post: Post, result: PublishResult, channel: ChannelPort, notify: Notify
    ) -> None:
        event: Event
        match result.status:
            case "published":
                await self._record(
                    post,
                    self._posts.published(post, result.permalink, result.external_post_id),
                )
                event = Published(post.id, result.permalink)
            case "failed":
                await self._record(post, self._posts.failed(post))
                event = PublishFailed(post.id)
            case _:  # pending (or scheduled): it may be live, so no failure and no re-publish
                await self._record(post, self._posts.publish_pending(post, result.external_post_id))
                event = PublishPending(post.id)
        logger.info("post %s: %s (%s)", post.id, result.status, result.error or "ok")
        # The chat handler takes the sender's lock, so the Owner reads "lo subo" first and the
        # note lands after the turn that started this publish.
        await notify(post.sender, event, channel)

    async def _record(self, post: Post, change: Awaitable[None]) -> None:
        """Store an outcome. If the database fails the Owner still hears what happened, and the
        post stays busy: `DbPosts.recover` makes it `publish_pending`, never publishable again."""
        try:
            await change
        except SQLAlchemyError:
            logger.exception("the outcome of post %s was not stored", post.id)


def _alt_texts(post: Post) -> list[str]:
    """A design's text lives in its pixels, so each Slide's headline is its alt text.

    Photos as they are have no headlines: Instagram describes those itself.
    """
    if len(post.headlines) != len(post.images):
        return []
    if len(post.images) == 1:
        return list(post.headlines)
    return [f"Diapositiva {n}: {headline}" for n, headline in enumerate(post.headlines, start=1)]
