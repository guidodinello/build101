from app.posts.maker import INSTAGRAM_CAPTION_LIMIT, post_text


def test_short_text_is_untouched() -> None:
    assert post_text("Mesa nueva.", ["#muebles", "#uruguay"]) == "Mesa nueva.\n\n#muebles #uruguay"


def test_exactly_at_the_limit_is_untouched() -> None:
    caption = "a" * INSTAGRAM_CAPTION_LIMIT
    assert post_text(caption, []) == caption


def test_long_text_is_cut_at_a_word_within_the_limit() -> None:
    caption = "Hola mundo. " * 400
    text = post_text(caption, ["#muebles"])
    assert len(text) <= INSTAGRAM_CAPTION_LIMIT
    body, tags = text.rsplit("\n\n", 1)
    assert tags == "#muebles"
    assert body.endswith("…")
    assert not body[:-1].endswith(" ")


def test_unbroken_text_is_still_cut_to_the_limit() -> None:
    text = post_text("a" * 5000, [])
    assert len(text) == INSTAGRAM_CAPTION_LIMIT


def test_the_hashtags_survive_a_trimmed_caption() -> None:
    hashtags = ["#muebles", "#uruguay", "#roble", "#diseño", "#hogar"]
    text = post_text("Mesa de roble. " * 300, hashtags)
    assert len(text) <= INSTAGRAM_CAPTION_LIMIT
    assert text.endswith("\n\n" + " ".join(hashtags))


def test_hashtags_too_long_to_fit_are_dropped_whole_from_the_end() -> None:
    long_tag = "#" + "m" * 1500
    hashtags = ["#muebles", long_tag, "#" + "r" * 800]
    text = post_text("Mesa de roble.", hashtags)
    assert len(text) <= INSTAGRAM_CAPTION_LIMIT
    assert text == "Mesa de roble.\n\n#muebles " + long_tag
    assert "…" not in text


def test_a_hashtag_longer_than_the_limit_never_ships_cut() -> None:
    text = post_text("Mesa de roble. " * 10, ["#" + "m" * 3000])
    assert len(text) <= INSTAGRAM_CAPTION_LIMIT
    assert "#" not in text
