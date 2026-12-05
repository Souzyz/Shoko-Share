"""Pruebas del parser determinista en español: sin LLM y sin adivinar."""

from __future__ import annotations

from datetime import date, time, timedelta

from asuna.core.reminders.models import RecurrenceKind
from asuna.core.reminders.parser_es import (
    ParsedReminder,
    ParseIssue,
    merge,
    parse,
)

# Miércoles 22 de julio de 2026.
TODAY = date(2026, 7, 22)


def parsed(text: str) -> ParsedReminder:
    return parse(text, today=TODAY)


class TestOneShot:
    def test_manana_sin_hora_pregunta_la_hora(self) -> None:
        result = parsed("llamar al dentista mañana")
        assert result.content == "llamar al dentista"
        assert result.date_local == TODAY + timedelta(days=1)
        assert result.issues == (ParseIssue.NEEDS_TIME,)

    def test_a_las_8_sin_meridiano_pregunta(self) -> None:
        result = parsed("tomar la medicina mañana a las 8")
        assert result.content == "tomar la medicina"
        assert result.pending_hour == 8
        assert result.issues == (ParseIssue.NEEDS_MERIDIEM,)

    def test_meridiano_explicito_resuelve(self) -> None:
        result = parsed("pagar la luz mañana a las 8 de la noche")
        assert result.time_local == time(20, 0)
        assert result.issues == ()

    def test_madrugada_es_am_y_medianoche_valida(self) -> None:
        assert parsed("x mañana a las 3 de la madrugada").time_local == time(3, 0)
        assert parsed("x mañana a medianoche").time_local == time(0, 0)
        assert parsed("x mañana al mediodía").time_local == time(12, 0)

    def test_hora_24_no_necesita_meridiano(self) -> None:
        result = parsed("cenar con mamá mañana a las 20:30")
        assert result.time_local == time(20, 30)
        assert result.issues == ()

    def test_y_media_y_cuarto(self) -> None:
        assert parsed("x mañana a las 8 y media de la mañana").time_local == time(8, 30)
        assert parsed("x mañana a las 7 y cuarto pm").time_local == time(19, 15)

    def test_sin_fecha_asume_hoy_no_explicita(self) -> None:
        result = parsed("sacar la basura a las 21:00")
        assert result.date_local == TODAY
        assert result.date_explicit is False
        assert result.issues == ()

    def test_dia_de_la_semana(self) -> None:
        result = parsed("ir al gimnasio el viernes a las 6 de la tarde")
        assert result.date_local == date(2026, 7, 24)  # viernes próximo
        assert result.time_local == time(18, 0)

    def test_dia_de_la_semana_hoy_significa_proxima_semana(self) -> None:
        # Microfix 6: si hoy es lunes, "el lunes" es el lunes SIGUIENTE.
        lunes = date(2026, 7, 20)  # lunes
        assert lunes.weekday() == 0
        result = parse("llamar al banco el lunes a las 10 am", today=lunes)
        assert result.date_local == date(2026, 7, 27)  # +7 días, no hoy

    def test_todos_los_dias_de_la_semana_saltan_a_la_siguiente(self) -> None:
        # Aplica a los siete días.
        for offset in range(7):
            hoy = date(2026, 7, 20) + timedelta(days=offset)
            nombre = (
                "lunes",
                "martes",
                "miércoles",
                "jueves",
                "viernes",
                "sábado",
                "domingo",
            )[hoy.weekday()]
            result = parse(f"algo el {nombre} a las 9 am", today=hoy)
            assert result.date_local == hoy + timedelta(days=7)

    def test_hoy_sigue_significando_hoy(self) -> None:
        lunes = date(2026, 7, 20)
        result = parse("regar hoy a las 9 pm", today=lunes)
        assert result.date_local == lunes

    def test_fecha_explicita_con_mes(self) -> None:
        result = parsed("felicitar a Leo el 15 de marzo a las 9 am")
        assert result.date_local == date(2027, 3, 15)  # ya pasó este año
        assert result.time_local == time(9, 0)

    def test_fecha_numerica(self) -> None:
        result = parsed("renovar la tarjeta el 15/09 a las 10 am")
        assert result.date_local == date(2026, 9, 15)

    def test_en_dos_horas_es_delta(self) -> None:
        result = parsed("revisar el horno en 2 horas")
        assert result.content == "revisar el horno"
        assert result.delta_seconds == 7200
        assert result.issues == ()

    def test_sin_contenido_pregunta(self) -> None:
        result = parsed("mañana a las 9 am")
        assert result.content is None
        assert ParseIssue.NEEDS_CONTENT in result.issues


