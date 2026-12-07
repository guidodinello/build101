from app.config import Settings
from app.llm.client import GeminiChat
from app.llm.ledger import MeteredStructured, get_ledger

from .base import TranscriberPort
from .gemini import GeminiTranscriber
from .mock import MockTranscriber


def build_transcriber(settings: Settings) -> TranscriberPort | None:
    """The fallback for voice notes Kapso sent without a transcript; None answers them as
    unclear (ADR 0021)."""
    match settings.transcribe_fallback:
        case "gemini":
            if not settings.gemini_api_key:
                raise ValueError("TRANSCRIBE_FALLBACK=gemini needs GEMINI_API_KEY")
            model = settings.transcribe_model
            chat = GeminiChat.from_api_key(settings.gemini_api_key, model)
            # Metered like every other model call: each transcription leaves an agent run (#205).
            return GeminiTranscriber(MeteredStructured(chat, model, get_ledger()), model)
        case "mock":
            return MockTranscriber()
        case "none":
            return None
