import asyncio
import logging
from collections import Counter
from collections.abc import Coroutine, Iterable
from dataclasses import dataclass
from typing import Any

from PIL import Image
from pydantic import BaseModel

from app.imagegen.base import (
    GeneratedImage,
    ImageGenBlocked,
    ImageGenError,
    ImageGenNoImage,
    ImageGenPort,
)
from app.media.images import decode, prepare_reference, slice_panorama, to_post_image

from .prompts import BLOCKED_RETRY_NOTE, build_panorama_prompt, build_slide_prompt, panorama_ratio
from .schemas import MIN_SLIDES, CarouselBrief, CarouselCopy

logger = logging.getLogger(__name__)

COVER = 1
# A panorama spans several slides, so it is generated at 4K to keep each slice sharp (ADR 0029)
PANORAMA_IMAGE_SIZE = "4K"
# The extra try of a failed slide holds up the finished ones, so it gets less than a normal call
LAST_TRY_S = 45.0


class GeneratedSlide(BaseModel):
    """One slide's text-free scene; the renderer sets the design over it (ADR 0029)."""

    index: int
    image: bytes
    prompt: str
    provider: str
    model: str | None
    usage: dict[str, int]
    attempts: int


@dataclass(frozen=True, slots=True)
class KeptSlides:
    """A carousel without the slides that couldn't be made, numbered again from 1."""

    copy: CarouselCopy
    brief: CarouselBrief
    scenes: list[GeneratedSlide]
    slide_references: dict[int, list[bytes]] | None
    missing: tuple[int, ...]  # the slides left out, by their number in the original copy


