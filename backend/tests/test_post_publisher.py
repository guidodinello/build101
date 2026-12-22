import asyncio
import json
import logging
from datetime import datetime
from typing import Literal

import pytest

from app.background import BackgroundWork
from app.channels.base import Button
from app.config import Settings
from app.conversation.factory import ChatParts, Conversation, build_chat, build_conversation
from app.conversation.history import InMemoryHistory
from app.copy import messages_es
from app.media.public import PublicImages, PublicVideos
from app.posts.publish import FOLLOW_UP_WAITS_S, MAX_RETRY_AFTER_S
from app.posts.shared_account import SharedAccountGuard
from app.posts.store import Post, PostImage, PostVideo
from app.publishing.base import (
    PublisherError,
    PublishInProgress,
    PublishResult,
    PublishRetryable,
)
from app.publishing.mock import MOCK_ACCOUNT_ID, PERMALINK_PREFIX, MockPublisher
from app.rendering.mock import MockRenderer
from tests.conftest import make_image
from tests.fakes import (
    PERMALINK,
    CountingImageGen,
    FakeChannel,
    FakePublisher,
    ScriptedModel,
    call_reply,
    text_reply,
)
from tests.test_chat_handler import SENDER, message

ACCOUNT_ID = "acc-1"
BASE_URL = "https://backend.test"
STARTED = text_reply("¡Dale, lo subo! ⏳")
LIVE = text_reply("¡Ya está en tu Instagram! 🎉")
PROCESSING = text_reply("Instagram lo está procesando, en un ratito aparece ⏳")
REJECTED = text_reply("Uy, Instagram no lo aceptó. ¿Armamos otro?")
ASK = text_reply("¿Lo subo?")
UNCONFIRMED = text_reply("Instagram no me confirmó nada 🙈 Fijate en tu cuenta")
STILL_PENDING = PublishResult(status="pending", external_post_id="ext-1", error="publishing")


def approve(post_id: str) -> object:
    return call_reply("approve_post", post_id=post_id, next="publish_now")


class Rig:
    def __init__(
        self,
        model: ScriptedModel,
        publisher: FakePublisher | MockPublisher | None = None,
        account_id: str | None = ACCOUNT_ID,
        max_images: int = 200,
        shared_account: SharedAccountGuard | None = None,
    ) -> None:
        self.model = model
        self.publisher = publisher or FakePublisher()
        self.sleeps: list[float] = []
        self.channel = FakeChannel()
        self.history, self.images = InMemoryHistory(), PublicImages(max_images)

        async def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        self.background = BackgroundWork()
        self.chat = build_chat(
            ChatParts(
                model=model,
                image_gen=CountingImageGen(),
                renderer=MockRenderer(),
                publisher=self.publisher,
                images=self.images,
                videos=PublicVideos(),
                background=self.background,
                public_backend_url=BASE_URL,
                account_id=account_id,
                assistant_name="Mora",
                max_photo_mb=1,
                max_posts_per_day=5,
                max_videos_per_day=2,
                history=self.history,
                keep_alive_s=60.0,
                publish_sleep=sleep,
                shared_account=shared_account,
            )
        )
        self.photos, self.store = self.chat.photos, self.chat.lifecycle
        self.publishing = self.chat.publishing

    async def add_post(self, post_id: str, slides: int = 1) -> Post:
        images = [PostImage(self.images.add(make_image((80, 100))), b"jpeg") for _ in range(slides)]
        post = Post(post_id, SENDER, images, f"Caption {post_id} #muebles")
        await self.store.add(post)
        return post

    async def say(self, text: str) -> None:
        await self.chat.handler.handle(message("text", text=text), self.channel)

    async def finish(self) -> None:
        await self.background.join()

    @property
    def said(self) -> list[str]:
        return [text for _, text in self.channel.sent]


async def status(rig: Rig, post_id: str) -> str:
    post = await rig.store.get(SENDER, post_id)
    assert post is not None
    return post.status


