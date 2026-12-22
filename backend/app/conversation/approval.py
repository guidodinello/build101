"""Whether the Owner's words explicitly approve a post (ADR 0007), decided without the LLM."""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from app.posts.store import ApprovalSource, Post

Intent = Literal["approve", "approve_later", "none"]

PRONOUNS = ("lo", "la", "los", "las")
APPROVE_STEMS = ("subi", "publica", "postea")  # imperative: "subilo" (accents are stripped)
INFINITIVE_STEMS = ("subir", "publicar", "postear")  # "ya podés subirlo"
APPROVE_WORDS = frozenset(
    {f"{stem}{pronoun}" for stem in (*APPROVE_STEMS, *INFINITIVE_STEMS) for pronoun in PRONOUNS}
    | {"aprobado", "aprobada", "apruebo"}
)
NEGATIONS = frozenset({"no", "nunca", "todavia", "aun"})
NOW_WORDS = frozenset({"ahora", "ya"})
TIME_WORDS = frozenset(
    {"manana", "tarde", "noche", "hs", "lunes", "martes", "miercoles", "jueves", "viernes"}
    | {"sabado", "domingo", "hoy"}
    | {"despues", "luego", "cuando", "rato", "ratito"}  # "subilo después", "cuando termine"
)
# Asking about publishing, or only willing to: when unsure it is not an approval.
QUESTION_WORDS = frozenset({"como", "puedo", "podes", "puedes", "debo", "deberia", "quiero"})
CLOCK = re.compile(r"\b\d{1,2}[:.]\d{2}\b|\ba las\b")  # "18:30", "a las 8"
ORDINALS = {
    "primero": 1,
    "primera": 1,
    "segundo": 2,
    "segunda": 2,
    "tercero": 3,
    "tercera": 3,
    "cuarto": 4,
    "cuarta": 4,
    "quinto": 5,
    "quinta": 5,
}
LAST_WORDS = frozenset({"ultimo", "ultima"})
# A whole reply made of these answers yes to the publish question the Owner was just asked.
YES_WORDS = frozenset(
    {"si", "dale", "ok", "okay", "oka", "okey", "va", "joya", "listo", "mandale", "metele"}
    | {"adelante", "claro", "obvio", "bueno", "seguro", "sale", "anda", "andale"}
)
YES_PHRASES = (("de", "una"),)
# Praise answers "¿te gusta?", not "¿lo subo?": only next to a yes ("buenísimo, dale").
PRAISE_WORDS = frozenset({"genial", "buenisimo", "barbaro", "excelente", "perfecto", "bien"})
YES_FILLER = frozenset(
    {"de", "una", "nomas", "ya", "ahora", "porfa", "por", "favor", "gracias", "para", "che"}
    | {"esta", "asi", "todo", "que", "lo", "la", "re", "mil", "muy"}
)
YES_EMOJI = frozenset({"👍", "👌", "✅", "🙌", "💪"})
# The question a reply ends on when it offers to publish: "¿Lo subo?", "¿Lo publico ya?"
# (`publish_offer` checks it is the reply's last sentence).
PUBLISH_QUESTION = re.compile(
    r"\b(lo|la|los|las) (subo|publico|subimos|publicamos)\b"
    r"|\b(subirlo|subirla|subirlos|subirlas|publicarlo|publicarla|publicarlos|publicarlas)\b"
)
KEYCAP = re.compile(r"[0-9#*]\ufe0f?\u20e3")  # "1️⃣": a digit that is an emoji
# Everything after the last word: spaces, "?", "!", emoji, WhatsApp's _*~ formatting.
TRAILING_NOISE = re.compile(r"[\W_]+$")
WORD = re.compile(r"[^\W_]")
# A sentence ends at ".", "!", "?" or "…" before a space, at a line break, or at "?¿" / "!¡":
# not at the dot of "$1.500" or "x.com".
SENTENCE_END = re.compile(r"[.!?…]+\s|\n|(?<=[?!])(?=[¿¡])")
ORDINAL_FILLER = frozenset({"el", "la", "lo", "los", "las", "numero", "opcion", "subi", "subo"})
CAPTION_START_CHARS = 60


