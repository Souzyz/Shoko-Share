"""Desktop v1 — estados no felices (D5): vacío, carga, error y offline.

Reglas de la fase: loading conserva geometría, nada afirma lo que no ocurrió,
los errores ofrecen salida y el offline no cambia el tono.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QLabel, QPushButton  # noqa: E402

from asuna.interfaces.desktop import fake_facade, screenshots  # noqa: E402
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402


def _ventana(qtbot, escena: str, tamano=(900, 600)):  # noqa: ANN001, ANN202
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


class TestCarga:
    def test_recordatorios_cargando_conserva_geometria(self, qtbot) -> None:
        # El encabezado y el botón están en su sitio durante la carga: cuando
        # lleguen los datos, nada salta.
        window = _ventana(qtbot, "recordatorios_cargando")
        texto = _textos(window)
        assert "Un momento…" in texto
        assert "Recordatorios" in texto
        nuevo = next(
            b for b in window.findChildren(QPushButton)
            if b.text().strip() == "Nuevo recordatorio"
        )
        assert nuevo.isEnabled() is False   # deshabilitado REAL, no escondido
        assert nuevo.isVisibleTo(window)

    def test_cargando_no_afirma_nada(self, qtbot) -> None:
        window = _ventana(qtbot, "recordatorios_cargando")
        texto = _textos(window)
        assert "despejado" not in texto      # no promete un tablero vacío
        assert "Tienes" not in texto

    def test_estado_cargando_conserva_las_cuatro_tarjetas(self, qtbot) -> None:
        window = _ventana(qtbot, "estado_cargando")
        texto = _textos(window)
        for titulo in (
            "CONVERSACIÓN", "RECORDATORIOS Y AVISOS", "MEMORIA",
            "CUIDADO DEL GASTO",
        ):
            assert titulo in texto


class TestError:
    def test_memoria_error_ofrece_salida(self, qtbot) -> None:
        window = _ventana(qtbot, "memoria_error")
        texto = _textos(window)
        assert "No pude abrir tu memoria." in texto
        assert any(
            b.text() == "Reintentar" and b.isEnabled()
            for b in window.findChildren(QPushButton)
        )

    def test_recordatorios_error_ofrece_salida(self, qtbot) -> None:
        window = _ventana(qtbot, "recordatorios_error")
        texto = _textos(window)
        assert "No pude cargar tus recordatorios." in texto
        assert any(
            b.text() == "Reintentar" for b in window.findChildren(QPushButton)
        )

    def test_arranque_fallido_sin_jerga_ni_rutas(self, qtbot) -> None:
        window = _ventana(qtbot, "arranque_fallido")
        # Solo la página VISIBLE (el Gate, oculto en el stack, sí menciona la
        # variable de la clave: es su única indicación legítima).
        pagina = window._top.currentWidget()
        texto = _textos(pagina)
        assert "No pude abrir Shoko." in texto
        assert "Cerrar" in texto
        # Sin jerga interna, rutas ni claves.
        for prohibido in ("Traceback", "C:\\", "Exception", "ASUNA_MASTER"):
            assert prohibido not in texto


class TestOffline:
    @pytest.mark.parametrize(
        "escena,esperado",
        [
            ("hoy_sin_conexion", "Tus recordatorios y tu memoria siguen aquí."),
            (
                "recordatorios_offline",
                "Tus recordatorios viven en esta computadora y siguen en marcha.",
            ),
        ],
    )
    def test_offline_acompana_sin_alarma(
        self, qtbot, escena: str, esperado: str
    ) -> None:
        window = _ventana(qtbot, escena)
        texto = _textos(window)
        assert esperado in texto
        # UI-6: el estado íntegro es accesible aunque la fuente exija elisión.
        # El pintado se mide aparte en test_desktop_ui6 y el arnés Qt nativo.
        assert window.rail.chip.accessibleName() == window.rail.chip.toolTip()
        assert "sin conexión" in window.rail.chip.accessibleName()

    def test_offline_no_promete_lo_imposible(self, qtbot) -> None:
        window = _ventana(qtbot, "conversacion_sin_conexion")
        texto = _textos(window)
        assert "no puedo conversar" in texto.lower()


class TestVacios:
    def test_hoy_vacio_acompanado(self, qtbot) -> None:
        window = _ventana(qtbot, "hoy_vacio")
        texto = _textos(window)
        assert "No tienes recordatorios para hoy." in texto
        assert "Si algo surge, aquí estaré." in texto

    def test_recordatorios_vacio(self, qtbot) -> None:
        window = _ventana(qtbot, "recordatorios_vacio")
        assert "Nada pendiente por ahora." in _textos(window)

    def test_memoria_vacia(self, qtbot) -> None:
        window = _ventana(qtbot, "memoria_vacia")
        texto = _textos(window)
        assert "Memoria" in texto


class TestAccionSiemprePresente:
    """La única acción de Estado vive en un pie FIJO fuera del scroll: entera
    y alcanzable en TODAS las escenas a 900×600, sin desplazar. Dentro del
    flujo, según el contenido, quedaba cortada por el pliegue."""

    @pytest.mark.parametrize("escena", screenshots.ESTADO_SCENES)
    def test_actualizar_estado_entero_en_toda_escena(
        self, qtbot, escena: str
    ) -> None:
        window = _ventana(qtbot, escena)
        boton = window.estado._boton
        esquina = boton.mapTo(window, boton.rect().topLeft())
        assert esquina.y() >= 0
        assert esquina.y() + boton.height() <= window.height()
        assert window.estado._scroll.verticalScrollBar().value() == 0

    def test_el_pie_no_esta_dentro_del_scroll(self, qtbot) -> None:
        window = _ventana(qtbot, "estado_todo_bien")
        scroll = window.estado._scroll
        assert not scroll.isAncestorOf(window.estado._boton)
        assert not scroll.isAncestorOf(window.estado._toggle)

    def test_hoy_y_recordatorios_alinean_sus_vacios_a_la_izquierda(
        self, qtbot
    ) -> None:
        # Un solo eje por superficie, también en los vacíos y la carga.
        window = _ventana(qtbot, "recordatorios_vacio")
        vacio = next(
            e for e in window.reminders.findChildren(QLabel)
            if e.text() == "Nada pendiente por ahora."
        )
        titulo = next(
            e for e in window.reminders.findChildren(QLabel)
            if e.text() == "Recordatorios"
        )
        assert vacio.mapTo(window, vacio.rect().topLeft()).x() == (
            titulo.mapTo(window, titulo.rect().topLeft()).x()
        )


class TestCoberturaDeEscenas:
    def test_cada_estado_de_superficie_tiene_escena(self) -> None:
        # El catálogo cubre carga, error, offline y vacío donde existen.
        esperadas = {
            "recordatorios_cargando", "recordatorios_error",
            "recordatorios_offline", "recordatorios_vacio",
            "memoria_error", "memoria_vacia", "memoria_protegida",
            "estado_cargando", "estado_sin_conexion",
            "hoy_vacio", "hoy_sin_conexion",
            "conversacion_vacia", "conversacion_sin_conexion",
            "gate", "arranque_fallido",
        }
        assert esperadas <= set(screenshots.SCENES)

    def test_todas_las_escenas_montan(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        window.resize(900, 600)
        window.show()
        for escena in screenshots.SCENES:
            screenshots._apply(escena, window)   # ninguna revienta
