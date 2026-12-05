"""Controlador de la superficie Estado (C9): lógica PURA, sin Qt.

Coordina `PresentationFacade.get_status()` y la vista Brasa «Serenidad».
Principios vinculantes (Rev 2 de Fable + resoluciones del usuario):

- SOLO LECTURAS: Estado no tiene mutaciones. «Actualizar estado» relee las
  fuentes tipadas; jamás sondea OpenAI/Ollama, jamás envía un toast, jamás
  reinicia el scheduler, jamás modifica configuración ni repara nada.
- Visibilidad explícita (estándar C7/C8): arranca OCULTO sin consultar;
  `on_shown` idempotente con exactamente una carga; oculto = cero consultas y
  cero renders, con purga de la vista (las cifras de gasto no persisten en
  widgets ocultos).
- HONESTIDAD TEMPORAL: la disponibilidad del proveedor es HISTÓRICA (última
  señal real); toda copy la presenta en pasado. Nada afirma entrega física de
  notificaciones ni disponibilidad en presente.
- Última lectura buena: un fallo de actualización conserva las tarjetas
  previas con aviso honesto; la primera carga fallida muestra ERROR_SIN_DATOS
  (banner + esqueleto sereno, sin tarjetas inventadas).
- Copias humanas CERRADAS y byte-idénticas a la Rev 2; el resumen JAMÁS dice
  «Todo en orden» con un problema activo.
- La brasa NO se toca: este controlador no conoce `set_ember` (fuente única
  del boot y los eventos globales).
- `cifrado_protegido` es True siempre que la app está abierta (el Gate
  garantiza la clave antes de abrir nada); C9 no define copy alternativa.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from asuna.interfaces.presentation.dtos import StatusDTO
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.runtime import (
    AvisosEstado,
    StatusCompleteness,
    VigilanciaEstado,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Copy CERRADA (byte-idéntica a la Rev 2 «Serenidad» + resolución O-1)
# ---------------------------------------------------------------------------

RESUMEN_CALMA = "Todo en orden. Sigo aquí contigo."
RESUMEN_ATENCION = "Hay algo que quiero contarte; sigo aquí contigo."
RESUMEN_SIN_CONEXION = "No pude conectar para conversar, pero sigo aquí contigo."
RESUMEN_CARGANDO = "Un momento…"

_TITULOS = (
    "CONVERSACIÓN",
    "RECORDATORIOS Y AVISOS",
    "MEMORIA",
    "CUIDADO DEL GASTO",
)

# (proveedor, disponibilidad) → (frase, meta). Semántica de ÚLTIMA SEÑAL.
_CONVERSACION_COPY = {
    ("nube", "disponible"): (
        "Converso contigo a través de la nube.",
        "Respondió en nuestra última conversación.",
    ),
    ("local", "disponible"): (
        "Converso contigo desde esta computadora, sin salir de ella.",
        "Respondió en nuestra última conversación.",
    ),
    ("nube", "sin_conexion"): (
        "No pude conectar con la nube en nuestro último intento.",
        "Puedes actualizar el estado después o intentar conversar otra vez.",
    ),
    ("local", "sin_conexion"): (
        "El modelo local no respondió en nuestro último intento.",
        "Cuando vuelva a estar disponible, seguimos.",
    ),
    # Resolución O-1: el proveedor respondió con fallo (timeout/límite/auth).
    ("nube", "no_disponible"): (
        "El servicio de conversación no respondió en nuestro último intento.",
        "Puedes actualizar el estado después o intentar conversar otra vez.",
    ),
    ("local", "no_disponible"): (
        "El modelo local no respondió en nuestro último intento.",
        "Cuando vuelva a estar disponible, seguimos.",
    ),
}
_CONVERSACION_DESCONOCIDA = (
    "Todavía no tengo una señal reciente de la conversación.",
    "Lo sabré cuando conversemos.",
)

_VIGILANCIA_COPY = {
    VigilanciaEstado.ACTIVA: (
        "Vigilo tus recordatorios en esta computadora.", None,
    ),
    VigilanciaEstado.DETENIDA: (
        "La vigilancia de recordatorios está detenida.",
        # Texto neutro (checkpoint Shoko): «Reinicia Shoko» se confundiría
        # con el intent de reinicio de presencia; reiniciar es un acto
        # técnico sobre la aplicación.
        "Tus recordatorios siguen guardados. Reinicia la aplicación para "
        "reanudarla.",
    ),
    VigilanciaEstado.DESCONOCIDA: (
        "Todavía estoy preparando la vigilancia de recordatorios.", None,
    ),
}

_AVISOS_COPY = {
    AvisosEstado.PREPARADOS: (
        "Los avisos del sistema están preparados.",
        "Que aparezcan depende también de Windows.",
    ),
    AvisosEstado.ULTIMO_INTENTO_NO_ACEPTADO: (
        "Windows no aceptó el último aviso que intenté mostrar.",
        "Tus recordatorios siguen visibles aquí.",
    ),
    AvisosEstado.DESCONOCIDOS: (
        "Todavía no tengo una señal reciente de los avisos.", None,
    ),
}

_MEMORIA_FRASE = "Tus recuerdos están cifrados y protegidos en esta computadora."

_GASTO_COPY = {
    "permitido": (
        "Vamos bien: el uso de la nube está dentro de los límites que "
        "elegiste.",
        None,
    ),
    "advertencia": (
        "Nos estamos acercando a uno de los límites que elegiste.",
        "Si se alcanza, dejaré de usar la nube hasta que ese periodo se "
        "renueve.",
    ),
    "bloqueado": (
        "Alcanzamos uno de los límites; dejé de usar la nube para cuidar tu "
        "gasto.",
        "Todo lo local sigue funcionando. La nube volverá cuando se renueve "
        "ese periodo.",
    ),
}

BANNER_PARCIAL = "Una parte de mí no responde; sigo aquí contigo."
BANNER_FALLO = "No pude actualizar el estado; puedes intentarlo de nuevo."
PIE_ACTUALIZADO = "Actualizado hace un momento."
PIE_ULTIMA_LECTURA = "Última lectura disponible."

# Línea técnica de Conversación (variantes CERRADAS de la Rev 2 + O-1; para
# `local` con fallo del proveedor se parametriza el patrón aprobado
# «{Proveedor} · último intento sin respuesta»).
_TECNICA_CONVERSACION = {
    ("nube", "disponible"): "Nube · última señal disponible",
    ("local", "disponible"): "Local · última señal disponible",
    ("nube", "sin_conexion"): "Último intento sin conexión",
    ("local", "sin_conexion"): "Último intento sin conexión",
    ("nube", "no_disponible"): "Nube · último intento sin respuesta",
    ("local", "no_disponible"): "Local · último intento sin respuesta",
}
_TECNICA_SIN_SENAL = "Sin señal reciente"


# ---------------------------------------------------------------------------
# Snapshot inmutable (repr SIN cifras)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StatusCard:
    """Una promesa: título en versalitas + frase + metas + punto de atención."""

    titulo: str
    frase: str
    metas: tuple[str, ...] = ()
    punto_ambar: bool = False


@dataclass(frozen=True)
class StatusDetalles:
    """Las CINCO líneas del plegable técnico (cifras SOLO aquí)."""

    conversacion: str
    gasto_dia: str
    gasto_mes: str
    zona: str
    actualizado: str

    def __repr__(self) -> str:  # sin cifras
        return "StatusDetalles()"

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class StatusSnapshot:
    """Estado inmutable que consume la vista. Repr SIN cifras de gasto."""

    contexto: str
    banner: str | None = None
    tarjetas: tuple[StatusCard, ...] = ()
    detalles: StatusDetalles | None = None
    pie: str | None = None
    cargando: bool = False
    actualizando: bool = False

    def __repr__(self) -> str:
        return (
            f"StatusSnapshot(tarjetas={len(self.tarjetas)}, "
            f"banner={self.banner is not None}, "
            f"cargando={self.cargando}, actualizando={self.actualizando})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class StatusState(enum.Enum):
    INITIALIZING = "initializing"
    READY = "ready"
    CLOSING = "closing"
    CLOSED = "closed"


class StatusFacadePort(Protocol):
    @property
    def events(self) -> EventBus: ...

    async def get_status(self) -> StatusDTO: ...


class StatusViewPort(Protocol):
    def render(self, snapshot: StatusSnapshot) -> None: ...

    def purge(self) -> None: ...


Spawn = Callable[["Coroutine[Any, Any, None]"], "asyncio.Task[Any]"]

# Eventos que provocan una recarga COALESCIDA con Estado visible. Jamás un
# temporizador: solo transiciones reales ya existentes en el bus.
_REFRESH_EVENTS = (
    EventKind.PROVIDER_AVAILABILITY_CHANGED,
    EventKind.RUNTIME_STATE_CHANGED,
    EventKind.REMINDERS_CHANGED,
    EventKind.BUDGET_CHANGED,
)


class SnapshotInvalidoError(Exception):
    """La lectura de estado violó un invariante CERRADO (presupuesto con
    estado desconocido, cifrado no protegido tras el Gate, cifras inválidas).
    `motivo` es un token cerrado y seguro (jamás contenido ni cifras)."""

    def __init__(self, motivo: str) -> None:
        super().__init__(motivo)
        self.motivo = motivo

    def __repr__(self) -> str:
        return f"SnapshotInvalidoError({self.motivo!r})"


def _mxn(gastado: str, limite: str) -> str:
    """Formato FIJO `$G de $L MXN` con dos decimales; sin porcentajes ni
    barras. FAIL-CLOSED: un valor no numérico, NaN, Infinity, un gasto
    negativo o un límite no positivo invalidan la lectura completa — jamás
    se presentan `$NaN`, `$Infinity` ni cifras falsas."""
    try:
        g = Decimal(gastado)
        l = Decimal(limite)
    except (InvalidOperation, ValueError, TypeError):
        raise SnapshotInvalidoError("cifra_no_numerica") from None
    if g.is_nan() or l.is_nan() or g.is_infinite() or l.is_infinite():
        raise SnapshotInvalidoError("cifra_no_finita")
    if g < 0:
        raise SnapshotInvalidoError("gasto_negativo")
    if l <= 0:
        raise SnapshotInvalidoError("limite_no_positivo")
    g = g.quantize(Decimal("0.01"))
    l = l.quantize(Decimal("0.01"))
    return f"${g} de ${l} MXN"


def _tarjetas_de(dto: StatusDTO) -> tuple[StatusCard, ...]:
    clave = (dto.proveedor.proveedor, dto.proveedor.disponibilidad)
    conv_frase, conv_meta = _CONVERSACION_COPY.get(
        clave, _CONVERSACION_DESCONOCIDA
    )
    vig_frase, vig_meta = _VIGILANCIA_COPY[dto.vigilancia]
    avi_frase, avi_meta = _AVISOS_COPY[dto.avisos]
    # El estado YA fue validado por `snapshot_de` (cerrado): acceso directo,
    # jamás «permitido» como fallback de un estado desconocido.
    gasto_frase, gasto_meta = _GASTO_COPY[dto.presupuesto.estado]
    metas_recordatorios = tuple(
        m for m in (vig_meta, avi_frase, avi_meta) if m
    )
    return (
        StatusCard(
            titulo=_TITULOS[0], frase=conv_frase,
            metas=(conv_meta,) if conv_meta else (),
        ),
        StatusCard(
            titulo=_TITULOS[1], frase=vig_frase, metas=metas_recordatorios,
            punto_ambar=(
                dto.vigilancia is VigilanciaEstado.DETENIDA
                or dto.avisos is AvisosEstado.ULTIMO_INTENTO_NO_ACEPTADO
            ),
        ),
        StatusCard(titulo=_TITULOS[2], frase=_MEMORIA_FRASE),
        StatusCard(
            titulo=_TITULOS[3], frase=gasto_frase,
            metas=(gasto_meta,) if gasto_meta else (),
            punto_ambar=dto.presupuesto.estado in ("advertencia", "bloqueado"),
        ),
    )


def _problemas(dto: StatusDTO) -> set[str]:
    out: set[str] = set()
    if dto.vigilancia is VigilanciaEstado.DETENIDA:
        out.add("vigilancia")
    if dto.avisos is AvisosEstado.ULTIMO_INTENTO_NO_ACEPTADO:
        out.add("avisos")
    if dto.presupuesto.estado == "bloqueado":
        out.add("gasto")
    if dto.proveedor.disponibilidad in ("sin_conexion", "no_disponible"):
        out.add("proveedor")
    if dto.completitud is StatusCompleteness.PARCIAL:
        out.add("parcial")
    return out


def _resumen_de(dto: StatusDTO) -> str:
    """El resumen JAMÁS es de calma con un problema activo (regla E)."""
    problemas = _problemas(dto)
    if not problemas:
        return RESUMEN_CALMA
    if (
        problemas == {"proveedor"}
        and dto.proveedor.disponibilidad == "sin_conexion"
    ):
        return RESUMEN_SIN_CONEXION
    return RESUMEN_ATENCION


def _banner_de(dto: StatusDTO) -> str | None:
    """Máximo UN banner; jerarquía: vigilancia detenida > gasto bloqueado >
    aviso no aceptado > parcial. El banner reutiliza la frase APROBADA de la
    tarjeta correspondiente (jamás copy inventada). D (sin conexión) no lleva
    banner: el resumen y la tarjeta ya lo dicen."""
    problemas = _problemas(dto)
    if "vigilancia" in problemas:
        return _VIGILANCIA_COPY[VigilanciaEstado.DETENIDA][0]
    if "gasto" in problemas:
        return _GASTO_COPY["bloqueado"][0]
    if "avisos" in problemas:
        return _AVISOS_COPY[AvisosEstado.ULTIMO_INTENTO_NO_ACEPTADO][0]
    if "parcial" in problemas:
        return BANNER_PARCIAL
    return None


def _detalles_de(dto: StatusDTO) -> StatusDetalles:
    clave = (dto.proveedor.proveedor, dto.proveedor.disponibilidad)
    linea = _TECNICA_CONVERSACION.get(clave, _TECNICA_SIN_SENAL)
    return StatusDetalles(
        conversacion=linea,
        gasto_dia=_mxn(
            dto.presupuesto.gastado_dia_mxn, dto.presupuesto.limite_dia_mxn
        ),
        gasto_mes=_mxn(
            dto.presupuesto.gastado_mes_mxn, dto.presupuesto.limite_mes_mxn
        ),
        zona=dto.zona_horaria,
        actualizado="hace un momento",
    )


def snapshot_de(dto: StatusDTO, *, pie: str = PIE_ACTUALIZADO) -> StatusSnapshot:
    """Construcción PURA y VALIDADA del snapshot desde el DTO (tablas
    cerradas). FAIL-CLOSED: un estado de presupuesto fuera de
    permitido/advertencia/bloqueado, `cifrado_protegido=False` (violación de
    invariante tras el Gate: la afirmación de protección JAMÁS se renderiza
    sin respaldo) o cifras inválidas lanzan `SnapshotInvalidoError` — la
    lectura completa se trata como fallo (última lectura buena o
    ERROR_SIN_DATOS), sin copy inventada."""
    if dto.presupuesto.estado not in _GASTO_COPY:
        raise SnapshotInvalidoError("presupuesto_desconocido")
    if not dto.cifrado_protegido:
        raise SnapshotInvalidoError("cifrado_no_protegido")
    detalles = _detalles_de(dto)  # valida las cifras (fail-closed)
    return StatusSnapshot(
        contexto=_resumen_de(dto),
        banner=_banner_de(dto),
        tarjetas=_tarjetas_de(dto),
        detalles=detalles,
        pie=pie,
    )


_CARGANDO = StatusSnapshot(contexto=RESUMEN_CARGANDO, cargando=True)
_ERROR_SIN_DATOS = StatusSnapshot(
    contexto=RESUMEN_CARGANDO, banner=BANNER_FALLO, cargando=True,
)


class StatusController:
    def __init__(
        self,
        facade: StatusFacadePort,
        view: StatusViewPort,
        spawn: Spawn,
        *,
        log: logging.Logger | None = None,
    ) -> None:
        self._facade = facade
        self._view = view
        self._spawn = spawn
        self._log = log if log is not None else logger

        self._state = StatusState.INITIALIZING
        self._visible = False
        self._last_dto: StatusDTO | None = None
        self._loading_gen: int | None = None
        self._load_gen = 0
        self._refresh_pending = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._unsubscribes: list[Callable[[], None]] = []
        # Tarea ÚNICA de cierre: la comparten todos los llamadores de aclose.
        self._close_task: asyncio.Task[None] | None = None

    @property
    def state(self) -> StatusState:
        return self._state

    # ------------------------------------------------------------------
    # API pública (síncrona)
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Suscribe eventos y queda en reposo SIN cargar (arranca oculto)."""
        if self._state is not StatusState.INITIALIZING:
            return
        for kind in _REFRESH_EVENTS:
            self._unsubscribes.append(
                self._facade.events.subscribe(kind, self._on_event)
            )
        self._state = StatusState.READY

    def on_shown(self) -> None:
        """Transición real hidden→shown: exactamente una carga. Idempotente."""
        if self._closing_or_closed() or self._visible:
            return
        self._visible = True
        self.refresh()

    def on_hidden(self) -> None:
        """SÍNCRONO: invalida la generación, cancela cargas y purga la vista
        (las cifras de gasto no permanecen en widgets ocultos). Oculto = cero
        consultas y cero renders."""
        if self._closing_or_closed():
            return
        self._visible = False
        self._bump()
        self._refresh_pending = False
        self._cancel_tasks()
        try:
            self._view.purge()
        except Exception as error:  # noqa: BLE001
            self._log.error(
                "Purga de Estado falló (%s).", type(error).__name__
            )

    def refresh(self) -> None:
        """«Actualizar estado»: relee las fuentes tipadas. SOLO lectura; sin
        sondas, sin toasts, sin reinicios, sin escrituras. Coalescida."""
        if self._closing_or_closed() or not self._visible:
            return
        if self._load_in_flight():
            self._refresh_pending = True
            return
        gen = self._bump()
        # Marcar la carga EN VUELO de forma síncrona: un segundo refresh
        # inmediato coalesce (jamás dos lecturas paralelas).
        self._loading_gen = gen
        if self._last_dto is None:
            self._render(_CARGANDO)
        else:
            self._render(self._actualizando_snapshot())
        self._launch(self._do_load(gen))

    async def aclose(self) -> None:
        """Cierre CONCURRENTE real (patrón robusto del lifecycle): todos los
        llamadores comparten UNA única tarea de limpieza protegida con shield
        y la esperan hasta CLOSED. La limpieza (desuscribir, invalidar
        generaciones, cancelar y esperar lecturas, purgar la vista, vaciar
        tareas, CLOSED) corre exactamente una vez; cancelaciones exteriores,
        incluso repetidas, jamás la interrumpen y se propagan SOLO después.
        Tras CLOSED es no-op."""
        if self._state is StatusState.CLOSED:
            return
        task = self._close_task
        if task is None or task.done():
            task = asyncio.ensure_future(self._run_close())
            self._close_task = task
        cancelled: asyncio.CancelledError | None = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                cancelled = exc  # la limpieza compartida sigue; se re-espera
        # Observar SIEMPRE el resultado (sin «never retrieved»); solo el tipo.
        error = None if task.cancelled() else task.exception()
        if error is not None:
            self._log.error(
                "Cierre de Estado con error (%s).", type(error).__name__
            )
        if cancelled is not None:
            raise cancelled

    async def _run_close(self) -> None:
        """La limpieza del cierre, en una sola tarea compartida (nadie la
        cancela: los llamadores solo cancelan su propia espera)."""
        self._state = StatusState.CLOSING
        self._visible = False
        for off in self._unsubscribes:
            try:
                off()
            except Exception:  # noqa: BLE001
                pass
        self._unsubscribes = []
        self._bump()
        self._cancel_tasks()
        pending = [t for t in self._tasks if not t.done()]
        if pending:
            # Nadie puede cancelarnos (los callers cancelan su shield, no
            # esta tarea): la espera simple basta y no deja huérfanas.
            await asyncio.gather(*pending, return_exceptions=True)
        self._last_dto = None
        try:
            self._view.purge()
        except Exception as error:  # noqa: BLE001
            self._log.error(
                "Purga de Estado falló (%s).", type(error).__name__
            )
        self._state = StatusState.CLOSED

    # ------------------------------------------------------------------
    # Trabajador async (SOLO lectura, cancelable)
    # ------------------------------------------------------------------

    async def _do_load(self, gen: int) -> None:
        if gen != self._load_gen:
            return  # generación obsoleta: jamás toca el estado de otra carga
        try:
            dto = await self._facade.get_status()
        except asyncio.CancelledError:
            if self._loading_gen == gen:
                self._loading_gen = None
            raise
        except Exception as error:  # noqa: BLE001 - fallo CERRADO
            if self._loading_gen == gen:
                self._loading_gen = None
            self._log.error(
                "No pude leer el estado (%s).", type(error).__name__
            )
            if self._discard(gen):
                return
            self._render_fallo()
            self._maybe_coalesced_refresh()
            return
        if self._loading_gen == gen:
            self._loading_gen = None
        if self._discard(gen):
            return
        # Frontera de validación: el snapshot se construye y VALIDA antes de
        # reemplazar la última lectura buena; un DTO inválido jamás la pisa.
        try:
            snap = snapshot_de(dto)
        except SnapshotInvalidoError as error:
            self._log.error(
                "Lectura de estado inválida (%s).", error.motivo
            )
            self._render_fallo()
            self._maybe_coalesced_refresh()
            return
        self._last_dto = dto
        self._render(snap)
        self._maybe_coalesced_refresh()

    def _render_fallo(self) -> None:
        """Fallo CERRADO de lectura: última lectura buena con aviso honesto,
        o ERROR_SIN_DATOS sin tarjetas inventadas."""
        if self._last_dto is not None:
            base = snapshot_de(self._last_dto, pie=PIE_ULTIMA_LECTURA)
            self._render(StatusSnapshot(
                contexto=base.contexto, banner=BANNER_FALLO,
                tarjetas=base.tarjetas, detalles=base.detalles,
                pie=base.pie,
            ))
        else:
            self._render(_ERROR_SIN_DATOS)

    # ------------------------------------------------------------------
    # Eventos
    # ------------------------------------------------------------------

    def _on_event(self, _payload: object) -> None:
        if self._closing_or_closed() or not self._visible:
            return  # oculto: cero consultas/renders
        if self._load_in_flight():
            self._refresh_pending = True
            return
        self.refresh()

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------

    def _actualizando_snapshot(self) -> StatusSnapshot:
        assert self._last_dto is not None
        base = snapshot_de(self._last_dto)
        return StatusSnapshot(
            contexto=base.contexto, banner=base.banner,
            tarjetas=base.tarjetas, detalles=base.detalles,
            pie=base.pie, actualizando=True,
        )

    def _discard(self, gen: int) -> bool:
        return (
            self._closing_or_closed()
            or gen != self._load_gen
            or not self._visible
        )

    def _maybe_coalesced_refresh(self) -> None:
        if (
            self._refresh_pending
            and not self._closing_or_closed()
            and self._visible
            and not self._load_in_flight()
        ):
            self._refresh_pending = False
            self.refresh()

    def _load_in_flight(self) -> bool:
        return (
            self._loading_gen is not None
            and self._loading_gen == self._load_gen
        )

    def _bump(self) -> int:
        self._load_gen += 1
        return self._load_gen

    def _closing_or_closed(self) -> bool:
        return self._state in (StatusState.CLOSING, StatusState.CLOSED)

    def _launch(self, coro: "Coroutine[Any, Any, None]") -> None:
        task = self._spawn(coro)
        self._tasks.add(task)
        task.add_done_callback(self._observe_done)

    def _observe_done(self, task: "asyncio.Task[Any]") -> None:
        """Observa SIEMPRE el desenlace (sin «Task exception was never
        retrieved»): registra a lo sumo el TIPO seguro; jamás contenido."""
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self._log.error(
                "Tarea de Estado terminó con error (%s).",
                type(error).__name__,
            )

    def _cancel_tasks(self) -> None:
        for task in list(self._tasks):
            if not task.done():
                task.cancel()

    def _render(self, snapshot: StatusSnapshot) -> None:
        if not self._visible and not self._closing_or_closed():
            return
        if self._closing_or_closed():
            return
        try:
            self._view.render(snapshot)
        except Exception as error:  # noqa: BLE001 - aislamiento deliberado
            self._log.error(
                "Render de Estado falló (%s).", type(error).__name__
            )
