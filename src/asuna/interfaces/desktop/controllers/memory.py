"""Controlador de la Memoria Desktop (C8): lógica PURA, sin Qt.

Coordina `PresentationFacade` y la vista Brasa «Confianza». Los widgets nunca
acceden al núcleo ni a SQLite: consumen snapshots inmutables (repr REDACTADOS)
y emiten intenciones. Principios vinculantes:

- Visibilidad explícita (estándar C7): arranca OCULTO sin consultar ni
  descifrar; `on_shown` idempotente con exactamente una recarga; `on_hidden`
  síncrono purga estado y vista ANTES de programar rechazos asíncronos.
- CONCESIÓN DE EXPOSICIÓN única: al revelar nace un plazo de 60 s (reloj
  MONOTÓNICO inyectable) que cubre detalle, editor, vista previa y
  confirmaciones (normal, reforzada y de olvido). Entrar al editor NO renueva
  el plazo. Aviso al entrar en los últimos 10 s; al vencer: purga total,
  cancelación best-effort de la propuesta de `memoria-ui` y regreso al velo.
- Lecturas CANCELABLES (inventario, revelado) vs. mutaciones PROTEGIDAS
  (proponer/confirmar/rechazar/olvidar/compensar): una mutación jamás se
  cancela a ciegas; se drena con shield hasta su resultado estructurado. Un
  resultado tardío (oculto/generación obsoleta) nunca se renderiza; si creó
  una propuesta, se compensa cancelándola de inmediato (sin exclusión).
- Copias humanas CERRADAS (R-1): los estados tipados de la fachada se
  traducen aquí; jamás se muestra texto técnico ni contenido en logs/repr.
- PAGINACIÓN real (consolidación pre-voz): el inventario llega por páginas
  keyset acotadas en SQL (`get_memory_inventory_page`, 50 por página). La
  primera visita carga UNA página; «Cargar más» pide la siguiente con el
  cursor vigente; un refresco (mutación/evento) recarga desde la primera
  conservando el número de páginas ya expandidas, así orden y cursor siguen
  coherentes. Una página tardía (oculto, recargado o cursor distinto) jamás
  se aplica; ocultar vuelve a una sola página.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from asuna.interfaces.desktop.controllers.paginacion import PaginacionView
from asuna.interfaces.presentation.dtos import (
    ConfirmCardDTO,
    MemoriaCursorDTO,
    MemoryCorrectionResult,
    MemoryDetailDTO,
    MemoryDisclosureProfile,
    MemoryInventoryPageDTO,
)
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.refs import CandidateRef, PendingActionRef
from asuna.interfaces.presentation.results import CommandStatus

logger = logging.getLogger(__name__)

EXPOSURE_SECONDS = 60.0   # duración de la concesión de exposición
WARNING_SECONDS = 50.0    # aviso en los últimos 10 s

# Espejo del tope del núcleo (MAX_CONTENT_CHARS): defensa previa a la fachada.
MAX_CONTENT_CHARS = 2000

# Tabla CERRADA de copias humanas (R-1): sin str(exception) ni texto técnico.
_CORRECTION_COPY = {
    "stale": "Ese recuerdo cambió; ábrelo otra vez para corregirlo.",
    "gone": "Ese recuerdo ya no está; actualicé el inventario.",
    "credential_rejected": (
        "Eso parece una credencial; mejor guárdala en tu gestor de contraseñas."
    ),
    "invalid_content": "El recuerdo debe tener entre 1 y 2000 caracteres.",
    "rate_limited": (
        "Ahorita no te interrumpo con más propuestas; inténtalo en un rato."
    ),
    "pending_exists": (
        "Hay una propuesta pendiente; resuélvela antes de proponer otra."
    ),
    "unavailable": "Ahora no puedo hacer cambios en tu memoria.",
    "reject_failed": "No pude procesar el rechazo; inténtalo de nuevo.",
    "cancel_failed": "No pude cancelarla; inténtalo de nuevo.",
    "duplicate": "Ya tienes otro recuerdo igual; este no cambió.",
    # STALE al confirmar: la referencia ya no era la propuesta viva y nada
    # mutó. Neutral: STALE no permite saber la causa.
    "not_current": "Esa confirmación ya no estaba vigente; no cambié nada.",
}
# Confirmaciones que no corrigieron nada y cuya referencia ya no es la
# propuesta viva (consumida o no vigente) → copia de `_CORRECTION_COPY`.
_CONSUMED_COPY = {
    CommandStatus.DUPLICATE: "duplicate",
    CommandStatus.OBSOLETE: "stale",
    CommandStatus.GONE: "gone",
    CommandStatus.STALE: "not_current",
}
_REVEAL_STALE = "Ese recuerdo cambió; te muestro cómo está ahora."
_FORGET_OK = "Listo, lo olvidé."
_FORGET_STALE = "Ese recuerdo cambió; no lo olvidé."
_FORGET_GONE = "Ese recuerdo ya no estaba; actualicé el inventario."
_CORRECT_OK = "Hecho, lo corregí."
_EXPIRED_EDITING = "Se ocultó por tiempo; ábrelo otra vez para seguir."
_LOAD_ERROR = "No pude abrir tu memoria."
_LOAD_MORE_ERROR = "No pude cargar más recuerdos."

_CATEGORY_ORDER = (
    "cotidiano", "personas", "salud", "finanzas", "relaciones",
    "ubicacion", "otros",
)
_CATEGORY_HUMAN = {
    "cotidiano": "Cotidiano", "personas": "Personas", "salud": "Salud",
    "finanzas": "Finanzas", "relaciones": "Relaciones",
    "ubicacion": "Ubicación", "otros": "Otros",
}
_LEVEL_HUMAN = {
    "everyday": "Cotidiano",
    "personal": "Recuerdo personal",
    "private": "Recuerdo protegido",
    "highly_sensitive": "Recuerdo especialmente protegido",
}
_MES_ABBR = (
    "ene", "feb", "mar", "abr", "may", "jun",
    "jul", "ago", "sep", "oct", "nov", "dic",
)
_MES_FULL = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
    "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)


def _short_date(fecha_iso: str) -> str:
    try:
        d = datetime.strptime(fecha_iso, "%Y-%m-%d").date()
    except ValueError:
        return ""
    return f"{d.day} {_MES_ABBR[d.month - 1]}"


def _long_date(fecha_iso: str) -> str:
    try:
        d = datetime.strptime(fecha_iso, "%Y-%m-%d").date()
    except ValueError:
        return ""
    return f"{d.day} de {_MES_FULL[d.month - 1]}"


class MemoryState(enum.Enum):
    INITIALIZING = "initializing"
    READY = "ready"
    REVEALED = "revealed"                   # concesión de exposición activa
    ACCESS_PROMPT = "access_prompt"         # reforzada de acceso (HS)
    EDITING = "editing"                     # editor de corrección (en concesión)
    PENDING_CONFIRMATION = "pending_confirmation"  # tarjeta de corrección
    FORGET_PROMPT = "forget_prompt"         # tarjeta de olvido
    ERROR = "error"
    UNAVAILABLE = "unavailable"             # servicio de memoria no disponible
    CLOSING = "closing"
    CLOSED = "closed"


# Estados que forman parte de la concesión de exposición (contenido a la vista).
_EXPOSED = frozenset({
    MemoryState.REVEALED, MemoryState.EDITING,
    MemoryState.PENDING_CONFIRMATION, MemoryState.FORGET_PROMPT,
})


# ---------------------------------------------------------------------------
# Snapshots inmutables (repr/str redactados donde hay contenido)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MemoryItemView:
    """Fila del inventario. `etiqueta` SOLO para everyday (perfil Desktop);
    `nivel` es el texto humano del velo. `candidate` transporta los metadatos
    internos (id+versión) para las intenciones; jamás se muestran."""

    candidate: CandidateRef
    etiqueta: str
    protegido: bool
    nivel: str
    fecha: str
    revision_line: str | None = None
    revelado: bool = False

    def __repr__(self) -> str:  # sin etiqueta (puede ser contenido everyday)
        return (
            f"MemoryItemView(protegido={self.protegido}, "
            f"nivel={self.nivel!r}, revelado={self.revelado})"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class MemoryGroupView:
    """Grupo por categoría. `filas` son las CARGADAS (páginas a la vista);
    `total` es el total activo de la categoría en almacenamiento."""

    categoria: str
    filas: tuple[MemoryItemView, ...]
    total: int = 0

    def __repr__(self) -> str:
        return (
            f"MemoryGroupView(categoria={self.categoria!r}, "
            f"filas={len(self.filas)}, total={self.total})"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class MemoryDetailView:
    """Detalle revelado (contenido EFÍMERO). Repr sin contenido."""

    memory_id: str
    contenido: str
    encabezado: str
    revision_line: str | None
    expira_pronto: bool = False

    def __repr__(self) -> str:
        return (
            f"MemoryDetailView(expira_pronto={self.expira_pronto})"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class AccessPromptView:
    """Tarjeta de acceso reforzado (highly_sensitive)."""

    procesando: bool = False
    puede_confirmar: bool = True


@dataclass(frozen=True)
class MemoryEditorView:
    """Editor de corrección (borrador EFÍMERO). Repr sin contenido.
    `expira_pronto` refleja la MISMA concesión de exposición del detalle:
    entrar al editor no renueva el plazo."""

    contenido: str
    ocupado: bool = False
    aviso: str | None = None
    expira_pronto: bool = False

    def __repr__(self) -> str:
        return f"MemoryEditorView(ocupado={self.ocupado})"

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class MemoryConfirmationView:
    """Tarjeta de confirmación de corrección. Repr sin líneas. `expira_pronto`
    refleja la misma concesión de exposición (la vista previa contiene
    contenido)."""

    lineas: tuple[str, ...]
    reforzada: bool = False
    procesando: bool = False
    puede_confirmar: bool = True
    expira_pronto: bool = False

    def __repr__(self) -> str:
        return (
            f"MemoryConfirmationView(lineas={len(self.lineas)}, "
            f"reforzada={self.reforzada}, procesando={self.procesando})"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class ForgetPromptView:
    procesando: bool = False


@dataclass(frozen=True)
class MemorySnapshot:
    """Estado inmutable que consume la vista. Repr sin contenido."""

    estado: MemoryState
    contexto: str = ""
    grupos: tuple[MemoryGroupView, ...] = ()
    detalle: MemoryDetailView | None = None
    acceso: AccessPromptView | None = None
    editor: MemoryEditorView | None = None
    confirmacion: MemoryConfirmationView | None = None
    olvido: ForgetPromptView | None = None
    aviso: str | None = None
    cargando: bool = False
    ocupado: bool = False
    # Pista de restauración de foco (metadatos seguros, jamás contenido):
    # "fila:<memory_id>" | "grupo:<categoría humana>" | "cargar_mas" | None.
    foco: str | None = None
    paginacion: PaginacionView = PaginacionView()

    def __repr__(self) -> str:
        return (
            f"MemorySnapshot(estado={self.estado.value!r}, "
            f"grupos={len(self.grupos)}, detalle={self.detalle is not None}, "
            f"editor={self.editor is not None}, "
            f"confirmacion={self.confirmacion is not None}, "
            f"olvido={self.olvido is not None}, ocupado={self.ocupado})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# ---------------------------------------------------------------------------
# Puertos inyectables
# ---------------------------------------------------------------------------


class MemoryViewPort(Protocol):
    def render(self, snapshot: MemorySnapshot) -> None: ...

    def purge(self) -> None:
        """Scrub Qt inmediato del contenido visible (privacidad)."""
        ...


class MemoryFacadePort(Protocol):
    @property
    def events(self) -> EventBus: ...

    async def get_memory_inventory_page(
        self,
        profile: MemoryDisclosureProfile = ...,
        cursor: MemoriaCursorDTO | None = None,
    ) -> MemoryInventoryPageDTO: ...

    async def reveal_memory(
        self, ref: CandidateRef, reinforced_ok: bool = False
    ) -> Any: ...

    async def forget_memory(self, ref: CandidateRef) -> CommandStatus: ...

    async def propose_memory_correction(
        self, ref: CandidateRef, texto: str
    ) -> MemoryCorrectionResult: ...

    async def confirm_pending_action(self, ref: PendingActionRef) -> Any: ...

    async def reject_pending_action(self, ref: PendingActionRef) -> Any: ...

    async def cancel_memory_correction(self) -> str: ...

    async def cancel_memory_ui_pending_best_effort(self) -> None: ...


Spawn = Callable[["Coroutine[Any, Any, None]"], "asyncio.Task[Any]"]


@dataclass(frozen=True)
class _Grant:
    """Concesión de exposición: la referencia revelada y su inicio MONOTÓNICO."""

    ref: CandidateRef
    detalle: MemoryDetailDTO
    inicio: float

    def __repr__(self) -> str:  # sin detalle
        return "_Grant()"


class MemoryController:
    def __init__(
        self,
        facade: MemoryFacadePort,
        view: MemoryViewPort,
        spawn: Spawn,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        delay: Callable[[float], Awaitable[None]] = asyncio.sleep,
        log: logging.Logger | None = None,
    ) -> None:
        self._facade = facade
        self._view = view
        self._spawn = spawn
        self._monotonic = monotonic
        self._delay = delay
        self._log = log if log is not None else logger

        self._state = MemoryState.INITIALIZING
        self._visible = False
        self._grupos: tuple[MemoryGroupView, ...] = ()
        self._index: dict[str, MemoryItemView] = {}
        self._total = 0              # activos en almacenamiento (no cargados)
        self._aviso: str | None = None

        # Paginación (páginas cargadas en orden; cursor de la siguiente).
        self._paginas: list[MemoryInventoryPageDTO] = []
        self._cursor: MemoriaCursorDTO | None = None
        self._paginas_objetivo = 1   # páginas a recargar tras un refresco
        self._cargando_mas = False
        self._mas_gen = 0            # invalida «cargar más» obsoletos
        self._aviso_paginas: str | None = None

        # Concesión de exposición.
        self._grant: _Grant | None = None
        self._grant_gen = 0
        self._expira_pronto = False
        self._access_ref: CandidateRef | None = None
        self._editor_text: str | None = None
        self._editor_aviso: str | None = None
        self._pending_ref: PendingActionRef | None = None
        self._pending_lines: tuple[str, ...] = ()
        self._pending_reforzada = False

        # Pista de foco (restauración accesible; nunca contenido).
        self._foco_hint: str | None = None

        # Concurrencia (estándar C7): carga por generación; una sola mutación.
        self._busy = False
        self._loading_gen: int | None = None
        self._load_gen = 0
        self._refresh_pending = False

        self._tasks: set[asyncio.Task[Any]] = set()
        self._load_tasks: set[asyncio.Task[Any]] = set()
        self._unsubscribes: list[Callable[[], None]] = []

    @property
    def state(self) -> MemoryState:
        return self._state

    # ------------------------------------------------------------------
    # API pública (síncrona)
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Suscribe eventos y queda en reposo SIN cargar: arranca oculto y no
        consulta ni descifra hasta la primera visita."""
        if self._state is not MemoryState.INITIALIZING:
            return
        self._subscribe_events()
        self._state = MemoryState.READY

    def on_shown(self) -> None:
        """Transición real hidden→shown: exactamente una recarga. Idempotente."""
        if self._closing_or_closed() or self._visible:
            return
        self._visible = True
        self.refresh()

    def on_hidden(self) -> None:
        """SÍNCRONO: purga estado y vista ANTES de programar el rechazo
        asíncrono. Invalida generaciones, cancela lecturas, deja terminar las
        mutaciones (protegidas) y cancela best-effort la propuesta pendiente de
        `memoria-ui`."""
        if self._closing_or_closed():
            return
        self._visible = False
        self._bump_load()
        self._bump_grant()
        self._refresh_pending = False
        self._cancel_load_tasks()
        had_pending = self._pending_ref is not None
        self._clear_exposure()
        self._grupos = ()
        self._index = {}
        self._total = 0
        self._aviso = None
        self._reset_paginacion()
        self._state = MemoryState.READY
        try:
            self._view.purge()
        except Exception as error:  # noqa: BLE001
            self._log.error("Purga de la vista falló (%s).", type(error).__name__)
        if had_pending:
            self._launch_mut(self._do_cancel_pending_silent())

    def refresh(self) -> None:
        if self._closing_or_closed() or not self._visible:
            return
        if self._load_in_flight() or self._busy:
            self._refresh_pending = True
            return
        self._launch_load(self._do_load(self._bump_load()))

    def load_more(self) -> None:
        """«Cargar más»: pide la SIGUIENTE página con el cursor vigente. Solo
        visible, sin carga ni mutación en vuelo, con el inventario en reposo
        o con un detalle revelado (jamás bajo editor/tarjetas). Un segundo
        clic mientras carga se ignora (sin páginas duplicadas)."""
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._load_in_flight() or self._cargando_mas:
            return
        if self._state not in (MemoryState.READY, MemoryState.REVEALED):
            return
        cursor = self._cursor
        if cursor is None:
            return
        self._cargando_mas = True
        self._aviso_paginas = None
        self._mas_gen += 1
        # El foco se queda en el propio control mientras carga (no se pierde
        # al reconstruir la vista); al llegar la página pasa a la primera
        # fila nueva.
        self._foco_hint = "cargar_mas"
        self._render()
        self._foco_hint = None
        self._launch_load(
            self._do_load_more(self._load_gen, cursor, self._mas_gen)
        )

    def reveal(self, memory_id: str) -> None:
        """Acción explícita de Ver/Mostrar. Una sola revelación activa: revelar
        otra fila expira la concesión anterior."""
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        item = self._index.get(memory_id)
        if item is None:
            return
        if self._grant is not None or self._state in _EXPOSED:
            self._end_grant(aviso=None)  # revelar B cierra A (con velo)
        if self._state not in (MemoryState.READY, MemoryState.ERROR):
            return
        self._foco_hint = None  # empieza un flujo nuevo: sin pista vieja
        gen = self._bump_grant()
        self._launch_load(self._do_reveal(item.candidate, False, gen))

    def confirm_access(self) -> None:
        """Sí de la tarjeta reforzada de acceso (highly_sensitive)."""
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not MemoryState.ACCESS_PROMPT:
            return
        ref = self._access_ref
        if ref is None:
            return
        gen = self._grant_gen
        self._launch_load(self._do_reveal(ref, True, gen))

    def cancel_access(self) -> None:
        if self._closing_or_closed() or not self._visible:
            return
        if self._state is not MemoryState.ACCESS_PROMPT:
            return
        ref = self._access_ref
        self._access_ref = None
        self._state = MemoryState.READY
        # Restauración de foco: vuelve a la fila de origen.
        self._foco_hint = f"fila:{ref.memory_id}" if ref is not None else None
        self._render()

    def hide_detail(self) -> None:
        """Ocultar: termina la concesión y vuelve al velo."""
        if self._closing_or_closed() or not self._visible:
            return
        if self._state not in _EXPOSED:
            return
        fila = (
            f"fila:{self._grant.ref.memory_id}"
            if self._grant is not None else None
        )
        self._end_grant(aviso=None)
        self._foco_hint = fila
        self._render()

    def begin_correction(self) -> None:
        """Abre el editor PRELLENADO con el contenido revelado. NO renueva el
        plazo: sigue la misma concesión."""
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not MemoryState.REVEALED or self._grant is None:
            return
        self._editor_text = self._grant.detalle.contenido
        self._editor_aviso = None
        self._state = MemoryState.EDITING
        self._render()

    def submit_preview(self, texto: str) -> None:
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not MemoryState.EDITING or self._grant is None:
            return
        cleaned = texto.strip()
        # Defensa previa a la fachada (validación cerrada): la fachada y el
        # núcleo vuelven a validar; jamás se trunca en silencio.
        if not cleaned or len(cleaned) > MAX_CONTENT_CHARS:
            self._editor_aviso = _CORRECTION_COPY["invalid_content"]
            self._render()
            return
        self._busy = True
        self._editor_text = cleaned  # conserva el borrador
        self._editor_aviso = None
        gen = self._grant_gen
        self._render()
        self._launch_mut(self._do_submit_preview(self._grant.ref, cleaned, gen))

    def update_editor_draft(self, texto: str) -> None:
        """Flujo SÍNCRONO del borrador vivo: la vista notifica cada cambio y el
        controlador lo conserva para que un re-render del vigilante (aviso de
        50 s) jamás borre lo escrito. Sin render, sin strip (hasta Vista
        previa), sin logs/EventBus/repr del texto."""
        if self._closing_or_closed() or not self._visible:
            return
        if self._state is not MemoryState.EDITING or self._grant is None:
            return
        if self._busy:
            return
        self._editor_text = texto

    def cancel_editor(self) -> None:
        """Cancelar del editor: purga el borrador y regresa al detalle (la
        concesión sigue vigente, sin renovarse)."""
        if self._closing_or_closed() or not self._visible:
            return
        if self._state is not MemoryState.EDITING:
            return
        self._editor_text = None
        self._editor_aviso = None
        self._state = (
            MemoryState.REVEALED if self._grant is not None
            else MemoryState.READY
        )
        self._render()

    def confirm(self) -> None:
        """Sí de la tarjeta de corrección (normal o reforzada)."""
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not MemoryState.PENDING_CONFIRMATION:
            return
        ref = self._pending_ref
        if ref is None:
            return
        self._busy = True
        gen = self._grant_gen
        self._render()
        self._launch_mut(self._do_confirm(ref, gen))

    def reject(self) -> None:
        """No/Cancela de la tarjeta de corrección: rechazo REAL del usuario (deja
        exclusión en el núcleo) y regreso al editor con el borrador intacto."""
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not MemoryState.PENDING_CONFIRMATION:
            return
        ref = self._pending_ref
        if ref is None:
            return
        self._busy = True
        gen = self._grant_gen
        self._render()
        self._launch_mut(self._do_reject(ref, gen))

    def cancel_correction(self) -> None:
        """«Cancelar» de la tarjeta (y Escape): cancelación explícita SIN
        exclusión (jamás `reject`) y regreso al editor con el borrador."""
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not MemoryState.PENDING_CONFIRMATION:
            return
        if self._pending_ref is None:
            return
        self._busy = True
        gen = self._grant_gen
        self._render()
        self._launch_mut(self._do_cancel_correction(gen))

    def begin_forget(self) -> None:
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not MemoryState.REVEALED or self._grant is None:
            return
        self._state = MemoryState.FORGET_PROMPT
        self._render()

    def cancel_forget(self) -> None:
        if self._closing_or_closed() or not self._visible:
            return
        if self._state is not MemoryState.FORGET_PROMPT:
            return
        self._state = (
            MemoryState.REVEALED if self._grant is not None
            else MemoryState.READY
        )
        self._render()

    def confirm_forget(self) -> None:
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not MemoryState.FORGET_PROMPT or self._grant is None:
            return
        self._busy = True
        gen = self._grant_gen
        self._render()
        self._launch_mut(self._do_forget(self._grant.ref, gen))

    async def aclose(self) -> None:
        """Cierre: cancela lecturas, ESPERA (drén con shield) las mutaciones
        protegidas, compensa la propuesta pendiente de `memoria-ui`, purga y
        cierra. Reentrante; la cancelación exterior se propaga AL FINAL."""
        if self._closing_or_closed():
            return
        self._state = MemoryState.CLOSING
        self._visible = False
        self._unsubscribe_all()
        self._bump_load()
        self._bump_grant()
        self._cancel_load_tasks()
        external: asyncio.CancelledError | None = None
        pending = [t for t in self._tasks if not t.done()]
        if pending:
            drain = asyncio.gather(*pending, return_exceptions=True)
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError as exc:
                    external = exc
        # Compensación de cierre: si quedó una propuesta viva de memoria-ui
        # (creada por esta superficie), se cancela sin exclusión.
        if self._pending_ref is not None:
            comp = asyncio.ensure_future(
                self._facade.cancel_memory_ui_pending_best_effort()
            )
            while not comp.done():
                try:
                    await asyncio.shield(comp)
                except asyncio.CancelledError as exc:
                    external = external or exc
            if not comp.cancelled() and comp.exception() is not None:
                self._log.error(
                    "Compensación de cierre falló (%s).",
                    type(comp.exception()).__name__,
                )
        self._clear_exposure()
        self._grupos = ()
        self._index = {}
        self._reset_paginacion()
        self._state = MemoryState.CLOSED
        try:
            self._view.purge()
        except Exception as error:  # noqa: BLE001
            self._log.error("Purga de la vista falló (%s).", type(error).__name__)
        if external is not None:
            raise external

    # ------------------------------------------------------------------
    # Trabajadores async
    # ------------------------------------------------------------------

    async def _do_load(self, gen: int) -> None:
        """Recarga desde la PRIMERA página y sigue, en secuencia de cursores,
        hasta el número de páginas ya expandidas (1 en la primera visita).
        Entre página y página se comprueba la generación: una recarga
        invalidada deja de pedir páginas y no aplica nada."""
        if gen != self._load_gen:
            return
        self._loading_gen = gen
        objetivo = max(1, self._paginas_objetivo)
        paginas: list[MemoryInventoryPageDTO] = []
        try:
            cursor: MemoriaCursorDTO | None = None
            while len(paginas) < objetivo:
                pagina = await self._facade.get_memory_inventory_page(
                    MemoryDisclosureProfile.DESKTOP_SHARED, cursor
                )
                if gen != self._load_gen:
                    break  # obsoleta: no sigue pidiendo páginas
                paginas.append(pagina)
                cursor = pagina.cursor_siguiente
                if cursor is None:
                    break
        except asyncio.CancelledError:
            if self._loading_gen == gen:
                self._loading_gen = None
            raise
        except Exception as error:  # noqa: BLE001
            if self._loading_gen == gen:
                self._loading_gen = None
            self._log.error(
                "No pude cargar la memoria (%s).", type(error).__name__
            )
            if (
                not self._closing_or_closed()
                and gen == self._load_gen
                and self._visible
            ):
                self._state = MemoryState.ERROR
                self._aviso = _LOAD_ERROR
                self._render()
            self._maybe_coalesced_refresh()
            return
        if self._loading_gen == gen:
            self._loading_gen = None
        if (
            self._closing_or_closed()
            or gen != self._load_gen
            or not self._visible
        ):
            return
        self._apply_paginas(paginas)
        if self._state in (MemoryState.ERROR, MemoryState.UNAVAILABLE):
            self._state = MemoryState.READY
            self._aviso = None
        elif self._state is MemoryState.READY:
            pass  # conserva un aviso de mutación reciente
        self._render()
        self._foco_hint = None  # la pista de foco se consumió con la recarga
        self._maybe_coalesced_refresh()

    async def _do_load_more(
        self, gen: int, cursor: MemoriaCursorDTO, mas_gen: int
    ) -> None:
        """Siguiente página. Se aplica SOLO si sigue vigente: misma generación
        de carga, visible y el cursor pedido sigue siendo el actual (una
        recarga o un «cargar más» previo lo habrían cambiado). Un fallo deja
        las filas cargadas y muestra un aviso sereno con reintento."""
        try:
            pagina = await self._facade.get_memory_inventory_page(
                MemoryDisclosureProfile.DESKTOP_SHARED, cursor
            )
        except asyncio.CancelledError:
            if mas_gen == self._mas_gen:
                self._cargando_mas = False
            raise
        except Exception as error:  # noqa: BLE001
            if mas_gen == self._mas_gen:
                self._cargando_mas = False
            self._log.error(
                "No pude cargar más recuerdos (%s).", type(error).__name__
            )
            if self._pagina_vigente(gen, cursor):
                self._aviso_paginas = _LOAD_MORE_ERROR
                self._foco_hint = "cargar_mas"
                self._render()
                self._foco_hint = None
            self._maybe_coalesced_refresh()
            return
        if mas_gen == self._mas_gen:
            self._cargando_mas = False
        if not self._pagina_vigente(gen, cursor):
            return  # página TARDÍA: oculto, recargado o cursor distinto
        primera = self._append_pagina(pagina)
        self._foco_hint = f"fila:{primera}" if primera else "cargar_mas"
        self._render()
        self._foco_hint = None
        self._maybe_coalesced_refresh()

    def _pagina_vigente(self, gen: int, cursor: MemoriaCursorDTO) -> bool:
        return (
            not self._closing_or_closed()
            and gen == self._load_gen
            and self._visible
            and self._cursor == cursor
        )

    async def _do_reveal(
        self, ref: CandidateRef, reinforced: bool, gen: int
    ) -> None:
        try:
            result = await self._facade.reveal_memory(
                ref, reinforced_ok=reinforced
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            self._log.error(
                "No pude revelar el recuerdo (%s).", type(error).__name__
            )
            if self._grant_current(gen):
                self._aviso = _REVEAL_STALE
                self._state = MemoryState.READY
                self._render()
            return
        if not self._grant_current(gen):
            return  # descartado: oculto/expirado/reemplazado
        status = result.status
        if status is CommandStatus.REINFORCE_NEEDED:
            self._access_ref = ref
            self._state = MemoryState.ACCESS_PROMPT
            self._render()
            return
        if status is CommandStatus.UNAVAILABLE:
            self._state = MemoryState.UNAVAILABLE
            self._render()
            return
        if status is not CommandStatus.OK or result.detalle is None:
            # STALE (o desapareció): jamás la versión nueva sin recarga pedida.
            self._access_ref = None
            self._aviso = _REVEAL_STALE
            self._state = MemoryState.READY
            self._render()
            self.refresh()
            return
        self._access_ref = None
        self._grant = _Grant(
            ref=ref, detalle=result.detalle, inicio=self._monotonic()
        )
        self._expira_pronto = False
        self._state = MemoryState.REVEALED
        self._render()
        self._launch_load(self._watch_grant(gen))

    async def _watch_grant(self, gen: int) -> None:
        """Vigilante de la concesión: aviso a los 50 s, purga a los 60 s."""
        warned = False
        while True:
            if (
                self._closing_or_closed()
                or gen != self._grant_gen
                or self._grant is None
            ):
                return
            elapsed = self._monotonic() - self._grant.inicio
            if elapsed >= EXPOSURE_SECONDS:
                self._expire_grant(gen)
                return
            if not warned and elapsed >= WARNING_SECONDS:
                warned = True
                self._expira_pronto = True
                self._render()
            objetivo = (
                EXPOSURE_SECONDS if warned else WARNING_SECONDS
            ) - elapsed
            await self._delay(max(objetivo, 0.05))

    def _expire_grant(self, gen: int) -> None:
        """Vencimiento del plazo: purga total, velo y compensación."""
        if gen != self._grant_gen or self._closing_or_closed():
            return
        had_editor = self._state in (
            MemoryState.EDITING, MemoryState.PENDING_CONFIRMATION
        )
        had_pending = self._pending_ref is not None
        self._bump_grant()
        self._clear_exposure()
        self._state = MemoryState.READY
        if had_editor:
            self._aviso = _EXPIRED_EDITING
        try:
            self._view.purge()
        except Exception as error:  # noqa: BLE001
            self._log.error("Purga de la vista falló (%s).", type(error).__name__)
        self._render()
        if had_pending:
            self._launch_mut(self._do_cancel_pending_silent())

    async def _do_submit_preview(
        self, ref: CandidateRef, texto: str, gen: int
    ) -> None:
        result, external = await self._protected(
            self._facade.propose_memory_correction(ref, texto)
        )
        self._busy = False
        consumable = (
            external is None
            and self._grant_current(gen)
            and self._visible
            and self._state is MemoryState.EDITING
        )
        if result is not None and result.kind == "ok" and not consumable:
            # Propuesta TARDÍA (oculto/expirado/cancelado): jamás se renderiza
            # su tarjeta; se compensa cancelándola de inmediato (sin exclusión).
            await self._compensate_pending()
        if external is not None:
            raise external
        if not consumable:
            self._maybe_coalesced_refresh()
            return
        if result is None:
            self._editor_aviso = _CORRECTION_COPY["unavailable"]
            self._render()
            return
        if result.kind == "ok" and result.tarjeta is not None:
            self._set_pending(result.tarjeta)
            self._state = MemoryState.PENDING_CONFIRMATION
            self._render()
            return
        if result.kind in ("stale", "gone"):
            # Referencia obsoleta: cerrar editor, ocultar TODO contenido y
            # avisar sereno; jamás se sobrescribe ni se muestra lo nuevo.
            self._end_grant(aviso=_CORRECTION_COPY[result.kind])
            self._render()
            self.refresh()
            return
        # Rechazos de política: banner cerrado, editor conservado.
        self._editor_aviso = _CORRECTION_COPY.get(
            result.kind, _CORRECTION_COPY["unavailable"]
        )
        self._render()

    async def _do_confirm(self, ref: PendingActionRef, gen: int) -> None:
        result, external = await self._protected(
            self._facade.confirm_pending_action(ref)
        )
        self._busy = False
        consumable = (
            external is None and self._grant_current(gen) and self._visible
        )
        if not consumable:
            # Mutación tardía: no se revierte ni se anuncia oculto. Si dejó
            # una propuesta viva (p. ej. reforzada a medio camino), se cancela.
            if self._pending_ref is not None:
                await self._compensate_pending()
            if external is not None:
                raise external
            self._maybe_coalesced_refresh()
            return
        if result is None:
            self._aviso = _CORRECTION_COPY["unavailable"]
            self._state = MemoryState.PENDING_CONFIRMATION
            self._render()
            return
        status = result.status
        if status is CommandStatus.REINFORCE_NEEDED:
            self._set_pending(result.tarjeta)
            self._pending_reforzada = True
            self._aviso = "Es un dato sensible: confírmalo una vez más."
            self._state = MemoryState.PENDING_CONFIRMATION
            self._render()
            return
        consumida = _CONSUMED_COPY.get(status)
        if consumida is not None:
            # Nada corregido y la referencia vieja ya no es la propuesta
            # viva: consumida (duplicado, o el recuerdo cambió o se olvidó)
            # o no vigente (STALE). Se suelta SOLO esa referencia antes de
            # cerrar la concesión: la compensación cancela por sesión y
            # borraría una propuesta nueva de `memoria-ui`. Fin de la
            # concesión, aviso sin contenido y recarga.
            self._set_pending(None)
            self._end_grant(aviso=_CORRECTION_COPY[consumida])
            self._render()
            self.refresh()
            return
        if status is CommandStatus.OK:
            # Corrección aplicada: fin de la concesión (el contenido NUEVO no
            # queda revelado), velo y recarga.
            self._end_grant(aviso=_CORRECT_OK)
            self._render()
            self.refresh()
            return
        # EXPIRED/UNAVAILABLE: tarjeta fuera, honesto, recarga.
        self._end_grant(aviso=_CORRECTION_COPY["stale"])
        self._render()
        self.refresh()

    async def _do_reject(self, ref: PendingActionRef, gen: int) -> None:
        """«No»: rechazo EXPLÍCITO del usuario (deja la exclusión legítima de 90
        días en el núcleo). Un fallo NUNCA finge rechazo: conserva la tarjeta y
        la referencia, avisa y permite reintentar."""
        result, external = await self._protected(
            self._facade.reject_pending_action(ref)
        )
        self._busy = False
        consumable = (
            external is None and self._grant_current(gen) and self._visible
        )
        if not consumable:
            if external is not None:
                raise external
            self._maybe_coalesced_refresh()
            return
        status = getattr(result, "status", None)
        if result is None or status is CommandStatus.UNAVAILABLE:
            # No se pudo rechazar: tarjeta y referencia INTACTAS, reintento.
            self._aviso = _CORRECTION_COPY["reject_failed"]
            self._state = MemoryState.PENDING_CONFIRMATION
            self._render()
            return
        # OK (rechazada con exclusión) o STALE (ya no existía): la tarjeta se
        # retira y regresa el editor con el borrador.
        self._set_pending(None)
        self._aviso = None
        self._state = (
            MemoryState.EDITING if self._grant is not None
            else MemoryState.READY
        )
        self._render()

    async def _do_cancel_correction(self, gen: int) -> None:
        """«Cancelar»: cancelación explícita tipada SIN exclusión. Un fallo no
        afirma cancelación: conserva la tarjeta y permite reintentar."""
        result, external = await self._protected(
            self._facade.cancel_memory_correction()
        )
        self._busy = False
        consumable = (
            external is None and self._grant_current(gen) and self._visible
        )
        if not consumable:
            if external is not None:
                raise external
            self._maybe_coalesced_refresh()
            return
        if result != "ok":
            self._aviso = _CORRECTION_COPY["cancel_failed"]
            self._state = MemoryState.PENDING_CONFIRMATION
            self._render()
            return
        self._set_pending(None)
        self._aviso = None
        self._state = (
            MemoryState.EDITING if self._grant is not None
            else MemoryState.READY
        )
        self._render()

    async def _do_forget(self, ref: CandidateRef, gen: int) -> None:
        result, external = await self._protected(self._facade.forget_memory(ref))
        self._busy = False
        consumable = (
            external is None and self._grant_current(gen) and self._visible
        )
        if not consumable:
            # Olvido tardío: jamás se revierte; el resultado real se refleja
            # en la recarga de la próxima visita. Sin mensajes ocultos.
            if external is not None:
                raise external
            self._maybe_coalesced_refresh()
            return
        if result is CommandStatus.OK:
            # Foco al título del grupo del recuerdo olvidado; si el grupo
            # desapareció, la vista cae al encabezado «Memoria».
            categoria = _CATEGORY_HUMAN.get(ref.category, "")
            self._foco_hint = f"grupo:{categoria}" if categoria else None
            self._end_grant(aviso=_FORGET_OK)
        elif result is CommandStatus.GONE:
            self._end_grant(aviso=_FORGET_GONE)
        elif result is CommandStatus.UNAVAILABLE or result is None:
            self._end_grant(aviso=_CORRECTION_COPY["unavailable"])
        else:  # STALE
            self._end_grant(aviso=_FORGET_STALE)
        self._render()
        self.refresh()

    async def _do_cancel_pending_silent(self) -> None:
        await self._compensate_pending()

    async def _compensate_pending(self) -> None:
        """Cancela best-effort la propuesta pendiente de `memoria-ui` (solo
        metadatos; sin exclusión). El contenido visible se purga de INMEDIATO
        por privacidad, pero la OBLIGACIÓN estructurada de limpieza (la
        referencia) se conserva hasta que la compensación TERMINA: corre en
        una tarea protegida que resiste cancelaciones repetidas y la
        `CancelledError` capturada se propaga solo AL FINAL. Aísla cualquier
        fallo (solo el tipo); jamás deja tareas huérfanas ni exclusiones."""
        obligation = self._pending_ref
        self._pending_lines = ()
        self._pending_reforzada = False
        comp = asyncio.ensure_future(
            self._facade.cancel_memory_ui_pending_best_effort()
        )
        self._tasks.add(comp)
        comp.add_done_callback(self._tasks.discard)
        external: asyncio.CancelledError | None = None
        while not comp.done():
            try:
                await asyncio.shield(comp)
            except asyncio.CancelledError as exc:
                external = exc  # la limpieza sigue; se propaga al final
            except Exception:  # noqa: BLE001 - se lee de comp.exception()
                pass  # el shield re-lanza el error interno; comp ya terminó
        # Obligación cumplida (best-effort): recién ahora se suelta la
        # evidencia, y solo si nadie fijó una tarjeta nueva mientras tanto.
        if self._pending_ref is obligation:
            self._pending_ref = None
        if not comp.cancelled() and comp.exception() is not None:
            self._log.error(
                "Compensación de propuesta falló (%s).",
                type(comp.exception()).__name__,
            )
        if external is not None:
            raise external

    async def _protected(
        self, coro: "Coroutine[Any, Any, Any]"
    ) -> tuple[Any, asyncio.CancelledError | None]:
        """Ejecuta una MUTACIÓN protegida hasta su resultado estructurado: una
        cancelación exterior NO cancela a ciegas un commit posible; se drena
        con shield y la cancelación se devuelve para propagarse AL FINAL."""
        inner = self._spawn(coro)
        self._tasks.add(inner)
        inner.add_done_callback(self._tasks.discard)
        external: asyncio.CancelledError | None = None
        while not inner.done():
            try:
                await asyncio.shield(inner)
            except asyncio.CancelledError as exc:
                if inner.cancelled():
                    break  # cancelación interna (lifecycle): sin resultado
                external = exc
            except Exception:  # noqa: BLE001 - se lee de inner.exception()
                pass  # el shield re-lanza el error interno; inner ya terminó
        if inner.cancelled():
            return None, external
        error = inner.exception()
        if error is not None:
            self._log.error(
                "Mutación de memoria falló (%s).", type(error).__name__
            )
            return None, external
        return inner.result(), external

    # ------------------------------------------------------------------
    # Eventos
    # ------------------------------------------------------------------

    def _subscribe_events(self) -> None:
        self._unsubscribes.append(
            self._facade.events.subscribe(
                EventKind.MEMORY_CHANGED, self._on_memory_changed
            )
        )

    def _unsubscribe_all(self) -> None:
        for off in self._unsubscribes:
            try:
                off()
            except Exception:  # noqa: BLE001
                pass
        self._unsubscribes = []

    def _on_memory_changed(self, payload: object) -> None:
        if self._closing_or_closed() or not self._visible:
            return  # oculto: cero consultas/render
        if self._busy:
            self._refresh_pending = True
            return
        if self._state in _EXPOSED or self._state is MemoryState.ACCESS_PROMPT:
            self._refresh_pending = True  # no interrumpe una exposición viva
            return
        self.refresh()

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------

    def _apply_paginas(self, paginas: list[MemoryInventoryPageDTO]) -> None:
        """Sustituye el inventario por la secuencia de páginas cargadas (en
        orden total: la categoría de una página puede continuar en la
        siguiente y se funde en un solo grupo)."""
        self._paginas = []
        self._grupos = ()
        self._index = {}
        self._total = 0
        self._cursor = None
        self._cargando_mas = False
        self._aviso_paginas = None
        for pagina in paginas:
            self._append_pagina(pagina)
        self._paginas_objetivo = max(1, len(self._paginas))

    def _append_pagina(self, pagina: MemoryInventoryPageDTO) -> str | None:
        """Añade una página al final del inventario y devuelve el id de su
        primera fila (para el foco) o None si vino vacía."""
        self._paginas.append(pagina)
        self._cursor = pagina.cursor_siguiente
        self._total = pagina.total
        self._paginas_objetivo = len(self._paginas)
        grupos = list(self._grupos)
        index = dict(self._index)
        primera: str | None = None
        for g in pagina.grupos:
            filas: list[MemoryItemView] = []
            for f in g.filas:
                if f.candidate.memory_id in index:
                    continue  # defensa: jamás una fila duplicada a la vista
                item = MemoryItemView(
                    candidate=f.candidate,
                    etiqueta=f.etiqueta,
                    protegido=f.protegido,
                    nivel=_LEVEL_HUMAN.get(
                        f.candidate.sensitivity, "Recuerdo protegido"
                    ),
                    fecha=_short_date(f.fecha_iso),
                    revision_line=f.revision_line,
                )
                filas.append(item)
                index[f.candidate.memory_id] = item
                if primera is None:
                    primera = f.candidate.memory_id
            if not filas:
                continue
            categoria = _CATEGORY_HUMAN.get(g.categoria, g.categoria)
            total = max(g.total, len(filas))
            if grupos and grupos[-1].categoria == categoria:
                previo = grupos[-1]
                grupos[-1] = MemoryGroupView(
                    categoria=categoria,
                    filas=previo.filas + tuple(filas),
                    total=max(total, len(previo.filas) + len(filas)),
                )
            else:
                grupos.append(MemoryGroupView(
                    categoria=categoria, filas=tuple(filas), total=total,
                ))
        self._grupos = tuple(grupos)
        self._index = index
        return primera

    def _reset_paginacion(self) -> None:
        self._paginas = []
        self._cursor = None
        self._paginas_objetivo = 1
        self._cargando_mas = False
        self._mas_gen += 1
        self._aviso_paginas = None

    def _paginacion(self) -> PaginacionView:
        return PaginacionView(
            cargados=len(self._index),
            total=self._total,
            hay_mas=self._cursor is not None,
            cargando=self._cargando_mas,
            aviso=self._aviso_paginas,
            paginas=len(self._paginas),
            puede_cargar=(
                self._cursor is not None
                and not self._cargando_mas
                and not self._busy
                and not self._load_in_flight()
                and self._state in (MemoryState.READY, MemoryState.REVEALED)
            ),
        )

    def _contexto(self) -> str:
        if self._total == 0:
            return ""
        if self._total == 1:
            return "Cuido un recuerdo tuyo, cifrado."
        return f"Cuido {self._total} recuerdos tuyos, cifrados."

    def _launch_load(self, coro: "Coroutine[Any, Any, None]") -> None:
        task = self._spawn(coro)
        self._tasks.add(task)
        self._load_tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(self._load_tasks.discard)

    def _launch_mut(self, coro: "Coroutine[Any, Any, None]") -> None:
        task = self._spawn(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _cancel_load_tasks(self) -> None:
        for task in list(self._load_tasks):
            if not task.done():
                task.cancel()

    def _load_in_flight(self) -> bool:
        return (
            self._loading_gen is not None
            and self._loading_gen == self._load_gen
        )

    def _maybe_coalesced_refresh(self) -> None:
        if (
            self._refresh_pending
            and not self._closing_or_closed()
            and not self._busy
            and self._visible
            and self._state not in _EXPOSED
        ):
            self._refresh_pending = False
            self._launch_load(self._do_load(self._bump_load()))

    def _bump_load(self) -> int:
        self._load_gen += 1
        return self._load_gen

    def _bump_grant(self) -> int:
        self._grant_gen += 1
        return self._grant_gen

    def _grant_current(self, gen: int) -> bool:
        return not self._closing_or_closed() and gen == self._grant_gen

    def _closing_or_closed(self) -> bool:
        return self._state in (MemoryState.CLOSING, MemoryState.CLOSED)

    def _set_pending(self, card: ConfirmCardDTO | None) -> None:
        if card is None:
            self._pending_ref = None
            self._pending_lines = ()
            self._pending_reforzada = False
        else:
            self._pending_ref = card.ref
            self._pending_lines = card.lineas
            self._pending_reforzada = card.reforzada

    def _clear_exposure(self) -> None:
        self._grant = None
        self._expira_pronto = False
        self._access_ref = None
        self._editor_text = None
        self._editor_aviso = None
        self._set_pending(None)

    def _end_grant(self, *, aviso: str | None) -> None:
        """Termina la concesión (velo) SIN salir de la superficie. Si había una
        propuesta viva, la cancela best-effort."""
        had_pending = self._pending_ref is not None
        self._bump_grant()
        self._clear_exposure()
        self._state = MemoryState.READY
        self._aviso = aviso
        try:
            self._view.purge()
        except Exception as error:  # noqa: BLE001
            self._log.error("Purga de la vista falló (%s).", type(error).__name__)
        if had_pending:
            self._launch_mut(self._do_cancel_pending_silent())

    def _snapshot(self) -> MemorySnapshot:
        detalle = None
        if self._grant is not None and self._state in _EXPOSED:
            d = self._grant.detalle
            nivel = _LEVEL_HUMAN.get(d.sensibilidad, "Recuerdo protegido")
            detalle = MemoryDetailView(
                memory_id=d.memory_id,
                contenido=d.contenido,
                encabezado=f"Guardado el {_long_date(d.fecha_iso)} · {nivel}",
                revision_line=d.revision_line,
                expira_pronto=self._expira_pronto,
            )
        grupos = self._grupos
        if detalle is not None:
            revelado_id = detalle.memory_id
            grupos = tuple(
                MemoryGroupView(
                    categoria=g.categoria,
                    filas=tuple(
                        MemoryItemView(
                            candidate=f.candidate, etiqueta=f.etiqueta,
                            protegido=f.protegido, nivel=f.nivel,
                            fecha=f.fecha, revision_line=f.revision_line,
                            revelado=(f.candidate.memory_id == revelado_id),
                        )
                        for f in g.filas
                    ),
                    total=g.total,
                )
                for g in self._grupos
            )
        editor = None
        if self._state is MemoryState.EDITING and self._editor_text is not None:
            editor = MemoryEditorView(
                contenido=self._editor_text,
                ocupado=self._busy,
                aviso=self._editor_aviso,
                expira_pronto=self._expira_pronto,
            )
        confirmacion = None
        if (
            self._state is MemoryState.PENDING_CONFIRMATION
            and self._pending_ref is not None
        ):
            confirmacion = MemoryConfirmationView(
                lineas=self._pending_lines,
                reforzada=self._pending_reforzada,
                procesando=self._busy,
                puede_confirmar=not self._busy,
                expira_pronto=self._expira_pronto,
            )
        return MemorySnapshot(
            estado=self._state,
            contexto=self._contexto(),
            grupos=grupos,
            detalle=detalle,
            acceso=(
                AccessPromptView(procesando=self._busy)
                if self._state is MemoryState.ACCESS_PROMPT
                else None
            ),
            editor=editor,
            confirmacion=confirmacion,
            olvido=(
                ForgetPromptView(procesando=self._busy)
                if self._state is MemoryState.FORGET_PROMPT
                else None
            ),
            aviso=self._aviso,
            cargando=self._load_in_flight(),
            ocupado=self._busy,
            foco=self._foco_hint,
            paginacion=self._paginacion(),
        )

    def _render(self) -> None:
        if not self._visible:
            return
        self._view.render(self._snapshot())
