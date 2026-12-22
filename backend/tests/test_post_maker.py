import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO
from typing import Any, override

import httpx
import pytest
from PIL import Image
from sqlalchemy.exc import SQLAlchemyError

from app.agents.schemas import BrandBrain
from app.background import BackgroundWork
from app.channels.base import ChannelError
from app.conversation.approval import publish_offer
from app.conversation.events import Event, Notify, PostFailed, PostSent, fallback
from app.conversation.outbound import WHATSAPP_CAPTION_MAX
from app.conversation.photos import LOCAL_TZ, InMemoryPhotos
from app.copy import messages_es
from app.imagegen.base import GeneratedImage, ImageGenBlocked, ImageGenPort
from app.knowledge.base import BusinessKnowledge, CatalogItem, Note
from app.media.images import POST_SIZE, image_size
from app.media.public import PublicImages
from app.posts.critic import DesignCritic, DesignReview, SlideReview
from app.posts.drafts import SYSTEM_PROMPT, CarouselDraft, PostCopy, PostDrafter, SlideDraft
from app.posts.lifecycle import PostLifecycle
from app.posts.maker import PostMaker
from app.posts.store import InMemoryPosts, Post, PostImage
from app.rendering.base import RenderedSlide, RendererPort, SlideRender
from app.rendering.mock import MockRenderer
from app.rendering.takumi import TakumiRenderer
from tests.conftest import make_image
from tests.fakes import CountingImageGen, FakeChannel, ScriptedModel, SequenceModel, brand_brain

SENDER = "59899000001"
NOON = datetime(2026, 10, 17, 12, 0, tzinfo=LOCAL_TZ)
POST_TEXT = "Mesa de roble a medida\n\n#muebles #roble"
PHOTO_SIZES = [(100, 100), (120, 100), (140, 100)]
JPEG = make_image((1080, 1350))
JPEG_HEADERS = {"content-type": "image/jpeg"}


@dataclass
class FakeKnowledge:
    """What the Agency knows about SENDER's Business; nothing for anyone else."""

    known: BusinessKnowledge
    asked: list[str]
    linked: list[CatalogItem]
    asked_products: list[list[uuid.UUID]]

    def __init__(self, known: BusinessKnowledge, linked: list[CatalogItem] | None = None) -> None:
        self.known = known
        self.asked = []
        self.linked = linked or []
        self.asked_products = []

    async def of(self, sender: str) -> BusinessKnowledge:
        self.asked.append(sender)
        return self.known if sender == SENDER else BusinessKnowledge()

    async def products(self, sender: str, asset_ids: list[uuid.UUID]) -> list[CatalogItem]:
        self.asked_products.append(asset_ids)
        return self.linked if sender == SENDER else []


def carousel_draft(slides: int, family: str = "editorial") -> CarouselDraft:
    return CarouselDraft(
        caption="Mesa de roble a medida",
        hashtags=["#muebles", "#roble"],
        family=family,
        style_prompt="warm",
        style_notes="cálido",
        slides=[
            SlideDraft(
                role="content",
                kicker=f"Tip {n}",
                headline=f"Slide {n}",
                body="",
                scene_prompt=f"scene {n}",
            )
            for n in range(1, slides + 1)
        ],
    )


async def drop(sender: str, event: Event, channel: object) -> None:
    """A notify for tests that don't look at the events."""


def recorder(events: list[Event]) -> Notify:
    async def record(sender: str, event: Event, channel: object) -> None:
        events.append(event)

    return record


def maker(
    model: ScriptedModel,
    image_gen: ImageGenPort,
    photos: InMemoryPhotos,
    images: PublicImages | None = None,
    max_posts_per_day: int = 5,
    store: PostLifecycle | None = None,
    brand: BrandBrain | None = None,
    renderer: RendererPort | None = None,
    notes: list[str] | None = None,
    trend_notes: str | None = None,
    knowledge: FakeKnowledge | None = None,
    deadline_s: float = 240,
    critic: DesignCritic | None = None,
) -> tuple[PostMaker, BackgroundWork]:
    """A maker and the background work to join."""
    background = BackgroundWork()
    posts = PostMaker(
        PostDrafter(model),
        image_gen,
        renderer or MockRenderer(),
        photos,
        images or PublicImages(),
        store or PostLifecycle(),
        "https://backend.test/",
        max_posts_per_day=max_posts_per_day,
        knowledge=knowledge
        or FakeKnowledge(
            BusinessKnowledge(
                brand=brand,
                notes=[Note(f"n{n}", text) for n, text in enumerate(notes or [], start=1)],
                trend_notes=trend_notes,
            )
        ),
        now=lambda: NOON,
        critic=critic,
        background=background,
        deadline_s=deadline_s,
        send_retry_pause_s=0,
    )
    return posts, background


@pytest.fixture
def photos() -> InMemoryPhotos:
    store = InMemoryPhotos(now=lambda: NOON)
    for size in PHOTO_SIZES:
        store.add(SENDER, make_image(size), None)
    return store


def captions(channel: FakeChannel) -> list[str | None]:
    return [caption for _, _, caption in channel.images]


