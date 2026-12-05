"""Aritmética del selector de fechas (selector, commit II).

Todo PURO: sin Qt y sin reloj propio — el «hoy» se inyecta siempre, como
exige el diseño (la vista jamás consulta el reloj del sistema).
"""

from __future__ import annotations

from datetime import date

import pytest

from asuna.interfaces.desktop.widgets.fechas import (
    ACCESOS_RAPIDOS,
    DIAS_SEMANA,
    DIAS_SEMANA_COMPLETOS,
    acceso_en_una_semana,
    acceso_fin_de_semana,
    acceso_hoy,
    acceso_manana,
    dias_del_mes,
    dias_humanos,
    fecha_humana,
    fecha_relativa,
    mes_anterior,
    mes_siguiente,
    mover_foco,
    rejilla_mensual,
    titulo_mes,
)

HOY = date(2026, 8, 6)  # jueves


class TestNavegacionDeMeses:
    def test_avance_y_retroceso_simple(self) -> None:
        assert mes_siguiente(2026, 8) == (2026, 9)
        assert mes_anterior(2026, 8) == (2026, 7)

    def test_cambio_de_ano_en_ambos_sentidos(self) -> None:
        assert mes_siguiente(2026, 12) == (2027, 1)
        assert mes_anterior(2026, 1) == (2025, 12)

    def test_titulo_en_espanol_propio(self) -> None:
        assert titulo_mes(2026, 8) == "agosto 2026"
        assert titulo_mes(2027, 1) == "enero 2027"
        assert titulo_mes(2026, 12) == "diciembre 2026"


class TestFebreroYDiasDelMes:
    @pytest.mark.parametrize(
        "ano,esperado",
        [
            (2024, 29),  # bisiesto
            (2026, 28),  # común
            (2000, 29),  # bisiesto secular (divisible por 400)
            (1900, 28),  # NO bisiesto (divisible por 100, no por 400)
            (2028, 29),
        ],
    )
    def test_febrero_bisiesto(self, ano: int, esperado: int) -> None:
        assert dias_del_mes(ano, 2) == esperado

    def test_meses_de_30_y_31(self) -> None:
        assert dias_del_mes(2026, 4) == 30
        assert dias_del_mes(2026, 1) == 31
        assert dias_del_mes(2026, 12) == 31


class TestRejilla:
    def test_forma_6x7_y_empieza_en_lunes(self) -> None:
        celdas = rejilla_mensual(2026, 8, hoy=HOY)
        assert len(celdas) == 42
        assert celdas[0].fecha.weekday() == 0          # lunes
        assert DIAS_SEMANA == ("L", "M", "X", "J", "V", "S", "D")

    def test_marca_dias_del_mes_y_relleno(self) -> None:
        celdas = rejilla_mensual(2026, 8, hoy=HOY)
        propios = [c for c in celdas if c.del_mes]
        assert len(propios) == 31                       # agosto
        assert propios[0].fecha == date(2026, 8, 1)
        assert propios[-1].fecha == date(2026, 8, 31)
        # El relleno pertenece a julio y septiembre.
        rellenos = {c.fecha.month for c in celdas if not c.del_mes}
        assert rellenos <= {7, 9}

    def test_febrero_bisiesto_en_la_rejilla(self) -> None:
        celdas = rejilla_mensual(2024, 2, hoy=date(2024, 2, 1))
        propios = [c for c in celdas if c.del_mes]
        assert len(propios) == 29
        assert propios[-1].fecha == date(2024, 2, 29)

    def test_hoy_y_pasado_se_marcan_desde_el_hoy_inyectado(self) -> None:
        celdas = rejilla_mensual(2026, 8, hoy=HOY)
        hoy_celda = next(c for c in celdas if c.fecha == HOY)
        ayer = next(c for c in celdas if c.fecha == date(2026, 8, 5))
        manana = next(c for c in celdas if c.fecha == date(2026, 8, 7))
        assert hoy_celda.es_hoy and not hoy_celda.pasado
        assert ayer.pasado and ayer.seleccionable is False
        assert not manana.pasado and manana.seleccionable is True

    def test_hoy_es_seleccionable(self) -> None:
        celdas = rejilla_mensual(2026, 8, hoy=HOY)
        assert next(c for c in celdas if c.es_hoy).seleccionable is True

    def test_otro_hoy_cambia_lo_que_es_pasado(self) -> None:
        # Nada se decide con el reloj del sistema: cambiar el «hoy» inyectado
        # cambia por completo qué días son pasados.
        celdas = rejilla_mensual(2026, 8, hoy=date(2026, 8, 20))
        assert next(c for c in celdas if c.fecha == HOY).pasado is True


