"""The Post lifecycle through its interface: state changes, ADR 0007 and the Approval inputs."""

from datetime import timedelta

import pytest

from app.conversation.approval import Approval
from app.conversation.photos import Photo, local_now
from app.posts.lifecycle import ApprovedPost, PostLifecycle
from app.posts.store import InMemoryPosts, Post, PostImage, PostStatus

SENDER = "59899000000"
OTHER_SENDER = "59899000001"


def sent_post(post_id: str = "p1", sender: str = SENDER) -> Post:
    return Post(post_id, sender, [PostImage(f"/media/{post_id}.jpg", b"jpeg")], "Mesa de roble")


async def lifecycle_with(*post_ids: str) -> tuple[PostLifecycle, list[Post]]:
    lifecycle = PostLifecycle()
    posts = [sent_post(post_id) for post_id in post_ids]
    for post in posts:
        await lifecycle.add(post)
    return lifecycle, posts


def photo(received_at_offset: timedelta) -> Photo:
    return Photo("f1", b"jpeg", None, received_at=local_now() + received_at_offset)


async def approve_and_publish(lifecycle: PostLifecycle, post: Post) -> None:
    await lifecycle.approve(SENDER, post.id)
    approved = await lifecycle.authorize_tap(SENDER, post.id)
    assert approved is not None
    await lifecycle.begin_publish(approved)


# State changes


async def test_a_new_post_waits_for_the_owner_and_is_pending() -> None:
    lifecycle, [post] = await lifecycle_with("p1")

    assert lifecycle.awaiting_approval(post)
    assert await lifecycle.pending(SENDER) == [post]


async def test_yes_reaction_approves_only_the_exact_message_that_asked_to_publish() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await lifecycle.note_reply(SENDER, "¡Listo! ¿Lo subo?", post.id)
    await lifecycle.note_sent(SENDER, "wamid.OUT")

    assert await lifecycle.reaction_approval(SENDER, "👍", "wamid.OTHER", []) == Approval()
    assert await lifecycle.reaction_approval(SENDER, "❤️", "wamid.OUT", []) == Approval()
    assert (await lifecycle.reaction_approval(SENDER, "👍", "wamid.OUT", [])).post_id == post.id


async def test_yes_reaction_cannot_approve_after_new_photos_arrive() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await lifecycle.note_reply(SENDER, "¡Listo! ¿Lo subo?", post.id)
    await lifecycle.note_sent(SENDER, "wamid.OUT")

    approval = await lifecycle.reaction_approval(
        SENDER, "👍", "wamid.OUT", [photo(timedelta(seconds=1))]
    )

    assert approval == Approval()
    assert post.status == "pending_approval"


async def test_yes_reaction_to_a_later_question_gets_the_scheduling_answer() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await lifecycle.note_reply(SENDER, "¿Te parece si lo subo mañana?", post.id)
    await lifecycle.note_sent(SENDER, "wamid.OUT")

    approval = await lifecycle.reaction_approval(SENDER, "👍", "wamid.OUT", [])

    assert approval == Approval(reason="scheduling_not_available")
    assert post.status == "pending_approval"


async def test_yes_reaction_to_a_post_being_revised_waits_for_the_new_version() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await lifecycle.note_reply(SENDER, "¡Listo! ¿Lo subo?", post.id)
    await lifecycle.note_sent(SENDER, "wamid.OUT")
    await lifecycle.begin_revision(SENDER, post.id)

    approval = await lifecycle.reaction_approval(SENDER, "👍", "wamid.OUT", [])

    assert approval == Approval(reason="revision_in_progress")
    assert post.status == "revising"


async def test_yes_reaction_to_an_earlier_question_approves_nothing() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await lifecycle.note_reply(SENDER, "¡Listo! ¿Lo subo?", post.id)
    await lifecycle.note_sent(SENDER, "wamid.FIRST")
    await lifecycle.note_reply(SENDER, "¡Listo! ¿Lo subo?", post.id)
    await lifecycle.note_sent(SENDER, "wamid.SECOND")

    assert await lifecycle.reaction_approval(SENDER, "👍", "wamid.FIRST", []) == Approval()


async def test_the_tap_approves_only_a_post_still_waiting_for_it() -> None:
    lifecycle, [post] = await lifecycle_with("p1")

    assert await lifecycle.approve(SENDER, "p1") is post
    assert post.status == "approved"
    assert await lifecycle.approve(SENDER, "p1") is None  # a second tap is stale
    assert await lifecycle.approve(OTHER_SENDER, "p1") is None  # and so is another Owner's


