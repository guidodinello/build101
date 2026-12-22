from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol, TypedDict, Unpack, override

from app.carousel.generator import GeneratedSlide
from app.carousel.schemas import CarouselBrief, CarouselCopy
from app.conversation.photos import Photo, local_now

MAX_POSTS_PER_SENDER = 10  # each holds its JPEGs until it is published or dropped

PostStatus = Literal[
    "generating",  # stored, not sent yet: nothing lists it, approves it or publishes it
    "pending_approval",
    "approved",  # [Aprobar] tapped; "subilo" or [Publicar ahora] publishes it
    "discarded",
    "publishing",
    "publish_pending",  # not final or not known: the post may be live, never report a failure
    "published",
    "failed",  # definite failure only; [Reintentar] publishes again with a new key
    "publish_unconfirmed",  # still pending after the last follow-up: never republished on its own
    "replaced",  # a newer revision was sent; no longer approvable
    "revising",  # its new version is being made: nothing approves or publishes it (BUG-3)
]
# How the Owner approved, stored with the Post (ADR 0007): the [Aprobar] tap, words like "subilo",
# a yes to "¿Lo subo?", a pick from the numbered list, or a yes reaction to the question.
ApprovalSource = Literal["button", "text", "yes", "numbered", "reaction"]
# Statuses a post keeps while a publish may still be running or resolving.
BUSY: frozenset[PostStatus] = frozenset({"publishing", "publish_pending"})
GENERATING: frozenset[PostStatus] = frozenset({"generating"})
# Statuses "subilo" can still publish.
APPROVABLE: frozenset[PostStatus] = frozenset({"pending_approval", "approved"})


@dataclass(frozen=True, slots=True)
class PostImage:
    path: str  # where it is served, relative to the public URL
    data: bytes | None  # None: in storage, `PostStore.images` downloads it


@dataclass(frozen=True, slots=True)
class PostDesign:
    """What a design was rendered from: its text, its brief and its text-free scenes."""

    copy: CarouselCopy
    brief: CarouselBrief
    scenes: list[GeneratedSlide]


@dataclass(frozen=True, slots=True)
class PostVideo:
    path: str  # where the video is served, relative to the public URL
    data: bytes


@dataclass(slots=True)
class Post:
    id: str
    sender: str
    images: list[PostImage]  # slide order
    caption: str  # caption + hashtags, as the Owner received it
    status: PostStatus = "pending_approval"
    permalink: str | None = None
    external_post_id: str | None = None
    created_at: datetime = field(default_factory=local_now)
    # What made it, so [Sí, otro] after [Descartar] can make another from the same request.
    brief: str = ""
    style: Literal["photos", "design"] = "photos"
    slide_count: int | None = None
    with_logo: bool = False
    # Read them with `PostStore.photos`: a Post read from the database has none here.
    source_photos: list[Photo] = field(default_factory=list)
    publish_attempts: int = 0
    # What a revision keeps unless the Owner asks otherwise.
    headlines: list[str] = field(default_factory=list)
    style_prompt: str | None = None
    video: PostVideo | None = None  # set: the Post publishes as a Reel
    video_cover_offset_ms: int | None = None
    # Set while `revising`: the status the Post gets back if its new version fails.
    before_revision: PostStatus | None = None
    approved_at: datetime | None = None
    approval_source: ApprovalSource | None = None
    # Only to store a new Post: what it was rendered from, or the Post whose images it keeps.
    design: PostDesign | None = None
    images_from: str | None = None

    @property
    def idempotency_key(self) -> str:
        """New per [Reintentar]: the provider keeps a failed key's result (T57)."""
        return self.id if self.publish_attempts <= 1 else f"{self.id}-r{self.publish_attempts}"

    @property
    def format(self) -> Literal["image", "carousel", "reel"]:
        if self.video is not None:
            return "reel"
        return "image" if len(self.images) == 1 else "carousel"


class PostChanges(TypedDict, total=False):
    """What a status change may write along with the status."""

    permalink: str | None
    external_post_id: str | None
    approved_at: datetime
    approval_source: ApprovalSource
    before_revision: PostStatus | None


