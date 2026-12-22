"""ORM models for the tables the code uses so far.

The schema itself is migrations/versions/0001_initial.sql (data-model.md); a table gets a model
here when a task starts writing it.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import BigInteger, DateTime, ForeignKey, Identity, Numeric, Text, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    type_annotation_map = {
        dict[str, Any]: JSONB,
        list[str]: JSONB,
        datetime: DateTime(timezone=True),
    }


class Business(Base):
    __tablename__ = "businesses"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    owner_phone: Mapped[str]
    owner_name: Mapped[str | None]
    name: Mapped[str | None]
    category: Mapped[str | None]
    one_liner: Mapped[str | None]
    description: Mapped[str | None]
    location: Mapped[str | None]
    website: Mapped[str | None]
    instagram_handle: Mapped[str | None]
    timezone: Mapped[str] = mapped_column(server_default="America/Montevideo")
    onboarding_state: Mapped[str] = mapped_column(server_default="new")
    # Raw wizard answers: {"brand": {...}, "preferences": {...}}. Reassign, don't mutate in place:
    # SQLAlchemy only notices a new dict.
    onboarding_data: Mapped[dict[str, Any]] = mapped_column(server_default="{}")
    conversation_state: Mapped[dict[str, Any]] = mapped_column(server_default="{}")
    conversation_summary: Mapped[str | None]
    # What a bare "sí" or "la segunda" means now (`posts/approval_context.py`)
    approval_context: Mapped[dict[str, Any] | None]
    # When the Owner last wrote: WhatsApp takes free-form messages only within 24 h of it (#204).
    last_inbound_at: Mapped[datetime | None]
    channel: Mapped[str] = mapped_column(server_default="whatsapp")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class MagicLink(Base):
    __tablename__ = "magic_links"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"))
    token_hash: Mapped[str]
    purpose: Mapped[str] = mapped_column(server_default="onboarding")
    expires_at: Mapped[datetime]
    completed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Product(Base):
    __tablename__ = "products"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"))
    name: Mapped[str]
    description: Mapped[str] = mapped_column(server_default="")
    price: Mapped[str | None]
    category: Mapped[str | None]
    position: Mapped[int] = mapped_column(server_default="0")
    archived_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class BrandAsset(Base):
    __tablename__ = "brand_assets"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"))
    kind: Mapped[str]
    source: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="uploading")
    storage_path: Mapped[str]
    mime_type: Mapped[str]
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    width: Mapped[int | None]
    height: Mapped[int | None]
    duration_ms: Mapped[int | None]
    derived_from_asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("brand_assets.id"))
    owner_hint: Mapped[str | None]
    external_id: Mapped[str | None]
    analysis: Mapped[dict[str, Any] | None]
    palette: Mapped[list[str] | None]
    archived_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AssetProduct(Base):
    __tablename__ = "asset_products"

    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("brand_assets.id"), primary_key=True)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id"), primary_key=True)
    source: Mapped[str]


class BrandBrainVersion(Base):
    __tablename__ = "brand_brains"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"))
    version: Mapped[int]
    data: Mapped[dict[str, Any]]
    reason: Mapped[str]
    # Empty while the summary waits for the Owner's next message (#204).
    summary_sent_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class SocialAccount(Base):
    __tablename__ = "social_accounts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"))
    platform: Mapped[str]
    provider: Mapped[str]
    provider_profile_id: Mapped[str | None]
    provider_account_id: Mapped[str | None]
    handle: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default="pending")
    # `import_instagram` claims it (reads, then nulls it) when it starts (#102)
    access_token: Mapped[str | None]
    token_expires_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("businesses.id"))
    kind: Mapped[str]
    payload: Mapped[dict[str, Any]] = mapped_column(server_default="{}")
    status: Mapped[str] = mapped_column(server_default="queued")
    result: Mapped[dict[str, Any] | None]
    error: Mapped[str | None]
    # How many times the runner claimed it: an interrupted job runs again only once (#178)
    attempts: Mapped[int] = mapped_column(server_default="0")
    # When the Owner got the failure message with its Reintentar button
    retry_offered_at: Mapped[datetime | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ConversationStep(Base):
    __tablename__ = "conversation_steps"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"))
    step: Mapped[dict[str, Any]]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class OwnerNote(Base):
    __tablename__ = "owner_notes"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"))
    text: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    archived_at: Mapped[datetime | None]


class NicheReportRow(Base):
    """One week's Niche Report of a niche (ADR 0025); `report` is a `NicheReport`."""

    __tablename__ = "niche_reports"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    niche_id: Mapped[str]
    week_start: Mapped[date]
    report: Mapped[dict[str, Any]]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class InboundDelivery(Base):
    """A WhatsApp message id the webhook accepted: the durable dedupe key (#105)."""

    __tablename__ = "inbound_deliveries"

    external_id: Mapped[str] = mapped_column(primary_key=True)
    received_at: Mapped[datetime] = mapped_column(server_default=func.now())


