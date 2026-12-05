"""PV-3 (consolidación pre-voz): el benchmark NO certificante de paginación
corre de punta a punta a escala pequeña (pila real con datos ficticios en
base temporal), sus criterios se cumplen, y ninguna medición registra
contenido. Los criterios son puros y se prueban por separado."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

REPO = Path(__file__).resolve().parent.parent


def _cargar(nombre: str, relativo: str):  # noqa: ANN202
    """Carga un módulo de `qa/` por ruta, registrándolo en `sys.modules` ANTES
    de ejecutarlo (sus dataclasses resuelven anotaciones por ahí)."""
    import sys

    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / relativo)
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def _benchmark():  # noqa: ANN202
    _cargar("qa.soak_desktop", "qa/soak_desktop.py")
    return _cargar("benchmark_paginacion_pv", "qa/benchmark_paginacion.py")


# 150 filas = 3 páginas completas: cada «Cargar más» trae exactamente 50.
PARAMETROS_CHICOS = {
    "memoria": 150, "recordatorios": 150, "paginas": 2, "ciclos": 3, "renders": 12,
}


class TestCriteriosPuros:
    def test_cargar_mas_debe_ser_plano_y_acotado(self) -> None:
        b = _benchmark()

        def resultado(por_pagina: list[int]) -> dict:
            grande = {
                "tamano_pagina": 50,
                "primera_pagina": {"widgets_incorporados": 267, "filas_a_la_vista": 50,
                                   "ms_hasta_primera_pagina": 1.0},
                "navegacion": {"detalle": [{
                    "filas_devueltas_por_la_fachada": 50, "consultas": 1,
                    "filas_a_la_vista": 50, "widgets_vivos": 267,
                    "widgets_vivos_tras_segundo_flush": 267,
                }]},
                "cargar_mas": {"detalle": [
                    {"filas_nuevas": 50, "widgets_incorporados": w, "latencia_ms": 1.0,
                     "layout_ms": 1.0, "total_ms": 2.0}
                    for w in por_pagina
                ]},
            }
            chica = {"primera_pagina": {"widgets_incorporados": 267, "filas_a_la_vista": 50,
                                        "ms_hasta_primera_pagina": 1.0}}
            consultas = {"primera_ms": 3.0, "intermedia_ms": 3.0, "ultima_ms": 3.0}
            vista = {"por_paridad": [{"max_ultimo_tercio": 30, "min_ultimo_tercio": 30}]}
            return {
                "memoria": {"grande": grande, "chica": chica, "consultas": consultas},
                "recordatorios": {"grande": grande, "chica": chica, "consultas": consultas},
                "conversacion": vista, "estado": vista,
            }

        plano = b.criterios(resultado([260, 262, 261]))
        assert plano["memoria:cargar_mas_incorpora_solo_la_pagina"]["cumple"]
        creciente = b.criterios(resultado([795, 1317, 1840]))  # lo medido sobre PV-2
        assert not creciente["memoria:cargar_mas_incorpora_solo_la_pagina"]["cumple"]
        assert all(v["cumple"] for k, v in plano.items())

    def test_percentiles_y_sin_contenido(self) -> None:
        b = _benchmark()
        assert b._estadisticas([1.0, 2.0, 3.0, 4.0])["p50_ms"] == 2.5
        assert b._sin_contenido("solo conteos y tiempos")
        assert not b._sin_contenido(f"x {b.MARCA_MEMORIA} 3")


class TestDePuntaAPunta:
    @pytest.mark.asyncio
    async def test_escala_chica_cumple_criterios_y_no_registra_contenido(
        self, tmp_path, qtbot,  # noqa: ANN001
    ) -> None:
        b = _benchmark()
        resultado = await b.ejecutar(dict(PARAMETROS_CHICOS))
        b.escribir(tmp_path, resultado)
        texto = (tmp_path / "benchmark_paginacion.json").read_text(encoding="utf-8")
        assert b.MARCA_MEMORIA not in texto and b.MARCA_RECORDATORIO not in texto
        informe = (tmp_path / "BENCHMARK_PAGINACION.md").read_text(encoding="utf-8")
        assert "NO CERTIFICANTE" in informe
        crit = json.loads(texto)["criterios"]
        fallidos = [k for k, v in crit.items() if not v["cumple"]]
        assert fallidos == [], {k: crit[k] for k in fallidos}
        for superficie in ("memoria", "recordatorios"):
            g = resultado[superficie]["grande"]
            assert g["primera_pagina"]["filas_a_la_vista"] == 50
            assert g["primera_pagina"]["consultas"] == 1
            assert g["cargar_mas"]["paginas"] == 2
            assert all(c["filas_nuevas"] == 50 for c in g["cargar_mas"]["detalle"])
            assert resultado[superficie]["consultas"]["paginas"] == 3