async def test_an_approved_post_is_still_pending_so_subilo_can_publish_it() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await lifecycle.approve(SENDER, "p1")

    assert not lifecycle.awaiting_approval(post)
    assert await lifecycle.pending(SENDER) == [post]


@pytest.mark.parametrize("approve_first", [False, True])
async def test_a_pending_or_approved_post_can_be_discarded_once(approve_first: bool) -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    if approve_first:
        await lifecycle.approve(SENDER, "p1")

    assert await lifecycle.discard(SENDER, "p1") is post
    assert post.status == "discarded"
    assert await lifecycle.discard(SENDER, "p1") is None
    assert await lifecycle.pending(SENDER) == []
    assert await lifecycle.discarded_post(SENDER, "p1") is post


async def test_a_post_that_is_not_discarded_is_not_offered_for_another() -> None:
    lifecycle, _ = await lifecycle_with("p1")

    assert await lifecycle.discarded_post(SENDER, "p1") is None


async def test_replacing_a_post_retires_it_from_the_pending_list() -> None:
    lifecycle, [post] = await lifecycle_with("p1")

    await lifecycle.replace(post)

    assert post.status == "replaced"
    assert await lifecycle.pending(SENDER) == []
    assert await lifecycle.pending_post(SENDER, "p1") is None


async def new_version(lifecycle: PostLifecycle, post_id: str) -> Post:
    post = Post(post_id, SENDER, [PostImage("/media/new.jpg", b"jpeg")], "Otra", "generating")
    await lifecycle.add(post)
    return post


async def test_a_delivered_post_waits_for_approval_and_retires_only_a_pending_one() -> None:
    lifecycle, [pending, busy] = await lifecycle_with("p1", "p2")
    await approve_and_publish(lifecycle, busy)
    first, second = await new_version(lifecycle, "n1"), await new_version(lifecycle, "n2")

    assert await lifecycle.pending(SENDER) == [pending]
    assert await lifecycle.deliver(SENDER, "n1", "p1") is True
    assert await lifecycle.deliver(SENDER, "n2", "p2") is False

    assert (pending.status, busy.status) == ("replaced", "publishing")
    assert await lifecycle.pending(SENDER) == [first, second]


async def test_a_post_being_sent_is_neither_listed_nor_approvable() -> None:
    lifecycle, _ = await lifecycle_with()
    post = await new_version(lifecycle, "n1")

    assert await lifecycle.all(SENDER) == []
    await lifecycle.approve(SENDER, "n1")
    assert post.status == "generating"
    await lifecycle.drop(SENDER, "n1")
    assert await lifecycle.get(SENDER, "n1") is None


async def test_a_revision_or_video_starts_only_from_a_pending_post() -> None:
    lifecycle, [post, done] = await lifecycle_with("p1", "p2")
    await approve_and_publish(lifecycle, done)
    await lifecycle.published(done, "https://instagram.test/p/1", "ext-1")

    assert await lifecycle.approvable_post(SENDER, "p1") is post
    assert await lifecycle.approvable_post(SENDER, "nope") == {"error": "unknown_post"}
    assert await lifecycle.approvable_post(SENDER, "p2") == {
        "error": "post_not_pending",
        "status": "published",
    }


# ADR 0007: the publisher only gets what the lifecycle authorizes


async def test_text_approval_authorizes_only_the_post_this_turns_approval_names() -> None:
    lifecycle, [post, _] = await lifecycle_with("p1", "p2")

    approved = await lifecycle.authorize_text(SENDER, "p1", Approval(post_id="p1"))

    assert isinstance(approved, ApprovedPost)
    assert approved.post is post


async def test_text_approval_without_the_owners_words_authorizes_nothing() -> None:
    lifecycle, _ = await lifecycle_with("p1")

    assert await lifecycle.authorize_text(SENDER, "p1", Approval()) == {
        "error": "approval_not_explicit"
    }
    assert await lifecycle.authorize_text(SENDER, "p1", Approval(post_id="p2")) == {
        "error": "approval_not_explicit"
    }


async def test_a_refused_approval_carries_the_numbered_list_for_the_owner() -> None:
    lifecycle, _ = await lifecycle_with("p1")
    pending = [{"n": 1, "post_id": "p1"}]

    refused = await lifecycle.authorize_text(
        SENDER, "p1", Approval(reason="several_pending", pending=pending)
    )

    assert refused == {"error": "several_pending", "pending": pending}


async def test_text_approval_refuses_unknown_and_no_longer_pending_posts() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    approval = Approval(post_id="p1")
    assert await lifecycle.authorize_text(SENDER, "nope", approval) == {"error": "unknown_post"}

    await lifecycle.replace(post)

    assert await lifecycle.authorize_text(SENDER, "p1", approval) == {
        "error": "post_not_pending",
        "status": "replaced",
    }


