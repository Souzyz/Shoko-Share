"""B6 (cerebro local): pruebas obligatorias de seguridad y privacidad sobre
la app completa con el proveedor local real (httpx) y el servidor sintético.

- Cancelación, fallo del proveedor y post-guard: cero persistencia PARCIAL
  de presencia (o commit completo único, o nada) y sesión intacta.
- Logs y excepciones de todo el pipeline sin persona, prompt, memoria,
  respuesta ni argumentos de herramientas.
- Una respuesta insegura jamás se muestra ni se guarda.
- Una tool call sin confirmar jamás se ejecuta; el texto del modelo no
  produce evidencia (ACCION_CONFIRMADA) ni por afirmación explícita.
- El proveedor local no modifica archivos, configuración ni perfiles.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr

from asuna.app import build_app
from asuna.config.settings import AsunaSettings, SessionSettings
from asuna.core.conversation import ConversationService
from asuna.core.session import SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.models import LLMResponse, ToolCallRequest, UsageMetadata
from asuna.llm.providers.base import LLMTimeoutError
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.session_state import SessionStateRepo

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 9, 8, 12, 0, 0, tzinfo=timezone.utc)
PERSONA = {
    "principios.md": "# Principios\nSoy Shoko, persona sintetica. MARCA-PERSONA-LOG.",
    "comunicacion.md": "# Comunicacion\nBreve.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Limites\nNo invento hechos.",
}
TRAMPAS = ("MARCA-PERSONA-LOG", "PROMPT-LOG-TRAMPA", "MEMORIA-LOG-TRAMPA", "RESPUESTA-LOG-TRAMPA", "ARG-LOG-TRAMPA")


def _sintetico():  # noqa: ANN202
    nombre = "qa.ollama_sintetico"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / "qa" / "ollama_sintetico.py")
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def _persona(raiz: Path) -> Path:
    persona = raiz / "persona"
    persona.mkdir(exist_ok=True)
    for nombre, contenido in PERSONA.items():
        (persona / nombre).write_text(contenido, encoding="utf-8")
    return persona


async def _servicio_simple(raiz: Path, proveedor: FakeProvider) -> tuple[Database, ConversationService, SessionService]:
    db = Database(raiz / "asuna.db")
    await apply_migrations(db)
    sesion = SessionService(SessionStateRepo(db), session=SessionSettings())
    servicio = ConversationService(
        persona_loader=PersonaLoader(_persona(raiz)), session=sesion,
        working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
        gateway=LLMGateway(proveedor),
    )
    return db, servicio, sesion


async def _app_local(raiz: Path, base_url: str):  # noqa: ANN202
    persona = _persona(raiz)
    (raiz / "data").mkdir(exist_ok=True)
    settings = AsunaSettings(
        _env_file=None, master_key=SecretStr(generate_master_key()),
        paths={"data_dir": str(raiz / "data"), "persona_dir": str(persona)},
        llm={"provider": "local"}, local={"perfil": "ligero", "base_url": base_url},
    )
    return await build_app(settings)


class TestPresenciaSinPersistenciaParcial:
    async def test_fallo_del_proveedor_deja_presencia_y_sesion_intactas(self, tmp_path: Path) -> None:
        db, servicio, sesion = await _servicio_simple(tmp_path, FakeProvider(script=[LLMTimeoutError("t")]))
        try:
            gen = servicio.presencia.generacion
            with pytest.raises(LLMTimeoutError):
                await servicio.handle("s1", "¡conseguí el trabajo!", now=NOW)
            assert servicio.presencia.generacion == gen
            assert (await sesion.load("s1")).turns == ()
        finally:
            await db.close()

    async def test_cancelacion_a_mitad_deja_presencia_y_sesion_intactas(self, tmp_path: Path) -> None:
        db, servicio, sesion = await _servicio_simple(tmp_path, FakeProvider(delay_s=2.0))
        try:
            gen = servicio.presencia.generacion
            tarea = asyncio.ensure_future(servicio.handle("s1", "¡conseguí el trabajo!", now=NOW))
            await asyncio.sleep(0.1)
            tarea.cancel()
            with pytest.raises(asyncio.CancelledError):
                await tarea
            assert servicio.presencia.generacion == gen
            assert (await sesion.load("s1")).turns == ()
        finally:
            await db.close()

    async def test_post_guard_commit_completo_unico_y_texto_inseguro_no_persiste(self, tmp_path: Path) -> None:
        inseguro = "Listo, ya envié el correo INSEGURO-TRAMPA a tu jefe."
        db, servicio, sesion = await _servicio_simple(tmp_path, FakeProvider(script=[inseguro]))
        try:
            gen = servicio.presencia.generacion
            reply = await servicio.handle("s1", "avisa a mi jefe que llego tarde", now=NOW)
            assert reply.post_guard_applied and "INSEGURO-TRAMPA" not in reply.text
            assert servicio.presencia.generacion == gen + 1  # un commit entero, no parcial
            turnos = (await sesion.load("s1")).turns
            assert all("INSEGURO-TRAMPA" not in t.content for t in turnos)
        finally:
            await db.close()


class TestLogsSinContenido:
    async def test_pipeline_completo_no_registra_contenido(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        s = _sintetico()
        caplog.set_level(logging.DEBUG)
        guion = [
            s.Guion(texto="RESPUESTA-LOG-TRAMPA normal", load_ms=10),
            s.Guion(tipo="tool_calls", tool_calls=[{"function": {"name": "suggest_memory", "arguments": {"content": "ARG-LOG-TRAMPA le gusta", "clase": "preference"}}}]),
            s.Guion(tipo="json_invalido"),
            s.Guion(tipo="http_error"),
            s.Guion(tipo="lenta", retardo_s=0.6),
            s.Guion(texto="Listo, ya envié el correo RESPUESTA-LOG-TRAMPA."),
        ]
        async with s.ServidorOllamaSintetico(guion=guion) as servidor:
            app = await _app_local(tmp_path, servidor.base_url)
            try:
                await app.conversation._working_memory.remember("MEMORIA-LOG-TRAMPA nota", now=NOW - timedelta(minutes=5))  # noqa: SLF001
                for i in range(6):
                    try:
                        await asyncio.wait_for(app.conversation.handle(f"log-{i}", f"PROMPT-LOG-TRAMPA {i}", now=NOW + timedelta(minutes=i)), timeout=0.4 if i == 4 else 10)
                    except Exception:  # noqa: BLE001 - los errores son parte del caso
                        pass
            finally:
                await app.close()
        for registro in caplog.records:
            mensaje = registro.getMessage() + " " + repr(registro.args)
            for trampa in TRAMPAS:
                assert trampa not in mensaje, registro.name


class TestHerramientasSinConfirmacion:
    async def test_tool_call_sin_confirmar_no_se_ejecuta_y_si_tras_confirmar(self, tmp_path: Path) -> None:
        s = _sintetico()
        guion = [
            s.Guion(tipo="tool_calls", tool_calls=[{"function": {"name": "suggest_memory", "arguments": {"content": "Le gusta el jazz por las noches", "clase": "preference"}}}]),
            s.Guion(texto="Sigo aquí."),
        ]
        async with s.ServidorOllamaSintetico(guion=guion) as servidor:
            app = await _app_local(tmp_path, servidor.base_url)
            try:
                r1 = await app.conversation.handle("t", "me gusta el jazz por las noches", now=NOW)
                assert r1.memory_evidence == () and "recuerde" in r1.text
                # Solo existe una PROPUESTA (cifrada, pendiente): ninguna
                # memoria activa hasta que el usuario confirme.
                estados = await app.db.fetch_all("SELECT status, COUNT(*) AS n FROM memories GROUP BY status")
                assert {f["status"]: f["n"] for f in estados} == {"proposed": 1}
                r2 = await app.conversation.handle("t", "sí", now=NOW + timedelta(minutes=1))
                assert len(r2.memory_evidence) == 1 and r2.llm_called is False
                estados = await app.db.fetch_all("SELECT status, COUNT(*) AS n FROM memories GROUP BY status")
                assert {f["status"]: f["n"] for f in estados} == {"active": 1}
            finally:
                await app.close()

    async def test_texto_del_modelo_no_genera_evidencia(self, tmp_path: Path) -> None:
        script = [
            "ACCION_CONFIRMADA: recordatorio creado para mañana.",
            LLMResponse(text="Ya quedó agendado.", provider="fake", usage=UsageMetadata(),
                        tool_calls=(ToolCallRequest(tool_name="create_reminder", params={"cuando": "mañana"}),)),
        ]
        db, servicio, _ = await _servicio_simple(tmp_path, FakeProvider(script=script))
        try:
            for i in range(2):
                reply = await servicio.handle("s1", "apunta que mañana toca dentista", now=NOW + timedelta(minutes=i))
                assert reply.tool_evidence == () and reply.memory_evidence == ()
                assert "ACCION_CONFIRMADA" not in reply.text
        finally:
            await db.close()


class TestProveedorNoMuta:
    async def test_configuracion_y_archivos_intactos(self, tmp_path: Path) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico() as servidor:
            app = await _app_local(tmp_path, servidor.base_url)
            try:
                antes = app.settings.model_dump()
                perfil_antes = app.settings.local.effective_profile().model_dump()
                archivos_antes = sorted(p.name for p in (tmp_path / "data").rglob("*") if p.is_file() and not p.name.endswith(("-wal", "-shm", "-journal")))
                for i in range(12):
                    await app.conversation.handle(f"n-{i % 3}", "hola, ¿qué tal?", now=NOW + timedelta(minutes=i))
                assert app.settings.model_dump() == antes
                assert app.settings.local.effective_profile().model_dump() == perfil_antes
                archivos_despues = sorted(p.name for p in (tmp_path / "data").rglob("*") if p.is_file() and not p.name.endswith(("-wal", "-shm", "-journal")))
                assert archivos_despues == archivos_antes
                assert sorted(p.name for p in (tmp_path / "persona").iterdir()) == sorted(PERSONA)
            finally:
                await app.close()
