"""Widget del calendario propio (selector, commit II): pintado, teclado,
accesibilidad y objetivos táctiles. El «hoy» siempre se inyecta.
"""

from __future__ import annotations

from datetime import date

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton

from asuna.interfaces.desktop.widgets.calendario import (
    LADO_MINIMO,
    CalendarioMensual,
)

HOY = date(2026, 8, 6)  # jueves


def _calendario(qtbot, *, hoy: date = HOY, seleccion: date | None = None):  # noqa: ANN001, ANN202
    widget = CalendarioMensual(hoy=hoy, seleccion=seleccion)
    qtbot.addWidget(widget)
    return widget


def _boton(widget: CalendarioMensual, fecha: date) -> QPushButton:
    return widget._botones[fecha]


class TestPintado:
    def test_titulo_y_mes_visible(self, qtbot) -> None:
        cal = _calendario(qtbot)
        assert cal.mes_visible() == (2026, 8)
        assert cal._titulo.text() == "agosto 2026"

    def test_rejilla_completa_de_42_dias(self, qtbot) -> None:
        cal = _calendario(qtbot)
        assert len(cal._botones) == 42

    def test_dias_pasados_deshabilitados(self, qtbot) -> None:
        cal = _calendario(qtbot)
        assert _boton(cal, date(2026, 8, 5)).isEnabled() is False
        assert _boton(cal, date(2026, 8, 6)).isEnabled() is True   # hoy
        assert _boton(cal, date(2026, 8, 7)).isEnabled() is True

    def test_seleccion_marcada(self, qtbot) -> None:
        cal = _calendario(qtbot, seleccion=date(2026, 8, 13))
        assert _boton(cal, date(2026, 8, 13)).isChecked() is True
        assert _boton(cal, date(2026, 8, 14)).isChecked() is False

    def test_contexto_refrescado_repinta_pasados(self, qtbot) -> None:
        cal = _calendario(qtbot)
        assert _boton(cal, date(2026, 8, 10)).isEnabled() is True
        cal.actualizar_contexto(hoy=date(2026, 8, 20), seleccion=None)
        assert _boton(cal, date(2026, 8, 10)).isEnabled() is False


class TestAccesibilidadYObjetivos:
    def test_cada_dia_tiene_nombre_accesible_en_espanol(self, qtbot) -> None:
        cal = _calendario(qtbot)
        assert (
            _boton(cal, date(2026, 8, 13)).accessibleName()
            == "jueves 13 de agosto de 2026"
        )
        assert _boton(cal, HOY).accessibleName().endswith(", hoy")
        assert _boton(cal, date(2026, 8, 1)).accessibleName().endswith(", ya pasó")

    def test_objetivos_tactiles_minimos(self, qtbot) -> None:
        cal = _calendario(qtbot)
        assert LADO_MINIMO >= 32
        for boton in cal._botones.values():
            assert boton.minimumWidth() >= 32
            assert boton.minimumHeight() >= 32
        assert cal._anterior.width() >= 32 and cal._anterior.height() >= 32
        assert cal._siguiente.width() >= 32

    def test_navegacion_de_meses_tiene_nombre(self, qtbot) -> None:
        cal = _calendario(qtbot)
        assert cal._anterior.accessibleName() == "mes anterior"
        assert cal._siguiente.accessibleName() == "mes siguiente"

    def test_encabezados_con_nombre_completo(self, qtbot) -> None:
        cal = _calendario(qtbot)
        encabezados = [
            cal._rejilla.itemAtPosition(0, c).widget() for c in range(7)
        ]
        assert [e.text() for e in encabezados] == list("LMXJVSD")
        assert encabezados[0].accessibleName() == "lunes"
        assert encabezados[6].accessibleName() == "domingo"

    def test_usa_el_patron_visual_existente(self, qtbot) -> None:
        # Sin patrones nuevos: reutiliza recToggle ya sellado en Brasa.
        cal = _calendario(qtbot)
        assert all(b.objectName() == "recToggle" for b in cal._botones.values())
        assert cal._anterior.objectName() == "recToggle"


