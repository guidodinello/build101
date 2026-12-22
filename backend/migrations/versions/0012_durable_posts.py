"""Durable Posts, Slides and Approval context (#181)

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-22
"""

import re
from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = Path(__file__).with_suffix(".sql")


def upgrade() -> None:
    for statement in re.split(r";\s*$", SCHEMA.read_text(), flags=re.MULTILINE):
        if statement.strip():
            op.execute(statement)


def downgrade() -> None:
    op.execute("alter table businesses drop column if exists approval_context")

    op.execute("drop index if exists uq_post_slides_token")
    op.execute(
        "update post_slides set role = coalesce(role, 'content'), text = coalesce(text, '{}'), "
        "prompt = coalesce(prompt, ''), image_url = coalesce(image_url, ''), "
        "provider = coalesce(provider, 'none')"
    )
    op.execute(
        "alter table post_slides drop column if exists token, "
        "drop column if exists scene_path, "
        "alter column role set not null, alter column text set not null, "
        "alter column prompt set not null, alter column image_url set not null, "
        "alter column provider set not null"
    )

    op.execute("drop index if exists ix_posts_business_id_created_at")
    for constraint in (
        "ck_posts_approved_before_publish",
        "ck_posts_approval_source_has_date",
        "ck_posts_approval_source",
        "ck_posts_before_revision",
        "ck_posts_publish_attempts_not_negative",
        "ck_posts_style",
        "ck_posts_status",
    ):
        op.execute(f"alter table posts drop constraint if exists {constraint}")
    # The old check has no status for these. A Post that may be live becomes `published`, never
    # `failed`, which could be published again.
    op.execute("update posts set status = 'discarded' where status = 'replaced'")
    op.execute(
        "update posts set status = 'published' "
        "where status in ('publish_pending', 'publish_unconfirmed')"
    )
    op.execute(
        "alter table posts add constraint ck_posts_status check (status in ('generating',"
        "'pending_approval','revising','approved','publishing','scheduled','published','failed',"
        "'discarded'))"
    )
    op.execute(
        "alter table posts add constraint ck_posts_approved_before_publish check ("
        "status not in ('publishing','scheduled','published') or approved_at is not null)"
    )
    op.execute(
        "alter table posts drop column if exists caption, drop column if exists style, "
        "drop column if exists slide_count, drop column if exists with_logo, "
        "drop column if exists publish_attempts, drop column if exists before_revision, "
        "drop column if exists approval_source"
    )
