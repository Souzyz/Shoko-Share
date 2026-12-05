"""Escenas del selector de fecha y hora (commit V): cobertura visual.

Cada escena de `SELECTOR_SCENES` se monta en la ventana real, en las DOS
resoluciones que se auditan (1920×1080 y 900×600), y se comprueban las
invariantes que una captura no puede demostrar por sí sola: cero scroll
horizontal, objetivos ≥32 px, todo PlainText, lenguaje honesto y ninguna zona
horaria escrita a mano.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QLabel, QPushButton  # noqa: E402  (viewport)

from asuna.interfaces.desktop import screenshots  # noqa: E402
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.widgets.calendario import (  # noqa: E402
    CalendarioMensual,
)
from asuna.interfaces.desktop.widgets.horarios import (  # noqa: E402
    AVISO_DIA_AJUSTABLE,
)
from asuna.interfaces.desktop.widgets.ruedas import (  # noqa: E402
    RuedaDiaMes,
    RuedaHoras,
    RuedaIntervalo,
)

RESOLUCIONES = [(1920, 1080), (900, 600)]


def _ventana(qtbot, escena: str, tamano: tuple[int, int]):  # noqa: ANN001, ANN202
    window = MainWindow()
    qtbot.addWidget(window)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    window.resize(*tamano)
    window.show()
    screenshots._apply(escena, window)
    window.resize(*tamano)
    qtbot.wait(10)
    return window


def _textos(window) -> str:  # noqa: ANN001
    partes = [w.text() for w in window.findChildren(QLabel) if w.text()]
    partes += [b.text() for b in window.findChildren(QPushButton) if b.text()]
    return "\n".join(partes)


def _editor(window):  # noqa: ANN001, ANN202
    return window.reminders._editor_widget


class TestTodasLasEscenas:
    @pytest.mark.parametrize("escena", screenshots.SELECTOR_SCENES)
    @pytest.mark.parametrize("tamano", RESOLUCIONES)
    def test_la_escena_monta_con_editor(
        self, qtbot, escena: str, tamano: tuple[int, int]
    ) -> None:
        window = _ventana(qtbot, escena, tamano)
        assert _editor(window) is not None

    @pytest.mark.parametrize("escena", screenshots.SELECTOR_SCENES)
    @pytest.mark.parametrize("tamano", RESOLUCIONES)
    def test_sin_scroll_horizontal(
        self, qtbot, escena: str, tamano: tuple[int, int]
    ) -> None:
        window = _ventana(qtbot, escena, tamano)
        scroll = window.reminders._scroll
        assert (
            scroll.horizontalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        # Y de verdad cabe: el editor no excede el ancho del área visible.
        assert _editor(window).width() <= scroll.viewport().width()

    @pytest.mark.parametrize("escena", screenshots.SELECTOR_SCENES)
    def test_objetivos_tactiles_y_plaintext(self, qtbot, escena: str) -> None:
        window = _ventana(qtbot, escena, (900, 600))
        editor = _editor(window)
        toggles = [
            b for b in editor.findChildren(QPushButton)
            if b.objectName() == "recToggle"
        ]
        assert toggles
        for boton in toggles:
            # Objetivo REAL ya distribuido, no el mínimo declarado: es lo que
            # el usuario toca con el ratón a 900×600.
            assert boton.width() >= 32
            assert boton.height() >= 32
            assert boton.accessibleName() or boton.text()
        for etiqueta in editor.findChildren(QLabel):
            assert etiqueta.textFormat() in (
                Qt.TextFormat.PlainText, Qt.TextFormat.AutoText
            )

    @pytest.mark.parametrize("escena", screenshots.SELECTOR_SCENES)
    def test_lenguaje_honesto_y_zona_no_inventada(
        self, qtbot, escena: str
    ) -> None:
        window = _ventana(qtbot, escena, (1920, 1080))
        texto = _textos(window)
        for prohibida in ("Te aviso", "te avisaré", "Ya te avisé", "Aviso enviado"):
            assert prohibida not in texto
        # Ninguna coletilla administrativa en el editor.
        assert "solo lectura" not in texto
        # La zona horaria SIEMPRE viene del contexto: la que se muestre tiene
        # que ser exactamente la del snapshot.
        zona = window.reminders._last.zona_horaria
        etiqueta = _editor(window)._zona_label
        if etiqueta.isVisibleTo(_editor(window)):
            assert etiqueta.text() == zona


class TestAccionesEnElViewport:
    """§5.3: en todos los modos plegados, «Vista previa» y «Cancelar» quedan
    ENTEROS dentro del viewport inicial de 900×600, sin desplazarse."""

    PLEGADAS = (
        "recordatorios_editor",                 # cada semana
        "recordatorios_editor_una_vez",
        "recordatorios_editor_hora_exacta",     # cada día
        "recordatorios_editor_mensual",
        "recordatorios_editor_intervalo",
        "recordatorios_editor_sin_contexto",
    )

    @pytest.mark.parametrize("escena", PLEGADAS)
    @pytest.mark.parametrize("accion", ["Vista previa", "Cancelar"])
    def test_accion_entera_sin_desplazar(
        self, qtbot, escena: str, accion: str
    ) -> None:
        window = _ventana(qtbot, escena, (900, 600))
        scroll = window.reminders._scroll
        assert scroll.verticalScrollBar().value() == 0   # sin desplazamiento
        boton = next(
            b for b in window.reminders.findChildren(QPushButton)
            if b.text() == accion
        )
        viewport = scroll.viewport()
        esquina = boton.mapTo(viewport, boton.rect().topLeft())
        assert esquina.y() >= 0
        assert esquina.y() + boton.height() <= viewport.height()
        assert esquina.x() >= 0
        assert esquina.x() + boton.width() <= viewport.width()

    @pytest.mark.parametrize("escena", PLEGADAS)
    def test_el_editor_cabe_de_sobra(self, qtbot, escena: str) -> None:
        # El invariante DURO es el de arriba (acciones enteras); esta cota
        # detecta regresiones de altura (el editor llegó a medir 775 px). El
        # margen tolera que las fuentes de la plataforma de pruebas envuelvan
        # una fila más que las reales.
        window = _ventana(qtbot, escena, (900, 600))
        editor = _editor(window)
        assert editor.height() <= 500


class TestEscenasEspecificas:
    def test_una_vez_muestra_accesos_y_resumen(self, qtbot) -> None:
        window = _ventana(qtbot, "recordatorios_editor_una_vez", (900, 600))
        texto = _textos(window)
        assert "Este fin de semana" in texto
        assert (
            "Quedaría para el jueves 13 de agosto a las 7:30 de la noche."
            in texto
        )
        assert window.findChildren(CalendarioMensual) == []   # plegado

    def test_calendario_desplegado_sustituye_a_los_chips(self, qtbot) -> None:
        window = _ventana(qtbot, "recordatorios_editor_calendario", (900, 600))
        calendarios = window.findChildren(CalendarioMensual)
        assert len(calendarios) == 1
        assert _editor(window)._chips == {}
        # Ancla en el mes de la fecha elegida y marca los pasados del contexto.
        assert calendarios[0].mes_visible() == (2026, 8)
        assert "Este fin de semana" not in _textos(window)

    def test_hora_exacta_conserva_el_valor_y_los_cuartos(self, qtbot) -> None:
        window = _ventana(qtbot, "recordatorios_editor_hora_exacta", (1920, 1080))
        rueda = window.findChildren(RuedaHoras)[0]
        etiquetas = [b.text() for b in rueda._botones.values()]
        assert etiquetas == [
            "07:00", "07:15", "07:30", "07:37", "07:45", "08:00"
        ]
        assert "07:22" not in etiquetas and "07:52" not in etiquetas
        assert "7:37 de la mañana" in _textos(window)

    def test_mensual_muestra_la_rueda_y_el_aviso(self, qtbot) -> None:
        window = _ventana(qtbot, "recordatorios_editor_mensual", (900, 600))
        rueda = window.findChildren(RuedaDiaMes)[0]
        # Rueda horizontal de siete valores, con el 31 elegido a la vista.
        assert rueda.dias_visibles() == (25, 26, 27, 28, 29, 30, 31)
        assert rueda._botones[31].isChecked() is True
        texto = _textos(window)
        assert AVISO_DIA_AJUSTABLE in texto
        assert "te avisaré el último día" not in texto
        assert (
            "Se repetiría el día 31 de cada mes a las 9:00 de la mañana."
            in texto
        )

    def test_intervalo_intercala_el_valor_existente(self, qtbot) -> None:
        window = _ventana(qtbot, "recordatorios_editor_intervalo", (900, 600))
        rueda = window.findChildren(RuedaIntervalo)[0]
        assert [b.text() for b in rueda._botones.values()] == [
            "15", "30", "37", "45", "60", "90", "120"
        ]
        assert "Se repetiría cada 37 minutos." in _textos(window)

    def test_sin_contexto_degrada_sin_mentir(self, qtbot) -> None:
        window = _ventana(qtbot, "recordatorios_editor_sin_contexto", (900, 600))
        editor = _editor(window)
        assert all(not c.isEnabled() for c in editor._chips.values())
        texto = _textos(window)
        # Conserva la zona horaria conocida (dato estable)…
        assert "America/Mexico_City" in texto
        # …y NO afirma proximidad.
        assert (
            "Quedaría para el jueves 13 de agosto a las 7:30 de la noche."
            in texto
        )
        assert "Quedaría para hoy" not in texto