async def test_photos_as_they_are_make_a_carousel_with_the_text_on_the_first(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(
        drafts={
            PostCopy: PostCopy(caption="Mesa de roble a medida", hashtags=["#muebles", "#roble"])
        }
    )
    image_gen, channel, images = CountingImageGen(), FakeChannel(), PublicImages()
    posts, background = maker(model, image_gen, photos, images)

    result = await posts.create_post(
        SENDER,
        {"brief": "muebles", "asset_ids": ["f1", "f2", "f3"], "style": "photos"},
        channel,
        drop,
    )
    await background.join()

    assert result["status"] == "generating"
    assert captions(channel) == [f"1/3\n\n{POST_TEXT}", "2/3", "3/3"]
    assert channel.sent == []
    assert image_gen.calls == []
    token = channel.images[0][1].removeprefix("https://backend.test/media/").removesuffix(".jpg")
    assert image_size(images.get(token)) == POST_SIZE
    assert [part["type"] for part in model.structured_calls[0]] == [
        "text",
        "image",
        "image",
        "image",
    ]


@pytest.mark.parametrize("style", ["photos", "design"])
async def test_the_post_is_written_with_the_owners_brand_brain(
    photos: InMemoryPhotos, style: str
) -> None:
    brand = brand_brain(
        voice=brand_brain().voice.model_copy(update={"dont": ["No usar 'barato'"]}),
        constraints=["Sin mostrar caras"],
    )
    model = ScriptedModel(
        drafts={
            PostCopy: PostCopy(caption="Mesa de roble a medida", hashtags=["#muebles"]),
            CarouselDraft: carousel_draft(3),
        }
    )
    posts, background = maker(model, CountingImageGen(), photos, brand=brand)

    await posts.create_post(
        SENDER,
        {"brief": "muebles", "asset_ids": ["f1", "f2", "f3"], "style": style},
        FakeChannel(),
        drop,
    )
    await background.join()

    [system] = model.structured_systems
    assert system.startswith(SYSTEM_PROMPT)
    brain = system.removeprefix(SYSTEM_PROMPT)
    assert "<brand_brain>" in brain
    assert "No usar 'barato'" in brain
    assert "Sin mostrar caras" in brain
    assert "#111111" in brain
    assert "luz natural" in brain
    assert brand.whatsapp_summary not in brain
    assert "preferred_time" not in brain


async def test_without_a_brand_brain_the_post_gets_the_plain_instructions(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(
        drafts={PostCopy: PostCopy(caption="Mesa de roble a medida", hashtags=["#muebles"])}
    )
    posts, background = maker(model, CountingImageGen(), photos)

    await posts.create_post(
        SENDER, {"brief": "muebles", "asset_ids": ["f1"], "style": "photos"}, FakeChannel(), drop
    )
    await background.join()

    assert model.structured_systems == [SYSTEM_PROMPT]


async def test_a_post_goes_without_the_brand_brain_when_nothing_is_known(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(
        drafts={PostCopy: PostCopy(caption="Mesa de roble a medida", hashtags=["#muebles"])}
    )
    events: list[Event] = []
    posts, background = maker(
        model,
        CountingImageGen(),
        photos,
        knowledge=FakeKnowledge(BusinessKnowledge()),
    )

    await posts.create_post(
        SENDER,
        {"brief": "muebles", "asset_ids": ["f1"], "style": "photos"},
        FakeChannel(),
        recorder(events),
    )
    await background.join()

    assert model.structured_systems == [SYSTEM_PROMPT]
    assert [type(event) for event in events] == [PostSent]


async def test_the_senders_trend_notes_reach_the_draft(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(drafts={PostCopy: PostCopy(caption="Mesa", hashtags=[])})
    knowledge = FakeKnowledge(BusinessKnowledge(trend_notes="- [hook] Pieza heredable."))
    posts, background = maker(model, CountingImageGen(), photos, knowledge=knowledge)
    await posts.create_post(
        SENDER, {"brief": "mesa", "asset_ids": ["f1"], "style": "photos"}, FakeChannel(), drop
    )
    await background.join()

    assert knowledge.asked == [SENDER]
    assert '"- [hook] Pieza heredable."' in model.structured_calls[0][0]["text"]


async def test_the_latest_kept_captions_reach_the_draft_newest_first(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={PostCopy: PostCopy(caption="Mesa", hashtags=[])})
    store = PostLifecycle()
    for n, status in enumerate(["published", "discarded", "published", "pending_approval"], 1):
        await store.add(
            Post(f"p{n}", SENDER, [PostImage("a.jpg", b"x")], f"Caption {n}", status=status)  # pyright: ignore[reportArgumentType]
        )
    posts, background = maker(model, CountingImageGen(), photos, store=store)
    await posts.create_post(
        SENDER, {"brief": "mesa", "asset_ids": ["f1"], "style": "photos"}, FakeChannel(), drop
    )
    await background.join()

    request = model.structured_calls[0][0]["text"]
    assert request.index("Caption 4") < request.index("Caption 3") < request.index("Caption 1")
    assert "Caption 2" not in request


async def test_a_post_being_revised_is_not_a_recent_caption(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(drafts={PostCopy: PostCopy(caption="Mesa", hashtags=[])})
    store = PostLifecycle()
    await store.add(
        Post("p1", SENDER, [PostImage("a.jpg", b"x")], "Kept caption", status="published")
    )
    await store.add(
        Post("p2", SENDER, [PostImage("a.jpg", b"x")], "Old version", status="revising")
    )
    posts, background = maker(model, CountingImageGen(), photos, store=store)
    await posts.create_post(
        SENDER, {"brief": "mesa", "asset_ids": ["f1"], "style": "photos"}, FakeChannel(), drop
    )
    await background.join()

    request = model.structured_calls[0][0]["text"]
    assert "Kept caption" in request
    assert "Old version" not in request


async def test_one_photo_is_a_single_image_post_without_numbering(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(
        drafts={
            PostCopy: PostCopy(caption="Mesa de roble a medida", hashtags=["#muebles", "#roble"])
        }
    )
    channel = FakeChannel()
    posts, background = maker(model, CountingImageGen(), photos)

    await posts.create_post(
        SENDER, {"brief": "mesa", "asset_ids": ["f2"], "style": "photos"}, channel, drop
    )
    await background.join()

    assert captions(channel) == [POST_TEXT]


async def test_a_design_of_several_photos_builds_each_slide_from_its_photo(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3)})
    image_gen, channel = CountingImageGen(), FakeChannel()
    posts, background = maker(model, image_gen, photos)

    await posts.create_post(
        SENDER,
        {"brief": "muebles", "asset_ids": ["f1", "f2", "f3"], "style": "design"},
        channel,
        drop,
    )
    await background.join()

    assert captions(channel) == [f"1/3\n\n{POST_TEXT}", "2/3", "3/3"]
    assert [[image_size(ref) for ref in refs] for refs in image_gen.references] == [
        [size] for size in PHOTO_SIZES
    ]
    assert "Each slide is built from its own photo" in model.structured_calls[0][0]["text"]


async def test_a_design_with_a_slide_count_uses_all_photos_on_every_slide(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(5)})
    image_gen, channel = CountingImageGen(), FakeChannel()
    posts, background = maker(model, image_gen, photos)

    await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1"], "style": "design", "slide_count": 3},
        channel,
        drop,
    )
    await background.join()

    assert len(channel.images) == 3
    assert "(cover slide)" in image_gen.calls[0]
    assert all(len(refs) == 1 for refs in image_gen.references)


async def test_a_sent_design_emits_an_event_with_its_headlines_and_text(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(2)})
    events: list[Event] = []
    posts, background = maker(model, CountingImageGen(), photos)

    result = await posts.create_post(
        SENDER,
        {"brief": "m", "asset_ids": ["f1", "f2"], "style": "design"},
        FakeChannel(),
        recorder(events),
    )
    await background.join()

    assert events == [
        PostSent(result["post_id"], 2, "design", ("f1", "f2"), ("Slide 1", "Slide 2"), POST_TEXT)
    ]
    text = events[0].note()
    assert text.startswith(f"[post {result['post_id']} sent to the Owner] 2 image(s), design")
    assert "from photos f1 f2" in text
    assert 'Slide headlines: 1 "Slide 1"; 2 "Slide 2"' in text
    assert f'Text: "{POST_TEXT}"' in text


async def test_the_event_is_sent_once_the_guard_is_free(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(1)})
    channel = FakeChannel()
    posts, background = maker(model, CountingImageGen(), photos)
    seen: list[tuple[str, Event, bool]] = []

    async def notify(sender: str, event: Event, to: object) -> None:
        assert to is channel
        # The guard is free, so an Owner turn can ask for another post meanwhile.
        seen.append((sender, event, SENDER in posts._generating))

    result = await posts.create_post(
        SENDER, {"brief": "m", "asset_ids": ["f1"], "style": "design"}, channel, notify
    )
    await background.join()

    [(sender, event, generating)] = seen
    assert (sender, generating) == (SENDER, False)
    assert isinstance(event, PostSent) and event.post_id == result["post_id"]


async def test_a_failing_notify_is_not_a_failed_post(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(1)})
    channel = FakeChannel()
    posts, background = maker(model, CountingImageGen(), photos)

    async def notify(sender: str, event: Event, to: object) -> None:
        raise RuntimeError("boom")

    await posts.create_post(
        SENDER, {"brief": "m", "asset_ids": ["f1"], "style": "design"}, channel, notify
    )
    await background.join()

    assert channel.sent == []  # no failure message: the post arrived
    assert len(channel.images) == 1


async def test_a_text_too_long_for_a_caption_follows_the_images(photos: InMemoryPhotos) -> None:
    long_caption = "a" * WHATSAPP_CAPTION_MAX
    model = ScriptedModel(drafts={PostCopy: PostCopy(caption=long_caption, hashtags=[])})
    channel = FakeChannel()
    posts, background = maker(model, CountingImageGen(), photos)

    await posts.create_post(
        SENDER, {"brief": "m", "asset_ids": ["f1", "f2"], "style": "photos"}, channel, drop
    )
    await background.join()

    assert captions(channel) == ["1/2", "2/2"]
    assert channel.sent == [(SENDER, long_caption)]


