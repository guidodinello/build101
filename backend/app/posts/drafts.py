import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from app.agents.schemas import BrandBrain
from app.carousel.schemas import (
    MAX_ITEMS,
    MAX_SLIDES,
    CarouselBrief,
    CarouselCopy,
    Emphasis,
    Focus,
    Layout,
    SlideCopy,
    SlideRole,
    SlideScene,
    Surface,
    TemplateFamily,
    family_layout,
)
from app.knowledge.base import CatalogItem
from app.llm.client import Content, StructuredModel, image_content, text_content
from app.posts.voseo import tuteo_forms
from app.prompts import tagged

from .checks import Figure, clean_hashtags, cut_unsourced, drop_unsourced, known_figures

logger = logging.getLogger(__name__)

AGENT = "post_drafter"
PROMPTS = Path(__file__).parent / "prompts"
SYSTEM_PROMPT = (PROMPTS / "draft.md").read_text() + "\n" + (PROMPTS / "design.md").read_text()
BRAND_FIELDS_NOT_FOR_POSTS = {"whatsapp_summary", "posting"}
# The renderer rejects longer slots (frontend/lib/post-render/spec.ts); the prompt asks for less
SLOT_LIMITS = {"kicker": 40, "headline": 120, "body": 320}
ITEM_LIMIT = 80


class PostCopy(BaseModel):
    caption: str
    hashtags: list[str]


class SlideDraft(BaseModel):
    role: SlideRole
    kicker: str
    headline: str
    body: str
    items: list[str] = Field(default_factory=list)
    scene_prompt: str
    layout: Layout = "auto"
    emphasis: Emphasis = "standard"
    focus: Focus = "center"
    surface: Surface = "auto"


class CarouselDraft(BaseModel):
    caption: str
    hashtags: list[str]
    family: TemplateFamily
    style_prompt: str
    style_notes: str
    slides: list[SlideDraft]


@dataclass(frozen=True, slots=True)
class PreviousPost:
    """The version the Owner saw, for a remake that changes only what they asked."""

    brief: str
    text: str  # caption + hashtags
    headlines: list[str]
    style_prompt: str | None
    change: str | None  # the Owner's change, when it isn't already in the new brief


def tuteo_note(forms: list[str], draft: BaseModel) -> str:
    """The rewrite request, with the first draft, so the model edits it instead of starting over."""
    return (
        f'Your draft below used tuteo ({", ".join(forms)}). Rewrite it with "vos" '
        "(tenés, querés, mirá, escribinos), changing nothing else: keep every other word, "
        "figure, product, hashtag and slide as it is.\n\n"
        + tagged("draft", draft.model_dump(mode="json"))
    )