async def test_the_tap_publishes_only_a_post_approved_with_its_own_button() -> None:
    lifecycle, _ = await lifecycle_with("p1")

    assert await lifecycle.authorize_tap(SENDER, "p1") is None  # [Publicar ahora] before [Aprobar]
    await lifecycle.approve(SENDER, "p1")
    assert isinstance(await lifecycle.authorize_tap(SENDER, "p1"), ApprovedPost)
    assert await lifecycle.authorize_tap(OTHER_SENDER, "p1") is None


def test_only_the_lifecycle_can_mint_an_approved_post() -> None:
    post = sent_post()

    with pytest.raises(TypeError):
        ApprovedPost(post, object())


async def test_a_retry_is_authorized_only_after_a_definite_failure() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    assert await lifecycle.authorize_retry(SENDER, "p1") is None

    await approve_and_publish(lifecycle, post)
    assert await lifecycle.authorize_retry(SENDER, "p1") is None  # still publishing
    await lifecycle.failed(post)

    approved = await lifecycle.authorize_retry(SENDER, "p1")
    assert approved is not None
    assert await lifecycle.begin_publish(approved) is post
    assert post.publish_attempts == 2
    assert post.idempotency_key == "p1-r2"


async def test_of_two_approvals_authorized_at_once_only_one_starts_a_publish() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    by_text = await lifecycle.authorize_text(SENDER, "p1", Approval(post_id="p1"))
    by_reaction = await lifecycle.authorize_text(SENDER, "p1", Approval(post_id="p1"))
    assert isinstance(by_text, ApprovedPost) and isinstance(by_reaction, ApprovedPost)

    assert await lifecycle.begin_publish(by_text) is post
    assert await lifecycle.begin_publish(by_reaction) is None
    assert post.publish_attempts == 1


async def test_an_approval_does_not_outlive_a_change_to_the_post() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    approved = await lifecycle.authorize_text(SENDER, "p1", Approval(post_id="p1"))
    assert isinstance(approved, ApprovedPost)

    await lifecycle.begin_revision(SENDER, "p1")

    assert await lifecycle.begin_publish(approved) is None
    assert post.status == "revising"


# Publishing outcomes


@pytest.mark.parametrize("status", ["pending_approval", "discarded", "published"])
async def test_only_a_publish_under_way_can_end(status: PostStatus) -> None:
    lifecycle = PostLifecycle()
    post = sent_post()
    post.status = status
    await lifecycle.add(post)

    await lifecycle.failed(post)

    assert post.status == status  # above all, a published post never becomes retryable


async def test_a_publish_starts_busy_and_counts_the_attempt() -> None:
    lifecycle, [post] = await lifecycle_with("p1")

    await approve_and_publish(lifecycle, post)

    assert post.status == "publishing"
    assert post.publish_attempts == 1
    assert await lifecycle.authorize_tap(SENDER, "p1") is None  # a second tap finds it busy


async def test_a_published_post_keeps_its_permalink_and_leaves_the_pending_list() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await approve_and_publish(lifecycle, post)

    await lifecycle.published(post, "https://instagram.test/p/1", "ext-1")

    assert (post.status, post.permalink, post.external_post_id) == (
        "published",
        "https://instagram.test/p/1",
        "ext-1",
    )
    assert await lifecycle.pending(SENDER) == []


async def test_an_unknown_outcome_is_pending_never_a_failure() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await approve_and_publish(lifecycle, post)

    await lifecycle.publish_pending(post, "ext-9")

    assert post.status == "publish_pending"
    assert post.external_post_id == "ext-9"
    assert (
        await lifecycle.authorize_retry(SENDER, "p1") is None
    )  # it may be live: never publish again


async def test_a_busy_post_is_not_dropped_when_the_store_is_full() -> None:
    lifecycle = PostLifecycle(InMemoryPosts(max_per_sender=1))
    busy = sent_post("p1")
    await lifecycle.add(busy)
    await approve_and_publish(lifecycle, busy)

    await lifecycle.add(sent_post("p2"))

    assert await lifecycle.get(SENDER, "p1") is busy


# Approval inputs


async def test_several_pending_posts_are_listed_and_the_next_number_picks_from_that_list() -> None:
    lifecycle, [first, second] = await lifecycle_with("p1", "p2")

    asked = await lifecycle.approval_for(SENDER, "subilo", attached=False, recent_photos=[])
    await lifecycle.replace(first)  # the list the Owner saw still decides what "2" means
    picked = await lifecycle.approval_for(SENDER, "la segunda", attached=False, recent_photos=[])

    assert asked.reason == "several_pending"
    assert [item["post_id"] for item in asked.pending] == ["p1", "p2"]
    assert picked.post_id == second.id