class PostStore(Protocol):
    """Where the Posts made for the Owner are kept, per sender.

    Storage only: `PostLifecycle` decides every status change and is the interface the rest of the
    app uses. A `Post` it returns may be a snapshot: read it again after waiting for something.
    """

    async def add(self, post: Post) -> None:
        """Keep a new Post with everything it needs later; raises if it can't."""
        ...

    async def all(self, sender: str) -> list[Post]:
        """The sender's newest Posts that reached them, oldest first."""
        ...

    async def get(self, sender: str, post_id: str) -> Post | None: ...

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
        """Change the status in one step, only if it is one of `allowed` at that moment.

        Returns the Post as changed, or None if it doesn't exist or has another status: of two
        concurrent moves out of the same status, one gets None. `count_attempt` adds one to
        `publish_attempts`, which the publish's idempotency key comes from.
        """
        ...

    async def deliver(
        self, sender: str, post_id: str, replaces: str | None, retirable: frozenset[PostStatus]
    ) -> bool:
        """The Owner has the `generating` Post: it waits for their Approval and, in the same step,
        the Post it `replaces` is retired if its status is one of `retirable` (True if it was)."""
        ...

    async def drop(self, sender: str, post_id: str) -> None:
        """Forget a `generating` Post that didn't reach the Owner."""
        ...

    async def images(self, post: Post) -> list[bytes]:
        """The Post's JPEGs, in Slide order."""
        ...

    async def photos(self, post: Post) -> list[Photo]:
        """The photos it was made from; empty if they weren't all kept."""
        ...


class InMemoryPosts(PostStore):
    """Posts in this process, lost on restart: runs without a database, and video Posts."""

    def __init__(self, max_per_sender: int = MAX_POSTS_PER_SENDER) -> None:
        self._max_per_sender = max_per_sender
        self._posts: defaultdict[str, list[Post]] = defaultdict(list)
        # Video Posts by clip path, so the public route's cache miss is one lookup, not a scan.
        self._by_video_path: dict[str, Post] = {}

    @override
    async def add(self, post: Post) -> None:
        posts = self._posts[post.sender]
        post.design = None  # only a store that outlives the process has a use for the scenes
        posts.append(post)
        if post.video is not None:
            self._by_video_path[post.video.path] = post
        while len(posts) > self._max_per_sender:
            # Oldest first, but never one being sent, or whose publish is running or unresolved.
            droppable = next((p for p in posts if p.status not in BUSY | GENERATING), None)
            if droppable is None:
                break
            posts.remove(droppable)
            if droppable.video is not None:
                self._by_video_path.pop(droppable.video.path, None)

    @override
    async def all(self, sender: str) -> list[Post]:
        return [post for post in self._posts[sender] if post.status not in GENERATING]

    @override
    async def get(self, sender: str, post_id: str) -> Post | None:
        return self._find(sender, post_id)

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
        # No await between the check and the change, so no other task can come in between.
        post = self._find(sender, post_id)
        if post is None or post.status not in allowed:
            return None
        post.status = to
        for name, value in changes.items():
            setattr(post, name, value)
        if count_attempt:
            post.publish_attempts += 1
        return post

    @override
    async def deliver(
        self, sender: str, post_id: str, replaces: str | None, retirable: frozenset[PostStatus]
    ) -> bool:
        post = await self.move(sender, post_id, GENERATING, "pending_approval")
        if post is None:
            raise LookupError(f"post {post_id} is not being generated")
        # Photos that arrived while it was being sent are older than what the Owner saw
        post.created_at = local_now()
        if replaces is None:
            return False
        retired = await self.move(sender, replaces, retirable, "replaced", before_revision=None)
        return retired is not None

    @override
    async def drop(self, sender: str, post_id: str) -> None:
        post = self._find(sender, post_id)
        if post is not None and post.status in GENERATING:
            self._posts[sender].remove(post)

    @override
    async def images(self, post: Post) -> list[bytes]:
        return [image.data for image in post.images if image.data is not None]

    @override
    async def photos(self, post: Post) -> list[Photo]:
        return post.source_photos

    def video(self, path: str) -> bytes | None:
        """The clip served at `path`, if a Post still in the store holds it."""
        post = self._by_video_path.get(path)
        return post.video.data if post and post.video else None

    def _find(self, sender: str, post_id: str) -> Post | None:
        return next((post for post in self._posts[sender] if post.id == post_id), None)
