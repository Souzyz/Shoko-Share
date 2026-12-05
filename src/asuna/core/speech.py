"""Incremental speech admission. No device, network, persistence or Qt here."""
import re
from typing import Protocol


class SpeechObserver(Protocol):
    def offer(self, text: str) -> None: ...
    def cancel(self) -> None: ...


def cancel_speech(observer: SpeechObserver | None) -> None:
    if observer is not None:
        try:
            observer.cancel()
        except Exception:
            pass


class SentenceBuffer:
    """Keep exact text; release complete sentences at natural boundaries.

    A trailing punctuation mark waits for a following space (or finish), so
    split decimals/abbreviations are not spoken as separate sentences. Complex
    markup stays buffered for the normal, complete-response spoken projection.
    """
    def __init__(self):
        self.pending = ""
        self.deferred = False

    def push(self, delta: str) -> list[str]:
        self.pending += delta
        if self.deferred or any(c in self.pending for c in "`$[]<>\\"):
            self.deferred = True
            return []
        result = []
        search_from = 0
        while match := re.search(r'[.!?。！？]+["”\'’)]*\s+', self.pending[search_from:]):
            end = search_from + match.end()
            candidate = self.pending[:end]
            # Mr., Dr., initials and common abbreviations do not end a sentence.
            if re.search(r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|e\.g|i\.e|[A-Z])\.$",
                         candidate.strip()):
                # Wait for the next genuine sentence boundary without dropping
                # the abbreviation or the preceding words.
                search_from = end
                continue
            result.append(candidate)
            self.pending = self.pending[end:]
            search_from = 0
        return result


class SpeechAdmission:
    """Review the cumulative prefix before each irreversible spoken segment."""
    def __init__(self, observer: SpeechObserver, guard, max_chars: int = 12000):
        self.observer = observer
        self.guard = guard
        self.buffer = SentenceBuffer()
        self.prefix = ""
        self.blocked = False
        self.max_chars = max_chars

    def push(self, delta: str) -> None:
        if self.blocked:
            return
        if delta:
            marker = getattr(self.observer, "mark_first_content", None)
            if marker is not None:
                # Optional timing cannot interrupt the admitted response.
                try:
                    marker()
                except Exception:
                    pass
        self.prefix += delta
        try:
            if len(self.prefix) > self.max_chars:
                self.blocked = True
                self.observer.cancel()
                return
            sentences = self.buffer.push(delta)
            if sentences:
                if not self.guard.review(self.prefix).safe:
                    self.blocked = True
                    self.observer.cancel()
                    return
                for sentence in sentences:
                    self.observer.offer(sentence)
        except Exception:
            self.blocked = True
            cancel_speech(self.observer)
