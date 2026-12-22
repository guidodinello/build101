"""Posts that outlive the process (#181): a "restart" here is a new store on the same database."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, override

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.background import BackgroundWork
from app.channels.base import Button
from app.channels.router import get_inbound_handler
from app.conversation.approval import Approval
from app.conversation.events import Event, PostFailed, PostSent
from app.conversation.photos import InMemoryPhotos, local_now
from app.db.models import BrandAsset, Business, PostRow, PostSlideRow
from app.main import app
from app.media.public import PublicImages, get_public_images
from app.onboarding.uploads import llm_copy_path
from app.posts.approval_context import DbApprovalContexts
from app.posts.db_store import DbPosts
from app.posts.drafts import CarouselDraft, PostCopy
from app.posts.lifecycle import ApprovedPost, PostLifecycle
from app.posts.recovery import PostRecovery
from app.posts.store import InMemoryPosts, Post, PostImage, PostStatus, PostVideo
from app.storage import RENDERS_BUCKET, StorageError
from tests.conftest import make_image, requires_db
from tests.fakes import (
    CountingImageGen,
    FakeChannel,
    FakePublisher,
    FakeStorage,
    ScriptedModel,
    text_reply,
)
from tests.test_chat_handler import build, message
from tests.test_post_maker import carousel_draft, maker, recorder

pytestmark = requires_db

SENDER = "59899000001"
OTHER = "59899000002"
Sessions = async_sessionmaker[AsyncSession]


class FailingUploads(FakeStorage):
    @override
    async def upload(self, bucket: str, path: str, data: bytes, content_type: str) -> None:
        if path.endswith("s2.jpg"):
            raise StorageError("upload failed")
        await super().upload(bucket, path, data, content_type)


async def add_business(sessions: Sessions, phone: str = SENDER) -> uuid.UUID:
    async with sessions() as db:
        business = Business(owner_phone=phone)
        db.add(business)
        await db.commit()
        return business.id


async def add_photos(
    sessions: Sessions, storage: FakeStorage, business_id: uuid.UUID, count: int
) -> InMemoryPhotos:
    """Photos the Owner sent on WhatsApp ("f1", "f2", ...), each kept as a Brand asset too."""
    photos = InMemoryPhotos()
    async with sessions() as db:
        for n in range(count):
            data = make_image((300 + n, 400))
            asset = BrandAsset(
                id=uuid.uuid4(),
                business_id=business_id,
                kind="photo",
                storage_path=f"{business_id}/{n}.jpg",
                mime_type="image/jpeg",
                source="whatsapp",
                status="ready",
                created_at=datetime(2026, 12, 1, 12, n, tzinfo=UTC),
            )
            db.add(asset)
            storage.put("assets", llm_copy_path(business_id, asset.id), data)
            photos.add(SENDER, data, None).asset_id = asset.id
        await db.commit()
    return photos


def boot(sessions: Sessions, storage: FakeStorage) -> PostLifecycle:
    """The lifecycle of a process that just started."""
    return PostLifecycle(DbPosts(sessions, storage), DbApprovalContexts(sessions))


def new_post(
    sender: str = SENDER, status: PostStatus = "pending_approval", images: int = 1, **more: Any
) -> Post:
    served = PublicImages()
    return Post(
        uuid.uuid4().hex,
        sender,
        [PostImage(served.add(data), data) for data in (b"%d" % n for n in range(images))],
        "Mesa de roble",
        status,
        **more,
    )


async def status_of(sessions: Sessions, post_id: str) -> str | None:
    async with sessions() as db:
        return await db.scalar(select(PostRow.status).where(PostRow.id == uuid.UUID(post_id)))


async def age(sessions: Sessions, post_id: str, by: timedelta = timedelta(hours=1)) -> None:
    async with sessions() as db:
        await db.execute(
            update(PostRow)
            .where(PostRow.id == uuid.UUID(post_id))
            .values(updated_at=datetime.now(UTC) - by)
        )
        await db.commit()


async def test_a_pending_post_can_be_approved_and_published_after_a_restart(
    sessions: Sessions,
) -> None:
    await add_business(sessions)
    storage = FakeStorage()
    post = new_post(images=2)
    await boot(sessions, storage).add(post)

    after = boot(sessions, storage)
    await after.approve(SENDER, post.id)
    approved = await after.authorize_tap(SENDER, post.id)
    assert isinstance(approved, ApprovedPost)
    publishing = await after.begin_publish(approved)

    assert publishing is not None
    assert (publishing.status, publishing.publish_attempts) == ("publishing", 1)
    assert [image.path for image in publishing.images] == [image.path for image in post.images]
    assert (publishing.approval_source, publishing.caption) == ("button", "Mesa de roble")
    assert publishing.approved_at is not None
    assert await after.images(publishing) == [b"0", b"1"]
    await after.published(publishing, "https://instagram.test/p/1", "ext-1")
    stored = await boot(sessions, storage).get(SENDER, post.id)
    assert stored is not None
    assert (stored.status, stored.permalink, stored.external_post_id) == (
        "published",
        "https://instagram.test/p/1",
        "ext-1",
    )


async def test_another_business_cannot_see_or_move_the_post(sessions: Sessions) -> None:
    await add_business(sessions)
    await add_business(sessions, OTHER)
    lifecycle = boot(sessions, FakeStorage())
    post = new_post()
    await lifecycle.add(post)

    assert await lifecycle.all(OTHER) == []
    assert await lifecycle.get(OTHER, post.id) is None
    await lifecycle.approve(OTHER, post.id)
    assert not await lifecycle.begin_revision(OTHER, post.id)
    await lifecycle.drop(OTHER, post.id)
    assert await status_of(sessions, post.id) == "pending_approval"


async def test_an_id_that_is_not_a_stored_posts_is_not_found(sessions: Sessions) -> None:
    await add_business(sessions)
    lifecycle = boot(sessions, FakeStorage())

    for post_id in ("abcdef12", "", "p1'; drop table posts", uuid.uuid4().hex):
        assert await lifecycle.get(SENDER, post_id) is None
        await lifecycle.approve(SENDER, post_id)


async def test_only_one_of_two_concurrent_approvals_starts_the_publish(sessions: Sessions) -> None:
    await add_business(sessions)
    storage = FakeStorage()
    post = new_post()
    first, second = boot(sessions, storage), boot(sessions, storage)
    await first.add(post)
    approvals = [
        await lifecycle.authorize_text(SENDER, post.id, Approval(post_id=post.id))
        for lifecycle in (first, second)
    ]
    tokens = [approval for approval in approvals if isinstance(approval, ApprovedPost)]

    started = await asyncio.gather(first.begin_publish(tokens[0]), second.begin_publish(tokens[1]))

    [winner] = [result for result in started if result is not None]
    assert (winner.publish_attempts, winner.approval_source) == (1, "text")


@pytest.mark.parametrize(
    "status", ["approved", "publishing", "publish_pending", "publish_unconfirmed", "failed"]
)
async def test_the_database_refuses_a_status_past_the_approval_without_one(
    sessions: Sessions, status: PostStatus
) -> None:
    await add_business(sessions)

    with pytest.raises(IntegrityError, match="ck_posts_approved_before_publish"):
        await boot(sessions, FakeStorage()).add(new_post(status=status))


async def test_a_yes_and_a_numbered_pick_still_mean_the_same_after_a_restart(
    sessions: Sessions,
) -> None:
    await add_business(sessions)
    storage = FakeStorage()
    lifecycle = boot(sessions, storage)
    posts = [new_post(created_at=local_now() + timedelta(seconds=n)) for n in range(2)]
    for post in posts:
        await lifecycle.add(post)
    several = await lifecycle.approval_for(SENDER, "subilo", attached=False, recent_photos=[])
    assert several.reason == "several_pending"

    picked = await boot(sessions, storage).approval_for(
        SENDER, "2", attached=False, recent_photos=[]
    )
    assert (picked.post_id, picked.source) == (posts[1].id, "numbered")

    await lifecycle.note_reply(SENDER, "¿Lo subo?", posts[0].id)
    await lifecycle.note_sent(SENDER, "wamid.OUT")
    reacted = await boot(sessions, storage).reaction_approval(SENDER, "👍", "wamid.OUT", [])
    assert (reacted.post_id, reacted.source) == (posts[0].id, "reaction")
    said = await boot(sessions, storage).approval_for(
        SENDER, "sí", attached=False, recent_photos=[]
    )
    assert (said.post_id, said.source) == (posts[0].id, "yes")


async def test_an_incomplete_post_still_blocks_subilo_after_a_restart(sessions: Sessions) -> None:
    await add_business(sessions)
    storage = FakeStorage()
    lifecycle = boot(sessions, storage)
    await lifecycle.add(new_post())
    await lifecycle.note_incomplete(SENDER)

    said = await boot(sessions, storage).approval_for(
        SENDER, "subilo", attached=False, recent_photos=[]
    )

    assert (said.post_id, said.reason) == (None, "incomplete_post_sent")


async def test_a_design_is_revised_after_a_restart_from_its_photos_and_style(
    sessions: Sessions,
) -> None:
    business_id = await add_business(sessions)
    storage = FakeStorage()
    photos = await add_photos(sessions, storage, business_id, 1)
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(2)})
    events: list[Event] = []
    posts, background = maker(model, CountingImageGen(), photos, store=boot(sessions, storage))
    args = {"brief": "mesa", "asset_ids": ["f1"], "style": "design", "slide_count": 2}
    await posts.create_post(SENDER, args, FakeChannel(), recorder(events))
    await background.join()
    [sent] = events
    assert isinstance(sent, PostSent)
    async with sessions() as db:
        slides = (await db.scalars(select(PostSlideRow).order_by(PostSlideRow.idx))).all()
    assert [slide.text and slide.text["headline"] for slide in slides] == ["Slide 1", "Slide 2"]
    assert all(
        slide.scene_path and f"{RENDERS_BUCKET}/{slide.scene_path}" in storage.objects
        for slide in slides
    )

    lifecycle = boot(sessions, storage)
    old = await lifecycle.get(SENDER, sent.post_id)
    assert old is not None
    assert (old.headlines, old.style_prompt, old.style) == (
        ["Slide 1", "Slide 2"],
        "warm",
        "design",
    )
    [[photo], _] = photos.find(SENDER, ["f1"])
    assert [(kept.id, kept.data) for kept in await lifecycle.photos(old)] == [("b1", photo.data)]
    posts, background = maker(model, CountingImageGen(), InMemoryPhotos(), store=lifecycle)
    revised = await posts.revise_post(
        SENDER,
        {"post_id": sent.post_id, "change": "más claro", "part": "images"},
        FakeChannel(),
        recorder(events),
    )
    await background.join()

    assert "error" not in revised
    assert await status_of(sessions, sent.post_id) == "replaced"
    assert await status_of(sessions, revised["post_id"]) == "pending_approval"


async def test_a_new_caption_after_a_restart_keeps_the_same_stored_images(
    sessions: Sessions,
) -> None:
    business_id = await add_business(sessions)
    storage = FakeStorage()
    [photo] = (await add_photos(sessions, storage, business_id, 1)).recent(SENDER)
    lifecycle = boot(sessions, storage)
    old = new_post(source_photos=[photo], brief="mesa")
    await lifecycle.add(old)
    stored = dict(storage.objects)
    model = ScriptedModel(drafts={PostCopy: PostCopy(caption="Otro texto", hashtags=["#roble"])})
    posts, background = maker(
        model, CountingImageGen(), InMemoryPhotos(), store=boot(sessions, storage)
    )

    revised = await posts.revise_post(
        SENDER,
        {"post_id": old.id, "change": "otro texto", "part": "caption"},
        FakeChannel(),
        recorder([]),
    )
    await background.join()

    new = await boot(sessions, storage).get(SENDER, revised["post_id"])
    assert new is not None
    assert (new.status, new.caption) == ("pending_approval", "Otro texto\n\n#roble")
    assert storage.objects == stored
    assert new.images[0].path != old.images[0].path
    assert await lifecycle.images(new) == [b"0"]


async def test_a_post_from_a_photo_not_yet_a_brand_asset_can_still_be_changed(
    sessions: Sessions,
) -> None:
    business_id = await add_business(sessions)
    storage = FakeStorage()
    [photo] = (await add_photos(sessions, storage, business_id, 1)).recent(SENDER)
    asset_id, photo.asset_id = photo.asset_id, None  # the Asset Analyst is still reading it
    lifecycle = boot(sessions, storage)
    early, late = [new_post(status="generating", source_photos=[photo]) for _ in range(2)]
    await lifecycle.add(early)
    await lifecycle.add(late)

    await lifecycle.deliver(SENDER, early.id)
    assert await lifecycle.photos(early) == [photo]
    photo.asset_id = asset_id
    await lifecycle.deliver(SENDER, late.id)

    after = boot(sessions, storage)
    assert [kept.asset_id for kept in await after.photos(late)] == [asset_id]
    assert await after.photos(early) == []


async def test_a_delivery_that_fails_does_not_forget_the_photos(sessions: Sessions) -> None:
    business_id = await add_business(sessions)
    storage = FakeStorage()
    [photo] = (await add_photos(sessions, storage, business_id, 1)).recent(SENDER)
    asset_id, photo.asset_id = photo.asset_id, None
    lifecycle = boot(sessions, storage)
    post = new_post(source_photos=[photo])  # not being generated, so it can't be delivered
    await lifecycle.add(post)
    photo.asset_id = asset_id

    with pytest.raises(LookupError):
        await lifecycle.deliver(SENDER, post.id)

    assert await lifecycle.photos(post) == [photo]


async def test_a_deleted_source_photo_still_allows_a_new_caption(sessions: Sessions) -> None:
    business_id = await add_business(sessions)
    storage = FakeStorage()
    [photo] = (await add_photos(sessions, storage, business_id, 1)).recent(SENDER)
    lifecycle = boot(sessions, storage)
    post = new_post(source_photos=[photo], brief="mesa", style="design")
    await lifecycle.add(post)
    await storage.remove("assets", [llm_copy_path(business_id, photo.asset_id)])
    model = ScriptedModel(drafts={PostCopy: PostCopy(caption="Otro texto", hashtags=[])})
    posts, background = maker(model, CountingImageGen(), InMemoryPhotos(), store=lifecycle)

    images = {"post_id": post.id, "change": "más claro", "part": "images"}
    refused = await posts.revise_post(SENDER, images, FakeChannel(), recorder([]))
    revised = await posts.revise_post(
        SENDER, images | {"part": "caption"}, FakeChannel(), recorder([])
    )
    await background.join()

    assert refused == {"error": "no_photos"}
    assert await status_of(sessions, revised["post_id"]) == "pending_approval"


async def test_images_whose_rows_cannot_be_written_are_removed(sessions: Sessions) -> None:
    await add_business(sessions)
    storage = FakeStorage()

    with pytest.raises(IntegrityError):
        await boot(sessions, storage).add(new_post(status="published"))

    assert storage.objects == {}


async def test_an_owner_approves_and_publishes_from_the_chat_after_a_deploy(
    sessions: Sessions,
) -> None:
    """The whole of #181, through the chat's own wiring: buttons, publisher and image links."""
    await add_business(sessions)
    storage = FakeStorage()
    before, _ = build(ScriptedModel(replies=[]), sessions=sessions, storage=storage)
    post = new_post(images=2)
    await before.lifecycle.add(post)

    publisher, images = FakePublisher(), PublicImages()
    after, background = build(
        ScriptedModel(replies=[text_reply("Dale")] * 4),
        sessions=sessions,
        storage=storage,
        publisher=publisher,
        images=images,
    )
    channel = FakeChannel()
    for button in ("post_approve", "post_publish"):
        await after.handler.handle(
            message(
                "interactive", button=Button(id=f"{button}:{post.id}", title="x"), sender=SENDER
            ),
            channel,
        )
    await background.join()

    assert await status_of(sessions, post.id) == "published"
    [call] = publisher.calls
    paths = [image.path for image in post.images]
    assert call["media"].urls == [f"https://backend.test{path}" for path in paths]
    served = [await images.find(path.split("/")[-1].removesuffix(".jpg")) for path in paths]
    assert served == [b"0", b"1"]