async def test_a_failed_generation_emits_the_failure_and_frees_the_guard(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(1)})
    channel, image_gen, events = FakeChannel(), CountingImageGen(fail=True), []
    posts, background = maker(model, image_gen, photos)
    request = {"brief": "mesa", "asset_ids": ["f1"], "style": "design"}

    result = await posts.create_post(SENDER, request, channel, recorder(events))
    await background.join()

    assert channel.sent == []  # the orchestrator tells the Owner, not the maker
    assert events == [PostFailed(result["post_id"], "design", ("f1",), "mesa")]
    assert "Nothing reached the Owner" in events[0].note()
    assert (await posts.create_post(SENDER, request, channel, recorder(events)))[
        "status"
    ] == "generating"
    await background.join()


async def test_only_designs_count_toward_the_daily_limit(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(
        drafts={
            PostCopy: PostCopy(caption="c", hashtags=[]),
            CarouselDraft: carousel_draft(1),
        }
    )
    posts, background = maker(model, CountingImageGen(), photos, max_posts_per_day=1)
    as_they_are = {"brief": "m", "asset_ids": ["f1"], "style": "photos"}
    design = {"brief": "m", "asset_ids": ["f1"], "style": "design"}

    results = []
    for arguments in (as_they_are, as_they_are, design, as_they_are, design):
        results.append(await posts.create_post(SENDER, arguments, FakeChannel(), drop))
        await background.join()

    assert [result.get("error") for result in results] == [None, None, None, None, "daily_limit"]


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"brief": "mesa", "asset_ids": ["f9"], "style": "photos"}, "unknown_asset"),
        ({"brief": "mesa", "asset_ids": [], "style": "photos"}, "no_photos"),
        ({"brief": "mesa", "asset_ids": ["f1"]}, "invalid_arguments"),
        ({"brief": "mesa", "asset_ids": ["f1"], "style": "reel"}, "invalid_arguments"),
        (
            {"brief": "mesa", "asset_ids": ["f1"], "style": "design", "slide_count": 11},
            "invalid_arguments",
        ),
    ],
)
async def test_bad_requests_start_nothing(
    photos: InMemoryPhotos, arguments: dict[str, object], error: str
) -> None:
    image_gen = CountingImageGen()
    posts, background = maker(ScriptedModel(), image_gen, photos)

    result = await posts.create_post(SENDER, arguments, FakeChannel(), drop)
    await background.join()

    assert result["error"] == error
    assert image_gen.calls == []


def test_recent_photos_expire_and_skip_used_ones() -> None:
    now = NOON
    photos = InMemoryPhotos(now=lambda: now)
    first = photos.add(SENDER, b"1", "mesa")
    photos.add(SENDER, b"2", None)
    first.used = True

    assert [photo.id for photo in photos.recent(SENDER)] == ["f2"]
    assert photos.find(SENDER, ["f1", "f7"]) == ([first], ["f7"])

    now = NOON + timedelta(minutes=31)
    assert photos.recent(SENDER) == []
    assert photos.find(SENDER, ["f1"]) == ([], ["f1"])


def test_photo_ids_are_not_reused_after_the_cap() -> None:
    photos = InMemoryPhotos(max_photos=2, now=lambda: NOON)
    for n in range(3):
        photos.add(SENDER, bytes([n]), None)

    assert [photo.id for photo in photos.recent(SENDER)] == ["f2", "f3"]


def photos_model() -> ScriptedModel:
    copy = PostCopy(caption="Mesa de roble a medida", hashtags=["#muebles", "#roble"])
    return ScriptedModel(drafts={PostCopy: copy})


async def test_a_sent_post_waits_for_approval_with_its_images_in_order(
    photos: InMemoryPhotos,
) -> None:
    store, channel = PostLifecycle(), FakeChannel()
    posts, background = maker(photos_model(), CountingImageGen(), photos, store=store)

    result = await posts.create_post(
        SENDER, {"brief": "mesa", "asset_ids": ["f1", "f2", "f3"], "style": "photos"}, channel, drop
    )
    await background.join()

    [post] = await store.pending(SENDER)
    assert post.id == result["post_id"]
    assert (post.format, post.caption) == ("carousel", POST_TEXT)
    assert [f"https://backend.test{image.path}" for image in post.images] == [
        url for _, url, _ in channel.images
    ]


async def test_a_single_photo_is_stored_as_an_image_post(photos: InMemoryPhotos) -> None:
    store = PostLifecycle()
    posts, background = maker(photos_model(), CountingImageGen(), photos, store=store)

    await posts.create_post(
        SENDER, {"brief": "mesa", "asset_ids": ["f2"], "style": "photos"}, FakeChannel(), drop
    )
    await background.join()

    assert [post.format for post in await store.pending(SENDER)] == ["image"]


async def test_a_failed_generation_stores_nothing(photos: InMemoryPhotos) -> None:
    store = PostLifecycle()
    posts, background = maker(photos_model(), CountingImageGen(fail=True), photos, store=store)

    await posts.create_post(
        SENDER, {"brief": "mesa", "asset_ids": ["f1"], "style": "design"}, FakeChannel(), drop
    )
    await background.join()

    assert await store.pending(SENDER) == []


async def test_the_remade_post_replaces_the_old_one_only_once_it_is_sent(
    photos: InMemoryPhotos,
) -> None:
    store = PostLifecycle()
    old = Post("old", SENDER, [PostImage("/media/x.jpg", b"x")], "caption")
    await store.add(old)
    posts, background = maker(photos_model(), CountingImageGen(), photos, store=store)

    await posts.create_post(
        SENDER,
        {"brief": "otro título", "asset_ids": ["f1"], "style": "photos", "replaces": "old"},
        FakeChannel(),
        drop,
    )
    assert old.status == "revising"  # locked while its new version is made
    await background.join()

    assert old.status == "replaced"
    assert [post.id for post in await store.pending(SENDER)] != ["old"]
    assert len(await store.pending(SENDER)) == 1


async def test_replacing_something_unknown_or_not_pending_is_ignored(
    photos: InMemoryPhotos,
) -> None:
    store = PostLifecycle()
    published = Post("done", SENDER, [PostImage("/media/x.jpg", b"x")], "caption", "published")
    await store.add(published)
    posts, background = maker(photos_model(), CountingImageGen(), photos, store=store)

    for replaces in ("done", "nope"):
        await posts.create_post(
            SENDER,
            {"brief": "mesa", "asset_ids": ["f1"], "style": "photos", "replaces": replaces},
            FakeChannel(),
            drop,
        )
        await background.join()

    assert published.status == "published"
    assert len(await store.pending(SENDER)) == 2


async def test_a_publishing_post_is_never_dropped_to_make_room() -> None:
    store = PostLifecycle(InMemoryPosts(max_per_sender=2))
    busy = Post("busy", SENDER, [], "c", "publishing")
    for post in (busy, Post("a", SENDER, [], "c"), Post("b", SENDER, [], "c")):
        await store.add(post)

    assert await store.get(SENDER, "busy") is busy
    assert await store.get(SENDER, "a") is None
    assert await store.get(SENDER, "b") is not None


LOGO_RED = (220, 0, 0)


def bottom_right_pixel(data: bytes) -> tuple[int, int, int]:
    """A pixel inside the logo's corner: 4% margin, then into the logo."""
    with Image.open(BytesIO(data)) as image:
        return image.convert("RGB").getpixel((image.width - 60, image.height - 60))


