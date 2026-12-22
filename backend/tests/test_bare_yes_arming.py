"""A bare "sí" approves only the post the assistant's reply ended by asking to publish (#107)."""

import asyncio
import json

import pytest

from app.channels.base import ChannelError
from app.conversation.events import BrandGenerating, BrandSummaryReady, Event, JobFailed
from app.posts.store import Post, PostImage
from tests.conftest import make_image
from tests.fakes import CountingImageGen, FakeChannel, ScriptedModel, call_reply, text_reply
from tests.test_chat_handler import JOB_UUID, SENDER, build, message

POST_ID = "abcdef12"
APPROVE = call_reply("approve_post", post_id=POST_ID, next="publish_now")


async def answer_with_a_yes(question: str, yes: str) -> tuple[dict[str, str], str]:
    """The tool result the model got for `approve_post` after `yes`, and the post's status."""
    model = ScriptedModel(replies=[text_reply(question), APPROVE, text_reply("ok")])
    chat, _ = build(model)
    await chat.lifecycle.add(
        Post(POST_ID, SENDER, [PostImage("/media/a.jpg", b"x")], "Mesa de roble")
    )
    channel = FakeChannel()

    await chat.handler.handle(message("text", text="¿cómo quedó?"), channel)
    await chat.handler.handle(message("text", text=yes), channel)

    post = await chat.lifecycle.get(SENDER, POST_ID)
    assert post
    return json.loads(model.calls[-1][-1]["result"]), post.status


async def test_a_publish_question_mid_text_does_not_arm_a_bare_yes() -> None:
    question = "¿Lo subo? Antes contame si el precio de la mesa es el correcto, ¿sí?"

    result, status = await answer_with_a_yes(question, "bien")

    assert result == {"error": "approval_not_explicit"}
    assert status == "pending_approval"


async def test_a_publish_question_followed_by_another_does_not_arm_a_bare_yes() -> None:
    result, status = await answer_with_a_yes("¿Lo subo? ¿O preferís otro horario?", "bien")

    assert result == {"error": "approval_not_explicit"}
    assert status == "pending_approval"


COMPOUND = "¡Listo! ¿Te gusta? ¿Lo subo, o le cambio algo?"
SINGLE = "¡Listo! ¿Lo subo así o le cambio algo?"


@pytest.mark.parametrize(
    "yes", ["sí", "dale", "ok", "de una", "bueno", "joya", "👍", "buenísimo, dale"]
)
async def test_a_reply_ending_with_the_publish_question_arms_a_bare_yes(yes: str) -> None:
    result, status = await answer_with_a_yes(SINGLE, yes)

    assert "error" not in result
    assert status != "pending_approval"


@pytest.mark.parametrize("answer", ["sí", "genial"])
async def test_another_question_before_the_publish_question_does_not_arm_a_yes(answer: str) -> None:
    result, status = await answer_with_a_yes(COMPOUND, answer)

    assert result == {"error": "approval_not_explicit"}
    assert status == "pending_approval"


@pytest.mark.parametrize(
    "praise",
    ["genial", "buenísimo", "perfecto", "excelente", "bárbaro", "bien", "está muy bien"],
)
async def test_praise_after_the_publish_question_does_not_approve(praise: str) -> None:
    result, status = await answer_with_a_yes(SINGLE, praise)

    assert result == {"error": "approval_not_explicit"}
    assert status == "pending_approval"


@pytest.mark.parametrize("words", ["subilo", "sí", "dale subilo"])
async def test_subilo_or_a_yes_during_a_revision_publishes_nothing(words: str) -> None:
    """BUG-3: the Owner asked for a change, then said "subilo" before the new version came."""
    revise = call_reply("revise_post", post_id=POST_ID, change="fondo verde", part="images")
    model = ScriptedModel(
        replies=[
            text_reply(SINGLE),
            revise,
            text_reply("Dale, le cambio el fondo ⏳"),
            APPROVE,
            text_reply("Ya casi está la versión nueva ⏳"),
        ]
    )
    gate, channel = asyncio.Event(), FakeChannel()
    chat, background = build(model, CountingImageGen(gate=gate))
    photo = chat.photos.add(SENDER, make_image((800, 1000)), None)
    old = Post(
        POST_ID,
        SENDER,
        [PostImage("/media/a.jpg", b"x")],
        "Mesa de roble",
        style="design",
        source_photos=[photo],
    )
    await chat.lifecycle.add(old)

    await chat.handler.handle(message("text", text="¿cómo quedó?"), channel)
    await chat.handler.handle(message("text", text="cambiale el fondo a verde"), channel)
    await chat.handler.handle(message("text", text=words), channel)

    assert json.loads(model.calls[-1][-1]["result"]) == {"error": "revision_in_progress"}
    assert old.status == "revising"
    gate.set()
    await background.join()
    assert old.status == "replaced"
    assert [post.id for post in await chat.lifecycle.pending(SENDER)] != [POST_ID]
    assert len(await chat.lifecycle.pending(SENDER)) == 1


async def test_a_yes_to_publishing_later_gets_the_typed_form_s_answer() -> None:
    result, status = await answer_with_a_yes("Quedó lindo. ¿Te parece si lo subo mañana?", "sí")

    assert result == {"error": "scheduling_not_available"}
    assert status == "pending_approval"


async def test_a_yes_to_publishing_now_still_approves() -> None:
    result, status = await answer_with_a_yes("¿Lo publico ya?", "sí")

    assert "error" not in result
    assert status != "pending_approval"


@pytest.mark.parametrize(
    "event",
    [
        BrandSummaryReady("Katei", "• cálidos"),
        JobFailed(JOB_UUID, "generate_brand"),
        BrandGenerating(),
    ],
    ids=lambda event: type(event).__name__,
)
async def test_a_verbatim_event_after_the_publish_question_disarms_a_bare_yes(
    event: Event,
) -> None:
    model = ScriptedModel(replies=[text_reply("¿Lo subo?"), APPROVE, text_reply("ok")])
    chat, _ = build(model)
    await chat.lifecycle.add(
        Post(POST_ID, SENDER, [PostImage("/media/a.jpg", b"x")], "Mesa de roble")
    )
    channel = FakeChannel()
    await chat.handler.handle(message("text", text="¿cómo quedó?"), channel)

    await chat.notify(SENDER, event, channel)
    await chat.handler.handle(message("text", text="sí"), channel)

    assert json.loads(model.calls[-1][-1]["result"]) == {"error": "approval_not_explicit"}
    post = await chat.lifecycle.get(SENDER, POST_ID)
    assert post
    assert post.status == "pending_approval"


class Down(FakeChannel):
    async def send_text(self, to: str, text: str) -> str:
        raise ChannelError("boom")


async def test_a_verbatim_event_that_never_reached_the_owner_keeps_the_offer() -> None:
    model = ScriptedModel(replies=[text_reply("¿Lo subo?"), APPROVE, text_reply("ok")])
    chat, _ = build(model)
    await chat.lifecycle.add(
        Post(POST_ID, SENDER, [PostImage("/media/a.jpg", b"x")], "Mesa de roble")
    )
    channel = FakeChannel()
    await chat.handler.handle(message("text", text="¿cómo quedó?"), channel)

    with pytest.raises(ChannelError):
        await chat.notify(SENDER, BrandGenerating(), Down())
    await chat.handler.handle(message("text", text="sí"), channel)

    assert "error" not in json.loads(model.calls[-1][-1]["result"])
    post = await chat.lifecycle.get(SENDER, POST_ID)
    assert post
    assert post.status != "pending_approval"
