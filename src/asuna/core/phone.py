"""Turno desde la app del iPhone: qué cambia respecto al chat del escritorio."""

from __future__ import annotations

from dataclasses import dataclass

# Va en el bloque `system` del turno, presupuestado con la Persona.
SPOKEN_POLICY = (
    "\nEN VOZ ALTA: esta plática es hablada y la respuesta se lee en voz alta. Una a tres "
    "frases, sin Markdown, listas, tablas ni enlaces."
)


@dataclass(frozen=True)
class PhoneTurn:
    # False: el usuario apagó en la app «Proponerme qué recordar».
    suggest_memory: bool = True
    spoken: bool = False

    @property
    def policy(self) -> str:
        return SPOKEN_POLICY if self.spoken else ""