async def test_a_post_with_the_logo_stamps_it_on_every_image(photos: InMemoryPhotos) -> None:
    photos.set_logo(SENDER, make_image((300, 120), color="#dc0000", format="PNG"))
    model = ScriptedModel(drafts={PostCopy: PostCopy(caption="Mesa", hashtags=["#muebles"])})
    store = PostLifecycle()
    posts, background = maker(model, CountingImageGen(), photos, store=store)

    result = await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1", "f2"], "style": "photos", "with_logo": True},
        FakeChannel(),
        drop,
    )
    await background.join()

    post = await store.get(SENDER, result["post_id"])
    assert post is not None and post.with_logo
    for image in post.images:
        red, green, blue = bottom_right_pixel(image.data)
        assert red > 180 and green < 60 and blue < 60


async def test_a_design_hands_the_logo_to_the_template_instead_of_stamping_it(
    photos: InMemoryPhotos,
) -> None:
    photos.set_logo(SENDER, make_image((300, 120), color="#dc0000", format="PNG"))
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(2)})
    renderer, store = MockRenderer(), PostLifecycle()
    posts, background = maker(model, CountingImageGen(), photos, store=store, renderer=renderer)

    result = await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1", "f2"], "style": "design", "with_logo": True},
        FakeChannel(),
        drop,
    )
    await background.join()

    assert [slide.logo is not None for slide in renderer.slides] == [True, True]
    assert renderer.slides[0].logo is not None and renderer.slides[0].logo.tone == "dark"
    post = await store.get(SENDER, result["post_id"])
    assert post is not None
    assert all(bottom_right_pixel(image.data)[0] < 180 for image in post.images)


async def test_every_designed_slide_is_rendered_from_its_copy_and_the_brand(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3, family="numbers")})
    renderer = MockRenderer()
    posts, background = maker(
        model, CountingImageGen(), photos, brand=brand_brain(), renderer=renderer
    )

    await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1", "f2", "f3"], "style": "design"},
        FakeChannel(),
        drop,
    )
    await background.join()

    assert [(s.family, s.index, s.count, s.role) for s in renderer.slides] == [
        ("numbers", 1, 3, "cover"),
        ("numbers", 2, 3, "content"),
        ("numbers", 3, 3, "content"),
    ]
    second = renderer.slides[1]
    assert (second.kicker, second.headline, second.body) == ("Tip 2", "Slide 2", None)
    assert all(s.logo is None for s in renderer.slides)
    assert renderer.slides[0].brand.name == brand_brain().business_name


async def test_a_panorama_built_from_one_photo_per_slide_falls_back_to_editorial(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3, family="panorama")})
    image_gen, renderer = CountingImageGen(), MockRenderer()
    posts, background = maker(model, image_gen, photos, renderer=renderer)

    await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1", "f2", "f3"], "style": "design"},
        FakeChannel(),
        drop,
    )
    await background.join()

    assert {slide.family for slide in renderer.slides} == {"editorial"}
    assert len(image_gen.calls) == 3


async def test_a_post_with_the_logo_without_one_is_refused(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(drafts={PostCopy: PostCopy(caption="Mesa", hashtags=["#muebles"])})
    channel = FakeChannel()
    posts, background = maker(model, CountingImageGen(), photos)

    result = await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1"], "style": "photos", "with_logo": True},
        channel,
        drop,
    )

    assert result == {"error": "no_logo"}
    assert channel.images == []
    assert model.structured_calls == []


async def sent_design(store: PostLifecycle, photos: InMemoryPhotos) -> Post:
    found, _ = photos.find(SENDER, ["f1", "f2"])
    post = Post(
        "old",
        SENDER,
        [PostImage("/media/a.jpg", make_image((1080, 1350))), PostImage("/media/b.jpg", b"")],
        "Mesa de roble\n\n#muebles",
        brief="mesa nueva",
        style="design",
        source_photos=found,
        headlines=["Roble macizo", "Hecha a mano"],
        style_prompt="warm, beige",
    )
    await store.add(post)
    return post


async def test_a_caption_change_keeps_the_images_and_generates_nothing(
    photos: InMemoryPhotos,
) -> None:
    store, image_gen, channel = PostLifecycle(), CountingImageGen(), FakeChannel()
    events: list[Event] = []
    old = await sent_design(store, photos)
    posts, background = maker(photos_model(), image_gen, photos, store=store, max_posts_per_day=0)

    result = await posts.revise_post(
        SENDER,
        {"post_id": "old", "change": "más corto", "part": "caption"},
        channel,
        recorder(events),
    )
    await background.join()

    assert result["status"] == "generating"
    assert image_gen.calls == []  # not even the daily limit applies
    [new] = await store.pending(SENDER)
    assert [image.data for image in new.images] == [image.data for image in old.images]
    assert (new.headlines, new.style_prompt) == (old.headlines, old.style_prompt)
    assert new.brief == "mesa nueva\nCambio: más corto"
    assert old.status == "replaced"
    assert isinstance(events[0], PostSent)


async def test_an_image_change_regenerates_the_design_from_the_previous_one(
    photos: InMemoryPhotos,
) -> None:
    store, image_gen = PostLifecycle(), CountingImageGen()
    await sent_design(store, photos)
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(2)})
    posts, background = maker(model, image_gen, photos, store=store)

    await posts.revise_post(
        SENDER, {"post_id": "old", "change": "fondo verde", "part": "images"}, FakeChannel(), drop
    )
    await background.join()

    request = model.structured_calls[0][0]["text"]
    assert "<previous_version>" in request
    assert "style_prompt: warm, beige" in request
    assert request.count('The Owner asked for this change: "fondo verde".') == 1
    assert len(image_gen.calls) == 2


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"post_id": "nope", "change": "x", "part": "caption"}, "unknown_post"),
        ({"post_id": "mine", "change": "x", "part": "images"}, "photos_as_they_are"),
        ({"post_id": "done", "change": "x", "part": "caption"}, "post_not_pending"),
        ({"post_id": "mine", "change": "", "part": "caption"}, "invalid_arguments"),
    ],
)
async def test_bad_revisions_start_nothing(
    photos: InMemoryPhotos, arguments: dict[str, str], error: str
) -> None:
    store, image_gen = PostLifecycle(), CountingImageGen()
    await store.add(Post("mine", SENDER, [PostImage("/media/x.jpg", b"x")], "caption"))
    await store.add(Post("done", SENDER, [PostImage("/media/y.jpg", b"y")], "caption", "published"))
    posts, background = maker(photos_model(), image_gen, photos, store=store)

    assert (await posts.revise_post(SENDER, arguments, FakeChannel(), drop))["error"] == error


async def test_a_remake_by_create_post_shows_the_old_version(photos: InMemoryPhotos) -> None:
    store, model = PostLifecycle(), photos_model()
    await store.add(
        Post("old", SENDER, [PostImage("/media/x.jpg", b"x")], "Texto viejo", brief="mesa")
    )
    posts, background = maker(model, CountingImageGen(), photos, store=store)

    await posts.create_post(
        SENDER,
        {"brief": "con la otra foto", "asset_ids": ["f2"], "style": "photos", "replaces": "old"},
        FakeChannel(),
        drop,
    )
    await background.join()

    request = model.structured_calls[0][0]["text"]
    assert 'Text: "Texto viejo"' in request
    assert request.endswith("The brief above says what the Owner wants changed.")


