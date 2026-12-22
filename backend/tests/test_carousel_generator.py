import asyncio
import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import pytest

from app.carousel.generator import CarouselGenerator, GeneratedSlide, keep_generated
from app.carousel.prompts import ANCHOR_INSTRUCTION, BLOCKED_RETRY_NOTE, PANORAMA_FRAMING
from app.carousel.schemas import CarouselBrief, CarouselCopy
from app.imagegen.base import GeneratedImage, ImageGenBlocked, ImageGenUnavailable
from app.media.images import POST_SIZE, image_size
from tests.conftest import make_image

COLORS = ["red", "green", "blue", "yellow", "purple", "orange", "gray", "pink"]


@dataclass(slots=True)
class Call:
    prompt: str
    style_image: bytes | None
    aspect_ratio: str | None
    image_size: str | None


@dataclass(slots=True)
class FakeImageGen:
    failures: list[Exception] = field(default_factory=list)
    fail_calls: dict[int, Exception] = field(default_factory=dict)
    first_color: int = 0
    calls: list[Call] = field(default_factory=list)

    async def generate(
        self,
        prompt: str,
        reference_images: list[bytes],
        style_image: bytes | None = None,
        *,
        aspect_ratio: str | None = None,
        image_size: str | None = None,
    ) -> GeneratedImage:
        self.calls.append(Call(prompt, style_image, aspect_ratio, image_size))
        if self.failures:
            raise self.failures.pop(0)
        if len(self.calls) in self.fail_calls:
            raise self.fail_calls[len(self.calls)]
        await asyncio.sleep(0)
        color = COLORS[(self.first_color + len(self.calls)) % len(COLORS)]
        size = (8192, 2048) if aspect_ratio == "4:1" else (1856, 2304)
        return GeneratedImage(
            data=make_image(size, color=color, format="PNG"),
            mime="image/png",
            provider="fake",
            model="fake-1",
            usage={"output_tokens": 1680},
        )


REFERENCES = [make_image((2000, 1500))]


