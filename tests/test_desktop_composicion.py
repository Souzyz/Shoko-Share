"""Composición compartida (D1): vaciado sin huérfanos y métricas aplicadas.

El vaciado es el que evita widgets fantasma: retirar del layout no basta, el
widget sigue siendo hijo y se pinta encima con su geometría vieja.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import (  # noqa: E402
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.widgets import metricas  # noqa: E402
from asuna.interfaces.desktop.widgets.composicion import (  # noqa: E402
    a_la_izquierda,
    aplicar_metricas,
    limpiar,
)


class TestLimpiar:
    def test_los_widgets_quedan_sin_padre(self, qtbot) -> None:
        contenedor = QWidget()
        qtbot.addWidget(contenedor)
        lay = QVBoxLayout(contenedor)
        hijos = [QLabel("uno"), QPushButton("dos")]
        for h in hijos:
            lay.addWidget(h)
        assert all(h.parent() is contenedor for h in hijos)
        limpiar(lay)
        assert lay.count() == 0
        for h in hijos:
            assert h.parent() is None
            assert h.isVisible() is False

    def test_recursivo_en_sublayouts(self, qtbot) -> None:
        contenedor = QWidget()
        qtbot.addWidget(contenedor)
        lay = QVBoxLayout(contenedor)
        fila = QHBoxLayout()
        dentro = QLabel("dentro")
        fila.addWidget(dentro)
        lay.addLayout(fila)
        limpiar(lay)
        assert dentro.parent() is None

    def test_el_scrub_corre_antes_de_destruir(self, qtbot) -> None:
        contenedor = QWidget()
        qtbot.addWidget(contenedor)
        lay = QVBoxLayout(contenedor)
        etiqueta = QLabel("secreto")
        etiqueta.setToolTip("secreto")
        lay.addWidget(etiqueta)
        vistos: list[str] = []

        def scrub(w) -> None:  # noqa: ANN001
            vistos.append(w.text() if isinstance(w, QLabel) else "")
            if isinstance(w, QLabel):
                w.clear()
            w.setToolTip("")

        limpiar(lay, scrub)
        assert vistos == ["secreto"]      # se vio ANTES de limpiarlo
        assert etiqueta.text() == ""      # y quedó vacío de inmediato
        assert etiqueta.toolTip() == ""
        assert etiqueta.parent() is None

    def test_vaciar_dos_veces_no_falla(self, qtbot) -> None:
        contenedor = QWidget()
        qtbot.addWidget(contenedor)
        lay = QVBoxLayout(contenedor)
        lay.addWidget(QLabel("uno"))
        limpiar(lay)
        limpiar(lay)
        assert lay.count() == 0


class TestAlineacion:
    def test_a_la_izquierda_no_estira(self, qtbot) -> None:
        boton = QPushButton("Elegir otra fecha")
        holder = a_la_izquierda(boton)
        qtbot.addWidget(holder)
        holder.resize(800, 40)
        holder.show()
        qtbot.wait(10)
        assert boton.width() < 400          # conserva su tamaño natural
        assert boton.x() == 0               # pegado al eje izquierdo


class TestFilaFluida:
    def _fila(self, qtbot, anchos: list[int]):  # noqa: ANN001, ANN202
        from asuna.interfaces.desktop.widgets.composicion import fila_fluida

        botones = []
        for i, ancho in enumerate(anchos):
            boton = QPushButton(f"b{i}")
            boton.setFixedSize(ancho, 32)
            botones.append(boton)
        holder = fila_fluida(botones)
        qtbot.addWidget(holder)
        return holder, botones

    def test_en_una_linea_si_cabe(self, qtbot) -> None:
        holder, botones = self._fila(qtbot, [100, 100, 100])
        holder.resize(600, 200)
        holder.show()
        qtbot.wait(10)
        assert len({b.y() for b in botones}) == 1     # una sola fila
        assert botones[0].x() < botones[1].x() < botones[2].x()

    def test_envuelve_cuando_no_cabe(self, qtbot) -> None:
        holder, botones = self._fila(qtbot, [100, 100, 100])
        holder.resize(220, 200)
        holder.show()
        qtbot.wait(10)
        filas = sorted({b.y() for b in botones})
        assert len(filas) == 2
        assert botones[2].y() > botones[0].y()

    def test_nunca_encoge_un_objetivo(self, qtbot) -> None:
        # El contrato: envuelve, no achica. Los objetivos táctiles aguantan.
        holder, botones = self._fila(qtbot, [120, 120, 120, 120])
        holder.resize(200, 400)
        holder.show()
        qtbot.wait(10)
        for boton in botones:
            assert boton.width() == 120
            assert boton.height() >= metricas.OBJETIVO_MINIMO

    def test_el_alto_se_declara_por_ancho(self, qtbot) -> None:
        holder, _b = self._fila(qtbot, [100, 100, 100])
        layout = holder.layout()
        assert layout.hasHeightForWidth() is True
        estrecho = layout.heightForWidth(220)
        ancho = layout.heightForWidth(600)
        assert estrecho > ancho          # dos filas ocupan más que una

    def test_no_obliga_a_scroll_horizontal(self, qtbot) -> None:
        holder, _b = self._fila(qtbot, [100, 240, 100])
        # El mínimo es el elemento más ancho, nunca la suma.
        assert holder.layout().minimumSize().width() <= 240

    def test_es_determinista(self, qtbot) -> None:
        holder, botones = self._fila(qtbot, [100, 100, 100])
        holder.resize(220, 200)
        holder.show()
        qtbot.wait(10)
        primera = [(b.x(), b.y()) for b in botones]
        holder.resize(600, 200)
        holder.resize(220, 200)
        qtbot.wait(10)
        assert [(b.x(), b.y()) for b in botones] == primera


class TestVaciarConservando:
    def test_conserva_los_persistentes(self, qtbot) -> None:
        from asuna.interfaces.desktop.widgets.composicion import (
            vaciar_conservando,
        )

        contenedor = QWidget()
        qtbot.addWidget(contenedor)
        lay = QVBoxLayout(contenedor)
        transitorio = QLabel("va y viene")
        persistente = QPushButton("+5 min")
        lay.addWidget(transitorio)
        lay.addWidget(persistente)
        vaciar_conservando(lay, {persistente})
        assert lay.count() == 0
        assert persistente.parent() is None      # retirado, pero VIVO
        assert persistente.text() == "+5 min"
        lay.addWidget(persistente)               # se vuelve a colocar
        assert lay.count() == 1


class TestAplicarMetricas:
    def _superficie(self, qtbot):  # noqa: ANN001, ANN202
        contenedor = QWidget()
        qtbot.addWidget(contenedor)
        fila = QHBoxLayout(contenedor)
        columna = QVBoxLayout()
        fila.addLayout(columna)
        return contenedor, fila, columna

    @pytest.mark.parametrize("ancho", [900, 1366, 1920])
    def test_aplica_el_rango_correcto(self, qtbot, ancho: int) -> None:
        _c, fila, columna = self._superficie(qtbot)
        aplicar_metricas(ancho, fila_exterior=fila, columna_layout=columna)
        margenes = fila.contentsMargins()
        assert margenes.left() == metricas.margen_lateral(ancho)
        assert margenes.right() == metricas.margen_lateral(ancho)
        col = columna.contentsMargins()
        assert col.top() == metricas.margen_superior(ancho)
        assert col.bottom() == metricas.margen_inferior(ancho)
        assert columna.spacing() == metricas.espacio_columna(ancho)

    def test_es_idempotente(self, qtbot) -> None:
        _c, fila, columna = self._superficie(qtbot)
        aplicar_metricas(900, fila_exterior=fila, columna_layout=columna)
        primero = fila.contentsMargins().left()
        aplicar_metricas(900, fila_exterior=fila, columna_layout=columna)
        assert fila.contentsMargins().left() == primero