class PilotSender(Base):
    """A WhatsApp number let into the closed pilot (#186), added by hand in the SQL editor."""

    __tablename__ = "pilot_senders"

    phone: Mapped[str] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class PostRow(Base):
    """An image Post or Carousel sent to the Owner. `posts/db_store.py` is its only writer: a
    status changes on `PostLifecycle`'s word (ADR 0007), and the table's checks refuse one past the
    Approval without `approved_at` and `approval_source`."""

    __tablename__ = "posts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"))
    origin: Mapped[str]
    format: Mapped[str]
    brief: Mapped[str]
    status: Mapped[Any] = mapped_column(Text)  # a PostStatus
    caption: Mapped[str | None]
    style: Mapped[Literal["photos", "design"]] = mapped_column(Text)
    slide_count: Mapped[int | None]
    with_logo: Mapped[bool]
    candidate_asset_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID(as_uuid=True)))
    image_brief: Mapped[dict[str, Any] | None]
    publish_attempts: Mapped[int] = mapped_column(server_default="0")
    before_revision: Mapped[Any] = mapped_column(Text)  # a PostStatus, or null
    approved_at: Mapped[datetime | None]
    approval_source: Mapped[Any] = mapped_column(Text)  # an ApprovalSource, or null
    published_at: Mapped[datetime | None]
    external_post_id: Mapped[str | None]
    permalink: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())


class PostSlideRow(Base):
    """One image of a Post, in order; only a design has text, a prompt and a scene."""

    __tablename__ = "post_slides"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    post_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("posts.id"))
    revision: Mapped[int]
    idx: Mapped[int]
    role: Mapped[str | None]
    text: Mapped[dict[str, Any] | None]  # a SlideCopy
    prompt: Mapped[str | None]
    image_path: Mapped[str]
    provider: Mapped[str | None]
    model: Mapped[str | None]
    token: Mapped[str | None]
    scene_path: Mapped[str | None]


class AgentRun(Base):
    """One model call: what it used and its estimated cost (T10, #205). `app.llm.ledger` writes
    it in batches, off the request path; rows are never updated."""

    __tablename__ = "agent_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("businesses.id"))
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id"))
    post_id: Mapped[str | None]
    agent: Mapped[str]
    model: Mapped[str]
    effort: Mapped[str | None]
    service_tier: Mapped[str | None]
    input: Mapped[dict[str, Any] | None]
    output: Mapped[dict[str, Any] | None]
    stop_reason: Mapped[str | None]
    input_tokens: Mapped[int | None]
    cache_read_tokens: Mapped[int | None]
    thought_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    image_size: Mapped[str | None]
    image_count: Mapped[int | None]
    video_seconds: Mapped[int | None]
    latency_ms: Mapped[int | None]
    error: Mapped[str | None]
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    created_at: Mapped[datetime]
