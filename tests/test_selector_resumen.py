"""Resumen vivo del editor (selector IV). PURO.

Regla vinculante §3.6: antes de confirmar nada se afirma que quedó agendado.
Y §A7: sin «hoy» conocido no se afirma proximidad.
"""

from __future__ import annotations

from datetime import date, time

import pytest

from asuna.interfaces.desktop.widgets.resumen import (
    FALTA_DIAS,
    FALTA_DIA_MES,
    FALTA_FECHA,
    FALTA_FECHA_Y_HORA,
    FALTA_HORA,
    FALTA_INTERVALO,
    resumen_borrador,
)

HOY = date(2026, 8, 6)      # jueves
NOCHE = time(19, 30)


class TestUnaVez:
    def test_fecha_y_hora_completas(self) -> None:
        assert resumen_borrador(
            "once", fecha=date(2026, 8, 13), hora=NOCHE, hoy=HOY
        ) == "Quedaría para el jueves 13 de agosto a las 7:30 de la noche."

    def test_hoy_y_manana_con_contexto(self) -> None:
        assert resumen_borrador("once", fecha=HOY, hora=NOCHE, hoy=HOY) == (
            "Quedaría para hoy a las 7:30 de la noche."
        )
        assert resumen_borrador(
            "once", fecha=date(2026, 8, 7), hora=NOCHE, hoy=HOY
        ) == "Quedaría para mañana a las 7:30 de la noche."

    def test_sin_contexto_no_afirma_proximidad(self) -> None:
        # A7: la misma fecha, sin «hoy», se dice completa; nunca «hoy».
        texto = resumen_borrador("once", fecha=HOY, hora=NOCHE, hoy=None)
        assert texto == "Quedaría para el jueves 6 de agosto a las 7:30 de la noche."
        assert "hoy" not in texto
        assert "mañana" not in texto

    def test_faltantes(self) -> None:
        assert resumen_borrador("once") == FALTA_FECHA_Y_HORA
        assert resumen_borrador("once", fecha=HOY, hoy=HOY) == FALTA_HORA
        assert resumen_borrador("once", hora=NOCHE, hoy=HOY) == FALTA_FECHA


class TestRecurrentes:
    def test_cada_dia(self) -> None:
        assert resumen_borrador("daily", hora=NOCHE) == (
            "Se repetiría todos los días a las 7:30 de la noche."
        )
        assert resumen_borrador("daily") == FALTA_HORA

    def test_cada_semana(self) -> None:
        assert resumen_borrador("weekly", dias_semana=(0, 3), hora=NOCHE) == (
            "Se repetiría los lunes y jueves a las 7:30 de la noche."
        )
        assert resumen_borrador("weekly", dias_semana=(5,), hora=NOCHE) == (
            "Se repetiría los sábados a las 7:30 de la noche."
        )
        assert resumen_borrador(
            "weekly", dias_semana=(0, 3, 6), hora=NOCHE
        ) == "Se repetiría los lunes, jueves y domingos a las 7:30 de la noche."

    def test_cada_semana_faltantes(self) -> None:
        assert resumen_borrador("weekly", hora=NOCHE) == FALTA_DIAS
        assert resumen_borrador("weekly", dias_semana=(0,)) == FALTA_HORA

    def test_cada_mes(self) -> None:
        assert resumen_borrador("monthly", dia_mes=15, hora=NOCHE) == (
            "Se repetiría el día 15 de cada mes a las 7:30 de la noche."
        )
        assert resumen_borrador("monthly", hora=NOCHE) == FALTA_DIA_MES
        assert resumen_borrador("monthly", dia_mes=31) == FALTA_HORA

    def test_por_intervalo(self) -> None:
        assert resumen_borrador("interval", intervalo_min=90) == (
            "Se repetiría cada 90 minutos."
        )
        assert resumen_borrador("interval", intervalo_min=37) == (
            "Se repetiría cada 37 minutos."
        )
        assert resumen_borrador("interval") == FALTA_INTERVALO

    def test_los_recurrentes_no_llevan_fecha_de_inicio(self) -> None:
        # El núcleo calcula la primera ocurrencia: la vista no la promete.
        for kind in ("daily", "weekly", "monthly", "interval"):
            texto = resumen_borrador(
                kind, fecha=HOY, hora=NOCHE, dias_semana=(0,), dia_mes=15,
                intervalo_min=90, hoy=HOY,
            )
            assert "empezando" not in texto
            assert "primera vez" not in texto.lower()
            assert "6 de agosto" not in texto


class TestLenguajeHonesto:
    @pytest.mark.parametrize(
        "kind,extra",
        [
            ("once", {"fecha": HOY, "hora": NOCHE}),
            ("daily", {"hora": NOCHE}),
            ("weekly", {"dias_semana": (0, 3), "hora": NOCHE}),
            ("monthly", {"dia_mes": 15, "hora": NOCHE}),
            ("interval", {"intervalo_min": 90}),
        ],
    )
    def test_nunca_promete_ejecucion(self, kind: str, extra: dict) -> None:
        texto = resumen_borrador(kind, hoy=HOY, **extra)
        for prohibida in (
            "Te aviso", "te aviso", "avisaré", "Listo", "quedó", "agendado",
        ):
            assert prohibida not in texto
        assert texto.startswith(("Quedaría", "Se repetiría"))

    def test_el_resumen_jamas_incluye_el_contenido(self) -> None:
        # La función ni siquiera recibe el contenido: no puede filtrarlo.
        import inspect

        firma = inspect.signature(resumen_borrador)
        assert "contenido" not in firma.parameters