async def test_subilo_publishes_the_one_pending_post_once_and_sends_the_link() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED, LIVE]))
    post = await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    [call] = rig.publisher.calls
    assert call["key"] == "p1"
    assert call["account_id"] == ACCOUNT_ID
    assert call["caption"] == "Caption p1 #muebles"
    assert call["media"].format == "image"
    assert call["media"].url == BASE_URL + post.images[0].path
    # The model's reply left the link out, so code appended it: the URL is data, not copy.
    assert rig.said == [STARTED.text, f"{LIVE.text}\n{PERMALINK}"]
    assert len(rig.model.calls) == 3
    assert (post.status, post.permalink, post.external_post_id) == ("published", PERMALINK, "ext-1")


async def test_a_carousel_goes_out_with_its_slides_in_order() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED]))
    post = await rig.add_post("p1", slides=3)

    await rig.say("publicalo")
    await rig.finish()

    [call] = rig.publisher.calls
    assert call["media"].format == "carousel"
    assert call["media"].urls == [BASE_URL + image.path for image in post.images]


async def test_a_designed_carousel_sends_each_headline_as_alt_text() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED]))
    post = await rig.add_post("p1", slides=2)
    post.headlines = ["Roble macizo", "Hecha a mano"]

    await rig.say("publicalo")
    await rig.finish()

    [call] = rig.publisher.calls
    assert call["media"].alt_texts == ["Diapositiva 1: Roble macizo", "Diapositiva 2: Hecha a mano"]


@pytest.mark.parametrize("slides", [1, 2])
@pytest.mark.parametrize(("style", "labeled"), [("design", True), ("photos", False)])
async def test_only_a_designed_post_carries_the_ai_label(
    slides: int, style: Literal["photos", "design"], labeled: bool
) -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED]))
    (await rig.add_post("p1", slides=slides)).style = style

    await rig.say("publicalo")
    await rig.finish()

    [call] = rig.publisher.calls
    assert call["media"].ai_generated is labeled


async def test_photos_as_they_are_send_no_alt_text() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED]))
    await rig.add_post("p1", slides=2)

    await rig.say("publicalo")
    await rig.finish()

    [call] = rig.publisher.calls
    assert call["media"].alt_texts == []


async def test_a_post_with_a_video_goes_out_as_a_reel() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED]))
    post = await rig.add_post("p1")
    post.video = PostVideo("/media/v1.mp4", b"mp4")
    post.video_cover_offset_ms = 2500

    await rig.say("subilo")
    await rig.finish()

    [call] = rig.publisher.calls
    assert call["media"].format == "reel"
    assert call["media"].url == BASE_URL + "/media/v1.mp4"
    assert call["media"].cover_offset_ms == 2500


async def test_a_video_post_is_not_published_without_an_explicit_approval() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), ASK]))
    post = await rig.add_post("p1")
    post.video = PostVideo("/media/v1.mp4", b"mp4")

    await rig.say("me encanta")
    await rig.finish()

    assert rig.publisher.calls == []
    assert await status(rig, "p1") == "pending_approval"


async def test_the_outcome_message_waits_for_the_turn_that_started_the_publish() -> None:
    # The publisher answers at once; the model's second call is slow.
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED, LIVE], delay_s=0.1))
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert rig.said == [STARTED.text, f"{LIVE.text}\n{PERMALINK}"]
    texts = [
        step["content"][0]["text"]
        for step in await rig.history.get(SENDER)
        if "content" in step and step["type"] == "user_input"
    ]
    note = next(i for i, text in enumerate(texts) if text.startswith("[post p1 published]"))
    assert texts.index("subilo") < note  # after the turn that started it


async def test_praise_does_not_publish_even_if_the_model_calls_the_tool() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), ASK]))
    await rig.add_post("p1")

    await rig.say("me encanta")
    await rig.finish()

    assert rig.publisher.calls == []
    assert await status(rig, "p1") == "pending_approval"
    assert rig.said == [ASK.text]


async def test_subilo_with_two_pending_posts_asks_which_and_does_not_publish() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), text_reply("¿Cuál subo? 1) … 2) …")]))
    await rig.add_post("p1")
    await rig.add_post("p2")

    await rig.say("subilo")
    await rig.finish()

    assert rig.publisher.calls == []
    assert [await status(rig, "p1"), await status(rig, "p2")] == ["pending_approval"] * 2