class CarouselGenerator:
    def __init__(self, image_gen: ImageGenPort) -> None:
        self._image_gen = image_gen

    async def generate(
        self,
        copy: CarouselCopy,
        brief: CarouselBrief,
        references: list[bytes],
        slide_references: dict[int, list[bytes]] | None = None,
        *,
        attempts: Counter[int] | None = None,
        last_try_by: float | None = None,
    ) -> list[GeneratedSlide]:
        """The slides that could be made, in order: `keep_generated` closes the gaps.

        A slide that fails gets one more try once the others are done. It raises when the cover
        fails, or when fewer than `MIN_SLIDES` are left.

        `slide_references` overrides `references` for the slides it lists (1-based). A panorama is
        one wide scene from all the references, so it ignores `slide_references`.

        `attempts` counts each slide's image calls as they are made, also when this raises.
        `last_try_by`: the event loop time after which a failed slide is not tried again.
        """
        attempts = Counter() if attempts is None else attempts
        check_slides_match(copy, brief)
        prepared = await prepare_references(references)
        if is_panorama(copy, brief):
            return await self._panorama(copy, brief, prepared, attempts)
        per_slide = {
            index: await prepare_references(slide_refs)
            for index, slide_refs in (slide_references or {}).items()
        }
        cover = await self._slide(
            copy, brief, COVER, per_slide.get(COVER, prepared), None, attempts
        )
        indexes = range(COVER + 1, len(copy.slides) + 1)
        results = await asyncio.gather(
            *(
                self._slide(
                    copy, brief, index, per_slide.get(index, prepared), cover.image, attempts
                )
                for index in indexes
            ),
            return_exceptions=True,
        )
        made = [cover, *(result for result in results if isinstance(result, GeneratedSlide))]
        failures: dict[int, ImageGenError] = {}
        for index, result in zip(indexes, results, strict=True):
            match result:
                case GeneratedSlide():
                    pass
                case ImageGenError():
                    failures[index] = result
                case _:
                    log_finished(made)
                    raise result
        if not failures:
            return made
        last_tries = await asyncio.gather(
            *(
                self._last_try(
                    copy,
                    brief,
                    index,
                    per_slide.get(index, prepared),
                    cover.image,
                    attempts,
                    last_try_by,
                )
                for index in failures
            )
        )
        made = sorted(
            [*made, *(slide for slide in last_tries if slide)], key=lambda slide: slide.index
        )
        if len(made) < MIN_SLIDES:
            log_finished(made)
            raise next(iter(failures.values()))
        return made

    async def _last_try(
        self,
        copy: CarouselCopy,
        brief: CarouselBrief,
        index: int,
        references: list[bytes],
        cover: bytes,
        attempts: Counter[int],
        by: float | None,
    ) -> GeneratedSlide | None:
        """One more image call for a slide that failed, with the simpler scene; None if it fails
        too or there is no time left for it."""
        now = asyncio.get_running_loop().time()
        until = now + LAST_TRY_S if by is None else min(now + LAST_TRY_S, by)
        if until <= now:
            logger.warning("slide %d failed and there is no time to try it again", index)
            return None
        try:
            async with asyncio.timeout_at(until):
                return await self._slide(
                    copy, brief, index, references, cover, attempts, last_try=True
                )
        except (ImageGenError, TimeoutError) as exc:
            logger.warning(
                "slide %d couldn't be made after %d attempts: %r", index, attempts[index], exc
            )
            return None

    async def redo(
        self,
        copy: CarouselCopy,
        brief: CarouselBrief,
        references: list[bytes],
        current: list[GeneratedSlide],
        indexes: list[int],
        slide_references: dict[int, list[bytes]] | None = None,
    ) -> list[GeneratedSlide]:
        """A panorama is regenerated whole: one slice alone would break the seams.

        `slide_references` overrides `references` for the slides it lists, as in `generate`.
        """
        check_slides_match(copy, brief)
        check_redo_request(len(copy.slides), current, indexes)
        if is_panorama(copy, brief):
            return await self.generate(copy, brief, references)
        attempts: Counter[int] = Counter()
        prepared = await prepare_references(references)
        per_slide = {
            index: await prepare_references(slide_refs)
            for index, slide_refs in (slide_references or {}).items()
            if index in indexes
        }
        slides = {slide.index: slide for slide in current}

        if COVER in indexes:
            anchor = slides[COVER + 1].image if COVER + 1 in slides else None
            slides[COVER] = await self._slide(
                copy, brief, COVER, per_slide.get(COVER, prepared), anchor, attempts
            )

        redone = await gather_slides(
            self._slide(
                copy,
                brief,
                index,
                per_slide.get(index, prepared),
                slides[COVER].image,
                attempts,
            )
            for index in sorted(set(indexes) - {COVER})
        )
        slides.update((slide.index, slide) for slide in redone)
        return [slides[index] for index in sorted(slides)]

    async def _slide(
        self,
        copy: CarouselCopy,
        brief: CarouselBrief,
        index: int,
        references: list[bytes],
        style_image: bytes | None,
        attempts: Counter[int],
        *,
        last_try: bool = False,
    ) -> GeneratedSlide:
        prompt = build_slide_prompt(brief, copy, index, anchored=style_image is not None)
        if last_try:
            prompt = simpler(prompt)
            attempts[index] += 1
            generated = await self._image_gen.generate(prompt, references, style_image)
        else:
            generated, prompt = await self._generate(
                prompt, references, style_image, index, attempts
            )
        try:
            image = await decode(to_post_image, generated.data)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise ImageGenNoImage(f"the image can't be read: {exc}") from exc
        return GeneratedSlide(
            index=index,
            image=image,
            prompt=prompt,
            provider=generated.provider,
            model=generated.model,
            usage=generated.usage,
            attempts=attempts[index],
        )

    async def _panorama(
        self,
        copy: CarouselCopy,
        brief: CarouselBrief,
        references: list[bytes],
        attempts: Counter[int],
    ) -> list[GeneratedSlide]:
        count = len(copy.slides)
        # The one image call that covers all the slides counts as the cover's
        generated, prompt = await self._generate(
            build_panorama_prompt(brief, copy),
            references,
            None,
            COVER,
            attempts,
            aspect_ratio=panorama_ratio(count),
            image_size=PANORAMA_IMAGE_SIZE,
        )
        images = await decode(slice_panorama, generated.data, count)
        return [
            GeneratedSlide(
                index=index,
                image=image,
                prompt=prompt,
                provider=generated.provider,
                model=generated.model,
                usage=generated.usage if index == COVER else {},
                attempts=attempts[COVER],
            )
            for index, image in enumerate(images, start=1)
        ]

    async def _generate(
        self,
        prompt: str,
        references: list[bytes],
        style_image: bytes | None,
        index: int,
        attempts: Counter[int],
        **size: str,
    ) -> tuple[GeneratedImage, str]:
        attempts[index] += 1
        try:
            generated = await self._image_gen.generate(prompt, references, style_image, **size)
            return generated, prompt
        except (ImageGenBlocked, ImageGenNoImage) as exc:
            logger.warning("image generation failed (%s), retrying with a simpler scene", exc)
            prompt = simpler(prompt)
            attempts[index] += 1
            generated = await self._image_gen.generate(prompt, references, style_image, **size)
            return generated, prompt


