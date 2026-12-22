"""Posts and their Slides in Postgres, their images in the private `renders` bucket (ADR 0038)."""

import asyncio
import logging
import uuid
from collections import OrderedDict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Unpack, override

from sqlalchemy import ColumnElement, ScalarSelect, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.conversation.library import library_photo_ids
from app.conversation.photos import LOCAL_TZ, Photo
from app.db.models import BrandAsset, Business, PostRow, PostSlideRow
from app.knowledge.db import business_of
from app.onboarding.uploads import llm_copy_path
from app.storage import ASSETS_BUCKET, RENDERS_BUCKET, StorageError, StoragePort

from .store import (
    MAX_POSTS_PER_SENDER,
    InMemoryPosts,
    Post,
    PostChanges,
    PostImage,
    PostStatus,
    PostStore,
)

logger = logging.getLogger(__name__)

JPEG = "image/jpeg"
# Past any generation (POST_DEADLINE_S plus the send) or publish attempt: whatever still says it
# is under way belongs to a process that died.
STALE_AFTER = timedelta(minutes=15)
# Posts whose photos are not all Brand assets yet, across Owners
MAX_UNKEPT = 100


class DbPosts(PostStore):
    """The Owner's image Posts, so a deploy or a crash doesn't lose a pending Approval.

    What `get`, `all` and `move` return has no image bytes: `images` and `photos` download them for
    the few callers that need them. Every query is scoped to the sender's own Business.

    Video Posts stay in this process until their clips are Brand assets (#135, #146).
    """

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        storage: StoragePort,
        videos: InMemoryPosts | None = None,
    ) -> None:
        self._sessions = sessions
        self._storage = storage
        self._videos = videos or InMemoryPosts()
        # A chat photo becomes a Brand asset once the Asset Analyst has read it, which a quick Post
        # doesn't wait for, and never if that fails. Until then its Post is changed from here.
        self._unkept = OrderedDict[str, list[Photo]]()

    @override
    async def add(self, post: Post) -> None:
        if post.video is not None:
            await self._videos.add(post)
            return
        async with self._sessions() as db:
            business = await business_of(db, post.sender)
            if business is None:
                raise LookupError(f"no Business to store post {post.id} for")
            slides = await self._slides(db, business.id, post)
        # The rows go last, so a stored Post always has its images.
        uploaded = await self._upload(post, slides)
        try:
            async with self._sessions() as db:
                db.add(_row(post, business.id))
                await db.flush()
                db.add_all(slides)
                await db.commit()
        except Exception:
            await self._remove(uploaded)
            raise
        if post.source_photos and not _asset_ids(post.source_photos):
            self._unkept[post.id] = post.source_photos
            if len(self._unkept) > MAX_UNKEPT:
                self._unkept.popitem(last=False)

    @override
    async def all(self, sender: str) -> list[Post]:
        async with self._sessions() as db:
            newest = await self._load(
                db, sender, PostRow.status != "generating", limit=MAX_POSTS_PER_SENDER
            )
        return sorted([*newest, *await self._videos.all(sender)], key=lambda post: post.created_at)

    @override
    async def get(self, sender: str, post_id: str) -> Post | None:
        if video := await self._videos.get(sender, post_id):
            return video
        if (key := _uuid(post_id)) is None:
            return None
        async with self._sessions() as db:
            return next(iter(await self._load(db, sender, PostRow.id == key)), None)

    @override
    async def move(
        self,
        sender: str,
        post_id: str,
        allowed: frozenset[PostStatus],
        to: PostStatus,
        *,
        count_attempt: bool = False,
        **changes: Unpack[PostChanges],
    ) -> Post | None:
        if await self._videos.get(sender, post_id):
            return await self._videos.move(
                sender, post_id, allowed, to, count_attempt=count_attempt, **changes
            )
        if (key := _uuid(post_id)) is None:
            return None
        values: dict[str, object] = {"status": to, "updated_at": func.now(), **changes}
        if count_attempt:
            values["publish_attempts"] = PostRow.publish_attempts + 1
        if to == "published":
            values["published_at"] = func.now()
        async with self._sessions() as db:
            moved = await db.scalar(
                update(PostRow)
                .where(
                    PostRow.id == key,
                    PostRow.business_id == _business_id(sender),
                    PostRow.status.in_(allowed),
                )
                .values(values)
                .returning(PostRow.id)
                .execution_options(synchronize_session=False)
            )
            if moved is None:
                return None
            [post] = await self._load(db, sender, PostRow.id == key)
            await db.commit()
            return post

    @override
    async def deliver(
        self, sender: str, post_id: str, replaces: str | None, retirable: frozenset[PostStatus]
    ) -> bool:
        values: dict[str, object] = {
            # Photos that arrived while it was being sent are older than what the Owner saw
            "status": "pending_approval",
            "created_at": func.now(),
            "updated_at": func.now(),
        }
        if kept := _asset_ids(self._unkept.get(post_id, [])):
            values["candidate_asset_ids"] = kept
        async with self._sessions() as db:
            delivered = await db.scalar(
                update(PostRow)
                .where(
                    PostRow.id == _uuid(post_id),
                    PostRow.business_id == _business_id(sender),
                    PostRow.status == "generating",
                )
                .values(values)
                .returning(PostRow.id)
                .execution_options(synchronize_session=False)
            )
            if delivered is None:
                raise LookupError(f"post {post_id} is not being generated")
            retired = replaces and await db.scalar(
                update(PostRow)
                .where(
                    PostRow.id == _uuid(replaces),
                    PostRow.business_id == _business_id(sender),
                    PostRow.status.in_(retirable),
                )
                .values(status="replaced", before_revision=None, updated_at=func.now())
                .returning(PostRow.id)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        if kept:  # only now that the row has them
            self._unkept.pop(post_id, None)
        if retired is None and replaces:  # it may be a video, which isn't in the database
            retired = await self._videos.move(
                sender, replaces, retirable, "replaced", before_revision=None
            )
        return bool(retired)

    @override
    async def drop(self, sender: str, post_id: str) -> None:
        self._unkept.pop(post_id, None)
        if (key := _uuid(post_id)) is not None:
            await self._drop(PostRow.id == key, PostRow.business_id == _business_id(sender))

    @override
    async def images(self, post: Post) -> list[bytes]:
        if post.video is not None:
            return await self._videos.images(post)
        async with self._sessions() as db:
            paths = await db.scalars(
                select(PostSlideRow.image_path)
                .join(PostRow, PostRow.id == PostSlideRow.post_id)
                .where(
                    PostRow.id == _uuid(post.id), PostRow.business_id == _business_id(post.sender)
                )
                .order_by(PostSlideRow.idx)
            )
        return list(await asyncio.gather(*(self._render(path) for path in paths)))

    @override
    async def photos(self, post: Post) -> list[Photo]:
        if post.video is not None:
            return await self._videos.photos(post)
        if post.id in self._unkept:
            return self._unkept[post.id]
        async with self._sessions() as db:
            row = await db.scalar(
                select(PostRow).where(
                    PostRow.id == _uuid(post.id), PostRow.business_id == _business_id(post.sender)
                )
            )
            if row is None:
                return []
            found = await db.scalars(
                select(BrandAsset).where(
                    BrandAsset.business_id == row.business_id,
                    BrandAsset.id.in_(row.candidate_asset_ids),
                )
            )
            assets = {asset.id: asset for asset in found}
            names = await library_photo_ids(db, row.business_id)
        ordered = [assets[asset_id] for asset_id in row.candidate_asset_ids if asset_id in assets]
        found_data = await asyncio.gather(
            *(
                self._storage.download(ASSETS_BUCKET, llm_copy_path(asset.business_id, asset.id))
                for asset in ordered
            )
        )
        data = [photo for photo in found_data if photo is not None]
        if len(data) < len(row.candidate_asset_ids):
            # The upload sweep deletes the files of an archived photo. All or none, as in `add`.
            logger.info("post %s: a source photo is gone, none is used", post.id)
            return []
        return [
            Photo(
                names[asset.id],
                photo,
                asset.owner_hint,
                asset.created_at,
                seen=True,
                asset_id=asset.id,
            )
            for asset, photo in zip(ordered, data, strict=True)
        ]

    async def image(self, token: str) -> bytes | None:
        """The JPEG a Post's `/media/{token}.jpg` link points to."""
        async with self._sessions() as db:
            path = await db.scalar(
                select(PostSlideRow.image_path).where(PostSlideRow.token == token)
            )
        return await self._storage.download(RENDERS_BUCKET, path) if path else None

    async def recover(self, *, at_boot: bool) -> None:
        """Settle the Posts a dead process left halfway.

        - `publishing`: it may be live, so `publish_pending`, never a failure or a second publish.
          At boot that is every one of them; an older process still draining can record its result
          from there too.
        - `revising`: its new version isn't coming, so it gets back the status it had.
        - `generating`: the Owner got no buttons for it, so it goes away with its images.

        The last two only once stale: an older process may still be working on them.
        """
        stale = PostRow.updated_at < datetime.now(UTC) - STALE_AFTER
        async with self._sessions() as db:
            publishing = (
                await db.scalars(
                    update(PostRow)
                    .where(PostRow.status == "publishing", *([] if at_boot else [stale]))
                    .values(status="publish_pending", updated_at=func.now())
                    .returning(PostRow.id)
                    .execution_options(synchronize_session=False)
                )
            ).all()
            revising = (
                await db.scalars(
                    update(PostRow)
                    .where(PostRow.status == "revising", stale)
                    .values(
                        status=func.coalesce(PostRow.before_revision, "pending_approval"),
                        before_revision=None,
                        updated_at=func.now(),
                    )
                    .returning(PostRow.id)
                    .execution_options(synchronize_session=False)
                )
            ).all()
            await db.commit()
        generating = await self._drop(stale)
        if publishing or revising or generating:
            logger.warning(
                "recovered interrupted posts: publishing %s, revising %s, generating %s",
                *([str(key) for key in keys] for keys in (publishing, revising, generating)),
            )

    async def _slides(
        self, db: AsyncSession, business_id: uuid.UUID, post: Post
    ) -> list[PostSlideRow]:
        key = uuid.UUID(post.id)
        tokens = [_token(image.path) for image in post.images]
        if post.images_from is not None:
            # The same images under another text: the same objects, and links of its own.
            kept = await db.scalars(
                select(PostSlideRow)
                .join(PostRow, PostRow.id == PostSlideRow.post_id)
                .where(
                    PostRow.id == uuid.UUID(post.images_from), PostRow.business_id == business_id
                )
                .order_by(PostSlideRow.idx)
            )
            return [
                PostSlideRow(
                    post_id=key,
                    revision=0,
                    idx=slide.idx,
                    role=slide.role,
                    text=slide.text,
                    prompt=slide.prompt,
                    image_path=slide.image_path,
                    provider=slide.provider,
                    model=slide.model,
                    scene_path=slide.scene_path,
                    token=token,
                )
                for slide, token in zip(kept, tokens, strict=True)
            ]
        slides = [
            PostSlideRow(
                post_id=key,
                revision=0,
                idx=n,
                image_path=f"{_prefix(business_id, key)}s{n}.jpg",
                token=token,
            )
            for n, token in enumerate(tokens, start=1)
        ]
        if post.design is not None:
            for slide, copy, scene in zip(
                slides, post.design.copy.slides, post.design.scenes, strict=True
            ):
                slide.role = copy.role
                slide.text = copy.model_dump()
                slide.prompt = scene.prompt
                slide.provider = scene.provider
                slide.model = scene.model
                slide.scene_path = f"{_prefix(business_id, key)}s{slide.idx}-scene.jpg"
        return slides

    async def _upload(self, post: Post, slides: list[PostSlideRow]) -> list[str]:
        """The paths it wrote: none for a Post that shares another's images."""
        if post.images_from is not None:
            return []
        files: list[tuple[str, bytes]] = []
        for slide, image in zip(slides, post.images, strict=True):
            if image.data is None:
                raise ValueError(f"post {post.id} has an image without its bytes")
            files.append((slide.image_path, image.data))
        if post.design is not None:
            for slide, scene in zip(slides, post.design.scenes, strict=True):
                assert slide.scene_path is not None  # set by `_slides` for every design
                files.append((slide.scene_path, scene.image))
        results = await asyncio.gather(
            *(self._storage.upload(RENDERS_BUCKET, path, data, JPEG) for path, data in files),
            return_exceptions=True,
        )
        paths = [path for path, _ in files]
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            await self._remove(paths)
            raise failures[0]
        return paths

    async def _load(
        self,
        db: AsyncSession,
        sender: str,
        *where: ColumnElement[bool],
        limit: int | None = None,
    ) -> list[Post]:
        """The sender's Posts, newest first."""
        rows = (
            await db.scalars(
                select(PostRow)
                .where(PostRow.business_id == _business_id(sender), *where)
                .order_by(PostRow.created_at.desc(), PostRow.id)
                .limit(limit)
            )
        ).all()
        slides: dict[uuid.UUID, list[PostSlideRow]] = {row.id: [] for row in rows}
        if rows:
            for slide in await db.scalars(
                select(PostSlideRow)
                .where(PostSlideRow.post_id.in_(slides))
                .order_by(PostSlideRow.idx)
            ):
                slides[slide.post_id].append(slide)
        return [_post(sender, row, slides[row.id]) for row in rows]

    async def _drop(self, *where: ColumnElement[bool]) -> Sequence[uuid.UUID]:
        """Delete Posts that were never delivered, then the images made for them."""
        async with self._sessions() as db:
            generating = select(PostRow.id).where(PostRow.status == "generating", *where)
            rows = (await db.execute(
                select(PostRow.id, PostRow.business_id, PostSlideRow.image_path,
                       PostSlideRow.scene_path)
                .join(PostSlideRow, PostSlideRow.post_id == PostRow.id)
                .where(PostRow.id.in_(generating))
            )).all()  # fmt: skip
            dropped = (
                await db.scalars(
                    delete(PostRow)
                    .where(PostRow.status == "generating", *where)
                    .returning(PostRow.id)
                    .execution_options(synchronize_session=False)
                )
            ).all()
            await db.commit()
        await self._remove(
            [
                path
                for key, business_id, *paths in rows
                for path in paths
                # Not the images of the Post it kept them from
                if key in dropped and path and path.startswith(_prefix(business_id, key))
            ]
        )
        return dropped

    async def _remove(self, paths: list[str]) -> None:
        if not paths:
            return
        try:
            await self._storage.remove(RENDERS_BUCKET, paths)
        except StorageError:
            logger.warning("%d images were left in storage", len(paths), exc_info=True)

    async def _render(self, path: str) -> bytes:
        data = await self._storage.download(RENDERS_BUCKET, path)
        if data is None:
            raise StorageError(f"{RENDERS_BUCKET}/{path} is missing from storage")
        return data


def _business_id(sender: str) -> ScalarSelect[uuid.UUID]:
    return select(Business.id).where(Business.owner_phone == sender).scalar_subquery()


def _uuid(post_id: str) -> uuid.UUID | None:
    """None for an id that can't be a stored Post's: a video's, or one the model made up."""
    try:
        return uuid.UUID(post_id)
    except ValueError:
        return None


def _token(path: str) -> str:
    return path.removeprefix("/media/").removesuffix(".jpg")


def _prefix(business_id: uuid.UUID, post_id: uuid.UUID) -> str:
    return f"{business_id}/{post_id}-r0-"


def _asset_ids(photos: list[Photo]) -> list[uuid.UUID]:
    """All or none: a revision from only some of them would silently leave products out."""
    kept = [photo.asset_id for photo in photos if photo.asset_id is not None]
    return kept if len(kept) == len(photos) else []


def _row(post: Post, business_id: uuid.UUID) -> PostRow:
    return PostRow(
        id=uuid.UUID(post.id),
        business_id=business_id,
        origin="adhoc",
        format=post.format,
        brief=post.brief,
        status=post.status,
        caption=post.caption,
        style=post.style,
        slide_count=post.slide_count,
        with_logo=post.with_logo,
        candidate_asset_ids=_asset_ids(post.source_photos),
        image_brief=_image_brief(post),
        created_at=post.created_at,
    )


def _image_brief(post: Post) -> dict[str, object] | None:
    if post.design is not None:
        return post.design.brief.model_dump()
    return {"style_prompt": post.style_prompt} if post.style_prompt else None


def _post(sender: str, row: PostRow, slides: list[PostSlideRow]) -> Post:
    return Post(
        row.id.hex,
        sender,
        [PostImage(f"/media/{slide.token}.jpg", None) for slide in slides],
        row.caption or "",
        status=row.status,
        permalink=row.permalink,
        external_post_id=row.external_post_id,
        created_at=row.created_at.astimezone(LOCAL_TZ),
        brief=row.brief,
        style=row.style,
        slide_count=row.slide_count,
        with_logo=row.with_logo,
        publish_attempts=row.publish_attempts,
        headlines=[slide.text["headline"] for slide in slides if slide.text],
        style_prompt=(row.image_brief or {}).get("style_prompt"),
        before_revision=row.before_revision,
        approved_at=row.approved_at,
        approval_source=row.approval_source,
    )