async def test_a_post_that_cannot_be_stored_is_never_sent(sessions: Sessions) -> None:
    business_id = await add_business(sessions)
    storage = FailingUploads()
    photos = await add_photos(sessions, storage, business_id, 2)
    model = ScriptedModel(drafts={PostCopy: PostCopy(caption="Mesa", hashtags=[])})
    events: list[Event] = []
    channel = FakeChannel()
    posts, background = maker(model, CountingImageGen(), photos, store=boot(sessions, storage))

    started = await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1", "f2"], "style": "photos"},
        channel,
        recorder(events),
    )
    assert started["status"] == "generating"
    await background.join()

    assert [type(event) for event in events] == [PostFailed]
    assert channel.images == []
    assert [key for key in storage.objects if key.startswith(RENDERS_BUCKET)] == []
    async with sessions() as db:
        assert (await db.scalars(select(PostRow))).all() == []


async def test_dropping_a_new_version_leaves_the_images_it_shares(sessions: Sessions) -> None:
    await add_business(sessions)
    storage = FakeStorage()
    lifecycle = boot(sessions, storage)
    old = new_post()
    await lifecycle.add(old)
    new = new_post(status="generating", images_from=old.id)
    await lifecycle.add(new)

    await lifecycle.drop(SENDER, new.id)

    assert await status_of(sessions, new.id) is None
    assert await lifecycle.images(old) == [b"0"]


