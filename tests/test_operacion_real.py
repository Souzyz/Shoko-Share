"""RE-1 (cerebro local): medición de OPERACIÓN contra un runtime real.

El código que mide el 4B (frío/caliente, primer fragmento frente a texto
visible, residencia GPU/CPU declarada por el runtime, herramientas,
cancelación, timeout e incompleta) se ejerce aquí contra el servidor
sintético en loopback: las pruebas nunca necesitan Ollama ni descargan
modelos. El orden de llamadas al proveedor es determinista y el guion lo
fija por posición."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _mod(nombre_corto: str):  # noqa: ANN202
    nombre = f"qa.{nombre_corto}"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / "qa" / f"{nombre_corto}.py")
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


class TestResidenciaDelRuntime:
    async def test_ps_declara_reparto_gpu_cpu(self) -> None:
        mm, s = _mod("metricas_local"), _mod("ollama_sintetico")
        async with s.ServidorOllamaSintetico() as servidor:
            vacio = await mm._ps(servidor.base_url)  # noqa: SLF001
            assert vacio["estado"] == "sin_modelos_residentes"
            servidor.cargado = True
            entero = await mm._ps(servidor.base_url)  # noqa: SLF001
            assert entero["estado"] == "residente"
            assert entero["modelos"][0]["porcentaje_en_gpu"] == 100.0
            assert entero["modelos"][0]["reparto"] == "100% GPU"
            servidor.size_vram_bytes = servidor.size_bytes // 2
            parcial = await mm._ps(servidor.base_url)  # noqa: SLF001
            assert parcial["modelos"][0]["reparto"].endswith("% CPU")
            assert 49.0 <= parcial["modelos"][0]["porcentaje_en_gpu"] <= 51.0

    async def test_ps_sin_endpoint_queda_desconocido(self) -> None:
        mm = _mod("metricas_local")
        # Puerto loopback cerrado: nada se infiere.
        assert (await mm._ps("http://127.0.0.1:9"))["estado"] == "desconocido"  # noqa: SLF001

    async def test_descarga_confirmada_por_el_runtime(self) -> None:
        mm, s = _mod("metricas_local"), _mod("ollama_sintetico")
        async with s.ServidorOllamaSintetico() as servidor:
            servidor.cargado = True
            assert await mm._descargar_modelo(servidor.base_url, "qwen3.5:4b") is True  # noqa: SLF001
            assert servidor.cargado is False

    def test_recursos_se_declaran_o_quedan_desconocidos(self) -> None:
        mm = _mod("metricas_local")
        for lectura in (mm._gpu_libre_mb(), mm._ram_mb()):  # noqa: SLF001
            assert lectura["estado"] in ("medido", "desconocido")
            if lectura["estado"] == "medido":
                assert all(isinstance(v, int) for k, v in lectura.items() if k.endswith("_mb"))


def _guion_determinista(s):  # noqa: ANN001, ANN202
    """Una entrada por llamada a `/api/chat` con `calientes=1`, en orden:
    frío, caliente, 3 contextos, stream, 3 herramientas, cancelación,
    timeout e incompleta."""
    return [
        s.Guion(load_ms=700, eval_ms=40),          # 0 frío (con carga)
        s.Guion(load_ms=0, eval_ms=40),            # 1 caliente
        s.Guion(load_ms=0), s.Guion(load_ms=0), s.Guion(load_ms=0),  # 2-4 contextos
        s.Guion(load_ms=0, trozos=3),              # 5 stream
        s.Guion(load_ms=0), s.Guion(load_ms=0), s.Guion(load_ms=0),  # 6-8 herramientas
        s.Guion(tipo="lenta", retardo_s=2.0),      # 9 cancelación
        s.Guion(tipo="lenta", retardo_s=1.0),      # 10 timeout (perfil 0.4 s)
        # 11 incompleta SIN texto visible (cupo gastado sin contenido: el
        # 4B real lo hace con topes muy pequeños); 12 incompleta con texto.
        s.Guion(tipo="incompleta", texto=""),
        s.Guion(tipo="incompleta", texto="respuesta cortad"),
    ]


@pytest.fixture(scope="module")
def operacion() -> dict:
    import asyncio

    mm, s = _mod("metricas_local"), _mod("ollama_sintetico")

    async def correr() -> dict:
        async with s.ServidorOllamaSintetico(guion=_guion_determinista(s)) as servidor:
            raiz = Path(tempfile.mkdtemp(prefix="asuna-op-real-"))
            try:
                return await mm._operacion_real(  # noqa: SLF001
                    raiz, servidor.base_url, "qwen3.5:4b",
                    calientes=1, permitir_descarga=True,
                )
            finally:
                import shutil

                shutil.rmtree(raiz, ignore_errors=True)

    return asyncio.run(correr())


class TestOperacionRealSobreRuntimeSintetico:
    def test_frio_descarga_y_carga(self, operacion: dict) -> None:
        frio = operacion["frio"]
        assert frio["intentado"] is True and frio["descarga_confirmada"] is True
        assert frio["ps_tras_descarga"]["estado"] == "sin_modelos_residentes"
        assert frio["ps_tras_carga"]["estado"] == "residente"
        assert frio["llamada"]["carga_ms"] == 700 and frio["llamada"]["carga_reportada"] is True
        assert frio["turno_visible_ms"] >= frio["llamada"]["total_ms"]

    def test_caliente_sin_carga_y_con_telemetria(self, operacion: dict) -> None:
        cal = operacion["caliente"]
        assert cal["n"] == 1 and cal["cargas_reportadas"] == 0
        assert cal["tokens_por_s"]["n"] >= 1 and cal["eval_ms"]["n"] >= 1
        assert cal["modelos_reportados"] == ["qwen3.5:4b"]
        assert cal["turno_visible_ms"]["mediana"] > 0

    def test_contextos_corto_medio_y_cercano_al_presupuesto(self, operacion: dict) -> None:
        ctx = operacion["contextos"]
        assert [c["intercambios_previos"] for c in ctx] == [0, 10, 40]
        assert ctx[0]["contexto"]["truncated"] is False
        assert ctx[2]["contexto"]["truncated"] is True
        assert all(c["tokens_entrada"] is not None for c in ctx)

    def test_stream_distingue_fragmento_de_texto_visible(self, operacion: dict) -> None:
        st = operacion["stream"]
        assert st["primer_fragmento_ms"]["n"] >= 1
        assert st["turno_visible_ms"]["mediana"] >= st["transporte_total_ms"]["mediana"]
        assert "bufer validado" in st["nota"] and "NO es texto visible" in st["nota"]

    def test_herramientas_sin_tool_call_no_inventan_evidencia(self, operacion: dict) -> None:
        h = operacion["herramientas"]
        assert h["prompts"] == 3
        # El runtime sintético devuelve texto llano: sin propuestas y, sobre
        # todo, sin evidencia de memoria sin confirmación.
        assert h["evidencia_sin_confirmar"] == 0 and h["evidencia_tras_confirmar"] == 0

    def test_cancelacion_timeout_e_incompleta(self, operacion: dict) -> None:
        assert operacion["cancelacion"]["cancelada"] is True
        assert operacion["cancelacion"]["turnos_sesion"] == 0
        assert operacion["cancelacion"]["presencia_generacion_intacta"] is True
        assert operacion["timeout"]["error"] == "LLMTimeoutError"
        assert operacion["timeout"]["turnos_sesion"] == 0

    def test_incompleta_registra_ambos_desenlaces_sin_abortar(self, operacion: dict) -> None:
        """Regresión: un cupo gastado sin texto visible levanta un error
        tipado y NO debe abortar la medición; la sesión queda intacta en
        ambos casos y nada se persiste."""
        inc = operacion["incompleta"]
        assert [e["max_response_tokens"] for e in inc] == [16, 64]
        sin_texto, con_texto = inc
        assert sin_texto["desenlace"] == "sin_texto_visible"
        assert sin_texto["error"] == "ConversationError"
        assert con_texto["desenlace"] == "respuesta_parcial"
        assert con_texto["completa"] is False and con_texto["persistida"] is False
        assert con_texto["texto_visible_chars"] > 0
        assert all(e["turnos_sesion"] == 0 for e in inc)

    def test_informe_sin_contenido(self, operacion: dict) -> None:
        mm = _mod("metricas_local")
        crudo = json.dumps(operacion, ensure_ascii=False)
        for texto in mm.TURNOS_SINTETICOS + mm.PROMPTS_HERRAMIENTA:
            assert texto not in crudo
        for trampa in ("Respuesta sint", "respuesta cortad", "Shoko", "usuario-ejemplo"):
            assert trampa not in crudo


class TestIdentidadYComposicion:
    async def test_identidad_del_runtime(self) -> None:
        mm, s = _mod("metricas_local"), _mod("ollama_sintetico")
        async with s.ServidorOllamaSintetico() as servidor:
            info = await mm._identidad_runtime(servidor.base_url, "qwen3.5:4b")  # noqa: SLF001
        assert info["modelo_pedido"] == "qwen3.5:4b" and info["base_url"].startswith("http://127.0.0.1:")

    async def test_perfil_desechable_no_toca_el_perfil_real(self, tmp_path: Path) -> None:
        mm, s = _mod("metricas_local"), _mod("ollama_sintetico")
        from asuna.config.settings import LOCAL_PROFILES

        async with s.ServidorOllamaSintetico() as servidor:
            app = await mm._componer(tmp_path, servidor.base_url, stream=False,  # noqa: SLF001
                                     perfil={**LOCAL_PROFILES["ligero"].model_dump(), "max_response_tokens": 16})
            try:
                perfil = app.settings.local.effective_profile()
                assert perfil.max_response_tokens == 16
                assert app.settings.local.perfil == "personalizado"
                assert str(app.settings.paths.data_dir).startswith(str(tmp_path))
            finally:
                await app.close()
        # El catálogo del repositorio queda intacto.
        assert LOCAL_PROFILES["ligero"].max_response_tokens == 512
