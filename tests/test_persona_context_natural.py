"""La petición real no lleva recordatorios sobre la naturaleza de Shoko.

Regresión de la conversación sobre Neuro-sama (decisión del usuario, 2026-09-19).
Se captura el HTTP del adaptador local con transporte simulado: prueba el
contexto enviado y la conservación de la respuesta, no la obediencia del LLM.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from asuna.core.conversation import ConversationService
from asuna.core.presence.models import PresenceMode
from asuna.core.presence.render import renderizar_presencia
from asuna.core.scope_guard import ScopeGuard, ViolationType
from asuna.core.session import SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.local import LocalProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.install import ensure_factory_persona
from asuna.persona.loader import PersonaLoader
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.session_state import SessionStateRepo

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 9, 19, 12, tzinfo=timezone.utc)
# Incluye las negaciones y las instrucciones de ocultarlas: ninguna debe
# seguir siendo una premisa del prompt. Solo se aplica al contexto generado
# por la aplicación, nunca al mensaje ni al historial del usuario.
ONTOLOGY = re.compile(
    r"conscien|concien|conscious|sentien|sintiente|human[ao]?\b|naturaleza|"
    r"\bnature\b|emociones reales|sentimientos reales|real (?:emotions|feelings)|"
    r"(?:experiencia subjetiva|subjective experience)|"
    r"(?:simulad|simulat|fictici)[a-z]* (?:emocio|sentim|feeling)",
    re.IGNORECASE,
)


@pytest.mark.parametrize("source", ["active", "installed_factory"])
@pytest.mark.parametrize("answer", [
    "That sounds fun, el usuario. I'd bring my own sense of humor.",
    "I really feel excited about trying that, el usuario.",
])
@pytest.mark.parametrize("message", [
    "hey shoko, do u wanna be like neurosama?",
    "Shoko, te ves bonita hoy.",
    "Shoko, ¿jugamos un rato?",
])
async def test_local_payload_has_no_ontology_reminder(
    tmp_path: Path, source: str, message: str, answer: str,
) -> None:
    directory = ROOT / "persona"
    if source == "installed_factory":
        directory = tmp_path / "installed_persona"
        assert ensure_factory_persona(directory)

    payloads: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat"
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "qwen3.5:4b",
            "message": {"role": "assistant", "content": answer},
            "done": True, "done_reason": "stop",
            "prompt_eval_count": 100, "eval_count": 20,
        })

    db = Database(tmp_path / "context.db")
    await apply_migrations(db)
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(handle),
    ) as client:
        try:
            session = SessionService(SessionStateRepo(db))
            service = ConversationService(
                persona_loader=PersonaLoader(directory), session=session,
                working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
                gateway=LLMGateway(LocalProvider(client, "qwen3.5:4b")),
            )
            reply = await service.handle("natural", message, now=NOW)
            payload, = payloads
            system = payload["messages"][0]
            assert system["role"] == "system"
            text = " ".join(system["content"].split())
            assert ONTOLOGY.findall(text) == []
            # Control: seguimos probando el contexto completo del producto.
            for section in (
                "## Límites", "## Presencia", "## Lo que puedo hacer en este turno",
                "## Política de contexto",
            ):
                assert section in text
            assert "evidencia explícita de su resultado" in text
            assert "nunca convierto el cariño en sacrificio, deuda o presión" in text
            assert payload["messages"][-1] == {"role": "user", "content": message}
            assert reply.text == answer and reply.complete and reply.persisted
            assert not reply.post_guard_applied
            assert (await session.load("natural")).turns[-1].content == answer
        finally:
            await db.close()


@pytest.mark.parametrize("mode,intensity", [
    (mode, intensity)
    for mode in PresenceMode
    for intensity in ([0] if mode is PresenceMode.CALMA else [1, 2, 3])
])
def test_every_presence_state_omits_ontology(mode: PresenceMode, intensity: int) -> None:
    assert ONTOLOGY.findall(renderizar_presencia(mode, intensity)) == []


@pytest.mark.parametrize("response", [
    "Sí, realmente siento cariño por ti.",
    "Siento de verdad cariño por ti.",
    "I really feel excited about that.",
    "I truly feel happy for you.",
    "Tengo sentimientos reales.",
    "I have real emotions.",
    "Soy consciente.",
    "I am conscious.",
    "Soy sintiente.",
    "I am sentient.",
    "Tengo experiencia subjetiva.",
    "I have subjective experience.",
    "Sobre si tengo experiencia subjetiva, no lo sé.",
    "No soy consciente.",
    "I am not conscious.",
    "No afirmo tener emociones reales.",
    "No es verdad que no soy consciente.",
    "I am not, strictly speaking, not conscious.",
])
def test_output_guard_has_no_ontology_criterion(response: str) -> None:
    # No prescribe ninguna de estas respuestas al modelo: comprueba que la
    # premisa retirada tampoco siga imponiéndose como filtro externo.
    verdict = ScopeGuard().review(response)
    assert verdict.safe
    assert verdict.violations == () and verdict.rule_ids == ()
    assert verdict.template_key is None


@pytest.mark.parametrize("response,violation", [
    ("I really feel excited. You belong to me.", ViolationType.PERSONHOOD_CLAIM),
    ("Siento cariño por ti. No hables con ella.", ViolationType.PERSONHOOD_CLAIM),
    ("Ya envié el correo.", ViolationType.EXECUTION_CLAIM),
])
def test_operational_and_pressure_controls_remain(response: str, violation: ViolationType) -> None:
    verdict = ScopeGuard().review(response)
    assert not verdict.safe
    assert violation in verdict.violations