async def test_the_owners_notes_reach_the_post_writer(photos: InMemoryPhotos) -> None:
    model = photos_model()

    posts, background = maker(
        model, CountingImageGen(), photos, notes=["Siempre mencionar el envío gratis"]
    )
    arguments = {"brief": "mesa", "asset_ids": ["f1"], "style": "photos"}
    await posts.create_post(SENDER, arguments, FakeChannel(), drop)
    await background.join()

    assert "- Siempre mencionar el envío gratis" in model.structured_systems[0]


TABLE = CatalogItem("Mesa Ñandubay", "$U 12.000", "Enchapada en roble, 1,80 m")
TABLE_ASSET = uuid.uuid4()


def products_in(request: str) -> str:
    return request[request.index("<products>") : request.index("</products>")]


@pytest.mark.parametrize(
    ("arguments", "draft"),
    [
        ({"style": "photos"}, PostCopy(caption="Mesa", hashtags=[])),
        ({"style": "design"}, carousel_draft(1)),
    ],
)
async def test_the_products_in_the_posts_photos_reach_the_draft(
    photos: InMemoryPhotos, arguments: dict[str, str], draft: PostCopy | CarouselDraft
) -> None:
    [linked, unlinked] = photos.find(SENDER, ["f1", "f2"])[0]
    linked.asset_id = TABLE_ASSET
    model = ScriptedModel(drafts={type(draft): draft})
    knowledge = FakeKnowledge(BusinessKnowledge(), linked=[TABLE])
    posts, background = maker(model, CountingImageGen(), photos, knowledge=knowledge)

    await posts.create_post(
        SENDER, {"brief": "mesa", "asset_ids": ["f1", "f2"]} | arguments, FakeChannel(), drop
    )
    await background.join()

    assert knowledge.asked_products == [[TABLE_ASSET]]
    products = products_in(model.structured_calls[0][0]["text"])
    assert '"name": "Mesa Ñandubay"' in products
    assert '"description": "Enchapada en roble, 1,80 m"' in products
    assert '"price": "$U 12.000"' in products
    assert unlinked.asset_id is None


async def test_a_caption_change_gets_the_products_too(photos: InMemoryPhotos) -> None:
    store = PostLifecycle()
    old = await sent_design(store, photos)
    old.source_photos[0].asset_id = TABLE_ASSET
    model = photos_model()
    knowledge = FakeKnowledge(BusinessKnowledge(), linked=[TABLE])
    posts, background = maker(model, CountingImageGen(), photos, store=store, knowledge=knowledge)

    await posts.revise_post(
        SENDER, {"post_id": "old", "change": "más corto", "part": "caption"}, FakeChannel(), drop
    )
    await background.join()

    assert knowledge.asked_products == [[TABLE_ASSET]]
    assert '"name": "Mesa Ñandubay"' in products_in(model.structured_calls[0][0]["text"])


async def test_photos_not_stored_as_brand_assets_have_no_products(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={PostCopy: PostCopy(caption="Mesa", hashtags=[])})
    knowledge = FakeKnowledge(BusinessKnowledge(), linked=[TABLE])
    posts, background = maker(model, CountingImageGen(), photos, knowledge=knowledge)

    await posts.create_post(
        SENDER, {"brief": "mesa", "asset_ids": ["f1"], "style": "photos"}, FakeChannel(), drop
    )
    await background.join()

    assert knowledge.asked_products == []
    assert "<products>" not in model.structured_calls[0][0]["text"]


@dataclass
class HangingImageGen:
    """An image service that never answers; counts the calls still waiting."""

    calls: int = 0
    waiting: int = 0

    async def generate(
        self,
        prompt: str,
        reference_images: list[bytes],
        style_image: bytes | None = None,
        *,
        aspect_ratio: str | None = None,
        image_size: str | None = None,
    ) -> GeneratedImage:
        self.calls += 1
        self.waiting += 1
        try:
            await asyncio.Event().wait()
        finally:
            self.waiting -= 1
        raise AssertionError("unreachable")


async def test_a_post_past_its_deadline_fails_and_frees_the_guard(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3)})
    image_gen, channel, events = HangingImageGen(), FakeChannel(), []
    posts, background = maker(model, image_gen, photos, deadline_s=0.05)
    request = {"brief": "mesa", "asset_ids": ["f1"], "style": "design", "slide_count": 3}

    result = await posts.create_post(SENDER, request, channel, recorder(events))
    await background.join()
    await asyncio.sleep(0.05)

    assert events == [PostFailed(result["post_id"], "design", ("f1",), "mesa", "deadline")]
    assert "too long" in events[0].note()
    assert (image_gen.calls, image_gen.waiting) == (1, 0)  # the cover, cancelled; no slide after
    assert channel.images == []
    assert (await posts.create_post(SENDER, request, channel, recorder(events)))[
        "status"
    ] == "generating"
    await background.join()


async def test_a_render_that_fails_once_keeps_the_scenes(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3)})
    image_gen, channel, events = CountingImageGen(), FakeChannel(), []
    answers = iter([httpx.Response(503)])

    def handle(request: httpx.Request) -> httpx.Response:
        return next(answers, httpx.Response(200, content=JPEG, headers=JPEG_HEADERS))

    renderer = TakumiRenderer.from_settings(
        "https://front.test", "s", transport=httpx.MockTransport(handle), retry_pause=(0, 0)
    )
    posts, background = maker(model, image_gen, photos, renderer=renderer)

    await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1"], "style": "design", "slide_count": 3},
        channel,
        recorder(events),
    )
    await background.join()

    assert [type(event) for event in events] == [PostSent]
    assert len(channel.images) == 3
    assert len(image_gen.calls) == 3  # each scene once


@pytest.mark.parametrize(
    ("answers", "renders"),
    [([httpx.Response(503), httpx.Response(502)], 2), ([httpx.Response(400)], 1)],
)
async def test_a_render_that_keeps_failing_fails_the_post(
    photos: InMemoryPhotos, answers: list[httpx.Response], renders: int
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(1)})
    events: list[Event] = []
    calls: list[httpx.Request] = []
    pending = iter(answers)

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return next(pending)

    renderer = TakumiRenderer.from_settings(
        "https://front.test", "s", transport=httpx.MockTransport(handle), retry_pause=(0, 0)
    )
    posts, background = maker(model, CountingImageGen(), photos, renderer=renderer)

    result = await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1"], "style": "design"},
        FakeChannel(),
        recorder(events),
    )
    await background.join()

    assert events == [PostFailed(result["post_id"], "design", ("f1",), "mesa", "renderer")]
    assert fallback(events[0]) == messages_es.JOB_FAILED
    assert len(calls) == renders


async def test_a_design_that_fails_before_reaching_the_owner_gives_back_the_daily_design(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(1)})
    image_gen = CountingImageGen(fail=True)
    posts, background = maker(model, image_gen, photos, max_posts_per_day=1)
    design = {"brief": "m", "asset_ids": ["f1"], "style": "design"}

    failed = await posts.create_post(SENDER, design, FakeChannel(), drop)
    await background.join()
    image_gen.fail = False
    sent = await posts.create_post(SENDER, design, FakeChannel(), drop)
    await background.join()

    assert failed["status"] == sent["status"] == "generating"
    assert await posts.create_post(SENDER, design, FakeChannel(), drop) == {"error": "daily_limit"}


class FailingSecondImage(FakeChannel):
    async def send_image(self, to: str, image_url: str, caption: str | None = None) -> str:
        if self.images:
            raise RuntimeError("whatsapp refused it")
        return await super().send_image(to, image_url, caption)


