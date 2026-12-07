import re

# Forms that are tuteo only: "tenés" is the voseo of "tienes", so a stem or an ending that both
# share (casas, tu) is not listed. A form that is also another person's verb or a noun is left
# out too, because captions use it that way: "ven" ("se ven increíbles"), "mira" ("ella mira"),
# "tomas" ("tomas de corriente"). A miss ships one tuteo word; a false hit costs one rewrite.
TUTEO = (
    "tú|tienes|puedes|quieres|necesitas|eres|vienes|haces|sabes|prefieres|piensas|"
    "debes|dices|vives|contigo|ten|haz|pon|dime|escríbenos|llámanos"
)
TUTEO_PATTERN = re.compile(rf"(?<!\w)({TUTEO})(?!\w)", re.IGNORECASE)


def tuteo_forms(*texts: str) -> list[str]:
    """The tuteo words in the texts, in order and without repeats, lowercased."""
    found = (match.lower() for text in texts for match in TUTEO_PATTERN.findall(text))
    return list(dict.fromkeys(found))
