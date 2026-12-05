"""Regresión del P1 de la auditoría visual: la «M» de martes se recortaba a
«V» en los toggles semanales.

Causa: `#recToggle { padding: 4px 12px }` dejaba ~8 px útiles en un botón fijo
de 32 y clipeaba los flancos de la M. Corrección: los siete toggles de un
carácter llevan la propiedad `dia="true"` y una regla QSS específica retira el
padding horizontal. Nada más cambia: tamaño, colores, estados, accesibles y el
resto de `recToggle` quedan intactos.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QFontMetrics  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from asuna.interfaces.desktop import fake_facade, screenshots  # noqa: E402
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.theme import build_qss  # noqa: E402
from asuna.interfaces.desktop.views.reminders import RemindersView  # noqa: E402

LETRAS = ("L", "M", "X", "J", "V", "S", "D")
NOMBRES = (
    "lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo",
)
ESCALAS = [1.0, 1.25, 1.5]


def _vista_semanal(qtbot) -> RemindersView:  # noqa: ANN001
    view = RemindersView()
    qtbot.addWidget(view)
    view.show()
    view.render(fake_facade.reminders_editor())   # «Cada semana»
    return view


def _dias(view: RemindersView) -> list[QPushButton]:
    return view._editor_widget._days


@pytest.fixture()
def escala(request):  # noqa: ANN001, ANN201
    app = QApplication.instance()
    original = app.font()
    fuente = app.font()
    fuente.setPointSizeF(max(1.0, original.pointSizeF() * request.param))
    app.setFont(fuente)
    yield request.param
    app.setFont(original)


class TestMarcaYRegla:
    def test_los_siete_toggles_llevan_la_propiedad(self, qtbot) -> None:
        dias = _dias(_vista_semanal(qtbot))
        assert len(dias) == 7
        for boton in dias:
            assert boton.property("dia") is True

    def test_textos_visibles_exactos(self, qtbot) -> None:
        dias = _dias(_vista_semanal(qtbot))
        assert tuple(b.text() for b in dias) == LETRAS

    def test_accesibles_intactos(self, qtbot) -> None:
        dias = _dias(_vista_semanal(qtbot))
        assert tuple(b.accessibleName() for b in dias) == NOMBRES
        assert dias[1].accessibleName() == "martes"
        assert dias[4].accessibleName() == "viernes"
        assert tuple(b.toolTip() for b in dias) == NOMBRES

    def test_la_regla_qss_especifica_existe(self) -> None:
        qss = build_qss()
        assert 'QPushButton#recToggle[dia="true"]' in qss
        inicio = qss.index('QPushButton#recToggle[dia="true"]')
        regla = qss[inicio:qss.index("}", inicio)]
        # Padding horizontal CERO; el vertical se conserva.
        assert "padding: 4px 0px" in regla
        # Y solo toca el padding: ni colores, ni bordes, ni tamaños.
        assert "color" not in regla
        assert "border" not in regla
        assert "background" not in regla

    def test_el_recToggle_general_conserva_su_padding(self) -> None:
        qss = build_qss()
        inicio = qss.index("QPushButton#recToggle {")
        regla = qss[inicio:qss.index("}", inicio)]
        assert "padding: 4px 12px" in regla   # sin reducción global


class TestGeometriaYGlifo:
    def test_los_botones_siguen_midiendo_32(self, qtbot) -> None:
        for boton in _dias(_vista_semanal(qtbot)):
            assert boton.width() == 32
            assert boton.height() == 32

    @pytest.mark.parametrize("escala", ESCALAS, indirect=True)
    def test_cada_letra_cabe_sin_recorte(self, qtbot, escala: float) -> None:
        # El glifo debe caber ENTERO en el ancho útil del botón (32 − bordes).
        # Con el padding viejo de 12+12 esto fallaba para la M en toda escala.
        view = _vista_semanal(qtbot)
        for boton in _dias(view):
            metrica = QFontMetrics(boton.font())
            assert metrica.horizontalAdvance(boton.text()) <= 32 - 2

    @pytest.mark.parametrize("escala", ESCALAS, indirect=True)
    def test_sin_desbordamiento_horizontal_al_escalar(
        self, qtbot, escala: float
    ) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        window.resize(900, 600)
        window.show()
        screenshots._apply("recordatorios_editor", window)
        window.resize(900, 600)
        qtbot.wait(50)
        scroll = window.reminders._scroll
        assert (
            scroll.widget().minimumSizeHint().width()
            <= scroll.viewport().width()
        )
        assert scroll.horizontalScrollBar().maximum() == 0


class TestNadaMasCambia:
    def test_los_toggles_no_semanales_no_llevan_la_marca(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        window.resize(900, 600)
        window.show()
        for escena in (
            "recordatorios_editor_una_vez",       # recurrencia, chips, cuartos
            "recordatorios_editor_calendario",    # 42 días del calendario
            "recordatorios_editor_mensual",       # rueda del día del mes
            "recordatorios_editor_intervalo",     # frecuentes
        ):
            screenshots._apply(escena, window)
            qtbot.wait(10)
            editor = window.reminders._editor_widget
            for boton in editor.findChildren(QPushButton):
                assert boton.property("dia") in (None, False), escena

    def test_seleccion_y_senales_intactas(self, qtbot) -> None:
        view = _vista_semanal(qtbot)
        dias = _dias(view)
        # La escena semanal marca lunes y jueves.
        assert [b.isChecked() for b in dias] == [
            True, False, False, True, False, False, False
        ]
        drafts: list = []
        view.preview_requested.connect(drafts.append)
        dias[1].click()               # martes se agrega
        next(
            b for b in view.findChildren(QPushButton)
            if b.text() == "Vista previa"
        ).click()
        assert len(drafts) == 1
        assert set(drafts[0].dias_semana) == {0, 1, 3}

    def test_tabulacion_intacta(self, qtbot) -> None:
        # Los días siguen en la cadena, entre el contenido y «Vista previa».
        view = _vista_semanal(qtbot)
        editor = view._editor_widget
        cadena: list = []
        actual = editor._content
        for _ in range(60):
            actual = actual.nextInFocusChain()
            cadena.append(actual)
            if actual is editor._cancel_btn:
                break
        indices = [cadena.index(b) for b in _dias(view) if b in cadena]
        assert len(indices) == 7
        assert max(indices) < cadena.index(editor._preview_btn)
