import pytest

from app.posts.drafts import CarouselDraft, PostCopy, PostDrafter
from app.posts.voseo import tuteo_forms
from tests.fakes import SequenceModel
from tests.test_post_drafter import carousel_draft, slide_draft


@pytest.mark.parametrize(
    "text",
    [
        "Tenés que verla: mirá cómo queda en tu living.",
        "Escribinos y coordinamos. ¿Querés una igual?",
        "Casas, mesas y sillas de roble",
        "Se ven increíbles en cualquier living",
        "Ella mira la mesa; tomas de corriente ocultas",
    ],
)
def test_voseo_and_shared_forms_are_not_tuteo(text: str) -> None:
    assert tuteo_forms(text) == []


def test_tuteo_forms_are_found_once_each() -> None:
    found = tuteo_forms("¿Tú quieres una? Puedes pasar, tú decidís.", "Pasá y haz tu pedido")

    assert found == ["tú", "quieres", "puedes", "haz"]


@pytest.mark.parametrize(
    ("text", "form"),
    [
        ("Ten cuidado con el roble", "ten"),
        ("Debes verla en persona", "debes"),
        ("¿Qué dices? Es la más linda", "dices"),
        ("Si vives en Montevideo, te la llevamos", "vives"),
        ("Si tenés dudas, dime", "dime"),
        ("Escríbenos por acá", "escríbenos"),
        ("Llámanos al 099", "llámanos"),
    ],
)
def test_common_tuteo_forms_are_found(text: str, form: str) -> None:
    assert tuteo_forms(text) == [form]


async def test_a_draft_in_tuteo_is_rewritten_once() -> None:
    model = SequenceModel(
        [
            PostCopy(caption="Si quieres una mesa, dime", hashtags=["#roble"]),
            PostCopy(caption="Si querés", hashtags=[]),
        ]
    )

    copy = await PostDrafter(model).copy("Mesa", [])

    assert copy.caption == "Si querés"
    assert len(model.contents) == 2
    rewrite = model.contents[1][-1]["text"]
    assert "quieres, dime" in rewrite
    # The first draft goes with it, so the model edits it instead of starting over.
    assert "<draft>" in rewrite
    assert "Si quieres una mesa, dime" in rewrite
    assert "#roble" in rewrite


async def test_a_draft_in_voseo_is_not_asked_again() -> None:
    model = SequenceModel([PostCopy(caption="Mirá esta mesa", hashtags=[])])

    await PostDrafter(model).copy("Mesa", [])

    assert len(model.contents) == 1


async def test_a_second_draft_in_tuteo_is_sent_on() -> None:
    tuteo = PostCopy(caption="Tienes que verla", hashtags=[])
    model = SequenceModel([tuteo, tuteo])

    copy = await PostDrafter(model).copy("Mesa", [])

    assert copy.caption == "Tienes que verla"
    assert len(model.contents) == 2


async def test_a_design_in_tuteo_is_rewritten_by_the_designer() -> None:
    model = SequenceModel([])
    tuteo: CarouselDraft = carousel_draft("editorial", [slide_draft(headline="Tienes que verla")])
    voseo: CarouselDraft = carousel_draft("editorial", [slide_draft(headline="Vení a verla")])
    designer = SequenceModel([tuteo, voseo])

    copy, _ = await PostDrafter(model, designer).design("Mesa", [b"x"], ["f1"], 1)

    assert copy.slides[0].headline == "Vení a verla"
    assert len(designer.contents) == 2
    assert model.contents == []


async def test_a_rewrite_still_goes_through_the_figure_check() -> None:
    model = SequenceModel(
        [
            PostCopy(caption="Si quieres una mesa, ven", hashtags=[]),
            PostCopy(caption="Si querés una mesa, vení: 50% off", hashtags=[]),
        ]
    )

    copy = await PostDrafter(model).copy("Mesa", [])

    assert "50%" not in copy.caption


async def test_a_tuteo_slide_item_asks_for_a_rewrite() -> None:
    tuteo: CarouselDraft = carousel_draft(
        "editorial", [slide_draft(items=["Envío gratis", "Si quieres, la armamos"])]
    )
    voseo: CarouselDraft = carousel_draft(
        "editorial", [slide_draft(items=["Envío gratis", "Si querés, la armamos"])]
    )
    designer = SequenceModel([tuteo, voseo])

    copy, _ = await PostDrafter(SequenceModel([]), designer).design("Mesa", [b"x"], ["f1"], 1)

    assert len(designer.contents) == 2
    assert copy.slides[0].items == ["Envío gratis", "Si querés, la armamos"]
