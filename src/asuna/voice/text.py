"""Conservative spoken projection; the visual answer is never modified."""
import re
from asuna.web.models import split_sources
from asuna.documents.models import PDF_FOOTER


def spoken_text(text: str) -> str:
    text = text.split(PDF_FOOTER, 1)[0]
    text, _ = split_sources(text)
    # Do not guess pronunciation/meaning of complex formulas or code. Their
    # contents remain visible; a short neutral cue avoids silently dropping them.
    text = re.sub(r"```[\s\S]*?```", " (See the code in the chat.) ", text)
    text = re.sub(r"\$\$[\s\S]*?\$\$|\$[^$\n]+\$|\\\[[\s\S]*?\\\]|\\\([\s\S]*?\\\)",
                  " (See the formula in the chat.) ", text)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\(https?://[^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", " (link in the chat) ", text)
    # Fish special speaker tokens must not select an unintended voice.
    text = re.sub(r"<\|[^\n]*?\|>", "", text)
    text = re.sub(r"(?m)^\s*(?:#{1,6}\s+|[-*+]\s+|>\s*)", "", text)
    # Preserve simple numeric multiplication rather than turning 2*3 into 23.
    # Emphasis can span streamed sentences, leaving either delimiter unpaired
    # in one chunk; every remaining asterisk is presentation, not a TTS token.
    text = re.sub(r"(?<=\d)\s*(\*{1,2})\s*(?=\d)",
                  lambda match: " times " if match[1] == "*" else " to the power of ", text)
    text = text.replace(r"\*", "").replace("*", "").replace("__", "").replace("`", "")
    text = re.sub(r"(?<!\w)_(?=\S)|(?<=\S)_(?!\w)", "", text)
    return " ".join(text.split())
