-- Posts, their Slides and the pending publish question outlive a restart (#181, ADR 0038). `posts`
-- and `post_slides` exist since 0001 and nothing wrote them until now.

-- The previous deployment keeps serving while this runs: fail the deploy fast rather than queue
-- the app's queries behind a lock wait
set local lock_timeout = '5s';

alter table posts
  add column caption          text,                            -- caption + hashtags, as the Owner received it
  add column style            text not null default 'photos',  -- photos as they are, or designed Slides (ADR 0029)
  add column slide_count      int,                             -- as the Owner asked; null: one per photo
  add column with_logo        boolean not null default false,
  add column publish_attempts int not null default 0,          -- the idempotency key of a retry comes from it
  add column before_revision  text,                            -- set while revising: the status it gets back
  -- How the Owner approved (ADR 0007)
  add column approval_source  text;

alter table posts drop constraint ck_posts_status;
alter table posts add constraint ck_posts_status check (status in ('generating','pending_approval',
  'revising','approved','publishing','publish_pending','publish_unconfirmed','scheduled','published',
  'failed','discarded','replaced'));

alter table posts add constraint ck_posts_style check (style in ('photos','design'));
alter table posts add constraint ck_posts_publish_attempts_not_negative check (publish_attempts >= 0);
alter table posts add constraint ck_posts_before_revision check (
  before_revision in ('pending_approval','approved'));
alter table posts add constraint ck_posts_approval_source check (
  approval_source in ('button','text','yes','numbered','reaction'));
-- One way only: a downgrade drops the source of the Approvals it keeps
alter table posts add constraint ck_posts_approval_source_has_date check (
  approval_source is null or approved_at is not null);

-- Every status past the Approval, not only the ones that mean it was published
alter table posts drop constraint ck_posts_approved_before_publish;
alter table posts add constraint ck_posts_approved_before_publish check (
  status not in ('approved','publishing','publish_pending','publish_unconfirmed','scheduled',
    'published','failed') or approved_at is not null);

create index ix_posts_business_id_created_at on posts (business_id, created_at desc);

-- A Slide of a Post with the photos as they are has an image and nothing else
alter table post_slides
  alter column role drop not null,
  alter column text drop not null,
  alter column prompt drop not null,
  alter column image_url drop not null,
  alter column provider drop not null,
  add column token      text,                                  -- /media/{token}.jpg serves image_path
  -- In bucket 'renders': the text-free scene
  add column scene_path text;

create unique index uq_post_slides_token on post_slides (token) where token is not null;

-- {"listed": [post ids], "offered": {"post_id", "later", "message_id"}}: what "la segunda" and a
-- bare "sí" mean now. Not in conversation_state, which onboarding/state.py replaces whole.
alter table businesses add column approval_context jsonb;
