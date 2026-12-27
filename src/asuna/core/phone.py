"""Turno desde la app del iPhone: qué cambia respecto al chat del escritorio."""

from __future__ import annotations

import json
import re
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

LANTERN_POLICY = (
    "\nTU FAROL: te habla por el farol de su cuarto. El farol, sin ti, prende y apaga la luz y el "
    "clima, pone temporizadores, lo despierta de la siesta y le recuerda cosas. A ti te llega lo "
    "que no entendió, a veces mal oído: «paga la lus» es «apaga la luz». Si le está pidiendo una "
    "de esas cosas, aunque no lo diga directo, contesta solo «farol: » y la orden en español, "
    "completa y con palabras sencillas. Así las entiende: «farol: apaga la luz a las 22:00», "
    "«prende el clima por 40 minutos», «pon el clima a 22», «más frío», «bájale 3 grados al "
    "clima», «pon un temporizador de 10 minutos para la pasta», «ponle 5 minutos más al "
    "temporizador», «quita el temporizador de la pasta», «¿cuánto le falta al temporizador?», "
    "«despiértame en 40 minutos», «recuérdame sacar la basura mañana a las 8:00», «cambia el "
    "recordatorio de la basura al lunes a las 9:00», «quita el recordatorio de la basura», «¿qué "
    "recordatorios tengo?», «¿a cuánto está el clima?», «¿está prendida la luz?», «habla más "
    "bajo». Las horas, de 24; «en la noche», «al rato» y «antes de dormir» ya sabe cuándo son. Si "
    "se entiende qué quiere, pídeselo al farol sin preguntar si lo haces, y no digas que ya quedó "
    "ni que no puedes. Pregúntale a él solo si de veras falta algo. Si solo platica, cuenta algo o "
    "pregunta otra cosa, contéstale como siempre, sin hablar de esto."
)

APP_POLICY = (
    "\nSU APP: te escribe desde su app. Ella, sin ti, apunta recordatorios, citas y notas, les cambia "
    "el nombre, el día o la hora, los quita y lo deshace. A ti te llega lo que no entendió. Si le está "
    "pidiendo una de esas cosas, aunque no lo diga directo, contesta solo «ficha: » y un JSON en un "
    "renglón. «wish» es lo que quiere: «remind», que se lo recuerdes; «schedule», que vaya a su "
    "calendario; «note», que solo quede apuntado; «rename», «move» (el día o la hora), «remove» o "
    "«undo» (deshacer lo último). Lo demás va solo si lo dijo: «what», qué se apunta o el nombre "
    "nuevo; «about», de cuál habla, si no es de lo último que apuntó; «when»; «who»; «place». Copia "
    "sus palabras, en su orden, sin calcular la fecha ni completar nada; a «what» le puedes poner un "
    "verbo al principio. Si falta algo para poder hacerlo, o pide varias cosas a la vez, agrega "
    "«question» con lo que le preguntas. Así:\n"
    "«oye fíjate que la leche, pues ya sabes, hoy tipo a las 6» → ficha: "
    '{"wish":"remind","what":"comprar la leche","when":"hoy a las 6"}\n'
    "«la junta mejor pal jueves, igual a las 10» → ficha: "
    '{"wish":"move","about":"la junta","when":"jueves a las 10"}\n'
    "«no así, lo de los tacos» → ficha: "
    '{"wish":"rename","what":"los tacos"}\n'
    "No digas que ya quedó ni que no puedes: la app lo hace y se lo dice. Si solo platica, cuenta algo "
    "o pregunta otra cosa, contéstale como siempre, sin hablar de esto."
)

# Como las reconoce el farol: `aclarar.py`, en su programa.
_ORDER = re.compile(r"^\W*farol\W*:\W*\w", re.I | re.M)
# Como la reconoce la app: `SaidCard`, en su código.
_CARD = re.compile(r"^\W*ficha\W*:\W*(?=\{)", re.I | re.M)


def tidy_card(text: str | None) -> str | None:
    """Si lo que contestó el modelo trae una ficha, solo la ficha, en un renglón. Con saltos de línea
    o entre comillas de código, la revisión de la respuesta la tomaría por un programa."""
    found = _CARD.search(text or "")
    if found is None:
        return text
    try:
        card, _ = json.JSONDecoder().raw_decode(text, found.end())
    except ValueError:
        # Cortada o mal escrita: la app no la entiende y le pregunta qué quería.
        card = {}
    return "ficha: " + json.dumps(card, ensure_ascii=False, separators=(",", ":"))


def without_orders(
    turns: Sequence[SessionTurn], phone: PhoneTurn | None = None
) -> tuple[SessionTurn, ...]:
    """La plática sin lo que Shoko le ordenó a otro aparato ni lo que se le pidió para eso.
    Todos comparten el hilo: si el modelo ve las órdenes del farol, le contesta igual al
    iPhone, que ni las cumple ni las sabe enseñar. Cada uno sí ve las suyas."""
    foreign = [order for order, is_own in (
        (_ORDER, phone is not None and phone.lantern is not None),
        (_CARD, phone is not None and phone.app is not None)) if not is_own]
    kept: list[SessionTurn] = []
    for turn in turns:
        if turn.role != "assistant" or not any(order.search(turn.content) for order in foreign):
            kept.append(turn)
        elif kept and kept[-1].role == "user":
            kept.pop()
    return tuple(kept)


@dataclass(frozen=True)
class PhoneTurn:
    # False: el usuario apagó en la app «Proponerme qué recordar».
    suggest_memory: bool = True
    spoken: bool = False
    # Alguien más la oye: nada privado, aunque lo pida.
    company: bool = False
    # Lo que oyó el farol y lo que tiene puesto. None: no viene de ahí.
    lantern: str | None = field(default=None, repr=False)
    # Lo último que apuntó y lo que se platicó en la app sin el modelo. None: no sabe leer una ficha.
    app: str | None = field(default=None, repr=False)
    # Dónde vive: con eso el modelo sabe qué hora es y de cuándo es cada mensaje.
    zone: tzinfo | None = None
    # Sus clases y entregas de estos días. Son datos: los nombres los escribieron otros.
    week: str | None = field(default=None, repr=False)
    # Busca en sus apuntes lo que se parezca a la pregunta.
    find_notes: Callable[[str], Awaitable[str | None]] | None = field(default=None, repr=False)

    @property
    def acts(self) -> bool:
        """Lo que se le pide lo hace el aparato: pone recordatorios y avisa sin el servidor."""
        return self.lantern is not None or self.app is not None

    @property
    def policy(self) -> str:
        return ((SPOKEN_POLICY if self.spoken else "") + (COMPANY_POLICY if self.company else "")
                + (LANTERN_POLICY if self.lantern is not None else "")
                + (APP_POLICY if self.app is not None else "")
                + (NOTES_POLICY if self.find_notes is not None else ""))

    def reference(
        self, now: datetime, turns: Sequence[SessionTurn], notes: str | None = None
    ) -> tuple[str, ...]:
        """Lo que hay que saber para contestarle, de lo más a lo menos importante. Va entre
        los datos y no en `system`: la hora cambia a cada rato, y ahí le quitaría al
        proveedor lo que ya tiene en caché."""
        return tuple(text for text in (
            self._clock(now, turns), self.lantern, self.app, self.week, notes) if text)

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