async def test_generate_makes_the_cover_first_then_anchors_every_other_slide_on_it(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    image_gen = FakeImageGen()

    slides = await CarouselGenerator(image_gen).generate(copy, brief, REFERENCES)

    assert [slide.index for slide in slides] == [1, 2, 3, 4]
    assert all(image_size(slide.image) == POST_SIZE for slide in slides)
    assert image_gen.calls[0].style_image is None
    assert ANCHOR_INSTRUCTION not in image_gen.calls[0].prompt
    assert all(call.style_image == slides[0].image for call in image_gen.calls[1:])
    assert all(ANCHOR_INSTRUCTION in call.prompt for call in image_gen.calls[1:])


async def test_generate_retries_a_blocked_slide_with_a_simpler_scene(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    image_gen = FakeImageGen(failures=[ImageGenBlocked("IMAGE_SAFETY")])

    slides = await CarouselGenerator(image_gen).generate(copy, brief, REFERENCES)

    assert slides[0].attempts == 2
    assert BLOCKED_RETRY_NOTE in slides[0].prompt


async def test_generate_fails_when_a_slide_is_blocked_twice(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    failures: list[Exception] = [ImageGenBlocked("IMAGE_SAFETY"), ImageGenBlocked("IMAGE_SAFETY")]

    with pytest.raises(ImageGenBlocked):
        await CarouselGenerator(FakeImageGen(failures=failures)).generate(copy, brief, REFERENCES)


async def test_generate_does_not_retry_when_the_provider_is_unavailable(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    image_gen = FakeImageGen(failures=[ImageGenUnavailable("503")])

    with pytest.raises(ImageGenUnavailable):
        await CarouselGenerator(image_gen).generate(copy, brief, REFERENCES)
    assert len(image_gen.calls) == 1


async def test_a_failed_slide_gets_one_more_try_anchored_on_the_cover(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    image_gen = FakeImageGen(fail_calls={3: ImageGenUnavailable("503")})
    attempts: Counter[int] = Counter()

    slides = await CarouselGenerator(image_gen).generate(copy, brief, REFERENCES, attempts=attempts)

    assert [slide.index for slide in slides] == [1, 2, 3, 4]
    assert attempts == {1: 1, 2: 1, 3: 2, 4: 1}
    assert slides[2].attempts == 2
    last = image_gen.calls[-1]
    assert last.style_image == slides[0].image
    assert "Photo 3 of 4" in last.prompt and last.prompt.endswith(BLOCKED_RETRY_NOTE)


async def test_a_slide_that_keeps_failing_is_left_out_and_the_rest_kept(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    blocked = ImageGenBlocked("IMAGE_SAFETY")
    # Calls: cover, 2, 3, slide 3 again with a simpler scene, 4, then slide 3's last try
    image_gen = FakeImageGen(fail_calls={3: blocked, 4: blocked, 6: blocked})
    attempts: Counter[int] = Counter()

    slides = await CarouselGenerator(image_gen).generate(copy, brief, REFERENCES, attempts=attempts)
    kept = keep_generated(copy, brief, slides, {1: [b"a"], 3: [b"c"], 4: [b"d"]})

    assert [slide.index for slide in slides] == [1, 2, 4]
    assert attempts == {1: 1, 2: 1, 3: 3, 4: 1}
    assert kept.missing == (3,)
    assert kept.copy.slides == [copy.slides[0], copy.slides[1], copy.slides[3]]
    assert [scene.index for scene in kept.brief.slides] == [1, 2, 3]
    assert kept.brief.slides[2].scene_prompt == brief.slides[3].scene_prompt
    assert [scene.index for scene in kept.scenes] == [1, 2, 3]
    assert kept.scenes[2].image == slides[2].image
    assert kept.slide_references == {1: [b"a"], 3: [b"d"]}


async def test_a_two_slide_carousel_fails_when_its_second_slide_does(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    copy = copy.model_copy(update={"slides": copy.slides[:2]})
    brief = brief.model_copy(update={"slides": brief.slides[:2]})
    failure = ImageGenUnavailable("503")
    image_gen = FakeImageGen(fail_calls={2: failure, 3: failure})

    with pytest.raises(ImageGenUnavailable):
        await CarouselGenerator(image_gen).generate(copy, brief, REFERENCES)

    assert len(image_gen.calls) == 3


async def test_a_failed_slide_is_not_tried_again_without_time_left(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    image_gen = FakeImageGen(fail_calls={3: ImageGenUnavailable("503")})
    now = asyncio.get_running_loop().time()

    slides = await CarouselGenerator(image_gen).generate(
        copy, brief, REFERENCES, last_try_by=now - 1
    )

    assert [slide.index for slide in slides] == [1, 2, 4]
    assert len(image_gen.calls) == 4


async def test_a_last_try_that_hangs_does_not_lose_the_finished_slides(
    carousel_spec: tuple[CarouselCopy, CarouselBrief], monkeypatch: pytest.MonkeyPatch
) -> None:
    class HangsAtTheEnd(FakeImageGen):
        async def generate(self, *args: Any, **kwargs: Any) -> GeneratedImage:
            if len(self.calls) == 4:
                await asyncio.Event().wait()
            return await FakeImageGen.generate(self, *args, **kwargs)

    copy, brief = carousel_spec
    monkeypatch.setattr("app.carousel.generator.LAST_TRY_S", 0.05)
    image_gen = HangsAtTheEnd(fail_calls={3: ImageGenUnavailable("503")})

    slides = await CarouselGenerator(image_gen).generate(copy, brief, REFERENCES)

    assert [slide.index for slide in slides] == [1, 2, 4]


async def test_generate_logs_the_finished_slides_when_an_unexpected_error_stops_it(
    carousel_spec: tuple[CarouselCopy, CarouselBrief], caplog: pytest.LogCaptureFixture
) -> None:
    copy, brief = carousel_spec
    image_gen = FakeImageGen(fail_calls={4: RuntimeError("bug")})

    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
        await CarouselGenerator(image_gen).generate(copy, brief, REFERENCES)

    assert len(image_gen.calls) == 4
    finished = [r.getMessage() for r in caplog.records if "finished before" in r.getMessage()]
    assert len(finished) == 3
    assert all("{'output_tokens': 1680}" in message for message in finished)


async def test_generate_rejects_a_brief_whose_scenes_do_not_match_the_copy(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    brief = brief.model_copy(update={"slides": brief.slides[:3]})

    with pytest.raises(ValueError, match="don't match"):
        await CarouselGenerator(FakeImageGen()).generate(copy, brief, REFERENCES)


async def generated_carousel(
    copy: CarouselCopy, brief: CarouselBrief
) -> tuple[list[GeneratedSlide], FakeImageGen]:
    slides = await CarouselGenerator(FakeImageGen()).generate(copy, brief, REFERENCES)
    return slides, FakeImageGen(first_color=len(slides))


async def test_redo_regenerates_only_the_asked_slides_anchored_on_the_cover(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    current, image_gen = await generated_carousel(copy, brief)

    redone = await CarouselGenerator(image_gen).redo(copy, brief, REFERENCES, current, [3])

    assert len(image_gen.calls) == 1
    assert image_gen.calls[0].style_image == current[0].image
    assert [slide.image for slide in redone[:2]] == [slide.image for slide in current[:2]]
    assert redone[2].image != current[2].image
    assert redone[3] == current[3]


async def test_redo_of_the_cover_anchors_on_slide_2_and_others_on_the_new_cover(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    current, image_gen = await generated_carousel(copy, brief)

    redone = await CarouselGenerator(image_gen).redo(copy, brief, REFERENCES, current, [4, 1])

    assert image_gen.calls[0].style_image == current[1].image
    assert image_gen.calls[1].style_image == redone[0].image
    assert redone[0].image != current[0].image


@pytest.mark.parametrize("indexes", [[], [0], [5]])
async def test_redo_rejects_slides_outside_the_carousel(
    carousel_spec: tuple[CarouselCopy, CarouselBrief], indexes: list[int]
) -> None:
    copy, brief = carousel_spec
    current, image_gen = await generated_carousel(copy, brief)

    with pytest.raises(ValueError, match="invalid slides to redo"):
        await CarouselGenerator(image_gen).redo(copy, brief, REFERENCES, current, indexes)


def as_panorama(brief: CarouselBrief) -> CarouselBrief:
    return brief.model_copy(update={"family": "panorama"})


async def test_a_panorama_is_one_wide_4k_scene_sliced_into_the_slides(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    image_gen = FakeImageGen()

    slides = await CarouselGenerator(image_gen).generate(copy, as_panorama(brief), REFERENCES)

    [call] = image_gen.calls
    assert (call.aspect_ratio, call.image_size, call.style_image) == ("4:1", "4K", None)
    assert PANORAMA_FRAMING.format(count=4) in call.prompt
    assert [slide.index for slide in slides] == [1, 2, 3, 4]
    assert all(image_size(slide.image) == POST_SIZE for slide in slides)
    assert slides[0].usage == {"output_tokens": 1680}
    assert all(slide.usage == {} for slide in slides[1:])


async def test_a_one_slide_panorama_is_an_ordinary_slide(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    copy = copy.model_copy(update={"slides": copy.slides[:1]})
    brief = as_panorama(brief).model_copy(update={"slides": brief.slides[:1]})
    image_gen = FakeImageGen()

    await CarouselGenerator(image_gen).generate(copy, brief, REFERENCES)

    assert image_gen.calls[0].aspect_ratio is None


async def test_redo_of_a_panorama_regenerates_the_whole_scene(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    copy, brief = carousel_spec
    brief = as_panorama(brief)
    current = await CarouselGenerator(FakeImageGen()).generate(copy, brief, REFERENCES)
    image_gen = FakeImageGen(first_color=3)

    redone = await CarouselGenerator(image_gen).redo(copy, brief, REFERENCES, current, [2])

    assert [call.aspect_ratio for call in image_gen.calls] == ["4:1"]
    assert all(new.image != old.image for new, old in zip(redone, current, strict=True))


async def test_a_corrupt_image_only_loses_its_own_slide(
    carousel_spec: tuple[CarouselCopy, CarouselBrief],
) -> None:
    class Corrupt(FakeImageGen):
        async def generate(self, prompt: str, *args: Any, **kwargs: Any) -> GeneratedImage:
            image = await FakeImageGen.generate(self, prompt, *args, **kwargs)
            broken = "Photo 3 of" in prompt
            return image.model_copy(update={"data": b"not an image"}) if broken else image

    copy, brief = carousel_spec
    attempts: Counter[int] = Counter()

    slides = await CarouselGenerator(Corrupt()).generate(copy, brief, REFERENCES, attempts=attempts)

    assert [slide.index for slide in slides] == [1, 2, 4]
    assert attempts[3] == 2
