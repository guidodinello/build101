# Agents

The "agency" is one **orchestrator** (the account manager the owner talks to) plus a **fixed catalog of specialist agents** that become personal to each business through its **Brand Brain**. We don't generate agents per business. Every business gets the same team, and the Brand Brain plus the business's Catalog (Products), Offers, Brand assets (photos and videos) and history make their work specific. See [ADR 0006](../decisions/0006-fixed-agent-catalog-brand-brain.md) and [ADR 0012](../decisions/0012-catalog-content-dashboard-reels.md).

**Build priority** ([ADR 0016](../decisions/0016-demo-scope-one-post.md), full list in [../product/mvp.md](../product/mvp.md)): the Must scope is one post the Owner asks for in the chat, from request to published. It needs the Orchestrator, the Asset Analyst (photos and logo), the Brand Strategist (create mode), the Copywriter and the Art Director (image mode). Carousels are Must too ([ADR 0022](../decisions/0022-carousels-in-mvp.md)): the Copywriter and Art Director carousel modes and the Text Checker. The Content Strategist (weekly plan, ideas) and the Feedback Classifier (revisions) are Should. Video mode, Reels, the Catalog and Offers are Could; they stay documented here so the code leaves room for them.

## Agent roster

| Agent | Kind | Called by | Input → Output | Thinking level |
|---|---|---|---|---|
| **Orchestrator** | Tool-use loop | Inbound handler | Conversation + context → reply text + tool calls | `low` |
| **Asset Analyst** | Single call, vision, structured | `analyze_asset` job (wizard and Instagram photos); `PhotoKeeper` in the chat process (Channel photos). Both call `app/assets/analysis.py` | Image, or video keyframes + metadata → description, tags, suggested Products, usable-for (+ Reel suitability) | `low` |
| **Brand Strategist** | Single call, structured | `generate_brand` job | Onboarding data + Catalog + asset descriptions + the Owner's Instagram, when connected (+ correction) → Brand Brain | `high` |
| **Content Strategist** | Single call, structured | `generate_plan` job; `suggest_ideas` tool | Brand Brain + Catalog + active Offers + assets + recent posts + date + notes + trend notes → weekly plan (images and Reels), or 3 ideas | `medium` |
| **Copywriter** | Single call, structured | `generate_post` job | Brand Brain + brief + the Owner's own words + trend notes + the texts of the Business's last 3 Posts, so a new Post doesn't repeat their hook or call to action (+ feedback, previous version) → copy; for a carousel: + slide count → caption + the text of each slide | `medium` |
| **Art Director** | Single call, vision, structured | `generate_post` job | Brand Brain + brief + copy + candidate photos (the ones the Owner sent with the request, if any) + trend notes → image brief (reference photos + image prompt); for a Reel: candidate videos (keyframes) → video + cover frame; for a carousel: → reference photos + shared style + family + one scene and layout knobs per slide | `medium` |
| **Design Critic** | Single call, vision, structured | `PostMaker`, after a carousel is rendered ([ADR 0035](../decisions/0035-art-director-design-rules-and-design-critic.md)) | The rendered slides at half size + what each should show + the renderer's report → per slide `ok`, a layout-knob fix, or a new scene (at most two) | `medium` |
| **Niche Analyst** | Single call, URL context + Google Search, structured | `generate_niche_report` job; `niche_report` tool | The niche's description, location, reference websites and search themes → the niche's Niche Report with source links, shared by its Businesses ([ADR 0025](../decisions/0025-weekly-niche-report.md)) | `medium` |
| **Feedback Classifier** | Single call, structured | `revise_post` job | Feedback text → `copy` / `image` / `both` (Reel: `copy` / `cover` / `video`) + normalized instruction | `low` |

Not agents (deterministic services): **Image generator** (`ImageGenPort`: image brief → variations from the third-party image service, resized to 1080×1350 JPEG, [ADR 0018](../decisions/0018-ai-image-generation-service.md); not used for Reels), **Carousel generator** (`app/carousel/generator.py`: `CarouselCopy` + `CarouselBrief` → text-free scenes through the same port, one wide scene sliced for a panorama, [ADR 0022](../decisions/0022-carousels-in-mvp.md), [ADR 0029](../decisions/0029-designed-slides-ai-scene-code-layout.md)), **Slide renderer** (`RendererPort`, `app/rendering/`: a slide's copy + scene + knobs + brand colors and font pair + logo → the designed 1080×1350 JPEG from the frontend's Takumi templates, with a render report of fitted sizes and text contrast, [ADR 0029](../decisions/0029-designed-slides-ai-scene-code-layout.md), [ADR 0035](../decisions/0035-art-director-design-rules-and-design-critic.md)), **Frame Extractor** (Could; ffmpeg/ffprobe in the backend: video → metadata + keyframes JPEGs), **Publisher** (approved post → provider API, image, carousel or Reel), **Scheduler** (delegated to the provider).

## LLM client conventions

All text LLM calls go through `app/llm/client.py` ([ADR 0023](../decisions/0023-gemini-text-llm.md)): the `ChatModel` port and its `GeminiChat` adapter. Facts behind these rules: [research/gemini-api.md](../research/gemini-api.md).

