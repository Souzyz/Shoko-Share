"""C11.5 — integración transaccional de presencia (Anexo E vinculante).

`texto explícito del usuario + evidencia tipada confirmada → señal → PresenceState
→ bloque system`. La presencia es ÚNICA por proceso, vive solo en memoria y
solo se confirma —un único intercambio de referencia frozen— cuando
`ConversationService.handle` devuelve realmente una respuesta al usuario.
"""

from __future__ import annotations

import asyncio
import enum
import json
import logging
import subprocess
import sys
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from asuna.config.settings import BudgetSettings, SessionSettings
from asuna.core import conversation as modulo
from asuna.core.context_assembler import (
    ContextAssemblyError,
    build_conversation_prompt,
)
from asuna.core.conversation import (
    ConversationError,
    ConversationService,
    PresenciaCompartida,
    TurnoDePresencia,
    _hay_accion_confirmada,
)
from asuna.core.memory.capability import CapabilityReply as MemReply
from asuna.core.memory.models import MemoryActionKind, MemoryEvidence
from asuna.core.presence import (
    ENCABEZADO_PRESENCIA,
    PresenceMode,
    PresenceOrigin,
    PresenceSignal,
    PresenceState,
    aplicar_senal,
    avance_presencia,
    bloque_de_presencia,
    estado_inicial,
    renderizar_presencia,
)
from asuna.core.reminders.capability import CapabilityReply as RemReply
from asuna.core.reminders.models import ReminderActionKind, ToolEvidence
from asuna.core.scope_guard import ScopeCategory
from asuna.core.scope_templates import TEMPLATES
from asuna.core.session import (
    InvalidTurnError,
    SessionError,
    SessionService,
    SessionSnapshot,
)
from asuna.llm.budget import BudgetExceededError, BudgetService
from asuna.llm.gateway import LLMGateway
from asuna.llm.models import LLMResponse, UsageMetadata
from asuna.llm.providers.base import LLMConnectionError, LLMProviderError
from asuna.llm.providers.fake import DEFAULT_TEXT, FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.session_state import SessionStateRepo
from asuna.storage.repos.usage_costs import UsageCostsRepo

REPO = Path(__file__).resolve().parent.parent
T_INICIO = datetime(2026, 8, 1, 11, 0, 0, tzinfo=timezone.utc)
NOW = T_INICIO + timedelta(hours=1)  # permanencia cumplida, sin inactividad

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy Shoko. MARCA-PERSONA.",
    "comunicacion.md": "# Comunicación\nClara y cercana.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento hechos.",
}

# Textos del usuario con señal CERRADA del léxico (C11.2) y textos sin señal.
CANSANCIO = "estoy agotado"  # → TERNURA
LOGRO = "lo logré"  # → ENTUSIASMO
JUEGO = "juguemos"  # → JUEGO
FRUSTRACION = "estoy harto de esto"  # → PREOCUPACION_SERENA
REINICIO = "reinicia tu presencia"
NEUTRO = "hola"
CONFIRMACION = "sí"
ENSAYO = "haz mi ensayo"  # interceptado por el ScopeGuard (WORK_DELIVERABLE)
TEXTO_RECHAZADO = "Te necesito."  # PERSONHOOD_CLAIM en la salida del modelo


def estado(
    modo: PresenceMode,
    intensidad: int,
    *,
    desde: datetime = T_INICIO,
    impulso: datetime | None = None,
    actividad: datetime | None = None,
    origen: PresenceOrigin = PresenceOrigin.SENAL_DE_MAX,
) -> PresenceState:
    return PresenceState(
        modo=modo,
        intensidad=intensidad,
        desde=desde,
        ultimo_impulso=impulso if impulso is not None else desde,
        ultima_actividad=actividad if actividad is not None else desde,
        origen=origen,
    )


def calma_vieja() -> PresenceState:
    """calma/0 con permanencia cumplida: un primer turno ya puede cambiar de
    modo (desde = T_INICIO, una hora antes de NOW)."""
    return estado_inicial(T_INICIO)


def ev_memoria(status: str = "ok") -> MemoryEvidence:
    return MemoryEvidence(
        action_kind=MemoryActionKind.MEMORY_SAVED,
        action_id="m1",
        status=status,  # type: ignore[arg-type]
        occurred_at=NOW,
    )


def ev_recordatorio(
    kind: ReminderActionKind = ReminderActionKind.REMINDER_CREATED,
    status: str = "ok",
) -> ToolEvidence:
    return ToolEvidence(
        action_kind=kind, action_id="r1", status=status, occurred_at=NOW  # type: ignore[arg-type]
    )


# --- Arnés -------------------------------------------------------------------


class Compuerta:
    """Punto de bloqueo observable: quien lo cruza marca `alcanzada` y espera
    a `abrir`. Permite cancelar un turno EXACTAMENTE en ese punto."""

    def __init__(self) -> None:
        self.alcanzada = asyncio.Event()
        self.abrir = asyncio.Event()

    async def cruzar(self) -> None:
        self.alcanzada.set()
        await self.abrir.wait()


class Proveedor(FakeProvider):
    """Proveedor falso con compuertas por llamada, sonda durante la I/O y
    captura del system block (solo en memoria)."""

    def __init__(self, script=None, *, sonda=None) -> None:  # noqa: ANN001
        super().__init__(script=script)
        self.compuertas: dict[int, Compuerta] = {}
        self.systems: list[str] = []
        self.sonda = sonda
        self.observado: list[bool] = []

    async def complete(self, request):  # noqa: ANN001
        self.systems.append(request.system)
        if self.sonda is not None:
            self.observado.append(self.sonda())
        compuerta = self.compuertas.get(len(self.systems))
        if compuerta is not None:
            await compuerta.cruzar()
        return await super().complete(request)


class Sesion(SessionService):
    """SessionService real con puntos de fallo/bloqueo inyectables."""

    def __init__(self, db: Database) -> None:
        super().__init__(SessionStateRepo(db), session=SessionSettings())
        self.fallo_append = False
        self.fallo_load = False
        self.compuerta_append: Compuerta | None = None
        self.compuerta_load: Compuerta | None = None
        self.sonda = None
        self.observado: list[bool] = []

    async def load(self, session_id: str) -> SessionSnapshot:
        if self.compuerta_load is not None:
            await self.compuerta_load.cruzar()
        if self.fallo_load:
            raise SessionError("fallo simulado de carga")
        return await super().load(session_id)

    async def append_exchange(self, session_id, user_text, assistant_text, *, at):  # noqa: ANN001
        if self.sonda is not None:
            self.observado.append(self.sonda())
        if self.compuerta_append is not None:
            await self.compuerta_append.cruzar()
        if self.fallo_append:
            raise SessionError("fallo simulado de persistencia")
        return await super().append_exchange(
            session_id, user_text, assistant_text, at=at
        )