class TestContextoDegradado:
    def test_sin_hoy_nada_es_hoy_ni_pasado(self) -> None:
        # §A7: con el contexto vencido y su refresco fallido, las ayudas se
        # vuelven neutras; no se supone una fecha para deshabilitar días.
        celdas = rejilla_mensual(2026, 8, hoy=None)
        assert len(celdas) == 42
        assert not any(c.es_hoy for c in celdas)
        assert not any(c.pasado for c in celdas)
        assert all(c.seleccionable for c in celdas)

    def test_sin_hoy_los_nombres_no_afirman_nada(self) -> None:
        celdas = rejilla_mensual(2026, 8, hoy=None)
        celda = next(c for c in celdas if c.fecha == date(2026, 8, 1))
        assert celda.nombre_accesible() == "sábado 1 de agosto de 2026"

    def test_la_seleccion_sigue_funcionando_sin_hoy(self) -> None:
        celdas = rejilla_mensual(2026, 8, hoy=None, seleccion=date(2026, 8, 13))
        assert any(c.fecha == date(2026, 8, 13) for c in celdas)


class TestLenguajeDelResumen:
    def test_fecha_relativa_con_hoy(self) -> None:
        assert fecha_relativa(HOY, HOY) == "hoy"
        assert fecha_relativa(date(2026, 8, 7), HOY) == "mañana"
        assert fecha_relativa(date(2026, 8, 13), HOY) == "el jueves 13 de agosto"

    def test_fecha_relativa_sin_hoy_no_afirma_proximidad(self) -> None:
        assert fecha_relativa(HOY, None) == "el jueves 6 de agosto"

    def test_dias_humanos(self) -> None:
        assert dias_humanos(()) == ""
        assert dias_humanos((0,)) == "los lunes"
        assert dias_humanos((0, 3)) == "los lunes y jueves"
        assert dias_humanos((5, 6)) == "los sábados y domingos"
        assert dias_humanos((0, 3, 6)) == "los lunes, jueves y domingos"

    def test_dias_humanos_ordena_y_no_repite(self) -> None:
        assert dias_humanos((3, 0, 3)) == "los lunes y jueves"


class TestNombresAccesibles:
    def test_dia_normal(self) -> None:
        celdas = rejilla_mensual(2026, 8, hoy=HOY)
        celda = next(c for c in celdas if c.fecha == date(2026, 8, 13))
        assert celda.nombre_accesible() == "jueves 13 de agosto de 2026"

    def test_hoy_y_pasado_lo_dicen(self) -> None:
        celdas = rejilla_mensual(2026, 8, hoy=HOY)
        hoy_celda = next(c for c in celdas if c.es_hoy)
        pasado = next(c for c in celdas if c.fecha == date(2026, 8, 1))
        assert hoy_celda.nombre_accesible().endswith(", hoy")
        assert pasado.nombre_accesible().endswith(", ya pasó")

    def test_dias_de_la_semana_completos(self) -> None:
        assert DIAS_SEMANA_COMPLETOS[0] == "lunes"
        assert DIAS_SEMANA_COMPLETOS[6] == "domingo"

    def test_fecha_humana(self) -> None:
        assert fecha_humana(date(2026, 8, 6)) == "jueves 6 de agosto"
        assert fecha_humana(date(2026, 1, 1)) == "jueves 1 de enero"