async def test_a_number_after_the_question_publishes_that_post() -> None:
    which = text_reply("¿Cuál subo? 1) … 2) …")
    rig = Rig(ScriptedModel(replies=[approve("p1"), which, approve("p2"), STARTED]))
    await rig.add_post("p1")
    await rig.add_post("p2")

    await rig.say("subilo")
    await rig.say("la segunda")
    await rig.finish()

    assert [call["key"] for call in rig.publisher.calls] == ["p2"]
    assert [await status(rig, "p1"), await status(rig, "p2")] == ["pending_approval", "published"]


async def test_the_model_cannot_pick_a_post_the_owner_did_not_choose() -> None:
    which = text_reply("¿Cuál subo?")
    rig = Rig(ScriptedModel(replies=[approve("p1"), which, approve("p1"), ASK]))
    await rig.add_post("p1")
    await rig.add_post("p2")

    await rig.say("subilo")
    await rig.say("la segunda")  # names p2, but the model calls the tool for p1
    await rig.finish()

    assert rig.publisher.calls == []


async def test_a_number_after_another_turn_does_not_publish() -> None:
    rig = Rig(
        ScriptedModel(
            replies=[approve("p1"), text_reply("¿Cuál?"), text_reply("Hola"), approve("p2"), ASK]
        )
    )
    await rig.add_post("p1")
    await rig.add_post("p2")

    await rig.say("subilo")
    await rig.say("hola")
    await rig.say("2")
    await rig.finish()

    assert rig.publisher.calls == []


async def test_subilo_with_nothing_pending_publishes_nothing() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), text_reply("No tengo nada para subir")]))

    await rig.say("subilo")
    await rig.finish()

    assert rig.publisher.calls == []


async def test_a_second_subilo_while_publishing_does_not_publish_again() -> None:
    gate = asyncio.Event()
    rig = Rig(
        ScriptedModel(
            replies=[approve("p1"), STARTED, approve("p1"), text_reply("Ya se está subiendo")]
        ),
        FakePublisher(gate=gate),
    )
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.say("subilo")
    gate.set()
    await rig.finish()

    assert len(rig.publisher.calls) == 1
    assert await status(rig, "p1") == "published"


async def test_a_scheduled_approval_publishes_nothing() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), text_reply("Programar no puedo todavía")]))
    await rig.add_post("p1")

    await rig.say("subilo mañana a la tarde")
    await rig.finish()

    assert rig.publisher.calls == []


async def test_photos_in_the_turn_make_it_a_post_request_not_an_approval() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), ASK]))
    await rig.add_post("p1")
    rig.photos.add(SENDER, make_image((80, 100)), None)  # sent earlier, not used by a post yet

    await rig.say("subilas así")
    await rig.finish()

    assert rig.publisher.calls == []


async def test_a_voice_note_transcript_counts_as_the_owners_words() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED]))
    await rig.add_post("p1")
    audio = message("audio")
    assert audio.audio
    audio.audio.transcript = "subilo"

    await rig.chat.handler.handle(audio, rig.channel)
    await rig.finish()

    assert [call["key"] for call in rig.publisher.calls] == ["p1"]


async def test_without_an_instagram_account_nothing_is_published() -> None:
    rig = Rig(
        ScriptedModel(replies=[approve("p1"), text_reply("Falta conectar Instagram")]),
        account_id=None,
    )
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert rig.publisher.calls == []
    assert await status(rig, "p1") == "pending_approval"


async def test_pending_is_not_reported_as_a_failure_and_is_not_published_again() -> None:
    rig = Rig(
        ScriptedModel(replies=[approve("p1"), STARTED, PROCESSING, UNCONFIRMED]),
        FakePublisher(results=[STILL_PENDING], statuses=[STILL_PENDING]),
    )
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert rig.said == [STARTED.text, PROCESSING.text, UNCONFIRMED.text]
    assert await status(rig, "p1") == "publish_unconfirmed"
    assert len(rig.publisher.calls) == 1
    assert rig.publisher.checked == ["ext-1"] * len(FOLLOW_UP_WAITS_S)


