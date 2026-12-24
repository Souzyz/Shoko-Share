"""Controlador de la Conversación Desktop (C6.2): lógica PURA, sin Qt.

Coordina `PresentationFacade` y la futura vista Brasa. Los widgets nunca acceden
al núcleo, SQLite, `SessionService` ni proveedores: consumen esta capa mediante
un puerto pequeño e inyectable. La vista recibe `ConversationSnapshot`
inmutables (con `repr/str` REDACTADOS) y llama acciones explícitas
(`start`/`select_session`/`new_session`/`send`/`confirm`/`reject`/`aclose`).

Garantías:
- Máquina de estados explícita y tipada (`ConversationState`).
- Sesión activa determinista (la más reciente); cambiar de sesión carga SOLO su
  hilo; una respuesta o carga tardía jamás sustituye una selección más reciente
  (contadores de generación + comprobación de sesión).
- Un solo envío GLOBAL en vuelo; doble Enter/clic no duplica llamadas; el
  `session_id` original se conserva durante todo el envío.
- La persistencia se lee de `ChatReplyDTO.persistida` (jamás del texto). Tras un
  éxito persistido se recarga el hilo real con `get_thread`; si el refresco falla
  se informa «guardado pero no actualizado» y JAMÁS se reenvía.
- Confirmaciones solo por `PendingActionRef`; idempotentes; doble clic
  bloqueado; una mutación confirmada refresca a lo sumo una vez por superficie.
- Cierre cancela y espera sus tareas; una cancelación exterior se propaga solo
  tras la limpieza; ningún callback actualiza una superficie ya cerrada.
- Privacidad: snapshots/modelos con contenido redactan `repr/str`; los logs solo
  llevan tipos de error, ids técnicos seguros y estados, nunca contenido.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Protocol

from asuna.interfaces.presentation.dtos import (
    ChatReplyDTO,
    ConfirmCardDTO,
    SessionListItemDTO,
    ThreadDTO,
)
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.refs import PendingActionRef
from asuna.interfaces.presentation.results import CommandStatus

logger = logging.getLogger(__name__)


from asuna.interfaces.presentation.dtos import DocumentStatusDTO
from asuna.documents.models import PdfError

# Avisos de una confirmación que el núcleo consumió sin guardar ni corregir
# nada. Honestos (no afirman guardar ni corregir) y sin contenido del recuerdo.
_AVISO_DUPLICADO = "Ya tenía un recuerdo igual; no guardé ni cambié nada."
_AVISOS_CONSUMIDA = {
    CommandStatus.DUPLICATE: _AVISO_DUPLICADO,
    CommandStatus.OBSOLETE: (
        "Ese recuerdo cambió antes de confirmar; no lo sobrescribí."
    ),
    CommandStatus.GONE: "Ese recuerdo ya no está; no cambié nada.",
}
# Aviso de un «Sí» sobre una referencia que ya no es la propuesta viva
# (STALE): nada mutó. Neutral, porque STALE no permite saber la causa
# (olvido, caducidad, otra etapa o una propuesta nueva).
_AVISO_NO_VIGENTE = "Esa confirmación ya no estaba vigente; no cambié nada."


class ConversationState(enum.Enum):
    """Estados explícitos y tipados del controlador de conversación."""

    INITIALIZING = "initializing"          # cargando sesiones y sesión activa
    READY = "ready"                        # en reposo; se puede enviar
    LOADING_SESSION = "loading_session"    # cargando el hilo de una sesión
    SENDING = "sending"                    # un envío en vuelo (global)
    PENDING_CONFIRMATION = "pending_confirmation"  # tarjeta de propuesta viva
    PROVIDER_UNAVAILABLE = "provider_unavailable"  # reposo con proveedor caído
    CLOSING = "closing"                    # cierre en curso
    CLOSED = "closed"                      # cerrado; ya no actualiza superficies


_SENDABLE = frozenset(
    {
        ConversationState.READY,
        ConversationState.PENDING_CONFIRMATION,
        ConversationState.PROVIDER_UNAVAILABLE,
    }
)


# ---------------------------------------------------------------------------
# Snapshots inmutables para la vista (repr/str redactados donde hay contenido)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TurnView:
    """Un turno para mostrar. `texto` es contenido efímero; repr/str redactados
    para que jamás llegue a logs, excepciones o crash reports. `guardado` marca
    si el turno está PERSISTIDO (True) o es transitorio/no guardado (False)."""

    rol: str
    texto: str
    guardado: bool = True
    hora_iso: str | None = None

    def __repr__(self) -> str:  # sin texto
        return f"TurnView(rol={self.rol!r}, guardado={self.guardado})"

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class SessionItemView:
    """Ítem del panel de sesiones. `titulo` deriva del timestamp (seguro, nunca
    del contenido), así que no requiere redacción."""

    session_id: str
    titulo: str
    turnos: int
    activa: bool


@dataclass(frozen=True)
class ConfirmationView:
    """Tarjeta de confirmación para mostrar. Sus `lineas` pueden incluir la vista
    previa del contenido; repr/str redactados. `procesando` indica que hay una
    resolución (confirmar/rechazar) EN CURSO: la vista debe deshabilitar AMBOS
    botones; `puede_confirmar` es su negación segura para la vista."""

    lineas: tuple[str, ...]
    reforzada: bool = False
    procesando: bool = False
    puede_confirmar: bool = True

    def __repr__(self) -> str:  # sin líneas (pueden llevar contenido)
        return (
            f"ConfirmationView(reforzada={self.reforzada}, "
            f"lineas={len(self.lineas)}, procesando={self.procesando}, "
            f"puede_confirmar={self.puede_confirmar})"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class ConversationSnapshot:
    """Estado inmutable que consume la vista. Repr redactado: solo estados y
    conteos, jamás contenido (los turnos y la confirmación redactan por sí
    mismos, pero el resumen se mantiene sin contenido explícitamente)."""

    estado: ConversationState
    sesiones: tuple[SessionItemView, ...]
    session_activa: str | None
    turnos: tuple[TurnView, ...]
    confirmacion: ConfirmationView | None
    disponibilidad: str
    puede_enviar: bool
    pensando: bool
    aviso: str | None
    confirmando: bool = False   # resolución de confirmación en curso
    creando: bool = False       # creación de sesión en curso (deshabilita «Nueva»)
    eliminando: bool = False
    actividad: str = "Pensando…"
    document: DocumentStatusDTO = DocumentStatusDTO()
    document_busy: bool = False
    document_notice: str | None = None

    def __repr__(self) -> str:  # sin contenido de turnos ni de la confirmación
        return (
            f"ConversationSnapshot(estado={self.estado.value!r}, "
            f"sesiones={len(self.sesiones)}, "
            f"session_activa={self.session_activa!r}, "
            f"turnos={len(self.turnos)}, "
            f"confirmacion={self.confirmacion is not None}, "
            f"disponibilidad={self.disponibilidad!r}, "
            f"puede_enviar={self.puede_enviar}, pensando={self.pensando}, "
            f"confirmando={self.confirmando}, creando={self.creando})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# ---------------------------------------------------------------------------
# Puertos inyectables (frontera con la vista y con la fachada)
# ---------------------------------------------------------------------------


class ConversationViewPort(Protocol):
    """La vista solo necesita recibir snapshots inmutables."""

    def render(self, snapshot: ConversationSnapshot) -> None: ...


class FacadePort(Protocol):
    """Superficie EXACTA de `PresentationFacade` que el controlador consume."""

    @property
    def events(self) -> EventBus: ...

    async def list_sessions(
        self, active_id: str | None = None
    ) -> tuple[SessionListItemDTO, ...]: ...

    async def create_session(self) -> SessionListItemDTO: ...

    async def delete_session(self, session_id: str) -> CommandStatus: ...

    async def get_thread(self, session_id: str) -> ThreadDTO: ...

    async def send_message(self, session_id: str, text: str) -> ChatReplyDTO: ...

    async def get_pending_confirmation(
        self, session_id: str
    ) -> ConfirmCardDTO | None: ...

    async def confirm_pending_action(
        self, ref: PendingActionRef
    ) -> Any: ...

    async def reject_pending_action(self, ref: PendingActionRef) -> Any: ...


# `spawn(coro)` crea una tarea rastreada por el lifecycle (track_chat_task) y la
# devuelve. Inyectable: en pruebas se rastrea en una lista para comprobar cero
# huérfanas.
Spawn = Callable[["Coroutine[Any, Any, None]"], "asyncio.Task[Any]"]


class ConversationController:
    def __init__(
        self,
        facade: FacadePort,
        view: ConversationViewPort,
        spawn: Spawn,
        *,
        availability: str = "desconocida",
        initial_session: str | None = None,
        log: logging.Logger | None = None,
    ) -> None:
        self._facade = facade
        self._view = view
        self._spawn = spawn
        self._log = log if log is not None else logger

        self._state = ConversationState.INITIALIZING
        self._sessions: tuple[SessionItemView, ...] = ()
        self._active: str | None = None
        self._initial_session = initial_session
        self._turnos: tuple[TurnView, ...] = ()      # persistidos (get_thread)
        self._transient: tuple[TurnView, ...] = ()   # efímeros (no guardados)
        self._pending_ref: PendingActionRef | None = None
        self._pending_lines: tuple[str, ...] = ()
        self._pending_reforzada = False
        # Disponibilidad REAL inyectada por la composición (de facade.get_status()
        # en el boot): el primer render y el primer chip usan el valor auténtico.
        # Si arranca sin_conexion/no_disponible, el reposo será
        # PROVIDER_UNAVAILABLE (jamás se presenta como disponible).
        self._availability = availability

        # Coordinación: la generación se incrementa en cada cambio de sesión; una
        # tarea tardía comprueba sesión+generación vigentes antes de aplicar.
        self._generation = 0
        self._sending = False
        self._confirming = False
        self._creating = False
        self._deleting = False
        self._document = DocumentStatusDTO()
        self._document_busy = False
        self._document_notice: str | None = None
        self._card_refresh_pending = False
        self._aviso: str | None = None

        self._tasks: set[asyncio.Task[Any]] = set()
        self._unsubscribes: list[Callable[[], None]] = []

    @property
    def state(self) -> ConversationState:
        return self._state

    def current_snapshot(self) -> ConversationSnapshot:
        return self._snapshot()

    async def refresh_document(self) -> None:
        """Reconcile an edit made in the study desk with the legacy composer."""
        session, generation = self._active, self._generation
        if session is None or self._closing_or_closed():
            return
        document = await self._facade.get_document(session)
        if self._is_current(session, generation):
            self._document = document
            self._render()

    # ------------------------------------------------------------------
    # API pública (síncrona): la vista la llama desde slots de Qt
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Carga inicial: sesiones + sesión activa determinista + su hilo."""
        if self._state is not ConversationState.INITIALIZING:
            return
        self._subscribe_events()
        self._launch(self._do_start(self._generation))

    def select_session(self, session_id: str) -> None:
        if self._closing_or_closed() or self._deleting or self._document_busy:
            return
        if (
            session_id == self._active
            and self._state in _SENDABLE
        ):
            return  # reselección de la sesión ya activa: no-op
        self._generation += 1
        gen = self._generation
        self._active = session_id
        self._document = DocumentStatusDTO(available=self._document.available)
        self._document_notice = None
        # Purga el hilo efímero de la sesión anterior (sin mezclar turnos).
        self._turnos = ()
        self._transient = ()
        self._set_pending(None)
        self._aviso = None
        self._state = ConversationState.LOADING_SESSION
        self._render()
        self._launch(self._do_load(session_id, gen))

    def new_session(self) -> None:
        # No-op durante el arranque o mientras hay otra operación en curso
        # (creación, envío o confirmación): jamás dos creaciones simultáneas.
        if (
            self._closing_or_closed()
            or self._state is ConversationState.INITIALIZING
            or self._creating
            or self._deleting
            or self._sending
            or self._confirming
            or self._document_busy
        ):
            return
        self._creating = True
        gen = self._generation
        # NO se purga el hilo actual: si la creación falla, la sesión anterior
        # queda intacta (jamás su hilo vacío bajo su id). La vista puede
        # deshabilitar «Nueva conversación» con `creando`.
        self._render()
        self._launch(self._do_new_session(gen))

    def send(self, text: str, *, study_selection: tuple[str, int] | None = None,
             study_task: str | None = None) -> bool:
        """Intenta enviar. Devuelve True si ACEPTÓ y lanzó el envío; False si el
        texto estaba vacío, había otro envío/confirmación/creación en curso, o el
        controlador estaba cerrando/no podía enviar. El adapter limpia el campo
        SOLO ante True."""
        if self._closing_or_closed():
            return False
        cleaned = text.strip()
        if not cleaned:
            return False  # texto vacío: no se llama a la fachada
        if self._sending or self._confirming or self._creating or self._deleting or self._document_busy:
            # un solo envío global en vuelo; jamás durante una resolución de
            # confirmación ni una creación de sesión; doble Enter/clic no duplica
            return False
        if self._active is None or self._state not in _SENDABLE:
            return False
        self._sending = True
        self._activity = "Pensando…"
        session_id = self._active
        gen = self._generation
        # Turno del usuario optimista (transitorio hasta confirmar la persistencia).
        self._transient = (TurnView(rol="user", texto=cleaned, guardado=False),)
        self._aviso = None
        self._state = ConversationState.SENDING
        self._render()
        self._launch(self._do_send(session_id, cleaned, gen, study_selection=study_selection,
                                   study_task=study_task))
        return True

    def attach_pdf(self, path: str) -> bool:
        return self._change_pdf(path)

    def remove_pdf(self) -> bool:
        return self._change_pdf(None)

    def _change_pdf(self, path: str | None) -> bool:
        if not self._can_send() or self._pending_ref is not None:
            return False
        if path is not None and not self._document.available:
            return False
        if path is None and self._document.name is None:
            return False
        self._document_busy = True
        self._document_notice = None
        self._aviso = None
        self._render()
        self._launch(self._do_change_pdf(self._active, self._generation, path))
        return True

    async def _do_change_pdf(self, session_id: str, gen: int, path: str | None) -> None:
        try:
            if path is not None and self._document.space_name is not None:
                await self._facade.add_study_document(session_id, path)
                result = await self._facade.get_document(session_id)
            else:
                result = (await self._facade.attach_document(session_id, path) if path is not None
                          else await self._facade.remove_document(session_id))
            if self._is_current(session_id, gen):
                self._document = result
                self._aviso = ("PDF listo. Puedes preguntar por un tema o una página." if path is not None
                               else "PDF retirado. Las respuestas anteriores siguen en el historial.")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if self._is_current(session_id, gen):
                self._document_notice = error.user_message if isinstance(error, PdfError) else "No pude actualizar el PDF de esta conversación."
        finally:
            self._document_busy = False
            if not self._closing_or_closed():
                self._render()

    def confirm(self) -> None:
        self._resolve_pending(confirm=True)

    def reject(self) -> None:
        self._resolve_pending(confirm=False)

    async def aclose(self) -> None:
        """Cierre: ignora eventos nuevos, cancela y ESPERA sus tareas, purga las
        referencias efímeras y renderiza un último snapshot cerrado. Una
        cancelación EXTERIOR se propaga solo TRAS completar la limpieza."""
        if self._closing_or_closed():
            return
        self._state = ConversationState.CLOSING
        self._unsubscribe_all()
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
                    external = exc  # cancelación exterior: seguimos drenando
        self._purge()
        self._state = ConversationState.CLOSED
        self._render()
        if external is not None:
            raise external

    # ------------------------------------------------------------------
    # Trabajadores async (cada uno es una tarea rastreada)
    # ------------------------------------------------------------------

    def delete_session(self, session_id: str) -> None:
        """La vista ya pidió confirmación; validar de nuevo identidad y estado."""
        if (not self._can_send() or self._active != session_id
                or self._pending_ref is not None):
            return
        self._deleting = True
        self._generation += 1
        self._render()
        self._launch(self._do_delete_session(session_id))

    async def _do_delete_session(self, session_id: str) -> None:
        try:
            status = await self._facade.delete_session(session_id)
            if self._closing_or_closed():
                return
            if status not in (CommandStatus.OK, CommandStatus.GONE):
                self._aviso = "No se borró: termina la respuesta o resuelve la propuesta pendiente."
                return
            self._sessions = tuple(s for s in self._sessions if s.session_id != session_id)
            self._active = None
            self._purge()
            self._render()  # purga visible antes de cualquier recarga que pueda fallar
            await self._do_start(self._generation)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._aviso = "No pude verificar el borrado; vuelve a abrir la aplicación para actualizar la lista."
        finally:
            self._deleting = False
            if not self._closing_or_closed():
                self._render()

    async def _do_start(self, gen: int) -> None:
        try:
            sessions = await self._facade.list_sessions()
            if not sessions:
                created = await self._facade.create_session()
                sessions = (created,)
            active = sessions[0].session_id  # la más reciente (orden del repo)
            if any(s.session_id == self._initial_session for s in sessions):
                active = self._initial_session
            self._initial_session = None
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - arranque tolerante
            self._log.error(
                "No pude iniciar la conversación (%s).", type(error).__name__
            )
            if not self._closing_or_closed():
                self._aviso = "No pude iniciar la conversación."
                self._state = ConversationState.READY
                self._render()
            return
        if self._closing_or_closed() or self._generation != gen:
            return
        self._active = active
        self._sessions = _map_sessions(sessions, active)
        await self._load_thread_and_card(active, gen, keep_transient=False)

    async def _do_load(self, session_id: str, gen: int) -> None:
        await self._load_thread_and_card(session_id, gen, keep_transient=False)

    async def _do_new_session(self, gen: int) -> None:
        try:
            created = await self._facade.create_session()
        except asyncio.CancelledError:
            self._creating = False
            raise
        except Exception as error:  # noqa: BLE001
            self._creating = False
            self._log.error(
                "No pude crear la conversación (%s).", type(error).__name__
            )
            if self._closing_or_closed():
                return
            # La sesión anterior queda intacta (nunca se purgó su hilo); solo un
            # aviso honesto si seguimos en la misma selección.
            if self._generation == gen:
                self._aviso = "No pude crear la conversación."
            self._render()  # también limpia `creando` en la vista
            return
        self._creating = False
        if self._closing_or_closed():
            return
        if self._generation != gen:
            # El usuario cambió de sesión durante la creación: la sesión creada
            # EXISTE en storage, así que aparece en el panel como INACTIVA (con el
            # DTO seguro ya creado, SIN reconsultar), pero NO sustituye la
            # selección más reciente ni toca el hilo vigente. Solo se limpia
            # `creando`; la fila activa la recomputa el snapshot desde `_active`.
            self._sessions = _prepend_inactive(self._sessions, created)
            self._render()
            return
        self._generation += 1
        self._active = created.session_id
        self._document = DocumentStatusDTO(available=self._document.available)
        self._document_notice = None
        self._sessions = _upsert_active(self._sessions, created)
        self._turnos = ()
        self._transient = ()
        self._set_pending(None)
        self._aviso = None
        self._resolve_resting_state()
        self._render()

    async def _load_thread_and_card(
        self, session_id: str, gen: int, *, keep_transient: bool
    ) -> None:
        try:
            thread = await self._facade.get_thread(session_id)
            card = await self._facade.get_pending_confirmation(session_id)
            read_document = getattr(self._facade, "get_document", None)
            document = await read_document(session_id) if read_document is not None else DocumentStatusDTO()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            self._log.error(
                "No pude cargar la conversación (%s).", type(error).__name__
            )
            if self._is_current(session_id, gen):
                self._aviso = "No pude cargar esta conversación."
                self._resolve_resting_state()
                self._render()
            return
        if not self._is_current(session_id, gen):
            return  # una selección más reciente ganó: se descarta esta carga
        self._turnos = _map_turns(thread)
        self._document = document
        if not keep_transient:
            self._transient = ()
        self._set_pending(card)
        self._aviso = None
        self._resolve_resting_state()
        self._render()

    async def _do_send(self, session_id: str, text: str, gen: int,
                       *, study_selection: tuple[str, int] | None = None,
                       study_task: str | None = None) -> None:
        error: Exception | None = None
        reply: ChatReplyDTO | None = None
        speech = None
        self._activity = "Pensando…"
        def report(phase):
            labels = {"searching": "Buscando…", "reading": "Leyendo fuentes…", "answering": "Preparando respuesta…"}
            if phase in labels and self._sending and self._is_current(session_id, gen):
                self._activity = labels[phase]
                self._render()
        opener = getattr(self._view, "open_speech_turn", None)
        streamed_send = getattr(self._facade, "send_message_stream", None)
        if opener is not None and streamed_send is not None:
            try:
                speech = opener()
            except Exception:
                self._log.warning("Salida de voz no disponible; envío por texto.")
        try:
            observed_send = getattr(self._facade, "send_message_observed", None)
            if study_selection is not None or study_task is not None:
                reply = await self._facade.send_message(session_id, text, on_speech=speech,
                    on_progress=report, study_selection=study_selection,
                    **({'study_task': study_task} if study_task is not None else {}))
            elif observed_send is not None:
                reply = await observed_send(session_id, text, speech, report)
            else:
                reply = (await streamed_send(session_id, text, speech) if speech is not None
                         else await self._facade.send_message(session_id, text))
        except asyncio.CancelledError:
            if speech is not None:
                speech.cancel()
            self._sending = False
            raise
        except Exception as exc:  # noqa: BLE001 - la fachada no debería lanzar
            error = exc
            self._log.error(
                "Error inesperado al enviar (%s).", type(exc).__name__
            )
        self._sending = False
        if speech is not None and (error is not None or reply is None or
                not reply.persistida or not reply.completa or not self._is_current(session_id, gen)):
            speech.cancel()
        if self._closing_or_closed():
            return
        current = self._active == session_id and self._generation == gen
        if not current:
            # Desenlace tardío de una sesión ya NO visible: la respuesta pertenece
            # a `session_id` y (si se guardó) reaparecerá al volver; jamás se pinta
            # aquí. SIEMPRE se re-renderiza la sesión vigente para liberar el
            # candado global (p. ej. dejar `puede_enviar=True`), sin mostrar el
            # error ni contenido/aviso de la sesión de origen.
            self._render()
            return
        if error is not None or reply is None:
            self._transient = ()
            self._aviso = "No pude completar el envío; inténtalo de nuevo."
            self._resolve_resting_state()
            self._render()
            return
        if reply.rechazada:
            # Rechazo de la frontera: SÍ se persiste y se muestra como turno
            # normal (nunca como error). Log sin contenido.
            self._log.debug("Rechazo de la frontera (persistido); turno sereno.")
        if reply.persistida:
            try:
                shown = await self._reload_after_send(session_id, gen, reply)
            except BaseException:
                if speech is not None:
                    speech.cancel()
                raise
            if shown and self._is_current(session_id, gen) and reply.completa:
                if study_selection is not None and not reply.rechazada:
                    consumer = getattr(self._view, 'present_study_result', None)
                    if consumer is not None:
                        from asuna.interfaces.presentation.notes_dtos import StudyNoteSource
                        try:
                            consumer(StudyNoteSource(session_id, study_selection[0], study_selection[1], reply.texto))
                        except Exception:
                            self._log.warning('La respuesta se guardó, pero no pude preparar su exportación.')
                if speech is not None:
                    try:
                        speech.finish(reply.texto, reply.avatar_gesture)
                    except Exception:
                        self._log.warning("Salida de voz no disponible; texto conservado.")
                        speech.cancel()
                else:
                    self._present_voice(reply.texto)
            elif speech is not None:
                speech.cancel()
            if (shown and self._is_current(session_id, gen) and reply.completa
                    and not reply.rechazada and reply.avatar_gesture is not None and speech is None):
                consumer = getattr(self._view, "present_avatar_gesture", None)
                if consumer is not None:
                    consumer(reply.avatar_gesture)
        else:
            # No se guardó: se muestra la respuesta HONESTA como transitoria
            # (jamás se afirma que se guardó).
            self._transient = (
                TurnView(rol="user", texto=text, guardado=False),
                TurnView(rol="assistant", texto=reply.texto, guardado=False),
            )
            self._aviso = (
                "La respuesta llegó incompleta; no se guardó."
                if not reply.completa
                else "Este intercambio no se guardó."
            )
            self._resolve_resting_state()
            self._render()

    def _present_voice(self, text: str) -> None:
        # An optional output failure cannot change an already committed turn.
        consumer = getattr(self._view, "present_admitted_response", None)
        if consumer is not None:
            try:
                consumer(text)
            except Exception:
                self._log.warning("Salida de voz no disponible; texto conservado.")

    async def _reload_after_send(
        self, session_id: str, gen: int, reply: ChatReplyDTO
    ) -> bool:
        try:
            thread = await self._facade.get_thread(session_id)
            card = (
                await self._facade.get_pending_confirmation(session_id)
                if reply.hay_confirmacion
                else None
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            # Persistido pero el refresco del HILO falló: se informa que SÍ se
            # guardó y que no se pudo actualizar; JAMÁS se reenvía.
            self._log.error(
                "Guardado, pero no pude refrescar el hilo (%s).",
                type(error).__name__,
            )
            if self._is_current(session_id, gen):
                self._transient = ()
                self._aviso = (
                    "Guardé tu conversación, pero no pude actualizar la vista. "
                    "No la reenvíes."
                )
                self._resolve_resting_state()
                self._render()
            return False
        if not self._is_current(session_id, gen):
            return False
        # Hilo REAL recuperado.
        self._turnos = _map_turns(thread)
        self._transient = ()
        self._set_pending(card)
        self._aviso = reply.aviso
        self._resolve_resting_state()
        # Metadatos de sesiones (contador de turnos persistido) con `active_id`.
        # Si ESTO falla, el hilo YA se recuperó: no se reenvía ni se descarta la
        # conversación persistida; solo un aviso honesto.
        try:
            sessions = await self._facade.list_sessions(active_id=session_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            self._log.error(
                "Hilo actualizado, pero no pude refrescar la lista (%s).",
                type(error).__name__,
            )
            if self._is_current(session_id, gen):
                self._aviso = (
                    "Guardé tu conversación; la lista de sesiones no se actualizó."
                )
                self._render()
            return False
        if not self._is_current(session_id, gen):
            return False
        self._sessions = _map_sessions(sessions, session_id)
        self._render()
        return True

    def _resolve_pending(self, *, confirm: bool) -> None:
        if self._closing_or_closed():
            return
        if self._state is not ConversationState.PENDING_CONFIRMATION:
            return
        if (
            self._confirming
            or self._sending
            or self._creating
            or self._pending_ref is None
            or self._deleting
        ):
            # Jamás durante una resolución en curso, un envío o una CREACIÓN de
            # sesión: la tarjeta queda visible pero deshabilitada.
            return
        self._confirming = True
        ref = self._pending_ref
        session_id = self._active
        gen = self._generation
        self._render()  # refleja «confirmando» (botones deshabilitados)
        self._launch(self._do_resolve(ref, confirm, session_id, gen))

    async def _do_resolve(
        self,
        ref: PendingActionRef,
        confirm: bool,
        session_id: str | None,
        gen: int,
    ) -> None:
        try:
            if confirm:
                result = await self._facade.confirm_pending_action(ref)
            else:
                result = await self._facade.reject_pending_action(ref)
        except asyncio.CancelledError:
            self._confirming = False
            raise
        except Exception as error:  # noqa: BLE001
            self._confirming = False
            self._log.error(
                "Error al resolver la confirmación (%s).", type(error).__name__
            )
            if self._is_current(session_id, gen):
                self._aviso = "No pude procesar la confirmación."
                self._render()
            return
        self._confirming = False
        if not self._is_current(session_id, gen):
            # Desenlace tardío de una confirmación de otra sesión: se libera el
            # candado en la sesión vigente sin filtrar contenido de origen.
            self._render()
            return
        status = result.status
        if status is CommandStatus.REINFORCE_NEEDED:
            self._set_pending_from_dto(result.tarjeta)
            self._state = ConversationState.PENDING_CONFIRMATION
            self._aviso = "Es un dato sensible: confírmalo una vez más."
            self._render()
            return
        if status is CommandStatus.INCOMPLETE:
            # Falta un dato (p. ej. la hora): se conserva la tarjeta y se pide
            # completarlo escribiéndolo en el mensaje (ruta determinista).
            self._aviso = "Falta un dato (por ejemplo, la hora); dímelo en el mensaje."
            self._state = ConversationState.PENDING_CONFIRMATION
            self._render()
            return
        if status is CommandStatus.UNAVAILABLE:
            self._aviso = "Ahora no puedo procesar esa confirmación."
            self._state = ConversationState.PENDING_CONFIRMATION
            self._render()
            return
        aviso = _AVISOS_CONSUMIDA.get(status)
        if aviso is None and confirm and status is CommandStatus.STALE:
            aviso = _AVISO_NO_VIGENTE
        if aviso is not None:
            # Confirmación que no guardó ni corrigió nada: la propuesta se
            # consumió (duplicado, o el recuerdo a corregir cambió o se
            # olvidó) o la referencia ya no estaba vigente. Se retira YA su
            # referencia (solo si la tarjeta visible sigue siendo ESA), sin
            # depender de que el refresco posterior funcione, y se avisa sin
            # contenido, también si el refresco falla. El refresco puede
            # traer una propuesta nueva.
            if self._pending_ref == ref:
                self._set_pending(None)
            self._aviso = aviso
            self._resolve_resting_state()
            self._render()
            await self._refresh_after_mutation(
                session_id, gen, aviso=aviso, aviso_si_falla=aviso,
            )
            return
        # OK, EXPIRED y el STALE de un rechazo: la mutación (si la hubo) ya está
        # aplicada; se refresca UNA sola vez la tarjeta y el hilo. Un fallo del
        # refresco JAMÁS repite la mutación.
        await self._refresh_after_mutation(session_id, gen)

    async def _refresh_after_mutation(
        self, session_id: str | None, gen: int, *,
        aviso: str | None = None,
        aviso_si_falla: str = "Hecho, pero no pude actualizar la vista.",
    ) -> None:
        assert session_id is not None
        try:
            card = await self._facade.get_pending_confirmation(session_id)
            # La tarjeta se aplica en cuanto se lee (misma sesión y
            # generación): un fallo del historial no deja visible una
            # propuesta consumida ni oculta una nueva.
            if self._is_current(session_id, gen):
                self._set_pending(card)
            thread = await self._facade.get_thread(session_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            self._log.error(
                "Aplicado, pero no pude refrescar (%s).", type(error).__name__
            )
            if self._is_current(session_id, gen):
                self._aviso = aviso_si_falla
                self._resolve_resting_state()
                self._render()
            return
        if not self._is_current(session_id, gen):
            return
        self._turnos = _map_turns(thread)
        self._aviso = aviso
        self._resolve_resting_state()
        self._render()

    # ------------------------------------------------------------------
    # Eventos de la fachada (suscripción/desuscripción explícitas)
    # ------------------------------------------------------------------

    def _subscribe_events(self) -> None:
        events = self._facade.events
        self._unsubscribes.append(
            events.subscribe(
                EventKind.PROVIDER_AVAILABILITY_CHANGED, self._on_availability
            )
        )
        self._unsubscribes.append(
            events.subscribe(
                EventKind.PROPOSAL_PENDING_CHANGED, self._on_proposal
            )
        )

    def _unsubscribe_all(self) -> None:
        for off in self._unsubscribes:
            try:
                off()
            except Exception:  # noqa: BLE001 - desuscripción best-effort
                pass
        self._unsubscribes = []

    def _on_availability(self, payload: object) -> None:
        if self._closing_or_closed():
            return  # eventos durante el cierre se ignoran
        if isinstance(payload, str):
            self._availability = payload
        # Solo re-evalúa el reposo si estamos en reposo (no mid-operación).
        if self._state in (
            ConversationState.READY,
            ConversationState.PROVIDER_UNAVAILABLE,
            ConversationState.PENDING_CONFIRMATION,
        ):
            self._resolve_resting_state()
        self._render()

    def _on_proposal(self, payload: object) -> None:
        if self._closing_or_closed():
            return
        # Una operación propia (envío/confirmación) refresca en línea: el evento
        # que ella misma emite NO debe provocar un segundo refresco.
        if self._sending or self._confirming:
            return
        if self._state in (
            ConversationState.INITIALIZING,
            ConversationState.LOADING_SESSION,
        ):
            return
        if payload != self._active or self._active is None:
            return
        if self._card_refresh_pending:
            return  # coalescing: ya hay un refresco de tarjeta en curso
        self._card_refresh_pending = True
        self._launch(self._do_refresh_card(self._active, self._generation))

    async def _do_refresh_card(self, session_id: str, gen: int) -> None:
        try:
            card = await self._facade.get_pending_confirmation(session_id)
        except asyncio.CancelledError:
            self._card_refresh_pending = False
            raise
        except Exception as error:  # noqa: BLE001
            self._card_refresh_pending = False
            self._log.error(
                "No pude refrescar la propuesta (%s).", type(error).__name__
            )
            return
        self._card_refresh_pending = False
        if not self._is_current(session_id, gen):
            return
        if self._sending or self._confirming:
            return  # una operación tomó el control: que ella refresque
        self._set_pending(card)
        self._resolve_resting_state()
        self._render()

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------

    def _launch(self, coro: "Coroutine[Any, Any, None]") -> None:
        """Crea la tarea vía el spawn inyectado (rastreada por el lifecycle) y la
        registra también aquí para cancelarla y esperarla al cerrar."""
        task = self._spawn(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _closing_or_closed(self) -> bool:
        return self._state in (
            ConversationState.CLOSING,
            ConversationState.CLOSED,
        )

    def _is_current(self, session_id: str | None, gen: int) -> bool:
        return (
            not self._closing_or_closed()
            and self._active == session_id
            and self._generation == gen
        )

    def _resolve_resting_state(self) -> None:
        """Estado de reposo tras una operación: la confirmación pendiente tiene
        prioridad; luego el proveedor caído; si no, listo."""
        if self._pending_ref is not None:
            self._state = ConversationState.PENDING_CONFIRMATION
        elif self._availability in ("sin_conexion", "no_disponible"):
            self._state = ConversationState.PROVIDER_UNAVAILABLE
        else:
            self._state = ConversationState.READY

    def _set_pending(self, card: ConfirmCardDTO | None) -> None:
        if card is None:
            self._pending_ref = None
            self._pending_lines = ()
            self._pending_reforzada = False
        else:
            self._pending_ref = card.ref
            self._pending_lines = card.lineas
            self._pending_reforzada = card.reforzada

    def _set_pending_from_dto(self, card: ConfirmCardDTO | None) -> None:
        self._set_pending(card)

    def _purge(self) -> None:
        """Descarta referencias efímeras al hilo/propuesta (cambio de sesión o
        cierre)."""
        self._turnos = ()
        self._transient = ()
        self._set_pending(None)
        self._aviso = None
        self._document = DocumentStatusDTO()
        self._document_notice = None

    def _can_send(self) -> bool:
        return (
            self._state in _SENDABLE
            and not self._sending
            and not self._confirming
            and not self._creating
            and not self._deleting
            and not self._document_busy
            and self._active is not None
        )

    def _snapshot(self) -> ConversationSnapshot:
        # Invariante de fila activa: se recomputa `activa` desde `self._active`,
        # así que jamás queda una marca obsoleta tras un cambio de sesión o una
        # carga tardía. Como máximo UNA fila activa (0 si la activa no está
        # listada).
        sesiones = tuple(
            SessionItemView(
                session_id=s.session_id,
                titulo=s.titulo,
                turnos=s.turnos,
                activa=(s.session_id == self._active),
            )
            for s in self._sessions
        )
        confirmacion: ConfirmationView | None = None
        if self._pending_ref is not None:
            confirmacion = ConfirmationView(
                lineas=self._pending_lines,
                reforzada=self._pending_reforzada,
                procesando=self._confirming,
                puede_confirmar=(
                    not self._confirming
                    and not self._sending
                    and not self._creating
                    and not self._closing_or_closed()
                ),
            )
        return ConversationSnapshot(
            estado=self._state,
            sesiones=sesiones,
            session_activa=self._active,
            turnos=self._turnos + self._transient,
            confirmacion=confirmacion,
            disponibilidad=self._availability,
            puede_enviar=self._can_send(),
            pensando=self._state is ConversationState.SENDING,
            actividad=getattr(self, "_activity", "Pensando…"),
            aviso=self._aviso,
            confirmando=self._confirming,
            creando=self._creating,
            eliminando=self._deleting,
            document=self._document,
            document_busy=self._document_busy,
            document_notice=self._document_notice,
        )

    def _render(self) -> None:
        self._view.render(self._snapshot())


def _map_turns(thread: ThreadDTO) -> tuple[TurnView, ...]:
    return tuple(
        TurnView(rol=t.rol, texto=t.texto, guardado=True, hora_iso=t.hora_iso)
        for t in thread.turnos
    )


def _map_sessions(
    sessions: tuple[SessionListItemDTO, ...], active: str | None
) -> tuple[SessionItemView, ...]:
    return tuple(
        SessionItemView(
            session_id=s.session_id,
            titulo=s.titulo,
            turnos=s.turnos,
            activa=(s.session_id == active),
        )
        for s in sessions
    )


def _upsert_active(
    sessions: tuple[SessionItemView, ...], created: SessionListItemDTO
) -> tuple[SessionItemView, ...]:
    """Inserta la sesión recién creada (activa) al frente y desmarca las demás,
    sin re-consultar la lista."""
    nueva = SessionItemView(
        session_id=created.session_id,
        titulo=created.titulo,
        turnos=created.turnos,
        activa=True,
    )
    resto = tuple(
        SessionItemView(
            session_id=s.session_id,
            titulo=s.titulo,
            turnos=s.turnos,
            activa=False,
        )
        for s in sessions
        if s.session_id != created.session_id
    )
    return (nueva,) + resto


def _prepend_inactive(
    sessions: tuple[SessionItemView, ...], created: SessionListItemDTO
) -> tuple[SessionItemView, ...]:
    """Antepone la sesión recién creada como INACTIVA (sin duplicar) cuando la
    selección ya cambió: existe en storage y debe verse en el panel, pero no se
    selecciona. La marca `activa` la recomputa el snapshot desde `_active`."""
    if any(s.session_id == created.session_id for s in sessions):
        return sessions
    nueva = SessionItemView(
        session_id=created.session_id,
        titulo=created.titulo,
        turnos=created.turnos,
        activa=False,
    )
    return (nueva,) + sessions
