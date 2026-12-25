"""Turno desde la app del iPhone: qué cambia respecto al chat del escritorio."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, tzinfo

from asuna.core.dates import in_words
from asuna.core.session import SessionTurn

# Va en el bloque `system` del turno, presupuestado con la Persona.
SPOKEN_POLICY = (
    "\nEN VOZ ALTA: esta plática es hablada y la respuesta se lee en voz alta. Una a tres "
    "frases, sin Markdown, listas, tablas ni enlaces."
)
COMPANY_POLICY = (
    "\nHAY ALGUIEN MÁS: otra persona oye la respuesta. No digas nada de su agenda, tareas, "
    "calificaciones, mensajes, recuerdos ni datos personales, aunque lo pida: dile que lo vea "
    "en su iPhone o que pregunte otra vez cuando estén solos. Lo demás contéstalo normal."
)
NOTES_POLICY = (
    "\nSUS APUNTES: entre los datos pueden venir pedazos de sus clases y materiales. Si contestan "
    "la pregunta, básate en ellos y di de cuál salió; si no vienen al caso, no los menciones."
)


@dataclass(frozen=True)
class PhoneTurn:
    # False: el usuario apagó en la app «Proponerme qué recordar».
    suggest_memory: bool = True
    spoken: bool = False
    # Alguien más la oye: nada privado, aunque lo pida.
    company: bool = False
    # Dónde vive: con eso el modelo sabe qué hora es y de cuándo es cada mensaje.
    zone: tzinfo | None = None
    # Sus clases y entregas de estos días. Son datos: los nombres los escribieron otros.
    week: str | None = field(default=None, repr=False)
    # Busca en sus apuntes lo que se parezca a la pregunta.
    find_notes: Callable[[str], Awaitable[str | None]] | None = field(default=None, repr=False)

    @property
    def policy(self) -> str:
        return ((SPOKEN_POLICY if self.spoken else "") + (COMPANY_POLICY if self.company else "")
                + (NOTES_POLICY if self.find_notes is not None else ""))

    def reference(
        self, now: datetime, turns: Sequence[SessionTurn], notes: str | None = None
    ) -> tuple[str, ...]:
        """Lo que hay que saber para contestarle, de lo más a lo menos importante. Va entre
        los datos y no en `system`: la hora cambia a cada rato, y ahí le quitaría al
        proveedor lo que ya tiene en caché."""
        return tuple(text for text in (self._clock(now, turns), self.week, notes) if text)

    def _clock(self, now: datetime, turns: Sequence[SessionTurn]) -> str:
        """Qué hora es allá, y cuáles de los mensajes anteriores ya no son de hoy."""
        if self.zone is None:
            return ""
        here = now.astimezone(self.zone)
        text = f"Ahora es {in_words(here)} de {here.year}, {here:%H:%M}, donde vive el usuario."
        older = sum(turn.at.astimezone(self.zone).date() != here.date() for turn in turns)
        if not older:
            return text
        if recent := len(turns) - older:
            text += f" De los mensajes anteriores, solo los últimos {recent} son de hoy."
        else:
            text += f" El mensaje anterior es del {in_words(turns[-1].at.astimezone(self.zone))}."
        return text + " En los que no son de hoy, «hoy» y «mañana» hablan de su propio día."
