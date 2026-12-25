"""Las clases y las entregas de un día, para el farol y para Shoko.

Lo calcula el iPhone, que es quien tiene el calendario, los cambios de planes y la
hora de salir. Aquí solo se escoge el día. `actualizado` dice qué tan fresco está:
si el iPhone lleva días sin conexión, se nota.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from asuna.shared_memory.models import Kind, from_millis
from asuna.shared_memory.store import SharedStore

logger = logging.getLogger(__name__)


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)


class Lesson(_Lenient):
    id: str
    name: str = Field(repr=False)
    room: str | None = Field(default=None, repr=False)
    starts: int
    ends: int
    # A qué hora hay que salir, si lo sabe.
    leave: int | None = None
    state: Literal["normal", "changed", "cancelled"] = "normal"


class Due(_Lenient):
    id: str
    name: str = Field(repr=False)
    course: str | None = Field(default=None, repr=False)
    due: int
    done: bool = False


class Week(_Lenient):
    """Lo que manda el iPhone. Horas en milisegundos, como todo lo suyo."""

    at: int
    classes: tuple[Lesson, ...] = ()
    due: tuple[Due, ...] = ()


class Wear(_Lenient):
    at: int
    worn: bool


_STATES = {"normal": "normal", "changed": "cambiada", "cancelled": "cancelada"}


async def _latest(store: SharedStore, kind: Kind, model: type[_Lenient]):
    """Lo más nuevo que se entienda: si hay dos iPhone, manda el último."""
    found = []
    for thing in await store.of_kind(kind):
        try:
            found.append(model.model_validate_json(thing.body))
        except ValidationError:
            logger.warning("Llegó algo de «%s» que no se entiende.", kind.value)
    return max(found, key=lambda value: value.at, default=None)


async def today(store: SharedStore, day: date, zone: ZoneInfo) -> dict:
    week: Week | None = await _latest(store, Kind.WEEK, Week)
    wear: Wear | None = await _latest(store, Kind.WEAR, Wear)

    def local(value: int) -> datetime:
        return from_millis(value).astimezone(zone)

    def say(value: int | None) -> str | None:
        return None if value is None else local(value).isoformat(timespec="seconds")

    lessons = [] if week is None else sorted(week.classes, key=lambda each: each.starts)
    dues = [] if week is None else sorted(week.due, key=lambda each: each.due)
    return {
        "actualizado": None if week is None else say(week.at),
        "clases": [{
            "id": each.id, "nombre": each.name, "salon": each.room, "empieza": say(each.starts),
            "termina": say(each.ends), "salir": say(each.leave), "estado": _STATES[each.state],
        } for each in lessons if local(each.starts).date() == day],
        "entregas": [{
            "id": each.id, "nombre": each.name, "materia": each.course, "para": say(each.due),
            "hecha": each.done,
        } for each in dues if local(each.due).date() == day],
        "gafas": {"puestas": wear is not None and wear.worn,
                  "visto": None if wear is None else say(wear.at)},
    }
