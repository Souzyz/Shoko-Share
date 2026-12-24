"""C6.2 — Controlador de la Conversación Desktop (lógica pura, sin Qt).

Pruebas adversariales con fakes deterministas: arranque, sesiones, envío,
respuestas tardías, confirmaciones, concurrencia, cierre, eventos y privacidad.
Sin tráfico real. Un test de compatibilidad usa la PresentationFacade REAL con
un proveedor falso que sí persiste.
"""

from __future__ import annotations

import asyncio
import collections
import logging
from pathlib import Path

import pytest

from asuna.interfaces.desktop.controllers.conversation import (
    ConversationController,
    ConversationSnapshot,
    ConversationState,
    ConfirmationView,
    TurnView,
)
from asuna.interfaces.presentation.dtos import (
    ChatReplyDTO,
    ConfirmCardDTO,
    PendingActionResult,
    SessionListItemDTO,
    ThreadDTO,
    ThreadTurnDTO,
)
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.refs import PendingActionRef
from asuna.interfaces.presentation.results import CommandStatus


# ---------------------------------------------------------------------------
# Builders y dobles de prueba
# ---------------------------------------------------------------------------


def reply(
    texto="Claro, el usuario.",
    provider="openai",
    completa=True,
    rechazada=False,
    hay_confirmacion=False,
    persistida=True,
) -> ChatReplyDTO:
    return ChatReplyDTO(
        texto=texto, provider=provider, completa=completa,
        rechazada=rechazada, hay_confirmacion=hay_confirmacion,
        persistida=persistida,
    )


def sess(sid, turnos=0) -> SessionListItemDTO:
    return SessionListItemDTO(
        session_id=sid, titulo=f"Conversación {sid}",
        creada_iso="2026-07-21T10:00:00", turnos=turnos,
    )


def turn(rol, texto) -> ThreadTurnDTO:
    return ThreadTurnDTO(rol=rol, texto=texto, hora_iso="2026-07-21T10:00:00+00:00")


def card(sid, lineas=("Voy a guardar:", "«algo»"), reforzada=False, kind="memory"):
    return ConfirmCardDTO(
        ref=PendingActionRef(
            capability_kind=kind, session_id=sid, action_id="a1",
            row_version=0, action_kind="create",
        ),
        lineas=lineas, reforzada=reforzada,
    )


class FakeView:
    def __init__(self) -> None:
        self.snapshots: list[ConversationSnapshot] = []

    def render(self, snapshot: ConversationSnapshot) -> None:
        self.snapshots.append(snapshot)

    @property
    def last(self) -> ConversationSnapshot:
        return self.snapshots[-1]


class Tracker:
    """Representa la frontera `track_chat_task`: toda tarea de chat pasa por
    aquí, para comprobar cero huérfanas."""

    def __init__(self) -> None:
        self.tasks: list[asyncio.Task] = []

    def spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task

    def all_done(self) -> bool:
        return all(t.done() for t in self.tasks)


