import asyncio
import logging
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.schemas import BrandBrain
from app.background import BackgroundWork
from app.carousel.generator import CarouselGenerator, keep_generated
from app.carousel.schemas import MAX_SLIDES, MIN_SLIDES, CarouselBrief, CarouselCopy
from app.channels.base import ChannelError, ChannelPort
from app.channels.inbound import mask
from app.conversation.events import Event, Notify, PostFailed, PostFailure, PostSent
from app.conversation.outbound import WHATSAPP_CAPTION_MAX
from app.conversation.photos import InMemoryPhotos, Photo, local_now
from app.copy import messages_es
from app.db.session import DB_ERRORS
from app.imagegen.base import ImageGenError, ImageGenPort
from app.knowledge.base import BusinessKnowledge, CatalogItem, Knowledge
from app.llm.client import LLMError
from app.llm.ledger import scoped
from app.media.images import UnreadableImage, add_logo, decode, to_post_image
from app.media.public import PublicImages
from app.rendering.base import RenderedSlide, RendererError, RendererPort
from app.rendering.slides import render_slides

from .critic import DesignCritic, Revision, changed, revise
from .drafts import PostDrafter, PreviousPost
from .lifecycle import PostLifecycle
from .store import Post, PostDesign, PostImage, PostStatus

logger = logging.getLogger(__name__)

# Instagram rejects a caption over this, hashtags included (Graph API error 2207010).
INSTAGRAM_CAPTION_LIMIT = 2200
# Everything before sending (knowledge, copy, scenes, render, waiting for an image slot) must fit
# in this; past it the Post fails and the Owner can ask again (BUG-13)
POST_DEADLINE_S = 240.0
# Kept free at the end of the deadline to render and review: a failed Slide isn't tried again then
AFTER_SCENES_S = 60.0
SEND_RETRY_PAUSE_S = 1.0


class CreatePostArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brief: str = Field(min_length=1)
    asset_ids: list[str] = Field(default_factory=list, max_length=MAX_SLIDES)
    style: Literal["photos", "design"]
    slide_count: int | None = Field(default=None, ge=MIN_SLIDES, le=MAX_SLIDES)
    with_logo: bool = False
    replaces: str | None = None


class RevisePostArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    post_id: str = Field(min_length=1)
    change: str = Field(min_length=1)
    part: Literal["caption", "images"]


@dataclass(frozen=True, slots=True)
class RenderedPost:
    images: list[bytes]
    text: str  # caption + hashtags, as the Owner receives it
    headlines: list[str]  # one per slide of a design; empty for photos as they are
    style_prompt: str | None = None  # a design's shared look, kept by its revisions
    design: PostDesign | None = None  # what a new design was rendered from
    # The Slides that couldn't be made: their number and headline as they were planned
    missing: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Remake:
    """What a remake keeps from the post it replaces."""

    previous: PreviousPost
    images: list[bytes] | None = None  # set when only the caption changes


RECENT_CAPTIONS = 3
# Texts the feed won't show: a Post being revised is about to be replaced by the new version.
SKIPPED_FOR_VARIETY: frozenset[PostStatus] = frozenset(
    {"discarded", "failed", "replaced", "revising"}
)