class TestTeclado:
    def test_flechas(self) -> None:
        assert mover_foco(HOY, "izquierda") == date(2026, 8, 5)
        assert mover_foco(HOY, "derecha") == date(2026, 8, 7)
        assert mover_foco(HOY, "arriba") == date(2026, 7, 30)
        assert mover_foco(HOY, "abajo") == date(2026, 8, 13)

    def test_inicio_y_fin_de_mes(self) -> None:
        assert mover_foco(HOY, "inicio") == date(2026, 8, 1)
        assert mover_foco(HOY, "fin") == date(2026, 8, 31)
        assert mover_foco(date(2024, 2, 10), "fin") == date(2024, 2, 29)

    def test_cambio_de_mes_ajusta_dias_inexistentes(self) -> None:
        # 31 de enero → febrero no tiene 31: cae al último día real.
        assert mover_foco(date(2026, 1, 31), "mes_siguiente") == date(2026, 2, 28)
        assert mover_foco(date(2024, 1, 31), "mes_siguiente") == date(2024, 2, 29)
        assert mover_foco(date(2026, 3, 31), "mes_anterior") == date(2026, 2, 28)

    def test_cambio_de_mes_cruza_el_ano(self) -> None:
        assert mover_foco(date(2026, 12, 15), "mes_siguiente") == date(2027, 1, 15)
        assert mover_foco(date(2026, 1, 15), "mes_anterior") == date(2025, 12, 15)

    def test_flechas_cruzan_mes_y_ano(self) -> None:
        assert mover_foco(date(2026, 12, 31), "derecha") == date(2027, 1, 1)
        assert mover_foco(date(2026, 1, 1), "izquierda") == date(2025, 12, 31)

    def test_tecla_desconocida_no_mueve(self) -> None:
        assert mover_foco(HOY, "loquesea") == HOY


class TestAccesosRapidos:
    def test_hoy_y_manana(self) -> None:
        assert acceso_hoy(HOY) == HOY
        assert acceso_manana(HOY) == date(2026, 8, 7)

    def test_en_una_semana(self) -> None:
        assert acceso_en_una_semana(HOY) == date(2026, 8, 13)

    @pytest.mark.parametrize(
        "hoy,esperado",
        [
            (date(2026, 8, 3), date(2026, 8, 8)),   # lunes  → sábado 8
            (date(2026, 8, 6), date(2026, 8, 8)),   # jueves → sábado 8
            (date(2026, 8, 7), date(2026, 8, 8)),   # viernes→ sábado 8
        ],
    )
    def test_fin_de_semana_entre_semana_es_el_proximo_sabado(
        self, hoy: date, esperado: date
    ) -> None:
        assert acceso_fin_de_semana(hoy) == esperado

    def test_si_hoy_es_sabado_usa_el_sabado_en_curso(self) -> None:
        sabado = date(2026, 8, 8)
        assert sabado.weekday() == 5
        assert acceso_fin_de_semana(sabado) == sabado

    def test_si_hoy_es_domingo_usa_el_domingo_en_curso(self) -> None:
        # Regla acordada: dentro del fin de semana en curso se usa el día
        # futuro más próximo todavía posible (hoy), no el sábado siguiente.
        domingo = date(2026, 8, 9)
        assert domingo.weekday() == 6
        assert acceso_fin_de_semana(domingo) == domingo

    def test_ningun_acceso_devuelve_una_fecha_pasada(self) -> None:
        for hoy in (date(2026, 8, d) for d in range(1, 32)):
            for _clave, _etiqueta, resolver in ACCESOS_RAPIDOS:
                assert resolver(hoy) >= hoy

    def test_catalogo_de_accesos(self) -> None:
        claves = [clave for clave, _e, _r in ACCESOS_RAPIDOS]
        assert claves == ["hoy", "manana", "fin_de_semana", "una_semana"]
        etiquetas = [etiqueta for _c, etiqueta, _r in ACCESOS_RAPIDOS]
        assert etiquetas == [
            "Hoy", "Mañana", "Este fin de semana", "En una semana"
        ]


class TestSinRelojPropio:
    def test_el_modulo_no_consulta_el_reloj_del_sistema(self) -> None:
        from pathlib import Path

        fuente = Path(
            "src/asuna/interfaces/desktop/widgets/fechas.py"
        ).read_text(encoding="utf-8")
        assert "date.today()" not in fuente
        assert "datetime.now" not in fuente
        assert "import time" not in fuente