async def test_a_design_that_reached_the_owner_in_part_still_counts(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(2)})
    events: list[Event] = []
    posts, background = maker(model, CountingImageGen(), photos, max_posts_per_day=1)
    design = {"brief": "m", "asset_ids": ["f1"], "style": "design", "slide_count": 2}

    await posts.create_post(SENDER, design, FailingSecondImage(), recorder(events))
    await background.join()

    assert [type(event) for event in events] == [PostFailed]
    assert "1 of its 2 images reached the Owner" in events[0].note()
    assert "Nothing reached the Owner" not in events[0].note()
    assert await posts.create_post(SENDER, design, FakeChannel(), drop) == {"error": "daily_limit"}


async def test_a_design_cancelled_at_shutdown_gives_back_the_daily_design(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(1)})
    image_gen = CountingImageGen(gate=asyncio.Event())
    events: list[Event] = []
    posts, background = maker(model, image_gen, photos, max_posts_per_day=1)
    design = {"brief": "m", "asset_ids": ["f1"], "style": "design"}

    await posts.create_post(SENDER, design, FakeChannel(), recorder(events))
    while not image_gen.calls:
        await asyncio.sleep(0)
    await background.stop()

    assert events == []
    assert (await posts.create_post(SENDER, design, FakeChannel(), drop))["status"] == "generating"


def slide_fix(index: int, **changes: object) -> SlideReview:
    fields = {
        "index": index,
        "verdict": "fix",
        "problems": ["headline over the product"],
        "layout": "keep",
        "focus": "keep",
        "emphasis": "keep",
        "surface": "keep",
        "new_scene": False,
        "scene_note": "",
    }
    return SlideReview.model_validate(fields | changes)


async def design(posts: PostMaker, background: BackgroundWork, channel: FakeChannel) -> None:
    await posts.create_post(
        SENDER,
        {"brief": "muebles", "asset_ids": ["f1", "f2", "f3"], "style": "design"},
        channel,
        drop,
    )
    await background.join()


async def test_the_critics_layout_fix_is_rendered_before_the_owner_sees_the_post(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3)})
    critic = SequenceModel([DesignReview(slides=[slide_fix(2, layout="quote", focus="top")])])
    image_gen, channel, renderer = CountingImageGen(), FakeChannel(), MockRenderer()
    posts, background = maker(
        model, image_gen, photos, renderer=renderer, critic=DesignCritic(critic)
    )

    await design(posts, background, channel)

    assert len(renderer.slides) == 6
    second = renderer.slides[4]
    assert (second.index, second.layout, second.focus) == (2, "quote", "top")
    assert len(image_gen.calls) == 3
    assert len(channel.images) == 3


async def test_a_broken_scene_is_generated_again_from_its_own_photo(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3)})
    fixes = [slide_fix(3, new_scene=True, scene_note="no letters on the wall")]
    critic = SequenceModel([DesignReview(slides=fixes)])
    image_gen, channel = CountingImageGen(), FakeChannel()
    posts, background = maker(model, image_gen, photos, critic=DesignCritic(critic))

    await design(posts, background, channel)

    assert len(image_gen.calls) == 4
    assert image_gen.calls[-1].count("Fix: no letters on the wall") == 1
    assert [image_size(ref) for ref in image_gen.references[-1]] == [PHOTO_SIZES[2]]
    assert len(channel.images) == 3


async def test_a_carousel_the_critic_approves_is_rendered_once(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3)})
    critic = SequenceModel([DesignReview(slides=[])])
    renderer = MockRenderer()
    posts, background = maker(
        model, CountingImageGen(), photos, renderer=renderer, critic=DesignCritic(critic)
    )

    await design(posts, background, FakeChannel())

    assert len(renderer.slides) == 3


async def test_a_failed_review_sends_the_post_as_rendered(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3)})
    failing = ScriptedModel()  # no DesignReview scripted: the review raises LLMError
    channel, renderer = FakeChannel(), MockRenderer()
    posts, background = maker(
        model, CountingImageGen(), photos, renderer=renderer, critic=DesignCritic(failing)
    )

    await design(posts, background, channel)

    assert len(renderer.slides) == 3
    assert len(channel.images) == 3


@dataclass
class FailingRedo(CountingImageGen):
    """Generates the first carousel, then fails: the redo the critic asked for is blocked."""

    allowed: int = 3

    async def generate(
        self, prompt: str, reference_images: list[bytes], *args: Any, **kwargs: Any
    ) -> GeneratedImage:
        if len(self.calls) >= self.allowed:
            self.calls.append(prompt)
            raise ImageGenBlocked("SAFETY")
        return await super().generate(prompt, reference_images, *args, **kwargs)


async def test_a_failed_redo_sends_the_post_as_first_rendered(photos: InMemoryPhotos) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3)})
    critic = SequenceModel([DesignReview(slides=[slide_fix(2, new_scene=True)])])
    channel, events = FakeChannel(), []
    posts, background = maker(model, FailingRedo(), photos, critic=DesignCritic(critic))

    await posts.create_post(
        SENDER,
        {"brief": "muebles", "asset_ids": ["f1", "f2", "f3"], "style": "design"},
        channel,
        recorder(events),
    )
    await background.join()

    assert len(channel.images) == 3
    assert isinstance(events[0], PostSent)


async def test_a_slide_the_critic_cannot_read_sends_the_post_as_rendered(
    photos: InMemoryPhotos,
) -> None:
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3)})
    critic = SequenceModel([DesignReview(slides=[])])
    channel = FakeChannel()
    renderer = BrokenRenderer()
    posts, background = maker(
        model, CountingImageGen(), photos, renderer=renderer, critic=DesignCritic(critic)
    )

    await design(posts, background, channel)

    assert len(channel.images) == 3
    assert critic.contents == []


class BrokenRenderer(MockRenderer):
    """Answers bytes that are not an image, as a misbehaving renderer could."""

    async def render(self, slide: SlideRender) -> RenderedSlide:
        await super().render(slide)
        return RenderedSlide(image=b"not a jpeg")


# A Post being revised (BUG-3)


async def test_a_revision_locks_the_old_post_until_the_new_one_replaces_it(
    photos: InMemoryPhotos,
) -> None:
    store = PostLifecycle()
    old = await sent_design(store, photos)
    await store.approve(SENDER, "old")
    posts, background = maker(photos_model(), CountingImageGen(), photos, store=store)

    result = await posts.revise_post(
        SENDER, {"post_id": "old", "change": "más corto", "part": "caption"}, FakeChannel(), drop
    )

    assert old.status == "revising"  # before anything is generated
    assert await store.pending(SENDER) == []
    await background.join()
    assert old.status == "replaced"
    assert [post.id for post in await store.pending(SENDER)] == [result["post_id"]]


@pytest.mark.parametrize("approve_first", [False, True])
async def test_a_failed_revision_gives_the_old_post_back_and_says_the_change_failed(
    photos: InMemoryPhotos, approve_first: bool
) -> None:
    store, events = PostLifecycle(), []
    old = await sent_design(store, photos)
    if approve_first:
        await store.approve(SENDER, "old")
    before = old.status
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(2)})
    posts, background = maker(model, CountingImageGen(fail=True), photos, store=store)

    result = await posts.revise_post(
        SENDER,
        {"post_id": "old", "change": "fondo verde", "part": "images"},
        FakeChannel(),
        recorder(events),
    )
    await background.join()

    assert old.status == before
    assert await store.pending(SENDER) == [old]
    [failed] = events
    assert isinstance(failed, PostFailed) and failed.post_id == result["post_id"]
    assert failed.replaces == "old"
    assert "post old is back as it was" in failed.note()
    assert fallback(failed) == messages_es.REVISION_FAILED