class PostMaker:
    """`create_post` before the database: guards per sender, then a background generation.

    The result is an event (`PostSent` / `PostFailed`) for the orchestrator, which writes the
    message and keeps the note in the history, so the model knows what was sent
    ("cambiale el título"). The generation runs on `BackgroundWork`, and the guards stay in memory
    like the Posts they protect: both move to the database together (T19).
    """

    def __init__(
        self,
        drafter: PostDrafter,
        image_gen: ImageGenPort,
        renderer: RendererPort,
        photos: InMemoryPhotos,
        images: PublicImages,
        posts: PostLifecycle,
        public_base_url: str,
        max_posts_per_day: int,
        knowledge: Knowledge | None = None,
        now: Callable[[], datetime] = local_now,
        critic: DesignCritic | None = None,
        *,
        background: BackgroundWork,
        deadline_s: float = POST_DEADLINE_S,
        send_retry_pause_s: float = SEND_RETRY_PAUSE_S,
    ) -> None:
        self._drafter = drafter
        self._image_gen = image_gen
        self._renderer = renderer
        self._photos = photos
        self._images = images
        self._posts = posts
        self._public_base_url = public_base_url.rstrip("/")
        self._max_posts_per_day = max_posts_per_day
        self._knowledge = knowledge
        self._now = now
        self._critic = critic
        self._generating: set[str] = set()
        self._designs_today: dict[str, tuple[date, int]] = {}
        self._background = background
        self._deadline_s = deadline_s
        self._send_retry_pause_s = send_retry_pause_s

    async def create_post(
        self, sender: str, arguments: dict[str, Any], channel: ChannelPort, notify: Notify
    ) -> dict[str, Any]:
        """Check the guards and start the generation; the result goes back to the model."""
        try:
            args = CreatePostArgs.model_validate(arguments)
        except ValidationError as exc:
            return {"error": "invalid_arguments", "detail": str(exc)}
        photos, unknown = self._photos.find(sender, args.asset_ids)
        if unknown:
            return {"error": "unknown_asset", "asset_ids": unknown}
        if not photos:
            return {"error": "no_photos"}
        old = await self._posts.get(sender, args.replaces) if args.replaces else None
        remake = Remake(previous_post(old, change=None)) if old else None
        return await self._start(sender, args, photos, channel, notify, remake)

    async def revise_post(
        self, sender: str, arguments: dict[str, Any], channel: ChannelPort, notify: Notify
    ) -> dict[str, Any]:
        """Remake a sent post with one change, keeping the rest; a caption change keeps the
        images, so it generates nothing."""
        try:
            args = RevisePostArgs.model_validate(arguments)
        except ValidationError as exc:
            return {"error": "invalid_arguments", "detail": str(exc)}
        old = await self._posts.approvable_post(sender, args.post_id)
        if isinstance(old, dict):
            return old
        if old.video is not None:
            # A caption-only remake would drop the clip; another take is a new `create_video`.
            return {"error": "video_post"}
        if args.part == "images" and old.style == "photos":
            return {"error": "photos_as_they_are"}
        photos = await self._posts.photos(old)
        kept = await self._posts.images(old) if args.part == "caption" else None
        if not photos and kept is None:
            return {"error": "no_photos"}
        create = CreatePostArgs(
            brief=f"{old.brief}\nCambio: {args.change}",
            asset_ids=[photo.id for photo in photos],
            style=old.style,
            slide_count=old.slide_count,
            with_logo=old.with_logo,
            replaces=old.id,
        )
        remake = Remake(previous_post(old, change=args.change), kept)
        return await self._start(sender, create, photos, channel, notify, remake, needs_lock=True)

    async def remake(self, post: Post, channel: ChannelPort, notify: Notify) -> dict[str, Any]:
        """Another post from the same request as `post` ([Sí, otro] after [Descartar])."""
        photos = await self._posts.photos(post)
        if not photos:
            return {"error": "no_photos"}
        args = CreatePostArgs(
            brief=post.brief,
            asset_ids=[photo.id for photo in photos],
            style=post.style,
            slide_count=post.slide_count,
            with_logo=post.with_logo,
        )
        return await self._start(post.sender, args, photos, channel, notify)

    async def _start(
        self,
        sender: str,
        args: CreatePostArgs,
        photos: list[Photo],
        channel: ChannelPort,
        notify: Notify,
        remake: Remake | None = None,
        *,
        needs_lock: bool = False,
    ) -> dict[str, Any]:
        """`needs_lock`: start only if the post it replaces is still pending (a revision)."""
        if sender in self._generating:
            return {"error": "generation_in_progress"}
        keeps_images = remake is not None and remake.images is not None
        # Kept images already carry the logo.
        logo = self._photos.logo(sender) if args.with_logo and not keeps_images else None
        if args.with_logo and not keeps_images and logo is None:
            return {"error": "no_logo"}
        # Only a design generates images, which is what the daily limit caps.
        generates = args.style == "design" and not keeps_images
        today = self._now().date()
        day, started = self._designs_today.get(sender, (today, 0))
        designs_today = started if day == today else 0
        if generates and designs_today >= self._max_posts_per_day:
            return {"error": "daily_limit"}

        # Taken before the first await, so a second request can't pass the check above meanwhile.
        self._generating.add(sender)
        if args.replaces:
            try:
                locked = await self._posts.begin_revision(sender, args.replaces)
            except BaseException:
                self._generating.discard(sender)
                raise
            if needs_lock and not locked:
                self._generating.discard(sender)
                return {"error": "post_not_pending"}
        if generates:
            self._designs_today[sender] = (today, designs_today + 1)
        for photo in photos:
            photo.used = True
        post_id = uuid.uuid4().hex
        counted_on = today if generates else None
        with scoped(post_id=post_id):
            self._background.start(
                self._generate(
                    sender, post_id, args, photos, logo, channel, notify, remake, counted_on
                ),
                f"post {post_id} for {mask(sender)}",
            )
        return {"post_id": post_id, "status": "generating"}

    async def _generate(
        self,
        sender: str,
        post_id: str,
        args: CreatePostArgs,
        photos: list[Photo],
        logo: bytes | None,
        channel: ChannelPort,
        notify: Notify,
        remake: Remake | None = None,
        counted_on: date | None = None,
    ) -> None:
        """`counted_on`: the day this Post took one of the sender's daily designs, if it did."""
        started = time.monotonic()
        steps: dict[str, float] = {}
        attempts: Counter[int] = Counter()
        paths: list[str] = []
        delivered: list[str] = []
        event: Event
        try:
            deadline = asyncio.timeout(self._deadline_s)
            try:
                async with deadline:
                    with timed(steps, "knowledge"):
                        known = await self._known(sender)
                        products = await self._products(sender, photos)
                        recent = await self._recent_captions(sender, post_id, remake)
                    post = await self._render(
                        args,
                        photos,
                        known.brand,
                        logo,
                        [note.text for note in known.notes],
                        remake,
                        known.trend_notes,
                        [item.price for item in known.catalog if item.price],
                        steps,
                        products,
                        recent,
                        attempts,
                        last_try_by=(deadline.when() or 0) - AFTER_SCENES_S,
                    )
            except TimeoutError as exc:
                if deadline.expired():
                    raise PostDeadline(f"over {self._deadline_s:.0f}s") from exc
                raise
            # Stored before it is sent: the Owner never gets buttons for a Post that isn't kept.
            with timed(steps, "store"):
                paths = [self._images.add(image) for image in post.images]
                await self._keep(sender, post_id, args, photos, paths, post, remake)
            # Sending is never cut off halfway: once the images are ready, they all go out.
            with timed(steps, "send"):
                self._posts.begin_arriving(sender, post_id)
                await self._send(sender, paths, post.text, channel, delivered)
            replaced = await self._posts.deliver(sender, post_id, args.replaces)
            if args.replaces and not replaced:
                logger.info(
                    "post %s replaces %s, which is not pending: ignored", post_id, args.replaces
                )
            event = PostSent(
                post_id,
                len(post.images),
                args.style,
                tuple(photo.id for photo in photos),
                tuple(post.headlines),
                post.text,
                post.missing,
            )
            logger.info(
                "post %s (%s, %d images) sent to %s in %.1fs (%s; %s)",
                post_id,
                args.style,
                len(post.images),
                mask(sender),
                time.monotonic() - started,
                step_times(steps),
                slide_attempts(attempts, [n for n, _ in post.missing]),
            )
        except Exception as exc:
            # The task's boundary: nobody awaits it, so log and tell the Owner.
            reason = failure_reason(exc)
            log = logger.warning if isinstance(exc, PostDeadline) else logger.exception
            log(
                "post %s failed for %s after %.1fs: %s (%s; %s)",
                post_id,
                mask(sender),
                time.monotonic() - started,
                reason,
                step_times(steps),
                slide_attempts(attempts),
            )
            if counted_on is not None and not delivered:
                self._give_back_design(sender, counted_on)
            restored = await self._undo(sender, post_id, args.replaces)
            event = PostFailed(
                post_id,
                args.style,
                tuple(photo.id for photo in photos),
                args.brief,
                replaces=args.replaces if restored else None,
                reason=reason,
                images_sent=len(delivered),
                image_count=len(paths),
            )
        except asyncio.CancelledError:
            # Shutdown cancelled it: no Owner message now, but a design that never reached them
            # still doesn't use up one of their daily designs.
            if counted_on is not None and not delivered:
                self._give_back_design(sender, counted_on)
            self._posts.end_arriving(sender, post_id)
            raise
        finally:
            self._generating.discard(sender)
        # After the guard is released, and outside the try: a failing notify must not report a
        # failed post that the Owner already has.
        try:
            await notify(sender, event, channel)
        finally:
            # Only now: until the event's turn, a "sí" may still answer a question about an older
            # post, and nothing says yet that this one is incomplete
            self._posts.end_arriving(sender, post_id)

    async def _undo(self, sender: str, post_id: str, replaces: str | None) -> bool:
        """Forget the failed Post and unlock the one it was to replace: True if it was locked.

        The database may be what failed, and the Owner must hear about it either way.
        `DbPosts.recover` settles what this couldn't.
        """
        try:
            await self._posts.drop(sender, post_id)
            return bool(replaces) and await self._posts.cancel_revision(sender, replaces)
        except DB_ERRORS:
            logger.warning("undoing post %s failed", post_id, exc_info=True)
            return False

    def _give_back_design(self, sender: str, day: date) -> None:
        """A design that never reached the Owner doesn't use up one of their daily designs."""
        counted_day, count = self._designs_today.get(sender, (day, 0))
        if counted_day == day and count > 0:
            self._designs_today[sender] = (day, count - 1)

    async def _recent_captions(
        self, sender: str, current_id: str, remake: Remake | None
    ) -> list[str]:
        """The texts of the sender's latest Posts that were kept or may still be approved."""
        remade = remake.previous.text if remake else None
        kept = [
            post.caption
            for post in await self._posts.all(sender)
            if post.id != current_id
            and post.caption != remade
            and post.status not in SKIPPED_FOR_VARIETY
        ]
        return kept[-RECENT_CAPTIONS:][::-1]

    async def _known(self, sender: str) -> BusinessKnowledge:
        """What the Agency knows about the sender's Business; a post makes do with nothing."""
        if self._knowledge is None:
            return BusinessKnowledge()
        return await self._knowledge.of(sender)

    async def _products(self, sender: str, photos: list[Photo]) -> list[CatalogItem]:
        """The Catalog Products in the post's photos; a photo not stored as a Brand asset yet
        has none."""
        asset_ids = [photo.asset_id for photo in photos if photo.asset_id is not None]
        if self._knowledge is None or not asset_ids:
            return []
        return await self._knowledge.products(sender, asset_ids)

    async def _render(
        self,
        args: CreatePostArgs,
        photos: list[Photo],
        brand: BrandBrain | None,
        logo: bytes | None,
        notes: list[str] | None = None,
        remake: Remake | None = None,
        trend_notes: str | None = None,
        prices: list[str] | None = None,
        steps: dict[str, float] | None = None,
        products: list[CatalogItem] | None = None,
        recent_captions: list[str] | None = None,
        attempts: Counter[int] | None = None,
        last_try_by: float | None = None,
    ) -> RenderedPost:
        """The post's images in order (one per photo, unless a design asks for a slide count).

        Photos as they are get the logo stamped in a corner (ADR 0027); a design's slides are
        rendered from templates over text-free scenes, logo included (ADR 0029). A design goes on
        without the slides that couldn't be made, while enough of them are left.
        """
        steps = {} if steps is None else steps
        references = [photo.data for photo in photos]
        previous = remake.previous if remake else None
        if remake is not None and remake.images is not None:
            with timed(steps, "copy"):
                copy = await self._drafter.recaption(
                    # Photos that weren't kept: the images show the same products
                    references or remake.images,
                    remake.previous,
                    brand,
                    notes,
                    prices,
                    products,
                )
            return RenderedPost(
                remake.images,
                post_text(copy.caption, copy.hashtags),
                headlines=remake.previous.headlines,
                style_prompt=remake.previous.style_prompt,
            )
        if args.style == "photos":
            with timed(steps, "copy"):
                copy = await self._drafter.copy(
                    args.brief,
                    references,
                    brand,
                    notes,
                    previous,
                    trend_notes,
                    prices,
                    products,
                    recent_captions,
                )
            images = [await decode(to_post_image, data) for data in references]
            return RenderedPost(
                await with_logo(images, logo), post_text(copy.caption, copy.hashtags), headlines=[]
            )

        count = args.slide_count or len(photos)
        with timed(steps, "copy"):
            copy, brief = await self._drafter.design(
                args.brief,
                references,
                [photo.id for photo in photos],
                count,
                brand,
                notes,
                previous,
                trend_notes,
                prices,
                products,
                recent_captions,
            )
        style_prompt = brief.style_prompt
        one_per_photo = len(photos) == count
        slide_references = (
            {n: [data] for n, data in enumerate(references, start=1)} if one_per_photo else None
        )
        generator = CarouselGenerator(self._image_gen)
        with timed(steps, "scenes"):
            scenes = await generator.generate(
                copy,
                brief,
                references,
                slide_references,
                attempts=attempts,
                last_try_by=last_try_by,
            )
        planned = copy
        kept = keep_generated(copy, brief, scenes, slide_references)
        copy, brief, scenes = kept.copy, kept.brief, kept.scenes
        slide_references = kept.slide_references
        with timed(steps, "render"):
            rendered = await render_slides(self._renderer, copy, brief, scenes, brand, logo)
        with timed(steps, "review"):
            revision = await reviewed(self._critic, copy, brief, rendered) if self._critic else None
            if revision is not None:
                try:
                    fixed = scenes
                    if revision.new_scenes:
                        fixed = await generator.redo(
                            copy,
                            revision.brief,
                            references,
                            scenes,
                            revision.new_scenes,
                            slide_references,
                        )
                    # Together, once rendered: what is stored is what the Owner sees
                    rendered, scenes, brief = (
                        await render_slides(
                            self._renderer, copy, revision.brief, fixed, brand, logo
                        ),
                        fixed,
                        revision.brief,
                    )
                except (ImageGenError, RendererError):
                    logger.exception(
                        "applying the design review failed, the post goes out as first rendered"
                    )
        return RenderedPost(
            [slide.image for slide in rendered],
            post_text(copy.caption, copy.hashtags),
            headlines=[slide.headline for slide in copy.slides],
            style_prompt=style_prompt,
            design=PostDesign(copy, brief, scenes),
            missing=tuple((n, planned.slides[n - 1].headline) for n in kept.missing),
        )

    async def _keep(
        self,
        sender: str,
        post_id: str,
        args: CreatePostArgs,
        photos: list[Photo],
        paths: list[str],
        post: RenderedPost,
        remake: Remake | None,
    ) -> None:
        """Store the post about to be sent; `deliver` makes it approvable once it was."""
        keeps_images = remake is not None and remake.images is not None
        images = [PostImage(path, data) for path, data in zip(paths, post.images, strict=True)]
        await self._posts.add(
            Post(
                post_id,
                sender,
                images,
                post.text,
                "generating",
                brief=args.brief,
                style=args.style,
                slide_count=args.slide_count,
                with_logo=args.with_logo,
                source_photos=photos,
                headlines=post.headlines,
                style_prompt=post.style_prompt,
                design=post.design,
                images_from=args.replaces if keeps_images else None,
            )
        )

    async def _send(
        self,
        sender: str,
        paths: list[str],
        caption: str,
        channel: ChannelPort,
        delivered: list[str],
    ) -> None:
        """Numbered images with the post text on the first, so nothing arrives out of order.

        Appends the public path of each image to `delivered` once WhatsApp took it, so a send
        that fails halfway still shows what reached the Owner. Each send is tried twice.
        """
        count = len(paths)
        numbers = [
            messages_es.carousel_slide(n, count) if count > 1 else "" for n in range(1, count + 1)
        ]
        first = f"{numbers[0]}\n\n{caption}".strip()
        text_fits = len(first) <= WHATSAPP_CAPTION_MAX
        captions = [first if text_fits else numbers[0], *numbers[1:]]
        for path, image_caption in zip(paths, captions, strict=True):
            await self._twice(
                partial(
                    channel.send_image,
                    sender,
                    self._public_base_url + path,
                    caption=image_caption or None,
                )
            )
            delivered.append(path)
        if not text_fits:
            logger.warning("post text is %d chars, over the image caption limit", len(caption))
            await self._twice(partial(channel.send_text, sender, caption))

    async def _twice(self, send: Callable[[], Awaitable[str]]) -> None:
        """A send WhatsApp may have taken before failing can arrive twice: better than a Post the
        Owner can't approve."""
        try:
            await send()
        except ChannelError as exc:
            # Without the provider's response body, which may quote the Owner's number
            error = str(exc).partition(":")[0]
            logger.warning("sending part of a post failed (%s), trying once more", error)
            await asyncio.sleep(self._send_retry_pause_s)
            await send()