@pytest.mark.parametrize(
    "outcome",
    [PublishResult(status="failed", error="rejected"), PublisherError("zernio 400: bad")],
)
async def test_a_definite_failure_tells_the_owner_and_is_terminal(
    outcome: PublishResult | Exception,
) -> None:
    rig = Rig(
        ScriptedModel(replies=[approve("p1"), STARTED, REJECTED]),
        FakePublisher(results=[outcome]),
    )
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert rig.said == [STARTED.text, REJECTED.text]
    assert await status(rig, "p1") == "failed"
    assert len(rig.publisher.calls) == 1


async def test_a_timeout_is_retried_once_with_the_same_key() -> None:
    results = [PublishRetryable("timeout"), PublishResult(status="published", permalink=PERMALINK)]
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED, LIVE]), FakePublisher(results=results))
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert [call["key"] for call in rig.publisher.calls] == ["p1", "p1"]
    assert rig.said[-1] == f"{LIVE.text}\n{PERMALINK}"


async def test_a_timeout_that_repeats_is_unknown_not_failed() -> None:
    rig = Rig(
        ScriptedModel(replies=[approve("p1"), STARTED, PROCESSING, UNCONFIRMED]),
        FakePublisher(results=[PublishRetryable("timeout")]),
    )
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert rig.said == [STARTED.text, PROCESSING.text, UNCONFIRMED.text]
    # The publish tried twice, then each follow-up asked again with the same key: never twice.
    assert [call["key"] for call in rig.publisher.calls] == ["p1"] * (2 + len(FOLLOW_UP_WAITS_S))
    assert await status(rig, "p1") == "publish_unconfirmed"


@pytest.mark.parametrize(
    ("retry_after", "waited"),
    [(7.0, 7.0), (None, 5.0), (600.0, MAX_RETRY_AFTER_S)],
)
async def test_a_request_in_flight_waits_and_resends_with_the_same_key(
    retry_after: float | None, waited: float
) -> None:
    results = [
        PublishInProgress("in flight", retry_after),
        PublishResult(status="published", permalink=PERMALINK),
    ]
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED]), FakePublisher(results=results))
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert rig.sleeps == [waited]
    assert [call["key"] for call in rig.publisher.calls] == ["p1", "p1"]
    assert await status(rig, "p1") == "published"


async def test_a_pending_post_keeps_its_images_served_after_others_push_it_out() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED]), max_images=3)
    post = await rig.add_post("p1", slides=2)
    for _ in range(5):
        rig.images.add(b"newer")
    token = post.images[0].path.removeprefix("/media/").removesuffix(".jpg")
    assert rig.images.get(token) is None

    await rig.say("subilo")
    await rig.finish()

    assert all(
        rig.images.get(image.path.removeprefix("/media/").removesuffix(".jpg")) == b"jpeg"
        for image in post.images
    )


async def test_the_whole_flow_runs_offline_with_the_mock_publisher() -> None:
    rig = Rig(
        ScriptedModel(replies=[approve("p1"), STARTED, LIVE]),
        MockPublisher(delay_s=0),
        MOCK_ACCOUNT_ID,
    )
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert PERMALINK_PREFIX in rig.said[-1]
    assert await status(rig, "p1") == "published"


def test_the_clock_is_only_used_for_created_at() -> None:
    assert isinstance(Post("p", SENDER, [], "c").created_at, datetime)


async def test_a_number_picks_the_post_that_was_listed_even_if_the_list_changed() -> None:
    which = text_reply("¿Cuál subo? 1) … 2) … 3) …")
    rig = Rig(ScriptedModel(replies=[approve("p1"), which, approve("p2"), STARTED]))
    first = await rig.add_post("p1")
    await rig.add_post("p2")
    await rig.add_post("p3")

    await rig.say("subilo")
    await rig.store.replace(first)  # a remake retired p1 after the Owner saw the numbered list
    await rig.say("la segunda")  # "2" was p2 in that list
    await rig.finish()

    assert [call["key"] for call in rig.publisher.calls] == ["p2"]