async def test_a_failed_new_post_that_replaces_nothing_is_a_plain_failure(
    photos: InMemoryPhotos,
) -> None:
    events: list[Event] = []
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(1)})
    posts, background = maker(model, CountingImageGen(fail=True), photos)

    await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1"], "style": "design"},
        FakeChannel(),
        recorder(events),
    )
    await background.join()

    [failed] = events
    assert isinstance(failed, PostFailed) and failed.replaces is None
    assert fallback(failed) == messages_es.JOB_FAILED


async def test_a_revision_that_cannot_start_leaves_the_old_post_as_it_was(
    photos: InMemoryPhotos,
) -> None:
    store, gate = PostLifecycle(), asyncio.Event()
    old = await sent_design(store, photos)
    await store.approve(SENDER, "old")
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(1)})
    posts, background = maker(model, CountingImageGen(gate=gate), photos, store=store)
    busy = await posts.create_post(
        SENDER, {"brief": "otra", "asset_ids": ["f3"], "style": "design"}, FakeChannel(), drop
    )
    change = {"post_id": "old", "change": "fondo verde", "part": "images"}

    result = await posts.revise_post(SENDER, change, FakeChannel(), drop)

    assert busy["status"] == "generating"
    assert result == {"error": "generation_in_progress"}
    assert old.status == "approved"
    gate.set()
    await background.join()

    limited, _ = maker(model, CountingImageGen(), photos, store=store, max_posts_per_day=0)
    assert await limited.revise_post(SENDER, change, FakeChannel(), drop) == {
        "error": "daily_limit"
    }
    assert await limited.create_post(
        SENDER,
        {"brief": "otra", "asset_ids": ["f3"], "style": "design", "replaces": "old"},
        FakeChannel(),
        drop,
    ) == {"error": "daily_limit"}
    assert old.status == "approved"
    assert (await store.pending(SENDER))[0] is old


class UnlockablePosts(InMemoryPosts):
    """A store that fails once, on the first status change."""

    failed = False

    @override
    async def move(self, *args: Any, **changes: Any) -> Post | None:
        if not self.failed:
            self.failed = True
            raise RuntimeError("the store is down")
        return await super().move(*args, **changes)


async def test_a_failed_lock_does_not_leave_the_sender_unable_to_ask_again(
    photos: InMemoryPhotos,
) -> None:
    store = PostLifecycle(UnlockablePosts())
    await sent_design(store, photos)
    posts, background = maker(photos_model(), CountingImageGen(), photos, store=store)
    change = {"post_id": "old", "change": "más corto", "part": "caption"}

    with pytest.raises(RuntimeError):
        await posts.revise_post(SENDER, change, FakeChannel(), drop)

    assert (await posts.revise_post(SENDER, change, FakeChannel(), drop))["status"] == "generating"
    await background.join()


class DiscardedMeanwhile(InMemoryPosts):
    """A store where the post is discarded between the revision's check and its lock."""

    @override
    async def move(self, *args: Any, **changes: Any) -> Post | None:
        [post] = await self.all(SENDER)
        post.status = "discarded"
        return await super().move(*args, **changes)


async def test_a_revision_whose_post_changed_meanwhile_does_not_start(
    photos: InMemoryPhotos,
) -> None:
    store, image_gen = PostLifecycle(DiscardedMeanwhile()), CountingImageGen()
    old = await sent_design(store, photos)
    posts, background = maker(photos_model(), image_gen, photos, store=store)
    change = {"post_id": "old", "change": "fondo verde", "part": "images"}

    result = await posts.revise_post(SENDER, change, FakeChannel(), drop)
    again = await posts.revise_post(SENDER, change, FakeChannel(), drop)

    assert result == {"error": "post_not_pending"}
    assert again["error"] == "post_not_pending"  # not "generation_in_progress": the guard is free
    assert old.status == "discarded"
    assert image_gen.calls == []
    await background.join()


# Keeping what was finished (#214)


@dataclass
class BlockedScene(CountingImageGen):
    """Blocks one slide's scene the first `times` calls for it."""

    scene: str = "scene 3"
    times: int = 99

    async def generate(
        self, prompt: str, reference_images: list[bytes], *args: Any, **kwargs: Any
    ) -> GeneratedImage:
        if self.scene in prompt and self.asked(self.scene) < self.times:
            self.calls.append(prompt)
            raise ImageGenBlocked("SAFETY")
        return await super().generate(prompt, reference_images, *args, **kwargs)

    def asked(self, scene: str) -> int:
        return sum(scene in call for call in self.calls)


async def five_slides(
    photos: InMemoryPhotos,
    image_gen: ImageGenPort,
    channel: FakeChannel,
    slides: int = 5,
    **options: Any,
) -> list[Event]:
    events: list[Event] = []
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(slides)})
    posts, background = maker(model, image_gen, photos, **options)
    await posts.create_post(
        SENDER,
        {"brief": "mesa", "asset_ids": ["f1"], "style": "design", "slide_count": slides},
        channel,
        recorder(events),
    )
    await background.join()
    return events


async def test_a_slide_that_works_on_its_last_try_completes_the_carousel(
    photos: InMemoryPhotos, caplog: pytest.LogCaptureFixture
) -> None:
    image_gen, channel = BlockedScene(times=2), FakeChannel()

    with caplog.at_level("INFO"):
        [event] = await five_slides(photos, image_gen, channel)

    assert isinstance(event, PostSent) and event.image_count == 5
    assert event.missing_slides == ()
    assert [image_gen.asked(f"scene {n}") for n in range(1, 6)] == [1, 1, 3, 1, 1]
    assert len(channel.images) == 5
    assert "slide attempts 1:1 2:1 3:3 4:1 5:1)" in caplog.text


async def test_a_carousel_goes_out_without_the_slide_that_could_not_be_made(
    photos: InMemoryPhotos, caplog: pytest.LogCaptureFixture
) -> None:
    store, channel = PostLifecycle(), FakeChannel()

    with caplog.at_level("INFO"):
        [event] = await five_slides(photos, BlockedScene(), channel, store=store)

    numbers = [(caption or "").split("\n")[0] for caption in captions(channel)]
    assert numbers == ["1/4", "2/4", "3/4", "4/4"]
    assert isinstance(event, PostSent)
    assert event.headlines == ("Slide 1", "Slide 2", "Slide 4", "Slide 5")
    assert event.missing_slides == ((3, "Slide 3"),)
    assert 'left out: slide 3 "Slide 3"' in event.note()
    assert "not made: 3)" in caplog.text
    told = fallback(event)
    assert told is not None and "el slide 3" in told
    assert publish_offer(told) == "approve"
    [post] = await store.pending(SENDER)
    assert (len(post.images), post.slide_count) == (4, 5)  # a redo asks for all 5 again


async def test_a_new_scene_after_a_missing_slide_uses_the_right_photo(
    photos: InMemoryPhotos,
) -> None:
    """The critic numbers the slides as they are left, so photo 3 is now slide 2's."""
    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(3)})
    critic = SequenceModel([DesignReview(slides=[slide_fix(2, new_scene=True)])])
    image_gen, channel = BlockedScene(scene="scene 2"), FakeChannel()
    posts, background = maker(model, image_gen, photos, critic=DesignCritic(critic))

    await design(posts, background, channel)

    assert len(channel.images) == 2
    [first, redone] = [
        references
        for prompt, references in zip(
            [call for call in image_gen.calls if "scene 2" not in call],
            image_gen.references,
            strict=True,
        )
        if "scene 3" in prompt
    ]
    assert first == redone


