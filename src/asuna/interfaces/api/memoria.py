"""Rutas de la memoria compartida: ponerse al día, mandar, borrar y archivos.

Reglas, además de las de `glasses`:
- Cada aparato entra con SU clave. La de siempre (`ASUNA_GLASSES__TOKEN`) sirve
  para platicar, pero no para copiar la memoria.
- El farol solo puede preguntar por hoy y por sí mismo.
- Todo lleva la época: si cambió, el aparato vuelve a comparar lo que tiene.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from asuna.interfaces.api.glasses import Door, GlassesError, failure, read_capped
from asuna.shared_memory.backup import BackupShelf
from asuna.shared_memory.devices import Device
from asuna.shared_memory.models import (
    MAX_BATCH, MAX_BODY_CHARS, MAX_FILE_BYTES, FileRef, Kind, NoRoomError, RefusedError, SharedThing,
    Thing, outer_id,
)
from asuna.shared_memory.notes import StudyNotes
from asuna.shared_memory.store import SharedStore
from asuna.shared_memory.today import coming, today
from asuna.storage.timefmt import utc_now

logger = logging.getLogger(__name__)

PREFIX = "/v1/memoria"
STATE_PATH = PREFIX + "/estado"
CHANGES_PATH = PREFIX + "/cambios"
THINGS_PATH = PREFIX + "/cosas"
FILES_PATH = PREFIX + "/archivos/{sha256}"
TODAY_PATH = PREFIX + "/hoy"
ME_PATH = PREFIX + "/yo"
BACKUP_PATH = PREFIX + "/respaldo"

# Menos que lo que aguanta callada una conexión del celular.
MAX_WAIT_SECONDS = 25
MAX_REQUEST_BYTES = 2 * MAX_BODY_CHARS

_NOT_YOURS = (403, "no_te_toca", "Este aparato no guarda copia de la memoria.")


class _Strict(BaseModel):
    # Lo que una app más nueva agregue se ignora, para que la vieja y la nueva convivan.
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)


class FileBody(_Strict):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    suffix: str = Field(pattern=r"^[a-z0-9]{1,8}$")
    size: int = Field(ge=0, le=MAX_FILE_BYTES)


class ThingBody(_Strict):
    kind: str = Field(min_length=1, max_length=40)
    id: str = Field(min_length=1, max_length=500, repr=False)
    base: int = Field(ge=0)
    body: str = Field(min_length=2, max_length=MAX_BODY_CHARS, repr=False)
    file: FileBody | None = None


class Batch(_Strict):
    epoch: str = Field(min_length=1, max_length=64)
    things: tuple[ThingBody, ...] = Field(default=(), max_length=MAX_BATCH)
    gone: tuple[str, ...] = Field(default=(), max_length=MAX_BATCH)


def _show(thing: SharedThing) -> dict:
    value = {"kind": thing.kind.value, "id": outer_id(thing.kind, thing.id), "rev": thing.rev,
             "body": thing.body}
    if thing.file is not None:
        value["file"] = vars(thing.file)
    return value


def _number(request: Request, name: str, default: int, most: int) -> int:
    try:
        value = int(request.query_params.get(name, default))
    except ValueError:
        value = -1
    if not 0 <= value <= most:
        raise GlassesError(422, "peticion_invalida", "No entendí lo que pidió el aparato.")
    return value


def add_memory_routes(
    app: FastAPI, store: SharedStore, *, timezone_name: str, backups: BackupShelf | None = None,
    notes: StudyNotes | None = None,
) -> None:
    """Añade la memoria compartida al servicio de `create_glasses_app`. La puerta
    ya debe conocer los aparatos (`Door.devices`)."""
    door: Door = app.state.door
    door.features["memory"] = True
    door.week = lambda: coming(store, utc_now(), ZoneInfo(timezone_name))
    door.notes = (notes or StudyNotes(store, ZoneInfo(timezone_name))).find

    def mine(work: Callable[[Request, Device], Awaitable[Response | dict]], shares: bool = True):
        """Una ruta para aparatos con clave propia. Con `shares`, no para el farol."""

        async def endpoint(request: Request) -> Response:
            try:
                device = await door.admit(request)
                if device is None:
                    raise GlassesError(403, "falta_clave_propia", (
                        "Esta clave sirve para platicar. Para copiar la memoria, este aparato "
                        "necesita la suya."))
                if shares and not device.kind.shares:
                    raise GlassesError(*_NOT_YOURS)
                answer = await work(request, device)
                return answer if isinstance(answer, Response) else JSONResponse(
                    {"status": "ok", **answer})
            except NoRoomError:
                return failure(GlassesError(507, "sin_espacio", "A la Raspberry le queda poco espacio."))
            except RefusedError as error:
                return failure(GlassesError(422, "no_se_guarda", str(error)))
            except Exception as error:  # noqa: BLE001 - el aparato siempre recibe algo
                return failure(error)

        return endpoint

    async def state(_: Request, device: Device) -> dict:
        epoch, rev = await store.state()
        return {"epoch": epoch, "rev": rev, "kinds": [kind.value for kind in Kind],
                "max_file": MAX_FILE_BYTES, "max_body": MAX_BODY_CHARS, "device": device.id}

    async def changes(request: Request, device: Device) -> dict:
        since = _number(request, "desde", 0, 1 << 60)
        limit = _number(request, "limite", MAX_BATCH, MAX_BATCH) or 1
        wait = _number(request, "espera", 0, MAX_WAIT_SECONDS)

        async def is_over() -> bool:
            return door.is_closing() or await request.is_disconnected()

        if wait:
            await store.wait(since, wait, is_over)
        page = await store.changes(since, device.kind, limit)
        epoch, _ = await store.repo.state(store.owner)
        return {"epoch": epoch, "things": [_show(thing) for thing in page.things],
                "gone": [{"id": outer_id(Kind.FACT, row.id), "rev": row.rev} for row in page.gone],
                "next": page.reached, "more": page.more}

    async def put(request: Request, device: Device) -> dict:
        try:
            batch = Batch.model_validate_json(await read_capped(request, MAX_REQUEST_BYTES))
        except ValidationError:
            raise GlassesError(
                422, "peticion_invalida", "No entendí lo que mandó el aparato.") from None
        epoch, _ = await store.repo.state(store.owner)
        if batch.epoch != epoch:
            raise GlassesError(409, "otra_epoca", "La memoria se restauró: hay que comparar todo.")
        # Primero lo borrado: unas tarjetas vueltas a hacer no se van con las de antes.
        gone = await store.forget(batch.gone, device.id) if batch.gone else []
        known = [_read(thing) for thing in batch.things]
        outcomes = iter(await store.put(
            [(thing, base.base) for thing, base in zip(known, batch.things, strict=True)
             if thing is not None], device.id, device.kind))
        results = []
        for thing in known:
            if thing is None:
                results.append({"status": "refused"})
                continue
            outcome = next(outcomes)
            result: dict = {"status": outcome.status, "rev": outcome.rev}
            if outcome.current is not None:
                result["current"] = _show(outcome.current)
            results.append(result)
        return {"epoch": epoch, "results": results,
                "gone": [{"id": outer_id(Kind.FACT, row.id), "rev": row.rev} for row in gone]}

    def sha_of(request: Request) -> str:
        sha256 = request.path_params["sha256"]
        if len(sha256) != 64 or any(letter not in "0123456789abcdef" for letter in sha256):
            raise GlassesError(422, "peticion_invalida", "Ese archivo no existe.")
        return sha256

    async def file_size(request: Request) -> tuple[str, int]:
        sha256 = sha_of(request)
        size = await store.has_file(sha256)
        if size is None:
            raise GlassesError(404, "no_esta", "Ese archivo no está.")
        return sha256, size

    async def check_file(request: Request, _: Device) -> Response:
        _, size = await file_size(request)
        return Response(headers={"Content-Length": str(size)})

    async def send_file(request: Request, _: Device) -> Response:
        sha256, size = await file_size(request)
        return StreamingResponse(
            store.read_file(sha256), media_type="application/octet-stream",
            headers={"Content-Length": str(size)})

    async def take_file(request: Request, _: Device) -> dict:
        sha256 = sha_of(request)
        if await store.has_file(sha256) is not None:
            return {}
        size = _length(request)
        store.vault.check_room(size)
        writer = store.vault.writer(sha256)
        try:
            async for piece in request.stream():
                if writer.size + len(piece) > size:
                    raise GlassesError(413, "archivo_grande", "El archivo pesa más de lo que dijo.")
                await asyncio.to_thread(writer.write, piece)
            await store.keep_file(sha256, writer)
        except BaseException:
            writer.discard()
            raise
        return {}

    async def about_today(request: Request, _: Device) -> dict:
        now = datetime.now(ZoneInfo(timezone_name))
        try:
            asked = request.query_params.get("dia")
            day = now.date() if asked is None else date.fromisoformat(asked)
        except ValueError:
            raise GlassesError(422, "peticion_invalida", "Ese día no existe.") from None
        return await today(store, day, ZoneInfo(timezone_name))

    async def about_me(_: Request, device: Device) -> dict:
        return {"aparato": device.id, "nombre": device.name, "tipo": device.kind.value}

    async def last_backup(_: Request, __: Device) -> Response:
        newest = None if backups is None else await asyncio.to_thread(backups.newest)
        if newest is None:
            raise GlassesError(404, "sin_respaldo", "Todavía no hay ningún respaldo.")
        return FileResponse(newest, media_type="application/octet-stream", filename=newest.name)

    app.add_api_route(STATE_PATH, mine(state), methods=["GET"])
    app.add_api_route(CHANGES_PATH, mine(changes), methods=["GET"])
    app.add_api_route(THINGS_PATH, mine(put), methods=["POST"])
    app.add_api_route(FILES_PATH, mine(check_file), methods=["HEAD"])
    app.add_api_route(FILES_PATH, mine(send_file), methods=["GET"])
    app.add_api_route(FILES_PATH, mine(take_file), methods=["PUT"])
    app.add_api_route(BACKUP_PATH, mine(last_backup), methods=["GET"])
    app.add_api_route(TODAY_PATH, mine(about_today, shares=False), methods=["GET"])
    app.add_api_route(ME_PATH, mine(about_me, shares=False), methods=["GET"])


def _read(value: ThingBody) -> Thing | None:
    try:
        kind = Kind(value.kind)
    except ValueError:
        return None
    file = value.file
    return Thing(kind, value.id, value.body,
                 None if file is None else FileRef(file.sha256, file.suffix, file.size))


def _length(request: Request) -> int:
    try:
        size = int(request.headers["content-length"])
    except (KeyError, ValueError):
        raise GlassesError(411, "falta_tamano", "Falta decir cuánto pesa el archivo.") from None
    if not 0 <= size <= MAX_FILE_BYTES:
        raise GlassesError(413, "archivo_grande", "Ese archivo pesa demasiado.")
    return size