async def test_a_listed_post_that_is_no_longer_pending_is_not_approved_by_its_number() -> None:
    which = text_reply("¿Cuál subo? 1) … 2) … 3) …")
    rig = Rig(ScriptedModel(replies=[approve("p1"), which, approve("p3"), ASK]))
    await rig.add_post("p1")
    chosen = await rig.add_post("p2")
    await rig.add_post("p3")

    await rig.say("subilo")
    await rig.store.replace(chosen)
    await rig.say("la segunda")  # p2 is gone; the model must not slide to another post
    await rig.finish()

    assert rig.publisher.calls == []


@pytest.mark.parametrize(
    ("outcome", "fallback"),
    [
        (PublishResult(status="published", permalink=PERMALINK), messages_es.published(PERMALINK)),
        (PublishResult(status="pending", error="slow"), messages_es.PUBLISH_PENDING),
        (PublishResult(status="failed", error="no"), messages_es.PUBLISH_FAILED),
    ],
)
async def test_when_the_model_is_down_the_owner_still_hears_how_it_ended(
    outcome: PublishResult, fallback: str
) -> None:
    gate = asyncio.Event()
    rig = Rig(
        ScriptedModel(replies=[approve("p1"), STARTED]),
        FakePublisher(results=[outcome], gate=gate),
    )
    await rig.add_post("p1")

    await rig.say("subilo")
    rig.model.fail = True
    gate.set()
    await rig.finish()

    assert rig.said[:2] == [STARTED.text, fallback]
    texts = [
        step["content"][0]["text"]
        for step in await rig.history.get(SENDER)
        if step["type"] == "user_input"
    ]
    assert any(f'The Owner was told: "{fallback}"' in text for text in texts)


OTHER_OWNER = "59899000009"
NOT_CONNECTED = text_reply("Todavía no puedo publicar en tu Instagram 🙈")


def test_the_shared_account_guard_names_one_owner_whatever_the_formatting() -> None:
    named = SharedAccountGuard("+598 99 000 001", open_when_unset=False)

    assert named.allows(SENDER)
    assert not named.allows(OTHER_OWNER)
    assert not SharedAccountGuard(None, open_when_unset=False).allows(SENDER)
    assert SharedAccountGuard(None, open_when_unset=True).allows(SENDER)


async def test_the_owner_named_for_the_shared_account_publishes_as_before() -> None:
    rig = Rig(
        ScriptedModel(replies=[approve("p1"), STARTED, LIVE]),
        shared_account=SharedAccountGuard(SENDER, open_when_unset=False),
    )
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert [call["account_id"] for call in rig.publisher.calls] == [ACCOUNT_ID]
    assert await status(rig, "p1") == "published"