async def test_a_number_means_nothing_when_no_list_was_shown() -> None:
    lifecycle, _ = await lifecycle_with("p1", "p2")

    assert await lifecycle.approval_for(SENDER, "2", attached=False, recent_photos=[]) == Approval()


async def test_one_pending_post_is_approved_by_subilo() -> None:
    lifecycle, _ = await lifecycle_with("p1")

    approval = await lifecycle.approval_for(SENDER, "subilo", attached=False, recent_photos=[])

    assert approval.post_id == "p1"


async def test_photos_with_the_message_or_after_the_post_ask_for_a_post_not_an_approval() -> None:
    lifecycle, _ = await lifecycle_with("p1")
    later = photo(timedelta(minutes=5))

    attached = await lifecycle.approval_for(SENDER, "subilo", attached=True, recent_photos=[])
    waiting = await lifecycle.approval_for(SENDER, "subilo", attached=False, recent_photos=[later])

    assert attached == Approval()
    assert waiting == Approval()


async def test_a_photo_sent_before_the_post_does_not_block_its_approval() -> None:
    lifecycle, _ = await lifecycle_with("p1")
    earlier = photo(timedelta(minutes=-5))

    approval = await lifecycle.approval_for(
        SENDER, "subilo", attached=False, recent_photos=[earlier]
    )

    assert approval.post_id == "p1"


async def test_a_yes_approves_only_the_post_the_last_reply_asked_to_publish() -> None:
    lifecycle, _ = await lifecycle_with("p1")
    assert (
        await lifecycle.approval_for(SENDER, "sí", attached=False, recent_photos=[]) == Approval()
    )

    await lifecycle.note_reply(SENDER, "Quedó lindo. ¿Lo subo?")
    assert (
        await lifecycle.approval_for(SENDER, "sí", attached=False, recent_photos=[])
    ).post_id == "p1"

    await lifecycle.note_reply(SENDER, "¿Le cambio el título?")  # a newer reply asks nothing
    assert (
        await lifecycle.approval_for(SENDER, "sí", attached=False, recent_photos=[]) == Approval()
    )


async def test_a_reply_about_a_post_offers_that_post_even_with_several_pending() -> None:
    lifecycle, _ = await lifecycle_with("p1", "p2")

    await lifecycle.note_reply(SENDER, "¿Lo subo?", "p2")

    assert (
        await lifecycle.approval_for(SENDER, "dale", attached=False, recent_photos=[])
    ).post_id == "p2"


async def test_a_reply_that_asks_about_no_pending_post_offers_nothing() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await lifecycle.replace(post)

    await lifecycle.note_reply(SENDER, "¿Lo subo?", "p1")

    assert (
        await lifecycle.approval_for(SENDER, "sí", attached=False, recent_photos=[]) == Approval()
    )


async def test_approval_state_is_per_sender() -> None:
    lifecycle, _ = await lifecycle_with("p1")
    await lifecycle.note_reply(SENDER, "¿Lo subo?")

    approval = await lifecycle.approval_for(OTHER_SENDER, "sí", attached=False, recent_photos=[])

    assert approval == Approval()


# A Post being revised (BUG-3)


@pytest.mark.parametrize("approve_first", [False, True])
async def test_a_post_being_revised_cannot_be_approved_or_published(approve_first: bool) -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    if approve_first:
        await lifecycle.approve(SENDER, "p1")

    await lifecycle.begin_revision(SENDER, "p1")

    assert post.status == "revising"
    assert await lifecycle.revising(SENDER, "p1")
    assert await lifecycle.pending(SENDER) == []
    assert await lifecycle.approve(SENDER, "p1") is None
    assert await lifecycle.authorize_tap(SENDER, "p1") is None
    assert await lifecycle.authorize_text(SENDER, "p1", Approval(post_id="p1")) == {
        "error": "revision_in_progress"
    }
    assert await lifecycle.approvable_post(SENDER, "p1") == {"error": "revision_in_progress"}


async def test_subilo_and_a_yes_wait_for_the_new_version() -> None:
    lifecycle, _ = await lifecycle_with("p1")
    await lifecycle.note_reply(SENDER, "¿Lo subo así o le cambio algo?")
    await lifecycle.begin_revision(SENDER, "p1")

    for words in ("subilo", "sí", "dale subilo"):
        approval = await lifecycle.approval_for(SENDER, words, attached=False, recent_photos=[])
        assert approval == Approval(reason="revision_in_progress")