class PostDrafter:
    """Brief + photos + Brand Brain → the post's copy, and for a design the generator's input.

    One structured call, a stand-in for the Copywriter and the Art Director (T13, T14).
    `trend_notes` come from the latest Niche Report of the Business's niche (ADR 0025).
    `designer` answers the design calls when set (ADR 0035), so the Art Director can run on
    another model than the captions.
    """

    def __init__(self, model: StructuredModel, designer: StructuredModel | None = None) -> None:
        self._model = model
        self._designer = designer or model

    async def _structured[T: BaseModel](
        self,
        model: StructuredModel,
        system: str,
        content: list[Content],
        schema: type[T],
        written: Callable[[T], list[str]],
    ) -> T:
        """One structured call; a draft in tuteo gets one rewrite with "vos", and a second miss is
        logged and sent on. The figure, hashtag and promo checks run on what this returns, so a
        rewrite passes them like any draft."""
        draft = await model.structured(AGENT, system, content, schema, "medium")
        forms = tuteo_forms(*written(draft))
        if not forms:
            return draft
        logger.warning("post draft in tuteo (%s), asking for one rewrite", ", ".join(forms))
        retried = await model.structured(
            AGENT, system, [*content, text_content(tuteo_note(forms, draft))], schema, "medium"
        )
        if left := tuteo_forms(*written(retried)):
            logger.warning("post draft still in tuteo (%s)", ", ".join(left))
        return retried

    async def copy(
        self,
        brief: str,
        photos: list[bytes],
        brand: BrandBrain | None = None,
        notes: list[str] | None = None,
        previous: PreviousPost | None = None,
        trend_notes: str | None = None,
        prices: list[str] | None = None,
        products: list[CatalogItem] | None = None,
        recent_captions: list[str] | None = None,
    ) -> PostCopy:
        request = (
            f"Write the caption for a post of {len(photos)} photo(s), posted as they are, "
            f"without a design.\n\nBrief: {brief}{revision_section(previous)}"
            f"{products_section(products)}{trend_section(trend_notes)}"
            f"{recent_section(recent_captions)}"
        )
        copy = await self._structured(
            self._model,
            system_prompt(brand, notes),
            request_content(request, photos),
            PostCopy,
            copy_text,
        )
        known = figure_sources(brief, brand, notes, prices, previous, products)
        return checked_copy(copy, known, brand)

    async def recaption(
        self,
        photos: list[bytes],
        previous: PreviousPost,
        brand: BrandBrain | None = None,
        notes: list[str] | None = None,
        prices: list[str] | None = None,
        products: list[CatalogItem] | None = None,
    ) -> PostCopy:
        """New caption and hashtags for a post whose images stay exactly as they are."""
        request = (
            "Rewrite only the caption and the hashtags of this post: its images stay exactly as "
            f"they are.\n\nBrief: {previous.brief}{revision_section(previous)}"
            f"{products_section(products)}"
        )
        copy = await self._structured(
            self._model,
            system_prompt(brand, notes),
            request_content(request, photos),
            PostCopy,
            copy_text,
        )
        known = figure_sources(previous.brief, brand, notes, prices, previous, products)
        return checked_copy(copy, known, brand)

    async def design(
        self,
        brief: str,
        photos: list[bytes],
        photo_ids: list[str],
        slide_count: int,
        brand: BrandBrain | None = None,
        notes: list[str] | None = None,
        previous: PreviousPost | None = None,
        trend_notes: str | None = None,
        prices: list[str] | None = None,
        products: list[CatalogItem] | None = None,
        recent_captions: list[str] | None = None,
    ) -> tuple[CarouselCopy, CarouselBrief]:
        one_per_photo = (
            " Each slide is built from its own photo, in order."
            if len(photos) == slide_count
            else ""
        )
        request = (
            f"A design of exactly {slide_count} slide(s) (4:5).{one_per_photo}\n\n"
            f"Brief: {brief}{revision_section(previous)}{products_section(products)}"
            f"{trend_section(trend_notes)}{recent_section(recent_captions)}"
        )
        draft = await self._structured(
            self._designer,
            system_prompt(brand, notes),
            request_content(request, photos),
            CarouselDraft,
            design_text,
        )
        known = figure_sources(brief, brand, notes, prices, previous, products)
        slides = [
            checked_slide(slide, known, brand) for slide in fit_slides(draft.slides, slide_count)
        ]
        family = draft.family
        if family == "panorama" and (one_per_photo or len(slides) == 1):
            logger.info("panorama doesn't fit this design, using editorial")
            family = "editorial"
        copy = CarouselCopy(
            caption=checked_caption(draft.caption, known, brand),
            hashtags=clean_hashtags(draft.hashtags),
            slides=[
                SlideCopy(
                    role=slide.role,
                    kicker=slide.kicker or None,
                    headline=slide.headline,
                    body=slide.body or None,
                    items=slide.items,
                )
                for slide in slides
            ],
        )
        carousel_brief = CarouselBrief(
            reference_asset_ids=photo_ids,
            family=family,
            style_prompt=draft.style_prompt,
            slides=[
                SlideScene(
                    index=n,
                    scene_prompt=slide.scene_prompt,
                    layout=family_layout(family, slide.layout),
                    emphasis=slide.emphasis,
                    focus=slide.focus,
                    surface=slide.surface,
                )
                for n, slide in enumerate(slides, start=1)
            ],
            style_notes=draft.style_notes,
        )
        return copy, carousel_brief


def copy_text(draft: PostCopy) -> list[str]:
    return [draft.caption, *draft.hashtags]


def design_text(draft: CarouselDraft) -> list[str]:
    slides = [
        text
        for slide in draft.slides
        for text in (slide.kicker, slide.headline, slide.body, *slide.items)
    ]
    return [draft.caption, *draft.hashtags, *slides]


def system_prompt(brand: BrandBrain | None, notes: list[str] | None = None) -> str:
    """The instructions, then the Business's Brand Brain (agents.md § Brand Brain) and the
    Owner's notes (ADR 0030).

    They go in the system prompt, not the request, so the prefix stays the same for every post
    of a Business and caches.
    """
    prompt = SYSTEM_PROMPT
    if brand is not None:
        data = brand.model_dump_json(exclude=BRAND_FIELDS_NOT_FOR_POSTS)
        prompt += f"\n<brand_brain>\n{data}\n</brand_brain>\n"
    if notes:
        listed = "\n".join(f"- {note}" for note in notes)
        prompt += f"\n<owner_notes>\n{listed}\n</owner_notes>\n"
    return prompt


def products_section(products: list[CatalogItem] | None) -> str:
    """The Catalog Products in the post's photos, escaped: the Owner typed them in the wizard."""
    if not products:
        return ""
    items = [
        {"name": item.name, "description": item.description, "price": item.price}
        for item in products
    ]
    return f"\n\n{tagged('products', items)}"


def figure_sources(
    brief: str,
    brand: BrandBrain | None,
    notes: list[str] | None,
    prices: list[str] | None,
    previous: PreviousPost | None,
    products: list[CatalogItem] | None = None,
) -> set[Figure]:
    """The numbers a Post may state: the brief, the Brand Brain, the Owner notes, the Catalog
    prices, the Catalog Products in the Post's photos (as the Owner typed them), and on a remake
    the earlier brief and the Owner's change."""
    sources = [brief, *(notes or []), *(prices or [])]
    for item in products or []:
        sources += [item.name, item.description, item.price or ""]
    if brand is not None:
        # Not its numbers that are no fact a Post could state, nor the summary, which repeats
        # the onboarding promo: the Orchestrator decides when that goes in a brief.
        sources.append(
            brand.model_dump_json(
                exclude={
                    "whatsapp_summary": True,
                    "posting": True,
                    "visual_identity": True,
                    "voice": {"formality", "humor"},
                }
            )
        )
    if previous is not None:
        sources += [previous.brief, previous.change or ""]
    return known_figures(sources)


