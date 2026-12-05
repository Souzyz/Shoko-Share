"""Manos desde la conversación: propuesta, «sí», control y estado sin modelo.

Usa el `ConversationService` real con `FakeProvider` (que cuenta llamadas) y
el servicio de Manos con dobles de los puertos. La voz dictada llega por el
mismo `handle` (el dictado se revisa y se envía como texto), así que este es
también el camino de voz.
"""

from __future__ import annotations

import asyncio

import pytest
from cryptography.fernet import Fernet

from asuna.config.hands import HandsSettings
from asuna.config.settings import SessionSettings
from asuna.core.conversation import ConversationService, RutaLocal
from asuna.core.scope_guard import ScopeCategory, ScopeGuard
from asuna.core.session import SessionService
from asuna.hands.capability import HandsCapability
from asuna.hands.journal import HandsJournal
from asuna.hands.models import TaskState
from asuna.hands.policy import HandsPolicy
from asuna.hands.service import HandsPorts, HandsService
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.security.crypto import FieldCrypto
from asuna.storage.repos.hands import HandsRepo
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.session_state import SessionStateRepo

from hands_fakes import FakeDesktop
from test_conversation import NOW, db, persona_dir  # noqa: F401 - fixtures compartidos


def compose(db, persona_dir, *, with_hands=True, provider=None, with_planner=False):
    provider = provider or FakeProvider(script=["respuesta normal"], capture_requests=True)
    desktop = FakeDesktop()
    hands = None
    service = None
    if with_hands:
        planner = None
        if with_planner:
            from asuna.hands.planner import ModelPlanner

            planner = ModelPlanner(LLMGateway(provider))  # mismo proveedor: cuenta las llamadas
        service = HandsService(
            journal=HandsJournal(HandsRepo(db), FieldCrypto(Fernet.generate_key()), owner_id="max"),
            policy=HandsPolicy(), settings=HandsSettings(), ports=HandsPorts(desktop=desktop),
            owner_id="max", reservations=ProposalReservationsRepo(db), planner=planner)
        hands = HandsCapability(service)
    conversation = ConversationService(
        persona_loader=PersonaLoader(persona_dir),
        session=SessionService(SessionStateRepo(db), session=SessionSettings()),
        working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
        gateway=LLMGateway(provider), scope_guard=ScopeGuard(), hands=hands)
    return conversation, provider, service, desktop


async def wait_done(service, task_id):
    for _ in range(500):
        snap = await service.snapshot(task_id)
        if snap.state in (TaskState.COMPLETED, TaskState.FAILED, TaskState.UNCERTAIN, TaskState.STOPPED):
            return snap
        await asyncio.sleep(0.01)
    raise AssertionError("sin terminar")


async def test_request_is_a_local_proposal_and_yes_starts_the_task(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    reply = await conversation.handle("s1", "Abre la aplicación de prueba y escribe «Hola, Shoko»", now=NOW)
    assert reply.provider == "core" and reply.llm_called is False
    assert reply.scope_category is ScopeCategory.ALLOWED_PERSONAL
    assert [e.action_kind for e in reply.hands_evidence] == ["task_proposed"]
    assert "Hola, Shoko" in reply.text and "(sí / no)" in reply.text
    assert provider.call_count == 0
    assert desktop.calls == []  # nada ocurre antes del «sí»
    started = await conversation.handle("s1", "sí", now=NOW)
    assert [e.action_kind for e in started.hands_evidence] == ["task_started"]
    final = await wait_done(service, started.hands_task_id)
    assert final.state is TaskState.COMPLETED
    status = await conversation.handle("s1", "¿cómo va la tarea?", now=NOW)
    assert "Completada" in status.text and status.llm_called is False
    assert provider.call_count == 0


async def test_no_rejects_and_nothing_runs(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    await conversation.handle("s1", "abre el bloc de notas", now=NOW)
    reply = await conversation.handle("s1", "no", now=NOW)
    assert reply.hands_evidence[0].action_kind == "task_rejected"
    assert desktop.calls == []


async def test_stop_by_chat_while_running(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    desktop.type_gate = asyncio.Event()
    await conversation.handle("s1", "abre la aplicación de prueba y escribe «x»", now=NOW)
    started = await conversation.handle("s1", "dale", now=NOW)
    for _ in range(300):
        if "type_text" in desktop.calls:
            break
        await asyncio.sleep(0.01)
    stop = await conversation.handle("s1", "para", now=NOW)
    assert stop.hands_evidence[0].action_kind == "task_stopped"
    assert "no se deshizo" in stop.text
    final = await wait_done(service, started.hands_task_id)
    assert final.state is TaskState.STOPPED


async def test_other_messages_still_reach_the_model(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    reply = await conversation.handle("s1", "hola, ¿cómo estás?", now=NOW)
    assert reply.llm_called is True and provider.call_count == 1
    assert reply.hands_evidence == ()


async def test_reminder_phrasing_is_not_hands(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    reply = await conversation.handle("s1", "recuérdame abrir el navegador mañana a las 9", now=NOW)
    assert reply.hands_evidence == ()


async def test_without_hands_the_previous_behaviour_is_kept(db, persona_dir):
    conversation, provider, _, _ = compose(db, persona_dir, with_hands=False)
    reply = await conversation.handle("s1", "abre mis aplicaciones", now=NOW)
    assert reply.scope_category is ScopeCategory.UNAVAILABLE_ACCESS


async def test_hands_route_has_its_own_typed_tone():
    from asuna.core.conversation import _TONO_BASE_POR_RUTA

    assert RutaLocal.MANOS in _TONO_BASE_POR_RUTA


async def test_the_exchange_is_persisted_in_the_session(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    reply = await conversation.handle("s1", "abre el bloc de notas", now=NOW)
    assert reply.persisted is True
    snapshot = await SessionService(SessionStateRepo(db)).load("s1")
    assert len(snapshot.turns) == 2


async def test_hands_failure_falls_back_to_normal_flow(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)

    async def broken(*a, **k):
        raise RuntimeError("fallo")

    conversation._hands.handle_request = broken
    reply = await conversation.handle("s1", "abre el bloc de notas", now=NOW)
    # Sin Manos, la petición sigue el flujo de siempre (plantilla o modelo).
    assert reply.hands_evidence == ()


async def test_without_adapters_manos_steps_aside_and_proposes_nothing(db, persona_dir):
    # Fuera de Windows `build_ports` no crea adaptadores: Manos no intercepta
    # nada (el flujo previo decide, con su post-guard) ni crea propuestas.
    conversation, provider, service, desktop = compose(db, persona_dir)
    service._ports = HandsPorts()
    reply = await conversation.handle("s1", "abre el bloc de notas", now=NOW)
    assert reply.hands_evidence == () and reply.hands_task_id is None
    assert await service.pending("s1") is None and desktop.calls == []


async def test_ordinary_messages_never_trigger_the_model_interpreter(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir, with_planner=True)
    for text in ("Dame una comida que me guste preparar", "Podemos hablar de resolver ejercicios",
                 "Hola, ¿qué podemos hacer juntas?"):
        before = provider.call_count
        await conversation.handle("s1", text, now=NOW)
        assert provider.call_count == before + 1  # solo la respuesta normal
