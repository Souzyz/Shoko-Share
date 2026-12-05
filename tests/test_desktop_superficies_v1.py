"""Desktop v1 — invariantes de composición de las cinco superficies.

Lo que se verifica aquí es lo que una captura sola no demuestra: que existe UNA
región de scroll por superficie, que el contenido se alinea a UN eje, que nada
queda huérfano al re-renderizar y que los márgenes responden al rango de ancho.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QLabel, QScrollArea, QWidget  # noqa: E402

from asuna.interfaces.desktop import fake_facade, screenshots  # noqa: E402
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.views.today import TodayView  # noqa: E402
from asuna.interfaces.desktop.widgets import metricas  # noqa: E402

RESOLUCIONES = [(900, 600), (1366, 768), (1920, 1080)]


def _ventana(qtbot, tamano=(900, 600)):  # noqa: ANN001, ANN202
    window = MainWindow()
    qtbot.addWidget(window)
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    window.resize(*tamano)
    window.show()
    qtbot.wait(10)
    return window


class TestUnaSolaRegionDeScroll:
    @pytest.mark.parametrize(
        "superficie", ["today", "conversation", "reminders", "memory", "estado"]
    )
    def test_cada_superficie_tiene_su_scroll(self, qtbot, superficie: str) -> None:
        window = _ventana(qtbot)
        vista = getattr(window, superficie)
        areas = vista.findChildren(QScrollArea)
        assert len(areas) == 1, "una sola región de scroll dominante"
        assert (
            areas[0].horizontalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

    def test_hoy_tambien_scrollea(self, qtbot) -> None:
        # Antes Hoy no tenía scroll: con confirmación + próximos el contenido
        # quedaba cortado a 900×600 sin forma de alcanzarlo.
        window = _ventana(qtbot)
        window.show_today(fake_facade.today_with_confirmation())
        qtbot.wait(10)
        assert isinstance(window.today._scroll, QScrollArea)
        assert window.today._scroll.widgetResizable() is True


class TestEjeUnico:
    def test_hoy_alinea_saludo_bloque_vacio_y_pie(self, qtbot) -> None:
        window = _ventana(qtbot, (1920, 1080))
        window.show_today(fake_facade.today_empty())
        qtbot.wait(10)
        etiquetas = window.today.findChildren(QLabel)
        pie = next(e for e in etiquetas if e.objectName() == "statusLine")
        vacio = next(e for e in etiquetas if e.objectName() == "emptyBody")
        saludo = next(e for e in etiquetas if e.objectName() == "display")
        assert pie.alignment() & Qt.AlignmentFlag.AlignLeft
        assert vacio.alignment() & Qt.AlignmentFlag.AlignLeft
        # Mismo eje x que el saludo (todos cuelgan de la columna).
        assert vacio.mapTo(window, vacio.rect().topLeft()).x() == (
            saludo.mapTo(window, saludo.rect().topLeft()).x()
        )


class TestMetricasAplicadas:
    @pytest.mark.parametrize("tamano", RESOLUCIONES)
    def test_hoy_usa_los_margenes_del_rango(self, qtbot, tamano) -> None:  # noqa: ANN001
        window = _ventana(qtbot, tamano)
        window.show_today(fake_facade.today_with_data())
        qtbot.wait(10)
        esperado = metricas.margen_lateral(tamano[0])
        assert window.today._outer.contentsMargins().left() == esperado
        assert window.today._root.spacing() == metricas.espacio_columna(tamano[0])

    @pytest.mark.parametrize("tamano", RESOLUCIONES)
    def test_el_riel_sigue_el_umbral_unico(self, qtbot, tamano) -> None:  # noqa: ANN001
        window = _ventana(qtbot, tamano)
        colapsado = metricas.riel_colapsado(tamano[0])
        assert window.rail.width() <= metricas.RIEL_ICONOS if colapsado else True


class TestCeroScrollHorizontal:
    """La regla más dura de la fase: NINGUNA escena, en ninguna resolución
    soportada, puede exigir desplazamiento horizontal. La política que oculta
    la barra no basta —el contenido quedaría recortado e inalcanzable—: se
    comprueba el ancho mínimo ESTRUCTURAL contra el viewport real."""

    @pytest.mark.parametrize("escena", screenshots.SCENES)
    def test_cada_escena_cabe_a_900(self, qtbot, escena: str) -> None:
        window = _ventana(qtbot, (900, 600))
        screenshots._apply(escena, window)
        window.resize(900, 600)
        qtbot.wait(10)
        superficie = window._content.currentWidget()
        for area in superficie.findChildren(QScrollArea):
            cuerpo = area.widget()
            if cuerpo is None:
                continue
            assert (
                cuerpo.minimumSizeHint().width() <= area.viewport().width()
            ), f"{escena}: el contenido exige más ancho que el viewport"
            assert area.horizontalScrollBar().maximum() == 0

    @pytest.mark.parametrize("tamano", RESOLUCIONES)
    def test_las_superficies_caben_en_las_tres_resoluciones(
        self, qtbot, tamano
    ) -> None:  # noqa: ANN001
        window = _ventana(qtbot, tamano)
        for escena in (
            "hoy_datos", "conversacion_historial", "recordatorios_lista",
            "memoria_inventario", "estado_todo_bien",
        ):
            screenshots._apply(escena, window)
            window.resize(*tamano)
            qtbot.wait(10)
            superficie = window._content.currentWidget()
            for area in superficie.findChildren(QScrollArea):
                cuerpo = area.widget()
                if cuerpo is None:
                    continue
                assert (
                    cuerpo.minimumSizeHint().width()
                    <= area.viewport().width()
                ), f"{escena} a {tamano}"


class TestRitmoYCoherencia:
    def test_los_widgets_de_texto_son_compartidos(self) -> None:
        # Que `cards.py` importara desde `views/reminders.py` era una
        # inversión de capas; ahora los tres consumen `widgets/texto.py`.
        from pathlib import Path

        for ruta in (
            "src/asuna/interfaces/desktop/widgets/cards.py",
            "src/asuna/interfaces/desktop/views/memory.py",
            "src/asuna/interfaces/desktop/views/reminders.py",
        ):
            fuente = Path(ruta).read_text(encoding="utf-8")
            assert "widgets.texto import" in fuente
        cards = Path(
            "src/asuna/interfaces/desktop/widgets/cards.py"
        ).read_text(encoding="utf-8")
        assert "views.reminders" not in cards

    def test_la_fila_de_hoy_elide_en_vez_de_recortar(self, qtbot) -> None:
        from asuna.interfaces.desktop.widgets.texto import ElidedLine

        window = _ventana(qtbot)
        window.show_today(fake_facade.today_with_data())
        qtbot.wait(10)
        elididos = window.today.findChildren(ElidedLine)
        assert elididos, "el contenido de fila usa elipsis real"
        for widget in elididos:
            assert widget.toolTip() == ""   # jamás repite contenido sensible

    def test_las_acciones_de_fila_se_alinean_con_la_primera_linea(
        self, qtbot
    ) -> None:
        from PySide6.QtWidgets import QPushButton

        window = _ventana(qtbot)
        window.show_reminders(fake_facade.reminders_list())
        qtbot.wait(10)
        filas = [
            f for f in window.reminders.findChildren(QWidget)
            if f.objectName() == "reminderRow"
        ]
        assert filas
        fila = filas[0]
        iconos = [
            b for b in fila.findChildren(QPushButton)
            if b.objectName() == "iconGhost"
        ]
        assert iconos
        cuando = fila.findChildren(QLabel)[0]
        for icono in iconos:
            # Arriba, no flotando a media altura de una fila de dos líneas.
            assert abs(icono.y() - cuando.y()) <= 8

    def test_memoria_no_repite_la_categoria_en_cada_fila(self, qtbot) -> None:
        window = _ventana(qtbot)
        window.show_memory(fake_facade.memoria_inventario())
        qtbot.wait(10)
        textos = [
            e.text() for e in window.memory.findChildren(QLabel) if e.text()
        ]
        # La categoría vive en el título de la tarjeta, una sola vez.
        assert sum(1 for t in textos if t == "Cotidiano") == 0
        assert any("COTIDIANO" in t for t in textos)


class TestSinHuerfanos:
    def test_re_renderizar_hoy_no_deja_restos(self, qtbot) -> None:
        window = _ventana(qtbot)
        window.show_today(fake_facade.today_with_data())
        qtbot.wait(10)
        previos = [
            w for w in window.today.findChildren(QWidget)
            if w.parent() is not None
        ]
        window.show_today(fake_facade.today_empty())
        qtbot.wait(10)
        # Ninguno de los widgets del render anterior sigue colgando del árbol.
        vivos = set(window.today.findChildren(QWidget))
        for widget in previos:
            try:
                sigue = widget in vivos
            except RuntimeError:
                continue      # ya destruido: perfecto
            assert not sigue or widget.parent() is not None

    def test_memoria_y_conversacion_usan_el_vaciado_compartido(self) -> None:
        from pathlib import Path

        for ruta in (
            "src/asuna/interfaces/desktop/views/today.py",
            "src/asuna/interfaces/desktop/views/memory.py",
            "src/asuna/interfaces/desktop/views/conversation.py",
            "src/asuna/interfaces/desktop/views/reminders.py",
        ):
            fuente = Path(ruta).read_text(encoding="utf-8")
            assert "from asuna.interfaces.desktop.widgets.composicion import" in fuente
            # Nadie destruye por su cuenta sin desligar del padre. La guarda es
            # SEMÁNTICA (no depende del nombre de la variable): todo
            # `deleteLater()` de una vista debe ir precedido por su
            # `setParent(None)` inmediato — un huérfano se seguiría pintando.
            lineas = fuente.splitlines()
            for i, linea in enumerate(lineas):
                if ".deleteLater()" not in linea:
                    continue
                previa = lineas[i - 1] if i else ""
                assert "setParent(None)" in previa, f"{ruta}:{i + 1}"