class FakeFacade:
    def __init__(self) -> None:
        self._events = EventBus()
        self.sessions: list[SessionListItemDTO] = []   # más reciente primero
        self.threads: dict[str, list[ThreadTurnDTO]] = {}
        self.pending: dict[str, ConfirmCardDTO | None] = {}
        self.send_replies: list[ChatReplyDTO] = []
        self.confirm_result = PendingActionResult(status=CommandStatus.OK)
        self.reject_result = PendingActionResult(status=CommandStatus.OK)
        self.calls: collections.Counter = collections.Counter()
        self._create_n = 0
        # Compuertas de temporización.
        self.send_gate: asyncio.Event | None = None
        self.confirm_gate: asyncio.Event | None = None
        self.create_gate: asyncio.Event | None = None
        self.thread_gates: dict[str, asyncio.Event] = {}
        # Inyección de errores.
        self.send_raises: BaseException | None = None
        self.thread_raises: set[str] = set()
        self.create_raises: BaseException | None = None
        self.list_raises: bool = False
        # Emisión de disponibilidad durante el envío.
        self.emit_availability_on_send: str | None = None

    @property
    def events(self) -> EventBus:
        return self._events

    async def list_sessions(self, active_id=None):
        self.calls["list"] += 1
        if self.list_raises:
            raise RuntimeError("list boom")
        return tuple(
            SessionListItemDTO(
                session_id=s.session_id, titulo=s.titulo,
                creada_iso=s.creada_iso, turnos=s.turnos,
                activa=(s.session_id == active_id),
            )
            for s in self.sessions
        )

    async def create_session(self):
        self.calls["create"] += 1
        if self.create_gate is not None:
            await self.create_gate.wait()
        if self.create_raises is not None:
            raise self.create_raises
        self._create_n += 1
        sid = f"new-{self._create_n}"
        dto = SessionListItemDTO(
            session_id=sid, titulo=f"Conversación {sid}",
            creada_iso="2026-07-21T10:00:00", turnos=0, activa=True,
        )
        self.sessions = [dto] + self.sessions
        self.threads.setdefault(sid, [])
        return dto

    async def get_thread(self, session_id):
        self.calls["thread"] += 1
        gate = self.thread_gates.get(session_id)
        if gate is not None:
            await gate.wait()
        if session_id in self.thread_raises:
            raise RuntimeError("thread boom")
        return ThreadDTO(
            session_id=session_id,
            turnos=tuple(self.threads.get(session_id, ())),
        )

    async def send_message(self, session_id, text):
        self.calls["send"] += 1
        if self.send_gate is not None:
            await self.send_gate.wait()
        if self.send_raises is not None:
            raise self.send_raises
        if self.emit_availability_on_send is not None:
            self._events.emit(
                EventKind.PROVIDER_AVAILABILITY_CHANGED,
                self.emit_availability_on_send,
            )
        return self.send_replies.pop(0) if self.send_replies else reply()

    async def get_pending_confirmation(self, session_id):
        self.calls["pending"] += 1
        return self.pending.get(session_id)

    async def confirm_pending_action(self, ref):
        self.calls["confirm"] += 1
        if self.confirm_gate is not None:
            await self.confirm_gate.wait()
        if self.confirm_result.status is CommandStatus.OK:
            self.pending[ref.session_id] = None  # consume la tarjeta
        return self.confirm_result

    async def reject_pending_action(self, ref):
        self.calls["reject"] += 1
        if self.reject_result.status is CommandStatus.OK:
            self.pending[ref.session_id] = None
        return self.reject_result