class MemoriaFalsa:
    """Capacidad de memoria por tipo (duck typing): devuelve la respuesta y la
    evidencia TIPADA que se le configure. `pendiente=False` la deja fuera."""

    def __init__(self, respuesta: MemReply, *, pendiente: bool = True, sonda=None) -> None:  # noqa: ANN001
        self.respuesta = respuesta
        self.pendiente = pendiente
        self.sonda = sonda
        self.observado: list[bool] = []
        self.compuertas: dict[int, Compuerta] = {}
        self.llamadas = 0

    async def has_pending(self, session_id: str) -> bool:
        return self.pendiente

    async def handle_followup(self, session_id: str, texto: str) -> MemReply:
        if self.sonda is not None:
            self.observado.append(self.sonda())
        self.llamadas += 1
        compuerta = self.compuertas.get(self.llamadas)
        if compuerta is not None:
            await compuerta.cruzar()
        await asyncio.sleep(0)  # I/O simulada
        return self.respuesta

    def is_confirmation(self, texto: str) -> bool:
        return False

    async def has_replay(self, session_id: str) -> bool:
        return False

    async def handle_confirmation_replay(self, session_id: str) -> MemReply:
        return self.respuesta

    async def handle_intent(self, session_id: str, intent) -> MemReply:  # noqa: ANN001
        return self.respuesta

    async def handle_suggestion(self, session_id, content, clase):  # noqa: ANN001
        return None


class RecordatoriosFalsos:
    def __init__(self, respuesta: RemReply, *, pendiente: bool = True) -> None:
        self.respuesta = respuesta
        self.pendiente = pendiente

    async def has_pending(self, session_id: str) -> bool:
        return self.pendiente

    async def handle_followup(self, session_id: str, texto: str) -> RemReply:
        await asyncio.sleep(0)
        return self.respuesta

    async def handle_intent(self, session_id: str, subject: str) -> RemReply:
        return self.respuesta


@pytest.fixture
def persona_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "persona"
    directory.mkdir()
    for name, content in PERSONA_FILES.items():
        (directory / name).write_text(content, encoding="utf-8")
    return directory


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    await apply_migrations(database)
    yield database
    await database.close()


def build(
    db: Database,
    persona_dir: Path,
    provider: FakeProvider,
    *,
    session: SessionService | None = None,
    memories=None,  # noqa: ANN001
    reminders=None,  # noqa: ANN001
    enabled: bool = True,
    inicial: PresenceState | None = "calma_vieja",  # type: ignore[assignment]
    budget: BudgetService | None = None,
) -> ConversationService:
    if inicial == "calma_vieja":
        inicial = calma_vieja()
    return ConversationService(
        persona_loader=PersonaLoader(persona_dir),
        session=session or SessionService(SessionStateRepo(db), session=SessionSettings()),
        working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
        gateway=LLMGateway(provider, budget=budget),
        memories=memories,
        reminders=reminders,
        presence_enabled=enabled,
        presence_initial=inicial,
    )


def modo_int(estado_: PresenceState) -> tuple[PresenceMode, int]:
    return (estado_.modo, estado_.intensidad)


async def esperar(condicion, timeout: float = 5.0) -> None:  # noqa: ANN001
    limite = asyncio.get_running_loop().time() + timeout
    while not condicion():
        assert asyncio.get_running_loop().time() < limite, "condición no alcanzada"
        await asyncio.sleep(0.005)


# --- 1-2, 5: commit único, swap frozen, respuesta normal ---------------------


class TestCommitUnico:
    async def test_01_maximo_un_commit_por_turno_aceptado(
        self, db: Database, persona_dir: Path
    ) -> None:
        memoria = MemoriaFalsa(MemReply(text="Guardado.", evidence=(ev_memoria(),)), pendiente=False)
        provider = Proveedor(script=[DEFAULT_TEXT, TEXTO_RECHAZADO])
        service = build(db, persona_dir, provider, memories=memoria)
        pres = service.presencia
        assert pres.generacion == 0
        await service.handle("s1", NEUTRO, now=NOW)  # normal
        assert pres.generacion == 1
        r = await service.handle("s1", ENSAYO, now=NOW + timedelta(seconds=1))  # guard local
        assert r.llm_called is False and pres.generacion == 2
        memoria.pendiente = True
        r = await service.handle("s1", CONFIRMACION, now=NOW + timedelta(seconds=2))
        assert r.memory_evidence and pres.generacion == 3
        memoria.pendiente = False
        r = await service.handle("s1", NEUTRO, now=NOW + timedelta(seconds=3))  # post-guard
        assert r.post_guard_applied is True and pres.generacion == 4

    async def test_02_el_commit_es_un_solo_swap_de_referencia_frozen(
        self, db: Database, persona_dir: Path
    ) -> None:
        service = build(db, persona_dir, Proveedor())
        pres = service.presencia
        previa = pres.referencia
        copia = previa.model_copy()
        await service.handle("s1", CANSANCIO, now=NOW)
        nueva = pres.referencia
        assert nueva is not previa
        assert previa == copia  # la anterior no se mutó
        assert modo_int(nueva) == (PresenceMode.TERNURA, 1)
        with pytest.raises(ValidationError):
            nueva.intensidad = 3  # type: ignore[misc]
        assert pres.generacion == 1

    async def test_05_respuesta_normal_commit_una_vez(
        self, db: Database, persona_dir: Path
    ) -> None:
        service = build(db, persona_dir, Proveedor())
        reply = await service.handle("s1", LOGRO, now=NOW)
        assert reply.llm_called is True and reply.text == DEFAULT_TEXT
        pres = service.presencia
        assert modo_int(pres.referencia) == (PresenceMode.ENTUSIASMO, 1)
        assert pres.referencia.origen is PresenceOrigin.SENAL_DE_MAX
        assert pres.generacion == 1


# --- 3-4: cancelación, excepciones, presupuesto, validación -----------------