@pytest.mark.parametrize(
    ("approve_first", "status"), [(False, "pending_approval"), (True, "approved")]
)
async def test_a_failed_revision_gives_the_post_back_as_it_was(
    approve_first: bool, status: str
) -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    if approve_first:
        await lifecycle.approve(SENDER, "p1")
    await lifecycle.begin_revision(SENDER, "p1")

    assert await lifecycle.cancel_revision(SENDER, "p1")

    assert post.status == status
    assert not await lifecycle.revising(SENDER, "p1")
    assert await lifecycle.pending(SENDER) == [post]


async def test_the_revised_post_is_retired_when_its_new_version_arrives() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await lifecycle.begin_revision(SENDER, "p1")

    await new_version(lifecycle, "n1")

    assert await lifecycle.deliver(SENDER, "n1", "p1")

    assert post.status == "replaced"
    assert not await lifecycle.cancel_revision(SENDER, "p1")
    assert post.status == "replaced"


async def test_only_a_pending_post_can_be_locked_for_a_revision() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await approve_and_publish(lifecycle, post)

    assert not await lifecycle.begin_revision(SENDER, "p1")
    assert not await lifecycle.begin_revision(SENDER, "nope")

    assert post.status == "publishing"
    assert not await lifecycle.cancel_revision(SENDER, "p1")


# A newer Post that arrived incomplete (#214)


async def says(lifecycle: PostLifecycle, words: str) -> Approval:
    return await lifecycle.approval_for(SENDER, words, attached=False, recent_photos=[])


async def test_after_an_incomplete_post_subilo_does_not_publish_the_older_one() -> None:
    lifecycle, _ = await lifecycle_with("p1")
    await lifecycle.note_reply(SENDER, "¡Listo! ¿Lo subo?", "p1")
    await lifecycle.note_sent(SENDER, "wamid.OUT")

    await lifecycle.note_incomplete(SENDER)

    asked = await says(lifecycle, "subilo")
    assert (asked.post_id, asked.reason) == (None, "incomplete_post_sent")
    assert [item["post_id"] for item in asked.pending] == ["p1"]
    assert (await says(lifecycle, "subilo")).post_id is None  # insisting changes nothing
    assert (await says(lifecycle, "sí")).reason == "incomplete_post_sent"
    assert (await lifecycle.reaction_approval(SENDER, "👍", "wamid.OUT", [])).post_id is None


@pytest.mark.parametrize("words", ["subilo", "sí"])
async def test_once_asked_about_the_older_post_the_owner_can_approve_it(words: str) -> None:
    lifecycle, _ = await lifecycle_with("p1")
    await lifecycle.note_incomplete(SENDER)
    await lifecycle.note_reply(SENDER, "Ese llegó incompleto.")  # asks about nothing
    assert (await says(lifecycle, "subilo")).post_id is None

    await lifecycle.note_reply(SENDER, "¡Qué bueno! ¿Lo subo?")  # which one? still unclear
    assert (await says(lifecycle, "sí")).post_id is None

    await lifecycle.note_reply(SENDER, "Queda el de la mesa. ¿Lo subo?", "p1")

    assert (await says(lifecycle, words)).post_id == "p1"


async def test_the_buttons_of_the_older_post_still_work_after_an_incomplete_one() -> None:
    lifecycle, [post] = await lifecycle_with("p1")
    await lifecycle.note_incomplete(SENDER)

    assert await lifecycle.approve(SENDER, "p1") is not None
    assert await lifecycle.authorize_tap(SENDER, post.id) is not None


async def test_a_whole_post_after_an_incomplete_one_is_approved_by_subilo() -> None:
    """Even if the reply about it asked nothing."""
    lifecycle, [old] = await lifecycle_with("p1")
    await lifecycle.note_incomplete(SENDER)
    new = sent_post("p2")
    new.status = "generating"
    await lifecycle.add(new)
    await lifecycle.deliver(SENDER, "p2", replaces=old.id)

    assert (await says(lifecycle, "subilo")).post_id == "p2"


async def test_one_post_done_arriving_does_not_unblock_another_still_arriving() -> None:
    lifecycle, _ = await lifecycle_with("p1")
    lifecycle.begin_arriving(SENDER, "p2")
    lifecycle.begin_arriving(SENDER, "p3")

    lifecycle.end_arriving(SENDER, "p2")
    assert (await says(lifecycle, "subilo")).reason == "post_arriving"

    lifecycle.end_arriving(SENDER, "p3")
    assert (await says(lifecycle, "subilo")).post_id == "p1"
