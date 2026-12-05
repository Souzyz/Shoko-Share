"""Aritmética del selector de hora, día del mes e intervalo (selector III).

Todo PURO: sin Qt y sin reloj propio. El foco de estas pruebas es la garantía
vinculante de EXACTITUD (§3.5 y A8): un valor existente fuera de la cuadrícula
se muestra como valor propio y jamás desplaza los pasos principales.
"""

from __future__ import annotations

from datetime import time

import pytest

from asuna.interfaces.desktop.widgets.horarios import (
    AVISO_DIA_AJUSTABLE,
    FRANJAS,
    INTERVALOS_FRECUENTES,
    VISIBLES_DIA_MES,
    OpcionHora,
    ajustar_hora,
    ajustar_intervalo,
    aviso_dia_mes,
    cuarto_anterior,
    cuarto_siguiente,
    dia_mes_anterior,
    dia_mes_humano,
    dia_mes_siguiente,
    es_cuarto,
    franja_de,
    hora_corta,
    hora_humana,
    intervalo_humano,
    opciones_dia_mes,
    opciones_intervalo,
    rueda_horas,
    ventana_dias_mes,
)


def _valores(opciones: tuple[OpcionHora, ...]) -> list[time]:
    return [o.valor for o in opciones]


class TestFranjasYLenguaje:
    @pytest.mark.parametrize(
        "valor,franja",
        [
            (time(0, 0), "madrugada"),
            (time(5, 59), "madrugada"),
            (time(6, 0), "mañana"),
            (time(11, 59), "mañana"),
            (time(12, 0), "tarde"),
            (time(18, 59), "tarde"),
            (time(19, 0), "noche"),
            (time(23, 59), "noche"),
        ],
    )
    def test_frontera_de_las_franjas(self, valor: time, franja: str) -> None:
        assert franja_de(valor) == franja

    def test_hora_humana_como_la_diria_max(self) -> None:
        # El diseño escribe «7:30 de la noche» para las 19:30.
        assert hora_humana(time(19, 30)) == "7:30 de la noche"
        assert hora_humana(time(7, 37)) == "7:37 de la mañana"
        assert hora_humana(time(0, 5)) == "12:05 de la madrugada"
        assert hora_humana(time(12, 0)) == "12:00 de la tarde"

    def test_hora_corta_sin_ambiguedad(self) -> None:
        assert hora_corta(time(7, 5)) == "07:05"
        assert hora_corta(time(23, 45)) == "23:45"

    def test_los_chips_de_franja_caen_en_su_propia_franja(self) -> None:
        for _clave, etiqueta, hora in FRANJAS:
            assert franja_de(hora) == etiqueta.lower()

    def test_es_cuarto(self) -> None:
        assert es_cuarto(time(7, 30)) is True
        assert es_cuarto(time(7, 37)) is False
        assert es_cuarto(time(7, 30, 20)) is False  # con segundos: NO es cuarto


class TestRuedaDeHoras:
    def test_valor_en_la_cuadricula_no_agrega_nada(self) -> None:
        opciones = rueda_horas(time(7, 30))
        assert _valores(opciones) == [
            time(7, 0), time(7, 15), time(7, 30), time(7, 45), time(8, 0)
        ]
        assert [o.actual for o in opciones] == [False, False, True, False, False]
        assert not any(o.propia for o in opciones)

    def test_valor_exacto_fuera_de_la_cuadricula_se_intercala(self) -> None:
        # A8: 07:15 · 07:30 · [07:37] · 07:45 · 08:00
        opciones = rueda_horas(time(7, 37))
        assert _valores(opciones) == [
            time(7, 0), time(7, 15), time(7, 30), time(7, 37),
            time(7, 45), time(8, 0),
        ]
        propia = [o for o in opciones if o.propia]
        assert len(propia) == 1
        assert propia[0].valor == time(7, 37)
        assert propia[0].actual is True

    def test_no_desplaza_la_cuadricula(self) -> None:
        # La prohibición explícita de A8: nada de 07:22 / 07:52.
        cuartos = [o.valor for o in rueda_horas(time(7, 37)) if not o.propia]
        assert cuartos == [
            time(7, 0), time(7, 15), time(7, 30), time(7, 45), time(8, 0)
        ]
        assert time(7, 22) not in cuartos
        assert time(7, 52) not in cuartos

    @pytest.mark.parametrize(
        "valor", [time(7, 1), time(7, 14), time(7, 16), time(7, 44), time(7, 59)]
    )
    def test_cualquier_minuto_no_multiplo_de_15_conserva_su_valor(
        self, valor: time
    ) -> None:
        opciones = rueda_horas(valor)
        actual = [o for o in opciones if o.actual]
        assert len(actual) == 1
        assert actual[0].valor == valor          # EXACTO, sin redondeo
        assert actual[0].propia is True
        # Y los pasos principales siguen siendo cuartos.
        for opcion in opciones:
            if not opcion.propia:
                assert opcion.valor.minute % 15 == 0

    def test_hora_con_segundos_se_conserva(self) -> None:
        valor = time(7, 30, 20)
        opciones = rueda_horas(valor)
        actual = [o for o in opciones if o.actual]
        assert actual[0].valor == valor          # los segundos sobreviven
        assert actual[0].propia is True
        assert time(7, 30) in _valores(opciones)  # y su cuarto sigue estando

    def test_la_ventana_se_desplaza_en_los_bordes_del_dia(self) -> None:
        temprano = rueda_horas(time(0, 0))
        assert _valores(temprano) == [
            time(0, 0), time(0, 15), time(0, 30), time(0, 45), time(1, 0)
        ]
        tarde = rueda_horas(time(23, 45))
        assert _valores(tarde) == [
            time(22, 45), time(23, 0), time(23, 15), time(23, 30), time(23, 45)
        ]

    def test_ultimo_minuto_del_dia_conserva_su_valor(self) -> None:
        opciones = rueda_horas(time(23, 59))
        assert time(23, 59) in _valores(opciones)
        assert [o for o in opciones if o.actual][0].valor == time(23, 59)

    def test_sin_hora_la_rueda_esta_vacia(self) -> None:
        # Sin valor no se inventa un «ahora»: la rueda no existe todavía.
        assert rueda_horas(None) == ()

    def test_nombres_accesibles(self) -> None:
        opciones = rueda_horas(time(7, 37))
        actual = [o for o in opciones if o.actual][0]
        otro = [o for o in opciones if o.valor == time(8, 0)][0]
        assert actual.nombre_accesible() == "7:37 de la mañana, hora actual"
        assert otro.nombre_accesible() == "8:00 de la mañana"
        assert actual.etiqueta() == "07:37"

    def test_ventana_configurable(self) -> None:
        assert len(rueda_horas(time(7, 30), a_cada_lado=1)) == 3
        assert len(rueda_horas(time(7, 37), a_cada_lado=1)) == 4