class TestNavegacionConBotones:
    def test_mes_siguiente_y_anterior(self, qtbot) -> None:
        cal = _calendario(qtbot)
        cal._siguiente.click()
        assert cal.mes_visible() == (2026, 9)
        cal._anterior.click()
        cal._anterior.click()
        assert cal.mes_visible() == (2026, 7)

    def test_cruce_de_ano(self, qtbot) -> None:
        cal = _calendario(qtbot, hoy=date(2026, 12, 15), seleccion=date(2026, 12, 15))
        cal._siguiente.click()
        assert cal.mes_visible() == (2027, 1)
        assert cal._titulo.text() == "enero 2027"

    def test_febrero_bisiesto_visible(self, qtbot) -> None:
        cal = _calendario(qtbot, hoy=date(2024, 2, 1), seleccion=date(2024, 2, 1))
        propios = [f for f in cal._botones if f.month == 2 and f.year == 2024]
        assert len(propios) == 29


class TestTecladoDelWidget:
    def _pulsar(self, qtbot, cal, tecla) -> None:  # noqa: ANN001
        from PySide6.QtGui import QKeyEvent

        evento = QKeyEvent(
            QKeyEvent.Type.KeyPress, tecla, Qt.KeyboardModifier.NoModifier
        )
        cal.keyPressEvent(evento)

    def test_flechas_mueven_el_foco(self, qtbot) -> None:
        cal = _calendario(qtbot, seleccion=HOY)
        self._pulsar(qtbot, cal, Qt.Key.Key_Right)
        assert cal.fecha_enfocada() == date(2026, 8, 7)
        self._pulsar(qtbot, cal, Qt.Key.Key_Down)
        assert cal.fecha_enfocada() == date(2026, 8, 14)
        self._pulsar(qtbot, cal, Qt.Key.Key_Up)
        assert cal.fecha_enfocada() == date(2026, 8, 7)

    def test_inicio_y_fin(self, qtbot) -> None:
        cal = _calendario(qtbot, seleccion=HOY)
        self._pulsar(qtbot, cal, Qt.Key.Key_End)
        assert cal.fecha_enfocada() == date(2026, 8, 31)
        self._pulsar(qtbot, cal, Qt.Key.Key_Home)
        assert cal.fecha_enfocada() == date(2026, 8, 1)

    def test_repag_avpag_cambian_de_mes(self, qtbot) -> None:
        cal = _calendario(qtbot, seleccion=HOY)
        self._pulsar(qtbot, cal, Qt.Key.Key_PageDown)
        assert cal.mes_visible() == (2026, 9)
        self._pulsar(qtbot, cal, Qt.Key.Key_PageUp)
        assert cal.mes_visible() == (2026, 8)

    def test_flecha_cruza_al_mes_siguiente(self, qtbot) -> None:
        cal = _calendario(qtbot, hoy=date(2026, 8, 31), seleccion=date(2026, 8, 31))
        self._pulsar(qtbot, cal, Qt.Key.Key_Right)
        assert cal.fecha_enfocada() == date(2026, 9, 1)
        assert cal.mes_visible() == (2026, 9)

    def test_enter_elige_y_emite(self, qtbot) -> None:
        cal = _calendario(qtbot, seleccion=HOY)
        elegidas: list[date] = []
        cal.fecha_elegida.connect(elegidas.append)
        self._pulsar(qtbot, cal, Qt.Key.Key_Right)
        self._pulsar(qtbot, cal, Qt.Key.Key_Return)
        assert elegidas == [date(2026, 8, 7)]

    def test_enter_sobre_dia_pasado_no_elige(self, qtbot) -> None:
        cal = _calendario(qtbot, seleccion=HOY)
        elegidas: list[date] = []
        cal.fecha_elegida.connect(elegidas.append)
        self._pulsar(qtbot, cal, Qt.Key.Key_Left)   # ayer: pasado
        self._pulsar(qtbot, cal, Qt.Key.Key_Return)
        assert elegidas == []

    def test_escape_pliega_antes_de_cancelar(self, qtbot) -> None:
        cal = _calendario(qtbot)
        plegados: list[int] = []
        cal.plegar_solicitado.connect(lambda: plegados.append(1))
        self._pulsar(qtbot, cal, Qt.Key.Key_Escape)
        assert plegados == [1]


class TestClic:
    def test_clic_elige_y_emite(self, qtbot) -> None:
        cal = _calendario(qtbot)
        elegidas: list[date] = []
        cal.fecha_elegida.connect(elegidas.append)
        _boton(cal, date(2026, 8, 13)).click()
        assert elegidas == [date(2026, 8, 13)]
        assert _boton(cal, date(2026, 8, 13)).isChecked() is True

    def test_dia_pasado_no_es_clicable(self, qtbot) -> None:
        cal = _calendario(qtbot)
        elegidas: list[date] = []
        cal.fecha_elegida.connect(elegidas.append)
        pasado = _boton(cal, date(2026, 8, 1))
        pasado.click()   # deshabilitado: Qt no emite
        assert elegidas == []


