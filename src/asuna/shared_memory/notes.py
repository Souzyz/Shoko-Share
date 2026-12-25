"""Buscar en sus apuntes: las clases que grabó, lo que dejó el maestro, sus
documentos de estudio y sus tarjetas.

Reglas:
- Solo material de estudio. Sus notas, fotos y audios personales no entran.
- El índice vive en la memoria del servidor: en el disco, el texto sigue cifrado.
- No gasta: busca por palabras. Al modelo solo le llegan los pedazos que sí hablan
  de la pregunta, o nada.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import unicodedata
from array import array
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from asuna.core.dates import in_words
from asuna.shared_memory.models import Kind, RefusedError, SharedThing, from_millis
from asuna.shared_memory.store import SharedStore

logger = logging.getLogger(__name__)

_KINDS = (Kind.KEEPSAKE, Kind.DECK, Kind.SCHOOL)
_PIECE_CHARS = 700
_MOST_PIECES = 4
_MOST_CHARS = 2500
# Qué tanto de la pregunta tiene que estar en un pedazo para que venga al caso.
_ENOUGH = 0.6
# Si pregunta por sus apuntes, basta con menos.
_ENOUGH_ASKED = 0.3

_ASKS_NOTES = re.compile(
    r"\b(apuntes?|en (la )?clase|mis clases|dijo (el|la) (profe\w*|maestr\w*)|(el|la) (profe\w*|maestr\w*) dijo"
    r"|vimos|mis tarjetas|diapositivas?|my notes|in class|professor)\b")
# Palabras que están en cualquier pregunta y no dicen de qué trata.
_EMPTY = frozenset("""
a al algo alguna alguno ante antes aqui asi aun ayuda ayudame bien cada casi clase clases como con contra
cosa cosas cual cuales cuando cuanta cuantas cuanto cuantos cuentame cuenta da dame de decir del desde despues
di dice dicen dijo dime donde dos e el ella ellas ellos en entonces entre era eran eres es esa esas ese eso esos
esta estaba estan estar estas este esto estos estoy explica explicame explicas fue gracias ha habia hablame
habla hace hacer han hasta hay he hola hoy ir la las le les lo los mas me mi mis mismo mucho muy nada ni no nos
o oye otra otro para pero poco por porque profe profesor profesora maestra maestro puede puedes pues que quien
quienes quiero sabes se sea ser si sido sin sobre son soy su sus tal tambien tan te tema tengo ti tiene tienen
toda todas todo todos tu tus un una unas uno unos va vamos vas ver vez vimos vista voy y ya yo apunte apuntes
funciona funcionan ocurre pasa sirve sirven llama llaman relaciona relacionan trata usa usan existe existen
manana ayer ahora significa necesito recuerdas recuerda resumen resume resumeme shoko
about and are can class did do does explain for from give hello how i in is it me my notes of on please said
tell that the this to today tomorrow was we were what when where which who why with you your
""".split())


@dataclass(frozen=True)
class _Piece:
    label: str
    text: str
    date: int


@dataclass(frozen=True)
class _Known:
    """Lo que se sacó de una cosa."""

    rev: int
    pieces: tuple[int, ...] = ()
    # El guardado del que salieron unas tarjetas.
    source: str | None = None
    # Solo es material de estudio si de aquí salieron tarjetas.
    if_source: str | None = None


def _stem(word: str) -> str:
    """«Derivadas» y «derivada» son la misma; «leyes» y «ley», también."""
    if len(word) > 4 and word.endswith("s"):
        word = word[:-1]
    return word[:-1] if len(word) > 3 and word[-1] in "aeo" else word


def _plain(text: str) -> str:
    letters = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in letters if not unicodedata.combining(c))


def _words(text: str) -> set[str]:
    return {_stem(word) for word in re.findall(r"[^\W_]+", _plain(text)) if len(word) > 1 and word not in _EMPTY}


def _split(text: str) -> Iterator[str]:
    """En pedazos de unos cuantos renglones, sin partir oraciones si se puede."""
    piece = ""
    for part in re.split(r"\n+|(?<=[.!?…]) +", text):
        part = " ".join(part.split())
        if piece and len(piece) + len(part) >= _PIECE_CHARS:
            yield piece
            piece = ""
        while len(part) > _PIECE_CHARS:
            cut = part.rfind(" ", 0, _PIECE_CHARS)
            cut = cut if cut > 0 else _PIECE_CHARS
            yield part[:cut]
            part = part[cut:].strip()
        piece = f"{piece} {part}".strip()
    if piece:
        yield piece


class StudyNotes:
    def __init__(self, store: SharedStore, zone: ZoneInfo) -> None:
        self._store = store
        self._zone = zone
        self._lock = asyncio.Lock()
        self._known: dict[bytes, _Known] = {}
        self._pieces: list[_Piece] = []
        # La lista de tareas cambia varias veces al día y casi siempre dice lo mismo,
        # y a veces la mandan dos aparatos: lo igual se guarda una vez.
        self._places: dict[tuple[str, str], int] = {}
        # En qué pedazos sale cada palabra.
        self._where: defaultdict[str, array[int]] = defaultdict(lambda: array("L"))

    async def find(self, question: str) -> str | None:
        """Los pedazos que hablan de eso, con su origen; `None` si no hay."""
        words = _words(question)
        if not words:
            return None
        async with self._lock:
            await self._refresh()
            return await asyncio.to_thread(self._search, question, words)

    async def get_ready(self) -> None:
        """Lee todo desde antes: con un semestre de clases son varios segundos, y no
        los tiene que esperar la primera pregunta."""
        async with self._lock:
            await self._refresh()

    # --- Al día ------------------------------------------------------------

    async def _refresh(self) -> None:
        store = self._store
        revs = await store.repo.revs(store.owner, [kind.value for kind in _KINDS])
        for key in self._known.keys() - revs.keys():
            del self._known[key]
        changed = [key for key, rev in revs.items() if key not in self._known or self._known[key].rev != rev]
        if len(changed) > 50:
            for kind in _KINDS:
                rows = await store.repo.of_kind(store.owner, kind.value)
                await asyncio.to_thread(self._read_all, rows)
            return
        for key in changed:
            row = await store.repo.get(store.owner, key)
            if row is not None:
                await asyncio.to_thread(self._read_all, [row])

    def _read_all(self, rows: list) -> None:
        for row in rows:
            try:
                self._known[row.key] = self._read(self._store.open(row))
            except (RefusedError, ValueError, KeyError, TypeError, AttributeError) as error:
                # Algo que esta versión no entiende no deja sin apuntes a lo demás.
                logger.warning("No se pudo leer algo de «%s» (%s).", row.kind, type(error).__name__)
                self._known[row.key] = _Known(row.rev)

    def _read(self, thing: SharedThing) -> _Known:
        value = json.loads(thing.body)[thing.kind.value].get("_0")
        if value is None:
            return _Known(thing.rev)
        if thing.kind is Kind.DECK:
            source = value["source"].get("keepsake", {}).get("_0")
            return _Known(thing.rev, self._deck(value), source=source and source.casefold())
        if thing.kind is Kind.SCHOOL:
            return _Known(thing.rev, self._school(value))
        lesson, course = value.get("lesson"), value.get("course")
        if lesson is not None:
            return _Known(thing.rev, self._lesson(value, lesson, course))
        if value["kind"] not in ("document", "photo"):
            return _Known(thing.rev)
        return _Known(thing.rev, self._paper(value, course),
                      if_source=None if course else value["id"].casefold())

    def _lesson(self, value: dict, lesson: dict, course: str | None) -> tuple[int, ...]:
        name = lesson.get("topic") or value.get("title") or ""
        label = self._label("Clase que grabó", name, course, value["date"])
        points = "\n".join(point["text"] for point in lesson.get("points", ()))
        return self._keep(label, [points, value.get("text", "")], value["date"])

    def _paper(self, value: dict, course: str | None) -> tuple[int, ...]:
        what = "Documento que guardó" if value["kind"] == "document" else "Foto que tomó"
        label = self._label(what, value.get("title") or value.get("name") or "", course, value["date"])
        return self._keep(label, [value.get("summary") or "", value.get("text", "")], value["date"])

    def _deck(self, value: dict) -> tuple[int, ...]:
        label = self._label("Tarjetas de estudio", value["title"], value.get("course"))
        cards = (f"{card['question']} {card['answer']}" for card in value["cards"])
        return self._keep(label, cards, value["madeAt"])

    def _school(self, value: dict) -> tuple[int, ...]:
        found: list[int] = []
        for homework in value["homework"]:
            post = homework["post"]
            course, date = post.get("course"), homework["foundAt"]
            texts = [post.get("details") or "", post.get("unit") or ""]
            found += self._keep(self._label("Lo que puso el maestro", post["title"], course), texts, date)
            for file in post.get("files", ()):
                found += self._keep(
                    self._label("Archivo del maestro", file["name"], course), [file.get("text") or ""], date)
        return tuple(found)

    def _label(self, what: str, name: str, course: str | None, date: int | None = None) -> str:
        label = what + (f", «{' '.join(name.split())[:80]}»" if name else "") + (f", de {course[:60]}" if course else "")
        return label if date is None else f"{label}, {in_words(from_millis(date).astimezone(self._zone))}"

    def _keep(self, label: str, texts, date: int) -> tuple[int, ...]:
        found = []
        for text in texts:
            for piece in _split(text):
                place = self._places.get((label, piece))
                if place is None:
                    place = self._places[label, piece] = len(self._pieces)
                    self._pieces.append(_Piece(label, piece, date))
                    for word in _words(f"{label} {piece}"):
                        self._where[word].append(place)
                found.append(place)
        return tuple(found)

    # --- Buscar ------------------------------------------------------------

    def _search(self, question: str, words: set[str]) -> str | None:
        sources = {known.source for known in self._known.values() if known.source}
        live = {place for known in self._known.values()
                if known.if_source is None or known.if_source in sources for place in known.pieces}
        if not live:
            return None
        # Una palabra rara dice más de qué trata que una que sale en todos lados; la que
        # no está en ningún lado cuenta como la más rara, y le quita puntos a todos.
        scores: defaultdict[int, float] = defaultdict(float)
        total = 0.0
        for word in words:
            places = [place for place in self._where.get(word, ()) if place in live]
            weight = math.log1p(len(live) / (len(places) or 1))
            total += weight
            for place in places:
                scores[place] += weight
        enough = _ENOUGH_ASKED if _ASKS_NOTES.search(_plain(question)) else _ENOUGH
        best = max(scores.values(), default=0.0)
        if best < enough * total:
            return None
        chosen = sorted((place for place, score in scores.items() if score >= max(enough * total, 0.7 * best)),
                        key=lambda place: (-scores[place], -self._pieces[place].date, place))
        return self._told([self._pieces[place] for place in chosen[:_MOST_PIECES]])

    @staticmethod
    def _told(pieces: list[_Piece]) -> str:
        lines = ["De los apuntes del usuario, lo que se parece a su pregunta:"]
        for piece in pieces:
            note = f"- {piece.label}: {piece.text}"
            if len(lines) > 1 and sum(map(len, lines)) + len(note) > _MOST_CHARS:
                break
            lines.append(note)
        return "\n".join(lines)
