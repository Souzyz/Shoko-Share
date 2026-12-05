"""Desktop v1 — teclado, foco, accesibilidad y escalado (D4).

El escalado de Windows se verifica por GEOMETRÍA, no por captura: subir el
tamaño de fuente de la aplicación reproduce lo que hace 125 %/150 % con el
layout, y permite comprobar que las filas envuelven en vez de recortar y que
los objetivos siguen siendo objetivos.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from asuna.interfaces.desktop import fake_facade, screenshots  # noqa: E402
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.widgets import metricas  # noqa: E402

ESCALAS = [1.0, 1.25, 1.5]


def _ventana(qtbot, tamano=(900, 600), escena: str | None = None):  # noqa: ANN001, ANN202
    window = MainWindow()
    qtbot.addWidget(window)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    window.resize(*tamano)
    window.show()
    if escena is not None:
        screenshots._apply(escena, window)
        window.resize(*tamano)
    qtbot.wait(10)
    return window


@pytest.fixture()
def escala(request):  # noqa: ANN001, ANN201
    """Aplica un factor a la fuente de la aplicación y la restaura."""
    app = QApplication.instance()
    original = app.font()
    factor = request.param
    fuente = app.font()
    fuente.setPointSizeF(max(1.0, original.pointSizeF() * factor))
    app.setFont(fuente)
    yield factor
    app.setFont(original)


class TestNombresAccesibles:
    def test_las_acciones_de_fila_se_anuncian(self, qtbot) -> None:
        # UI-6: Hoy navega; ya no presenta iconos de operaciones sin consumidor.
        window = _ventana(qtbot)
        window.show_today(fake_facade.today_with_data())
        qtbot.wait(10)
        botones = [
            b for b in window.today.findChildren(QPushButton)
            if b.text() == "Ver recordatorios"
        ]
        assert len(botones) == len(fake_facade.today_with_data().proximos)
        from PySide6.QtGui import QAccessible
        for boton in botones:
            # El nombre efectivo de QPushButton procede del texto visible.
            assert QAccessible.queryAccessibleInterface(boton).text(QAccessible.Text.Name) == boton.text()

    def test_hoy_nombra_la_revision_sin_fingir_confirmacion(self, qtbot) -> None:
        window = _ventana(qtbot)
        window.show_today(fake_facade.today_with_confirmation())
        qtbot.wait(10)
        from PySide6.QtGui import QAccessible
        nombres = {QAccessible.queryAccessibleInterface(b).text(QAccessible.Text.Name)
                   for b in window.today.findChildren(QPushButton)}
        assert nombres == {"Revisar en conversación"}

    @pytest.mark.parametrize("escena", screenshots.SELECTOR_SCENES)
    def test_ningun_control_del_editor_queda_mudo(
        self, qtbot, escena: str
    ) -> None:
        window = _ventana(qtbot, escena=escena)
        editor = window.reminders._editor_widget
        for boton in editor.findChildren(QPushButton):
            assert boton.text() or boton.accessibleName()


class TestObjetivosDeAccion:
    def test_hoy_revision_alcanza_objetivo_y_conversacion_conserva_pesos(self, qtbot) -> None:
        window = _ventana(qtbot)
        window.show_today(fake_facade.today_with_confirmation())
        qtbot.wait(10)
        botones = {
            b.text(): b for b in window.today.findChildren(QPushButton)
        }
        assert botones["Revisar en conversación"].height() >= metricas.OBJETIVO_MINIMO
        window.show_conversation(fake_facade.conversation_with_confirmation())
        qtbot.wait(10)
        card = window.conversation._confirm_card
        # Conversación ya usa objetivo 32 y peso de color, no el alto 36 de Hoy.
        assert card.si.height() >= metricas.OBJETIVO_MINIMO
        assert card.si.objectName() == "primary" and card.no.objectName() == "ghost"
        assert card.no.height() >= metricas.OBJETIVO_MINIMO

    @pytest.mark.parametrize("escena", screenshots.SELECTOR_SCENES)
    def test_todo_control_del_editor_alcanza_el_objetivo(
        self, qtbot, escena: str
    ) -> None:
        window = _ventana(qtbot, escena=escena)
        editor = window.reminders._editor_widget
        for boton in editor.findChildren(QPushButton):
            assert boton.height() >= metricas.OBJETIVO_MINIMO
            assert boton.width() >= metricas.OBJETIVO_MINIMO
        vista_previa = next(
            b for b in editor.findChildren(QPushButton)
            if b.text() == "Vista previa"
        )
        assert vista_previa.height() >= metricas.ALTURA_PRIMARIA


class TestOrdenDeTabulacion:
    def test_los_campos_van_antes_que_las_acciones(self, qtbot) -> None:
        window = _ventana(qtbot, escena="recordatorios_editor_una_vez")
        editor = window.reminders._editor_widget
        primer_campo = editor._chips["hoy"]
        # Tras el último chip/atajo se llega a los campos, nunca a «Cancelar».
        assert editor._content.nextInFocusChain() is not editor._cancel_btn
        siguiente = primer_campo.nextInFocusChain()
        assert siguiente is not editor._cancel_btn

    def test_cambiar_de_recurrencia_reordena_la_cadena(self, qtbot) -> None:
        # Los campos nuevos nacen DESPUÉS de los botones: sin reordenar,
        # quedarían detrás de «Cancelar».
        window = _ventana(qtbot, escena="recordatorios_editor_una_vez")
        editor = window.reminders._editor_widget
        mensual = next(
            b for b in editor.findChildren(QPushButton) if b.text() == "Cada mes"
        )
        mensual.click()
        qtbot.wait(10)
        cadena: list = []
        actual = editor._content
        for _ in range(60):
            actual = actual.nextInFocusChain()
            cadena.append(actual)
            if actual is editor._cancel_btn:
                break
        assert editor._cancel_btn in cadena
        rueda = editor._rueda_dia
        assert rueda is not None
        indice_rueda = min(
            (cadena.index(w) for w in rueda.findChildren(QPushButton)
             if w in cadena),
            default=None,
        )
        assert indice_rueda is not None
        assert indice_rueda < cadena.index(editor._cancel_btn)


class TestEscaladoDeWindows:
    @pytest.mark.parametrize("escala", ESCALAS, indirect=True)
    @pytest.mark.parametrize(
        "escena", ["recordatorios_editor_una_vez", "recordatorios_editor_mensual"]
    )
    def test_sin_recorte_horizontal_al_escalar(
        self, qtbot, escala: float, escena: str
    ) -> None:
        window = _ventana(qtbot, (900, 600), escena=escena)
        qtbot.wait(50)   # deja asentar el layout tras el cambio de fuente
        scroll = window.reminders._scroll
        cuerpo = scroll.widget()
        # La barra horizontal está prohibida Y el contenido no la necesita: su
        # ancho mínimo estructural cabe en el viewport.
        assert cuerpo.minimumSizeHint().width() <= scroll.viewport().width()
        assert scroll.horizontalScrollBar().maximum() == 0

    @pytest.mark.parametrize("escala", ESCALAS, indirect=True)
    def test_los_objetivos_no_encogen_al_escalar(
        self, qtbot, escala: float
    ) -> None:
        window = _ventana(qtbot, (900, 600), escena="recordatorios_editor_una_vez")
        editor = window.reminders._editor_widget
        for boton in editor.findChildren(QPushButton):
            assert boton.height() >= metricas.OBJETIVO_MINIMO

    @pytest.mark.parametrize("escala", ESCALAS, indirect=True)
    def test_las_filas_envuelven_en_vez_de_desbordar(
        self, qtbot, escala: float
    ) -> None:
        window = _ventana(qtbot, (900, 600), escena="recordatorios_editor_una_vez")
        editor = window.reminders._editor_widget
        ancho_util = editor.width()
        for chip in editor._chips.values():
            derecha = chip.mapTo(editor, chip.rect().topRight()).x()
            assert derecha <= ancho_util
