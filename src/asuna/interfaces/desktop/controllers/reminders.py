"""Controlador de Recordatorios Desktop (C7.3): lógica PURA, sin Qt.

Coordina `PresentationFacade` y la vista Brasa «Constancia». Los widgets nunca
tocan núcleo, SQLite ni servicios: consumen `RemindersSnapshot` inmutables (con
`repr/str` REDACTADOS) y emiten intenciones. Espeja las garantías del
`ConversationController`.

Garantías:
- Máquina de estados explícita y tipada (`RemindersState`).
- Tablero de cuatro colecciones (pendientes/hoy/proximos/historial) recargable.
- Creación ESTRUCTURADA (formulario) con vista previa + confirmación cifrada;
  edición EFÍMERA versionada (el borrador no sobrevive a un reinicio).
- Un solo `ocupado` GLOBAL en vuelo (mutación/confirmación/preview): doble clic
  bloqueado; una operación se refresca a lo sumo una vez.
- Refresco reactivo por `REMINDERS_CHANGED` (incluye el puente del scheduler),
  coalescido; un refresco normal JAMÁS descarta el borrador del editor.
- Cierre/ocultar/abandonar purga el borrador y el contenido visible; al volver se
  recarga desde almacenamiento. `aclose` cancela y espera; ningún callback
  actualiza una superficie cerrada.
- Privacidad: snapshots/vistas con contenido redactan `repr/str`; los logs solo
  llevan tipos de error y estados, nunca contenido.
- PAGINACIÓN real (consolidación pre-voz): el tablero activo llega por páginas
  keyset acotadas en SQL (`get_reminders_board_page`, 50 por página) con un
  instante de referencia fijado por secuencia (viaja en el cursor). La primera
  visita carga UNA página; «Cargar más» pide la siguiente; un refresco recarga
  desde la primera conservando el número de páginas expandidas; una página
  tardía (oculto, recargado o cursor distinto) jamás se aplica.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import date, time
from typing import Any, Protocol

from asuna.interfaces.desktop.controllers.paginacion import PaginacionView
from asuna.interfaces.presentation.dtos import (
    ConfirmCardDTO,
    RecordatorioCursorDTO,
    ReminderCardDTO,
    ReminderEditorContextDTO,
    ReminderPreviewDTO,
    ReminderQuestionDTO,
    ReminderRecurrenceKind,
    RemindersBoardPageDTO,
    StructuredReminderDraft,
)
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.refs import PendingActionRef, ReminderRef
from asuna.interfaces.presentation.results import CommandStatus

logger = logging.getLogger(__name__)

# Pseudo-sesión ESTABLE de la superficie de Recordatorios (aislada del chat).
REMINDERS_SESSION = "reminders-ui"

_LOAD_MORE_ERROR = "No pude cargar más recordatorios."


class RemindersState(enum.Enum):
    INITIALIZING = "initializing"
    READY = "ready"
    LOADING = "loading"
    EDITING = "editing"                    # editor abierto (crear/editar)
    PENDING_CONFIRMATION = "pending_confirmation"  # vista previa esperando sí/no
    ERROR = "error"                        # carga fallida
    CLOSING = "closing"
    CLOSED = "closed"


_RESTING = frozenset({RemindersState.READY, RemindersState.ERROR})
# Estados en los que el editor está abierto: solo entonces tiene sentido
# mantener vivo el contexto temporal.
_CON_EDITOR = frozenset(
    {RemindersState.EDITING, RemindersState.PENDING_CONFIRMATION}
)


# ---------------------------------------------------------------------------
# Vistas inmutables (repr/str redactados donde hay contenido)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReminderItemView:
    """Una fila del tablero. `contenido` es efímero; repr/str redactados."""

    reminder_id: str
    row_version: int
    contenido: str
    cuando: str
    recurrencia: str
    estado: str
    actualizado: str = ""  # fecha corta de actualización (historial)
    atrasado: bool = False
    procesando: bool = False
    puede_completar: bool = False
    puede_posponer: bool = False
    puede_cancelar: bool = False
    puede_editar: bool = False

    def __repr__(self) -> str:  # sin contenido
        return (
            f"ReminderItemView(id={self.reminder_id!r}, estado={self.estado!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class ReminderEditorView:
    """Estado del editor para prellenar el formulario. `contenido` redactado."""

    modo: str  # "crear" | "editar"
    contenido: str
    recurrencia: str  # valor de ReminderRecurrenceKind
    fecha: date | None = None
    hora: time | None = None
    dias_semana: tuple[int, ...] = ()
    dia_mes: int | None = None
    intervalo_min: int | None = None
    aviso: str | None = None  # validación serena (sin contenido)

    def __repr__(self) -> str:  # sin contenido
        return f"ReminderEditorView(modo={self.modo!r})"

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class ReminderPreviewView:
    """Vista previa de confirmación. `lineas` pueden llevar contenido: redactado."""

    operacion: str  # "crear" | "editar"
    lineas: tuple[str, ...]
    procesando: bool = False
    puede_confirmar: bool = True

    def __repr__(self) -> str:  # sin líneas
        return (
            f"ReminderPreviewView(operacion={self.operacion!r}, "
            f"lineas={len(self.lineas)}, procesando={self.procesando})"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass
class _Tablero:
    """Tablero ACUMULADO por páginas (estado interno del controlador). Las
    tarjetas de cada sección van en el orden total del tablero; `totales`
    son los conteos reales por sección en almacenamiento. Repr sin contenido."""

    pendientes: list[ReminderCardDTO]
    hoy: list[ReminderCardDTO]
    proximos: list[ReminderCardDTO]
    historial: tuple[ReminderCardDTO, ...]
    historial_total: int
    total_activos: int
    totales: tuple[int, int, int]
    cursor: RecordatorioCursorDTO | None
    paginas: int
    ids: set[str]

    def __repr__(self) -> str:
        return (
            f"_Tablero(pendientes={len(self.pendientes)}, hoy={len(self.hoy)}, "
            f"proximos={len(self.proximos)}, paginas={self.paginas})"
        )

    def __str__(self) -> str:
        return self.__repr__()

    @property
    def cargados(self) -> int:
        return len(self.pendientes) + len(self.hoy) + len(self.proximos)


@dataclass(frozen=True)
class RemindersSnapshot:
    """Estado inmutable que consume la vista. Repr redactado: estados y conteos,
    jamás contenido (las filas/editor/preview redactan por sí mismos)."""

    estado: RemindersState
    pendientes: tuple[ReminderItemView, ...] = ()
    hoy: tuple[ReminderItemView, ...] = ()
    proximos: tuple[ReminderItemView, ...] = ()
    historial: tuple[ReminderItemView, ...] = ()
    historial_total: int = 0
    mostrar_historial: bool = False
    # Totales REALES por sección (pendientes, hoy, próximos) en almacenamiento;
    # las tuplas de arriba llevan solo las filas cargadas. (0, 0, 0) cuando el
    # tablero no está cargado.
    totales: tuple[int, int, int] = (0, 0, 0)
    paginacion: PaginacionView = PaginacionView()
    # Pista de foco (metadatos seguros): "fila:<reminder_id>" | "cargar_mas".
    foco: str | None = None
    editor: ReminderEditorView | None = None
    # Contexto TEMPORAL del editor (zona horaria + «ahora» + vigencia). None
    # cuando no hay editor abierto o cuando el contexto venció y su refresco
    # falló: en ese caso la vista degrada las ayudas a neutras (jamás inventa
    # un «ahora»), conservando la zona horaria conocida por separado.
    contexto: ReminderEditorContextDTO | None = None
    zona_horaria: str = ""
    confirmacion: ReminderPreviewView | None = None
    aviso: str | None = None
    cargando: bool = False
    ocupado: bool = False
    puede_crear: bool = False
    disponibilidad: str = "desconocida"

    def __repr__(self) -> str:  # sin contenido
        return (
            f"RemindersSnapshot(estado={self.estado.value!r}, "
            f"pendientes={len(self.pendientes)}, hoy={len(self.hoy)}, "
            f"proximos={len(self.proximos)}, "
            f"historial={len(self.historial)}/{self.historial_total}, "
            f"editor={self.editor is not None}, "
            f"confirmacion={self.confirmacion is not None}, "
            f"cargando={self.cargando}, ocupado={self.ocupado})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# ---------------------------------------------------------------------------
# Puertos inyectables
# ---------------------------------------------------------------------------


class RemindersViewPort(Protocol):
    def render(self, snapshot: RemindersSnapshot) -> None: ...

    def purge(self) -> None:
        """Scrub Qt inmediato del contenido visible (privacidad al ocultar)."""
        ...


class RemindersFacadePort(Protocol):
    @property
    def events(self) -> EventBus: ...

    async def get_reminders_board_page(
        self, cursor: RecordatorioCursorDTO | None = None
    ) -> RemindersBoardPageDTO: ...

    async def propose_reminder(
        self, session_id: str, draft: StructuredReminderDraft
    ) -> ConfirmCardDTO | ReminderQuestionDTO | None: ...

    async def get_reminder_draft(
        self, ref: ReminderRef
    ) -> StructuredReminderDraft | None: ...

    def get_reminder_editor_context(self) -> ReminderEditorContextDTO:
        """Contexto temporal del editor (síncrono: solo lee el reloj ya
        inyectado en la fachada; no toca almacenamiento)."""
        ...

    async def preview_edit(
        self, ref: ReminderRef, draft: StructuredReminderDraft
    ) -> ReminderPreviewDTO | ReminderQuestionDTO | None: ...

    async def apply_edit(
        self, ref: ReminderRef, draft: StructuredReminderDraft
    ) -> CommandStatus: ...

    async def confirm_pending_action(self, ref: PendingActionRef) -> Any: ...

    async def reject_pending_action(self, ref: PendingActionRef) -> Any: ...

    async def complete_reminder(self, ref: ReminderRef) -> CommandStatus: ...

    async def cancel_reminder(self, ref: ReminderRef) -> CommandStatus: ...

    async def snooze_reminder(
        self, ref: ReminderRef, minutes: int
    ) -> CommandStatus: ...


Spawn = Callable[["Coroutine[Any, Any, None]"], "asyncio.Task[Any]"]


def _blank_draft() -> StructuredReminderDraft:
    return StructuredReminderDraft(
        contenido="", recurrencia=ReminderRecurrenceKind.ONCE
    )


class RemindersController:
    def __init__(
        self,
        facade: RemindersFacadePort,
        view: RemindersViewPort,
        spawn: Spawn,
        *,
        availability: str = "desconocida",
        log: logging.Logger | None = None,
        sleep: "Callable[[float], Any] | None" = None,
    ) -> None:
        self._facade = facade
        self._view = view
        self._spawn = spawn
        self._log = log if log is not None else logger
        # Espera del refresco de contexto: inyectable para probar la vigencia
        # sin dormir de verdad.
        self._sleep = sleep if sleep is not None else asyncio.sleep

        self._state = RemindersState.INITIALIZING
        self._board: _Tablero | None = None
        self._availability = availability
        # Paginación.
        self._paginas_objetivo = 1   # páginas a recargar tras un refresco
        self._cargando_mas = False
        self._mas_gen = 0            # invalida «cargar más» obsoletos
        self._aviso_paginas: str | None = None
        self._foco_hint: str | None = None
        self._show_history = False
        self._aviso: str | None = None
        # Visibilidad EXPLÍCITA: la superficie arranca OCULTA (Desktop inicia en
        # Hoy). Mientras esté oculta no consulta, descifra ni renderiza
        # recordatorios; la primera carga ocurre en la primera visita (on_shown).
        self._visible = False

        # Editor / vista previa (efímeros).
        self._editor_mode: str | None = None      # "crear" | "editar" | None
        self._editor_ref: ReminderRef | None = None
        self._editor_draft: StructuredReminderDraft | None = None
        self._editor_aviso: str | None = None
        self._pending_ref: PendingActionRef | None = None
        self._preview_lines: tuple[str, ...] = ()
        self._preview_op: str | None = None       # "crear" | "editar" | None

        # Concurrencia.
        self._busy = False                 # una sola operación mutante en vuelo
        # Generación de la carga EN VUELO (None = ninguna). La propiedad del
        # estado de carga es POR GENERACIÓN: una carga cancelada/obsoleta jamás
        # modifica el estado de una carga nueva, y la decisión de coalescing no
        # depende de que la tarea cancelada alcance su except/finally.
        self._loading_gen: int | None = None
        self._refresh_pending = False      # coalescing de eventos
        self._load_gen = 0                 # invalida cargas obsoletas
        self._edit_gen = 0                 # invalida operaciones de editor viejas

        self._tasks: set[asyncio.Task[Any]] = set()
        self._load_tasks: set[asyncio.Task[Any]] = set()  # lecturas cancelables
        self._unsubscribes: list[Callable[[], None]] = []

        # Contexto temporal del editor (§A5-A7 del diseño aprobado).
        self._contexto: ReminderEditorContextDTO | None = None
        self._zona_horaria = ""      # último valor CONOCIDO (dato estable)
        self._ctx_gen = 0            # invalida refrescos obsoletos
        self._ctx_task: asyncio.Task[Any] | None = None

    @property
    def state(self) -> RemindersState:
        return self._state

    # ------------------------------------------------------------------
    # API pública (síncrona): la vista la llama desde slots de Qt
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Suscribe eventos y queda en reposo SIN cargar: la superficie arranca
        oculta y no consulta/descifra/renderiza hasta la primera visita."""
        if self._state is not RemindersState.INITIALIZING:
            return
        self._subscribe_events()
        self._state = RemindersState.READY  # vacío; sin carga ni render

    def refresh(self) -> None:
        """Recarga el tablero (entrada a la superficie, evento del scheduler o
        tras una mutación). No-op si está OCULTA. Coalescida SOLO sobre una carga
        VIGENTE: una carga cancelada/obsoleta (generación vieja) no bloquea una
        visita nueva."""
        if self._closing_or_closed() or not self._visible:
            return
        if self._load_in_flight() or self._busy:
            self._refresh_pending = True
            return
        self._launch_load(self._do_load(self._bump_load()))

    def _load_in_flight(self) -> bool:
        """True solo si hay una carga en vuelo DE LA GENERACIÓN ACTUAL."""
        return (
            self._loading_gen is not None
            and self._loading_gen == self._load_gen
        )

    def toggle_history(self) -> None:
        if self._closing_or_closed() or not self._visible:
            return
        self._show_history = not self._show_history
        self._render()

    def load_more(self) -> None:
        """«Cargar más»: pide la SIGUIENTE página del tablero con el cursor
        vigente (misma referencia temporal). Solo visible, en reposo, sin
        carga ni mutación en vuelo; un segundo clic mientras carga se ignora."""
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state not in _RESTING:
            return
        if self._load_in_flight() or self._cargando_mas:
            return
        board = self._board
        if board is None or board.cursor is None:
            return
        cursor = board.cursor
        self._cargando_mas = True
        self._aviso_paginas = None
        self._mas_gen += 1
        self._foco_hint = "cargar_mas"
        self._render()
        self._foco_hint = None
        self._launch_load(
            self._do_load_more(self._load_gen, cursor, self._mas_gen)
        )

    def begin_create(self) -> None:
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state not in _RESTING:
            return
        self._bump_edit()
        self._reset_editor()
        self._aviso = None
        self._editor_mode = "crear"
        self._editor_draft = _blank_draft()
        self._state = RemindersState.EDITING
        self._refrescar_contexto()   # contexto FRESCO al abrir el editor
        self._render()

    # ------------------------------------------------------------------
    # Contexto temporal del editor (vigencia, refresco y carreras)
    # ------------------------------------------------------------------

    def _refrescar_contexto(self) -> None:
        """Pide un contexto NUEVO y programa el siguiente refresco al vencer su
        vigencia. La tarea queda RASTREADA (`_tasks`) y se cancela al ocultar,
        cancelar el editor o cerrar. Una respuesta tardía de una generación
        vieja se descarta: jamás reabre el editor ni revive estado purgado."""
        self._ctx_gen += 1
        gen = self._ctx_gen
        if self._ctx_task is not None and not self._ctx_task.done():
            self._ctx_task.cancel()
        self._ctx_task = self._launch(self._do_contexto(gen))

    def _detener_contexto(self) -> None:
        """Cancela el refresco en vuelo y purga el contexto: se llama al
        ocultar, al cancelar el editor y al cerrar. La zona horaria conocida
        SÍ se conserva (dato estable, no temporal)."""
        self._ctx_gen += 1          # invalida respuestas tardías
        if self._ctx_task is not None and not self._ctx_task.done():
            self._ctx_task.cancel()
        self._ctx_task = None
        self._contexto = None

    def _contexto_vigente(self, gen: int) -> bool:
        """La generación sigue siendo la actual Y el editor sigue abierto y
        visible. Es la guarda contra respuestas tardías."""
        return (
            gen == self._ctx_gen
            and self._visible
            and not self._closing_or_closed()
            and self._state in _CON_EDITOR
        )

    async def _do_contexto(self, gen: int) -> None:
        while True:
            try:
                contexto = self._facade.get_reminder_editor_context()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                # Refresco fallido: se DEGRADA a neutro conservando la zona
                # horaria ya conocida; nunca se inventa un «ahora».
                self._log.error(
                    "No pude actualizar el contexto temporal (%s).",
                    type(error).__name__,
                )
                if self._contexto_vigente(gen):
                    self._contexto = None
                    self._render()
                return
            if not self._contexto_vigente(gen):
                return  # respuesta tardía: se descarta en silencio
            self._contexto = contexto
            self._zona_horaria = contexto.zona_horaria
            self._render()
            espera = contexto.segundos_de_vigencia()
            if espera <= 0:
                return
            await self._sleep(espera)
            if not self._contexto_vigente(gen):
                return

    def begin_edit(self, ref: ReminderRef) -> None:
        # Oculta: no-op (jamás consulta ni DESCIFRA el borrador estando oculta).
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state not in _RESTING:
            return
        gen = self._bump_edit()
        self._busy = True
        self._aviso = None
        self._editor_ref = ref
        self._render()
        self._launch(self._do_begin_edit(ref, gen))
        self._refrescar_contexto()   # contexto FRESCO también al editar

    def submit_preview(self, draft: StructuredReminderDraft) -> None:
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not RemindersState.EDITING:
            return
        self._busy = True
        self._editor_draft = draft  # se conserva para reabrir tras rechazar
        self._editor_aviso = None
        gen = self._edit_gen
        self._render()
        if self._editor_mode == "crear":
            self._launch(self._do_preview_create(draft, gen))
        else:
            self._launch(self._do_preview_edit(draft, gen))

    def confirm(self) -> None:
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not RemindersState.PENDING_CONFIRMATION:
            return
        self._busy = True
        gen = self._edit_gen
        self._render()  # procesando
        if self._preview_op == "crear":
            self._launch(self._do_confirm_create(self._pending_ref, gen))
        else:
            self._launch(
                self._do_confirm_edit(
                    self._editor_ref, self._editor_draft, gen
                )
            )

    def reject(self) -> None:
        """No/Cancela sobre la vista previa: la tarjeta se retira y reaparece el
        editor con el borrador intacto (rechazar ≠ perder el trabajo)."""
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state is not RemindersState.PENDING_CONFIRMATION:
            return
        if self._preview_op == "crear" and self._pending_ref is not None:
            self._busy = True
            ref = self._pending_ref
            gen = self._edit_gen
            self._render()
            self._launch(self._do_reject_create(ref, gen))
        else:
            self._preview_lines = ()
            self._preview_op = None
            self._state = RemindersState.EDITING
            self._render()

    def cancel_editor(self) -> None:
        """Cancelar del editor: purga el borrador y vuelve al tablero."""
        if self._closing_or_closed() or not self._visible:
            return
        if self._state not in (
            RemindersState.EDITING, RemindersState.PENDING_CONFIRMATION
        ):
            return
        ref = self._pending_ref
        self._bump_edit()
        self._detener_contexto()   # cancela el refresco: el editor se cierra
        self._reset_editor()
        self._state = RemindersState.READY
        self._render()
        if ref is not None:
            self._launch(self._do_reject_silent(ref))

    def complete(self, ref: ReminderRef) -> None:
        self._start_row_op(lambda: self._facade.complete_reminder(ref))

    def cancel_reminder(self, ref: ReminderRef) -> None:
        self._start_row_op(lambda: self._facade.cancel_reminder(ref))

    def snooze(self, ref: ReminderRef, minutes: int) -> None:
        self._start_row_op(lambda: self._facade.snooze_reminder(ref, minutes))

    def on_shown(self) -> None:
        """Transición REAL hidden→shown: marca VISIBLE y efectúa exactamente una
        recarga coherente desde almacenamiento (los borradores no reviven).
        Idempotente: shown→shown es no-op (cero cargas duplicadas, sin
        refresh_pending adicional)."""
        if self._closing_or_closed() or self._visible:
            return
        self._visible = True
        self.refresh()

    def on_hidden(self) -> None:
        """Se abandona la superficie o se oculta/minimiza la app: marca NO VISIBLE,
        invalida cargas pendientes, cancela lecturas en vuelo (seguro: read-only),
        purga board/editor/preview/expansiones y hace scrub Qt inmediato. Una
        mutación ya enviada puede terminar en almacenamiento, pero JAMÁS refresca
        ni renderiza su resultado mientras está oculta (guard `_visible`)."""
        if self._closing_or_closed():
            return
        self._visible = False
        self._bump_load()   # invalida cargas pendientes (resultados tardíos)
        self._bump_edit()   # invalida operaciones de editor en vuelo
        self._detener_contexto()  # cancela el refresco temporal
        self._refresh_pending = False
        self._cancel_load_tasks()
        ref = self._pending_ref
        self._reset_editor()
        self._board = None
        self._aviso = None
        self._show_history = False  # cada nueva visita empieza con historial colapsado
        self._reset_paginacion()    # y con UNA sola página
        self._state = RemindersState.READY
        # Scrub Qt inmediato (borra text() de labels/inputs y limpia _last y
        # expansiones); no basta con retirar widgets del layout.
        try:
            self._view.purge()
        except Exception as error:  # noqa: BLE001
            self._log.error("Purga de la vista falló (%s).", type(error).__name__)
        if ref is not None:
            self._launch(self._do_reject_silent(ref))

    async def aclose(self) -> None:
        if self._closing_or_closed():
            return
        self._state = RemindersState.CLOSING
        self._unsubscribe_all()
        self._detener_contexto()  # el refresco no sobrevive al cierre
        pending = [t for t in self._tasks if not t.done()]
        for task in pending:
            task.cancel()
        external: asyncio.CancelledError | None = None
        if pending:
            drain = asyncio.gather(*pending, return_exceptions=True)
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError as exc:
                    external = exc
        self._purge_all()
        self._visible = False
        self._state = RemindersState.CLOSED
        # Scrub Qt inmediato al cerrar (no render sobre una superficie cerrada).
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
        """Recarga desde la PRIMERA página y sigue, en secuencia de cursores
        (misma referencia temporal), hasta el número de páginas ya expandidas
        (1 en la primera visita). Entre páginas se comprueba la generación."""
        if gen != self._load_gen:
            return  # obsoleta antes de empezar (p. ej. hide inmediato)
        self._loading_gen = gen
        objetivo = max(1, self._paginas_objetivo)
        paginas: list[RemindersBoardPageDTO] = []
        try:
            cursor: RecordatorioCursorDTO | None = None
            while len(paginas) < objetivo:
                pagina = await self._facade.get_reminders_board_page(cursor)
                if gen != self._load_gen:
                    break  # obsoleta: no sigue pidiendo páginas
                paginas.append(pagina)
                cursor = pagina.cursor_siguiente
                if cursor is None:
                    break
        except asyncio.CancelledError:
            # Solo limpia si TODAVÍA es la dueña: una carga cancelada jamás
            # toca el estado de una carga nueva.
            if self._loading_gen == gen:
                self._loading_gen = None
            raise
        except Exception as error:  # noqa: BLE001
            if self._loading_gen == gen:
                self._loading_gen = None
            self._log.error(
                "No pude cargar recordatorios (%s).", type(error).__name__
            )
            if not self._closing_or_closed() and gen == self._load_gen:
                self._state = RemindersState.ERROR
                self._aviso = "No pude cargar tus recordatorios."
                self._render()
            self._maybe_coalesced_refresh()
            return
        if self._loading_gen == gen:
            self._loading_gen = None
        # Una carga que termina mientras está oculta se descarta (además de la
        # invalidación por generación): jamás repuebla el board oculto.
        if self._closing_or_closed() or gen != self._load_gen or not self._visible:
            return
        self._board = self._tablero_de(paginas)
        self._paginas_objetivo = max(1, self._board.paginas)
        self._cargando_mas = False
        self._aviso_paginas = None
        # Un refresco por debajo del editor/preview NO cambia ese estado.
        if self._state is RemindersState.ERROR:
            # Recuperado de un fallo de carga: limpia el aviso de error.
            self._state = RemindersState.READY
            self._aviso = None
        elif self._state in (RemindersState.LOADING, RemindersState.READY):
            self._state = RemindersState.READY
            # NO se limpia `_aviso`: puede llevar un aviso de una mutación
            # (p. ej. "cambió mientras lo editabas") que debe sobrevivir al
            # refresco inmediato; lo limpia la próxima acción del usuario.
        self._render()
        self._maybe_coalesced_refresh()

    async def _do_load_more(
        self, gen: int, cursor: RecordatorioCursorDTO, mas_gen: int
    ) -> None:
        """Siguiente página. Se aplica SOLO si sigue vigente (misma generación
        de carga, visible y el cursor pedido sigue siendo el actual). Un fallo
        conserva lo cargado y avisa sereno con reintento."""
        try:
            pagina = await self._facade.get_reminders_board_page(cursor)
        except asyncio.CancelledError:
            if mas_gen == self._mas_gen:
                self._cargando_mas = False
            raise
        except Exception as error:  # noqa: BLE001
            if mas_gen == self._mas_gen:
                self._cargando_mas = False
            self._log.error(
                "No pude cargar más recordatorios (%s).", type(error).__name__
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
        primera = self._anexar_pagina(self._board, pagina)
        self._paginas_objetivo = self._board.paginas  # un refresco las conserva
        self._foco_hint = f"fila:{primera}" if primera else "cargar_mas"
        self._render()
        self._foco_hint = None
        self._maybe_coalesced_refresh()

    def _pagina_vigente(self, gen: int, cursor: RecordatorioCursorDTO) -> bool:
        return (
            not self._closing_or_closed()
            and gen == self._load_gen
            and self._visible
            and self._board is not None
            and self._board.cursor == cursor
        )

    async def _do_begin_edit(self, ref: ReminderRef, gen: int) -> None:
        try:
            draft = await self._facade.get_reminder_draft(ref)
        except asyncio.CancelledError:
            self._busy = False
            raise
        except Exception as error:  # noqa: BLE001
            self._busy = False
            self._log.error(
                "No pude abrir la edición (%s).", type(error).__name__
            )
            if self._edit_current(gen):
                self._aviso = "No pude abrir la edición."
                self._state = RemindersState.READY
                self._render()
            return
        self._busy = False
        if not self._edit_current(gen):
            return
        if draft is None:
            self._reset_editor()
            self._state = RemindersState.READY
            self._aviso = "Ese recordatorio ya no está; actualicé la lista."
            self._render()
            self._refresh_after()
            return
        self._editor_mode = "editar"
        self._editor_draft = draft
        self._editor_aviso = None
        self._state = RemindersState.EDITING
        self._render()

    async def _do_preview_create(
        self, draft: StructuredReminderDraft, gen: int
    ) -> None:
        try:
            out = await self._facade.propose_reminder(REMINDERS_SESSION, draft)
        except asyncio.CancelledError:
            self._busy = False
            raise
        except Exception as error:  # noqa: BLE001
            self._busy = False
            self._log.error(
                "No pude generar la vista previa (%s).", type(error).__name__
            )
            if self._edit_current(gen):
                self._editor_aviso = "No pude generar la vista previa."
                self._render()
            return
        self._busy = False
        if not self._edit_current(gen):
            return
        if out is None:
            self._reset_editor()
            self._state = RemindersState.READY
            self._aviso = "Ahora no puedo crear recordatorios."
            self._render()
            return
        if isinstance(out, ReminderQuestionDTO):
            self._editor_aviso = out.texto
            self._state = RemindersState.EDITING
            self._render()
            return
        # ConfirmCardDTO
        self._pending_ref = out.ref
        self._preview_lines = out.lineas
        self._preview_op = "crear"
        self._state = RemindersState.PENDING_CONFIRMATION
        self._render()

    async def _do_preview_edit(
        self, draft: StructuredReminderDraft, gen: int
    ) -> None:
        ref = self._editor_ref
        try:
            out = await self._facade.preview_edit(ref, draft)
        except asyncio.CancelledError:
            self._busy = False
            raise
        except Exception as error:  # noqa: BLE001
            self._busy = False
            self._log.error(
                "No pude generar la vista previa (%s).", type(error).__name__
            )
            if self._edit_current(gen):
                self._editor_aviso = "No pude generar la vista previa."
                self._render()
            return
        self._busy = False
        if not self._edit_current(gen):
            return
        if out is None:
            self._reset_editor()
            self._state = RemindersState.READY
            self._aviso = "Ese recordatorio ya no está; actualicé la lista."
            self._render()
            self._refresh_after()
            return
        if isinstance(out, ReminderQuestionDTO):
            self._editor_aviso = out.texto
            self._state = RemindersState.EDITING
            self._render()
            return
        # ReminderPreviewDTO
        self._preview_lines = out.lineas
        self._preview_op = "editar"
        self._state = RemindersState.PENDING_CONFIRMATION
        self._render()

    async def _do_confirm_create(
        self, ref: PendingActionRef, gen: int
    ) -> None:
        try:
            result = await self._facade.confirm_pending_action(ref)
        except asyncio.CancelledError:
            self._busy = False
            raise
        except Exception as error:  # noqa: BLE001
            self._busy = False
            self._log.error(
                "No pude confirmar (%s).", type(error).__name__
            )
            if self._edit_current(gen):
                self._aviso = "No pude procesar la confirmación."
                self._render()
            return
        self._busy = False
        if not self._edit_current(gen):
            self._refresh_after()
            return
        status = result.status
        if status is CommandStatus.OK:
            self._reset_editor()
            self._state = RemindersState.READY
            self._aviso = None
            self._render()
            self._refresh_after()
            return
        if status is CommandStatus.INCOMPLETE:
            self._state = RemindersState.EDITING
            self._editor_aviso = "Falta un dato; ajústalo."
            self._render()
            return
        # STALE / EXPIRED / GONE / UNAVAILABLE
        self._reset_editor()
        self._state = RemindersState.READY
        self._aviso = "La propuesta expiró; vuelve a intentarlo cuando quieras."
        self._render()
        self._refresh_after()

    async def _do_confirm_edit(
        self, ref: ReminderRef, draft: StructuredReminderDraft, gen: int
    ) -> None:
        try:
            status = await self._facade.apply_edit(ref, draft)
        except asyncio.CancelledError:
            self._busy = False
            raise
        except Exception as error:  # noqa: BLE001
            self._busy = False
            self._log.error("No pude editar (%s).", type(error).__name__)
            if self._edit_current(gen):
                self._aviso = "No pude aplicar la edición."
                self._render()
            return
        self._busy = False
        if not self._edit_current(gen):
            self._refresh_after()
            return
        if status is CommandStatus.OK:
            self._reset_editor()
            self._state = RemindersState.READY
            self._aviso = None
            self._render()
            self._refresh_after()
            return
        if status is CommandStatus.INCOMPLETE:
            self._state = RemindersState.EDITING
            self._editor_aviso = "Falta un dato; ajústalo."
            self._render()
            return
        # STALE / OBSOLETE / GONE / UNAVAILABLE
        self._reset_editor()
        self._state = RemindersState.READY
        self._aviso = (
            "Este recordatorio cambió mientras lo editabas; te muestro cómo "
            "quedó."
        )
        self._render()
        self._refresh_after()

    async def _do_reject_create(
        self, ref: PendingActionRef, gen: int
    ) -> None:
        try:
            await self._facade.reject_pending_action(ref)
        except asyncio.CancelledError:
            self._busy = False
            raise
        except Exception as error:  # noqa: BLE001
            self._log.error("Rechazo con error (%s).", type(error).__name__)
        self._busy = False
        if not self._edit_current(gen):
            return
        self._pending_ref = None
        self._preview_lines = ()
        self._preview_op = None
        self._state = RemindersState.EDITING  # editor con el borrador intacto
        self._render()

    async def _do_reject_silent(self, ref: PendingActionRef) -> None:
        """Rechaza una propuesta viva al purgar (cancelar/ocultar); best-effort,
        sin tocar la superficie."""
        try:
            await self._facade.reject_pending_action(ref)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            self._log.debug("Rechazo silencioso (%s).", type(error).__name__)

    def _start_row_op(
        self, op: Callable[[], "Coroutine[Any, Any, CommandStatus]"]
    ) -> None:
        # Oculta: una señal nueva/encolada no puede mutar. (Una mutación que
        # comenzó VISIBLE sí termina; el guard está en la entrada.)
        if self._closing_or_closed() or not self._visible or self._busy:
            return
        if self._state not in _RESTING:
            return  # nunca durante el editor/confirmación
        self._busy = True
        self._aviso = None
        self._render()
        self._launch(self._do_row_op(op))

    async def _do_row_op(
        self, op: Callable[[], "Coroutine[Any, Any, CommandStatus]"]
    ) -> None:
        try:
            status = await op()
        except asyncio.CancelledError:
            self._busy = False
            raise
        except Exception as error:  # noqa: BLE001
            self._busy = False
            self._log.error(
                "Operación de fila con error (%s).", type(error).__name__
            )
            if not self._closing_or_closed():
                self._aviso = "No pude completar esa operación."
                self._render()
            return
        self._busy = False
        if self._closing_or_closed():
            return
        if status is CommandStatus.OK:
            self._aviso = None
        elif status in (
            CommandStatus.STALE, CommandStatus.OBSOLETE, CommandStatus.GONE
        ):
            self._aviso = "Ese recordatorio acaba de cambiar; actualicé la lista."
        elif status is CommandStatus.UNAVAILABLE:
            self._aviso = "Ahora no puedo con eso."
        self._refresh_after()

    # ------------------------------------------------------------------
    # Eventos de la fachada
    # ------------------------------------------------------------------

    def _subscribe_events(self) -> None:
        events = self._facade.events
        self._unsubscribes.append(
            events.subscribe(
                EventKind.REMINDERS_CHANGED, self._on_reminders_changed
            )
        )
        self._unsubscribes.append(
            events.subscribe(
                EventKind.PROVIDER_AVAILABILITY_CHANGED, self._on_availability
            )
        )

    def _unsubscribe_all(self) -> None:
        for off in self._unsubscribes:
            try:
                off()
            except Exception:  # noqa: BLE001
                pass
        self._unsubscribes = []

    def _on_reminders_changed(self, payload: object) -> None:
        # Oculta: cero consulta/render. La primera visita recarga el estado real.
        if self._closing_or_closed() or not self._visible:
            return
        self.refresh()  # coalescida

    def _on_availability(self, payload: object) -> None:
        if self._closing_or_closed():
            return
        if isinstance(payload, str):
            self._availability = payload
        self._render()  # cosmético: los recordatorios siguen funcionando

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------

    def _launch(self, coro: "Coroutine[Any, Any, None]") -> "asyncio.Task[Any]":
        task = self._spawn(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _launch_load(self, coro: "Coroutine[Any, Any, None]") -> None:
        """Lanza una LECTURA del tablero: rastreada como cualquier tarea y además
        cancelable al ocultar (es read-only, seguro cancelarla)."""
        task = self._spawn(coro)
        self._tasks.add(task)
        self._load_tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(self._load_tasks.discard)

    def _cancel_load_tasks(self) -> None:
        for task in list(self._load_tasks):
            if not task.done():
                task.cancel()

    def _bump_load(self) -> int:
        self._load_gen += 1
        return self._load_gen

    def _bump_edit(self) -> int:
        self._edit_gen += 1
        return self._edit_gen

    def _closing_or_closed(self) -> bool:
        return self._state in (RemindersState.CLOSING, RemindersState.CLOSED)

    def _edit_current(self, gen: int) -> bool:
        return not self._closing_or_closed() and self._edit_gen == gen

    def _maybe_coalesced_refresh(self) -> None:
        if (
            self._refresh_pending
            and not self._closing_or_closed()
            and not self._busy
            and self._visible
        ):
            self._refresh_pending = False
            self._launch_load(self._do_load(self._bump_load()))

    def _refresh_after(self) -> None:
        # Tras una mutación: solo recarga si la superficie SIGUE visible; si se
        # ocultó, la mutación ya quedó en almacenamiento y se verá al volver.
        if self._closing_or_closed() or not self._visible:
            return
        self._launch_load(self._do_load(self._bump_load()))

    def _reset_editor(self) -> None:
        self._editor_mode = None
        self._editor_ref = None
        self._editor_draft = None
        self._editor_aviso = None
        self._pending_ref = None
        self._preview_lines = ()
        self._preview_op = None

    def _purge_all(self) -> None:
        self._reset_editor()
        self._board = None
        self._aviso = None
        self._reset_paginacion()

    def _reset_paginacion(self) -> None:
        self._paginas_objetivo = 1
        self._cargando_mas = False
        self._mas_gen += 1
        self._aviso_paginas = None
        self._foco_hint = None

    def _tablero_de(self, paginas: list[RemindersBoardPageDTO]) -> _Tablero:
        """Tablero acumulado a partir de la secuencia de páginas (la primera
        trae el historial)."""
        board = _Tablero(
            pendientes=[], hoy=[], proximos=[], historial=(), historial_total=0,
            total_activos=0, totales=(0, 0, 0), cursor=None, paginas=0, ids=set(),
        )
        for i, pagina in enumerate(paginas):
            if i == 0:
                board.historial = pagina.historial
                board.historial_total = pagina.historial_total
            self._anexar_pagina(board, pagina)
        return board

    def _anexar_pagina(
        self, board: _Tablero, pagina: RemindersBoardPageDTO
    ) -> str | None:
        """Añade una página al tablero y devuelve el id de su primera tarjeta
        (para el foco) o None si vino vacía. Jamás una fila duplicada."""
        primera: str | None = None
        for destino, tarjetas in (
            (board.pendientes, pagina.pendientes),
            (board.hoy, pagina.hoy),
            (board.proximos, pagina.proximos),
        ):
            for card in tarjetas:
                if card.reminder_id in board.ids:
                    continue
                board.ids.add(card.reminder_id)
                destino.append(card)
                if primera is None:
                    primera = card.reminder_id
        board.cursor = pagina.cursor_siguiente
        board.total_activos = pagina.total_activos
        board.totales = pagina.totales
        board.paginas += 1
        return primera

    def _paginacion(self) -> PaginacionView:
        board = self._board
        if board is None:
            return PaginacionView()
        return PaginacionView(
            cargados=board.cargados,
            total=board.total_activos,
            hay_mas=board.cursor is not None,
            cargando=self._cargando_mas,
            aviso=self._aviso_paginas,
            paginas=board.paginas,
            puede_cargar=(
                board.cursor is not None
                and not self._cargando_mas
                and not self._busy
                and not self._load_in_flight()
                and self._state in _RESTING
            ),
        )

    def _resolve_can_create(self) -> bool:
        return self._state in _RESTING and not self._busy

    def _item_view(self, card: ReminderCardDTO) -> ReminderItemView:
        return ReminderItemView(
            reminder_id=card.reminder_id,
            row_version=card.row_version,
            contenido=card.contenido,
            cuando=card.cuando,
            recurrencia=card.recurrencia,
            estado=card.estado,
            actualizado=card.actualizado,
            atrasado=card.atrasado,
            procesando=card.procesando,
            puede_completar=card.puede_completar,
            puede_posponer=card.puede_posponer,
            puede_cancelar=card.puede_cancelar,
            puede_editar=card.puede_editar,
        )

    def _items(self, cards: tuple[ReminderCardDTO, ...]) -> tuple[
        ReminderItemView, ...
    ]:
        return tuple(self._item_view(c) for c in cards)

    def _editor_view(self) -> ReminderEditorView | None:
        if self._editor_mode is None or self._editor_draft is None:
            return None
        d = self._editor_draft
        return ReminderEditorView(
            modo=self._editor_mode,
            contenido=d.contenido,
            recurrencia=d.recurrencia.value,
            fecha=d.fecha,
            hora=d.hora,
            dias_semana=d.dias_semana,
            dia_mes=d.dia_mes,
            intervalo_min=d.intervalo_min,
            aviso=self._editor_aviso,
        )

    def _preview_view(self) -> ReminderPreviewView | None:
        if self._preview_op is None:
            return None
        return ReminderPreviewView(
            operacion=self._preview_op,
            lineas=self._preview_lines,
            procesando=self._busy,
            puede_confirmar=not self._busy and not self._closing_or_closed(),
        )

    def _snapshot(self) -> RemindersSnapshot:
        board = self._board
        return RemindersSnapshot(
            estado=self._state,
            pendientes=self._items(tuple(board.pendientes)) if board else (),
            hoy=self._items(tuple(board.hoy)) if board else (),
            proximos=self._items(tuple(board.proximos)) if board else (),
            historial=self._items(board.historial) if board else (),
            historial_total=board.historial_total if board else 0,
            mostrar_historial=self._show_history,
            totales=board.totales if board else (0, 0, 0),
            paginacion=self._paginacion(),
            foco=self._foco_hint,
            editor=self._editor_view(),
            contexto=self._contexto,
            zona_horaria=self._zona_horaria,
            confirmacion=self._preview_view(),
            aviso=self._aviso,
            cargando=self._load_in_flight(),
            ocupado=self._busy,
            puede_crear=self._resolve_can_create(),
            disponibilidad=self._availability,
        )

    def _render(self) -> None:
        # No se renderiza mientras está oculta: ningún resultado (carga tardía o
        # desenlace de mutación) pinta contenido en una superficie no visible.
        if not self._visible:
            return
        self._view.render(self._snapshot())