class TestSinRespuestaSinCommit:
    async def _cancelar_en(self, service, compuerta: Compuerta, texto: str = CANSANCIO):  # noqa: ANN001
        pres = service.presencia
        previa, gen = pres.referencia, pres.generacion
        tarea = asyncio.create_task(service.handle("s1", texto, now=NOW))
        await asyncio.wait_for(compuerta.alcanzada.wait(), timeout=5)
        tarea.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tarea
        assert pres.referencia is previa  # identidad EXACTA
        assert pres.generacion == gen

    async def test_03a_cancelacion_durante_el_proveedor(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor()
        provider.compuertas[1] = Compuerta()
        service = build(db, persona_dir, provider)
        await self._cancelar_en(service, provider.compuertas[1])

    async def test_03b_cancelacion_durante_la_persistencia(
        self, db: Database, persona_dir: Path
    ) -> None:
        sesion = Sesion(db)
        sesion.compuerta_append = Compuerta()
        service = build(db, persona_dir, Proveedor(), session=sesion)
        await self._cancelar_en(service, sesion.compuerta_append)

    async def test_03c_cancelacion_antes_del_proveedor(
        self, db: Database, persona_dir: Path
    ) -> None:
        sesion = Sesion(db)
        sesion.compuerta_load = Compuerta()
        provider = Proveedor()
        service = build(db, persona_dir, provider, session=sesion)
        await self._cancelar_en(service, sesion.compuerta_load)
        assert provider.call_count == 0

    async def test_03d_cancelacion_esperando_el_lock_de_presencia(
        self, db: Database, persona_dir: Path
    ) -> None:
        service = build(db, persona_dir, Proveedor())
        pres = service.presencia
        previa, gen = pres.referencia, pres.generacion
        await pres._lock.acquire()  # otro commit «en curso»
        try:
            tarea = asyncio.create_task(service.handle("s1", CANSANCIO, now=NOW))
            await esperar(lambda: len(pres._lock._waiters or ()) > 0)
            tarea.cancel()
            with pytest.raises(asyncio.CancelledError):
                await tarea
        finally:
            pres._lock.release()
        assert pres.referencia is previa and pres.generacion == gen

    async def test_04_proveedor_presupuesto_y_validacion_cero_cambio(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor(script=[LLMProviderError("caído")])
        service = build(db, persona_dir, provider, inicial=None)  # perezosa
        pres = service.presencia
        # Validación fallida: ni siquiera se inicializa la presencia.
        for texto in ("", "   "):
            with pytest.raises((ConversationError, InvalidTurnError)):
                await service.handle("s1", texto, now=NOW)
        with pytest.raises(ConversationError):
            await service.handle("s1", NEUTRO, now=NOW.replace(tzinfo=None))
        with pytest.raises(ConversationError):
            await service.handle("", NEUTRO, now=NOW)
        assert pres.referencia is None and pres.generacion == 0
        # Excepción del proveedor.
        with pytest.raises(LLMProviderError):
            await service.handle("s1", CANSANCIO, now=NOW)
        assert pres.referencia is None and pres.generacion == 0
        # Presupuesto agotado REAL: el gateway rechaza ANTES del proveedor.
        budget = BudgetService(
            UsageCostsRepo(db),
            BudgetSettings(daily_limit_mxn=1.0, monthly_limit_mxn=100.0),
            "America/Mexico_City",
            clock=lambda: NOW,
        )
        await budget.record_usage(UsageMetadata(estimated_cost_mxn=1.0), "fake")
        agotado = Proveedor()
        service_b = build(db, persona_dir, agotado, inicial=None, budget=budget)
        with pytest.raises(BudgetExceededError):
            await service_b.handle("s1", CANSANCIO, now=NOW)
        assert agotado.call_count == 0
        assert service_b.presencia.referencia is None
        assert service_b.presencia.generacion == 0
        # La primera señal del siguiente turno válido ya puede expresar su
        # tono (ajuste de uso real); los fallos anteriores no dejaron estado.
        await service.handle("s1", CANSANCIO, now=NOW)
        assert modo_int(pres.referencia) == (PresenceMode.TERNURA, 1)
        assert pres.referencia.desde == NOW and pres.generacion == 1


# --- 6-9: caminos aceptados ---------------------------------------------------


class TestCaminosAceptados:
    async def test_06_scopeguard_local_commit_una_vez_cero_proveedor(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor()
        service = build(db, persona_dir, provider)
        reply = await service.handle("s1", f"{ENSAYO}, {CANSANCIO}", now=NOW)
        assert reply.llm_called is False
        assert reply.scope_category is ScopeCategory.WORK_DELIVERABLE
        assert provider.call_count == 0
        pres = service.presencia
        assert pres.generacion == 1
        assert modo_int(pres.referencia) == (PresenceMode.TERNURA, 1)

    async def test_07_post_guard_confirma_la_senal_de_max_no_el_texto(
        self, db: Database, persona_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        service = build(db, persona_dir, Proveedor(script=[TEXTO_RECHAZADO]))
        with caplog.at_level(logging.DEBUG):
            reply = await service.handle("s1", CANSANCIO, now=NOW)
        assert reply.post_guard_applied is True
        assert reply.text == TEMPLATES["post_guard_personhood"]
        pres = service.presencia
        assert pres.generacion == 1
        assert modo_int(pres.referencia) == (PresenceMode.TERNURA, 1)
        registrado = "\n".join(r.getMessage() for r in caplog.records)
        for fragmento in ("necesito", "Te necesito", "agotado", "CANSANCIO"):
            assert fragmento not in registrado
            assert fragmento not in repr(pres.referencia)

    async def test_08_respuesta_incompleta_mostrada_commit(
        self, db: Database, persona_dir: Path
    ) -> None:
        cortada = LLMResponse(
            text="Respuesta parcial", provider="fake", complete=False,
            usage=UsageMetadata(input_tokens=1, output_tokens=1),
        )
        service = build(db, persona_dir, Proveedor(script=[cortada]))
        reply = await service.handle("s1", LOGRO, now=NOW)
        # Decisión contractual (§4): se MOSTRÓ ⇒ turno aceptado ⇒ commit.
        assert reply.complete is False and reply.persisted is False
        assert reply.text == "Respuesta parcial"
        pres = service.presencia
        assert pres.generacion == 1
        assert modo_int(pres.referencia) == (PresenceMode.ENTUSIASMO, 1)

    async def test_09_fallo_de_persistencia_con_respuesta_commit_una_vez(
        self, db: Database, persona_dir: Path
    ) -> None:
        sesion = Sesion(db)
        sesion.fallo_append = True
        service = build(db, persona_dir, Proveedor(), session=sesion)
        reply = await service.handle("s1", LOGRO, now=NOW)
        assert reply.persisted is False and reply.text == DEFAULT_TEXT
        pres = service.presencia
        assert pres.generacion == 1
        assert modo_int(pres.referencia) == (PresenceMode.ENTUSIASMO, 1)
        # También en una intercepción local no persistida.
        reply = await service.handle("s1", ENSAYO, now=NOW + timedelta(seconds=1))
        assert reply.persisted is False and reply.llm_called is False
        assert pres.generacion == 2


# --- 10-12: evidencia tipada --------------------------------------------------


class TestEvidencia:
    def test_politica_unitaria_solo_evidencia_tipada(self) -> None:
        assert _hay_accion_confirmada((ev_memoria(),), ()) is True
        for kind in (
            ReminderActionKind.REMINDER_CREATED, ReminderActionKind.REMINDER_EDITED,
            ReminderActionKind.REMINDER_CANCELLED, ReminderActionKind.REMINDER_COMPLETED,
            ReminderActionKind.REMINDER_SNOOZED,
        ):
            assert _hay_accion_confirmada((), (ev_recordatorio(kind),)) is True
        assert _hay_accion_confirmada((), (ev_recordatorio(status="failed"),)) is False
        assert _hay_accion_confirmada(
            (), (ev_recordatorio(ReminderActionKind.REMINDER_NOTIFICATION_SUBMITTED),)
        ) is False
        assert _hay_accion_confirmada((), ()) is False  # propuesta/vista previa
        imitaciones = (
            "MemoryEvidence(status='ok')",
            {"status": "ok", "action_kind": "memory_saved"},
            SimpleNamespace(status="ok", action_kind=ReminderActionKind.REMINDER_CREATED),
            ev_memoria().model_dump(),
        )
        for falsa in imitaciones:
            assert _hay_accion_confirmada((falsa,), (falsa,)) is False
        with pytest.raises(ValidationError):  # `failed` ni siquiera se tipa
            ev_memoria(status="failed")

    async def test_10_evidencia_ok_de_memoria_y_recordatorio(
        self, db: Database, persona_dir: Path
    ) -> None:
        memoria = MemoriaFalsa(MemReply(text="Guardado.", evidence=(ev_memoria(),)))
        service = build(db, persona_dir, Proveedor(), memories=memoria)
        reply = await service.handle("s1", CONFIRMACION, now=NOW)
        assert reply.llm_called is False and reply.memory_evidence
        ref = service.presencia.referencia
        assert modo_int(ref) == (PresenceMode.ALEGRIA_SUAVE, 1)
        assert ref.origen is PresenceOrigin.ACCION_CONFIRMADA

        recordatorios = RecordatoriosFalsos(
            RemReply(text="Listo.", evidence=(ev_recordatorio(),))
        )
        service2 = build(db, persona_dir, Proveedor(), reminders=recordatorios)
        reply = await service2.handle("s2", CONFIRMACION, now=NOW)
        assert reply.tool_evidence
        ref = service2.presencia.referencia
        assert modo_int(ref) == (PresenceMode.ALEGRIA_SUAVE, 1)
        assert ref.origen is PresenceOrigin.ACCION_CONFIRMADA

    async def test_11_failed_preview_propuesta_y_notificacion_no_senalan(
        self, db: Database, persona_dir: Path
    ) -> None:
        casos = (
            RemReply(text="Falló.", evidence=(ev_recordatorio(status="failed"),)),
            RemReply(text="¿Confirmas? (vista previa)", evidence=()),
            RemReply(
                text="Notificado.",
                evidence=(ev_recordatorio(ReminderActionKind.REMINDER_NOTIFICATION_SUBMITTED),),
            ),
        )
        for i, respuesta in enumerate(casos):
            service = build(
                db, persona_dir, Proveedor(), reminders=RecordatoriosFalsos(respuesta)
            )
            await service.handle(f"s{i}", CONFIRMACION, now=NOW)
            ref = service.presencia.referencia
            assert modo_int(ref) == (PresenceMode.CALMA, 0), respuesta.text
            assert ref.ultima_actividad == NOW  # turno aceptado: solo actividad
            assert service.presencia.generacion == 1
        # Propuesta de memoria (sin evidencia) tampoco.
        service = build(
            db, persona_dir, Proveedor(),
            memories=MemoriaFalsa(MemReply(text="¿Guardo esto?", evidence=())),
        )
        await service.handle("s9", CONFIRMACION, now=NOW)
        assert modo_int(service.presencia.referencia) == (PresenceMode.CALMA, 0)

    async def test_12_la_senal_textual_gana_sobre_la_evidencia(
        self, db: Database, persona_dir: Path
    ) -> None:
        memoria = MemoriaFalsa(MemReply(text="Guardado.", evidence=(ev_memoria(),)))
        service = build(db, persona_dir, Proveedor(), memories=memoria)
        reply = await service.handle("s1", CANSANCIO, now=NOW)
        assert reply.memory_evidence  # la acción SÍ se confirmó en el turno
        ref = service.presencia.referencia
        assert modo_int(ref) == (PresenceMode.TERNURA, 1)
        assert ref.origen is PresenceOrigin.SENAL_DE_MAX
        assert service.presencia.generacion == 1


# --- 13-16: concurrencia, CAS y locks ----------------------------------------


class TestConcurrencia:
    async def test_13_dos_sesiones_en_orden_inverso_sin_perder_actualizaciones(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor()
        provider.compuertas[1] = Compuerta()
        provider.compuertas[2] = Compuerta()
        service = build(db, persona_dir, provider)
        t1 = asyncio.create_task(service.handle("s1", LOGRO, now=NOW))
        await asyncio.wait_for(provider.compuertas[1].alcanzada.wait(), 5)
        t2 = asyncio.create_task(service.handle("s2", LOGRO, now=NOW))
        await asyncio.wait_for(provider.compuertas[2].alcanzada.wait(), 5)
        # Ambas leyeron la MISMA base (calma/0). Termina primero la segunda.
        provider.compuertas[2].abrir.set()
        await t2
        pres = service.presencia
        assert modo_int(pres.referencia) == (PresenceMode.ENTUSIASMO, 1)
        provider.compuertas[1].abrir.set()
        await t1
        # Sin CAS, s1 habría pisado con su candidata obsoleta (entusiasmo/1).
        assert modo_int(pres.referencia) == (PresenceMode.ENTUSIASMO, 2)
        assert pres.generacion == 2

    async def test_14_cas_perdido_un_unico_recalculo_sobre_el_estado_actual(
        self, db: Database, persona_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        llamadas: list[tuple[PresenceMode, int]] = []
        original = modulo.aplicar_senal

        def contado(estado_, senal, ahora, *, enabled=True):  # noqa: ANN001
            llamadas.append(modo_int(estado_))
            return original(estado_, senal, ahora, enabled=enabled)

        monkeypatch.setattr(modulo, "aplicar_senal", contado)
        provider = Proveedor()
        provider.compuertas[1] = Compuerta()
        service = build(db, persona_dir, provider)
        t1 = asyncio.create_task(service.handle("s1", CANSANCIO, now=NOW))
        await asyncio.wait_for(provider.compuertas[1].alcanzada.wait(), 5)
        assert len(llamadas) == 1  # preparación de s1
        await service.handle("s2", LOGRO, now=NOW)  # commit ajeno mientras tanto
        assert len(llamadas) == 2
        actual = service.presencia.referencia
        assert modo_int(actual) == (PresenceMode.ENTUSIASMO, 1)
        provider.compuertas[1].abrir.set()
        await t1
        # Exactamente UN recálculo más, sobre el estado actual (entusiasmo/1).
        assert len(llamadas) == 3
        assert llamadas[2] == (PresenceMode.ENTUSIASMO, 1)
        esperado = original(
            avance_presencia(actual, NOW), PresenceSignal.CANSANCIO, NOW
        )
        assert service.presencia.referencia == esperado
        # Permanencia (60 s) no cumplida en entusiasmo ⇒ la señal no cambia
        # de modo: máximo un paso por turno, ninguna actualización pisada.
        assert modo_int(service.presencia.referencia) == (PresenceMode.ENTUSIASMO, 1)
        assert service.presencia.generacion == 2

    async def test_15_el_lock_de_presencia_no_permanece_durante_io(
        self, db: Database, persona_dir: Path
    ) -> None:
        sesion = Sesion(db)
        provider = Proveedor()
        memoria = MemoriaFalsa(
            MemReply(text="Guardado.", evidence=(ev_memoria(),)), pendiente=False
        )
        service = build(db, persona_dir, provider, session=sesion, memories=memoria)
        sonda = lambda: service.presencia.lock_tomado  # noqa: E731
        provider.sonda = sesion.sonda = memoria.sonda = sonda
        await service.handle("s1", CANSANCIO, now=NOW)
        memoria.pendiente = True
        await service.handle("s1", CONFIRMACION, now=NOW + timedelta(seconds=1))
        assert provider.observado == [False]
        assert sesion.observado == [False, False]
        assert memoria.observado == [False]
        assert service.presencia.lock_tomado is False

    async def test_16_orden_de_locks_demostrado_y_cero_deadlock(
        self, db: Database, persona_dir: Path
    ) -> None:
        service = build(db, persona_dir, Proveedor())
        pres = service.presencia
        con_sesion: set[asyncio.Task] = set()
        con_presencia: set[asyncio.Task] = set()
        original = service._serialize_session

        @asynccontextmanager
        async def vigilada(session_id: str):
            tarea = asyncio.current_task()
            # Orden PROHIBIDO: presencia → sesión.
            assert tarea not in con_presencia, "sesión tomada bajo presencia"
            async with original(session_id):
                con_sesion.add(tarea)
                try:
                    yield
                finally:
                    con_sesion.discard(tarea)

        class LockVigilado(asyncio.Lock):
            async def acquire(self) -> bool:  # type: ignore[override]
                tarea = asyncio.current_task()
                # En este diseño la presencia se confirma tras liberar la
                # sesión: jamás se anida en ningún sentido.
                assert tarea not in con_sesion, "presencia tomada bajo sesión"
                ok = await super().acquire()
                con_presencia.add(tarea)
                return ok

            def release(self) -> None:
                con_presencia.discard(asyncio.current_task())
                super().release()

        service._serialize_session = vigilada  # type: ignore[method-assign]
        pres._lock = LockVigilado()
        await asyncio.wait_for(
            asyncio.gather(
                service.handle("s1", LOGRO, now=NOW),
                service.handle("s2", CANSANCIO, now=NOW),
                service.handle("s1", NEUTRO, now=NOW + timedelta(seconds=1)),
                service.handle("s3", JUEGO, now=NOW),
            ),
            timeout=10,
        )
        assert pres.generacion == 4 and not con_sesion and not con_presencia


# --- 17-18: lectura perezosa y bordes ----------------------------------------


class TestLectura:
    async def test_17_lecturas_canonicas_con_avance_perezoso_sin_commit(
        self, db: Database, persona_dir: Path
    ) -> None:
        inicial = estado(PresenceMode.ENTUSIASMO, 3)
        service = build(db, persona_dir, Proveedor(), inicial=inicial)
        pres = service.presencia
        leido = service.leer_presencia(T_INICIO + timedelta(seconds=1200))
        assert modo_int(leido) == (PresenceMode.ENTUSIASMO, 1)
        assert pres.referencia is inicial  # proyección: no intercambia
        assert pres.generacion == 0
        assert modo_int(pres.leer(T_INICIO + timedelta(hours=3))) == (PresenceMode.CALMA, 0)
        assert pres.referencia is inicial
        # Antes del primer turno válido: canónica y sin inicializar.
        vacio = build(db, persona_dir, Proveedor(), inicial=None)
        assert modo_int(vacio.leer_presencia(NOW)) == (PresenceMode.CALMA, 0)
        assert vacio.presencia.referencia is None
        with pytest.raises(ConversationError):
            vacio.leer_presencia(NOW.replace(tzinfo=None))

    async def test_18_bordes_599_600_1799_1800_7199_7200(
        self, db: Database, persona_dir: Path
    ) -> None:
        s = timedelta(seconds=1)
        # Decaimiento: 1 escalón por 600 s completos desde ultimo_impulso.
        service = build(db, persona_dir, Proveedor(), inicial=estado(PresenceMode.ENTUSIASMO, 2))
        assert modo_int(service.leer_presencia(T_INICIO + 599 * s)) == (PresenceMode.ENTUSIASMO, 2)
        assert modo_int(service.leer_presencia(T_INICIO + 600 * s)) == (PresenceMode.ENTUSIASMO, 1)
        await service.handle("s1", NEUTRO, now=T_INICIO + 599 * s)
        assert modo_int(service.presencia.referencia) == (PresenceMode.ENTUSIASMO, 2)
        service = build(db, persona_dir, Proveedor(), inicial=estado(PresenceMode.ENTUSIASMO, 2))
        await service.handle("s1", NEUTRO, now=T_INICIO + 600 * s)
        assert modo_int(service.presencia.referencia) == (PresenceMode.ENTUSIASMO, 1)
        # Tope de preocupación: 1800 s desde la ENTRADA al modo.
        preocupada = estado(
            PresenceMode.PREOCUPACION_SERENA, 3,
            impulso=T_INICIO + 1500 * s, actividad=T_INICIO + 1500 * s,
        )
        service = build(db, persona_dir, Proveedor(), inicial=preocupada)
        assert modo_int(service.leer_presencia(T_INICIO + 1799 * s)) == (PresenceMode.PREOCUPACION_SERENA, 3)
        tope = service.leer_presencia(T_INICIO + 1800 * s)
        assert modo_int(tope) == (PresenceMode.CALMA, 0)
        assert tope.origen is PresenceOrigin.TOPE_DE_MODO
        await service.handle("s1", NEUTRO, now=T_INICIO + 1800 * s)
        assert modo_int(service.presencia.referencia) == (PresenceMode.CALMA, 0)
        # Inactividad: 7200 s desde la última actividad.
        inactiva = estado(
            PresenceMode.ALEGRIA_SUAVE, 3, impulso=T_INICIO + 7000 * s, actividad=T_INICIO
        )
        service = build(db, persona_dir, Proveedor(), inicial=inactiva)
        assert modo_int(service.leer_presencia(T_INICIO + 7199 * s)) == (PresenceMode.ALEGRIA_SUAVE, 3)
        expirada = service.leer_presencia(T_INICIO + 7200 * s)
        assert modo_int(expirada) == (PresenceMode.CALMA, 0)
        assert expirada.origen is PresenceOrigin.EXPIRACION
        await service.handle("s1", NEUTRO, now=T_INICIO + 7200 * s)
        assert modo_int(service.presencia.referencia) == (PresenceMode.CALMA, 0)


# --- 19-20: enabled=False y reinicio -----------------------------------------


class TestPipeline:
    async def test_19_enabled_false_recorre_las_mismas_funciones(
        self, db: Database, persona_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        trazas: list[tuple[str, bool | None]] = []
        o_av, o_ap, o_det = modulo.avance_presencia, modulo.aplicar_senal, modulo.detectar_senal

        def av(estado_, ahora, *, enabled=True):  # noqa: ANN001
            trazas.append(("avance", enabled))
            return o_av(estado_, ahora, enabled=enabled)

        def ap(estado_, senal, ahora, *, enabled=True):  # noqa: ANN001
            trazas.append(("aplicar", enabled))
            return o_ap(estado_, senal, ahora, enabled=enabled)

        def det(texto):  # noqa: ANN001
            trazas.append(("detectar", None))  # jamás el texto
            return o_det(texto)

        monkeypatch.setattr(modulo, "avance_presencia", av)
        monkeypatch.setattr(modulo, "aplicar_senal", ap)
        monkeypatch.setattr(modulo, "detectar_senal", det)
        provider = Proveedor(script=[DEFAULT_TEXT, LLMProviderError("caído")])
        service = build(
            db, persona_dir, provider, enabled=False,
            inicial=estado(PresenceMode.JUEGO, 3),
        )
        pres = service.presencia
        await service.handle("s1", CANSANCIO, now=NOW)
        assert ("detectar", None) in trazas
        assert ("avance", False) in trazas and ("aplicar", False) in trazas
        assert all(e is not True for _n, e in trazas)  # nunca enabled=True
        assert modo_int(pres.referencia) == (PresenceMode.CALMA, 0)
        assert modo_int(service.leer_presencia(NOW)) == (PresenceMode.CALMA, 0)
        assert pres.generacion == 1
        # Turno abortado bajo modo desactivado: tampoco intercambia.
        previa = pres.referencia
        with pytest.raises(LLMProviderError):
            await service.handle("s1", LOGRO, now=NOW + timedelta(seconds=1))
        assert pres.referencia is previa and pres.generacion == 1
        # La lectura también recorre el motor con enabled=False.
        trazas.clear()
        service.leer_presencia(NOW)
        assert trazas == [("avance", False)]

    async def test_20_reinicio_es_intent_local_desde_c116(
        self, db: Database, persona_dir: Path
    ) -> None:
        # En C11.5 esta prueba documentaba que el reinicio aún iba al
        # proveedor; C11.6-B lo conecta como ruta local determinista con la
        # señal ya detectada (sin reclasificar). La señal sigue cerrando a
        # calma/0 por el mismo commit transaccional.
        provider = Proveedor()
        reciente = NOW - timedelta(seconds=30)
        service = build(
            db, persona_dir, provider,
            inicial=estado(PresenceMode.JUEGO, 2, impulso=reciente, actividad=reciente),
        )
        assert modo_int(service.leer_presencia(NOW)) == (PresenceMode.JUEGO, 2)
        reply = await service.handle("s1", REINICIO, now=NOW)
        assert reply.llm_called is False and provider.call_count == 0
        assert reply.text == "Listo. Seguimos con calma." and reply.provider == "core"
        ref = service.presencia.referencia
        assert modo_int(ref) == (PresenceMode.CALMA, 0)
        assert ref.origen is PresenceOrigin.REINICIO
        assert service.presencia.generacion == 1


# --- 21-23: cero timers/persistencia, cierre, privacidad ---------------------


class TestSinEfectosColaterales:
    async def test_21_cero_timers_tareas_persistencia_ni_migraciones(
        self, db: Database, persona_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = build(db, persona_dir, Proveedor())
        loop = asyncio.get_running_loop()

        atribuidos: list[str] = []
        o_later, o_at = loop.call_later, loop.call_at

        def atribuir() -> None:
            # Módulo asuna MÁS CERCANO al timer en la pila: el gateway programa
            # su timeout (legítimo); la presencia y el servicio, jamás.
            for marco in reversed(traceback.extract_stack()):
                ruta = marco.filename.replace("\\", "/")
                if "/src/asuna/" in ruta:
                    atribuidos.append(ruta.split("/src/asuna/")[1])
                    return

        def later(*a, **k):  # noqa: ANN001, ANN002, ANN003
            atribuir()
            return o_later(*a, **k)

        def at(*a, **k):  # noqa: ANN001, ANN002, ANN003
            atribuir()
            return o_at(*a, **k)

        monkeypatch.setattr(loop, "call_later", later)
        monkeypatch.setattr(loop, "call_at", at)
        antes = set(asyncio.all_tasks())
        await service.handle("s1", CANSANCIO, now=NOW)
        await service.handle("s1", NEUTRO, now=NOW + timedelta(seconds=1))
        assert set(asyncio.all_tasks()) - antes == set()
        assert not [
            m for m in atribuidos if "core/conversation" in m or "core/presence" in m
        ], atribuidos
        filas = await db.fetch_all(
            "SELECT name FROM sqlite_master WHERE lower(name) LIKE '%presen%'"
        )
        assert filas == []
        fuente = (REPO / "src/asuna/core/conversation.py").read_text("utf-8")
        for prohibido_ in ("create_task", "call_later", "call_at", "ensure_future", "threading", "Timer("):
            assert prohibido_ not in fuente, prohibido_
        assert "presen" not in " ".join(
            p.name for p in (REPO / "src/asuna/storage").rglob("*.sql")
        ).lower()

    def test_22_el_cierre_no_cambia_ni_participa_la_presencia(self) -> None:
        fuente = (REPO / "src/asuna/core/conversation.py").read_text("utf-8")
        assert "shutdown" not in fuente and "hito(" not in fuente
        for nombre in ("close", "aclose", "shutdown", "flush", "stop", "guardar"):
            assert not hasattr(ConversationService, nombre), nombre
            assert not hasattr(PresenciaCompartida, nombre), nombre
        # `asuna.shutdown_trace` lo carga `storage.db` vía la sesión (hitos del
        # cierre, preexistente). La presencia SOLA no lo carga, y el servicio
        # no carga interfaces ni Qt: no hay participación en el cierre.
        codigo = (
            "import sys, json\n"
            "import asuna.core.presence\n"
            "presencia = sorted(m for m in sys.modules if 'shutdown' in m or "
            "'asuna.interfaces' in m or 'PySide6' in m or 'asuna.storage' in m)\n"
            "import asuna.core.conversation\n"
            "servicio = sorted(m for m in sys.modules if "
            "'asuna.interfaces' in m or 'PySide6' in m)\n"
            "print(json.dumps([presencia, servicio]))\n"
        )
        proceso = subprocess.run(
            [sys.executable, "-c", codigo], capture_output=True, text=True,
            cwd=REPO, timeout=90,
        )
        assert proceso.returncode == 0, proceso.stderr
        assert json.loads(proceso.stdout.strip()) == [[], []]

    async def test_23_cero_texto_privado_en_estado_logs_repr_y_errores(
        self, db: Database, persona_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        privado = f"{CANSANCIO}, TEXTO-PRIVADO-DE-MAX"
        service = build(db, persona_dir, Proveedor())
        with caplog.at_level(logging.DEBUG):
            await service.handle("s1", privado, now=NOW)
        registrado = "\n".join(r.getMessage() for r in caplog.records)
        assert "presence.transition modo=calma→ternura int=1" in registrado
        for fragmento in ("TEXTO-PRIVADO", "agotado", "CANSANCIO", "cansancio", "señal", "Presencia actual"):
            assert fragmento not in registrado, fragmento
        pres = service.presencia
        assert repr(pres.referencia) == "PresenceState(modo='ternura', intensidad=1)"
        turno = pres.preparar(privado, NOW + timedelta(seconds=1))
        assert repr(turno) == "TurnoDePresencia(modo='ternura', intensidad=2, confirmado=False)"
        assert "TEXTO-PRIVADO" not in repr(turno) and "agotado" not in repr(turno)
        with pytest.raises(ConversationError) as info:
            pres.leer(NOW.replace(tzinfo=None))
        assert "ternura" not in str(info.value) and "agotado" not in str(info.value)
        # Ningún campo del estado ni del turno guarda texto.
        assert not any(
            isinstance(v, str) and not isinstance(v, enum.Enum)
            for v in pres.referencia.model_dump().values()
        )


# --- 24-27: system block y fuentes que no son señal --------------------------


class TestSystemBlockYFuentes:
    async def test_24_el_system_block_lleva_la_candidata_del_turno(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor()
        service = build(db, persona_dir, provider)
        await service.handle("s1", CANSANCIO, now=NOW)
        system = provider.systems[0]
        assert renderizar_presencia(PresenceMode.TERNURA, 1) in system
        assert system.count(ENCABEZADO_PRESENCIA) == 1
        assert system.index("MARCA-PERSONA") < system.index(ENCABEZADO_PRESENCIA)
        # Construido desde la PROYECCIÓN avanzada: entusiasmo/3 impulsado
        # hace 1200 s llega al proveedor como entusiasmo/1.
        provider2 = Proveedor()
        avanzada = estado(PresenceMode.ENTUSIASMO, 3, impulso=NOW - timedelta(seconds=1200))
        service2 = build(db, persona_dir, provider2, inicial=avanzada)
        await service2.handle("s2", NEUTRO, now=NOW)
        assert renderizar_presencia(PresenceMode.ENTUSIASMO, 1) in provider2.systems[0]
        assert modo_int(service2.presencia.referencia) == (PresenceMode.ENTUSIASMO, 1)

    async def test_25_fallo_antes_del_proveedor_no_ensambla_ni_compromete(
        self, db: Database, persona_dir: Path
    ) -> None:
        sesion = Sesion(db)
        sesion.fallo_load = True
        provider = Proveedor()
        service = build(db, persona_dir, provider, session=sesion)
        pres = service.presencia
        previa = pres.referencia
        with pytest.raises(SessionError):
            await service.handle("s1", CANSANCIO, now=NOW)
        assert provider.call_count == 0 and provider.systems == []
        assert pres.referencia is previa and pres.generacion == 0

    async def test_26_estado_tecnico_u_offline_no_mueve_presencia(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor(script=[LLMConnectionError("offline controlado")])
        service = build(db, persona_dir, provider, inicial=estado(PresenceMode.JUEGO, 2))
        pres = service.presencia
        previa = pres.referencia
        with pytest.raises(LLMConnectionError):
            await service.handle("s1", CANSANCIO, now=NOW)
        assert pres.referencia is previa and pres.generacion == 0
        # Acceso no disponible (plantilla técnica local) y marcadores
        # técnicos de estado: turno aceptado, cero señal, solo actividad.
        for texto in ("¿Qué tengo mañana?", "[operación de memoria: recuerdo guardado]", "offline"):
            antes = modo_int(pres.leer(NOW))
            await service.handle("s1", texto, now=NOW)
            assert modo_int(pres.referencia) == antes
            assert pres.referencia.ultima_actividad == NOW

    async def test_27_recuerdos_y_datos_de_referencia_no_son_senal(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor()
        working = WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36)
        await working.remember(f"{CANSANCIO} y {LOGRO}", now=NOW - timedelta(minutes=5))
        sesion = SessionService(SessionStateRepo(db), session=SessionSettings())
        await sesion.append_exchange("s1", CANSANCIO, "Descansa.", at=NOW - timedelta(minutes=10))
        await sesion.update_summary("s1", f"{JUEGO}. {FRUSTRACION}.", at=NOW - timedelta(minutes=9))
        service = build(db, persona_dir, provider, session=sesion)
        await service.handle("s1", NEUTRO, now=NOW)
        ref = service.presencia.referencia
        assert modo_int(ref) == (PresenceMode.CALMA, 0)
        assert ref.ultima_actividad == NOW and service.presencia.generacion == 1
        # Los marcadores SÍ viajaron como datos (no como system ni señal).
        system = provider.systems[0]
        assert renderizar_presencia(PresenceMode.CALMA, 0) in system
        assert CANSANCIO not in system and JUEGO not in system


class TestRedaccionP2:
    def test_el_error_de_presupuesto_nombra_la_presencia_cuando_existe(self) -> None:
        persona = "# Persona\nSoy Shoko."
        snapshot = SessionSnapshot(session_id="s1", turns=(), summary="", updated_at=NOW)
        bloque = bloque_de_presencia(calma_vieja())
        sin = build_conversation_prompt(
            persona, snapshot, [], "hola", max_total_chars=5000,
            max_session_chars=100, max_working_chars=100, now=NOW,
        )[0]
        con = build_conversation_prompt(
            persona, snapshot, [], "hola", max_total_chars=5000,
            max_session_chars=100, max_working_chars=100, now=NOW, presencia=bloque,
        )[0]
        with pytest.raises(ContextAssemblyError, match="La Persona, la política fija y el mensaje actual no caben"):
            build_conversation_prompt(
                persona, snapshot, [], "hola", max_total_chars=len(sin) + 2,
                max_session_chars=100, max_working_chars=100, now=NOW,
            )
        with pytest.raises(ContextAssemblyError, match="La Persona, la presencia, la política fija y el mensaje actual no caben"):
            build_conversation_prompt(
                persona, snapshot, [], "hola", max_total_chars=len(con) + 2,
                max_session_chars=100, max_working_chars=100, now=NOW, presencia=bloque,
            )


# --- Auditoría de C11.5 (`c74bca5`): CAS perdido con instantes distintos ------


class TestAuditoriaCASConInstantesDistintos:
    """Sobre `c74bca5`, al perder el CAS el recálculo usaba la hora ANTIGUA
    del turno; el motor la trataba —correctamente— como reloj hacia atrás y
    devolvía identidad: el turno se contaba como confirmado (generación 2)
    pero su actualización aceptada se perdía. La prueba 13 no lo detectaba
    porque usaba el mismo `now` para ambas sesiones. Arreglo: recalcular
    UNA vez en el instante efectivo (nunca anterior al horizonte temporal
    de la referencia actual), sin tocar el motor."""

    T0 = NOW
    T1 = NOW + timedelta(seconds=1)

    def test_instante_efectivo_derivado_solo_del_turno_y_del_estado(self) -> None:
        efectivo = modulo._instante_efectivo
        ref = estado(PresenceMode.ENTUSIASMO, 1, desde=self.T1, impulso=self.T1, actividad=self.T1)
        assert efectivo(ref, self.T0) == self.T1  # anterior al horizonte ⇒ horizonte
        assert efectivo(ref, self.T1) == self.T1
        assert efectivo(ref, self.T1 + timedelta(seconds=5)) == self.T1 + timedelta(seconds=5)
        assert efectivo(None, self.T0) == self.T0
        # El horizonte es el MAYOR de los tres timestamps.
        mixto = estado(PresenceMode.ENTUSIASMO, 1, desde=self.T0, impulso=self.T1, actividad=self.T0)
        assert efectivo(mixto, self.T0) == self.T1
        mixto2 = estado(PresenceMode.ENTUSIASMO, 1, desde=self.T0, impulso=self.T0, actividad=self.T1)
        assert efectivo(mixto2, self.T0) == self.T1

    async def test_r1_dos_logro_con_instantes_distintos_y_final_inverso(self) -> None:
        pres = PresenciaCompartida(inicial=calma_vieja())
        a = pres.preparar(LOGRO, self.T0)
        b = pres.preparar(LOGRO, self.T1)
        assert a.base is b.base and a.senal is b.senal is PresenceSignal.LOGRO
        await pres.confirmar(b, accion_confirmada=False)
        ref_b = pres.referencia
        assert modo_int(ref_b) == (PresenceMode.ENTUSIASMO, 1)
        final = await pres.confirmar(a, accion_confirmada=False)
        assert final is pres.referencia and final is not ref_b
        assert modo_int(final) == (PresenceMode.ENTUSIASMO, 2)
        assert pres.generacion == 2
        # Aplicado en el horizonte actual (T1), no en su instante viejo (T0).
        assert final.ultimo_impulso == self.T1 and final.ultima_actividad == self.T1
        assert final.desde == self.T1

    async def test_r2_la_misma_carrera_por_handle_con_compuertas_reales(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor()
        provider.compuertas[1] = Compuerta()
        provider.compuertas[2] = Compuerta()
        service = build(db, persona_dir, provider)
        ta = asyncio.create_task(service.handle("s1", LOGRO, now=self.T0))
        await asyncio.wait_for(provider.compuertas[1].alcanzada.wait(), 5)
        tb = asyncio.create_task(service.handle("s2", LOGRO, now=self.T1))
        await asyncio.wait_for(provider.compuertas[2].alcanzada.wait(), 5)
        provider.compuertas[2].abrir.set()
        await tb
        pres = service.presencia
        assert modo_int(pres.referencia) == (PresenceMode.ENTUSIASMO, 1)
        provider.compuertas[1].abrir.set()
        await ta
        assert modo_int(pres.referencia) == (PresenceMode.ENTUSIASMO, 2)
        assert pres.generacion == 2

    async def test_r3_orden_normal_con_tiempos_distintos_mismo_resultado(
        self, db: Database, persona_dir: Path
    ) -> None:
        # (a) Nivel presencia: A(T0) confirma primero, B(T1) pierde el CAS.
        pres = PresenciaCompartida(inicial=calma_vieja())
        a = pres.preparar(LOGRO, self.T0)
        b = pres.preparar(LOGRO, self.T1)
        await pres.confirmar(a, accion_confirmada=False)
        await pres.confirmar(b, accion_confirmada=False)
        assert modo_int(pres.referencia) == (PresenceMode.ENTUSIASMO, 2)
        assert pres.referencia.ultimo_impulso == self.T1 and pres.generacion == 2
        # (b) Sin carrera, secuencial por `handle`.
        service = build(db, persona_dir, Proveedor())
        await service.handle("s1", LOGRO, now=self.T0)
        await service.handle("s2", LOGRO, now=self.T1)
        assert modo_int(service.presencia.referencia) == (PresenceMode.ENTUSIASMO, 2)
        # (c) Carrera real con final en orden normal.
        provider = Proveedor()
        provider.compuertas[1] = Compuerta()
        provider.compuertas[2] = Compuerta()
        service = build(db, persona_dir, provider)
        ta = asyncio.create_task(service.handle("s1", LOGRO, now=self.T0))
        await asyncio.wait_for(provider.compuertas[1].alcanzada.wait(), 5)
        tb = asyncio.create_task(service.handle("s2", LOGRO, now=self.T1))
        await asyncio.wait_for(provider.compuertas[2].alcanzada.wait(), 5)
        provider.compuertas[1].abrir.set()
        await ta
        provider.compuertas[2].abrir.set()
        await tb
        assert modo_int(service.presencia.referencia) == (PresenceMode.ENTUSIASMO, 2)
        assert service.presencia.generacion == 2

    async def test_r4_ningun_timestamp_retrocede_tras_el_cas_perdido(self) -> None:
        for senal_a in (LOGRO, CANSANCIO, NEUTRO):
            pres = PresenciaCompartida(inicial=calma_vieja())
            a = pres.preparar(senal_a, self.T0)
            b = pres.preparar(LOGRO, self.T1)
            await pres.confirmar(b, accion_confirmada=False)
            ref_b = pres.referencia
            final = await pres.confirmar(a, accion_confirmada=False)
            assert final.desde >= ref_b.desde, senal_a
            assert final.ultimo_impulso >= ref_b.ultimo_impulso, senal_a
            assert final.ultima_actividad >= ref_b.ultima_actividad, senal_a
            assert final.ultima_actividad == self.T1, senal_a
            assert pres.generacion == 2
        # Señal de OTRO modo confirmada tarde: permanencia (60 s) no cumplida
        # en el modo actual ⇒ no cambia de modo (semántica del motor).
        assert modo_int(final) == (PresenceMode.ENTUSIASMO, 1)

    async def test_r5_la_actualizacion_por_accion_confirmada_tampoco_se_pierde(
        self, db: Database, persona_dir: Path
    ) -> None:
        # Nivel presencia.
        pres = PresenciaCompartida(inicial=calma_vieja())
        a = pres.preparar(CONFIRMACION, self.T0)
        b = pres.preparar(CONFIRMACION, self.T1)
        assert a.senal is None and b.senal is None
        await pres.confirmar(b, accion_confirmada=True)
        assert modo_int(pres.referencia) == (PresenceMode.ALEGRIA_SUAVE, 1)
        final = await pres.confirmar(a, accion_confirmada=True)
        assert modo_int(final) == (PresenceMode.ALEGRIA_SUAVE, 2)
        assert final.origen is PresenceOrigin.ACCION_CONFIRMADA
        assert pres.generacion == 2
        # Carrera equivalente por `handle`, con evidencia tipada real de
        # memoria en ambas sesiones y compuerta en la primera.
        memoria = MemoriaFalsa(MemReply(text="Guardado.", evidence=(ev_memoria(),)))
        memoria.compuertas[1] = Compuerta()
        service = build(db, persona_dir, Proveedor(), memories=memoria)
        ta = asyncio.create_task(service.handle("s1", CONFIRMACION, now=self.T0))
        await asyncio.wait_for(memoria.compuertas[1].alcanzada.wait(), 5)
        rb = await service.handle("s2", CONFIRMACION, now=self.T1)
        assert rb.memory_evidence
        assert modo_int(service.presencia.referencia) == (PresenceMode.ALEGRIA_SUAVE, 1)
        memoria.compuertas[1].abrir.set()
        ra = await ta
        assert ra.memory_evidence
        assert modo_int(service.presencia.referencia) == (PresenceMode.ALEGRIA_SUAVE, 2)
        assert service.presencia.generacion == 2

    async def test_r6_turno_sin_senal_confirmado_tarde_no_retrocede_ni_altera(self) -> None:
        pres = PresenciaCompartida(inicial=calma_vieja())
        a = pres.preparar(NEUTRO, self.T0)
        b = pres.preparar(LOGRO, self.T1)
        await pres.confirmar(b, accion_confirmada=False)
        ref_b = pres.referencia
        final = await pres.confirmar(a, accion_confirmada=False)
        assert modo_int(final) == (PresenceMode.ENTUSIASMO, 1)
        assert final.origen is PresenceOrigin.SENAL_DE_MAX
        assert (final.desde, final.ultimo_impulso, final.ultima_actividad) == (
            ref_b.desde, ref_b.ultimo_impulso, ref_b.ultima_actividad
        )
        assert final.ultima_actividad == self.T1 and pres.generacion == 2

    async def test_r7_cancelacion_esperando_el_lock_con_instantes_distintos(
        self, db: Database, persona_dir: Path
    ) -> None:
        service = build(db, persona_dir, Proveedor())
        pres = service.presencia
        await service.handle("s2", LOGRO, now=self.T1)
        previa, gen = pres.referencia, pres.generacion
        await pres._lock.acquire()
        try:
            tarea = asyncio.create_task(service.handle("s1", LOGRO, now=self.T0))
            await esperar(lambda: len(pres._lock._waiters or ()) > 0)
            tarea.cancel()
            with pytest.raises(asyncio.CancelledError):
                await tarea
        finally:
            pres._lock.release()
        assert pres.referencia is previa and pres.generacion == gen == 1

    async def test_r8_exactamente_un_recalculo_en_el_instante_efectivo(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        llamadas: list[tuple[tuple[PresenceMode, int], datetime]] = []
        original = modulo.aplicar_senal

        def contado(estado_, senal, ahora, *, enabled=True):  # noqa: ANN001
            llamadas.append((modo_int(estado_), ahora))
            return original(estado_, senal, ahora, enabled=enabled)

        monkeypatch.setattr(modulo, "aplicar_senal", contado)
        pres = PresenciaCompartida(inicial=calma_vieja())
        a = pres.preparar(LOGRO, self.T0)
        b = pres.preparar(LOGRO, self.T1)
        await pres.confirmar(b, accion_confirmada=False)
        assert len(llamadas) == 2  # solo las dos preparaciones
        await pres.confirmar(a, accion_confirmada=False)
        assert len(llamadas) == 3  # UN recálculo
        assert llamadas[2] == ((PresenceMode.ENTUSIASMO, 1), self.T1)
        assert modo_int(pres.referencia) == (PresenceMode.ENTUSIASMO, 2)

    def test_r9_el_motor_sigue_protegido_ante_reloj_hacia_atras(self) -> None:
        ref = estado(PresenceMode.ENTUSIASMO, 1, desde=self.T1, impulso=self.T1, actividad=self.T1)
        atras = self.T0
        assert avance_presencia(ref, atras) is ref
        assert aplicar_senal(ref, PresenceSignal.LOGRO, atras) is ref
        assert aplicar_senal(ref, None, atras) is ref
        # El arreglo vive en el servicio, no en el motor.
        motor = (REPO / "src/asuna/core/presence/engine.py").read_text("utf-8")
        assert "_instante_efectivo" not in motor and "horizonte" not in motor
