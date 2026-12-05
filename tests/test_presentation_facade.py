"""C3 — Capa tipada de presentación (PresentationFacade).

Privacidad (ningún DTO de lista lleva contenido sensible; repr redactado),
ABA/refs obsoletas (confirmar/rechazar/olvidar/revelar por versión),
idempotencia (doble confirmación), cancelación (cierre bloquea comandos) y las
queries/commands principales. Sin proveedor real ni red: la conversación es
falsa; los servicios de memoria/recordatorios/presupuesto son reales.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.config.settings import BudgetSettings
from asuna.core.conversation import ConversationReply
from asuna.core.memory.models import MemoryCandidate, MemoryClass, ProvenanceKind
from asuna.core.memory.service import MemoryService
from asuna.core.reminders.service import ReminderService
from asuna.core.scope_guard import ScopeCategory
from asuna.core.session import SessionService
from asuna.interfaces.presentation.dtos import MemoryDetailDTO
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.interfaces.presentation.refs import CandidateRef, ReminderRef
from asuna.interfaces.presentation.results import CommandStatus
from asuna.llm.budget import BudgetService
from asuna.llm.models import UsageMetadata
from asuna.llm.providers.base import LLMConnectionError
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.pending_actions import PendingActionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.reminders import RemindersRepo
from asuna.storage.repos.session_state import SessionStateRepo
from asuna.storage.repos.usage_costs import UsageCostsRepo

NOW = datetime(2026, 7, 21, 16, 30, 0, tzinfo=timezone.utc)  # 10:30 local
KEY = generate_master_key().encode("ascii")
SENSITIVE_TRAP = "REFORMA-SECRETO-100"
TZ = "America/Mexico_City"


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m

    def advance(self, **k: int) -> None:
        self.m = self.m + timedelta(**k)


class FakeConversation:
    def __init__(self, reply=None, exc: Exception | None = None) -> None:
        self.reply = reply
        self.exc = exc
        self.calls = 0

    async def handle(self, session_id, text, now=None):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.reply or ConversationReply(
            session_id=session_id, text="Aquí estoy.", provider="openai",
            usage=UsageMetadata(), latency_ms=1,
        )


async def make(tmp_path: Path, provider_name="fake", conversation=None):
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    clock = Clock(NOW)
    crypto, digest = FieldCrypto(KEY), KeyedDigest(KEY)
    mem = MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db), ProposalReservationsRepo(db),
        crypto, digest, owner_id="max", selections=MemorySelectionsRepo(db),
        max_proposals_per_hour=50, clock=clock,
    )
    rem = ReminderService(
        RemindersRepo(db), PendingActionsRepo(db), crypto,
        timezone_name=TZ, owner_id="max",
        reservations=ProposalReservationsRepo(db), clock=clock,
    )
    session = SessionService(SessionStateRepo(db))
    budget = BudgetService(UsageCostsRepo(db), BudgetSettings(), TZ, clock=clock)
    facade = PresentationFacade(
        provider_name=provider_name,
        conversation=conversation if conversation is not None else FakeConversation(),
        session=session, budget=budget, memory_service=mem, reminder_service=rem,
        timezone_name=TZ, clock=clock,
    )
    return db, facade, mem, rem, session, clock


async def save(mem: MemoryService, session: str, content: str, class_) -> str:
    await mem.propose(session, MemoryCandidate(
        content=content, memory_class=class_,
        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
    ))
    r = await mem.confirm(session)
    if r.kind == "reinforced_needed":
        r = await mem.confirm(session)
    return r.view.id


async def candidate_of(db: Database, mem_id: str) -> CandidateRef:
    row = await MemoriesRepo(db).get("max", mem_id)
    return CandidateRef(
        memory_id=row.id, row_version=row.row_version,
        sensitivity=row.sensitivity, category=row.category_general,
    )


# ---------------------------------------------------------------------------
# Queries básicas
# ---------------------------------------------------------------------------


class TestQueries:
    async def test_today_empty(self, tmp_path: Path) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            today = await facade.get_today()
            assert today.vacio is True
            # La línea de contexto no repite el mensaje del bloque vacío.
            assert today.linea_contexto == "La mañana está tranquila."
            assert "Buenos días" in today.saludo  # 10:30 local
        finally:
            await db.close()

    async def test_today_with_reminder(self, tmp_path: Path) -> None:
        db, facade, mem, rem, session, clock = await make(tmp_path)
        try:
            await rem.propose("s1", "recuérdame llamar a mamá hoy a las 8 pm")
            r = await rem.confirm("s1")
            assert r[1].status == "ok"
            today = await facade.get_today()
            assert today.vacio is False
            assert "1 recordatorio" in today.linea_contexto
            assert len(today.proximos) == 1
        finally:
            await db.close()

    async def test_status_and_budget(self, tmp_path: Path) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            status = await facade.get_status()
            assert status.proveedor.proveedor == "nube"
            assert status.proveedor.disponibilidad == "desconocida"
            assert status.cifrado_protegido is True
            assert status.presupuesto.estado == "permitido"
        finally:
            await db.close()

    async def test_sessions_list_and_create(self, tmp_path: Path) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            created = await facade.create_session()
            assert created.titulo.startswith("Conversación del 21 de julio")
            sessions = await facade.list_sessions(active_id=created.session_id)
            assert len(sessions) == 1
            assert sessions[0].activa is True
            assert sessions[0].turnos == 0
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Historial real (get_thread): ventana persistida, redactada y humanizada
# ---------------------------------------------------------------------------


class TestThread:
    """Historial real y su humanización EXACTA y cerrada de marcadores.

    Limitación documentada (contrato actual de `session_state`): cada turno se
    guarda como {role, content} SIN un campo de «tipo/redactado». Por eso:
    - La traducción exacta no puede distinguir un marcador interno real de un
      turno legítimo cuyo contenido sea byte a byte idéntico a ese marcador. Un
      usuario que escriba EXACTAMENTE una de las cadenas conocidas verá la frase
      serena; es inocuo (esas cadenas no llevan contenido privado) y es la
      consecuencia aceptada de un mapeo exacto.
    - Un marcador interno DESCONOCIDO (nuevo en el núcleo, sin actualizar la
      tabla) no puede detectarse en runtime sin una heurística de prefijo, que
      está prohibida porque también alteraría/ocultaría texto legítimo parecido.
      Por eso NO se usa heurística: los marcadores nuevos los detecta el test de
      deriva (`test_translation_table_covers_core_markers`) comparando con las
      constantes del núcleo; su falla obliga a traducir el marcador nuevo. Si se
      omitiera ese test, la cadena exacta se mostraría literal (exposición
      cosmética de sintaxis, nunca fuga de contenido privado).
    - Solución estructural futura (fuera de C6.1, requiere aprobación del usuario):
      un campo `kind` por turno en `session_state` volvería inequívocos los
      marcadores. No se hace aquí (tocaría el esquema de storage/núcleo).
    """

    async def test_unknown_session_is_empty_thread(self, tmp_path: Path) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            thread = await facade.get_thread("no-existe")
            # Resultado tipado y seguro: hilo vacío, sin inventar turnos.
            assert thread.session_id == "no-existe"
            assert thread.turnos == ()
        finally:
            await db.close()

    async def test_returns_turns_in_order(self, tmp_path: Path) -> None:
        db, facade, _mem, _rem, session, _clock = await make(tmp_path)
        try:
            await session.append_exchange("s1", "hola", "qué tal, el usuario", at=NOW)
            thread = await facade.get_thread("s1")
            assert [t.rol for t in thread.turnos] == ["user", "assistant"]
            assert thread.turnos[0].texto == "hola"
            assert thread.turnos[1].texto == "qué tal, el usuario"
            assert thread.turnos[0].hora_iso.startswith("2026-07-21")
        finally:
            await db.close()

    async def test_thread_repr_is_redacted(self, tmp_path: Path) -> None:
        db, facade, _mem, _rem, session, _clock = await make(tmp_path)
        try:
            secreto = "mi dentista es la Dra Ríos en Roma Norte"
            await session.append_exchange("s1", secreto, "entendido", at=NOW)
            thread = await facade.get_thread("s1")
            # Visible en el texto para mostrarlo...
            assert secreto in thread.turnos[0].texto
            # ...pero JAMÁS en repr/str (ni del hilo ni de sus turnos).
            blob = repr(thread) + str(thread) + repr(thread.turnos)
            assert "Ríos" not in blob
            assert "Roma Norte" not in blob
        finally:
            await db.close()

    async def test_memory_markers_humanized(self, tmp_path: Path) -> None:
        db, facade, _mem, _rem, session, _clock = await make(tmp_path)
        try:
            await session.append_exchange(
                "s1",
                "[operación de memoria: solicitud del usuario]",
                "[operación de memoria: recuerdo guardado]",
                at=NOW,
            )
            thread = await facade.get_thread("s1")
            assert thread.turnos[0].texto == "Te pedí que recordaras algo."
            assert (
                thread.turnos[1].texto
                == "Listo, guardaré eso para recordarlo después."
            )
            for t in thread.turnos:
                assert "[operación" not in t.texto  # nunca sintaxis interna
        finally:
            await db.close()

    async def test_suggestion_suffix_marker_humanized(
        self, tmp_path: Path
    ) -> None:
        db, facade, _mem, _rem, session, _clock = await make(tmp_path)
        try:
            persisted = (
                "Aquí tienes.\n\n"
                "[operación de memoria: propuesta sugerida mostrada]"
            )
            await session.append_exchange("s1", "hola", persisted, at=NOW)
            thread = await facade.get_thread("s1")
            texto = thread.turnos[1].texto
            assert texto.startswith("Aquí tienes.")  # el texto normal se conserva
            assert "Te propuse guardar algo." in texto
            assert "[operación" not in texto
        finally:
            await db.close()

    async def test_lookalike_text_is_not_altered(self, tmp_path: Path) -> None:
        # Texto legítimo que SOLO se parece a un marcador (mismo prefijo, cadena
        # distinta): se muestra TAL CUAL. No hay heurística de prefijo, así que
        # no se oculta ni se transforma contenido legítimo por accidente.
        db, facade, _mem, _rem, session, _clock = await make(tmp_path)
        try:
            user_lookalike = "[operación de memoria: recordar comprar pan]"
            asst_lookalike = "[operación de memoria: algo que dijo el modelo]"
            await session.append_exchange(
                "s1", user_lookalike, asst_lookalike, at=NOW,
            )
            thread = await facade.get_thread("s1")
            # Idénticos: NO se alteran (es contenido del turno, no un marcador
            # exacto conocido del núcleo).
            assert thread.turnos[0].texto == user_lookalike
            assert thread.turnos[1].texto == asst_lookalike
        finally:
            await db.close()

    async def test_suggestion_suffix_only_on_assistant(
        self, tmp_path: Path
    ) -> None:
        # El sufijo de propuesta solo lo anexa el núcleo en turnos assistant. Un
        # turno de usuario que TERMINE en esa cadena exacta NO se transforma
        # (evita alterar texto legítimo del usuario).
        db, facade, _mem, _rem, session, _clock = await make(tmp_path)
        try:
            user_text = (
                "mira esto:\n\n"
                "[operación de memoria: propuesta sugerida mostrada]"
            )
            await session.append_exchange("s1", user_text, "ya veo", at=NOW)
            thread = await facade.get_thread("s1")
            assert thread.turnos[0].texto == user_text  # intacto
        finally:
            await db.close()

    def test_translation_table_covers_core_markers(self) -> None:
        # Guardia de DERIVA: si el núcleo cambia o agrega un marcador, esta
        # prueba falla en vez de dejar escapar sintaxis interna a la interfaz.
        from asuna.core.conversation import (
            _MEMORY_ASSISTANT_DEFAULT,
            _MEMORY_ASSISTANT_MARKERS,
            _MEMORY_SUGGESTION_MARKER,
            _MEMORY_USER_MARKER,
        )
        from asuna.interfaces.presentation.facade import _MARKER_TEXTS

        known = {
            _MEMORY_USER_MARKER,
            _MEMORY_ASSISTANT_DEFAULT,
            _MEMORY_SUGGESTION_MARKER,
            *_MEMORY_ASSISTANT_MARKERS.values(),
        }
        for marker in known:
            assert marker in _MARKER_TEXTS, marker
            assert "[operación" not in _MARKER_TEXTS[marker]


# ---------------------------------------------------------------------------
# Privacidad
# ---------------------------------------------------------------------------


class TestPrivacy:
    async def test_inventory_hides_sensitive_content(self, tmp_path: Path) -> None:
        db, facade, mem, *_ = await make(tmp_path)
        try:
            await save(mem, "sx", "me gusta el jazz suave", MemoryClass.PREFERENCE)
            await save(
                mem, "sy", f"vivo en la calle {SENSITIVE_TRAP}",
                MemoryClass.PRACTICAL_FACT,  # private
            )
            groups = await facade.get_memory_inventory()
            # El contenido sensible jamás aparece en el inventario.
            blob = repr(groups) + str(groups)
            assert SENSITIVE_TRAP not in blob
            # La fila protegida está velada (sin etiqueta), la cotidiana no.
            filas = [f for g in groups for f in g.filas]
            protegidas = [f for f in filas if f.protegido]
            assert protegidas and all(f.etiqueta == "" for f in protegidas)
            assert any("jazz" in f.etiqueta for f in filas if not f.protegido)
        finally:
            await db.close()

    def test_detail_repr_is_redacted(self) -> None:
        d = MemoryDetailDTO(
            memory_id="m1", contenido=SENSITIVE_TRAP, sensibilidad="private",
            categoria="ubicacion", fecha_iso="2026-07-21",
        )
        assert SENSITIVE_TRAP not in repr(d) + str(d)


# ---------------------------------------------------------------------------
# Refs versionadas: confirmar/rechazar/olvidar/revelar
# ---------------------------------------------------------------------------


class TestPendingActionRefs:
    async def test_confirm_ok_then_idempotent(self, tmp_path: Path) -> None:
        db, facade, mem, *_ = await make(tmp_path)
        try:
            await mem.propose("s1", MemoryCandidate(
                content="me encanta el café sin azúcar",
                memory_class=MemoryClass.PREFERENCE,
                provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            ))
            card = await facade.get_pending_confirmation("s1")
            assert card is not None and card.ref.capability_kind == "memory"
            first = await facade.confirm_pending_action(card.ref)
            assert first.status is CommandStatus.OK
            # Doble clic: misma ref, idempotente (replay), sin duplicar.
            second = await facade.confirm_pending_action(card.ref)
            assert second.status is CommandStatus.OK
            assert len(await MemoriesRepo(db).list_active("max")) == 1
        finally:
            await db.close()

    async def test_stale_ref_after_session_reuse(self, tmp_path: Path) -> None:
        db, facade, mem, *_ = await make(tmp_path)
        try:
            await mem.propose("s1", MemoryCandidate(
                content="prefiero el té verde", memory_class=MemoryClass.PREFERENCE,
                provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            ))
            old = (await facade.get_pending_confirmation("s1")).ref
            await facade.confirm_pending_action(old)  # consume A
            # Nueva propuesta reusando la sesión.
            await mem.propose("s1", MemoryCandidate(
                content="prefiero el pan integral",
                memory_class=MemoryClass.PREFERENCE,
                provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            ))
            new_card = await facade.get_pending_confirmation("s1")
            # La tarjeta vieja NO confirma la propuesta nueva.
            stale = await facade.confirm_pending_action(old)
            assert stale.status is CommandStatus.STALE
            # La nueva sigue pendiente y su propia ref sí confirma.
            assert new_card.ref.action_id != old.action_id
            assert (
                await facade.confirm_pending_action(new_card.ref)
            ).status is CommandStatus.OK
        finally:
            await db.close()

    async def test_reject_leaves_exclusion(self, tmp_path: Path) -> None:
        db, facade, mem, *_ = await make(tmp_path)
        try:
            await mem.propose("s1", MemoryCandidate(
                content="me gusta correr", memory_class=MemoryClass.ROUTINE,
                provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            ))
            ref = (await facade.get_pending_confirmation("s1")).ref
            res = await facade.reject_pending_action(ref)
            assert res.status is CommandStatus.OK
            assert await facade.get_pending_confirmation("s1") is None
        finally:
            await db.close()

    async def test_reminder_confirm_ref(self, tmp_path: Path) -> None:
        db, facade, mem, rem, *_ = await make(tmp_path)
        try:
            await rem.propose("s1", "recuérdame pagar la luz mañana a las 9 am")
            card = await facade.get_pending_confirmation("s1")
            assert card is not None and card.ref.capability_kind == "reminder"
            res = await facade.confirm_pending_action(card.ref)
            assert res.status is CommandStatus.OK
            # Segunda vez con la ref vieja: ya consumida → stale.
            assert (
                await facade.confirm_pending_action(card.ref)
            ).status is CommandStatus.STALE
        finally:
            await db.close()


class TestRevealAndForget:
    async def test_reveal_versioned_and_stale(self, tmp_path: Path) -> None:
        db, facade, mem, *_ = await make(tmp_path)
        try:
            mid = await save(
                mem, "sx", f"vivo en la calle {SENSITIVE_TRAP}",
                MemoryClass.PRACTICAL_FACT,
            )
            ref = await candidate_of(db, mid)
            revealed = await facade.reveal_memory(ref)
            assert revealed.status is CommandStatus.OK
            assert SENSITIVE_TRAP in revealed.detalle.contenido
            # Cambia la versión (corrección sensible, reforzada) y revela con la
            # ref VIEJA → stale.
            await mem.propose_correction("so", mid, "vivo en otra parte")
            c = await mem.confirm("so")
            if c.kind == "reinforced_needed":
                await mem.confirm("so")
            stale = await facade.reveal_memory(ref)
            assert stale.status is CommandStatus.STALE
            assert stale.detalle is None
        finally:
            await db.close()

    async def test_reveal_highly_sensitive_needs_reinforce(
        self, tmp_path: Path
    ) -> None:
        db, facade, mem, *_ = await make(tmp_path)
        try:
            mid = await save(
                mem, "sx", "soy seropositivo", MemoryClass.LIFE_CONTEXT,
            )
            ref = await candidate_of(db, mid)
            assert ref.sensitivity == "highly_sensitive"
            first = await facade.reveal_memory(ref)
            assert first.status is CommandStatus.REINFORCE_NEEDED
            assert first.detalle is None
            second = await facade.reveal_memory(ref, reinforced_ok=True)
            assert second.status is CommandStatus.OK
        finally:
            await db.close()

    async def test_forget_stale_ref_keeps_memory(self, tmp_path: Path) -> None:
        db, facade, mem, *_ = await make(tmp_path)
        try:
            mid = await save(mem, "sx", "me gusta el ajedrez", MemoryClass.PREFERENCE)
            ref = await candidate_of(db, mid)
            # El recuerdo cambia; la ref de olvido queda obsoleta.
            await mem.propose_correction("so", mid, "me gusta el go")
            await mem.confirm("so")
            assert await facade.forget_memory(ref) is CommandStatus.STALE
            assert await MemoriesRepo(db).get("max", mid) is not None
            # Con una ref fresca, sí olvida.
            fresh = await candidate_of(db, mid)
            assert await facade.forget_memory(fresh) is CommandStatus.OK
            assert await MemoriesRepo(db).get("max", mid) is None
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Recordatorios: estado obsoleto
# ---------------------------------------------------------------------------


class TestReminderCommands:
    async def test_snooze_future_is_obsolete(self, tmp_path: Path) -> None:
        db, facade, mem, rem, *_ = await make(tmp_path)
        try:
            await rem.propose("s1", "recuérdame algo mañana a las 9 am")
            view, _ = await rem.confirm("s1")  # status 'scheduled' (futuro)
            ref = ReminderRef(
                reminder_id=view.id, row_version=view.row_version,
                expected_status="scheduled",
            )
            # Posponer solo aplica a entregados; misma versión pero estado
            # fuera del conjunto válido → obsoleto, sin mutar.
            assert await facade.snooze_reminder(ref, 10) is CommandStatus.OBSOLETE
        finally:
            await db.close()

    async def test_cancel_ok_then_stale(self, tmp_path: Path) -> None:
        db, facade, mem, rem, *_ = await make(tmp_path)
        try:
            await rem.propose("s1", "recuérdame algo mañana a las 9 am")
            view, _ = await rem.confirm("s1")
            ref = ReminderRef(
                reminder_id=view.id, row_version=view.row_version,
                expected_status="scheduled",
            )
            assert await facade.cancel_reminder(ref) is CommandStatus.OK
            # Segundo intento con la ref vieja: la versión cambió → stale.
            assert await facade.cancel_reminder(ref) is CommandStatus.STALE
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Conversación y disponibilidad
# ---------------------------------------------------------------------------


class TestChatAndAvailability:
    async def test_send_message_success_sets_available(self, tmp_path: Path) -> None:
        conv = FakeConversation(ConversationReply(
            session_id="s1", text="Claro, el usuario.", provider="openai",
            usage=UsageMetadata(), latency_ms=5,
        ))
        db, facade, *_ = await make(tmp_path, conversation=conv)
        try:
            reply = await facade.send_message("s1", "hola")
            assert reply.texto == "Claro, el usuario."
            assert reply.rechazada is False
            # Éxito normal: el intercambio se guardó.
            assert reply.persistida is True
            assert (await facade.get_status()).proveedor.disponibilidad == "disponible"
        finally:
            await db.close()

    async def test_send_message_offline_sets_sin_conexion(
        self, tmp_path: Path
    ) -> None:
        conv = FakeConversation(exc=LLMConnectionError("sin red"))
        db, facade, *_ = await make(tmp_path, conversation=conv)
        try:
            reply = await facade.send_message("s1", "hola")
            assert reply.texto == "No puedo conectar con el proveedor; ahora mismo no puedo conversar."
            assert reply.provider == "core"
            # Sin conexión: se muestra el mensaje, pero NADA se guardó.
            assert reply.persistida is False
            assert (
                await facade.get_status()
            ).proveedor.disponibilidad == "sin_conexion"
        finally:
            await db.close()

    async def test_incomplete_reply_shown_but_not_persisted(
        self, tmp_path: Path
    ) -> None:
        conv = FakeConversation(ConversationReply(
            session_id="s1", text="Empecé a responder pero", provider="openai",
            usage=UsageMetadata(), latency_ms=5, complete=False, persisted=False,
        ))
        db, facade, *_ = await make(tmp_path, conversation=conv)
        try:
            reply = await facade.send_message("s1", "hola")
            # Respuesta incompleta: visible como incompleta y NO guardada.
            assert reply.completa is False
            assert reply.persistida is False
        finally:
            await db.close()

    async def test_refused_reply_flagged(self, tmp_path: Path) -> None:
        conv = FakeConversation(ConversationReply(
            session_id="s1", text="Eso no es algo en lo que yo participe.",
            provider="core", usage=UsageMetadata(), latency_ms=0,
            llm_called=False, scope_category=ScopeCategory.WORK_DELIVERABLE,
        ))
        db, facade, *_ = await make(tmp_path, conversation=conv)
        try:
            reply = await facade.send_message("s1", "hazme un programa")
            assert reply.rechazada is True
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Cancelación / cierre
# ---------------------------------------------------------------------------


class TestEventIsolation:
    async def test_faulty_subscriber_does_not_break_command(
        self, tmp_path: Path
    ) -> None:
        from asuna.interfaces.presentation.events import EventKind

        db, facade, mem, *_ = await make(tmp_path)
        try:
            mid = await save(mem, "sx", "me gusta el mar", MemoryClass.PREFERENCE)
            ref = await candidate_of(db, mid)

            def boom(_payload):
                raise RuntimeError("widget defectuoso")

            facade.events.subscribe(EventKind.MEMORY_CHANGED, boom)
            # El comando ya confirmó la mutación; el subscriber defectuoso se
            # aísla y NO convierte el OK en un fallo.
            assert await facade.forget_memory(ref) is CommandStatus.OK
            assert await MemoriesRepo(db).get("max", mid) is None
        finally:
            await db.close()


class TestClosing:
    async def test_closing_blocks_commands(self, tmp_path: Path) -> None:
        db, facade, mem, *_ = await make(tmp_path)
        try:
            mid = await save(mem, "sx", "me gusta el mar", MemoryClass.PREFERENCE)
            ref = await candidate_of(db, mid)
            facade.begin_closing()
            assert await facade.forget_memory(ref) is CommandStatus.UNAVAILABLE
            assert (
                await facade.reveal_memory(ref)
            ).status is CommandStatus.UNAVAILABLE
            reply = await facade.send_message("s1", "hola")
            # C11.0: el cierre se comunica como estado técnico, sin nombre y
            # sin primera persona («El cierre ya comenzó…»).
            assert "cierre ya comenzó" in reply.texto.lower()
            # Cierre en curso: nada se envió ni se guardó.
            assert reply.persistida is False
        finally:
            await db.close()
