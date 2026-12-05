"""RE-6 (cerebro local): `local.perfil.tool_policy` deja de ser configuración
muerta.

La evaluación real del 4B mostró que el modelo dispara `suggest_memory` con
mucha frecuencia y fabrica el contenido, dejando turnos enteros sin respuesta
conversacional. `tool_policy` ya existía en el perfil tipado desde CL-2 pero
nadie la consultaba. Con `none`, la herramienta no se declara y una sugerencia
que llegue igualmente se descarta; las rutas deterministas de memoria siguen
intactas. El valor por defecto no cambia."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr

from asuna.app import build_app
from asuna.config.settings import LOCAL_PROFILES, AsunaSettings
from asuna.core.memory.capability import SUGGEST_MEMORY_TOOL_NAME
from asuna.security.secrets import generate_master_key

REPO = Path(__file__).resolve().parent.parent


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


LLAMADA = [{"function": {"name": "suggest_memory",
                         "arguments": {"content": "mi hermana se llama Ana", "clase": "person"}}}]

NOW = datetime(2026, 9, 8, 12, 0, 0, tzinfo=timezone.utc)
PERSONA = {
    "principios.md": "# Principios\nSoy Shoko, persona sintetica.",
    "comunicacion.md": "# Comunicacion\nBreve.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Limites\nNo invento hechos.",
}


async def _app(tmp_path: Path, base_url: str, tool_policy: str):  # noqa: ANN202
    persona = tmp_path / "persona"
    persona.mkdir(exist_ok=True)
    for nombre, contenido in PERSONA.items():
        (persona / nombre).write_text(contenido, encoding="utf-8")
    (tmp_path / "data").mkdir(exist_ok=True)
    perfil = {**LOCAL_PROFILES["ligero"].model_dump(), "tool_policy": tool_policy}
    settings = AsunaSettings(
        _env_file=None, master_key=SecretStr(generate_master_key()),
        paths={"data_dir": str(tmp_path / "data"), "persona_dir": str(persona)},
        llm={"provider": "local"},
        local={"perfil": "personalizado", "personalizado": perfil, "base_url": base_url},
    )
    # Proveedor LOCAL real contra el servidor sintético en loopback: la
    # política solo tiene sentido con el proveedor local activo.
    return await build_app(settings)


class TestPoliticaDeHerramientas:
    async def test_por_defecto_se_declara_la_herramienta(self, tmp_path: Path) -> None:
        s = _sintetico()
        guion = [s.Guion(tipo="texto_y_tool_calls", texto="Buen plan para cerrar el día.", tool_calls=LLAMADA)]
        async with s.ServidorOllamaSintetico(guion=guion) as servidor:
            app = await _app(tmp_path, servidor.base_url, "suggest_memory_only")
            try:
                reply = await app.conversation.handle("s", "mi hermana se llama Ana", now=NOW)
                enviado = servidor.peticiones[-1].payload
                assert [t["function"]["name"] for t in enviado["tools"]] == [SUGGEST_MEMORY_TOOL_NAME]
                assert "recuerde" in reply.text  # la propuesta se ofrece
            finally:
                await app.close()

    async def test_con_none_no_se_declara_ni_se_acepta_sugerencia(self, tmp_path: Path) -> None:
        s = _sintetico()
        guion = [s.Guion(tipo="texto_y_tool_calls", texto="Buen plan para cerrar el día.", tool_calls=LLAMADA)]
        async with s.ServidorOllamaSintetico(guion=guion) as servidor:
            app = await _app(tmp_path, servidor.base_url, "none")
            try:
                reply = await app.conversation.handle("s", "mi hermana se llama Ana", now=NOW)
                assert "tools" not in servidor.peticiones[-1].payload
                # Fail-closed: aunque el modelo insista, la sugerencia se descarta.
                assert reply.text == "Buen plan para cerrar el día."
                assert "recuerde" not in reply.text and reply.memory_evidence == ()
                filas = await app.db.fetch_all("SELECT COUNT(*) AS n FROM memories")
                assert filas[0]["n"] == 0
            finally:
                await app.close()

    async def test_con_none_la_memoria_determinista_sigue_intacta(self, tmp_path: Path) -> None:
        """Apagar el Arm 2 no apaga la capacidad: «recuerda que…» sigue
        creando la propuesta por la ruta local, sin llamar al modelo."""
        s = _sintetico()
        async with s.ServidorOllamaSintetico() as servidor:
            app = await _app(tmp_path, servidor.base_url, "none")
            try:
                r1 = await app.conversation.handle("s", "recuerda que me gusta el jazz", now=NOW)
                assert r1.llm_called is False and "¿Quieres que lo recuerde?" in r1.text
                r2 = await app.conversation.handle("s", "sí", now=NOW + timedelta(minutes=1))
                assert len(r2.memory_evidence) == 1
                filas = await app.db.fetch_all("SELECT status, COUNT(*) AS n FROM memories GROUP BY status")
                assert {f["status"]: f["n"] for f in filas} == {"active": 1}
                assert servidor.total_peticiones == 0  # el modelo nunca intervino
            finally:
                await app.close()

    def test_el_catalogo_conserva_la_politica_por_defecto(self) -> None:
        for perfil in LOCAL_PROFILES.values():
            assert perfil.tool_policy == "suggest_memory_only"

    @pytest.mark.parametrize("politica", ["ninguna", "todas", ""])
    def test_politica_desconocida_rechazada(self, politica: str) -> None:
        from pydantic import ValidationError

        from asuna.config.settings import LocalProfile

        with pytest.raises(ValidationError):
            LocalProfile(**{**LOCAL_PROFILES["ligero"].model_dump(), "tool_policy": politica})
