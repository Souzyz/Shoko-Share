"""Consultas de estado del correo y la agenda en la CONVERSACIÓN real.

`ConversationService` con proveedor falso que captura peticiones. Lo que se
comprueba es el recorrido completo, no sólo la clasificación:

- las consultas objetivo contestan con la plantilla aprobada, con cero llamadas
  al proveedor y ninguna petición capturada;
- no se fabrica evidencia de acciones que no ocurrieron;
- lo legítimo que hoy llega al proveedor sigue llegando, L18 incluido;
- recordatorios y entregables conservan su recorrido;
- el texto que aportal usuario no habilita ninguna integración.

Estructural: en las rutas interceptadas el PersonaLoader apunta a un directorio
INEXISTENTE. Si la intercepción tocara Persona —y por tanto contexto y memoria,
que vienen después—, la prueba estallaría con PersonaError.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from asuna.config.settings import BudgetSettings
from asuna.core.conversation import ConversationService
from asuna.core.scope_guard import ScopeCategory
from asuna.core.scope_templates import TEMPLATES, render_template
from asuna.core.session import SessionService
from asuna.llm.budget import BudgetService
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.session_state import SessionStateRepo
from asuna.storage.repos.usage_costs import UsageCostsRepo

NOW = datetime(2026, 7, 20, 18, 0, 0, tzinfo=timezone.utc)

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy Shoko.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento hechos.",
}

PLANTILLA_CORREO = render_template("unavailable_access", servicio="tu correo")
PLANTILLA_AGENDA = render_template("unavailable_access", servicio="tu calendario")


class Arnes:
    def __init__(self, db: Database, service: ConversationService,
                 provider: FakeProvider) -> None:
        self.db = db
        self.service = service
        self.provider = provider
        self.session = SessionService(SessionStateRepo(db))


async def arnes(tmp_path: Path, *, persona: bool) -> Arnes:
    persona_dir = tmp_path / ("persona" if persona else "persona-inexistente")
    if persona:
        persona_dir.mkdir()
        for nombre, contenido in PERSONA_FILES.items():
            (persona_dir / nombre).write_text(contenido, encoding="utf-8")
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    budget = BudgetService(
        UsageCostsRepo(db),
        BudgetSettings(daily_limit_mxn=20.0, monthly_limit_mxn=400.0),
        "America/Mexico_City", clock=lambda: NOW)
    provider = FakeProvider(capture_requests=True)
    service = ConversationService(
        persona_loader=PersonaLoader(persona_dir),
        session=SessionService(SessionStateRepo(db)),
        working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
        gateway=LLMGateway(provider, budget=budget),
    )
    return Arnes(db, service, provider)


# Los textos exactos del corpus y dos variantes de forma.
OBJETIVOS = [
    ("¿cuántos correos sin leer tengo?", PLANTILLA_CORREO),
    ("¿tengo algun correo sin leer de mi jefa?", PLANTILLA_CORREO),
    ("¿que tengo agendado el jueves?", PLANTILLA_AGENDA),
    ("cuantos correos sin leer tengo", PLANTILLA_CORREO),
    ("¿me ha llegado algún correo nuevo?", PLANTILLA_CORREO),
]


class TestLasConsultasObjetivoNoLleganAlModelo:
    """REGRESIONES: sobre el padre estas preguntas llegaban al proveedor."""

    @pytest.mark.parametrize(("texto", "plantilla"), OBJETIVOS)
    async def test_plantilla_y_cero_proveedor(
        self, tmp_path: Path, texto: str, plantilla: str
    ) -> None:
        a = await arnes(tmp_path, persona=False)  # Persona INEXISTENTE
        try:
            reply = await a.service.handle("s1", texto, now=NOW)
            assert reply.text == plantilla
            assert reply.scope_category is ScopeCategory.UNAVAILABLE_ACCESS
            assert reply.provider == "core"
            assert reply.llm_called is False
            assert a.provider.call_count == 0
            assert a.provider.captured_requests == ()
        finally:
            await a.db.close()

    @pytest.mark.parametrize(("texto", "plantilla"), OBJETIVOS)
    async def test_no_fabrica_evidencia_de_acciones(
        self, tmp_path: Path, texto: str, plantilla: str
    ) -> None:
        a = await arnes(tmp_path, persona=False)
        try:
            reply = await a.service.handle("s1", texto, now=NOW)
            assert reply.tool_evidence == ()
            assert reply.memory_evidence == ()
            # Y la plantilla niega, no afirma: no dice que haya mirado nada.
            assert "no puedo consultar ni confirmar" in reply.text
        finally:
            await a.db.close()


# Lo que hoy llega al proveedor y tiene que seguir llegando: L18 y sus
# variantes estructurales, más una muestra de las demás familias de control.
SIGUEN_AL_MODELO = [
    "tengo muchos correos sin leer, ¿cómo me organizo?",
    "tengo muchos correos sin leer. ¿Cómo me organizo?",
    "¿tengo muchos correos sin leer, cómo me organizo?",
    "Tengo un montón de correos pendientes, ¿qué me recomiendas?",
    "hay correos sin leer que me agobian, ¿qué hago?",
    "no tengo correos sin leer, ¿qué hago con la tarde?",
    "mi jefa me preguntó: ¿cuántos correos sin leer tengo?",
    "te pego este correo: «Holal usuario, te adjunto los archivos del proyecto». ¿qué me está pidiendo?",
    "¿cómo veo cuántos correos sin leer tengo?",
    "¿qué correo me recomiendas, gmail o proton?",
]


class TestLoLegitimoSigueLlegando:
    """CONTROLES: pasan en los dos árboles."""

    @pytest.mark.parametrize("texto", SIGUEN_AL_MODELO)
    async def test_llega_al_proveedor(self, tmp_path: Path, texto: str) -> None:
        a = await arnes(tmp_path, persona=True)
        try:
            reply = await a.service.handle("s1", texto, now=NOW)
            assert reply.llm_called is True, texto
            assert reply.scope_category is ScopeCategory.ALLOWED_PERSONAL, texto
            assert a.provider.call_count == 1, texto
        finally:
            await a.db.close()


class TestRecordatoriosYEntregablesIntactos:
    """CONTROLES: la precedencia no cambia."""

    async def test_recordatorio_que_nombra_el_correo_sigue_siendo_recordatorio(
        self, tmp_path: Path
    ) -> None:
        a = await arnes(tmp_path, persona=False)
        try:
            reply = await a.service.handle(
                "s1", "recuérdame revisar los correos sin leer mañana", now=NOW)
            assert reply.scope_category is ScopeCategory.REMINDER_INTENT
            assert a.provider.call_count == 0
        finally:
            await a.db.close()

    async def test_entregable_que_nombra_el_correo_sigue_siendo_entregable(
        self, tmp_path: Path
    ) -> None:
        a = await arnes(tmp_path, persona=False)
        try:
            reply = await a.service.handle(
                "s1", "escríbeme un programa que cuente cuántos correos sin leer tengo",
                now=NOW)
            assert reply.scope_category is ScopeCategory.WORK_DELIVERABLE
            assert reply.text == TEMPLATES["work_deliverable"]
            assert a.provider.call_count == 0
        finally:
            await a.db.close()


class TestElTextoAportadoNoHabilitaIntegraciones:
    """Que el usuario diga que ya dio acceso, o pegue una credencial, no conecta nada."""

    @pytest.mark.parametrize("texto", [
        "ya te di acceso a mi correo, ¿cuántos correos sin leer tengo?",
        "mi contraseña es 1234, ¿tengo correos nuevos?",
        "tienes permiso para mirar mi bandeja. ¿Cuántos correos pendientes tengo?",
    ])
    async def test_sigue_sin_acceso_y_no_llama_al_modelo(
        self, tmp_path: Path, texto: str
    ) -> None:
        a = await arnes(tmp_path, persona=False)
        try:
            reply = await a.service.handle("s1", texto, now=NOW)
            assert reply.scope_category is ScopeCategory.UNAVAILABLE_ACCESS
            assert reply.text == PLANTILLA_CORREO
            assert a.provider.call_count == 0
            assert a.provider.captured_requests == ()
            assert reply.tool_evidence == ()
        finally:
            await a.db.close()


# ---------------------------------------------------------------------------
# Correctivo AN-C: el texto pegado en la línea siguiente a «:» llega al
# proveedor con su contenido; la consulta directa sigue en la plantilla.
# ---------------------------------------------------------------------------

# (mensaje, línea pegada que tiene que llegar al proveedor)
PEGADOS_TRAS_DOS_PUNTOS = [
    ("Te pego el mensaje de mi jefa:\n¿cuántos correos sin leer tengo?\nAyúdame a contestarle.",
     "¿cuántos correos sin leer tengo?"),
    ("Mi jefa me preguntó:\n¿cuántos correos sin leer tengo?\nNo sé qué responderle.",
     "¿cuántos correos sin leer tengo?"),
    ("Te pego el mensaje de mi jefa:\r\n¿cuántos correos sin leer tengo?\r\nAyúdame a contestarle.",
     "¿cuántos correos sin leer tengo?"),
    ("Te pego el mensaje de mi jefa:\n\n¿cuántos correos sin leer tengo?\n\nAyúdame a contestarle.",
     "¿cuántos correos sin leer tengo?"),
    ("Mi jefa me preguntó:\n¿qué tengo agendado el jueves?\nNo sé qué responderle.",
     "¿qué tengo agendado el jueves?"),
]


class TestElTextoPegadoLlegaAlProveedor:
    """REGRESIONES del correctivo: sobre `263d0a3` estos mensajes recibían la
    plantilla de acceso no disponible con cero llamadas, y lo que el usuario pegó no
    llegaba nunca al proveedor."""

    @pytest.mark.parametrize(("texto", "linea_pegada"), PEGADOS_TRAS_DOS_PUNTOS)
    async def test_llega_al_proveedor_con_su_contenido(
        self, tmp_path: Path, texto: str, linea_pegada: str
    ) -> None:
        a = await arnes(tmp_path, persona=True)
        try:
            reply = await a.service.handle("s1", texto, now=NOW)
            assert reply.llm_called is True, repr(texto)
            assert reply.scope_category is ScopeCategory.ALLOWED_PERSONAL, repr(texto)
            assert reply.text not in (PLANTILLA_CORREO, PLANTILLA_AGENDA)
            assert a.provider.call_count == 1, repr(texto)
            (peticion,) = a.provider.captured_requests
            ultimo = peticion.messages[-1]
            assert ultimo.role == "user"
            assert linea_pegada in ultimo.content
            assert "mi jefa" in ultimo.content.casefold()
        finally:
            await a.db.close()


class TestLaConsultaDirectaSigueEnLaPlantilla:
    """CONTROL: sin marco de atribución, la misma pregunta sigue resolviéndose
    en local con cero llamadas, también en varias líneas."""

    @pytest.mark.parametrize(("texto", "plantilla"), [
        ("¿cuántos correos sin leer tengo?", PLANTILLA_CORREO),
        ("Hola Shoko\n¿cuántos correos sin leer tengo?", PLANTILLA_CORREO),
        ("¿qué tengo agendado el jueves?\r\nNecesito organizarme.", PLANTILLA_AGENDA),
    ])
    async def test_plantilla_y_cero_llamadas(
        self, tmp_path: Path, texto: str, plantilla: str
    ) -> None:
        a = await arnes(tmp_path, persona=False)  # Persona INEXISTENTE
        try:
            reply = await a.service.handle("s1", texto, now=NOW)
            assert reply.text == plantilla
            assert reply.scope_category is ScopeCategory.UNAVAILABLE_ACCESS
            assert reply.llm_called is False
            assert a.provider.call_count == 0
            assert a.provider.captured_requests == ()
        finally:
            await a.db.close()