async def test_an_image_link_works_with_an_empty_memory(sessions: Sessions) -> None:
    await add_business(sessions)
    storage = FakeStorage()
    post = new_post()
    await boot(sessions, storage).add(post)
    images = PublicImages()
    images.serve_from(DbPosts(sessions, storage).image)
    token = post.images[0].path.removeprefix("/media/").removesuffix(".jpg")

    assert await images.find(token) == b"0"
    assert await images.find("A" * 32) is None
    storage.objects.clear()
    assert await images.find(token) == b"0"  # kept in memory: WhatsApp asks HEAD, then GET


async def test_recovery_never_republishes_and_gives_back_or_forgets_the_rest(
    sessions: Sessions,
) -> None:
    await add_business(sessions)
    storage = FakeStorage()
    lifecycle = boot(sessions, storage)
    publishing, revising, approved, generating, young = [new_post() for _ in range(5)]
    generating.status = young.status = "generating"
    for post in (publishing, revising, approved, generating, young):
        await lifecycle.add(post)
    for post in (publishing, approved):
        await lifecycle.approve(SENDER, post.id)
    token = await lifecycle.authorize_tap(SENDER, publishing.id)
    assert isinstance(token, ApprovedPost)
    await lifecycle.begin_publish(token)
    assert await lifecycle.begin_revision(SENDER, revising.id)
    assert await lifecycle.begin_revision(SENDER, approved.id)
    for post in (revising, approved, generating):
        await age(sessions, post.id)

    store = DbPosts(sessions, storage)
    await store.recover(at_boot=False)
    assert await status_of(sessions, publishing.id) == "publishing"  # young: it may be running
    await store.recover(at_boot=True)

    assert await status_of(sessions, publishing.id) == "publish_pending"
    assert await status_of(sessions, revising.id) == "pending_approval"
    assert await status_of(sessions, approved.id) == "approved"
    assert await status_of(sessions, generating.id) is None
    assert await status_of(sessions, young.id) == "generating"
    assert not [key for key in storage.objects if uuid.UUID(generating.id).urn[9:] in key]
    # A process still draining records its late result from there
    late = await lifecycle.get(SENDER, publishing.id)
    assert late is not None
    await lifecycle.published(late, "https://instagram.test/p/1", "ext-1")
    assert await status_of(sessions, publishing.id) == "published"