class PostDeadline(Exception):
    """The Post didn't get its images ready within `POST_DEADLINE_S`."""


def failure_reason(exc: Exception) -> PostFailure:
    match exc:
        case PostDeadline():
            return "deadline"
        case ImageGenError():
            return "image_service"
        case RendererError():
            return "renderer"
        case ChannelError():
            return "delivery"
        case _:
            return "failed"


@contextmanager
def timed(steps: dict[str, float], step: str) -> Iterator[None]:
    """Adds the step's seconds to `steps`, also when it fails or is cancelled."""
    started = time.monotonic()
    try:
        yield
    finally:
        steps[step] = steps.get(step, 0.0) + time.monotonic() - started


def step_times(steps: dict[str, float]) -> str:
    return ", ".join(f"{step} {seconds:.1f}s" for step, seconds in steps.items()) or "no steps"


def slide_attempts(attempts: Counter[int], missing: list[int] | None = None) -> str:
    """The image calls each planned Slide took: "slide attempts 1:1 2:1 3:3, not made: 3"."""
    if not attempts:
        return "no scenes"
    counts = " ".join(f"{index}:{attempts[index]}" for index in sorted(attempts))
    lost = f", not made: {' '.join(map(str, missing))}" if missing else ""
    return f"slide attempts {counts}{lost}"