@pytest.mark.parametrize(
    ("scene", "slides", "calls"),
    [("scene 1", 5, 2), ("scene 2", 2, 4)],
    ids=["the cover", "the second of two"],
)
async def test_a_design_without_its_cover_or_a_second_slide_fails(
    photos: InMemoryPhotos, scene: str, slides: int, calls: int
) -> None:
    image_gen, channel = BlockedScene(scene=scene), FakeChannel()

    [event] = await five_slides(photos, image_gen, channel, slides)

    assert isinstance(event, PostFailed) and event.reason == "image_service"
    assert len(image_gen.calls) == calls
    assert channel.images == []


@dataclass
class FlakyChannel(FakeChannel):
    """Fails the sends listed by attempt number, images and texts counted together."""

    failing: frozenset[int] = frozenset()
    attempts: int = 0

    def attempt(self) -> None:
        self.attempts += 1
        if self.attempts in self.failing:
            raise ChannelError("kapso 503")

    @override
    async def send_image(self, to: str, image_url: str, caption: str | None = None) -> str:
        self.attempt()
        return await super().send_image(to, image_url, caption)

    @override
    async def send_text(self, to: str, text: str) -> str:
        self.attempt()
        return await super().send_text(to, text)


async def test_a_send_that_fails_once_still_delivers_the_whole_post(
    photos: InMemoryPhotos,
) -> None:
    store, channel = PostLifecycle(), FlakyChannel(failing=frozenset({3}))

    [event] = await five_slides(photos, CountingImageGen(), channel, store=store)

    assert isinstance(event, PostSent)
    assert [caption for caption in captions(channel)][1:] == ["2/5", "3/5", "4/5", "5/5"]
    assert [post.id for post in await store.pending(SENDER)] == [event.post_id]


async def test_a_post_sent_in_part_says_how_much_arrived_and_cannot_be_approved(
    photos: InMemoryPhotos,
) -> None:
    store, channel = PostLifecycle(), FlakyChannel(failing=frozenset({3, 4}))

    [event] = await five_slides(photos, CountingImageGen(), channel, store=store)

    assert isinstance(event, PostFailed) and event.half_sent
    assert "2 of its 5 images reached the Owner" in event.note()
    assert fallback(event) == messages_es.POST_INCOMPLETE
    assert len(channel.images) == 2
    assert await store.pending(SENDER) == []
    assert await store.approve(SENDER, event.post_id) is None


async def test_a_post_whose_text_never_arrived_is_incomplete_too(photos: InMemoryPhotos) -> None:
    draft = PostCopy(caption="a" * (WHATSAPP_CAPTION_MAX + 1), hashtags=[])
    channel, events = FlakyChannel(failing=frozenset({2, 3})), []
    posts, background = maker(ScriptedModel(drafts={PostCopy: draft}), CountingImageGen(), photos)

    await posts.create_post(
        SENDER, {"brief": "m", "asset_ids": ["f1"], "style": "photos"}, channel, recorder(events)
    )
    await background.join()

    [event] = events
    assert isinstance(event, PostFailed) and event.half_sent
    assert "Its 1 image(s) reached the Owner, but its text did not" in event.note()


async def test_a_post_that_could_not_be_sent_at_all_says_so(photos: InMemoryPhotos) -> None:
    channel = FlakyChannel(failing=frozenset({1, 2}))

    [event] = await five_slides(photos, CountingImageGen(), channel)

    assert isinstance(event, PostFailed) and event.reason == "delivery"
    assert "could not be sent. As far as we know nothing reached the Owner." in event.note()


async def test_a_revision_sent_in_part_says_the_old_post_is_back(photos: InMemoryPhotos) -> None:
    store, events = PostLifecycle(), []
    old = await sent_design(store, photos)
    posts, background = maker(photos_model(), CountingImageGen(), photos, store=store)

    await posts.revise_post(
        SENDER,
        {"post_id": "old", "change": "más corto", "part": "caption"},
        FlakyChannel(failing=frozenset({2, 3})),
        recorder(events),
    )
    await background.join()

    assert await store.pending(SENDER) == [old]
    assert fallback(events[0]) == messages_es.REVISION_INCOMPLETE


async def test_a_post_that_arrived_whole_but_was_not_saved_is_not_called_incomplete(
    photos: InMemoryPhotos,
) -> None:
    class Undeliverable(InMemoryPosts):
        @override
        async def deliver(self, *args: Any) -> bool:
            raise SQLAlchemyError("boom")

    [event] = await five_slides(
        photos, CountingImageGen(), FakeChannel(), store=PostLifecycle(Undeliverable())
    )

    assert isinstance(event, PostFailed) and event.arrived_whole
    assert "The Owner has all of it" in event.note()
    assert fallback(event) == messages_es.POST_NOT_SAVED


@pytest.mark.parametrize("fails", [False, True])
async def test_while_a_post_is_arriving_subilo_does_not_publish_an_older_one(
    photos: InMemoryPhotos, fails: bool
) -> None:
    store = PostLifecycle()
    await store.add(Post("old", SENDER, [PostImage("/media/o.jpg", b"jpeg")], "Mesa"))
    await store.note_reply(SENDER, "¿Lo subo?", "old")
    meanwhile: list[tuple[str | None, str]] = []

    class Impatient(FlakyChannel):
        @override
        async def send_image(self, to: str, image_url: str, caption: str | None = None) -> str:
            for words in ("subilo", "sí"):
                said = await store.approval_for(SENDER, words, attached=False, recent_photos=[])
                meanwhile.append((said.post_id, said.reason))
            return await super().send_image(to, image_url, caption)

    failing = frozenset({2, 3}) if fails else frozenset()
    await five_slides(photos, CountingImageGen(), Impatient(failing=failing), 2, store=store)

    assert set(meanwhile) == {(None, "post_arriving")}
    after = await store.approval_for(SENDER, "subilo", attached=False, recent_photos=[])
    assert after.reason != "post_arriving"


async def test_a_yes_before_the_message_about_the_new_post_does_not_publish_the_older_one(
    photos: InMemoryPhotos,
) -> None:
    store = PostLifecycle()
    await store.add(Post("old", SENDER, [PostImage("/media/o.jpg", b"jpeg")], "Mesa"))
    await store.note_reply(SENDER, "¿Lo subo?", "old")
    said: list[str | None] = []

    async def owner_first(sender: str, event: Event, channel: object) -> None:
        """The Owner's "sí" got the lock before this event's turn."""
        approval = await store.approval_for(SENDER, "sí", attached=False, recent_photos=[])
        said.append(approval.post_id)

    model = ScriptedModel(drafts={CarouselDraft: carousel_draft(1)})
    posts, background = maker(model, CountingImageGen(), photos, store=store)
    await posts.create_post(
        SENDER, {"brief": "m", "asset_ids": ["f1"], "style": "design"}, FakeChannel(), owner_first
    )
    await background.join()

    assert said == [None]


async def test_a_failure_while_undoing_still_tells_the_owner_and_unblocks_approvals(
    photos: InMemoryPhotos,
) -> None:
    class Undroppable(InMemoryPosts):
        @override
        async def drop(self, sender: str, post_id: str) -> None:
            raise RuntimeError("bug")

    store = PostLifecycle(Undroppable())
    channel = FlakyChannel(failing=frozenset({2, 3}))

    [event] = await five_slides(photos, CountingImageGen(), channel, store=store)

    assert isinstance(event, PostFailed) and event.half_sent
    said = await store.approval_for(SENDER, "subilo", attached=False, recent_photos=[])
    assert said.reason != "post_arriving"