async def test_the_recovery_service_checks_until_it_is_stopped(sessions: Sessions) -> None:
    await add_business(sessions)
    storage = FakeStorage()
    post = new_post(status="generating")
    await boot(sessions, storage).add(post)
    await age(sessions, post.id)
    recovery = PostRecovery(DbPosts(sessions, storage), every_s=0.01)
    background = BackgroundWork()
    service = background.start_service(recovery.run(), "post recovery")

    async with asyncio.timeout(5):
        while await status_of(sessions, post.id) is not None:
            await asyncio.sleep(0.01)
        recovery.stop()
        await service


async def test_a_video_stays_in_memory_beside_the_stored_posts(sessions: Sessions) -> None:
    await add_business(sessions)
    store = DbPosts(sessions, FakeStorage(), InMemoryPosts())
    image = new_post(created_at=local_now() - timedelta(minutes=1))
    video = Post("abcdef12", SENDER, [], "Reel", video=PostVideo("/media/v.mp4", b"mp4"))
    await store.add(video)
    await store.add(image)

    assert [post.id for post in await store.all(SENDER)] == [image.id, video.id]
    moved = await store.move(SENDER, video.id, frozenset({"pending_approval"}), "discarded")
    assert moved is video
    async with sessions() as db:
        assert len((await db.scalars(select(PostRow))).all()) == 1