async def reviewed(
    critic: DesignCritic, copy: CarouselCopy, brief: CarouselBrief, rendered: list[RenderedSlide]
) -> Revision | None:
    """The critic's fixes, or None when it asks for none; a failed review keeps the post."""
    try:
        review = await critic.review(copy, brief, rendered)
    except (LLMError, UnreadableImage):
        logger.exception("design review failed, the post goes out as rendered")
        return None
    revision = revise(brief, review)
    logger.info(
        "design review: %d of %d slides to fix, %d new scenes: %s",
        len(review.fixes),
        len(rendered),
        len(revision.new_scenes),
        [(fix.index, fix.problems) for fix in review.fixes],
    )
    return revision if changed(brief, revision) else None


def previous_post(post: Post, change: str | None) -> PreviousPost:
    return PreviousPost(post.brief, post.caption, post.headlines, post.style_prompt, change)


async def with_logo(images: list[bytes], logo: bytes | None) -> list[bytes]:
    if logo is None:
        return images
    return [await decode(add_logo, image, logo) for image in images]


def post_text(caption: str, hashtags: list[str]) -> str:
    """Caption and hashtags, within Instagram's caption limit: an over-long caption is trimmed so
    the hashtags still fit. Hashtags too long to fit at all are dropped whole from the end, never
    cut, so no partial tag is published."""
    kept = list(hashtags)
    while kept and len(_tag_block(kept)) >= INSTAGRAM_CAPTION_LIMIT:
        kept.pop()
    if len(kept) < len(hashtags):
        logger.warning("dropped %d hashtags to fit the caption limit", len(hashtags) - len(kept))
    tags = _tag_block(kept)
    return fit_caption(caption, INSTAGRAM_CAPTION_LIMIT - len(tags)) + tags


def _tag_block(hashtags: list[str]) -> str:
    return f"\n\n{' '.join(hashtags)}" if hashtags else ""


def fit_caption(text: str, limit: int) -> str:
    """`text` at most `limit` characters, cut at a sentence, line or word when one is near."""
    if len(text) <= limit:
        return text
    logger.warning("post text is %d chars, trimmed to fit %d", len(text), limit)
    room = limit - 1
    cut = text[:room]
    boundary = max(cut.rfind(". "), cut.rfind("\n"), cut.rfind(" "))
    if boundary > room // 2:
        cut = cut[:boundary]
    return cut.rstrip() + "…"