def plain(text: str) -> str:
    """Lowercase, no accents, no letter repeated 3+ times ("Súbiloooo" -> "subilo")."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"(.)\1{2,}", r"\1", stripped)


def normalize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", plain(text))


def classify(text: str) -> Intent:
    """ "subilo" and its close variants approve; praise alone never does."""
    words = normalize(text)
    if not APPROVE_WORDS.intersection(words) or NEGATIONS.intersection(words):
        return "none"
    if "?" in text or QUESTION_WORDS.intersection(words):
        return "none"
    return "approve_later" if wants_later(text) else "approve"


def wants_later(text: str) -> bool:
    """A time for later ("mañana", "a las 8", "después") and no "ahora" or "ya"."""
    words = normalize(text)
    if NOW_WORDS.intersection(words):
        return False
    return bool(TIME_WORDS.intersection(words) or CLOCK.search(plain(text)))


def is_yes(text: str) -> bool:
    """A reply that is only a yes: "sí", "dale!", "ok, de una", "👍", "buenísimo, dale".

    Praise alone ("genial", "está muy bien") is not a yes.
    """
    if "?" in text:
        return False
    words = normalize(text)
    says_yes = (
        bool(YES_WORDS.intersection(words))
        or any(tuple(words[n : n + 2]) in YES_PHRASES for n in range(len(words)))
        or any(emoji in text for emoji in YES_EMOJI)
    )
    return says_yes and all(
        word in YES_WORDS or word in YES_FILLER or word in PRAISE_WORDS for word in words
    )


def publish_offer(text: str) -> Intent:
    """What a bare "sí" to the assistant's message would mean: publish now, later, or nothing.

    The publish question must be the last sentence and the only question at the end: one in the
    middle of a reply, or right after another question ("¿Te gusta? ¿Lo subo?"), must not turn
    the Owner's next "sí" into an approval. A question about later ("¿Te parece si lo subo
    mañana?") offers what "subilo mañana" asks for, not a publish.
    """
    body = plain(KEYCAP.sub("", text))
    ending = TRAILING_NOISE.search(body)
    if ending is None or "?" not in ending.group():  # "¿Lo subo? 🙌" still ends on its question
        return "none"
    head = body[: ending.start()]
    ends = [match.end() for match in SENTENCE_END.finditer(head)]
    start = ends[-1] if ends else 0
    last_sentence = head[start:]
    if PUBLISH_QUESTION.search(last_sentence) is None or last_sentence.count("¿") > 1:
        return "none"
    # The sentence before it must not be a question either, however it ends: "¿Te gusta… ¿Lo
    # subo?" and "¿Te gusta! ¿Lo subo?" ask two things. Spanish opens a question with "¿", so
    # either mark in it fails closed. Breaks with no words between them (a blank line, an emoji,
    # "...") are skipped, so they can't hide that question.
    previous = ""
    for begin in reversed([0, *ends[:-1]]):
        previous = head[begin:start]
        if WORD.search(previous):
            break
    if "?" in previous or "¿" in previous:
        return "none"
    return "approve_later" if wants_later(last_sentence) else "approve"


def ordinal(text: str, count: int) -> int | None:
    """The 1-based post number a short reply names ("2", "la segunda", "el último"), if any."""
    words = [word for word in normalize(text) if word not in ORDINAL_FILLER]
    if len(words) != 1:
        return None
    word = words[0]
    number = int(word) if word.isdigit() else ORDINALS.get(word, count if word in LAST_WORDS else 0)
    return number if 1 <= number <= count else None


@dataclass(frozen=True, slots=True)
class Approval:
    """What this turn's message allows: the one post to publish, or why nothing may be.

    `approve_post` publishes only the post named here, whatever the model passes.
    """

    post_id: str | None = None
    reason: str = "approval_not_explicit"
    pending: list[dict[str, Any]] = field(default_factory=list)
    source: ApprovalSource = "text"  # means nothing without a `post_id`


@dataclass(frozen=True, slots=True)
class Offer:
    """The post the assistant's last message asked to publish, and whether it asked about later.

    `message_id`: the WhatsApp message that carried the question, once it was delivered; a yes
    reaction approves only when it targets this message.
    """

    post_id: str
    later: bool = False
    message_id: str | None = None


def decide(
    text: str,
    pending: list[Post],
    listed: Sequence[str] | None,
    has_photos: bool,
    offered: Offer | None = None,
    revising: frozenset[str] = frozenset(),
    arriving: bool = False,
    incomplete: bool = False,
) -> tuple[Approval, list[str] | None]:
    """The Approval for one turn and the post ids the next turn may name by number.

    `listed`: the ids of the numbered list the Owner was last shown, in that order. A number is
    resolved against it, not against `pending`, which may have changed since: a post that is no
    longer pending is not approved, and the number never slides to another post.

    `has_photos`: photos came with this turn or arrived after the pending posts, so "subilas
    así" is a post request, not an approval of an older post.

    `offered`: the post the assistant's last message asked to publish ("¿Lo subo?"), so a bare
    "sí" or "dale" is an explicit answer to that question. A yes to publishing it later gets the
    answer "subilo mañana" gets.

    `revising`: the posts whose new version is being made. None of them can be approved, and
    while one is, "subilo" waits for it rather than guess another post was meant.

    `arriving`: a post's images are going out right now, so "subilo" or a "sí" may be about it.

    `incomplete`: the last post they got arrived in part and can't be approved, so "subilo" or a
    "sí" doesn't approve the older one still pending until the Owner was asked about it.
    """
    if has_photos:
        return Approval(), None
    wants_it_out = is_yes(text) or classify(text) == "approve"
    if listed and (number := ordinal(text, len(listed))):
        return approve_if_pending(listed[number - 1], pending, "numbered", revising), None
    if arriving and wants_it_out:
        return Approval(reason="post_arriving"), None
    if offered and is_yes(text):
        if offered.later:
            return Approval(reason="scheduling_not_available"), None
        return approve_if_pending(offered.post_id, pending, "yes", revising), None
    if revising and is_yes(text):
        return Approval(reason="revision_in_progress"), None
    if incomplete and not revising and len(pending) == 1 and wants_it_out:
        return Approval(reason="incomplete_post_sent", pending=numbered(pending)), None
    match classify(text):
        case "approve" if revising:
            return Approval(reason="revision_in_progress"), None
        case "approve" if len(pending) == 1:
            return Approval(post_id=pending[0].id), None
        case "approve" if pending:
            return (
                Approval(reason="several_pending", pending=numbered(pending)),
                [post.id for post in pending],
            )
        case "approve":
            return Approval(reason="no_pending_post"), None
        case "approve_later":
            return Approval(reason="scheduling_not_available"), None
        case _:
            return Approval(), None


def approve_if_pending(
    post_id: str,
    pending: list[Post],
    source: ApprovalSource,
    revising: frozenset[str] = frozenset(),
) -> Approval:
    if post_id in revising:
        return Approval(reason="revision_in_progress")
    if any(post.id == post_id for post in pending):
        return Approval(post_id=post_id, source=source)
    return Approval(reason="post_not_pending")


def numbered(pending: list[Post]) -> list[dict[str, Any]]:
    return [
        {
            "n": number,
            "post_id": post.id,
            "format": post.format,
            "caption_start": post.caption[:CAPTION_START_CHARS],
        }
        for number, post in enumerate(pending, start=1)
    ]