def simpler(prompt: str) -> str:
    return f"{prompt}\n\n{BLOCKED_RETRY_NOTE}"


def keep_generated(
    copy: CarouselCopy,
    brief: CarouselBrief,
    scenes: list[GeneratedSlide],
    slide_references: dict[int, list[bytes]] | None = None,
) -> KeptSlides:
    """The carousel of the slides in `scenes`, everything numbered again to match."""
    kept = [slide.index for slide in scenes]
    missing = tuple(n for n in range(1, len(copy.slides) + 1) if n not in kept)
    if not missing:
        return KeptSlides(copy, brief, scenes, slide_references, missing)
    numbers = {old: new for new, old in enumerate(kept, start=1)}
    return KeptSlides(
        copy.model_copy(update={"slides": [copy.slides[old - 1] for old in kept]}),
        brief.model_copy(
            update={
                "slides": [
                    scene.model_copy(update={"index": numbers[scene.index]})
                    for scene in brief.slides
                    if scene.index in numbers
                ]
            }
        ),
        [slide.model_copy(update={"index": numbers[slide.index]}) for slide in scenes],
        slide_references
        and {numbers[old]: refs for old, refs in slide_references.items() if old in numbers},
        missing,
    )


def is_panorama(copy: CarouselCopy, brief: CarouselBrief) -> bool:
    return brief.family == "panorama" and len(copy.slides) > 1


def check_slides_match(copy: CarouselCopy, brief: CarouselBrief) -> None:
    expected = list(range(1, len(copy.slides) + 1))
    found = sorted(scene.index for scene in brief.slides)
    if found != expected:
        raise ValueError(f"carousel brief scenes {found} don't match the copy's slides {expected}")


def check_redo_request(slide_count: int, current: list[GeneratedSlide], indexes: list[int]) -> None:
    if sorted(slide.index for slide in current) != list(range(1, slide_count + 1)):
        raise ValueError(f"current slides don't cover slides 1..{slide_count}")
    if not indexes or any(not 1 <= index <= slide_count for index in indexes):
        raise ValueError(f"invalid slides to redo: {indexes} (carousel has {slide_count})")


async def prepare_references(references: list[bytes]) -> list[bytes]:
    return list(await asyncio.gather(*(decode(prepare_reference, data) for data in references)))


async def gather_slides(
    coroutines: Iterable[Coroutine[Any, Any, GeneratedSlide]],
) -> list[GeneratedSlide]:
    results = await asyncio.gather(*coroutines, return_exceptions=True)
    slides = [result for result in results if isinstance(result, GeneratedSlide)]
    failures = [result for result in results if isinstance(result, BaseException)]
    if not failures:
        return slides
    log_finished(slides)
    for failure in failures[1:]:
        logger.warning("another slide failed too: %r", failure)
    raise failures[0]


def log_finished(slides: list[GeneratedSlide]) -> None:
    for slide in slides:
        logger.info(
            "slide %d finished before the carousel failed: %d attempts, usage %s",
            slide.index,
            slide.attempts,
            slide.usage,
        )