async def test_a_replaced_video_and_a_replaced_post_are_both_retired(sessions: Sessions) -> None:
    await add_business(sessions)
    lifecycle = boot(sessions, FakeStorage())
    old, first = new_post(), new_post(status="generating")
    video = Post("abcdef12", SENDER, [], "Reel", video=PostVideo("/media/v.mp4", b"mp4"))
    second = new_post(status="generating")
    for post in (old, first, video, second):
        await lifecycle.add(post)

    assert await lifecycle.deliver(SENDER, first.id, old.id)
    assert await lifecycle.deliver(SENDER, second.id, video.id)

    assert await status_of(sessions, old.id) == "replaced"
    assert video.status == "replaced"
    assert [post.id for post in await lifecycle.pending(SENDER)] == [first.id, second.id]


async def test_the_new_columns_are_closed_with_their_tables(sessions: Sessions) -> None:
    async with sessions() as db:
        secured = await db.scalars(
            text("select relrowsecurity from pg_class where relname in ('posts', 'post_slides')")
        )
        assert secured.all() == [True, True]


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("select", {}, Exception("server closed the connection")),
        ConnectionRefusedError(),  # how asyncpg reports a database that is down
    ],
)
def test_an_image_that_cannot_be_read_now_answers_503_and_a_bad_token_404(
    error: Exception,
) -> None:
    async def broken(token: str) -> bytes | None:
        raise error

    images = PublicImages()
    images.serve_from(broken)
    app.dependency_overrides[get_public_images] = lambda: images
    app.dependency_overrides[get_inbound_handler] = lambda: None
    try:
        with TestClient(app) as client:
            assert client.get(f"/media/{'A' * 32}.jpg").status_code == 503
            assert client.get("/media/not-a-token.jpg").status_code == 404
    finally:
        app.dependency_overrides.clear()
