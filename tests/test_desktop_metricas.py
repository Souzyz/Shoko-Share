"""Métricas compartidas de la composición Desktop (D1). PURAS, sin Qt.

Una sola fuente para las cinco superficies: antes cada vista repetía sus
márgenes, su ancho de columna y su umbral de riel.
"""

from __future__ import annotations

import pytest

from asuna.interfaces.desktop.widgets import metricas

# Las tres resoluciones que se auditan.
COMPACTA = 900
MEDIA = 1366
AMPLIA = 1920


class TestRangos:
    @pytest.mark.parametrize(
        "ancho,esperado",
        [
            (900, "compacto"),
            (1024, "compacto"),
            (1199, "compacto"),
            (1200, "medio"),
            (1366, "medio"),
            (1499, "medio"),
            (1500, "amplio"),
            (1920, "amplio"),
            (2560, "amplio"),
        ],
    )
    def test_fronteras(self, ancho: int, esperado: str) -> None:
        assert metricas.rango(ancho) == esperado

    def test_las_tres_resoluciones_auditadas_caen_en_rangos_distintos(self) -> None:
        rangos = {metricas.rango(a) for a in (COMPACTA, MEDIA, AMPLIA)}
        assert rangos == {"compacto", "medio", "amplio"}

    def test_el_riel_se_pliega_solo_en_compacto(self) -> None:
        assert metricas.riel_colapsado(COMPACTA) is True
        assert metricas.riel_colapsado(MEDIA) is False
        assert metricas.riel_colapsado(AMPLIA) is False
        assert metricas.ancho_riel(COMPACTA) == metricas.RIEL_ICONOS
        assert metricas.ancho_riel(MEDIA) == metricas.RIEL_EXPANDIDO


class TestMargenesYRitmo:
    def test_crecen_con_el_ancho(self) -> None:
        for fn in (
            metricas.margen_lateral, metricas.margen_superior,
            metricas.margen_inferior, metricas.espacio_columna,
        ):
            assert fn(COMPACTA) <= fn(MEDIA) <= fn(AMPLIA)
            assert fn(COMPACTA) > 0

    def test_compacto_no_es_una_vista_degradada(self) -> None:
        # A 900 sigue habiendo aire suficiente para respirar.
        assert metricas.margen_lateral(COMPACTA) >= 16
        assert metricas.margen_superior(COMPACTA) >= 24
        assert metricas.espacio_columna(COMPACTA) >= 10

    def test_relleno_de_tarjeta_crece_con_el_ancho(self) -> None:
        for indice in (0, 1):
            assert (
                metricas.relleno_tarjeta(COMPACTA)[indice]
                <= metricas.relleno_tarjeta(MEDIA)[indice]
                <= metricas.relleno_tarjeta(AMPLIA)[indice]
            )


class TestAnchos:
    def test_columna_en_las_tres_resoluciones(self) -> None:
        # 900 − 64 (riel) − 2×24 = 788: cabe entero, sin llegar al máximo.
        assert metricas.ancho_columna(COMPACTA) == 788
        # 1366 y 1920 llegan al máximo de lectura.
        assert metricas.ancho_columna(MEDIA) == metricas.COLUMNA_MAX
        assert metricas.ancho_columna(AMPLIA) == metricas.COLUMNA_MAX

    def test_la_columna_nunca_excede_el_maximo_de_lectura(self) -> None:
        for ancho in range(600, 3200, 37):
            assert metricas.ancho_columna(ancho) <= metricas.COLUMNA_MAX
            assert metricas.ancho_columna(ancho) >= metricas.ANCHO_MINIMO_COLUMNA

    def test_la_columna_cabe_en_la_ventana(self) -> None:
        # Nunca pide más de lo que hay: cero scroll horizontal por diseño.
        for ancho in (600, 900, 1024, 1200, 1366, 1500, 1920):
            usado = (
                metricas.ancho_columna(ancho)
                + metricas.ancho_riel(ancho)
                + 2 * metricas.margen_lateral(ancho)
            )
            assert usado <= max(ancho, metricas.ANCHO_MINIMO_COLUMNA + 200)

    def test_confirmacion_acotada(self) -> None:
        for ancho in (900, 1366, 1920):
            confirmacion = metricas.ancho_confirmacion(ancho)
            assert confirmacion <= metricas.CONFIRMACION_MAX
            assert confirmacion <= metricas.ancho_columna(ancho) - 32


class TestObjetivos:
    def test_valores_vinculantes(self) -> None:
        assert metricas.OBJETIVO_MINIMO == 32
        assert metricas.ALTURA_PRIMARIA >= 36

    def test_sin_reloj_ni_qt(self) -> None:
        from pathlib import Path

        fuente = Path(
            "src/asuna/interfaces/desktop/widgets/metricas.py"
        ).read_text(encoding="utf-8")
        assert "PySide6" not in fuente
        assert "datetime" not in fuente