class TestRecurrences:
    def test_todos_los_dias(self) -> None:
        result = parsed("tomar la medicina todos los días a las 9 pm")
        assert result.recurrence_kind is RecurrenceKind.DAILY
        assert result.time_local == time(21, 0)
        assert result.issues == ()

    def test_cada_dia_sin_hora_pregunta(self) -> None:
        result = parsed("meditar cada día")
        assert result.recurrence_kind is RecurrenceKind.DAILY
        assert result.issues == (ParseIssue.NEEDS_TIME,)

    def test_cada_lunes_y_jueves(self) -> None:
        result = parsed("sacar la basura cada lunes y jueves a las 7 am")
        assert result.recurrence_kind is RecurrenceKind.WEEKLY
        assert result.days_of_week == (0, 3)
        assert result.content == "sacar la basura"

    def test_cada_lunes_no_cambia_aunque_hoy_sea_lunes(self) -> None:
        # Microfix 6 no afecta a las recurrencias: "cada lunes" un lunes
        # sigue siendo semanal en lunes (la recurrencia no usa _next_weekday).
        lunes = date(2026, 7, 20)
        result = parse("hacer ejercicio cada lunes a las 6 am", today=lunes)
        assert result.recurrence_kind is RecurrenceKind.WEEKLY
        assert result.days_of_week == (0,)

    def test_todos_los_sabados(self) -> None:
        result = parsed("lavar el coche todos los sábados a las 10 am")
        assert result.recurrence_kind is RecurrenceKind.WEEKLY
        assert result.days_of_week == (5,)

    def test_cada_semana_hereda_dia_de_fecha(self) -> None:
        result = parsed("llamar a la abuela cada semana el domingo a las 5 pm")
        assert result.recurrence_kind is RecurrenceKind.WEEKLY
        assert result.days_of_week == (6,)

    def test_cada_semana_sin_dia_pregunta(self) -> None:
        result = parsed("regar las plantas cada semana a las 8 am")
        assert ParseIssue.NEEDS_DATE in result.issues

    def test_cada_mes_el_dia_n(self) -> None:
        result = parsed("pagar la renta cada mes el día 1 a las 10 am")
        assert result.recurrence_kind is RecurrenceKind.MONTHLY
        assert result.day_of_month == 1
        assert result.issues == ()

    def test_cada_mes_sin_dia_pregunta(self) -> None:
        result = parsed("revisar suscripciones cada mes a las 10 am")
        assert ParseIssue.NEEDS_DATE in result.issues

    def test_cada_n_horas_es_intervalo(self) -> None:
        result = parsed("tomar agua cada 2 horas")
        assert result.recurrence_kind is RecurrenceKind.INTERVAL
        assert result.interval_seconds == 7200
        assert result.issues == ()


class TestDeterminismAndRobustness:
    def test_acentos_y_mayusculas(self) -> None:
        result = parsed("LLAMAR AL DOCTOR MAÑANA A LAS 8 DE LA MAÑANA")
        assert result.time_local == time(8, 0)
        assert result.date_local == TODAY + timedelta(days=1)

    def test_numeros_del_contenido_no_son_horas(self) -> None:
        result = parsed("comprar 8 manzanas mañana a las 5 pm")
        assert result.content == "comprar 8 manzanas"
        assert result.time_local == time(17, 0)

    def test_nada_se_adivina_con_texto_libre(self) -> None:
        result = parsed("eso que te conté")
        assert result.issues == (ParseIssue.NEEDS_TIME,)
        assert result.content == "eso te conté"  # "que" es muletilla

    def test_repr_oculta_el_contenido(self) -> None:
        result = parsed("SECRETO-TRAMPA mañana a las 9 am")
        assert "SECRETO-TRAMPA" not in repr(result) + str(result)


class TestMerge:
    def test_merge_hora_faltante(self) -> None:
        first = parsed("llamar al dentista mañana")
        second = merge(first, "a las 8", today=TODAY)
        assert second.content == "llamar al dentista"
        assert second.pending_hour == 8
        assert second.issues == (ParseIssue.NEEDS_MERIDIEM,)
        third = merge(second, "de la mañana", today=TODAY)
        assert third.time_local == time(8, 0)
        assert third.issues == ()
        assert third.date_local == TODAY + timedelta(days=1)

    def test_merge_cambia_hora_completa(self) -> None:
        first = parsed("pagar la luz mañana a las 8 de la noche")
        amended = merge(first, "mejor a las 9 de la noche", today=TODAY)
        assert amended.time_local == time(21, 0)
        assert amended.content == "pagar la luz"

    def test_merge_cambia_fecha(self) -> None:
        first = parsed("ir por el pastel mañana a las 5 pm")
        amended = merge(first, "mejor el viernes", today=TODAY)
        assert amended.date_local == date(2026, 7, 24)
        assert amended.time_local == time(17, 0)

    def test_merge_conserva_contenido_original(self) -> None:
        first = parsed("llamar al dentista mañana a las 8 am")
        amended = merge(first, "va, gracias linda", today=TODAY)
        assert amended.content == "llamar al dentista"