async def drain(tracker: Tracker) -> None:
    for _ in range(200):
        pending = [t for t in tracker.tasks if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


async def settle(n: int = 8) -> None:
    """Cede el control varias veces para dejar avanzar tareas NO bloqueadas, sin
    esperar a las que están detenidas a propósito en una compuerta."""
    for _ in range(n):
        await asyncio.sleep(0)


def build(facade: FakeFacade):
    tracker = Tracker()
    view = FakeView()
    controller = ConversationController(facade, view, tracker.spawn)
    return controller, view, tracker


async def start(facade: FakeFacade):
    controller, view, tracker = build(facade)
    controller.start()
    await drain(tracker)
    return controller, view, tracker


# ---------------------------------------------------------------------------
# Arranque y sesiones
# ---------------------------------------------------------------------------


class TestStartup:
    async def test_no_sessions_creates_exactly_one(self) -> None:
        facade = FakeFacade()  # sin sesiones
        controller, view, _ = await start(facade)
        assert facade.calls["create"] == 1  # exactamente una
        assert controller.state is ConversationState.READY
        assert len(view.last.sesiones) == 1
        assert view.last.session_activa is not None
        assert view.last.sesiones[0].activa is True

    async def test_with_sessions_selects_most_recent(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A", turnos=6), sess("B", turnos=4)]  # A más reciente
        facade.threads["A"] = [turn("user", "hola A")]
        controller, view, _ = await start(facade)
        assert facade.calls["create"] == 0  # no crea si ya hay
        assert view.last.session_activa == "A"
        assert controller.state is ConversationState.READY
        assert len(view.last.turnos) == 1

    async def test_new_session_becomes_active(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        controller, view, tracker = await start(facade)
        controller.new_session()
        await drain(tracker)
        assert facade.calls["create"] == 1
        assert view.last.session_activa == "new-1"
        assert view.last.sesiones[0].session_id == "new-1"
        assert view.last.sesiones[0].activa is True
        assert controller.state is ConversationState.READY


# ---------------------------------------------------------------------------
# Disponibilidad inicial inyectada (composición)
# ---------------------------------------------------------------------------


class TestInitialAvailability:
    async def _start_with(self, availability: str):
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        tracker = Tracker()
        view = FakeView()
        controller = ConversationController(
            facade, view, tracker.spawn, availability=availability
        )
        controller.start()
        await drain(tracker)
        return facade, controller, view

    async def test_initial_disponible(self) -> None:
        _f, controller, view = await self._start_with("disponible")
        assert view.last.disponibilidad == "disponible"  # primer snapshot real
        assert controller.state is ConversationState.READY

    async def test_initial_sin_conexion(self) -> None:
        _f, controller, view = await self._start_with("sin_conexion")
        assert view.last.disponibilidad == "sin_conexion"
        assert controller.state is ConversationState.PROVIDER_UNAVAILABLE

    async def test_initial_no_disponible(self) -> None:
        _f, controller, view = await self._start_with("no_disponible")
        assert view.last.disponibilidad == "no_disponible"
        assert controller.state is ConversationState.PROVIDER_UNAVAILABLE

    async def test_later_event_updates_availability(self) -> None:
        facade, controller, view = await self._start_with("sin_conexion")
        assert controller.state is ConversationState.PROVIDER_UNAVAILABLE
        # Un evento posterior lo pone disponible (sin métodos privados).
        facade.events.emit(EventKind.PROVIDER_AVAILABILITY_CHANGED, "disponible")
        assert view.last.disponibilidad == "disponible"
        assert controller.state is ConversationState.READY


# ---------------------------------------------------------------------------
# Cambio de sesión y respuestas/cargas tardías
# ---------------------------------------------------------------------------


class TestSessionSwitching:
    async def test_late_load_A_never_replaces_newer_B(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("C"), sess("A"), sess("B")]
        facade.threads["A"] = [turn("assistant", "soy A")]
        facade.threads["B"] = [turn("assistant", "soy B")]
        controller, view, tracker = await start(facade)  # activa C
        gate_a = asyncio.Event()
        facade.thread_gates["A"] = gate_a
        controller.select_session("A")  # carga de A bloqueada
        await asyncio.sleep(0)
        controller.select_session("B")  # B gana; carga y renderiza
        await settle()  # deja cargar B sin esperar a la carga bloqueada de A
        assert view.last.session_activa == "B"
        assert [t.texto for t in view.last.turnos] == ["soy B"]
        gate_a.set()  # la carga tardía de A llega...
        await drain(tracker)
        # ...y se descarta: sigue mostrándose B, sin mezclar turnos.
        assert view.last.session_activa == "B"
        assert [t.texto for t in view.last.turnos] == ["soy B"]

    async def test_send_in_A_then_switch_to_B_no_bleed(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A"), sess("B")]
        facade.threads["A"] = []
        facade.threads["B"] = [turn("assistant", "hola desde B")]
        facade.send_gate = asyncio.Event()
        facade.send_replies = [reply(texto="respuesta de A", persistida=True)]
        controller, view, tracker = await start(facade)  # activa A
        controller.send("pregunta en A")
        await asyncio.sleep(0)
        controller.select_session("B")  # cambia a B mientras A responde
        await asyncio.sleep(0)
        facade.send_gate.set()  # A responde tarde
        await drain(tracker)
        # La respuesta de A JAMÁS aparece en B.
        assert view.last.session_activa == "B"
        textos = [t.texto for t in view.last.turnos]
        assert "respuesta de A" not in textos
        assert "pregunta en A" not in textos
        assert textos == ["hola desde B"]
        assert view.last.pensando is False


# ---------------------------------------------------------------------------
# Envío
# ---------------------------------------------------------------------------


class TestSending:
    async def test_empty_text_does_not_call_facade(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        controller, view, tracker = await start(facade)
        controller.send("   ")
        await drain(tracker)
        assert facade.calls["send"] == 0

    async def test_send_returns_bool(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_gate = asyncio.Event()
        controller, view, tracker = await start(facade)
        assert controller.send("   ") is False        # vacío
        assert controller.send("hola") is True         # aceptado
        assert controller.send("otra vez") is False    # ocupado (en vuelo)
        facade.send_gate.set()
        await drain(tracker)
        assert facade.calls["send"] == 1

    async def test_spending_heads_up_is_shown_next_to_the_reply(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        near = reply().model_copy(update={"aviso": "Cerca del tope."})
        facade.send_replies = [near, reply()]
        controller, view, tracker = await start(facade)
        controller.send("hola")
        await drain(tracker)
        assert view.last.aviso == "Cerca del tope."
        controller.send("otra")
        await drain(tracker)
        assert view.last.aviso is None

    async def test_double_send_calls_facade_once(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_gate = asyncio.Event()
        controller, view, tracker = await start(facade)
        controller.send("hola")
        controller.send("hola otra vez")  # doble Enter/clic
        await asyncio.sleep(0)
        assert facade.calls["send"] == 1
        facade.send_gate.set()
        await drain(tracker)
        assert facade.calls["send"] == 1

    async def test_persisted_success_reloads_thread(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_replies = [reply(persistida=True)]
        controller, view, tracker = await start(facade)
        # Al persistir, el hilo real ahora tiene el intercambio.
        facade.threads["A"] = [turn("user", "hola"), turn("assistant", "Claro, el usuario.")]
        controller.send("hola")
        await drain(tracker)
        assert [t.texto for t in view.last.turnos] == ["hola", "Claro, el usuario."]
        assert all(t.guardado for t in view.last.turnos)  # persistidos
        assert controller.state is ConversationState.READY

    async def test_persisted_but_refresh_fails_informs_and_never_resends(
        self,
    ) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_replies = [reply(persistida=True)]
        controller, view, tracker = await start(facade)
        facade.thread_raises.add("A")  # el refresco posterior falla
        controller.send("hola")
        await drain(tracker)
        assert facade.calls["send"] == 1  # jamás reenvía
        assert "Guardé" in view.last.aviso and "reenvíes" in view.last.aviso

    async def test_not_persisted_shows_transient_unsaved(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_replies = [
            reply(texto="Estoy sin internet.", provider="core", persistida=False)
        ]
        controller, view, tracker = await start(facade)
        controller.send("hola")
        await drain(tracker)
        turnos = view.last.turnos
        assert [t.texto for t in turnos] == ["hola", "Estoy sin internet."]
        assert all(t.guardado is False for t in turnos)  # transitorios
        assert "no se guardó" in view.last.aviso
        # No recargó el hilo (nada que recargar).
        assert facade.calls["thread"] == 1  # solo el de start

    async def test_incomplete_reply_marked(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_replies = [
            reply(texto="Empecé a", provider="core", completa=False, persistida=False)
        ]
        controller, view, tracker = await start(facade)
        controller.send("hola")
        await drain(tracker)
        assert "incompleta" in view.last.aviso

    async def test_refusal_shown_as_normal_turn(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_replies = [reply(rechazada=True, persistida=True)]
        controller, view, tracker = await start(facade)
        facade.threads["A"] = [
            turn("user", "hazme un programa"),
            turn("assistant", "Eso no es algo en lo que participe."),
        ]
        controller.send("hazme un programa")
        await drain(tracker)
        # Persistido y mostrado como turno normal, sin aviso de error.
        assert view.last.aviso is None
        assert controller.state is ConversationState.READY

    async def test_offline_sets_provider_unavailable(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.emit_availability_on_send = "sin_conexion"
        facade.send_replies = [
            reply(texto="Sin internet.", provider="core", persistida=False)
        ]
        controller, view, tracker = await start(facade)
        controller.send("hola")
        await drain(tracker)
        assert view.last.disponibilidad == "sin_conexion"
        assert controller.state is ConversationState.PROVIDER_UNAVAILABLE

    async def test_confirmation_after_send(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_replies = [reply(hay_confirmacion=True, persistida=True)]
        controller, view, tracker = await start(facade)
        facade.pending["A"] = card("A")
        controller.send("recuerda que...")
        await drain(tracker)
        assert controller.state is ConversationState.PENDING_CONFIRMATION
        assert view.last.confirmacion is not None


# ---------------------------------------------------------------------------
# Confirmaciones estructuradas
# ---------------------------------------------------------------------------


class TestConfirmations:
    async def _with_card(self):
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.pending["A"] = card("A")
        controller, view, tracker = await start(facade)
        assert controller.state is ConversationState.PENDING_CONFIRMATION
        return facade, controller, view, tracker

    async def test_confirm_ok_clears_card(self) -> None:
        facade, controller, view, tracker = await self._with_card()
        controller.confirm()
        await drain(tracker)
        assert facade.calls["confirm"] == 1
        assert view.last.confirmacion is None
        assert controller.state is ConversationState.READY

    async def test_reject_ok_clears_card(self) -> None:
        facade, controller, view, tracker = await self._with_card()
        controller.reject()
        await drain(tracker)
        assert facade.calls["reject"] == 1
        assert view.last.confirmacion is None
        assert controller.state is ConversationState.READY

    async def test_double_confirm_calls_once(self) -> None:
        facade, controller, view, tracker = await self._with_card()
        facade.confirm_gate = asyncio.Event()
        controller.confirm()
        controller.confirm()  # doble clic
        await asyncio.sleep(0)
        assert facade.calls["confirm"] == 1
        facade.confirm_gate.set()
        await drain(tracker)
        assert facade.calls["confirm"] == 1

    async def test_stale_refreshes_and_removes_card(self) -> None:
        facade, controller, view, tracker = await self._with_card()
        facade.confirm_result = PendingActionResult(status=CommandStatus.STALE)
        facade.pending["A"] = None  # la propuesta ya no existe
        controller.confirm()
        await drain(tracker)
        assert view.last.confirmacion is None
        assert controller.state is ConversationState.READY

    async def test_incomplete_keeps_card(self) -> None:
        facade, controller, view, tracker = await self._with_card()
        facade.confirm_result = PendingActionResult(status=CommandStatus.INCOMPLETE)
        controller.confirm()
        await drain(tracker)
        assert controller.state is ConversationState.PENDING_CONFIRMATION
        assert view.last.confirmacion is not None
        assert "Falta" in view.last.aviso

    async def test_unavailable_keeps_card(self) -> None:
        facade, controller, view, tracker = await self._with_card()
        facade.confirm_result = PendingActionResult(status=CommandStatus.UNAVAILABLE)
        controller.confirm()
        await drain(tracker)
        assert controller.state is ConversationState.PENDING_CONFIRMATION
        assert view.last.confirmacion is not None

    async def test_reinforce_needed_updates_card(self) -> None:
        facade, controller, view, tracker = await self._with_card()
        facade.confirm_result = PendingActionResult(
            status=CommandStatus.REINFORCE_NEEDED,
            tarjeta=card("A", lineas=("Confírmalo de nuevo:", "«algo»"), reforzada=True),
        )
        controller.confirm()
        await drain(tracker)
        assert controller.state is ConversationState.PENDING_CONFIRMATION
        assert view.last.confirmacion.reforzada is True


# ---------------------------------------------------------------------------
# Cierre y concurrencia
# ---------------------------------------------------------------------------


class TestClose:
    async def test_close_during_load_cancels_and_cleans(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A"), sess("B")]
        controller, view, tracker = await start(facade)
        facade.thread_gates["B"] = asyncio.Event()  # carga de B se bloquea
        controller.select_session("B")
        await asyncio.sleep(0)
        await controller.aclose()
        assert controller.state is ConversationState.CLOSED
        assert tracker.all_done()  # cero huérfanas

    async def test_close_during_send_cancels_and_cleans(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_gate = asyncio.Event()
        controller, view, tracker = await start(facade)
        controller.send("hola")
        await asyncio.sleep(0)
        await controller.aclose()
        assert controller.state is ConversationState.CLOSED
        assert tracker.all_done()
        assert facade.calls["send"] == 1

    async def test_close_is_idempotent(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        controller, view, tracker = await start(facade)
        await controller.aclose()
        await controller.aclose()  # no-op
        assert controller.state is ConversationState.CLOSED

    async def test_external_cancel_of_close_still_cleans(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_gate = asyncio.Event()
        controller, view, tracker = await start(facade)
        controller.send("hola")
        await asyncio.sleep(0)
        closing = asyncio.ensure_future(controller.aclose())
        await asyncio.sleep(0)  # deja que cancele el envío y empiece a drenar
        closing.cancel()  # cancelación EXTERIOR del cierre
        with pytest.raises(asyncio.CancelledError):
            await closing
        # Pese a la cancelación, la limpieza concluyó: CLOSED y sin huérfanas.
        assert controller.state is ConversationState.CLOSED
        assert tracker.all_done()

    async def test_events_after_close_are_ignored(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        controller, view, tracker = await start(facade)
        await controller.aclose()
        n = len(view.snapshots)
        # Emitir tras el cierre no debe renderizar ni crear tareas (desuscrito).
        facade.events.emit(EventKind.PROVIDER_AVAILABILITY_CHANGED, "sin_conexion")
        facade.events.emit(EventKind.PROPOSAL_PENDING_CHANGED, "A")
        # Y llamar los handlers directamente es no-op.
        controller._on_availability("no_disponible")
        controller._on_proposal("A")
        assert len(view.snapshots) == n
        assert tracker.all_done()


# ---------------------------------------------------------------------------
# Privacidad
# ---------------------------------------------------------------------------


class TestPrivacy:
    def test_turn_and_confirmation_repr_redacted(self) -> None:
        secreto = "DENTISTA-SECRETO-ROMA"
        t = TurnView(rol="user", texto=secreto, guardado=True)
        c = ConfirmationView(lineas=(f"«{secreto}»",), reforzada=True)
        assert secreto not in repr(t) + str(t)
        assert secreto not in repr(c) + str(c)

    async def test_snapshot_repr_has_no_content(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.threads["A"] = [turn("user", "SECRETO-EN-HILO")]
        facade.pending["A"] = card("A", lineas=("«OTRO-SECRETO»",))
        controller, view, _ = await start(facade)
        blob = repr(view.last) + str(view.last)
        assert "SECRETO-EN-HILO" not in blob
        assert "OTRO-SECRETO" not in blob

    async def test_error_logs_have_no_content(self, caplog) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_raises = RuntimeError("PALABRA-SECRETA-EN-ERROR")
        controller, view, tracker = await start(facade)
        with caplog.at_level(logging.DEBUG):
            controller.send("mensaje privado del usuario")
            await drain(tracker)
        blob = "\n".join(r.getMessage() for r in caplog.records)
        assert "mensaje privado del usuario" not in blob
        assert "PALABRA-SECRETA-EN-ERROR" not in blob  # solo el TIPO de error


# ---------------------------------------------------------------------------
# Reproducciones exactas de la auditoría (microfixes 1–5)
# ---------------------------------------------------------------------------


class TestAuditMicrofixes:
    async def _active_ids(self, snapshot):
        return [s.session_id for s in snapshot.sesiones if s.activa]

    async def test_1_switch_updates_active_row(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A"), sess("B")]
        controller, view, tracker = await start(facade)  # activa A
        controller.select_session("B")
        # Marca inmediata: B activa, A desmarcada (antes de que cargue B).
        imm = view.last
        assert imm.session_activa == "B"
        assert [s.session_id for s in imm.sesiones if s.activa] == ["B"]
        await drain(tracker)
        assert view.last.session_activa == "B"
        assert [s.session_id for s in view.last.sesiones if s.activa] == ["B"]

    async def test_2_fast_A_B_C_no_prior_marks(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A"), sess("B"), sess("C")]
        controller, view, tracker = await start(facade)
        controller.select_session("B")
        controller.select_session("C")  # cambio rápido
        await drain(tracker)
        assert view.last.session_activa == "C"
        # Exactamente una fila activa, y es C (sin marcas de A ni B).
        assert [s.session_id for s in view.last.sesiones if s.activa] == ["C"]

    async def test_3_blocked_confirmation_exposes_processing(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.pending["A"] = card("A")
        controller, view, tracker = await start(facade)
        facade.confirm_gate = asyncio.Event()
        controller.confirm()  # queda bloqueada en la fachada
        snap = view.last
        assert snap.confirmando is True
        assert snap.puede_enviar is False          # no se puede enviar
        assert snap.confirmacion.procesando is True
        assert snap.confirmacion.puede_confirmar is False  # ambos botones off
        facade.confirm_gate.set()
        await drain(tracker)

    async def test_4_send_during_confirmation_is_noop(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.pending["A"] = card("A")
        controller, view, tracker = await start(facade)
        facade.confirm_gate = asyncio.Event()
        controller.confirm()
        await settle()
        controller.send("hola")  # durante la confirmación: no-op
        await settle()
        assert facade.calls["send"] == 0
        facade.confirm_gate.set()
        await drain(tracker)

    async def test_5_late_error_of_A_reactivates_B(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A"), sess("B")]
        facade.threads["A"] = []
        facade.threads["B"] = [turn("assistant", "hola desde B")]
        facade.send_gate = asyncio.Event()
        facade.send_raises = RuntimeError("boom A")  # el envío de A falla
        controller, view, tracker = await start(facade)  # activa A
        controller.send("pregunta en A")
        await settle()
        controller.select_session("B")
        await settle()  # B carga; el candado global mantiene puede_enviar False
        assert view.last.session_activa == "B"
        assert view.last.puede_enviar is False
        facade.send_gate.set()  # A responde tarde (y falla)
        await drain(tracker)
        snap = view.last
        assert snap.session_activa == "B"
        assert snap.puede_enviar is True          # B reactivada
        assert snap.aviso is None                 # el error de A no se filtró
        assert [t.texto for t in snap.turnos] == ["hola desde B"]

    async def test_6_double_new_session_creates_one(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        controller, view, tracker = await start(facade)
        facade.create_gate = asyncio.Event()
        controller.new_session()
        controller.new_session()  # doble clic
        await settle()
        assert facade.calls["create"] == 1
        facade.create_gate.set()
        await drain(tracker)
        assert facade.calls["create"] == 1

    async def test_7_new_session_during_initializing_is_noop(self) -> None:
        facade = FakeFacade()  # sin sesiones: el arranque crea una
        controller, view, tracker = build(facade)
        controller.start()
        controller.new_session()  # durante INITIALIZING: no-op
        await drain(tracker)
        assert facade.calls["create"] == 1  # solo la del arranque

    async def test_8_create_failure_keeps_previous_session(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A", turnos=3)]
        facade.threads["A"] = [turn("user", "hola A")]
        controller, view, tracker = await start(facade)
        facade.create_raises = RuntimeError("no create")
        controller.new_session()
        await drain(tracker)
        snap = view.last
        assert snap.session_activa == "A"                      # intacta
        assert [t.texto for t in snap.turnos] == ["hola A"]    # hilo NO vaciado
        assert snap.creando is False
        assert snap.aviso is not None and "crear" in snap.aviso
        assert facade.calls["create"] == 1

    async def test_9_persisted_send_updates_turn_counter(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A", turnos=0)]
        controller, view, tracker = await start(facade)
        assert view.last.sesiones[0].turnos == 0
        facade.send_replies = [reply(persistida=True)]
        # El núcleo persistió: hilo y metadatos reflejan el intercambio.
        facade.threads["A"] = [turn("user", "hola"), turn("assistant", "Claro, el usuario.")]
        facade.sessions = [sess("A", turnos=2)]
        controller.send("hola")
        await drain(tracker)
        assert view.last.sesiones[0].turnos == 2  # contador actualizado
        assert [t.texto for t in view.last.turnos] == ["hola", "Claro, el usuario."]

    async def test_10_not_persisted_send_keeps_counter(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A", turnos=5)]
        controller, view, tracker = await start(facade)
        facade.send_replies = [reply(provider="core", persistida=False)]
        controller.send("hola")
        await drain(tracker)
        assert view.last.sesiones[0].turnos == 5  # sin cambios
        assert facade.calls["list"] == 1          # sin refresco de metadatos

    async def test_11_metadata_refresh_failure_keeps_thread(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A", turnos=0)]
        controller, view, tracker = await start(facade)
        facade.send_replies = [reply(persistida=True)]
        facade.threads["A"] = [turn("user", "hola"), turn("assistant", "Claro.")]
        facade.list_raises = True  # el refresco de metadatos falla
        controller.send("hola")
        await drain(tracker)
        snap = view.last
        assert facade.calls["send"] == 1  # JAMÁS reenvía
        # El hilo recuperado se conserva (no se descarta).
        assert [t.texto for t in snap.turnos] == ["hola", "Claro."]
        assert snap.aviso is not None and "lista" in snap.aviso

    async def test_12_new_snapshot_flags_have_no_content(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.threads["A"] = [turn("user", "SECRETO-EN-HILO")]
        facade.pending["A"] = card("A", lineas=("«OTRO-SECRETO»",))
        controller, view, _ = await start(facade)
        blob = repr(view.last) + str(view.last)
        assert "SECRETO-EN-HILO" not in blob
        assert "OTRO-SECRETO" not in blob
        # Los flags nuevos son observables y no llevan contenido.
        assert "confirmando=" in repr(view.last)
        assert "creando=" in repr(view.last)


# ---------------------------------------------------------------------------
# Borde simétrico de `_creating`: confirmación bloqueada + creación tras cambio
# ---------------------------------------------------------------------------


class TestCreatingSymmetry:
    async def _with_card_and_creating(self):
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.pending["A"] = card("A")
        controller, view, tracker = await start(facade)
        assert controller.state is ConversationState.PENDING_CONFIRMATION
        facade.create_gate = asyncio.Event()
        controller.new_session()  # _creating=True, bloqueada en create_session
        await settle()
        return facade, controller, view, tracker

    async def test_confirm_during_creation_is_noop(self) -> None:
        facade, controller, view, tracker = await self._with_card_and_creating()
        controller.confirm()  # durante la creación: no-op
        await settle()
        assert facade.calls["confirm"] == 0
        facade.create_gate.set()
        await drain(tracker)

    async def test_reject_during_creation_is_noop(self) -> None:
        facade, controller, view, tracker = await self._with_card_and_creating()
        controller.reject()  # durante la creación: no-op
        await settle()
        assert facade.calls["reject"] == 0
        facade.create_gate.set()
        await drain(tracker)

    async def test_snapshot_during_creation_disables_confirm(self) -> None:
        facade, controller, view, tracker = await self._with_card_and_creating()
        snap = view.last
        assert snap.creando is True
        assert snap.confirmacion is not None  # la tarjeta permanece visible...
        assert snap.confirmacion.puede_confirmar is False  # ...pero deshabilitada
        assert snap.confirmacion.lineas  # contenido/ref intactos
        facade.create_gate.set()
        await drain(tracker)

    async def test_late_creation_after_switch_keeps_B_active(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A"), sess("B")]
        facade.threads["A"] = []
        facade.threads["B"] = [turn("assistant", "soy B")]
        controller, view, tracker = await start(facade)  # activa A
        facade.create_gate = asyncio.Event()
        controller.new_session()  # crea (bloqueada)
        await settle()
        controller.select_session("B")  # cambia la selección
        await settle()
        assert view.last.session_activa == "B"
        facade.create_gate.set()  # la creación termina TARDE
        await drain(tracker)
        snap = view.last
        # B permanece activa; la creada NO la sustituye.
        assert snap.session_activa == "B"
        assert [s.session_id for s in snap.sesiones if s.activa] == ["B"]
        # La sesión creada aparece UNA vez e INACTIVA (existe en storage).
        creadas = [s for s in snap.sesiones if s.session_id == "new-1"]
        assert len(creadas) == 1 and creadas[0].activa is False
        # Sin mezcla de turnos; `_creating` liberado; B vuelve a permitir envío.
        assert [t.texto for t in snap.turnos] == ["soy B"]
        assert snap.creando is False
        assert snap.puede_enviar is True

    async def test_late_creation_repr_has_no_content(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A"), sess("B")]
        facade.threads["B"] = [turn("assistant", "SECRETO-EN-B")]
        controller, view, tracker = await start(facade)
        facade.create_gate = asyncio.Event()
        controller.new_session()
        await settle()
        controller.select_session("B")
        await settle()
        facade.create_gate.set()
        await drain(tracker)
        blob = repr(view.last) + str(view.last)
        assert "SECRETO-EN-B" not in blob


# ---------------------------------------------------------------------------
# Compatibilidad con la PresentationFacade REAL (proveedor falso, sin red)
# ---------------------------------------------------------------------------


class TestRealFacadeCompat:
    async def test_send_persists_and_reloads_with_real_facade(
        self, tmp_path: Path
    ) -> None:
        from datetime import datetime, timezone

        from asuna.config.settings import BudgetSettings
        from asuna.core.conversation import ConversationReply
        from asuna.core.session import SessionService
        from asuna.interfaces.presentation.facade import PresentationFacade
        from asuna.llm.budget import BudgetService
        from asuna.llm.models import UsageMetadata
        from asuna.storage.db import Database
        from asuna.storage.migrations_runner import apply_migrations
        from asuna.storage.repos.session_state import SessionStateRepo
        from asuna.storage.repos.usage_costs import UsageCostsRepo

        now = datetime(2026, 7, 21, 16, 30, tzinfo=timezone.utc)
        db = Database(tmp_path / "asuna.db")
        await apply_migrations(db)
        session = SessionService(SessionStateRepo(db))

        class PersistingFakeConversation:
            async def handle(self, session_id, text, now=None, *, on_progress=None):
                await session.append_exchange(
                    session_id, text, "Claro, el usuario.", at=now
                )
                return ConversationReply(
                    session_id=session_id, text="Claro, el usuario.", provider="fake",
                    usage=UsageMetadata(), latency_ms=1, persisted=True,
                )

        facade = PresentationFacade(
            provider_name="fake",
            conversation=PersistingFakeConversation(),
            session=session,
            budget=BudgetService(
                UsageCostsRepo(db), BudgetSettings(), "America/Mexico_City",
                clock=lambda: now,
            ),
            timezone_name="America/Mexico_City",
            clock=lambda: now,
        )
        tracker = Tracker()
        view = FakeView()
        controller = ConversationController(facade, view, tracker.spawn)
        try:
            controller.start()
            await drain(tracker)
            assert controller.state is ConversationState.READY
            active = view.last.session_activa
            assert active is not None  # creó una sesión inicial
            controller.send("hola ASUNA")
            await drain(tracker)
            textos = [t.texto for t in view.last.turnos]
            assert textos == ["hola ASUNA", "Claro, el usuario."]
            assert all(t.guardado for t in view.last.turnos)
            await controller.aclose()
        finally:
            await db.close()
