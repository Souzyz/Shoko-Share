"""Optional, per-request text observation; never includes thinking or tool data."""
from collections.abc import Callable

TextCallback = Callable[[str], None]


def emit_text(callback: TextCallback | None, text: str) -> None:
    if callback is not None:
        try:
            callback(text)
        except Exception:
            # An optional output cannot change generation, accounting or storage.
            pass