def checked_caption(caption: str, known: set[Figure], brand: BrandBrain | None) -> str:
    """The caption without unsourced figures. When no sentence is left, the Brand Brain's first
    call to action stands in, so the figure still doesn't go out."""
    checked = drop_unsourced(caption, known, "caption")
    if checked or not caption.strip():
        return checked
    logger.info("every caption sentence had an unsourced figure: the brand's CTA stands in")
    return brand.ctas[0] if brand and brand.ctas else ""


def checked_copy(copy: PostCopy, known: set[Figure], brand: BrandBrain | None) -> PostCopy:
    return PostCopy(
        caption=checked_caption(copy.caption, known, brand),
        hashtags=clean_hashtags(copy.hashtags),
    )


def checked_slide(slide: SlideDraft, known: set[Figure], brand: BrandBrain | None) -> SlideDraft:
    """The slide's text without unsourced figures. The headline can't be empty, so only the
    figure is cut from it, and the kicker or the business name stands in for a bare figure."""
    kicker = drop_unsourced(slide.kicker, known, "slide kicker")
    headline = drop_unsourced(slide.headline, known, "slide headline") or cut_unsourced(
        slide.headline, known, "slide headline"
    )
    if not headline:
        headline = kicker or (brand.business_name if brand else "")
    items = [drop_unsourced(item, known, "slide item") for item in slide.items]
    return slide.model_copy(
        update={
            "kicker": kicker,
            "headline": headline,
            "body": drop_unsourced(slide.body, known, "slide body"),
            "items": [item for item in items if item],
        }
    )


def trend_section(trend_notes: str | None) -> str:
    """The niche's trend notes, one per line, escaped: they come from web pages (ADR 0025)."""
    if not trend_notes:
        return ""
    return f"\n\n{tagged('trend_notes', trend_notes.splitlines())}"


def recent_section(recent_captions: list[str] | None) -> str:
    """The Business's latest Posts' texts, escaped, so a new Post doesn't repeat their opening."""
    if not recent_captions:
        return ""
    return f"\n\n{tagged('recent_posts', recent_captions)}"


def revision_section(previous: PreviousPost | None) -> str:
    if previous is None:
        return ""
    lines = [f"Brief: {previous.brief}", f'Text: "{previous.text}"']
    if previous.headlines:
        lines.append(
            "Slide headlines: "
            + "; ".join(f'{n} "{h}"' for n, h in enumerate(previous.headlines, start=1))
        )
    if previous.style_prompt:
        lines.append(f"style_prompt: {previous.style_prompt}")
    change = (
        f'The Owner asked for this change: "{previous.change}".'
        if previous.change
        else "The brief above says what the Owner wants changed."
    )
    body = "\n".join(lines)
    return f"\n\n<previous_version>\n{body}\n</previous_version>\n{change}"


def request_content(request: str, photos: list[bytes]) -> list[Content]:
    return [text_content(request), *(image_content(photo, "image/jpeg") for photo in photos)]


def fit_slides(slides: list[SlideDraft], count: int) -> list[SlideDraft]:
    """Keep the requested number of slides (fewer if the model wrote fewer), cover first."""
    if not slides:
        raise ValueError("the design draft has no slides")
    if len(slides) != count:
        logger.warning("design draft has %d slides, %d requested", len(slides), count)
    fitted = [clip_slots(slide) for slide in slides[: min(count, MAX_SLIDES)]]
    fitted[0] = fitted[0].model_copy(update={"role": "cover"})
    return fitted


def js_length(text: str) -> int:
    """The length the renderer measures: JavaScript counts UTF-16 code units (an emoji is 2)."""
    return len(text.encode("utf-16-le")) // 2


def clip(text: str, limit: int) -> str:
    """At most `limit` UTF-16 code units, never half an emoji."""
    if js_length(text) <= limit:
        return text
    return text.encode("utf-16-le")[: limit * 2].decode("utf-16-le", errors="ignore").rstrip()


def clip_slots(slide: SlideDraft) -> SlideDraft:
    """Cut a slot the renderer would reject, rather than lose the whole post."""
    clipped: dict[str, object] = {
        field: clip(getattr(slide, field), limit)
        for field, limit in SLOT_LIMITS.items()
        if js_length(getattr(slide, field)) > limit
    }
    items = [clip(item, ITEM_LIMIT) for item in slide.items if item.strip()][:MAX_ITEMS]
    if items != slide.items:
        clipped["items"] = items
    if clipped:
        logger.warning("design draft slot(s) over the renderer's limit, cut: %s", sorted(clipped))
    return slide.model_copy(update=clipped)
