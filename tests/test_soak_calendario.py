"""Calendario anclado del soak: 1 inicial + 96 periódicas + 1 final = 98.

El soak certificante de 8 h produjo 99 filas: dos muestras del MISMO deadline
(t=24300.0 y t=24301.1). Causa: la condición de disparo
(`ahora >= inicio + periodo*idx`) y el conteo de vencidos
(`(ahora - inicio) // periodo`) eran expresiones DISTINTAS; con ruido de punto
flotante la primera era cierta mientras la segunda daba `vencidos = 0`, el
índice no avanzaba y el ciclo siguiente volvía a muestrear ese deadline.

`avance_calendario` deriva de UNA sola expresión el «¿toca?» y el «¿cuál?», de
modo que el índice SIEMPRE supera el deadline muestreado.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _harness():  # noqa: ANN202
    spec = importlib.util.spec_from_file_location(
        "soak_desktop_cal", REPO / "qa" / "soak_desktop.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SOAK = _harness()
PERIODO = 300.0
TOTAL = 28800.0


def _simular(
    instantes: list[float], idx_inicial: int = 1
) -> tuple[int, int, list[int]]:
    """Recorre el calendario con los instantes dados (segundos transcurridos)
    y devuelve (muestras_periodicas, perdidos, deadlines_muestreados).

    `idx_inicial` permite aislar un tramo (el soak real llega al deadline 81
    habiendo muestreado los 80 anteriores; empezar en 1 contaría esos 80 como
    perdidos, que es correcto pero irrelevante para el caso bajo prueba)."""
    idx = idx_inicial
    muestras = 0
    perdidos = 0
    deadlines: list[int] = []
    for t in instantes:
        muestrear, nuevo, faltan = SOAK.avance_calendario(t, PERIODO, idx)
        if muestrear:
            deadlines.append(nuevo - 1)
            muestras += 1
            perdidos += faltan
        idx = nuevo
    return muestras, perdidos, deadlines


class TestContratoDeMuestras:
    def test_ocho_horas_exactas_dan_96_periodicas(self) -> None:
        # Un ciclo cada segundo durante las 8 h: los 96 deadlines completos,
        # exactamente una vez cada uno.
        instantes = [float(s) for s in range(1, int(TOTAL) + 1)]
        muestras, perdidos, deadlines = _simular(instantes)
        assert muestras == 96
        assert perdidos == 0
        assert deadlines == list(range(1, 97))

    def test_total_del_contrato_es_98(self) -> None:
        # 1 inicial (fuera del calendario) + 96 periódicas + 1 final.
        instantes = [float(s) for s in range(1, int(TOTAL) + 1)]
        muestras, _perdidos, _d = _simular(instantes)
        assert 1 + muestras + 1 == 98


class TestSinDuplicados:
    def test_llegada_tardia_dentro_de_tolerancia_no_duplica(self) -> None:
        # El caso REAL del soak: el deadline 81 se muestreó a 24300.0 y el
        # ciclo siguiente llegó a 24301.1 (tarde, dentro de tolerancia).
        muestras, perdidos, deadlines = _simular(
            [24300.0, 24301.1, 24302.7], idx_inicial=81
        )
        assert muestras == 1
        assert deadlines == [81]
        assert perdidos == 0

    def test_ruido_de_punto_flotante_no_duplica(self) -> None:
        # Instante un pelo por DEBAJO del deadline exacto (24299.999...):
        # dispara por tolerancia y consume el deadline una sola vez.
        casi = 81 * PERIODO - 1e-9
        muestras, _p, deadlines = _simular(
            [casi, 81 * PERIODO, 24300.5], idx_inicial=81
        )
        assert muestras == 1
        assert deadlines == [81]

    def test_muchos_ciclos_en_el_mismo_deadline_muestrean_una_vez(self) -> None:
        instantes = [24300.0 + i * 0.05 for i in range(200)]
        muestras, _p, deadlines = _simular(instantes, idx_inicial=81)
        assert muestras == 1
        assert deadlines == [81]


class TestDeadlinesPerdidos:
    def test_un_bloqueo_que_salta_deadlines_los_cuenta_sin_duplicar(self) -> None:
        # Bloqueo entre el deadline 10 y el 14: se muestrea el 14 y se
        # reportan 3 perdidos (11, 12, 13); jamás se inventan muestras.
        muestras, perdidos, deadlines = _simular([3000.0, 4200.0], idx_inicial=10)
        assert deadlines == [10, 14]
        assert muestras == 2
        assert perdidos == 3

    def test_sin_bloqueos_no_hay_perdidos(self) -> None:
        instantes = [k * PERIODO + 0.4 for k in range(1, 97)]
        muestras, perdidos, deadlines = _simular(instantes)
        assert muestras == 96
        assert perdidos == 0
        assert deadlines == list(range(1, 97))


class TestPureza:
    def test_antes_del_primer_deadline_no_muestrea(self) -> None:
        assert SOAK.avance_calendario(0.0, PERIODO, 1) == (False, 1, 0)
        assert SOAK.avance_calendario(299.5, PERIODO, 1) == (False, 1, 0)

    def test_periodo_invalido_se_rechaza(self) -> None:
        import pytest

        with pytest.raises(ValueError):
            SOAK.avance_calendario(10.0, 0.0, 1)