- SDK: official `google-genai`, async client (`genai.Client(api_key=...).aio`), **Interactions API** (`client.aio.interactions.create`). Key: `GEMINI_API_KEY`, from a project with billing linked (shared with image generation, [ADR 0019](../decisions/0019-image-provider-gemini.md)). Never use the deprecated `google-generativeai`.
- Model: `gemini-3.8-flash` (`GEMINI_CHAT_MODEL`) for every agent. Tune the **thinking level** per agent (table above: `low` / `medium` / `high`) with `generation_config={"thinking_level": ...}` rather than switching models. Thinking can't be turned off, and `max_output_tokens` counts thinking + output, so lower the level instead of capping tokens.
- **Stateless history**: `store=False`; the conversation is ours and is resent as a list of steps (`user_input`, then the model's steps). **Store the model's steps unchanged, `thought` steps included**: they carry the signatures Gemini needs on later turns. Only a completed turn enters the history.
- **Typed steps**: `Step`, `Content` and `Tool` in `app/llm/client.py` are the SDK's own `StepParam`, `ContentParam` and `ToolParam` TypedDicts, discriminated by `type`. They are plain dicts at runtime, so steps already stored as JSONB replay unchanged; the model's response steps are dumped to JSON in that shape (`_as_step`).
- **Structured output** for every specialist: Pydantic model → `response_format(Model)` in `app/llm/client.py`, which builds `{"type": "text", "mime_type": "application/json", "schema_": Model.model_json_schema()}` (the SDK's `TextResponseFormatParam` names the key `schema_` and serializes it to `"schema"` on the wire; build it with that function, not by hand), then `Model.model_validate_json(interaction.output_text)`. Keep schemas simple: objects, strings, ints, enums, lists; very large or deeply nested schemas are rejected. Validate values in code too.
- **Errors**: no server-side refusal fallback. A non-`completed` status, an empty `output_text`, or an SDK/HTTP error raises `LLMError`; the Owner gets the fixed fallback from `copy/messages_es.py` (for an event turn, that event's text; see [Events for the Owner](#per-turn-algorithm)).
- **Voseo check**: the `PostDrafter` scans each draft (caption, hashtags and slide text, list items included) for tuteo-only forms (`tienes`, `puedes`, `quieres`, `tú`, `dime`, ... in `app/posts/voseo.py`; forms that are also another person's verb or a noun, like `ven` or `tomas`, are left out) and, if it finds any, asks the model once to rewrite with "vos", sending the first draft so it edits it rather than starting over; a second miss is logged and the draft goes on, so a post is never lost to it. The figure, hashtag and promo checks run after it, on the rewrite too.
- **Owner text in prompts**: the Brand Strategist and the Asset Analyst build their input blocks with `app.prompts.tagged`, as JSON with `<` and `>` escaped, so text the Owner wrote or we imported from their Instagram can't close its block or open another; their system prompts say those blocks are data, never instructions. The trend notes from the Niche Report come from web pages, so they go in a `tagged` block too, in the `PostDrafter` request and in the orchestrator's context. The Post's Catalog Products, typed by the Owner in the wizard, go in a `tagged` `<products>` block of the `PostDrafter` request. The per-turn photo blocks (`<recent_photos>`, `<brand_photos>`, built in `conversation/turns.py`) stay plain text but pass each caption and description through `app.prompts.escape` (the same `<` and `>` escaping): a description is the Asset Analyst's output for a photo, not the Owner's words, so a crafted photo or caption could otherwise close the block. The other orchestrator context blocks (rendered in `conversation/context.py`) and the history summary (`conversation/history.py`) still use unescaped plain-text blocks; there only the Owner's own messages and notes reach the prompt.
- **Caching**: order the prompt stable → volatile (system instruction → Brand Brain → dynamic context) so implicit context caching can hit. Never put timestamps in the system instruction.
- **Images**: send as image content (signed Supabase URL, or base64 for small files). Resize to max 1568 px on the long side before upload to save tokens.
- **Video** (Could): Gemini reads video natively, but agents still get ffprobe metadata plus keyframes from the Frame Extractor until the team decides otherwise ([ADR 0023](../decisions/0023-gemini-text-llm.md)).
- **Timeouts**: 90 s for specialists, 60 s per orchestrator step, 180 s for a call with built-in tools (the Niche Analyst took 33–100 s with `url_context` + `google_search` on 2026-10-18). On the free tier, `gemini-3.8-flash` took 5–26 s per chat turn with ~400 thought tokens, and some turns went over 30 s (measured over WhatsApp on 2026-10-17); the typing indicator stays on while it runs. The timeout bounds the whole call, SDK retries included. **429 is not retried**: the SDK sleeps for the response's `Retry-After` as-is, and a free-tier daily-quota 429 asked for about 19 h (2026-10-18), so the call fails at once and the Owner gets the fixed error message.
- **Built-in tools** (`GeminiChat.grounded`): a structured call with `tools=[{"type": "url_context"}, {"type": "google_search"}]` and a `response_format` schema in the same interaction (they combine, checked live on 2026-10-18). It returns the parsed output plus the pages the tools returned: `url_context_result` steps with status `success`, and `url_citation` annotations of the output.
- **Logging**: each call writes one `agent_runs` row (Business, job and Post when there is one, agent, model, thinking level, service tier, input/cached/thought/output tokens, latency_ms, status, error and an estimated `cost_usd`), through the metered ports of `app/llm/ledger.py`; the client also logs those token counts, cached ones included, on one line. `input` and `output` stay empty unless `AGENT_RUNS_CONTENT=true` ([data-model.md § Notes](data-model.md#notes)).

Before changing any of this, check the current Gemini API docs (<https://ai.google.dev/gemini-api/docs>). Model IDs and parameters change.

## Brand Brain

The single source of truth about a business, consumed by every agent. Stored as versioned JSON in `brand_brains` (each change = new version; agents read the latest).

```python
class Voice(BaseModel):
    descriptors: list[str]            # 3–5 adjectives, e.g. ["cercano", "cálido", "artesanal"]
    formality: int                    # 1 (muy informal) – 5 (muy formal)
    humor: int                        # 1 (serio) – 5 (divertido)
    emoji_policy: Literal["many", "few", "none"]
    do: list[str]                     # "Hablar de vos", "Mencionar que es hecho a mano"
    dont: list[str]                   # "No hablar de precios", "No usar 'barato'"
    sample_phrases: list[str]         # 3–5 phrases in the brand's voice (Rioplatense)

class Audience(BaseModel):
    name: str                         # "Parejas jóvenes armando su primera casa"
    description: str
    pains: list[str]
    motivations: list[str]

class ContentPillar(BaseModel):
    id: str                           # slug: "a-medida"
    name: str                         # "Piezas a medida"
    description: str
    example_ideas: list[str]

class FeaturedProduct(BaseModel):
    product_id: str                   # a row in `products` (the Catalog)
    name: str
    why: str                          # why it leads: "el más vendido", "lo nuevo"

class VisualIdentity(BaseModel):
    primary_color: str                # hex
    secondary_color: str
    accent_color: str
    background_color: str
    text_color: str
    logo_asset_id: str | None
    photo_style: str                  # "luz natural, madera, ambientes cálidos"; feeds the image prompt

class BrandBrain(BaseModel):
    business_name: str
    one_liner: str
    description: str
    category: str
    location: str
    goal: Literal["sales", "awareness", "launch", "loyalty"]
    audiences: list[Audience]         # 1–3
    value_props: list[str]            # 3–5
    voice: Voice
    pillars: list[ContentPillar]      # 3–5
    featured_products: list[FeaturedProduct]   # ≤ 5, chosen from the Catalog; the full Catalog lives in `products`
    ctas: list[str]                   # "Escribinos por WhatsApp", "Visitá el showroom"
    hashtags: list[str]               # 10–20, mix of niche + local: a pool each Post picks 3–5 from
    posting: PostingPrefs             # posts_per_week, preferred_days, preferred_time ("19:00")
    constraints: list[str]            # hard "never" rules from the owner
    visual_identity: VisualIdentity   # Owner colors win; neutral palette when they have none
    whatsapp_summary: str             # ≤ 600 chars, WhatsApp-formatted, for brand_summary message
```

`PostingPrefs`: `posts_per_week: int`, `preferred_days: list[Literal["mon",...,"sun"]]`, `preferred_time: str` (HH:MM, local).

The Brand Brain holds **who the brand is**, not what it sells today. Products (the Catalog) and Offers live in their own tables because the Owner edits them constantly from the dashboard and the chat; versioning the whole Brand Brain on every price change would be noise. Agents that need them receive them as separate input blocks:

- `<catalog>`: active Products (`archived_at is null`): id, name, description, price (free text as the Owner wrote it, or null), category, linked asset ids.
- `<offers>`: Offers with `status = 'active'` whose `starts_on`/`ends_on` include the relevant date: id, kind (`pack` | `promo`), title, conditions, price, dates, product ids. Drafts are never shown to content agents.

Agents receive the Brand Brain rendered as compact JSON inside a `<brand_brain>` tag in the system prompt. It sits right after the static instructions so it's cached per business.

## Specialist agents

Each agent lives in `app/agents/<name>.py` with:

- `Input` and `Output` Pydantic models (in `app/agents/schemas.py`),
- a system prompt in `app/agents/prompts/<name>.md`,
- one public function `async def run(input: Input, *, business_id: UUID) -> Output`.

Prompts are written in English (instructions) and require output content in Rioplatense Spanish. Every prompt includes the voice rules from [../product/conversation-design.md](../product/conversation-design.md) where relevant.

A prompt can be composed from several files: a line that is only `{{include <path>}}` is replaced by that file, with the path relative to the including file. `load_prompt` in `app/prompts/` resolves includes (nested, with cycle detection; a missing file raises) before `str.format` fills placeholders such as `{assistant_name}`. Fragments shared by several prompts live in `app/prompts/shared/` (today `writing_style.md`, used by the orchestrator); the rest sit next to the code that fills them, e.g. `app/conversation/prompts/` (`orchestrator.md` includes `making_posts.md`, `publishing.md` and `rules.md`).

### Asset Analyst

**Purpose:** understand each uploaded photo or video so other agents can choose material without looking at every file again.

- Priority: photo and logo mode are Must; video mode and Product links are Could.
- Input: `asset_id`, `kind` (`logo` | `photo` | `video`), owner-provided hint (optional, e.g. product name, or the caption the Owner wrote under a photo sent in the chat), the Catalog (product ids + names + descriptions) so it can suggest links.
  - Photo / logo: the image (URL).
  - Video (Could): ffprobe metadata (`duration_ms`, `width`, `height`, fps) + ~6 keyframes from the Frame Extractor (one per scene change, topped up at fixed intervals), each with its `frame_offset_ms`.
- Output (photo / logo):

  ```python
  class AssetAnalysis(BaseModel):
      description: str                 # 1–2 sentences in Spanish: what's in the photo
      subjects: list[str]              # ["mesa de comedor", "roble", "living"]
      product_ids: list[str]           # Catalog Products visible in the photo (0..n), only if clearly shown
      quality: Literal["high", "ok", "low"]   # blur, lighting, framing
      orientation: Literal["portrait", "landscape", "square"]
      has_people: bool
      has_text: bool
      dominant_colors: list[str]       # hex, from the model (logo: refined by Pillow palette)
      best_for: list[Literal["hero", "background", "detail", "behind_the_scenes"]]
      safe_crop_focus: Literal["center", "top", "bottom", "left", "right"]
  ```

- Output (video, Could):

  ```python
  class VideoAnalysis(BaseModel):
      description: str                 # 1–2 sentences in Spanish: what happens in the video
      subjects: list[str]
      product_ids: list[str]           # Catalog Products shown (0..n)
      quality: Literal["high", "ok", "low"]   # shake, lighting, framing across keyframes
      orientation: Literal["portrait", "landscape", "square"]
      has_people: bool
      has_text: bool
      best_frame_offsets_ms: list[int] # ≤ 3 frames worth keeping as photos, from the offsets given
      cover_offset_ms: int             # best frame to use as the Reel cover
      reel_suitable: bool
      reel_reason: str                 # short Spanish reason, e.g. "Vertical, 24 s, buena luz"
  ```

- `reel_suitable` is a model judgment checked in code: it is forced to `false` unless `3000 ≤ duration_ms ≤ 90000` (Zernio's Reel limit, see [research/media-uploads.md](../research/media-uploads.md#publishing-video-and-carousels-zernio-instagram)) and the video is portrait or square. All offsets must be among the keyframe offsets passed in.
- Product links (Could, F8.5): every id in `product_ids` is written to `asset_products` with `source = 'analyst'`. Links with `source = 'owner'` (set or removed from the dashboard) always win; the analyst never re-adds a link the Owner removed.
- Derived frames (Could): each `best_frame_offsets_ms` frame is saved as a new `photo` Brand asset with `derived_from_asset_id` = the video and `frame_offset_ms`, then analyzed as a photo, so the Art Director can use it as a reference photo.
- Logo special case: also run a deterministic palette extraction (Pillow quantize to 5 colors, ignore near-white/near-black/transparent) and store both. The web wizard shows the Pillow palette as editable swatches.

### Brand Strategist

**Purpose:** turn onboarding inputs into the Brand Brain. Also handles corrections.

- Priority: create mode is Must; revise mode (corrections, F2.6) and palette proposals (F2.9) are Could.
- Input: business fields, the Catalog (`<catalog>`: in the Must scope, the 1–5 Products from the wizard), questionnaire answers, owner's "3 words", asset analyses (descriptions only, not images; imported Instagram photos included), Pillow palette + owner-confirmed colors, optional `previous_brand_brain` + `correction` (revise mode). When the Owner connected Instagram ([ADR 0028](../decisions/0028-read-instagram-with-our-meta-app.md)), `<instagram>`: username, name, bio, website, followers, how many posts were read, a sample of captions with likes and comments (the 10 most engaged, then the 20 newest, each cut at 500 characters) and the 20 hashtags used most. The sample and the hashtag count are picked in code from `onboarding_data["instagram"]`.
- Output: `BrandBrain`.
- Rules in the prompt:
  - Use only facts given by the owner; mark nothing as fact that wasn't provided (no invented awards, years, locations). The bio and the captions were written by the Owner, so their facts count, except old prices and promos.
  - With `<instagram>`: it is the best evidence of how the brand already sounds and what its audience responds to. Use it for the voice (sample phrases close to the Owner's real phrasing and emoji habits), the pillars (the topics of the most engaged captions) and the hashtags (the Owner's own first). Where it contradicts the form, the form wins.
  - Owner-confirmed colors win over model guesses.
  - `constraints` must include every "no quiero que..." answer verbatim.
  - In revise mode: change only what the correction implies; keep everything else.
  - `whatsapp_summary` follows the 4-bullet format in conversation-design.md.
  - `featured_products`: up to 5 Products from the Catalog, referenced by id; never a Product that isn't in the Catalog.
  - No logo and no colors (the Owner ticked "Todavía no tengo logo ni colores" in the wizard): use the neutral default palette, and say in `whatsapp_summary` that colors can be chosen later in the chat.
- **Palette proposals (Could, F2.9):** for an Owner without colors, a separate structured call takes one photo the Owner sent (its Pillow palette + `AssetAnalysis`) and returns 3 named palettes (`[{name, colors: [hex × 3]}]`, e.g. "Bosque", "Nogal", "Carbón"). The Owner picks one in the chat, optionally with a tweak ("el marrón un toque más claro"); the result is saved as owner-confirmed colors and a new Brand Brain version. A simple text logo (the business name) was offered after the colors when the backend rendered templates; with generated images ([ADR 0018](../decisions/0018-ai-image-generation-service.md)) how to produce it is open ([open questions](../open-questions.md#post-images-generated-by-ai-adr-0018)). Generating a graphic logo is out of scope.

### Content Strategist

**Purpose:** weekly plan, and ideas on request. Should: the plan is generated only when the Owner asks for it ("armame el plan de la semana"); nothing pushes it after onboarding.

- Input: Brand Brain, `<catalog>`, `<offers>` (active during the plan week), `week_start` (date), `posts_count`, today's date, last 10 posts (title, pillar, format, date), owner notes ("cambiá la 2 por algo de la promo de sillas"), previous plan (revise mode), list of available assets (id + kind + description + best_for + product ids; videos add duration and `reel_suitable`). Archived assets and Products are excluded before the call.
- Output:

  ```python
  class PlanItem(BaseModel):
      scheduled_for: datetime          # local time, within the week, uses preferred days/time
      pillar_id: str
      format: Literal["image", "reel"]
      title: str                       # ≤ 40 chars, internal + shown in plan list
      idea: str                        # 1–2 sentences: what the post says
      angle: str                       # why it works for the audience
      product_ids: list[str]           # Catalog Products featured (0..n)
      offer_id: str | None             # an active Offer this post promotes
      suggested_asset_ids: list[str]   # 1–3 candidates; for a Reel, reel-suitable videos only
  class WeeklyPlan(BaseModel):
      items: list[PlanItem]
      whatsapp_text: str               # numbered list for plan_preview, ≤ 900 chars
  ```

- Rules: rotate pillars, don't repeat a product two posts in a row, promote an active Offer at most once per week unless asked, only reference assets, Products and Offers that exist, respect `constraints`. At most **one Reel** per weekly plan unless the Owner asks for more, and only when a `reel_suitable` video exists (Could); otherwise every item is `image`. Never put a price or discount in `idea` that isn't in a Product or Offer. Commercial dates may be used only when they fall in the plan week and come from the `commercial_dates` list passed in the input (a small static list per country, so the model never guesses dates; built so far as `app/conversation/commercial_dates.py`, which also puts the next 45 days' dates in the orchestrator's `<upcoming_dates>` block; the Content Strategist input is not built).
- **Ideas mode (Should, F3.5):** for "no sé qué subir, ¿se te ocurre algo?". Same input without `week_start`/`posts_count`, plus the Owner's request text. Output `PostIdeas = {ideas: list[PostIdea]}` with exactly 3 items; `PostIdea` is a `PlanItem` without `scheduled_for`. Same rules as the plan; each idea must be doable with existing photos (its `suggested_asset_ids` non-empty) or say which photo the Owner should send. Called synchronously by the `suggest_ideas` tool (effort `low`), not as a job.

### Copywriter

**Purpose:** write the caption. Image Posts carry no text ([ADR 0018](../decisions/0018-ai-image-generation-service.md)), so there is no on-image copy; on a carousel the Copywriter also writes the text of each slide, the only text allowed on it ([ADR 0022](../decisions/0022-carousels-in-mvp.md)).

- Input: Brand Brain, brief (plan item or ad-hoc request text), `owner_words` (the Owner's own messages about this post, verbatim: the request, the answer to the bot's question), `format` (`image` | `reel` | `carousel`), `slide_count` (carousel: the Owner's number, or none), the Products and Offer the brief references (from `<catalog>` / `<offers>`), the analyses of the photos the Owner sent with the request (if any), platform (`instagram`), optional `previous` copy + `feedback` (revise mode). For a Reel, also the video's `VideoAnalysis.description` so the caption matches what is on screen.
- Output:

  ```python
  class PostCopy(BaseModel):
      title: str                       # internal title, ≤ 40 chars
      caption: str                     # 150–900 chars, Instagram-ready, line breaks allowed
      cta: str                         # included at the end of the caption too
      hashtags: list[str]              # 3–5; code keeps at most 5: '#' + one word, no case-insensitive duplicates
  ```

- Rules: voice from the Brand Brain; first line must hook (≤ 80 chars); no invented facts (prices, discounts, dates only if in a referenced Product or Offer, or in an ad-hoc brief from the Owner); respect emoji policy; Rioplatense *vos*; never mention AI. Keep the angle and the concrete details the Owner asked for in `owner_words` ("que se luzca la madera", "que se note que es a medida", "sin nombrar al cliente"); the caption's voice still comes from the Brand Brain, not from how the Owner writes in the chat. In revise mode, apply the feedback literally and change as little else as possible.
- **Built today (`PostDrafter`, `app/posts/drafts.py`):** the request also carries the Catalog Products linked to the Post's photos (by the Owner in the wizard or by the Asset Analyst), each once, archived ones left out: name, description and price, as a `tagged` `<products>` block. Every way a Post is written gets them: photos as they are, a design and a caption-only change. A photo not yet stored as a Brand asset (a WhatsApp photo still being analysed) has none. Product claims (materials, finishes, dimensions, origin, "hecho a mano", warranty, shipping and delivery times) need a source in the brief, the `<products>` or the Owner notes, in the caption and in the slide text; without one the drafter describes what the photo shows. A Product's price is written only when the brief or an Owner note calls for a price.
- Reel variant (Could): same `PostCopy` model, but the caption is shorter (80–400 chars) and its first line is the hook, because Instagram truncates Reel captions early.
- **Carousel mode (Must, F4.9, [ADR 0022](../decisions/0022-carousels-in-mvp.md)):** output `CarouselCopy` (`app/carousel/schemas.py`):

  ```python
  SlideRole = Literal["cover", "content", "cta"]
  class SlideCopy(BaseModel):
      role: SlideRole
      headline: str            # ≤ 6 words
      body: str | None = None  # ≤ 20 words
      kicker: str | None = None  # 1–2 word label above the headline (ADR 0029)
  class CarouselCopy(BaseModel):          # Copywriter, carousel mode
      caption: str
      hashtags: list[str]
      slides: list[SlideCopy]  # 3–5 by default, the Owner's number up to 10; slides[0].role == "cover"
  ```

  Same voice and fact rules as the caption: a price, discount or date goes on a slide only when it comes from a referenced Product, an Offer or `owner_words`. The slide text is set by the renderer's templates over the photo ([ADR 0029](../decisions/0029-designed-slides-ai-scene-code-layout.md)), so it is exact, but it must stay short to fit the layout.

### Art Director

**Purpose:** decide what the image shows and how it looks. It doesn't draw and doesn't compose: it picks the reference photos and writes the prompt; a third-party image service generates the variations ([ADR 0018](../decisions/0018-ai-image-generation-service.md), provider in [ADR 0019](../decisions/0019-image-provider-gemini.md)).

- Input: Brand Brain (visual identity: palette, `photo_style`; voice; `constraints`), the brief and `owner_words`, `PostCopy` (for the angle; none of it goes on the image), candidate photos (IDs + analyses + **the images themselves**, as URLs), trend notes (optional; from the latest [Niche Report](#niche-analyst), [ADR 0025](../decisions/0025-weekly-niche-report.md)), optional feedback + previous brief (revise mode), optional `force_asset_id`.
- Candidates: when the Owner sent photos with the request (`posts.candidate_asset_ids`), those photos are the preferred references; whether the Business's photo library also complements them is not decided ([open questions](../open-questions.md#post-images-generated-by-ai-adr-0018)). With no photos in the request, the best matches from the library (by the brief, `best_for` and `quality`).
- Output (`ImageBrief`):

  ```python
  class ImageBrief(BaseModel):
      reference_asset_ids: list[str]   # 1–10 photos of the real product (Gemini takes up to 10 object references)
      prompt: str                      # English instructions for the image model: scene, composition, light, palette, mood
      style_notes: str                 # short Spanish summary for the Owner and the revision loop
  ```

- **Prompt rules** (in the system prompt, and appended in code to every `prompt` so they can't be dropped):
  - Show the real product from the reference photos; keep its shape, color, material and proportions. Change the scene, light and styling, never the product.
  - **No text of any kind** in the image (image Posts): no headlines, prices, discounts, offers, dates, slogans or watermarks. Prices and offers only appear in the caption, and only when they come from a Product, an Offer or the Owner's words. This holds for carousel slides too: their text is set by the templates, not drawn by the model ([ADR 0029](../decisions/0029-designed-slides-ai-scene-code-layout.md)).
  - **No logos:** don't draw, invent or alter a logo. When the Owner asks for their real logo, code adds the uploaded file: stamped in the corner of photos posted as they are ([ADR 0027](../decisions/0027-owner-logo-stamped-in-code.md)), or placed in the template's brand mark on designed slides ([ADR 0029](../decisions/0029-designed-slides-ai-scene-code-layout.md)).
  - Use the Brand Brain palette and `photo_style`; respect `constraints` (e.g. "sin mostrar caras").
  - Trend notes may change the scene or styling, never the facts.
- **Post-validation (code):** reference ids belong to the business and are not archived; when the Owner sent photos, they are among the references (interim default: only those photos, until the open question on the library is settled); 1–10 references; the fixed rules are present. On violation, retry once with the error list appended; if it fails again, fall back to the candidate photos with a plain prompt built from the brief and `photo_style`.
- The generated variations are not checked by an LLM before the Owner sees them: the Owner picks one and approves it ([ADR 0007](../decisions/0007-approve-every-post.md)), and nothing is published without that Approval.
- **Carousel mode (Must, F4.9, [ADR 0022](../decisions/0022-carousels-in-mvp.md)):** input adds the `CarouselCopy`. The Art Director picks the template family, writes the photographic style and the scene of each slide, and sets each slide's layout knobs, following the design rules in `app/posts/prompts/design.md`. It never sets text size, position or fonts: the templates do ([ADR 0029](../decisions/0029-designed-slides-ai-scene-code-layout.md), [ADR 0035](../decisions/0035-art-director-design-rules-and-design-critic.md)). Output `CarouselBrief` (`app/carousel/schemas.py`):

  ```python
  class SlideScene(BaseModel):
      index: int               # 1-based
      scene_prompt: str        # English: what this slide shows (scene, composition); no text
      layout: Layout           # one of the family's layouts, or "auto" (the family picks per role)
      emphasis: Emphasis       # standard | statement (a short hook set bigger)
      focus: Focus             # where the product sits in the photo, for the template's crop
      surface: Surface         # auto | paper | brand | dark: the background of the text area
  class CarouselBrief(BaseModel):         # Art Director, carousel mode
      reference_asset_ids: list[str]   # 1–10
      family: TemplateFamily           # editorial | numbers | panorama | minimal | notes | scrapbook (ADR 0035)
      style_prompt: str                # English: shared photographic style (light, palette hex, props); no typography
      slides: list[SlideScene]         # one per CarouselCopy slide, same order
      style_notes: str                 # short Spanish summary for the Owner
  ```

  Code builds each slide's prompt with `app/carousel/prompts.py:build_slide_prompt(brief, copy, index, *, anchored: bool)`: the shared style, the slide's scene, the framing its template needs (where the photo sits and what must stay calm for the text) and the fixed rules (keep the product unchanged, no text, numbers or logos of any kind). `anchored` adds that the attached photo (the cover) sets the light and palette. A `panorama` of two or more slides is one prompt instead (`build_panorama_prompt`): the scenes as panels from left to right, generated once at a wide ratio and 4K and sliced. Post-validation adds: one scene per slide, indexes 1..n in order; a `panorama` becomes `editorial` when each slide must show its own photo or there is one slide.
- **Reel mode (Could):** input is the copy plus up to 3 candidate videos (each as metadata + its keyframes with offsets + `VideoAnalysis`). No image generation: the video is published as the Owner shot it. Output:

  ```python
  class ReelSpec(BaseModel):
      video_asset_id: str
      cover_offset_ms: int             # one of the keyframe offsets; defaults to VideoAnalysis.cover_offset_ms
  ```

  Post-validation (code): the video belongs to the business, is not archived, is `reel_suitable`, and `0 ≤ cover_offset_ms ≤ duration_ms`. On violation, retry once; then fall back to the first suggested video and its analyzed cover.

### Design Critic

**Purpose:** catch what a professional would not send before the Owner sees a designed carousel ([ADR 0035](../decisions/0035-art-director-design-rules-and-design-critic.md)).

- Input: each rendered slide at 540 × 675, and per slide its family, role, the layout the template drew, its knobs, its words, the family's layouts and the renderer's `x-render-report` (fitted sizes, clamped slots, text contrast, shade, busy photo).
- Output (`DesignReview`, `app/posts/critic.py`): per slide `ok` or `fix`, with the problems seen and the fix as plain strings (`keep` or a value): `layout`, `focus`, `emphasis`, `surface`, or `new_scene` with a `scene_note`. Code accepts only values the family has, at most two new scenes, and never a new scene for a panorama.
- One round: the fixes are applied, broken scenes are generated again from their own photos, and the carousel is rendered once more without a second review. An `LLMError` sends the post as rendered.
- Runs only with `RENDERER=takumi` (the mock draws no text) and `DESIGN_CRITIC=true`. Its model is `DESIGN_CRITIC_MODEL` (default `GEMINI_CHAT_MODEL`, or a Claude model through `ClaudeStructured`). The Art Director's design calls take `ART_DIRECTOR_MODEL` the same way.

### Niche Analyst

**Purpose:** tell the Agency what is working in a niche this week, once for every Business in it (Should, F3.6, [ADR 0025](../decisions/0025-weekly-niche-report.md)). Sources compared in [research/niche-trend-sources.md](../research/niche-trend-sources.md); first niche: [research/furniture-decor-uruguay.md](../research/furniture-decor-uruguay.md).

- Input: the niche only: its description, location, reference websites and search themes (a static list per niche in `app/agents/data/`), and today's date. No Business, Brand Brain or Owner-named websites: the report is the same for every Business in the niche, and each Business's angle comes downstream, where its Brand Brain is. `post_idea` is an idea for any business in the niche. Which niche a Business is in: `niche_of` in `app/jobs/niche.py`, which for now maps every Business to `curated-wood-furniture-uy` (nothing records a Business's niche yet).
- Code: `app/agents/niche_analyst.py`, prompt in `app/agents/prompts/niche_analyst.md`, niches in `app/agents/data/niches.py` (first: `curated-wood-furniture-uy`, from [research/furniture-decor-uruguay.md](../research/furniture-decor-uruguay.md#search-themes-for-the-niche-analyst)).
- Call: one Gemini interaction through `app/llm/client.py` (`grounded`, thinking `medium`) with the built-in `url_context` (reads the reference websites named in the prompt, up to 20 URLs) and `google_search` tools ([URL context docs](https://ai.google.dev/gemini-api/docs/url-context)).
- Sources: the model writes `source_urls`, and code keeps a link only when it checks out: a page the tools returned (URL context results, URL citations), a page of a reference website, or a Google Search result. Search results come back as `vertexaisearch.cloud.google.com/grounding-api-redirect/...` links; code follows each redirect once (no page fetch) and stores the real page URL, and drops the link when it doesn't resolve (it expires and names nothing). An insight left with no source is dropped; fewer than 3 sourced insights raise `LLMError`.
- Output (`NicheReport`):

  ```python
  class NicheInsight(BaseModel):
      kind: Literal["theme", "format", "hook", "visual"]
      insight: str                 # Spanish, one or two sentences
      post_idea: str | None        # how a business in the niche could use it (the model writes "" for none)
      source_urls: list[str]       # at least one, checked in code (see Sources)

  class NicheReport(BaseModel):
      week_start: date
      summary: str                 # Spanish, 3–5 lines, for the chat (F3.7)
      insights: list[NicheInsight] # 3–8
  ```

- Rules: describe what the stores and articles do, never how well it performs unless a cited source measures it (the hands-on run got "tasa altísima de retención" from a store's website); never copy a reference store's photos, product names or copy; no prices, discounts or dates in `post_idea` (commercial dates come from the Content Strategist's static list): code also drops a `post_idea` with `$`, `%`, "precio", "descuento", "oferta", "cuotas" or a day and month; drop an insight with no source.
- Weekly run: the `generate_niche_report` job (`app/jobs/niche.py`) writes one `niche_reports` row per niche and week (Monday, in the niche's timezone), upserted so a retry replaces it. No cron: the job runner runs a check at start and every 15 minutes that queues the job for each niche with an `active` Business and no report this week, at most 2 attempts per niche per week (failed ones included, since each runs billed searches). Silent: no message to any Owner.
- Downstream: the latest report of the Business's niche gives the **trend notes** of the Content Strategist, Copywriter and Art Director (`visual` insights shape the Art Director's image and carousel prompts). Trend notes change angle, format and styling, never facts. `trend_notes(report)` renders them as one line per insight (`- [kind] insight Idea: post_idea`). The `PostDrafter` (the Copywriter and Art Director stand-in of T56) and the orchestrator's context read them per Business on every post and turn, through `Knowledge` (`app/knowledge`); a database failure leaves them out rather than failing the post. Without a database, `uv run python -m app.agents.niche_cli --niche ... --out ...` writes a report to a file and `NICHE_REPORT_PATH` feeds it to every sender.

### Feedback Classifier

Should (revisions, F4.4). Not built: for now the orchestrator itself picks the target when it calls `revise_post` (`part = caption | images`, [ADR 0030](../decisions/0030-orchestrator-memory-and-context.md)).

- Input: feedback text, post `format`, current copy, current image brief summary (`style_notes`, image Posts) or current video + cover summary (Reel).
- Output: `{"target": ..., "instruction": str}` (instruction = normalized, explicit version of the feedback, e.g. "Acortar el caption a 2 líneas y mencionar envío gratis en Montevideo").
  - Image Post: `target` is `copy` | `image` | `both` (`image` regenerates the variations from a revised image brief).
  - Reel (Could): `target` is `copy` | `cover` (pick another frame of the same video) | `video` (swap to another reel-suitable video). We don't edit video, so "cortalo más corto" or "ponele música" maps to `copy` with an instruction that the Orchestrator turns into a short "eso todavía no lo puedo hacer" reply plus an offer to swap the video.

## Orchestrator

A manual function-calling loop on Gemini's Interactions API (ADR 0023 and `docs/research/gemini-api.md`, in PR #18): we need async, persistence and our own guards, so the model only proposes calls and our code runs them. It starts as `app/conversation/chat.py` (`ChatHandler`, text replies only; the loop now lives in `conversation/turns.py`) and gains tools with T56; `app/orchestrator/` takes over once the database exists (T19).

### Per-turn algorithm

```text
run_turn(business, inbound_text):
    context = build_context(business)        # brand summary, pending posts, awaiting state, recent photos, now
    steps = history + [user_input: inbound_text (+ pending-state note) + context]
    for step in range(MAX_STEPS = 5):
        interaction = llm.create(system_instruction=static_prompt + brand_block,
                                 tools=REGISTERED_TOOLS, input=steps, store=False)
        if status != "completed": stop                  # see "When a step fails" below
        append the model's steps (thought steps included) to steps
        if no function_call steps: break
        run every function_call (concurrently), append one function_result step per call (same call_id)
    reply = output_text of the last interaction
    if reply: channel.send_text(reply); store the turn's steps in the history
```

- **When a step fails** (an `LLMError`, a timeout, or still calling tools after `MAX_STEPS`): if no tool call had started an action (a call that returned an error doesn't count), the Owner gets `REPLY_FAILED` and the history is unchanged. If one had, the Owner gets that action's short message instead, the one that matters most first: `PUBLISHING` ("¡Dale, lo subo! ⏳") for `approve_post`, `POST_GENERATING` ("¡Dale! Lo armo ⏳") for `create_post`, `revise_post` or `create_video`, `NOTED` ("Anotado ✍️") for `remember`, `forget` or `update_brand`. The Owner's message, the tool calls and their results go into the history with a closing `[turn interrupted]` note quoting what the Owner was told, so the `[post ... sent]` or `[post ... published]` note that follows connects to the request (#193, audit AIQ-1).

- **The context block** ([below](#context-block-dynamic-after-the-cache-breakpoint)) rides on the current user step only and is not stored with it, so the system instruction and the stored history stay identical from turn to turn and Gemini's implicit caching can hit (T56).
- **Events for the Owner ([ADR 0026](../decisions/0026-owner-messages-from-the-orchestrator.md)).** Code never writes what the Owner reads: it emits a typed event from `app/conversation/events.py` (`PostSent`, `PostFailed`, `Published`, `PublishPending`, `PublishFailed`, `PhotosReceived`, `AudioUnclear`, `AudioTooLong`, `UnsupportedMedia`, `PhotoUnreadable`, `PhotoTooBig`, `StaleButton`, `BrandSummaryReady`, `JobFailed`, `BrandGenerating`, and with video generation on `VideoSent`, `VideoFailed`). Each has a `note()`, a `user_input` step in the existing `[...]` style (`[post <id> sent to the Owner]`, `[photos f1 f2 received, no text]`, ...) that carries what the model needs (ids, counts, max MB, the permalink). `PostMaker`, `PostPublisher` and `VideoMaker` get the entry point with each call (`create_post(sender, arguments, channel, notify)`, `approve(..., channel, notify)`), so `posts/` doesn't import the conversation package and no maker can exist without a way to tell the Owner.
  - **One entry point**, `Turns.notify(sender, event, channel)` (`conversation/turns.py`, exposed as `Conversation.notify`): it takes the sender's history lock, so it never interleaves with an Owner turn (if the Owner wrote meanwhile, their turn is answered first), then runs one orchestrator turn on the note. Callers that already hold the lock (the handler's own media cases, the photo batch) use the same turn without taking it again. The note and the reply go into the history, so the Owner's answer is read against both.
  - **No Owner words.** The turn's `Approval` is built empty in code (`approve_post` always returns `approval_not_explicit`, ADR 0007) and `create_post` returns `not_owner_request`. `TOOLS` are still passed, and the guards are the enforcement. The one exception is `PhotosReceived`: the Owner may have asked for a post before sending the photos, so `create_post` is allowed, the photo context (`<recent_photos>` and the unseen images) rides on the current step only, the keep-alive runs, and photos are marked seen only when the turn succeeds. Other events carry no photo context and no keep-alive. `PostSent` is skipped (note only) if the post is no longer `pending_approval` when the lock is acquired.
  - **Prompt.** `prompts/events.md` (included from `orchestrator.md` as "System events") lists which bracket prefixes are events (and that `[audio]`, `[foto ...]` are the Owner's words) and how to react to each.
  - **`Published`.** The permalink is data: if the reply doesn't contain it verbatim, code appends it. The stored model step keeps the model's own text; the note already carries the link.
  - **When the LLM call fails** (an `LLMError`, or no text after `MAX_STEPS`): `events.fallback(event)` returns the fixed text from `copy/messages_es.py` for every event but `PostSent` (the post already arrived, so nothing is sent); for `PhotosReceived` it is the old "¿Armo un post con estas fotos?". The history note records what the Owner was told (`The Owner was told: "..."`), so the next turn knows. `carousel_slide` (an image label) is not an event. `BrandSummaryReady`, `JobFailed` and `BrandGenerating` are verbatim events (`events.verbatim`): one `notify` call from a job or the onboarding API sends their fixed text with no model turn and records the note in the history, and any failure of the notify (the history, the send) reaches the caller. Every event goes out through `conversation/outbound.py`, which owns the buttons (`buttons(event)`), `WHATSAPP_BODY_MAX` and the text/buttons split. The `OnboardingGate` and the `PilotGate`'s `waitlist` reply (#186) are the paths that stay fixed text, by design (ADR 0026).
- **Voice notes** arrive as their transcript ([integrations.md](integrations.md#speech-to-text)). In the history and the current turn they are prefixed with `[audio]`, and the prompt says a transcript can mishear names, numbers and prices: before using a price, date or quantity heard in a voice note that looks off or ambiguous, confirm it as part of the one allowed question.
- The model's steps are stored and resent unchanged, `thought` steps included, because they carry the signatures Gemini needs on later turns (ADR 0023, PR #18). Only a completed turn enters the history.
- Tools are function declarations (`{"type": "function", "name", "description", "parameters"}`) with `additionalProperties: false` in every object. The model decides whether to call one; we never force a call.
- If the model returns text **and** a long-running tool, send the text (the acknowledgement) and let the job send the result.

### Memory and context (built, [ADR 0030](../decisions/0030-orchestrator-memory-and-context.md))

- **System prompt** = the static instructions, then `<business>`, `<brand_brain>`, `<brand_summary_sent>` (only once that summary reached the Owner, [#204](https://github.com/guidodinello/build101/issues/204)), `<catalog>`, `<owner_notes>`, `<trend_notes>` and `<conversation_summary>`: read by `Knowledge` (`app/knowledge`) and rendered by `app/conversation/context.py`. They change only when the data does, so the prefix still caches.
- **History** in `conversation_steps` (`DbHistory`), in memory without a database. Past about 40,000 estimated tokens the oldest whole turns are folded into `businesses.conversation_summary` by `conversation_summarizer` and deleted (`Compactor`, after the turn, under the sender's lock).
- **Thinking**: `medium` for the Owner's turns, `low` for event turns.
- **Out-of-band messages**: the brand summary job adds a `[brand summary sent]` note to the history.
- **Approval**: a bare "sí" / "dale" / "👍" approves the post the assistant's last message asked to publish, detected in code (`approval.publish_offer`, `is_yes`), and only when that message **ends** with the publish question (its last sentence) and it is the only question at the end: a question in the middle of a reply, followed by another sentence, or right after another question ("¿Te gusta? ¿Lo subo?") does not arm it ([#107](https://github.com/guidodinello/build101/issues/107), #193). Praise alone ("genial", "buenísimo", "perfecto", "excelente", "bárbaro", "bien", "está muy bien") is never a yes; next to one it is ("buenísimo, dale"). A publish question about later ("¿Te parece si lo subo mañana?") arms the yes as a request for later: it gets `scheduling_not_available`, the same answer as "subilo mañana", and publishes nothing ([#149](https://github.com/guidodinello/build101/issues/149)). While a Post is `revising`, "subilo", a bare yes, a yes reaction or a number naming it get `revision_in_progress`. From a Post's first image until the message about it they get `post_arriving`. After a Post that reached the Owner only in part, "subilo" or a "sí" gets `incomplete_post_sent` with the older pending Post in `pending`; the reply to that error is the one that may ask to publish the older Post, and only then does a "sí" approve it ([#214](https://github.com/guidodinello/build101/issues/214)). Its buttons still work.
- **Chat photos**: `PhotoKeeper` runs the Asset Analyst on each one, through `analyze_brand_photo` (`app/assets/analysis.py`, the same Catalog and analyst call the `analyze_asset` job uses), and, with the database, stores it as a Brand asset (`source = 'whatsapp'`) with the analyst's `asset_products` links. It runs in the chat process, not as a job, so the description reaches `<recent_photos>` from memory and the analysis works without a database. A photo the analyst rates `quality: low` (blurry, dark, badly framed) is tagged `[low quality]` right after its id in `<recent_photos>` and `<brand_photos>`, before any text the Owner wrote, so a caption can't forge or hide the tag; and the prompt tells the orchestrator to say so once and offer to wait for a better photo before building the post; nothing is blocked in code.

### When image generation runs

Image generation costs money and takes time (first paid run: a 3-slide carousel at 1K took 38 s and about $0.14, PR #19, recorded in [research/image-generation-providers.md](../research/image-generation-providers.md)), so it runs **only when the Owner asks for a post**, and the orchestrator model is what decides that:

1. The model sees each Owner message with the conversation so far and the registered tools. Most messages (a greeting, a question, small talk) get a text reply and nothing else.
2. When the Owner asks for a post or a carousel, in any words ("armame algo con esta mesa", "subí un carrusel de la promo"), the model calls `create_post`. If one detail would change the result, it asks its one allowed question first and calls `create_post` on the next turn ([Conversation rules](#conversation-rules)).
3. `create_post` checks its guards (below), then starts the generation job and returns `{post_id, job_id}` right away. The model's reply ("Dale, lo armo ⏳") goes out at once; the job sends the images when they're ready ([overview.md § Key design rules](overview.md#key-design-rules), rule 3).

Nothing else calls `ImageGenPort` from a conversation: no keyword match and no separate intent classifier. Keywords miss natural requests and fire on questions ("¿cuánto sale un post?"), and a classifier adds a call per message and can't see that "la veta" answers the question the bot just asked. The model already has the conversation, so the decision costs no extra call. The other paths into image generation are `redo_slides` and `revise_post`, which also start from a tool call on a Post the Owner is looking at.

The `create_post` description tells the model when to call it ("only when the Owner asks you to make a post or a carousel; never for greetings, questions or comments on an existing post"). If it fires too often in testing, tighten that description and add an example to `app/conversation/prompts/making_posts.md`; the guards keep a wrong call from spending money twice.

### When video generation runs

Only with `VIDEO_GEN_ENABLED` on ([ADR 0033](../decisions/0033-ai-generated-reels-veo.md)); a Veo clip is billed per second, so the same rule as images holds: it runs **only when the Owner asks**, and the model decides that from the conversation.

1. `build_video_gen(settings)` returns `None` with the flag off. Then no `VideoMaker` is built, `create_video` is not in the tool list, the prompt's `## Videos` section (`prompts/video.md`) is not appended, and a `create_video` call would be `unknown_tool`. The model cannot call what it cannot see.
2. With the flag on, "hacelo video" or "armame un reel con esto" → `create_video(post_id, direction?)`. The guards run in code: the Post exists and is still pending, it has a source photo, it is not a video already, no other video of the Owner is being made, and `MAX_VIDEOS_PER_DAY` (default 2, apart from designs) is not spent. The count is taken when the job starts and given back only for `VideoGenBlocked`, the one error Veo does not bill.
3. The job sends the Post's first source photo to `VideoGenPort.generate` **once** (a retry can bill a second clip) and stores a **new** Post with `video` set (`format == "reel"`), reusing the original's caption. The original Post is untouched, so the Owner can approve either or both.
4. `VideoSent` reaches the model as a note and its reply goes out as a buttons message with the clip as the header, with the same Aprobar / Cambiar / Descartar IDs as any Post. Approval stays the Owner's ([ADR 0007](../decisions/0007-approve-every-post.md)); publishing builds the Reel through `PostPublisher` and always sets `ai_generated` (Instagram's AI label).
5. `VideoFailed(reason)` (`blocked`, `rejected`, `unavailable`, `timeout`, `no_video`, `failed`) tells the Owner plainly, publishes nothing, and the original Post stays. The fallbacks are `VIDEO_FAILED` and `VIDEO_BLOCKED` in `copy/messages_es.py`.

`revise_post` on a video returns `video_post`: a caption-only remake would drop the clip, so another take is a new `create_video`.

### Conversation rules

From the second design pass ([../design/mockups/](../design/mockups/README.md), rows 1 and 1b). They live in the orchestrator prompt (`app/conversation/prompts/orchestrator.md` and the files it includes), with the guards in code.

- **Open chat after onboarding (Must, F1.10).** Once the Owner confirms the Brand Brain, the bot sends `ready_open_chat` ("¿En qué te puedo ayudar hoy?") and waits. Nothing proposes or generates a weekly plan unless the Owner asks for one.
- **A post from photos and a request (Must, F4.5).** The Owner sends one or more photos and asks for a post in their own words ("me llegó esta mesa ratona nueva, armame algo para subir"), or only writes the request. Photos the Owner just sent appear in `<recent_photos>`; the model passes them to `create_post` as `asset_ids`. One photo makes a single-image post; several make a carousel with one slide per photo (product decision, 2026-10-17).
- **Photos as they are, or a design (Must, 2026-10-17).** `create_post` takes a `style`: `photos` posts the Owner's photos cropped to 4:5 with a caption (no image generation); `design` makes new images from them with text on them. When the Owner hasn't said which, the bot's one question offers both, plus 3–5 numbered ideas for the post based on the photos (the orchestrator sees each photo once, attached to the turn it arrives in); the Owner's pick becomes the brief.
- **Delivery (2026-10-17).** The finished post arrives as its images in order, numbered "1/3", "2/3"… on a carousel, with the caption and hashtags as the first image's caption, so no separate text can arrive before the images (a text WhatsApp's 1024-character caption can't hold follows the images).
- **Caption limit (2026-10-24).** `post_text` keeps caption plus hashtags within Instagram's 2,200 characters (Graph API error 2207010 otherwise): an over-long caption is cut at a sentence or word boundary with "…" and the hashtags stay, so the Owner approves the text that is published.
- **At most one question (Must).** Before `create_post`, ask **one** short question only when the answer changes the result: the angle (novedad, promo, detrás de escena), a price or condition the Owner hasn't given, or what to highlight. Otherwise create right away and say so ("Dale, lo armo con la foto del detalle de la veta ⏳"). Never ask again what the Owner already answered, here or in their notes; missing details become a neutral choice.
- **Approve and publish by writing (Must, F5.6).** While a post is `pending_approval`, an explicit approval in text maps to the same handlers as the buttons: "subilo", "publicalo", "dale, subila" → `approve_post(next = "publish_now")`. Praise without an instruction ("me encanta", "está lindo") is not approval: the bot asks "¿Lo subo?". A bare "sí" or "dale" right after that question approves the post it asked about, when the question is the last sentence of the bot's message ([ADR 0030](../decisions/0030-orchestrator-memory-and-context.md)). An approval with a time ("subilo mañana a la tarde") → `approve_post(next = "schedule", when = ...)` (Should, F5.3); until scheduling exists the bot publishes only on an explicit "ahora". If more than one post is pending, the bot asks which one.
- **Match the Owner's style (Should, F1.9).** Replies mirror how the Owner writes: short and casual when they write two words ("subila" → "arriba ✅"), fuller when they write long messages. `<owner_style>` in the context block gives the hint. Post captions keep the Brand Brain voice regardless.
- **Carousels (Must, F4.9, [ADR 0022](../decisions/0022-carousels-in-mvp.md)).** "Armame un carrusel con estas fotos" → `create_post(format = "carousel", slide_count)`, with `slide_count` only when the Owner gave a number (up to 10). One carousel per request, no Variations. While its preview is pending, "cambiá la 3" or "la portada más clara" → `redo_slides(post_id, slides, feedback)`; approval works as for image Posts.
- **Ideas on request (Should, F3.5).** "¿Se te ocurre algo?" → `suggest_ideas`; the bot lists the 3 ideas as a short numbered message. When the Owner picks one ("la del taller, pero sin mostrar caras"), the model calls `create_post` with that idea as the brief and the Owner's extra instructions in it.

### Tools

| Tool | Priority | Input | Does | Returns |
|---|---|---|---|---|
| `create_post` | Must | `brief: str`, `asset_ids?: list[str]`, `format: "image" \| "carousel" = "image"` (`"reel"` Could), `slide_count: int \| None`, `with_logo?: bool` (the Owner's logo on every image, [ADR 0027](../decisions/0027-owner-logo-stamped-in-code.md)), `replaces?: post_id` (remaking a sent post), `scheduled_for?: datetime`, `offer_id?: str` | Create post row (`origin = "adhoc"`, `candidate_asset_ids = asset_ids`) + enqueue `generate_post`. `asset_ids` are photos the Owner sent (from `<recent_photos>`); they must belong to the business. `slide_count` only with `format = "carousel"`, at most 10, null lets the agents choose 3–5 ([ADR 0022](../decisions/0022-carousels-in-mvp.md)). `format = "reel"` (Could) requires a reel-suitable video, else returns `{"error": "no_reel_video"}`; `offer_id` is Could | `{post_id, job_id}` |
| `create_video` | Could (built, behind `VIDEO_GEN_ENABLED`) | `post_id: str`, `direction?: str` | Start a video from the Post's first source photo as a new Post next to it ([When video generation runs](#when-video-generation-runs)); registered only when the flag is on | `{post_id, status: "generating"}` or `{error}` (`unknown_post`, `post_not_pending`, `already_video`, `no_photos`, `generation_in_progress`, `video_daily_limit`) |
| `redo_slides` | Must | `post_id`, `slides: list[int]`, `feedback` | Carousel only, while `pending_approval`: enqueue `redo_slides` for those 1-based slides ([ADR 0022](../decisions/0022-carousels-in-mvp.md)) | `{job_id}` |
| `pick_variation` | Must | `post_id`, `n: int` | Choose variation `n` of the current revision: copy its image to the Post, clear `awaiting`, send `post_preview`. Only while the post is `pending_approval` with no variation picked | `{status}` |
| `approve_post` | Must | `post_id`, `next?: "ask" \| "publish_now" \| "schedule"`, `when?: datetime` | Same handler as the `[Aprobar]` button. `next = "ask"` (default) sends `publish_when`; `"publish_now"` approves and enqueues `publish_post(now)` in one step ("subilo"); `"schedule"` (Should) approves and schedules at `when`. Until T18 and T30, T57 registers only `publish_now` | `{status, job_id?}` |
| `publish_post` | Must (`now`), Should (datetime) | `post_id`, `when: "now" \| ISO datetime` | Guard: status must be `approved`; enqueue `publish_post` | `{job_id}` or error |
| `discard_post` | Must | `post_id` | Status → `discarded` | `{status}` |
| `list_posts` | Must | — (built without filters) | The Owner's posts and their status ("¿ya se subió?") | `{posts: [{post_id, status, format, style, sent_at, caption_start, permalink}]}` |
| `get_brand_summary` | Must | — | Not needed: the Brand Brain and its summary ride in the system prompt ([ADR 0030](../decisions/0030-orchestrator-memory-and-context.md)) | — |
| `remember` / `forget` | Must (built) | `note: str` / `note_id: str` | Keep or archive a standing preference or fact in `owner_notes`; the orchestrator and the post writer read them ([ADR 0030](../decisions/0030-orchestrator-memory-and-context.md)) | `{saved: id}` / `{forgotten: true}` |
| `cancel_pending` | Must | — | Clear `conversation_state.awaiting` | `{ok}` |
| `revise_post` | Should (built) | `post_id`, `change`, `part: "caption" \| "images"` | Remake a sent post from its previous version, changing only what was asked; `caption` keeps the images and generates nothing ([ADR 0030](../decisions/0030-orchestrator-memory-and-context.md)) | `{post_id, status: "generating"}` |
| `plan_week` | Should | `notes?: str`, `week_start?: date` | Enqueue `generate_plan`, only when the Owner asks for a plan | `{job_id, status: "started"}` |
| `suggest_ideas` | Should | `request: str` | Not built: the orchestrator writes ideas from the pillars and trend notes in its prompt. Planned: Content Strategist ideas mode (synchronous); stores the 3 ideas in `conversation_state.ideas` so "la 2" or "la del taller" can be resolved | `{ideas: [{n, title, idea, suggested_asset_ids}]}` |
| `niche_report` | Should | — | Return the latest Niche Report, or enqueue `generate_niche_report` when there is none from this week ([ADR 0025](../decisions/0025-weekly-niche-report.md)) | `{summary, insights}` or `{job_id, status: "started"}` |
| `send_dashboard_link` | Should | — | Create a `dashboard` magic link (7 days) and send it as a CTA URL button ("Abrí tu panel") | `{sent: true}` |
| `revise_plan` | Could | `plan_id`, `feedback` | Enqueue `generate_plan` (revise mode) | `{job_id}` |
| `update_brand` | Must (built) | `change: str` | Enqueue `generate_brand` revise mode; the new summary goes to the Owner to confirm. Also takes the correction after [Corregir algo] ([ADR 0030](../decisions/0030-orchestrator-memory-and-context.md)) | `{status: "revising"}` |
| `propose_palettes` | Could | `asset_id` | Palette proposals from one photo (F2.9, see [Brand Strategist](#brand-strategist)); the bot shows them as numbered swatches | `{palettes: [{name, colors}]}` |
| `save_brand_colors` | Could | `colors: list[str]`, `confirmed: bool` | Save owner-confirmed colors and create a new Brand Brain version (same confirm rule as `save_product`) | `{saved}` |
| `list_catalog` | Could | `query?: str` | Search active Products by name/category | `[{id, name, price, category}]` |
| `save_product` | Could | `product_id?: str`, `name`, `description?`, `price?`, `category?`, `confirmed: bool` | Create or update a Product. With `confirmed = false` it only returns the preview; the model must read it back to the Owner ("¿Lo guardo así?") and call again with `confirmed = true` after an explicit yes | `{product, saved}` |
| `save_offer` | Could | `offer_id?: str`, `kind: "pack" \| "promo"`, `title`, `conditions`, `price?`, `starts_on?`, `ends_on?`, `product_ids?`, `confirmed: bool` | Create or update an Offer. `confirmed = false` saves it as `draft` and returns the preview; `confirmed = true` (after the Owner's explicit yes) sets `status = 'active'`. Prices and conditions come only from the Owner's words | `{offer, status}` |

Tools that are not built yet are not registered, so the model can't call them; the system prompt only describes registered tools.

Guards are in the tool implementations, not in the prompt. `create_post` returns `{"error": "generation_in_progress"}` while another post or carousel of the same Business is still generating, `{"error": "daily_limit"}` once the Business has started `MAX_POSTS_PER_DAY` image generations today (in its timezone; a post of the Owner's photos as they are generates no image and doesn't count), `{"error": "unknown_asset"}` for an `asset_ids` entry that isn't one of that Business's photos, and `{"error": "no_logo"}` for `with_logo` when the Business has no ready, non-archived logo ([ADR 0027](../decisions/0027-owner-logo-stamped-in-code.md)); in each case nothing is generated and the model tells the Owner. `publish_post` returns `{"error": "post_not_approved"}` if the status is wrong, and the model must relay that. `approve_post` called from free text (not a button) is accepted only when the Owner's last message is an explicit approval of that post ([ADR 0007](../decisions/0007-approve-every-post.md)): the inbound handler marks the turn with `explicit_approval = true` when the message matches an approval phrase ("subilo", "publicalo", "dale, subila", "aprobado") and only one post is `pending_approval`, or the Owner named which one; otherwise the tool returns `{"error": "approval_not_explicit"}` and the bot asks. Turns with photos attached, or photos waiting unused, never approve ("subilas así" is a post request). The approval names the one post that may be published: a model passing another id gets the same error. With several pending posts the tool returns `{"error": "several_pending", "pending": [{n, post_id, format, caption_start}]}`, the bot relays the numbered list, and on the next turn only a number in the Owner's reply ("2", "la segunda", "el último") picks the post from the list that was shown, in code (a listed post that is no longer pending is not approved). Questions ("¿puedo subirlo?") and deferrals ("después", "cuando termine") are not approval. Also `unknown_post`, `revision_in_progress` (the Post's change is still being made: the bot says the new version is on its way, #193), `post_not_pending` (any status but `pending_approval`: the double-publish guard), `scheduling_not_available` (a time in the approval, until T30's Should part) and `need_ig`. A publish whose outcome stays unknown (`pending`, timeouts, 5xx) leaves the post `publish_pending` and is never reported as a failure. An image Post with several variations and none picked yet can't be approved: `approve_post` returns `{"error": "variation_not_picked"}` and the bot asks which one. `save_product`, `save_offer` and `save_brand_colors` never persist active data without `confirmed = true`, and the inbound handler rejects `confirmed = true` unless the Owner's last message is an explicit yes (button reply or affirmative text).

**Photos sent with a request.** WhatsApp delivers each photo as its own message, with the caption (if any) on one of them. The inbound handler starts `PhotoKeeper` on each photo in the background (it describes the photo and stores it as a Brand asset, `source = 'whatsapp'`; no `analyze_asset` job) and waits a short debounce (5 s after the last photo) before deciding: if any photo has a caption, or a text or a voice note (its transcript) arrives within the debounce, one orchestrator turn runs with all those photos in `<recent_photos>`; if not, the bot sends `photo_saved` once for the batch with its `[Sí, armalo]` button (Flow 9). The Art Director sees the images whether or not a description exists yet (`<recent_photos>` lists the photo without a description until it exists).

**Picking a variation.** When `generate_post` produced more than one variation, the post waits in `pending_approval` with `awaiting = variation_choice`; the Owner's pick (a button or a reply such as "la 2") goes to `pick_variation(post_id, n)`, which copies that variation to the Post and sends `post_preview`. Approval applies to the picked variation only. How the Owner picks, and how many variations there are, is not decided ([open questions](../open-questions.md#post-images-generated-by-ai-adr-0018); draft copy in [conversation-design.md](../product/conversation-design.md)).

### Context block (dynamic, after the cache breakpoint)

```text
<now>2026-10-20T14:32:00-03:00 (lunes)</now>
<awaiting>post_feedback for post 7f3c… ("Mesa Nórdica")</awaiting>
<pending_posts>
- 7f3c… "Mesa Nórdica" — pending_approval — mar 21 19:00
- 1a9e… "Promo sillas" — approved — sin fecha
</pending_posts>
<instagram_connected>true</instagram_connected>
<recent_photos>
- a91c… sent 16:20, caption "me llegó esta mesa ratona nueva 😍 armame algo para subir" — "Mesa ratona de roble, vista de frente"
- a92d… sent 16:20 — "Detalle de la veta de la madera"
</recent_photos>
<brand_photos>
- b1: Mesa nórdica: Mesa de roble en un living con luz natural
- b2: Detalle de la veta en el taller
</brand_photos>
<brand_logo>uploaded</brand_logo>
<owner_style>short (last 5 messages: median 6 words, casual)</owner_style>
<catalog_size>products: 23 · photos: 64 · videos: 7 (reel-suitable: 4)</catalog_size>
<active_offers>
- 5c21… promo "15% en sillas" — hasta dom 26
</active_offers>
<unannounced_results>
- 3b7d… "Taller por dentro" — published — https://www.instagram.com/p/…
</unannounced_results>
```

`<recent_photos>` lists photos the Owner sent in the last 30 minutes that no post uses yet, with their caption and the Asset Analyst's description once it exists ("analizando…" before). `<brand_photos>` lists the photos uploaded in the wizard (ready, not archived) with ids `b1`, `b2`… in upload order, the Product the Owner linked each one to and the Asset Analyst's description; `create_post` takes these ids like the chat's. Until T19 the chat loads them each turn through `BrandLibrary` (`app/conversation/library.py`), which keeps each agents' copy in memory after the first download. `<brand_logo>uploaded</brand_logo>` appears only when the Business has a ready, non-archived logo (loaded the same way, in its original upload), so the model knows `with_logo` can work ([ADR 0027](../decisions/0027-owner-logo-stamped-in-code.md)). `<owner_style>` (Should, F1.9) is computed in code from the Owner's last 5 messages. `<catalog_size>` and `<active_offers>` appear only once the Could Catalog and Offer features exist.

`<unannounced_results>` lists scheduled posts whose `published` / `publish_failed` notification WhatsApp rejected (outside the 24-hour window, see [integrations.md](integrations.md#receiving)). The orchestrator mentions them in its next reply; the inbound handler then clears them.

## Job pipelines

| Job | Priority | Steps | Sends to owner |
|---|---|---|---|
| `analyze_asset(asset_id)` | Must (photo, logo), Could (video) | Photo/logo: Asset Analyst → save analysis (+ Pillow palette for logos) → (Could) write analyst `asset_products`. Video: Frame Extractor (ffprobe + keyframes) → Asset Analyst (video mode) → save `VideoAnalysis`, `duration_ms`, `width`, `height` → write analyst `asset_products` → save best frames as derived photo assets and enqueue `analyze_asset` for each | nothing (WhatsApp photos without a request: `photo_saved`, sent by the inbound handler after the debounce) |
| `generate_brand(business_id, correction?)` | Must (create), Could (correction) | wait (≤ 60 s) for pending `import_instagram` and `analyze_asset` → Brand Strategist → save new version | `brand_summary` (onboarding/correction) |
| `generate_post(post_id)` | Must (image, carousel), Could (Reel) | Image: wait for the candidate photos' analyses (≤ 30 s) → Copywriter → Art Director → validate → Image generator (the variations in parallel) → resize to 1080×1350 → upload → save `post_variations`. Carousel (`posts.format = 'carousel'`): wait for the photo analyses → Copywriter (carousel mode) → Art Director (carousel mode) → validate → `CarouselGenerator.generate` (cover first, the rest in parallel anchored on it, each text-checked) → upload → save `post_slides`. Reel: Copywriter (Reel variant) → Art Director (Reel mode) → validate → save `video_asset_id` + `cover_offset_ms` + cover JPEG (the keyframe at that offset) | several variations: `post_variations` (each image, numbered), then `post_preview` once the Owner picks; one variation: `post_preview` directly; Reel: `reel_preview` (video header when the preview transcode fits WhatsApp's 16 MB) or `reel_preview_link` (cover + dashboard link), see [integrations.md](integrations.md); carousel: the slides in order, captioned "1/5", "2/5"…, then `carousel_preview` |
| `publish_post(post_id, when)` | Must (now), Should (scheduled) | guard → Publisher (now / schedule; image, carousel or Reel by `posts.format`) → save external id + permalink | `published` / `scheduled` / `publish_failed` |
| `redo_slides(post_id, slides, feedback)` | Must (carousel) | (Copywriter, when the feedback changes the words of those slides) → Art Director (carousel mode, new scenes for those slides) → `CarouselGenerator.redo` (a redone slide anchors on the current cover; a redone cover anchors on slide 2) → upload → bump `posts.revision`, save the new rows and copy the unchanged ones to the new revision | the redone slides, numbered, then `carousel_preview` |
| `generate_plan(business_id, notes?, plan_id?)` | Should | Content Strategist → save plan + items | `plan_preview` |
| `generate_niche_report(niche_id)` | Should | Niche Analyst (grounded search) → upsert the niche's `niche_reports` row for the week. `business_id` is null. Queued by the runner's catch-up check (at start and every 15 min) for each niche with an `active` Business and no report this week, at most 2 attempts per niche per week; later from the `niche_report` tool | weekly run: nothing; on request: the report's `summary` (LLM text, Rioplatense Spanish) |
| `revise_post(post_id, feedback)` | Should | Feedback Classifier → (Copywriter) → (Art Director → Image generator, image only) → save revision | `post_preview`, or `post_variations` first when the image was regenerated |
| `import_instagram(business_id)` | Should (F2.8, [ADR 0028](../decisions/0028-read-instagram-with-our-meta-app.md)) | Queued by the Instagram callback. Read the connected account's profile and up to 100 posts ([integrations.md](integrations.md#reading-the-owners-instagram-adr-0028)) → save them in `onboarding_data["instagram"]` → download up to 24 of the newest images not imported yet (photos, carousel slides, video covers) → store as Brand assets (`source = 'instagram'`, `external_id`) → enqueue `analyze_asset` for each. No connected account: does nothing | nothing |

Posts from an approved plan are generated **sequentially** in plan order, so previews arrive in order and we stay under rate limits.

## Quality checks (cheap, deterministic)

Run after every agent call, before saving:

- Caption length 150–900 chars for images, 80–400 for Reels; hashtags 3–5, no duplicates.
- Carousels: 3–10 slides (the Owner's number when given), `slides[0].role == "cover"`, headline ≤ 6 words, body ≤ 20 words; the price/discount rule below applies to slide text too.
- No phrase from `constraints` appears in the caption (case-insensitive substring).
- No price/discount numbers in copy unless they appear in a referenced Product or active Offer, or in the Owner's own ad-hoc brief (regex for `%`, `$`, `USD`, `UYU`).
- Referenced asset, Product and Offer IDs belong to the business and are not archived; a Reel's video is `reel_suitable`.

On failure: one retry with the violations listed; then accept and log a warning (demo shouldn't block).

**Enforced in code today** ([#194](https://github.com/guidodinello/build101/issues/194), `backend/app/posts/checks.py`), on every image Post, design and caption-only change, before the Owner sees it:

- **Hashtags**: each becomes `#` plus one word (letters, digits, `_`), number-only tags and case-insensitive repeats are dropped, and at most 5 are kept (Instagram's limit since December 2025). The drafter is asked for 3–5 and a first line with the Product and the place; the Brand Brain's `hashtags` are a pool.
- **Invented figures**: a price (`$`, `$U`, `U$S`, `US$`, pesos, dólares, USD, UYU), a percentage (`%`, "por ciento") or a date (`20/11`, "8 de diciembre") that no valid source states as the same kind of figure is removed with its sentence, from the caption and from each Slide's kicker, headline, body and checklist items. Valid sources: the brief, the Brand Brain (not its numeric settings, nor the brand summary, which repeats the onboarding promo), the Catalog Products' prices, the Owner notes, and on a remake the earlier brief and the Owner's change. Prices and percentages are compared by their digits, so "$4.900" matches "4900", and a bare number in a source backs either; a source "15%" never backs a "$15". A date is backed only by the same day and month, written either way ("5/11" or "5 de noviembre"). A headline can't be empty, so only the figure is cut from it, and the kicker or the business name stands in for a headline that was only a figure. When every caption sentence is removed, the Brand Brain's first CTA stands in (an empty caption without a Brand Brain), so the figure still doesn't go out. Each removal is logged at INFO with the field and a count, never the text.
- **Onboarding promo**: the wizard stores the date the Owner gave the promo (`preferences.current_offer_since`, kept while its text is unchanged). The Orchestrator's `<business>` shows it, and flags a promo older than 7 days, or one saved before the date was stored, so the Orchestrator asks the Owner whether it's still on before putting it in a brief.

Not enforced yet (AIQ-3 follow-ups): the `constraints` phrases, caption length, a retry listing the violations, and checking the brief's numbers against the Owner's own messages.
