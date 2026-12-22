# Data model

Postgres on Supabase ([ADR 0003](../decisions/0003-database-supabase-sqlalchemy.md)). The schema below is the **current schema**: the initial Alembic migration (`backend/migrations/versions/0001_initial.py`, executing its `.sql`) plus the later ones listed in [Migrations](#migrations). Every change is a new migration; never edit an applied one.

Conventions follow [`.claude/rules/database.md`](../../.claude/rules/database.md): explicitly named constraints and indexes (`uq_`, `ck_`, `ix_`, `{table}_{col}_fkey`), every FK column indexed (or covered by a composite index or unique constraint that starts with it), `timestamptz` everywhere, enum-like values as `text` + `check`, JSON in `jsonb`. Primary keys are UUIDs rather than identity integers, because IDs travel in WhatsApp button payloads and URLs (see the ADR); `conversation_steps`, whose ids never leave the backend and only order the history, uses an identity key.

## Entity overview

```mermaid
erDiagram
    businesses ||--o{ magic_links : has
    businesses ||--o{ products : "Catalog"
    businesses ||--o{ brand_assets : has
    businesses ||--o{ offers : defines
    businesses ||--o{ brand_brains : "versions"
    businesses ||--o{ social_accounts : connects
    businesses ||--o{ content_plans : has
    businesses ||--o{ posts : has
    businesses ||--o{ messages : "conversation"
    businesses ||--o{ jobs : runs
    businesses ||--o{ agent_runs : logs
    content_plans ||--o{ posts : contains
    posts ||--o{ post_revisions : history
    posts ||--o{ post_variations : "generated images"
    posts ||--o{ post_slides : "carousel slides"
    brand_assets ||--o{ posts : "video for (Reels)"
    brand_assets ||--o{ brand_assets : "frames from video"
    brand_assets ||--o{ asset_products : shows
    products ||--o{ asset_products : "shown in"
    offers ||--o{ offer_products : includes
    products ||--o{ offer_products : "part of"
    offers ||--o{ posts : "promoted by"
    niche_reports {
        text niche_id "one report per niche and week, shared by its Businesses"
    }
```

## Schema

```sql
create extension if not exists pgcrypto;

-- One row per Business (= one Owner phone number in the MVP)
create table businesses (
  id                 uuid primary key default gen_random_uuid(),
  owner_phone        text not null,                  -- E.164 without '+', as WhatsApp sends it: "59899123456"
  owner_name         text,                           -- WhatsApp profile name
  name               text,
  category           text,
  one_liner          text,
  description        text,
  location           text,
  website            text,
  instagram_handle   text,
  timezone           text not null default 'America/Montevideo',
  onboarding_state   text not null default 'new',     -- values and moves: backend/app/onboarding/state.py, the only writer
  onboarding_data    jsonb not null default '{}',    -- raw wizard answers: questionnaire ("preferences", with "current_offer_since": the local date the promo was given), 3 words, colors (products live in `products`); "instagram": the import (see Notes)
  conversation_state jsonb not null default '{}',    -- {"awaiting": "post_feedback", "post_id": "..."}; the onboarding keys ("awaiting": "brand_correction", "resume_state") are written only by backend/app/onboarding/state.py
  conversation_summary text,                         -- the orchestrator's summary of the steps compacted out of conversation_steps (ADR 0030, migration 0003)
  channel            text not null default 'whatsapp',
  approval_context   jsonb,                          -- what "sí" and "la segunda" refer to: {listed, offered, incomplete_at} (#181, migration 0012)
  last_inbound_at    timestamptz,                    -- when the Owner last wrote: free-form WhatsApp messages only within 24 h of it (#204, migration 0011)
  plan               text not null default 'free',   -- future billing
  monthly_post_quota int  not null default 30,       -- future billing, not enforced
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  constraint uq_businesses_owner_phone unique (owner_phone),
  constraint ck_businesses_onboarding_state check (onboarding_state in
    ('new','awaiting_name','awaiting_web_form','generating_brand','awaiting_brand_confirmation','active')),
  constraint ck_businesses_channel check (channel in ('whatsapp','simulator')),
  constraint ck_businesses_monthly_post_quota_non_negative check (monthly_post_quota >= 0)
);

create table magic_links (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null constraint magic_links_business_id_fkey references businesses(id) on delete cascade,
  token_hash   text not null,                         -- sha256(token); the raw token only lives in the URL
  purpose      text not null default 'onboarding',
  expires_at   timestamptz not null,                  -- dashboard links (editable): 7 days
  completed_at timestamptz,
  created_at   timestamptz not null default now(),
  constraint uq_magic_links_token_hash unique (token_hash),
  constraint ck_magic_links_purpose check (purpose in ('onboarding','dashboard'))
);
create index ix_magic_links_business_id on magic_links (business_id);

-- The Catalog: everything the Business sells
create table products (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null constraint products_business_id_fkey references businesses(id) on delete cascade,
  name         text not null,
  description  text not null default '',           -- variants ("viene en 3 medidas") go here as free text
  price        text,                                 -- as the Owner wrote it: "$U 4.500", "desde 12.000"
  category     text,
  position     int  not null default 0,              -- Owner's order in the dashboard
  archived_at  timestamptz,                          -- archived = hidden from agents and the dashboard; never hard-deleted
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now()
);
create index ix_products_business_id_active on products (business_id) where archived_at is null;

create table brand_assets (
  id                     uuid primary key default gen_random_uuid(),
  business_id            uuid not null constraint brand_assets_business_id_fkey references businesses(id) on delete cascade,
  kind                   text not null,
  source                 text not null,
  status                 text not null default 'uploading',
  storage_path           text not null,             -- in bucket 'assets'
  mime_type              text not null,
  size_bytes             bigint,
  width                  int,
  height                 int,
  duration_ms            int,                       -- videos only
  derived_from_asset_id  uuid constraint brand_assets_derived_from_asset_id_fkey
                           references brand_assets(id) on delete cascade,  -- a frame saved from a video
  frame_offset_ms        int,                       -- where in that video the frame was taken
  owner_hint             text,                      -- optional label from the Owner; an imported photo's caption
  external_id            text,                      -- 'instagram': the Instagram media id, so a re-import skips it
  analysis               jsonb,                     -- AssetAnalysis (photo, logo) or VideoAnalysis (video); null until analyzed
  palette                jsonb,                     -- ["#2f3e2c", ...] (logos, Pillow)
  archived_at            timestamptz,
  created_at             timestamptz not null default now(),
  constraint ck_brand_assets_kind check (kind in ('logo','photo','video')),
  constraint ck_brand_assets_source check (source in ('web','whatsapp','instagram')),  -- 'instagram': feed import (ADR 0028)
  constraint ck_brand_assets_status check (status in ('uploading','ready','failed')),
  constraint ck_brand_assets_duration_only_video check (duration_ms is null or kind = 'video'),
  constraint ck_brand_assets_frame_has_source check (
    (derived_from_asset_id is null) = (frame_offset_ms is null))
);
create index ix_brand_assets_business_id_kind on brand_assets (business_id, kind);
create index ix_brand_assets_derived_from_asset_id on brand_assets (derived_from_asset_id);
create unique index uq_brand_assets_business_id_source_external_id
  on brand_assets (business_id, source, external_id) where external_id is not null;

-- Which Products a Brand asset shows (a living-room photo can show the sofa, the table and the rug)
create table asset_products (
  asset_id    uuid not null constraint asset_products_asset_id_fkey references brand_assets(id) on delete cascade,
  product_id  uuid not null constraint asset_products_product_id_fkey references products(id) on delete cascade,
  source      text not null,                        -- 'analyst' suggested it, or the 'owner' set it
  created_at  timestamptz not null default now(),
  constraint pk_asset_products primary key (asset_id, product_id),
  constraint ck_asset_products_source check (source in ('analyst','owner'))
);
create index ix_asset_products_product_id on asset_products (product_id);

-- Packs and promos. Only the Owner defines conditions; the Agency never invents prices
create table offers (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null constraint offers_business_id_fkey references businesses(id) on delete cascade,
  kind         text not null,
  title        text not null,
  conditions   text not null,                       -- "10% off pagando en efectivo, hasta el domingo"
  price        text,                                -- as the Owner wrote it
  starts_on    date,
  ends_on      date,
  status       text not null default 'draft',
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now(),
  constraint ck_offers_kind check (kind in ('pack','promo')),
  constraint ck_offers_status check (status in ('draft','active','archived')),
  constraint ck_offers_dates_ordered check (starts_on is null or ends_on is null or starts_on <= ends_on)
);
create index ix_offers_business_id_status on offers (business_id, status);

create table offer_products (
  offer_id    uuid not null constraint offer_products_offer_id_fkey references offers(id) on delete cascade,
  product_id  uuid not null constraint offer_products_product_id_fkey references products(id) on delete cascade,
  constraint pk_offer_products primary key (offer_id, product_id)
);
create index ix_offer_products_product_id on offer_products (product_id);

create table brand_brains (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null constraint brand_brains_business_id_fkey references businesses(id) on delete cascade,
  version      int  not null,
  data         jsonb not null,                        -- BrandBrain
  reason       text not null,
  summary_sent_at timestamptz,                        -- when its WhatsApp summary went out; empty while it waits for the Owner's next message (#204, migration 0011)
  created_at   timestamptz not null default now(),
  constraint uq_brand_brains_business_id_version unique (business_id, version),
  constraint ck_brand_brains_reason check (reason in ('onboarding','correction','chat_update')),
  constraint ck_brand_brains_version_positive check (version > 0)
);

create table social_accounts (
  id                   uuid primary key default gen_random_uuid(),
  business_id          uuid not null constraint social_accounts_business_id_fkey references businesses(id) on delete cascade,
  platform             text not null,
  provider             text not null,                 -- 'meta' (our app, reads, ADR 0028) | 'zernio' | 'mock'
  provider_profile_id  text,                          -- the provider's id for this Business
  provider_account_id  text,                          -- the provider's id for the connected IG account
  handle               text,
  status               text not null default 'pending',
  access_token         text,                          -- 'meta': the long-lived Instagram Login token, import_instagram nulls it when it starts, before any call to Instagram (0005)
  token_expires_at     timestamptz,                   -- 60 days after the connect; not refreshed yet
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now(),
  constraint uq_social_accounts_business_id_platform_provider unique (business_id, platform, provider),
  constraint ck_social_accounts_platform check (platform in ('instagram','facebook')),
  constraint ck_social_accounts_status check (status in ('pending','connected','error'))
);
alter table social_accounts enable row level security;   -- holds tokens (ADR 0028)

create table content_plans (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null constraint content_plans_business_id_fkey references businesses(id) on delete cascade,
  week_start   date not null,
  status       text not null default 'generating',
  data         jsonb,                                 -- WeeklyPlan (items + whatsapp_text)
  notes        text,
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now(),
  constraint ck_content_plans_status check (status in
    ('generating','pending_approval','revising','approved','failed'))
);
create index ix_content_plans_business_id_week_start on content_plans (business_id, week_start);

-- Weekly Niche Report (Should, ADR 0025): what works in a niche, from grounded web search. One per
-- niche, shared by every Business in it; niches live in code (app/agents/data/niches.py), so
-- niche_id is a plain key, not a foreign key
create table niche_reports (
  id           uuid primary key default gen_random_uuid(),
  niche_id     text not null,                  -- e.g. 'curated-wood-furniture-uy'
  week_start   date not null,                  -- Monday, in the niche's timezone
  report       jsonb not null,                 -- NicheReport (agents.md § Niche Analyst)
  created_at   timestamptz not null default now(),
  constraint uq_niche_reports_niche_id_week_start unique (niche_id, week_start)
);

create table posts (
  id                uuid primary key default gen_random_uuid(),
  business_id       uuid not null constraint posts_business_id_fkey references businesses(id) on delete cascade,
  plan_id           uuid constraint posts_plan_id_fkey references content_plans(id) on delete set null,
  plan_item_index   int,
  origin            text not null,
  format            text not null default 'image',
  platform          text not null default 'instagram',
  brief             text not null,                    -- plan item idea or Owner request
  status            text not null default 'generating',
  title             text,
  copy              jsonb,                            -- PostCopy, or CarouselCopy for carousels (ADR 0022)
  image_brief       jsonb,                            -- ImageBrief (Art Director): reference photos + image prompt; CarouselBrief for carousels
  candidate_asset_ids uuid[] not null default '{}',  -- photos the Owner sent with the request; preferred references for the Art Director
  reference_asset_ids uuid[] not null default '{}',  -- photos sent to the image service (ImageBrief.reference_asset_ids)
  video_asset_id    uuid constraint posts_video_asset_id_fkey references brand_assets(id) on delete set null,  -- Reels
  cover_offset_ms   int,                              -- Reel cover frame
  offer_id          uuid constraint posts_offer_id_fkey references offers(id) on delete set null,
  variation_n       int,                              -- picked variation of the current revision; null until the Owner picks
  image_path        text,                             -- in bucket 'renders': the picked variation (image Posts)
  image_url         text,                             -- public URL of the picked variation (image Posts)
  revision          int  not null default 0,
  caption           text,                             -- caption + hashtags, as the Owner received it (migration 0012, like the next six)
  style             text not null default 'photos',   -- photos as they are, or designed Slides (ADR 0029)
  slide_count       int,                              -- as the Owner asked; null: one per photo
  with_logo         boolean not null default false,
  publish_attempts  int not null default 0,           -- a retry's idempotency key comes from it
  before_revision   text,                             -- set while revising: the status it gets back
  approval_source   text,                             -- button | text | yes | numbered | reaction (ADR 0007)
  scheduled_for     timestamptz,
  approved_at       timestamptz,
  published_at      timestamptz,
  external_post_id  text,                             -- provider post id
  permalink         text,
  error             text,
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now(),
  constraint ck_posts_origin check (origin in ('plan','adhoc','photo')),
  constraint ck_posts_format check (format in ('image','reel','carousel')),
  -- video_asset_id is "on delete set null", but assets are only ever archived, so a Reel keeps its video
  constraint ck_posts_reel_has_video check (format <> 'reel' or video_asset_id is not null),
  constraint ck_posts_platform check (platform in ('instagram','facebook')),
  constraint ck_posts_status check (status in ('generating','pending_approval','revising','approved',
    'publishing','publish_pending','publish_unconfirmed','scheduled','published','failed','discarded',
    'replaced')),
  constraint ck_posts_style check (style in ('photos','design')),
  constraint ck_posts_publish_attempts_not_negative check (publish_attempts >= 0),
  constraint ck_posts_before_revision check (before_revision in ('pending_approval','approved')),
  constraint ck_posts_approval_source check (approval_source in ('button','text','yes','numbered','reaction')),
  constraint ck_posts_approval_source_has_date check (approval_source is null or approved_at is not null),
  constraint ck_posts_revision_non_negative check (revision >= 0),
  -- approval is enforced in code too, but no writer may give a post a status past it without its date
  constraint ck_posts_approved_before_publish check (
    status not in ('approved','publishing','publish_pending','publish_unconfirmed','scheduled',
      'published','failed') or approved_at is not null)
);
create index ix_posts_business_id_status on posts (business_id, status);
create index ix_posts_business_id_created_at on posts (business_id, created_at desc);
create index ix_posts_plan_id on posts (plan_id);
create index ix_posts_video_asset_id on posts (video_asset_id);
create index ix_posts_offer_id on posts (offer_id);

create table post_revisions (
  id           uuid primary key default gen_random_uuid(),
  post_id      uuid not null constraint post_revisions_post_id_fkey references posts(id) on delete cascade,
  revision     int  not null,
  feedback     text,
  target       text,
  copy         jsonb,
  image_brief  jsonb,
  image_url    text,                                  -- the variation picked at this revision
  video_asset_id  uuid,                               -- Reels: the video and cover at this revision (history only, no FK)
  cover_offset_ms int,
  created_at   timestamptz not null default now(),
  constraint uq_post_revisions_post_id_revision unique (post_id, revision),
  constraint ck_post_revisions_target check (target in ('copy','image','both','cover','video','slides'))
);

-- Images generated for an image Post (ADR 0018); the Owner picks one per revision
create table post_variations (
  id           uuid primary key default gen_random_uuid(),
  post_id      uuid not null constraint post_variations_post_id_fkey references posts(id) on delete cascade,
  revision     int  not null,                         -- posts.revision when generated
  n            int  not null,                         -- 1-based number shown to the Owner
  image_path   text not null,                         -- in bucket 'renders', resized to 1080x1350
  image_url    text not null,
  provider     text not null,                         -- gemini | openai | mock
  model        text,
  created_at   timestamptz not null default now(),
  constraint uq_post_variations_post_id_revision_n unique (post_id, revision, n),
  constraint ck_post_variations_n_positive check (n >= 1)
);

-- The images of a Post, in order (ADR 0022, ADR 0038); role, text, prompt and scene only for a design
create table post_slides (
  id           uuid primary key default gen_random_uuid(),
  post_id      uuid not null constraint post_slides_post_id_fkey references posts(id) on delete cascade,
  revision     int  not null,
  idx          int  not null,                         -- 1-based slide position
  role         text,
  text         jsonb,                                 -- SlideCopy
  prompt       text,
  image_path   text not null,                         -- in bucket 'renders', 1080x1350
  image_url    text,                                  -- unused: the link is /media/{token}.jpg
  provider     text,
  token        text,                                  -- unique; what /media/{token}.jpg looks up
  scene_path   text,                                  -- in bucket 'renders': the text-free scene
  model        text,
  text_check   jsonb,                                 -- unused since ADR 0029 (text set by templates)
  created_at   timestamptz not null default now(),
  constraint uq_post_slides_post_id_revision_idx unique (post_id, revision, idx),
  constraint ck_post_slides_idx_range check (idx between 1 and 10),
  constraint ck_post_slides_role check (role in ('cover','content','cta'))
);

create table messages (
  id              uuid primary key default gen_random_uuid(),
  business_id     uuid not null constraint messages_business_id_fkey references businesses(id) on delete cascade,
  direction       text not null,
  channel         text not null,
  external_id     text,                               -- wa_message_id (dedupe key for inbound)
  type            text not null,                      -- text | image | interactive | button_reply | audio | ...
  text            text,                               -- normalized text used in the LLM history
  payload         jsonb not null default '{}',        -- raw content (buttons, media ids, image url); audio: media_id, mime_type, byte_size, transcript_source
  status          text,                               -- outbound: sent | delivered | read | failed
  created_at      timestamptz not null default now(),
  constraint uq_messages_external_id unique (external_id),
  constraint ck_messages_direction check (direction in ('in','out')),
  constraint ck_messages_channel check (channel in ('whatsapp','simulator'))
);
create index ix_messages_business_id_created_at on messages (business_id, created_at desc);

-- The orchestrator's history, one Interactions API step per row, resent unchanged (ADR 0030, migration 0003)
create table conversation_steps (
  id           bigint generated always as identity primary key,
  business_id  uuid not null constraint conversation_steps_business_id_fkey references businesses(id) on delete cascade,
  step         jsonb not null,
  created_at   timestamptz not null default now()
);
create index ix_conversation_steps_business_id_id on conversation_steps (business_id, id);

-- Facts and standing preferences the Owner asked the orchestrator to keep (ADR 0030, migration 0003)
create table owner_notes (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null constraint owner_notes_business_id_fkey references businesses(id) on delete cascade,
  text         text not null,
  created_at   timestamptz not null default now(),
  archived_at  timestamptz,
  constraint ck_owner_notes_text_not_blank check (length(trim(text)) > 0)
);
create index ix_owner_notes_business_id on owner_notes (business_id) where archived_at is null;

-- Webhook dedupe (#105, migration 0006): one row per WhatsApp message id the webhook accepted, pruned
-- after 48 h. messages.external_id can't serve: the webhook has no business_id when it dedupes (the
-- onboarding gate creates the Business later) and nothing writes messages until T02.
create table inbound_deliveries (
  external_id  text not null,
  received_at  timestamptz not null default now(),
  constraint inbound_deliveries_pkey primary key (external_id)
);
create index ix_inbound_deliveries_received_at on inbound_deliveries (received_at);
alter table inbound_deliveries enable row level security;

-- The closed pilot (#186, migration 0009): the WhatsApp numbers that may onboard, chat and publish,
-- on top of PILOT_SENDERS. Edited by hand in the Supabase SQL editor (setup.md § Pilot numbers) and
-- read by the backend at most once a minute. Digits only, so a delete by the digits can't miss a
-- row written another way. No Business link: a number gets in before it has a Business.
create table pilot_senders (
  phone       text not null,
  created_at  timestamptz not null default now(),
  constraint pilot_senders_pkey primary key (phone),
  constraint ck_pilot_senders_phone_digits check (phone ~ '^[0-9]{8,15}$')
);
alter table pilot_senders enable row level security;

create table jobs (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid constraint jobs_business_id_fkey references businesses(id) on delete cascade,
  kind         text not null,
  payload      jsonb not null default '{}',
  status       text not null default 'queued',
  result       jsonb,                                 -- a Reintentar tap, or the startup check of stuck brands, adds {"retried_by": <new job id>}
  error        text,
  attempts     int not null default 0,                -- times the runner claimed it: an interrupted job runs again once
  retry_offered_at timestamptz,                       -- the Owner got job_failed with its Reintentar
  started_at   timestamptz,
  finished_at  timestamptz,
  created_at   timestamptz not null default now(),
  constraint ck_jobs_kind check (kind in ('analyze_asset','generate_brand','generate_plan',
    'generate_post','revise_post','redo_slides','publish_post','import_instagram',
    'generate_niche_report')),  -- generate_niche_report: business_id null, payload {"niche_id": ...}
  constraint ck_jobs_status check (status in ('queued','running','succeeded','failed')),
  constraint ck_jobs_attempts_not_negative check (attempts >= 0)
);
create index ix_jobs_business_id on jobs (business_id);
create index ix_jobs_status_created_at on jobs (status, created_at);

create table agent_runs (
  id                uuid primary key default gen_random_uuid(),
  business_id       uuid constraint agent_runs_business_id_fkey references businesses(id) on delete cascade,
  job_id            uuid constraint agent_runs_job_id_fkey references jobs(id) on delete set null,
  agent             text not null,                    -- orchestrator | asset_analyst | brand_strategist | ... | image_gen (provider usage, for cost per variation) | transcribe (Gemini voice notes)
  model             text not null,
  effort            text,
  input             jsonb,
  output            jsonb,
  stop_reason       text,
  input_tokens      int,                              -- includes cache_read_tokens
  output_tokens     int,                              -- excludes thought_tokens
  cache_read_tokens int,
  latency_ms        int,
  error             text,
  created_at        timestamptz not null default now(),
  -- migration 0010 (#205)
  post_id           text,                             -- no foreign key: Reels live in memory, and a failed Post leaves no row
  service_tier      text,                             -- standard | flex | priority, as the provider reported it
  thought_tokens    int,
  image_size        text,                             -- 1K | 2K | 4K (image_gen)
  image_count       int,
  video_seconds     int,                              -- Veo bills per second
  cost_usd          numeric(12, 6)                    -- estimate at the day's price (app/llm/prices.py); null on error or with no known price
);
create index ix_agent_runs_business_id_created_at on agent_runs (business_id, created_at desc);
create index ix_agent_runs_job_id on agent_runs (job_id);
create index ix_agent_runs_created_at on agent_runs (created_at);
-- Views (migration 0010, security_invoker): agent_run_costs_daily, agent_run_costs_monthly,
-- agent_run_costs_by_agent, agent_run_cache_hits; see "Reading the cost views" below
```

`updated_at` is set by the application on update (no triggers).

## Notes

- **Phone number = identity** in the MVP. Multi-user businesses later need `users` + `business_members`; nothing else in the schema assumes one owner except `businesses.owner_phone`.
- **Simulator businesses** use fake phone numbers prefixed `sim-` and `channel = 'simulator'`, so the outbound channel is chosen per business.
- **Row Level Security**: on for every table in `public`, with no policies, and Supabase's `anon` and `authenticated` roles hold no grants on its tables, sequences or functions, including the ones later migrations create (migration `0007`). Supabase serves `public` through its Data API to anyone with the project's publishable key, so leaving RLS off exposed every row even though no client uses that API (2026-10-19 audit, finding SEC-1). The backend is still the only database client: it connects as `postgres`, the table owner, which RLS does not restrict. Enable RLS in the migration that creates a table, as `social_accounts` (0002) does; `tests/test_data_api_closed.py` fails otherwise. The closing covers objects `postgres` creates: Supabase's own `supabase_admin` default privileges still grant those roles anything it creates in `public`, so keep extensions in the `extensions` schema. Browser uploads don't touch `public`: the browser only writes to Storage, through a signed upload URL the backend issues for one path ([ADR 0012](../decisions/0012-catalog-content-dashboard-reels.md)).
- **Products and Offers**: the Catalog lives in `products`, not in `onboarding_data` or the Brand Brain. The Brand Brain keeps only a featured summary that references product ids; agents read the full Catalog and the `active` Offers (not past `ends_on`) from these tables. `current_offers` no longer exists.
- **Archiving, not deleting**: Owners archive Products, Brand assets and Offers (`archived_at`, or `status = 'archived'` for Offers). Archived rows are hidden from agents and the dashboard. Published and scheduled Posts keep their generated image or video; draft Posts (`pending_approval`, `revising`) that use archived material are flagged for review.
- **Agent runs** (T10, [#205](https://github.com/guidodinello/build101/issues/205)): every text call (Orchestrator, post drafter, Art Director, Design Critic, Asset Analyst, Brand Strategist, Conversation summarizer, Niche Analyst), every image call (`agent = 'image_gen'`) and every Veo clip (`agent = 'video_gen'`) writes one row, failed calls included (with `error` and no cost). `app/llm/ledger.py` wraps the ports where they are built, keeps the rows in memory and writes them in batches every 5 s, so an Owner's turn pays no database time; a failed write is logged and the batch dropped. The Business, job and Post come from where the work started (the Owner's message, the job, the Post), and an Orchestrator turn's Business is looked up from the sender's phone when the batch is written. Niche Report rows have no Business. `input` and `output` stay empty unless `AGENT_RUNS_CONTENT=true` (debug only: it copies the Owner's words and the model's answers). `cost_usd` is an estimate from the dated price table in `app/llm/prices.py`; a model or image size without a price there leaves it null, never 0.
- **Reading the cost views**: `agent_run_costs_daily` and `agent_run_costs_monthly` give each Business's runs, failed runs, unpriced runs and `cost_usd` per day or month in the Business's `timezone` (Niche Report runs are not in them). `agent_run_costs_by_agent` gives runs, failures, cost and average latency per agent and model per UTC day. `agent_run_cache_hits` gives the share of input tokens Gemini served from its implicit cache per agent and model per UTC day. What a Business cost yesterday: `select cost_usd from agent_run_costs_daily where business_id = '...' and day = current_date - 1`. The Orchestrator's cache hit rate: `select day, cache_hit_rate from agent_run_cache_hits where agent = 'orchestrator' order by day desc`. Run them in the Supabase SQL editor; an `unpriced_runs` above 0 means a model is missing from the price table.
- **Variations**: `generate_post` writes one `post_variations` row per generated image; picking one copies its path and URL to `posts.image_path` / `image_url` and sets `variation_n`. Approval ([ADR 0007](../decisions/0007-approve-every-post.md)) applies to the picked variation; for an image Post the publisher only ever reads `posts.image_url`. Image-service cost is logged in `agent_runs` with `agent = 'image_gen'`.
- **Posts as built** ([#181](https://github.com/guidodinello/build101/issues/181), [ADR 0038](../decisions/0038-durable-posts-private-renders.md)): `posts/db_store.py` writes one `posts` row per version sent (a revision is a new Post at `revision = 0` that turns the old one `replaced`) and one `post_slides` row per image, the single image of an image Post included. `candidate_asset_ids` holds the photos it was made from, or none if one of them was not a Brand asset yet when the Post was sent (the Asset Analyst reads it first): the process keeps those photos, so after a restart that Post can only get a new caption. `image_brief` holds the rendered `CarouselBrief`. Unused so far: `copy`, `title`, `image_path` / `image_url`, `reference_asset_ids`, `post_revisions` and `post_variations`. The next note describes the first design.
- **Carousel slides** ([ADR 0022](../decisions/0022-carousels-in-mvp.md)): a carousel (`posts.format = 'carousel'`) has no Variations and leaves `posts.image_path` / `image_url` / `variation_n` null. `generate_post` writes one `post_slides` row per slide at `posts.revision`; `redo_slides` bumps the revision, writes the redone slides and copies the unchanged rows, so each revision is a complete carousel. The publisher reads the current revision's rows in `idx` order. Images are stored at `renders/{business_id}/{post_id}-r{revision}-s{idx}.jpg`. `text_check` stays null: since [ADR 0029](../decisions/0029-designed-slides-ai-scene-code-layout.md) the templates set the text, so there is nothing to check.
- **Video frames**: the Asset Analyst saves the best frames of a video as `photo` assets with `derived_from_asset_id` and `frame_offset_ms` set, so the Art Director can use them like any photo.
- **Build priority** ([ADR 0016](../decisions/0016-demo-scope-one-post.md)): the first migration creates the whole schema, including the Catalog, Offer, video and Reel columns from [ADR 0012](../decisions/0012-catalog-content-dashboard-reels.md), because a column costs nothing and a later migration mid-hackathon does. The Must scope only writes businesses, magic links, photos and logos (wizard and chat), Brand Brains, ad-hoc posts and the conversation tables; `products` holds the 1–5 wizard Products. The rest stays empty until its Could feature is built.
- **The orchestrator's memory** ([ADR 0030](../decisions/0030-orchestrator-memory-and-context.md)): `conversation_steps` holds the model's own history (thought signatures included), which `messages` can't: `messages` is the normalized log of what crossed the channel. Old steps are deleted once folded into `businesses.conversation_summary`. Chat photos become `brand_assets` rows with `source = 'whatsapp'` and the Asset Analyst's `analysis`.
- **Instagram import** ([ADR 0028](../decisions/0028-read-instagram-with-our-meta-app.md)): `import_instagram` writes `businesses.onboarding_data["instagram"]` = `{username, name, biography, website, followers_count, media_count, imported_at, posts: [{type, caption, likes, comments, timestamp, permalink}]}` (newest first, captions cut at 1,000 characters), and one `photo` Brand asset per imported image with `source = 'instagram'`, `external_id` = the media id and `owner_hint` = the post's caption (cut at 200). The wizard's photo counts and grid only see `source = 'web'`.
- **Seed**: `backend/app/db/seed.py` creates the demo business with a pre-generated Brand Brain and plan (see the demo fallbacks in [../product/mvp.md](../product/mvp.md#demo-fallbacks)).

## Migrations

| Revision | What it changes |
|---|---|
| `0001` | The whole schema above as first designed |
| `0002` | Instagram import ([ADR 0028](../decisions/0028-read-instagram-with-our-meta-app.md)): `social_accounts.access_token`, `token_expires_at`, unique on `(business_id, platform, provider)`, RLS on; `brand_assets.external_id` and its partial unique index; job kind `import_instagram` |
| `0003` | The orchestrator's memory ([ADR 0030](../decisions/0030-orchestrator-memory-and-context.md)): `conversation_steps`, `owner_notes`, `businesses.conversation_summary` |
| `0004` | Weekly Niche Reports ([ADR 0025](../decisions/0025-weekly-niche-report.md)): `niche_reports`, one per niche and week (the first design had one per Business and was never migrated); job kind `generate_niche_report` |
| `0005` | Instagram tokens are not kept (security audit M-5, [ADR 0028](../decisions/0028-read-instagram-with-our-meta-app.md)): sets `social_accounts.access_token` to null for every row; `import_instagram` now claims it (reads and nulls it in one transaction) when it starts. The downgrade is a no-op, since the tokens can't be restored |
| `0006` | Durable webhook dedupe (security audit L-3): `inbound_deliveries(external_id pk, received_at)`, RLS on, rows pruned after 48 h by the webhook itself |
| `0007` | The Data API is closed (2026-10-19 audit, finding SEC-1): RLS on every table in `public`, `alembic_version` included; every grant of `anon` and `authenticated` on tables, sequences and functions in `public` revoked, along with the default privileges `postgres` gives them there (skipped where those roles don't exist, as in CI); `PUBLIC`'s `EXECUTE` on functions in `public` revoked, and on functions `postgres` creates later. Sets a 5 s `lock_timeout`. The downgrade turns RLS off again but leaves every grant revoked |
| `0008` | Recovering interrupted jobs ([#178](https://github.com/guidodinello/build101/issues/178), [overview.md § Background jobs](overview.md#background-jobs)): `jobs.attempts` (set to 1 on every job already started) and `jobs.retry_offered_at` (left empty on every existing job: whether its failure message reached the Owner went unrecorded, so the startup check gives a Business still stuck one more brand run rather than leave it stuck), with `ck_jobs_attempts_not_negative`. Sets a 5 s `lock_timeout` |
| `0009` | The closed pilot (#186, audit SEC-4): `pilot_senders(phone pk, created_at)`, digits only (8 to 15), RLS on. The downgrade drops it |
| `0010` | The agent run ledger ([#205](https://github.com/guidodinello/build101/issues/205), T10): `agent_runs.post_id`, `service_tier`, `thought_tokens`, `image_size`, `image_count`, `video_seconds` and `cost_usd`, an index on `created_at`, and the four cost views (`security_invoker`, so RLS still closes them to the Data API). Sets a 5 s `lock_timeout`. The downgrade drops the views, the index and the columns |
| `0011` | The brand summary and WhatsApp's 24 h window ([#204](https://github.com/guidodinello/build101/issues/204), audit BUG-6): `businesses.last_inbound_at` (empty on every existing Business, which counts as outside the window until the Owner writes) and `brand_brains.summary_sent_at` (set to `created_at` on every existing version: those summaries went out when saved). Sets a 5 s `lock_timeout`. The downgrade drops both |
| `0012` | Durable Posts ([#181](https://github.com/guidodinello/build101/issues/181), [ADR 0038](../decisions/0038-durable-posts-private-renders.md)): the columns, statuses and Approval checks above on `posts`, `token` and `scene_path` on `post_slides` (whose design-only columns become nullable), and `businesses.approval_context`. Sets a 5 s `lock_timeout`. The downgrade drops them; Posts with a status the old check doesn't know become `discarded` (`replaced`) or `published` (`publish_pending`, `publish_unconfirmed`), never one that can be published again |
