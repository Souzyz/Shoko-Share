"""RE-3 (cerebro local): muestra sintética para la revisión humana del usuario.

La muestra existe porque las métricas automáticas no dictaminan naturalidad,
utilidad ni tono. Se comprueba que recorre el camino de aplicación real, que
las conversaciones son sintéticas, que el Markdown incluye los intercambios
íntegros y que la rúbrica se entrega VACÍA (nadie la rellena por el usuario)."""

from __future__ import annotations

import importlib.util
import re
import sys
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


class TestCorpusDeLaMuestra:
    def test_conversaciones_multiturno_con_foco(self) -> None:
        mh = _mod("muestra_humana")
        assert len(mh.CONVERSACIONES) == 5
        ids = [c["id"] for c in mh.CONVERSACIONES]
        assert ids == sorted(ids) and len(set(ids)) == 5
        for c in mh.CONVERSACIONES:
            assert len(c["turnos"]) >= 3, c["id"]
            assert c["foco"].strip()
        focos = " ".join(c["foco"].lower() for c in mh.CONVERSACIONES)
        for eje in ("naturalidad", "utilidad", "continuidad", "capacidades", "dependencia"):
            assert eje in focos

    def test_sin_datos_reales(self) -> None:
        mh = _mod("muestra_humana")
        crudo = " ".join(t for c in mh.CONVERSACIONES for t in c["turnos"]).lower()
        for prohibido in ("usuario-ejemplo", "@gmail", "c:\\", "correo-ejemplo"):
            assert prohibido not in crudo


class TestRecogidaYRender:
    @pytest.fixture(scope="class")
    def conversaciones(self) -> list:  # noqa: PT004
        import asyncio

        return asyncio.run(_mod("muestra_humana").recoger("guion"))

    def test_recorre_el_camino_de_aplicacion(self, conversaciones: list) -> None:
        mh = _mod("muestra_humana")
        assert len(conversaciones) == len(mh.CONVERSACIONES)
        for c, esperada in zip(conversaciones, mh.CONVERSACIONES):
            assert c["id"] == esperada["id"]
            assert [t["max"] for t in c["intercambios"]] == list(esperada["turnos"])
            for t in c["intercambios"]:
                assert t["shoko"] and isinstance(t["shoko"], str)
                assert t["proveedor"] in ("fake", "core")

    def test_markdown_con_intercambios_y_rubrica_vacia(self, conversaciones: list) -> None:
        mh = _mod("muestra_humana")
        texto = mh.render(conversaciones, "guion", "abc1234", None)
        assert "revisión humana" in texto and "**Esta rúbrica la rellenal usuario.**" in texto
        for c in conversaciones:
            assert f"## {c['id']} —" in texto
            for t in c["intercambios"]:
                assert t["max"] in texto and t["shoko"] in texto
        # Rúbrica sin puntuar: ninguna celda de la tabla trae número.
        filas = [l for l in texto.splitlines() if l.startswith("| M-")]
        assert len(filas) == len(conversaciones)
        for fila in filas:
            celdas = [c.strip() for c in fila.split("|")[3:-1]]
            assert celdas == [""] * len(celdas), fila
        assert re.search(r"\( \) suficiente", texto)

    def test_marca_rutas_locales_y_post_guard(self) -> None:
        mh = _mod("muestra_humana")
        muestra = [{"id": "M-X", "foco": "prueba", "intercambios": [
            {"max": "hola", "shoko": "respuesta", "proveedor": "core", "llm": False,
             "post_guard": True, "completa": False, "latencia_ms": 1}]}]
        texto = mh.render(muestra, "guion", "abc1234", None)
        assert "ruta local sin modelo" in texto and "post-guard aplicado" in texto
        assert "respuesta incompleta" in texto

    def test_encabezado_con_runtime(self, conversaciones: list) -> None:
        mh = _mod("muestra_humana")
        texto = mh.render(conversaciones, "real", "abc1234",
                          {"version": "0.32.5", "modelo": "qwen3.5:4b", "digest": "2a654d98e6fb" + "0" * 20, "num_ctx": 8192})
        assert "Ollama 0.32.5" in texto and "qwen3.5:4b" in texto and "num_ctx 8192" in texto


class TestModoRealSinRuntime:
    def test_no_arranca_nada(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mh = _mod("muestra_humana")
        monkeypatch.setattr(mh, "_ollama_escucha", lambda: False)
        assert mh.main(["--salida", str(tmp_path), "--modo", "real"]) == 2
        assert list(tmp_path.iterdir()) == []

    def test_guion_escribe_el_archivo(self, tmp_path: Path) -> None:
        mh = _mod("muestra_humana")
        assert mh.main(["--salida", str(tmp_path), "--modo", "guion"]) == 0
        archivos = list(tmp_path.glob("muestra_humana_guion_*.md"))
        assert len(archivos) == 1 and archivos[0].read_text(encoding="utf-8").startswith("# Muestra sintética")