class TestContextoDegradado:
    def test_sin_hoy_ningun_dia_queda_deshabilitado(self, qtbot) -> None:
        cal = CalendarioMensual(hoy=None, seleccion=date(2026, 8, 13))
        qtbot.addWidget(cal)
        assert cal.mes_visible() == (2026, 8)
        assert all(b.isEnabled() for b in cal._botones.values())

    def test_sin_ancla_no_se_construye(self) -> None:
        # Sin «hoy» y sin selección no hay mes que mostrar: inventarlo sería
        # suponer una fecha.
        with pytest.raises(ValueError):
            CalendarioMensual(hoy=None, seleccion=None)

    def test_perder_el_contexto_libera_los_pasados(self, qtbot) -> None:
        cal = _calendario(qtbot)
        assert _boton(cal, date(2026, 8, 1)).isEnabled() is False
        cal.actualizar_contexto(hoy=None, seleccion=None)
        assert _boton(cal, date(2026, 8, 1)).isEnabled() is True


class TestSenalVisual:
    def test_el_qss_distingue_pasado_y_relleno_sin_color_nuevo(self) -> None:
        from asuna.interfaces.desktop.theme import TOKENS, build_qss

        qss = build_qss()
        assert "QPushButton#recToggle:disabled" in qss
        assert 'QPushButton#recToggle[relleno="true"]' in qss
        # Sin inventar tokens: el mismo par que ya usan sessionsNew y ghost.
        assert (
            f"QPushButton#recToggle:disabled {{ color: {TOKENS['text_disabled']};"
            in qss
        )

    def test_los_dias_de_relleno_llevan_la_marca(self, qtbot) -> None:
        cal = _calendario(qtbot)
        assert _boton(cal, date(2026, 9, 1)).property("relleno") is True
        assert _boton(cal, date(2026, 8, 13)).property("relleno") is False

    def test_el_estado_no_va_solo_en_el_color(self, qtbot) -> None:
        # Un día pasado lo dice también su nombre accesible.
        cal = _calendario(qtbot)
        pasado = _boton(cal, date(2026, 8, 1))
        assert pasado.isEnabled() is False
        assert pasado.accessibleName().endswith(", ya pasó")


class TestFoco:
    def test_el_refresco_de_contexto_no_toma_el_foco(
        self, qtbot, monkeypatch
    ) -> None:
        cal = _calendario(qtbot, seleccion=HOY)
        tomas: list[int] = []
        monkeypatch.setattr(cal, "_dar_foco", lambda: tomas.append(1))
        cal.actualizar_contexto(hoy=date(2026, 8, 20), seleccion=None)
        assert tomas == []   # el foco es del usuario, no del refresco

    def test_el_teclado_si_mueve_el_foco(self, qtbot, monkeypatch) -> None:
        cal = _calendario(qtbot, seleccion=HOY)
        tomas: list[int] = []
        monkeypatch.setattr(cal, "_dar_foco", lambda: tomas.append(1))
        from PySide6.QtGui import QKeyEvent

        cal.keyPressEvent(QKeyEvent(
            QKeyEvent.Type.KeyPress, Qt.Key.Key_Right,
            Qt.KeyboardModifier.NoModifier,
        ))
        assert tomas == [1]

    def test_navegar_de_mes_con_los_botones_no_salta_a_un_dia(
        self, qtbot, monkeypatch
    ) -> None:
        cal = _calendario(qtbot, seleccion=HOY)
        tomas: list[int] = []
        monkeypatch.setattr(cal, "_dar_foco", lambda: tomas.append(1))
        cal._siguiente.click()
        assert tomas == []   # el foco se queda en el propio botón ›


class TestSinRelojPropio:
    def test_el_widget_no_consulta_la_fecha_del_sistema(self) -> None:
        from pathlib import Path

        fuente = Path(
            "src/asuna/interfaces/desktop/widgets/calendario.py"
        ).read_text(encoding="utf-8")
        assert "date.today" not in fuente
        assert "datetime.now" not in fuente