@pytest.mark.parametrize("owner", [OTHER_OWNER, None])
async def test_another_owners_approval_in_words_publishes_nothing_and_is_not_connected(
    owner: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Rig(
        ScriptedModel(replies=[approve("p1"), NOT_CONNECTED]),
        shared_account=SharedAccountGuard(owner, open_when_unset=False),
    )
    await rig.add_post("p1")

    with caplog.at_level(logging.WARNING, logger="app.posts.publish"):
        await rig.say("subilo")
        await rig.finish()

    assert rig.publisher.calls == []
    assert await status(rig, "p1") == "pending_approval"
    result = rig.model.calls[1][-1]
    assert result["type"] == "function_result"
    assert json.loads(result["result"]) == {"error": "need_ig"}
    assert rig.said == [NOT_CONNECTED.text]
    assert "not the Owner of the shared account" in caplog.text
    assert SENDER not in caplog.text


def chat_settings(**changes: object) -> Settings:
    return Settings(
        inbound_handler="chat",
        gemini_api_key="key",
        public_backend_url="https://backend.test",
        **changes,
    )


def test_the_chat_publishes_behind_the_guard_from_the_settings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    named = build_conversation(
        chat_settings(env="prod", zernio_owner_phone=SENDER),
        PublicImages(),
        MockPublisher(),
        PublicVideos(),
    )
    with caplog.at_level(logging.WARNING, logger="app.conversation.factory"):
        unnamed = build_conversation(
            chat_settings(env="prod"), PublicImages(), MockPublisher(), PublicVideos()
        )
    local = build_conversation(chat_settings(), PublicImages(), MockPublisher(), PublicVideos())

    def guard(conversation: Conversation) -> SharedAccountGuard:
        return conversation.handler._buttons._publisher._shared_account

    assert guard(named) == SharedAccountGuard(SENDER, open_when_unset=False)
    assert guard(unnamed) == SharedAccountGuard(None, open_when_unset=False)
    assert guard(local) == SharedAccountGuard(None, open_when_unset=True)
    assert "without ZERNIO_OWNER_PHONE: nobody can publish" in caplog.text


FAILED_AGAIN = text_reply("Uy, Instagram no lo aceptó. ¿Lo intento de nuevo?")
LIVE_NOW = PublishResult(status="published", external_post_id="ext-1", permalink=PERMALINK)


def processing_rig(statuses: list[PublishResult | Exception], *replies: object) -> Rig:
    return Rig(
        ScriptedModel(replies=[approve("p1"), STARTED, PROCESSING, *replies]),
        FakePublisher(results=[STILL_PENDING], statuses=statuses),
    )


async def test_a_post_still_processing_that_goes_live_sends_the_link_once() -> None:
    rig = processing_rig([LIVE_NOW], LIVE)
    post = await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert rig.said == [STARTED.text, PROCESSING.text, f"{LIVE.text}\n{PERMALINK}"]
    assert (post.status, post.permalink) == ("published", PERMALINK)
    assert rig.publisher.checked == ["ext-1"]
    assert len(rig.publisher.calls) == 1


async def test_a_post_still_processing_that_fails_offers_reintentar_and_it_publishes_again() -> (
    None
):
    rig = processing_rig(
        [PublishResult(status="failed", external_post_id="ext-1", error="media fetch")],
        FAILED_AGAIN,
        STARTED,
        LIVE,
    )
    rig.publisher.results = [STILL_PENDING, LIVE_NOW]
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert await status(rig, "p1") == "failed"
    assert rig.said[-1] == FAILED_AGAIN.text
    assert rig.channel.buttons[-1][2] == ["post_retry:p1"]

    tap = message("interactive").model_copy(
        update={"button": Button(id="post_retry:p1", title=messages_es.BUTTON_RETRY)}
    )
    await rig.chat.handler.handle(tap, rig.channel)
    await rig.finish()

    assert await status(rig, "p1") == "published"
    assert [call["key"] for call in rig.publisher.calls] == ["p1", "p1-r2"]


async def test_follow_up_checks_grow_apart_and_stop_at_the_first_final_outcome() -> None:
    rig = processing_rig([STILL_PENDING, STILL_PENDING, LIVE_NOW], LIVE)
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert rig.sleeps == list(FOLLOW_UP_WAITS_S[:3])
    assert tuple(sorted(FOLLOW_UP_WAITS_S)) == FOLLOW_UP_WAITS_S
    assert len(rig.publisher.checked) == 3
    assert await status(rig, "p1") == "published"


@pytest.mark.parametrize(
    "error", [PublishRetryable("zernio down"), PublisherError("zernio 404: gone")]
)
async def test_a_check_that_errors_is_tried_at_the_next_interval_and_reports_nothing(
    error: Exception,
) -> None:
    rig = processing_rig([error, LIVE_NOW], LIVE)
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert rig.said == [STARTED.text, PROCESSING.text, f"{LIVE.text}\n{PERMALINK}"]
    assert rig.sleeps == list(FOLLOW_UP_WAITS_S[:2])
    assert await status(rig, "p1") == "published"


async def test_a_post_with_no_provider_id_is_asked_for_with_its_own_key() -> None:
    no_id = PublishRetryable("accepted, but no post id")
    results: list[PublishResult | Exception] = [no_id, no_id, STILL_PENDING]
    rig = Rig(
        ScriptedModel(replies=[approve("p1"), STARTED, PROCESSING, LIVE]),
        FakePublisher(results=results, statuses=[LIVE_NOW]),
    )
    await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    # The follow-up's replay gave the post's id, so the next check reads it instead.
    assert [call["key"] for call in rig.publisher.calls] == ["p1", "p1", "p1"]
    assert rig.publisher.checked == ["ext-1"]
    assert await status(rig, "p1") == "published"


@pytest.mark.parametrize("kind", ["image", "carousel", "reel"])
async def test_every_format_is_followed_up(kind: str) -> None:
    rig = processing_rig([LIVE_NOW], LIVE)
    post = await rig.add_post("p1", slides=3 if kind == "carousel" else 1)
    if kind == "reel":
        post.video = PostVideo("/media/v1.mp4", b"mp4")

    await rig.say("subilo")
    await rig.finish()

    assert rig.publisher.calls[0]["media"].format == kind
    assert post.status == "published"


class TwoPostsPublisher(FakePublisher):
    """Each post's checks answer on their own: p1's goes live, p2's fails."""

    async def status(self, external_post_id: str) -> PublishResult:
        self.checked.append(external_post_id)
        if external_post_id == "ext-p1":
            return PublishResult(status="published", external_post_id="ext-p1", permalink=PERMALINK)
        return PublishResult(status="failed", external_post_id="ext-p2", error="rejected")


async def test_two_posts_still_processing_are_followed_independently() -> None:
    publisher = TwoPostsPublisher(
        results=[
            PublishResult(status="pending", external_post_id="ext-p1"),
            PublishResult(status="pending", external_post_id="ext-p2"),
        ]
    )
    rig = Rig(ScriptedModel(replies=[text_reply("ok")]), publisher)
    p1, p2 = await rig.add_post("p1"), await rig.add_post("p2")

    assert await rig.chat.lifecycle.approve(SENDER, "p1") and await rig.chat.lifecycle.approve(
        SENDER, "p2"
    )
    await rig.publishing.publish_approved(SENDER, "p1", rig.channel, drop_event)
    await rig.publishing.publish_approved(SENDER, "p2", rig.channel, drop_event)
    await rig.finish()

    assert sorted(publisher.checked) == ["ext-p1", "ext-p2"]
    assert (p1.status, p2.status) == ("published", "failed")


async def drop_event(sender: str, event: object, channel: object) -> None:
    """A notify for tests that don't look at the messages."""


LIVE_NO_LINK = PublishResult(
    status="pending", external_post_id="ext-1", error="no permalink yet", live=True
)


async def test_a_post_live_whose_link_never_comes_ends_published_not_unconfirmed() -> None:
    rig = processing_rig([LIVE_NO_LINK], LIVE)
    post = await rig.add_post("p1")

    await rig.say("subilo")
    await rig.finish()

    assert (post.status, post.permalink) == ("published", None)
    assert rig.publisher.checked == ["ext-1"] * len(FOLLOW_UP_WAITS_S)
    assert rig.said[-1] == LIVE.text


class BusyInstancePublisher(FakePublisher):
    """Newer images keep arriving between checks; records whether the post's image was served."""

    def __init__(self, images: PublicImages, path: str) -> None:
        super().__init__(results=[STILL_PENDING], statuses=[STILL_PENDING, LIVE_NOW])
        self.images, self.path, self.served = images, path, []

    async def status(self, external_post_id: str) -> PublishResult:
        token = self.path.removeprefix("/media/").removesuffix(".jpg")
        self.served.append(self.images.get(token) is not None)
        for _ in range(3):
            self.images.add(b"newer")
        return await super().status(external_post_id)


async def test_a_post_still_processing_keeps_its_media_served_at_every_check() -> None:
    rig = Rig(ScriptedModel(replies=[approve("p1"), STARTED, PROCESSING, LIVE]), max_images=2)
    post = await rig.add_post("p1")
    rig.publisher = rig.publishing._publisher = BusyInstancePublisher(
        rig.images, post.images[0].path
    )

    await rig.say("subilo")
    await rig.finish()

    assert rig.publisher.served == [True, True]
    assert post.status == "published"
