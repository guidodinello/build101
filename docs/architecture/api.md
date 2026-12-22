# Backend API

FastAPI. JSON in and out, `snake_case` fields. Errors use `{"error": {"code": "...", "message": "..."}}` with a proper HTTP status. OpenAPI is served at `/docs` (and `/redoc`, `/openapi.json`) unless `ENV=prod`, where all three are off; the frontend's `lib/api.ts` has a Zod schema per response, written by hand from this document, and parses every response with it; its types are inferred from the schemas ([ADR 0034](../decisions/0034-zod-api-response-schemas.md), no codegen).

## Authentication

| Caller | Mechanism |
|---|---|
| WhatsApp webhook (Kapso) | `X-Webhook-Signature`: hex HMAC-SHA256 of the **raw body** with `KAPSO_WEBHOOK_SECRET` (confirmed 2026-10-17, [Kapso's docs](https://docs.kapso.ai/docs/platform/webhooks/security.md)). `401` on a mismatch, a missing header or no configured secret. Plan B (Meta direct): `X-Hub-Signature-256` HMAC with `META_APP_SECRET` |
| Zernio webhook | `X-Zernio-Signature` HMAC with `ZERNIO_WEBHOOK_SECRET` |
| Web app (owner) | Magic-link token in the path: `/api/o/{token}/...`. Server hashes it, looks up `magic_links`, checks expiry → `business_id` |
| Dev tools | Header `X-Dev-Token: $DEV_TOKEN`, only if `ENABLE_DEV_ENDPOINTS=true` and `ENV` is not `prod` (404 otherwise) |

CORS: allow every origin in `FRONTEND_ORIGINS` (comma-separated). Production lists only the Vercel URL, since `ENV=prod` refuses to start on a localhost origin; `http://localhost:3000` is for local runs.

## Endpoints

### Health

| Method | Path | Response |
|---|---|---|
| GET | `/health` | `200 {"status": "ok"}` whenever the process is up; it checks nothing else |
| GET | `/ready` | `200` only when every check passes, else `503`; same body either way: `{"status": "ok" \| "fail", "checks": {"database": "ok" \| "fail", "job_runner": "ok" \| "fail", "publisher": "ok" \| "fail"}, "commit": "<git sha>" \| null}`. `database`: a `select 1` answers within 5 s; its answer, pass or fail, is reused for 5 s and shared with the calls that arrive while it runs, so callers can't tie up the app's database connections. `job_runner`: the job runner is on and its poller last polled for jobs less than 30 s ago. `publisher`: `PUBLISHER` is not `mock`. `commit` is Railway's `RAILWAY_GIT_COMMIT_SHA` (`null` locally and after a `railway up`). It shows check names and the commit only: no setting, hostname or error text. Railway's deploy healthcheck ([backend/README.md](../../backend/README.md#service-settings)) |

### WhatsApp webhook

| Method | Path | Notes |
|---|---|---|
| GET | `/webhooks/whatsapp` | Plan B (Meta direct) only. Verification: if `hub.mode == "subscribe"` and `hub.verify_token == META_VERIFY_TOKEN`, return `hub.challenge` as plain text, else 403. Whether Kapso needs a verification handshake is part of the first-hour test |
| POST | `/webhooks/whatsapp` | Bodies over 256 KiB get `413` (checked from `Content-Length`, and while reading when it is missing), before the signature check. Then verify signature → drop a message whose `timestamp` is more than 1 hour old (`200 {"status": "stale"}`: the HMAC covers the body only, so a captured body stays valid forever) → dedupe → enqueue handling as a background task, behind a per-sender limit (a token bucket, burst 30, 10 a minute; an album announcement costs no turn and doesn't end a throttled stretch, but has a small bucket of its own, burst 5 and 2 a minute, over which it is dropped silently). A turn over the limit never reaches the chat handler or the LLM: the Owner gets one short "Me llegaron muchos mensajes juntos" reply per throttled stretch. A photo costs no turn either and doesn't end a throttled stretch: photos have a bucket of their own, burst 60 and 20 a minute, so a large album arrives whole. A photo over it is dropped and logged at WARNING with its message and media ids, and 5 s after the last dropped photo the Owner is told exactly how many did not arrive ("No me llegaron N fotos…") → return `200` immediately; a failure inside the background handler is logged with the message id and kind, and is not retried by Kapso (durable retry belongs to the job runner, T16). Only `X-Webhook-Event: whatsapp.message.received` is handled; `whatsapp.message.failed` (a message we sent that WhatsApp couldn't deliver) is logged at WARNING with its WhatsApp error codes and gets `200 {"status": "logged"}` ([#204](https://github.com/guidodinello/build101/issues/204)); other events (and payloads that don't parse) get `200` and are ignored, so Kapso doesn't retry. Dedupe key: `message.id` (the `wamid`), or `X-Idempotency-Key` when the id is missing. With the database the key is a row in `inbound_deliveries` (kept 48 h, pruned by a background task so the request does no DELETE), so it survives a restart; without it, a 10k-entry in-memory LRU. A message with no `timestamp` is processed, dedupe still applies. Payload shapes in [integrations.md](integrations.md#whatsapp) |

### Zernio webhook

| Method | Path | Notes |
|---|---|---|
| POST | `/webhooks/zernio` | Verify signature. On `post.published` → post `published` + permalink + notify owner (if it was scheduled). On `post.failed` → `failed` + `publish_failed`. On `account.connected` → `social_accounts.status = connected` |

### Onboarding (web wizard)

All under `/api/o/{token}`. The token is the onboarding magic link. The Instagram connect and its callback read the Owner's account for the Brand Brain ([ADR 0028](../decisions/0028-read-instagram-with-our-meta-app.md)).

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/o/{token}` | — | `OnboardingState` (below) |
| PUT | `/api/o/{token}/business` | `{name, category, one_liner, location?, description?, website?, instagram_handle?}` | `OnboardingState`. `description`, `website` and `instagram_handle` left out keep their value, so a save doesn't erase what the Instagram import filled in; the wizard no longer asks for the handle (the connect fills it) |
| PUT | `/api/o/{token}/products` | `{products: [{id?, name, description, price?, category?, asset_ids?}]}` (1–5) | `OnboardingState`: upserts `products` rows in the given order; rows left out are archived. `asset_ids` (≤ 5, ready photos of this Business) replaces the Owner's links of that Product in `asset_products` (`source = 'owner'`; the Asset Analyst's links stay); left out, the links don't change. More than 5 Products → `422 too_many_products`; more than 5 photos → `422 too_many_product_photos`; an id that isn't a ready photo of the Business → `422 unknown_asset` |
| PUT | `/api/o/{token}/brand` | `{three_words: [str] (1–3), colors: [hex...], no_brand_yet?: bool}` | `OnboardingState`. `no_brand_yet = true` ("Todavía no tengo logo ni colores") allows an empty `colors` list; the Brand Strategist uses the neutral default palette, and the colors are chosen later in the chat (F2.9, Could) |
| POST | `/api/o/{token}/uploads` | `UploadRequest` (below) | `UploadTicket`: see [Uploads](#uploads). The wizard accepts `logo` and `photo` only. Caps per Business: 15 photos and 3 logos in use (`422 too_many_photos` / `422 too_many_logos`), and 30 photos and 10 logos uploaded over its lifetime, deleted ones included, so deleting never frees an unlimited number of uploads (same codes, with their own `message`) |
| POST | `/api/o/{token}/assets/{asset_id}/complete` | — | `Asset` (logo includes `palette`) |
| DELETE | `/api/o/{token}/assets/{asset_id}` | — | `204`: archives the asset (the ✕ on a wizard thumbnail) and deletes its files from Storage (the original, the JPEG made from a HEIC, and the agents' copy); a Storage failure is logged and doesn't change the `204` |
| PUT | `/api/o/{token}/preferences` | `Questionnaire` (below) | `OnboardingState` |
| POST | `/api/o/{token}/instagram/connect` | `{}` | `{"auth_url": "..."}`: the backend's own start hop, `{PUBLIC_BACKEND_URL}/api/o/{token}/instagram/start?ticket=...`, which the wizard navigates to (`window.location.assign`). The ticket is signed, bound to the link and valid 2 minutes. `409 onboarding_completed` after `/complete`; `403 instagram_not_allowed` for a Business not allowed to connect (see below), with no `auth_url` |
| GET | `/api/o/{token}/instagram/start` | `ticket` | `303` to Instagram's authorize URL for our Meta app (scope `instagram_business_basic`, `redirect_uri = {PUBLIC_BACKEND_URL}/oauth/instagram/callback`), with a random `state` (a nonce: no magic-link token in it) and a `Set-Cookie: ig_oauth=...` (HttpOnly, SameSite=Lax, `Secure` on https, `Path=/oauth/instagram`, 15 minutes) that binds the callback to this browser. With `INSTAGRAM=mock` the redirect points straight at the callback with a fake code. A forged, foreign or expired ticket answers `400` with a short HTML page in Spanish ("Se venció la conexión con Instagram") and a "Volver a WhatsApp" button, not JSON, since the Owner's browser navigates here; `409 onboarding_completed` after `/complete`; `403 instagram_not_allowed` for a Business not allowed to connect. Why a hop: a cookie set by the wizard's cross-site `fetch` to `/connect` is dropped by Safari and iOS, while a top-level navigation sets a first-party cookie that Instagram's redirect back carries |
| POST | `/api/o/{token}/complete` | — | `202 {"status": "generating_brand"}`. Validates required fields (name, category, 1–5 products, at least 3 ready photos counting the ones imported from Instagram, at most 15 uploaded from the web; logo optional but recommended), sets state, enqueues `generate_brand`, sends `brand_generating` on WhatsApp. Calling it again after it succeeded returns `202` and does nothing. A Business whose number isn't on the pilot list is `403 not_in_pilot` (see link errors below), checked before the fields: nothing is saved, enqueued or sent, and the wizard shows the message with no retry |

The Instagram callback is not under `/api/o/{token}`: Meta redirects the browser to one fixed URL, registered in the app.

| Method | Path | Query | Response |
|---|---|---|---|
| GET | `/oauth/instagram/callback` | `code`, `state`, or `error` when the Owner refused | `303` to `{FRONTEND_URL}/o/{token}?step=instagram&connected=1` after exchanging the code for a long-lived token, upserting `social_accounts` (`provider = 'meta'`, `status = 'connected'`, `handle`), filling `businesses.instagram_handle` if empty and enqueuing `import_instagram`. `connected=0&reason=denied` when the Owner refused (`error`), `connected=0&reason=unreadable` when there is no code or the code exchange or profile read failed (most likely a personal account or a tester invite not accepted); the wizard shows copy for each. The callback requires the `ig_oauth` cookie: it takes the magic-link token from it (signed with the app secret, never from `state`) and its nonce must equal `state`. A missing, forged, expired or foreign cookie (the connect took over 15 minutes or came back in another browser), or a `state` that doesn't match it, answers `400` with the same HTML page as an expired `start` ticket, never JSON; the cookie is cleared on every outcome of the callback, errors included. The link's own errors (`404`, `410`) and `403 not_in_pilot` as below, before the code is exchanged: no account, no import. When the link's onboarding is already completed, or the Business is no longer allowed to connect, it changes nothing (no account, no import) and redirects to `{FRONTEND_URL}/o/{token}`, which shows the done screen or resumes past the Instagram step |

The wizard's `assets` list the Owner's uploads (`source = 'web'`) and the photos imported from Instagram (`source = 'instagram'`, photos only). Imported photos show in the wizard's photo step, where the Owner can drop any of them (`DELETE …/assets/{id}`), and count toward the minimum of 3; the cap of 15 applies to web uploads only. `instagram` in `OnboardingState` is the Business's latest `social_accounts` row for Instagram (`not_connected` when there is none); its `available` is `false` when the backend runs with `INSTAGRAM=off` or, with `INSTAGRAM=meta`, when the Owner's number isn't in `INSTAGRAM_CONNECT_SENDERS` (`*` allows everyone; `mock` allows everyone; [#199](https://github.com/guidodinello/build101/issues/199)), and the wizard then skips the Instagram step (the business step leads to products).

Rate limit: every `/api/o/{token}/...` route (the Instagram `connect` and `start` hop included) allows a burst of 120 calls per token and refills 120 a minute, keyed on the token's hash and counted before the token is looked up; past it the route answers `429 rate_limited` (no `Retry-After`). The wizard's worst minute (a poll every 3 s while photos are analyzed, two calls per photo) is about 55 calls. The limits are in-process, per the single instance ([ADR 0005](../decisions/0005-single-instance-in-process-jobs.md)), and bounded: past 10,000 tracked keys the least recently used bucket is forgotten.

Link errors: an unknown token is `404 link_not_found`, an expired one `410 link_expired`, and every write after `/complete` succeeded is `409 onboarding_completed`, through any onboarding link of the Business, including ones never used (`GET` still works and shows `completed: true`). With `INSTAGRAM=off` the Instagram `connect`, `start` hop and callback answer `404 instagram_unavailable` before anything else ("Por ahora no podemos conectar tu Instagram. Seguí con el formulario."): nothing calls Meta and no account or import is made. Every write of a Business whose number isn't on the pilot list (#186; a link sent before it left the list), the Instagram `connect`, `start` hop and callback included, is `403 not_in_pilot` before anything is saved, so no upload is analysed and no import starts. A body that doesn't validate is `422 invalid_request` with `details` (a list of `{type, loc, msg}`, never the submitted value; the request lists have a hard ceiling of 20 items, above the 5-product and 5-photo caps the route answers with their own codes); a Supabase Storage failure is `502 storage_unavailable`.

```ts
type OnboardingState = {
  business: { name: string | null; category: string | null; one_liner: string | null;
              description: string | null; location: string | null; website: string | null;
              instagram_handle: string | null };
  products: Product[];
  brand: { three_words: string[]; colors: string[] };
  assets: Asset[];
  preferences: Questionnaire | null;
  instagram: { status: "not_connected" | "pending" | "connected" | "error"; handle: string | null;
               available: boolean };  // false with INSTAGRAM=off or a Business not allowed to connect: no Instagram step
  completed: boolean;               // magic_links.completed_at != null
  whatsapp_url: string;             // https://wa.me/<bot number>
};
type Asset = {
  id: string;
  kind: "logo" | "photo" | "video";
  source: "web" | "instagram";      // uploaded in the wizard, or imported from Instagram (ADR 0028)
  status: "uploading" | "ready" | "failed";
  url: string;                      // signed, 1h
  thumbnail_url: string | null;     // videos: the cover frame, or the first frame until analyzed
  width: number | null; height: number | null;
  duration_ms: number | null;       // videos only
  derived_from_asset_id: string | null;   // a photo saved from a video's frame
  owner_hint: string | null;
  palette: string[] | null;         // logos
  product_ids: string[];
  reel_suitable: boolean | null;    // videos: null until analyzed
  analyzed: boolean;
  archived: boolean;
};
type Product = { id: string; name: string; description: string; price: string | null;
                 category: string | null; position: number; asset_count: number; archived: boolean };
type Offer = { id: string; kind: "pack" | "promo"; title: string; conditions: string;
               price: string | null; starts_on: string | null; ends_on: string | null;   // ISO dates
               status: "draft" | "active" | "archived"; product_ids: string[] };
type Questionnaire = {
  goal: "sales" | "awareness" | "launch" | "loyalty";
  audiences: string[];              // from fixed options + free "otro"
  // null: left to us. The wizard sends null tone when the Owner connected Instagram and kept
  // its voice, so the Brand Strategist infers it from the captions (3, 3, "few" without them)
  formality: 1 | 2 | 3 | 4 | 5 | null;   // slider
  humor: 1 | 2 | 3 | 4 | 5 | null;       // slider
  posts_per_week: 2 | 3 | 5 | null;      // not asked by the wizard (no scheduler yet, T30); 3 when null
  emoji_policy: "many" | "few" | "none" | null;
  avoid: string | null;
  current_offer: string | null;     // the backend also stores the date it was given (not returned)
};
```

### Uploads

The wizard (`/api/o/{token}`, Must, photos and logo only) and the dashboard (`/api/b/{token}`, Could) share one upload flow. Files go **from the browser straight to Supabase Storage**; the backend never receives the bytes ([ADR 0012](../decisions/0012-catalog-content-dashboard-reels.md), facts in [../research/media-uploads.md](../research/media-uploads.md)).

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/api/{o\|b}/{token}/uploads` | `UploadRequest` | `UploadTicket`. Validates type and size, creates a `brand_assets` row with `status = 'uploading'`, returns a signed upload URL for `assets/{business_id}/{asset_id}.{ext}`. The URL is signed before the Business is locked, so parallel uploads don't queue behind Storage; the caps are checked and the row is added under the lock |
| POST | `/api/{o\|b}/{token}/assets/{asset_id}/complete` | — | `Asset`. Only assets uploaded through `/uploads` (the web form) can be completed; any other asset (imported from Instagram, kept from a WhatsApp chat) is `404 asset_not_found`, like an unknown or archived one. Checks the object exists in Storage (else `409 upload_missing`), sets `status = 'ready'` and `size_bytes`, converts HEIC to JPEG (`pillow-heif`), writes the copy the agents read (`{asset_id}-llm.jpg`, ≤ 1536 px), runs logo palette extraction synchronously, enqueues `analyze_asset` for photos and videos. A file that isn't an image, or is over the limit once uploaded, is `422 unsupported_file` and the asset `failed`; the object is read as a stream and dropped as soon as it passes the limit, so it is never held whole in memory. An image over 25 megapixels is `422 image_too_large` (also `failed`). A retry on an asset that already `failed` answers `422 upload_failed` ("No pudimos usar ese archivo. Subí uno nuevo.") without reading it again, whatever made it fail, so the Owner uploads a new file. No database transaction or row lock is held across the download, the decode or the uploads ([#161](https://github.com/guidodinello/build101/issues/161)): a second `/complete` of the same asset waits in process (one instance, [ADR 0005](../decisions/0005-single-instance-in-process-jobs.md)) and then finds it `ready`, and a photo removed while it was read stays removed, its files deleted (`404 asset_not_found`) |

1. `POST .../uploads` → `UploadTicket`.
2. The browser uploads to `upload_url`: a single `PUT` when `resumable = false`, or TUS with `x-signature: upload_token` when `resumable = true`. Photos and logos (≤ 10 MB) are always `resumable = false`; TUS is only for videos (Could).
3. `POST .../assets/{asset_id}/complete`. A ticket never completed stays `uploading` and is ignored; a nightly cleanup can mark it `failed`.

Accepted files:

| Kind | Types | Max size |
|---|---|---|
| `photo`, `logo` | `image/jpeg`, `image/png`, `image/webp`, `image/heic` | 10 MB |
| `video` (Could: dashboard only, not the wizard) | `video/mp4`, `video/quicktime` (MOV) | 300 MB |

Anything else → `422 unsupported_file` with a Spanish `message` the UI shows as is. The bytes must be the declared type: `/complete` opens the file with only that format enabled, so a TIFF declared as `image/png` is `422 unsupported_file` and the asset `failed`. Video duration and size in pixels are read with `ffprobe` during `analyze_asset`, not at upload.

```ts
type UploadRequest = { kind: "logo" | "photo" | "video"; filename: string; content_type: string;
                       size_bytes: number; owner_hint?: string };
type UploadTicket = { asset_id: string; upload_url: string; upload_token: string; resumable: boolean };
```

### Dashboard (read Should, editing Could)

Per [ADR 0016](../decisions/0016-demo-scope-one-post.md), the read endpoints (Inicio: Brand Brain + Posts) are **Should** and everything that writes (Products, Brand assets, Offers, dashboard uploads) is **Could**. Token = a `dashboard` magic link (the bot sends it when the owner asks "¿dónde veo todo?" or "quiero subir fotos"). Valid for **7 days**; writing "link" in WhatsApp sends a new one. Anyone with the link can edit until there are user accounts (F7.4), so **nothing is hard-deleted**: `archived: true` hides a Product, Brand asset or Offer from agents and the dashboard. Archiving material used by a draft Post (`pending_approval`, `revising`) flags that Post for review; published and scheduled Posts don't change.

| Method | Path | Priority | Body / Query | Response |
|---|---|---|---|---|
| GET | `/api/b/{token}` | Should | — | `{business: {...}, brand_brain: BrandBrain, instagram: {...}, counts: {products, photos, videos, active_offers}}` |
| GET | `/api/b/{token}/posts?status=` | Should | — | `[{id, title, format, status, image_url, video_url, cover_url, caption, scheduled_for, published_at, permalink, needs_review}]` |
| GET | `/api/b/{token}/plans/current` | Should | — | `{week_start, status, items: [...]}` |
| GET | `/api/b/{token}/products?include_archived=` | Could | — | `Product[]` (by `position`) |
| POST | `/api/b/{token}/products` | Could | `{name, description?, price?, category?}` | `Product` |
| PATCH | `/api/b/{token}/products/{id}` | Could | any of `{name, description, price, category, position, archived}` | `Product` |
| GET | `/api/b/{token}/assets?kind=&product_id=&include_archived=` | Could | — | `Asset[]` (newest first; derived frames included, with `derived_from_asset_id`) |
| PATCH | `/api/b/{token}/assets/{id}` | Could | any of `{owner_hint, product_ids, archived}` | `Asset`. `product_ids` replaces the links and marks them `source = 'owner'` |
| GET | `/api/b/{token}/offers?status=` | Could | — | `Offer[]` |
| POST | `/api/b/{token}/offers` | Could | `{kind, title, conditions, price?, starts_on?, ends_on?, product_ids?, status?}` | `Offer` (default `status = 'active'`: the Owner wrote it, so it's confirmed) |
| PATCH | `/api/b/{token}/offers/{id}` | Could | any Offer field, or `status: "archived"` | `Offer` |

Uploads from the dashboard use [Uploads](#uploads) with the `b` prefix. Products and Offers created in the chat go through the orchestrator tools in [agents.md](agents.md), and appear here too.

### Dev / simulator

Used by `/dev/chat` (the WhatsApp simulator) and for local testing. The simulator is a full channel: messages go through the same inbound handler; outbound messages for `channel = 'simulator'` businesses are stored in `messages` and polled by the UI.

| Method | Path | Body / Query | Response |
|---|---|---|---|
| POST | `/dev/onboarding-link` | `{phone: str, business_name?: str}` | `{business_id, token, url}`: the Business for that phone (created if new) and a new onboarding magic link. Stands in for the WhatsApp onboarding (T23) while testing the wizard |
| POST | `/dev/sim/businesses` | `{phone?: str}` | `{business_id, phone}`: creates or resets a simulator business (`sim-<random>`) |
| POST | `/dev/sim/{phone}/messages` | `{type: "text", text}` or `{type: "button_reply", button_id, title}` or `{type: "image" \| "video", url}` or `{type: "audio", transcript}` (a voice note with a provider transcript; empty to exercise the fallback) | `202` |
| GET | `/dev/sim/{phone}/messages?after=<iso>` | — | `[SimMessage]` (both directions, ascending) |
| POST | `/dev/businesses/{id}/reset` | `{to_state?: "new" \| "active"}` | resets conversation state (for rehearsals) |
| POST | `/dev/seed/demo` | — | loads the demo business seed (pre-generated Brand Brain + photos; the stage fallback if live brand generation is slow) |
| GET | `/dev/agent-runs?business_id=&limit=` | — | latest `agent_runs` (debug panel) |

```ts
type SimMessage = {
  id: string; direction: "in" | "out"; created_at: string;
  type: "text" | "image" | "video" | "interactive" | "button_reply";
  text: string | null;
  image_url: string | null;
  video_url: string | null;
  buttons: { id: string; title: string }[] | null;   // for interactive messages
};
```

## Button IDs

Free-text approvals ("subilo", "publicalo") reach the same handlers through the orchestrator's `approve_post` tool ([agents.md](agents.md#conversation-rules)). Format: `<action>:<entity_id>`, or `<action>:<entity_id>:<n>` for `variation_pick` (≤ 256 chars). Parsed by `conversation/button_router.py`. Unknown or stale IDs (entity in a state that doesn't allow the action) → send `stale_button` and do nothing else.

**Video Posts** (`create_video`, [agents.md](agents.md#when-video-generation-runs)) reuse the `post_*` IDs below with no new button: the video message carries `post_approve`, `post_change` and `post_discard` with the video Post's id and the clip as the header (`send_buttons(header_video_url=...)`). `post_publish` publishes it as a Reel (`PublishMedia.format = "reel"`, `ai_generated = true`). `post_replace` after discarding a video makes another video from the same photo (it counts against the daily video limit) and is one-shot: the discarded video becomes `replaced`, so a second tap is stale and cannot bill another clip. The original image Post is untouched. `post_change` on a video has no revise: the Owner asks for another take by writing.

| ID | Allowed when | Handler |
|---|---|---|
| `brand_ok` | `awaiting_brand_confirmation` | state → `active`, send `ready_open_chat` ("¿En qué te puedo ayudar hoy?", F1.10). No plan is proposed |
| `brand_fix` | `awaiting_brand_confirmation` | `awaiting = brand_correction`, send `brand_fix_prompt` |
| `plan_start` | active | Should. Enqueue `generate_plan`, send `plan_generating`. Only sent if the bot offers a plan; after F1.10 the plan normally starts from text ("armame el plan de la semana") through `plan_week` |
| `plan_later` | active | Should. Send `plan_later` |
| `plan_approve:{plan_id}` | plan `pending_approval` (Should) | plan → `approved`, create posts, enqueue `generate_post` sequentially, send `plan_approved` |
| `plan_change:{plan_id}` | plan `pending_approval` (Could, F3.3) | `awaiting = plan_feedback` |
| `variation_pick:{post_id}:{n}` | post `pending_approval`, no variation picked yet | Draft: only if the Owner picks with buttons (max 3, so up to 3 variations; [open questions](../open-questions.md#post-images-generated-by-ai-adr-0018)). Same handler as the `pick_variation` tool: copy variation `n` to the Post, send `post_preview` |
| `post_approve:{post_id}` | post `pending_approval` with a picked variation (image Posts), or with its slides sent (carousels) | post → `approved`, `approved_at = now()`, send `publish_when` / `publish_when_adhoc` |
| `post_change:{post_id}` | post `pending_approval` (revision is Should; until then reply that changes come later and offer `[Descartar]`) | `awaiting = post_feedback`, send `post_change_prompt`. Carousel (Must, [ADR 0022](../decisions/0022-carousels-in-mvp.md)): send `carousel_redo_ask`; the answer goes to the orchestrator, which calls `redo_slides` |
| `post_discard:{post_id}` | post `pending_approval` | post → `discarded`, send `post_discarded` |
| `post_replace:{post_id}` | post `discarded` | new post with the same brief (origin same) → `generate_post` |
| `post_publish:{post_id}` | post `approved` | enqueue `publish_post(now)` |
| `post_schedule:{post_id}` | post `approved` (Should) | if `scheduled_for` in future → enqueue `publish_post(scheduled_for)`; else `awaiting = schedule_time`, send `schedule_ask` |
| `post_retry:{post_id}` | post `failed` | retry the last failed job for that post. Until T30, publishes again with idempotency key `{post_id}-r{n}` (the provider keeps a failed key's result) |
| `photo_post:{asset_id}` | active | `create_post(origin="photo", asset_id, brief="Post con esta foto")`. Until WhatsApp photos are Brand assets the ids are the chat's short photo ids, comma-separated for several (`photo_post:f1,f2`), and the post uses the photos as they are |
| `reel_post:{asset_id}` | active, video asset with `reel_suitable` (Could) | `create_post(origin="photo", format="reel", asset_id, brief="Reel con este video")` (`origin = "photo"` covers any asset the Owner sent) |
| `retry:{job_id}` | job `failed` | re-enqueue same kind + payload |
| `noop` | always | send nothing (or a 👍 reaction) |

## Internal module interfaces

These signatures are the contracts between the two build tracks.

```python
# app/channels/base.py
class Button(BaseModel):
    id: str
    title: str                         # ≤ 20 chars

class ChannelPort(Protocol):
    async def send_text(self, to: str, text: str) -> str: ...                       # returns message id
    async def send_image(self, to: str, image_url: str, caption: str | None = None) -> str: ...
    async def send_buttons(self, to: str, body: str, buttons: list[Button],
                           header_image_url: str | None = None,
                           header_video_url: str | None = None) -> str: ...        # 1–3 buttons; one header at most
    async def mark_read(self, message_id: str, typing: bool = False) -> None: ...   # typing: also show the typing indicator (~25 s or until we send)
    async def download_media(self, media_id: str) -> tuple[bytes, str]: ...         # (bytes, mime)

def channel_for(business: Business) -> ChannelPort: ...   # whatsapp | simulator

class InboundMedia(BaseModel):         # image or audio payload
    media_id: str
    url: str | None                    # Kapso's message.kapso.media_url
    mime_type: str | None
    byte_size: int | None

class InboundAudio(BaseModel):         # InboundMessage kind "audio" (voice note, ADR 0021)
    media_id: str
    mime_type: str                     # audio/ogg; codecs=opus
    byte_size: int | None
    transcript: str | None             # Kapso's message.kapso.transcript.text or, without it, the
                                       # fallback transcriber's (VoiceNotes); None if neither has words
    too_long: bool                     # over MAX_AUDIO_MB with no Kapso transcript: never transcribed

class InboundMessage(BaseModel):       # app/channels/base.py; one per webhook delivery
    kind: Literal["text", "button", "image", "audio", "other"]
    message_id: str                    # wamid; the dedupe key
    sender: str                        # phone number, digits only
    phone_number_id: str
    timestamp: int | None
    text: str | None                   # the body, or the caption of an image
    button: Button | None              # kind "button": the id and title of the tapped button
    media: InboundMedia | None         # kinds "image" and "audio"
    audio: InboundAudio | None         # kind "audio"
    raw: dict                          # the webhook body as received

# app/channels/inbound.py: the seams T02 and T23 replace
class DedupeStore(Protocol):
    # atomic; True the first time. DbDedupeStore (INSERT ... ON CONFLICT DO NOTHING on
    # inbound_deliveries) with DATABASE_URL, InMemoryDedupeStore without it
    async def first_seen(self, key: str) -> bool: ...

class InboundHandler(Protocol):
    async def handle(self, message: InboundMessage, channel: ChannelPort) -> None: ...

# app/transcription/base.py  (ADR 0021; TRANSCRIBE_FALLBACK = gemini | none | mock; none builds no
# transcriber). Used by app/conversation/voice_notes.py:VoiceNotes, the InboundHandler in front of
# the onboarding gate and the chat.
@dataclass(frozen=True, slots=True)
class Vocabulary:                      # sent as data, so names are spelled right
    business_name: str | None
    products: tuple[str, ...]          # the Catalog's Product names, up to 100

class TranscriberPort(Protocol):
    # the verbatim transcript, empty when nothing is said; raises TranscriptionError on failure.
    # GeminiTranscriber logs bytes, audio seconds, latency and an estimated cost; agent_runs
    # (agent = "transcribe") once that table is written
    async def transcribe(self, audio: bytes, mime_type: str, vocabulary: Vocabulary) -> str: ...

# app/publishing/base.py
class PublishResult(BaseModel):
    status: Literal["published", "scheduled", "pending", "failed"]
    # pending: the provider accepted the post and has not reached a final outcome (still
    # publishing, or retrying a transient error on its own). It may well go live: do not report
    # a failure and do not re-publish; the webhook (T29) or a later status check confirms it.
    # scheduled: T30's real scheduling.
    external_post_id: str | None
    permalink: str | None
    error: str | None

# The port takes plain ids, not ORM models, so the adapter doesn't depend on the database.
# Callers pass social_accounts.provider_profile_id / provider_account_id (the MVP reads them
# from env, ADR 0024). Infrastructure failures raise PublisherError; provider outcomes
# (failed, pending) come back in PublishResult. publish() waits a bounded time for a final
# status first (integrations.md § Zernio). The caller chooses idempotency_key (T30: from the
# Post id) so a retry after a timeout cannot publish twice.
class PublisherPort(Protocol):
    async def ensure_profile(self, name: str, external_id: str) -> str: ...         # provider profile id
    async def connect_url(self, profile_id: str, platform: str, redirect_url: str) -> str: ...
    async def publish(self, account_id: str, caption: str, media: PublishMedia,
                      when: datetime | None = None,
                      idempotency_key: str | None = None) -> PublishResult: ...

class PublishMedia(BaseModel):
    format: Literal["image", "reel", "carousel"]
    url: str | None                    # image/reel: public or long-lived signed URL of the picked variation or the Owner's video
    urls: list[str] = []               # carousel, in slide order, ≤ 10 JPEGs (ADR 0022)
    cover_offset_ms: int | None = None # reel only: ms into the video for the cover; Zernio `thumbOffset`, ≥ 0
    ai_generated: bool = False         # any format: Zernio `isAiGenerated`, Instagram's "AI-generated" label; sent only when true. Set for designed Posts and generated Reels (ADR 0037)

# ZernioPublisher mapping: image/carousel → image mediaItems; reel → one {"type": "video", "url"} item,
# no contentType (a single video publishes as a Reel). A reel without `url`, or with a negative
# `cover_offset_ms`, raises ValueError before any request. Reels can take a minute or more to
# process, so the result may come back `pending` (same poll as images).

# app/imagegen/base.py  (ADR 0018, 0019; IMAGE_GEN = gemini | openai | mock)
class GeneratedImage(BaseModel):
    data: bytes                        # provider output, before resizing
    mime: str
    provider: str                      # gemini | openai | mock
    model: str | None
    usage: dict                        # provider usage, logged to agent_runs (agent = "image_gen")
    finish_reason: str | None = None

class ImageGenPort(Protocol):
    async def generate(self, prompt: str, reference_images: list[bytes],
                       style_image: bytes | None = None, *, aspect_ratio: str | None = None,
                       image_size: str | None = None) -> GeneratedImage: ...   # one image per call; style_image = carousel anchor; ratio/size override 4:5 (panorama)
# errors: ImageGenError (base), ImageGenBlocked(reason), ImageGenNoImage, ImageGenUnavailable

# app/videogen/base.py  (ADR 0033; VIDEO_GEN = gemini | mock, only built when VIDEO_GEN_ENABLED=true)
class GeneratedVideo(BaseModel):
    data: bytes                        # an MP4
    mime: str                          # video/mp4
    provider: str                      # gemini | mock
    model: str | None
    duration_seconds: int              # Veo bills per second

class VideoGenPort(Protocol):
    async def generate(self, prompt: str, reference_images: list[bytes], *,
                       aspect_ratio: str = "9:16", duration_seconds: int = 8) -> GeneratedVideo: ...
    # one clip per call; ratio 9:16 | 16:9, duration 4 | 6 | 8 (anything else: ValueError, no call made).
    # Lite (default model): reference_images[0] is the first frame, the rest are dropped.
    # Fast/Standard: up to 3 ASSET references, which force 8 s.
# errors: VideoGenError (base), VideoGenBlocked(reason), VideoGenNoVideo, VideoGenRejected (4xx
#         except 408/429: the request was refused), VideoGenUnavailable (5xx, 408, 429, network,
#         failed operation), VideoGenTimeout (a VideoGenUnavailable)
# Never auto-retry generate(): a timeout abandons an operation Google may still finish and bill,
# so a retry can bill a second clip. Only VideoGenBlocked is known not to bill. Surface the error.
# person_generation: "allow_adult" is sent only with a first frame or references; text-only calls
# leave it unset (Veo accepts only "allow_all" there, the default).
# app/videogen/factory.py: build_video_gen(settings) -> VideoGenPort | None   # None while the flag is off

# app/media/public.py  (MP4s in memory, lost on restart; JPEGs too, but `PublicImages.find` falls
# back to the private `renders` bucket through DbPosts.image, ADR 0038)
# GET | HEAD /media/{token}.jpg -> image/jpeg; 404 for an unknown token, 503 if it can't be read now
class PublicVideos:
    def add(self, data: bytes) -> str: ...            # "/media/{token}.mp4", relative to the public URL
    def keep(self, path: str, data: bytes) -> None: ... # serve again as the newest; cap 20 clips
    def serve_from(self, lookup: Callable[[str], bytes | None]) -> None: ...  # wired with InMemoryPosts.video
    def get(self, token: str) -> bytes | None: ...    # cache, else the clip of a Post still in the store
# GET | HEAD /media/{token}.mp4 -> video/mp4 (no Range support yet)

# app/media/images.py
def to_post_image(data: bytes) -> bytes: ...       # center-crop to 4:5 and resize to 1080x1350 JPEG
def prepare_reference(data: bytes) -> bytes: ...   # reference photo for the image service: HEIC ok, ≤ 1536 px long side, JPEG

# app/carousel/schemas.py  (ADR 0022; field docs in agents.md)
SlideRole = Literal["cover", "content", "cta"]
TemplateFamily = Literal["editorial", "numbers", "panorama"]
class SlideCopy(BaseModel):
    role: SlideRole
    headline: str            # ≤ 6 words
    body: str | None = None  # ≤ 20 words
    kicker: str | None = None  # 1–2 word label above the headline (ADR 0029)
class CarouselCopy(BaseModel):          # Copywriter, carousel mode
    caption: str
    hashtags: list[str]
    slides: list[SlideCopy]  # 3–5 by default, the Owner's number up to 10; slides[0].role == "cover"
class SlideScene(BaseModel):
    index: int               # 1-based
    scene_prompt: str        # English: what this slide shows (scene, composition); no text
class CarouselBrief(BaseModel):         # Art Director, carousel mode
    reference_asset_ids: list[str]   # 1–10
    family: TemplateFamily           # editorial | numbers | panorama: the renderer's template family (ADR 0029)
    style_prompt: str                # English: shared photographic style (light, palette hex, props); no typography
    slides: list[SlideScene]         # one per CarouselCopy slide, same order
    style_notes: str                 # short Spanish summary for the Owner

# app/carousel/prompts.py
def build_slide_prompt(brief: CarouselBrief, copy: CarouselCopy, index: int, *, anchored: bool) -> str: ...
    # style + scene + the template's framing + fixed rules (keep the product unchanged, no text, numbers or logos)
def build_panorama_prompt(brief: CarouselBrief, copy: CarouselCopy) -> str: ...   # panorama: panels left to right

# app/carousel/generator.py
class GeneratedSlide:
    index: int
    image: bytes                       # 1080x1350 JPEG
    prompt: str
    provider: str
    model: str | None
    usage: dict
    text_check: TextCheck | None

class CarouselGenerator:
    def __init__(self, image_gen: ImageGenPort, text_checker=None): ...   # text_checker: app/agents/text_checker.py
    async def generate(self, copy: CarouselCopy, brief: CarouselBrief,
                       references: list[bytes]) -> list[GeneratedSlide]: ...
        # cover first, the others in parallel anchored on it; each resized with to_post_image,
        # text-checked, regenerated once on mismatch (kept and flagged if it still fails).
        # Can return fewer slides than the copy has: one that fails its last try is left out, and
        # keep_generated(copy, brief, scenes) numbers the rest again (#214)
    async def redo(self, copy: CarouselCopy, brief: CarouselBrief, references: list[bytes],
                   slides: list[GeneratedSlide], indexes: list[int]) -> list[GeneratedSlide]: ...
        # anchored on the current cover; a redo of the cover anchors on slide 2

# app/media/video.py (ffmpeg / ffprobe; Could)
async def probe(path: Path) -> VideoInfo: ...                                     # duration_ms, width, height, codecs
async def keyframes(path: Path, count: int = 6, max_side: int = 1568) -> list[Frame]: ...   # JPEG bytes + offset_ms
async def whatsapp_preview(path: Path) -> bytes | None: ...                        # MP4 ≤ 16 MB, or None if it can't fit

# app/jobs/runner.py
async def enqueue(kind: str, payload: dict, business_id: UUID | None) -> UUID: ...
```