class TestPasosYAjusteFino:
    def test_cuartos_desde_un_valor_en_la_cuadricula(self) -> None:
        assert cuarto_anterior(time(7, 30)) == time(7, 15)
        assert cuarto_siguiente(time(7, 30)) == time(7, 45)

    def test_cuartos_desde_un_valor_intermedio(self) -> None:
        # Movimiento EXPLÍCITO del usuario: no es un redondeo silencioso.
        assert cuarto_anterior(time(7, 37)) == time(7, 30)
        assert cuarto_siguiente(time(7, 37)) == time(7, 45)

    def test_los_cuartos_no_se_salen_del_dia(self) -> None:
        assert cuarto_anterior(time(0, 0)) == time(0, 0)
        assert cuarto_anterior(time(0, 7)) == time(0, 0)
        assert cuarto_siguiente(time(23, 45)) == time(23, 45)
        assert cuarto_siguiente(time(23, 50)) == time(23, 45)

    def test_ajuste_fino(self) -> None:
        assert ajustar_hora(time(7, 37), 5) == time(7, 42)
        assert ajustar_hora(time(7, 37), -5) == time(7, 32)
        assert ajustar_hora(time(7, 58), 5) == time(8, 3)

    def test_el_ajuste_no_envuelve_el_dia(self) -> None:
        # El día lo decide el calendario, no la rueda.
        assert ajustar_hora(time(23, 59), 5) == time(23, 59)
        assert ajustar_hora(time(0, 0), -5) == time(0, 0)
        assert ajustar_hora(time(0, 2), -5) == time(0, 0)


class TestDiaDelMes:
    def test_muestra_los_31_dias(self) -> None:
        opciones = opciones_dia_mes(15)
        assert [o.numero for o in opciones] == list(range(1, 32))
        assert [o for o in opciones if o.actual][0].numero == 15

    def test_29_30_y_31_son_seleccionables(self) -> None:
        opciones = {o.numero: o for o in opciones_dia_mes(31)}
        for dia in (29, 30, 31):
            assert opciones[dia].ajustable is True
        assert opciones[31].actual is True
        assert opciones[28].ajustable is False

    def test_nombres_accesibles_honestos(self) -> None:
        opciones = {o.numero: o for o in opciones_dia_mes(None)}
        assert opciones[15].nombre_accesible() == "día 15"
        assert (
            opciones[31].nombre_accesible()
            == "día 31, puede ajustarse en meses más cortos"
        )
        assert (
            opciones[29].nombre_accesible()
            == "día 29, puede ajustarse en meses más cortos"
        )

    @pytest.mark.parametrize("dia", [29, 30, 31])
    def test_el_aviso_aparece_solo_con_dia_ajustable(self, dia: int) -> None:
        assert aviso_dia_mes(dia) == AVISO_DIA_AJUSTABLE

    @pytest.mark.parametrize("dia", [1, 15, 28, None])
    def test_sin_dia_ajustable_no_hay_aviso(self, dia: int | None) -> None:
        assert aviso_dia_mes(dia) is None

    def test_el_aviso_no_promete_ejecucion(self) -> None:
        # A4: fuera el lenguaje de ejecución antes de confirmar.
        assert "quedaría" in AVISO_DIA_AJUSTABLE
        assert "avisar" not in AVISO_DIA_AJUSTABLE
        assert "aviso el" not in AVISO_DIA_AJUSTABLE
        assert AVISO_DIA_AJUSTABLE == (
            "En los meses más cortos, quedaría para el último día."
        )

    def test_dia_mes_humano(self) -> None:
        assert dia_mes_humano(15) == "el día 15 de cada mes"


class TestVentanaDeDiasDelMes:
    def test_siete_valores_centrados(self) -> None:
        assert [o.numero for o in ventana_dias_mes(15)] == [
            12, 13, 14, 15, 16, 17, 18
        ]
        assert [o for o in ventana_dias_mes(15) if o.actual][0].numero == 15

    def test_se_desplaza_en_los_extremos_conservando_el_tamano(self) -> None:
        assert [o.numero for o in ventana_dias_mes(1)] == [1, 2, 3, 4, 5, 6, 7]
        assert [o.numero for o in ventana_dias_mes(2)] == [1, 2, 3, 4, 5, 6, 7]
        assert [o.numero for o in ventana_dias_mes(31)] == [
            25, 26, 27, 28, 29, 30, 31
        ]
        assert [o.numero for o in ventana_dias_mes(30)] == [
            25, 26, 27, 28, 29, 30, 31
        ]

    def test_siempre_el_mismo_numero_de_valores(self) -> None:
        for dia in range(1, 32):
            assert len(ventana_dias_mes(dia)) == VISIBLES_DIA_MES

    def test_sin_valor_arranca_al_principio_sin_seleccion(self) -> None:
        ventana = ventana_dias_mes(None)
        assert [o.numero for o in ventana] == [1, 2, 3, 4, 5, 6, 7]
        assert not any(o.actual for o in ventana)

    def test_todos_los_dias_siguen_disponibles(self) -> None:
        # A1 intacto: la rueda no recorta el catálogo, solo lo pagina.
        vistos: set[int] = set()
        for dia in range(1, 32):
            vistos.update(o.numero for o in ventana_dias_mes(dia))
        assert vistos == set(range(1, 32))

    def test_los_ajustables_conservan_su_nombre_en_la_ventana(self) -> None:
        ventana = {o.numero: o for o in ventana_dias_mes(31)}
        assert (
            ventana[31].nombre_accesible()
            == "día 31, puede ajustarse en meses más cortos"
        )
        assert ventana[28].nombre_accesible() == "día 28"

    def test_pasos_acotados(self) -> None:
        assert dia_mes_anterior(15) == 14
        assert dia_mes_siguiente(15) == 16
        assert dia_mes_anterior(1) == 1
        assert dia_mes_siguiente(31) == 31


class TestIntervalo:
    def test_valores_frecuentes(self) -> None:
        opciones = opciones_intervalo(60)
        assert [o.minutos for o in opciones] == list(INTERVALOS_FRECUENTES)
        actual = [o for o in opciones if o.actual][0]
        assert actual.minutos == 60
        assert actual.propia is False

    def test_intervalo_existente_se_intercala_sin_sustituir(self) -> None:
        opciones = opciones_intervalo(37)
        assert [o.minutos for o in opciones] == [15, 30, 37, 45, 60, 90, 120]
        propia = [o for o in opciones if o.propia]
        assert len(propia) == 1
        assert propia[0].minutos == 37 and propia[0].actual is True

    def test_intervalo_grande_conserva_su_valor(self) -> None:
        opciones = opciones_intervalo(1440)
        assert [o.minutos for o in opciones] == [15, 30, 45, 60, 90, 120, 1440]
        assert [o for o in opciones if o.actual][0].minutos == 1440

    def test_sin_intervalo_no_hay_seleccion(self) -> None:
        opciones = opciones_intervalo(None)
        assert [o.minutos for o in opciones] == list(INTERVALOS_FRECUENTES)
        assert not any(o.actual for o in opciones)

    def test_ajuste_fino_acotado(self) -> None:
        assert ajustar_intervalo(37, 5) == 42
        assert ajustar_intervalo(37, -5) == 32
        assert ajustar_intervalo(1, -5) == 1
        assert ajustar_intervalo(100000, 5) == 100000

    def test_intervalo_humano_exacto(self) -> None:
        assert intervalo_humano(90) == "90 minutos"
        assert intervalo_humano(1) == "1 minuto"
        assert intervalo_humano(1440) == "1440 minutos"  # sin convertir a horas

    def test_nombres_accesibles(self) -> None:
        opciones = {o.minutos: o for o in opciones_intervalo(37)}
        assert opciones[37].nombre_accesible() == "37 minutos, intervalo actual"
        assert opciones[60].nombre_accesible() == "60 minutos"


class TestSinRelojPropio:
    def test_el_modulo_no_consulta_el_reloj_del_sistema(self) -> None:
        from pathlib import Path

        fuente = Path(
            "src/asuna/interfaces/desktop/widgets/horarios.py"
        ).read_text(encoding="utf-8")
        assert "datetime.now" not in fuente
        assert "date.today" not in fuente
        assert ".now()" not in fuente
        assert "localtime" not in fuente
