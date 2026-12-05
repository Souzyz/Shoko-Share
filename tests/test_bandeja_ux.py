"""UX y accesibilidad de la bandeja (microcommit tras el diagnóstico C10.7).

Dos hallazgos humanos demostrados por la reproducción con hitos:

- P1 visual: el QMenu de la bandeja no tenía estilo propio — popup con fondo
  claro/nativo heredando texto claro de `QWidget {{ color: … }}`: «Abrir
  ASUNA»/«Cerrar ASUNA» ilegibles. Corrección: QSS limitado a
  `QMenu#trayMenu` con tokens Brasa.
- ✕ / Alt+F4 / «Cerrar ventana» de la barra de tareas OCULTAN por diseño y
  el proceso sigue vivo; sin explicación se lee como «ASUNA no cierra».
  Corrección: aviso ÚNICO de bandeja en el primer ocultamiento + tooltip con
  el gesto real.

Aquí no se muestra ningún mensaje real: el backend se dobla siempre.
"""

from __future__ import annotations

import re

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QMenu  # noqa: E402

from asuna import __version__  # noqa: E402
from asuna.interfaces.desktop import app as app_module  # noqa: E402
from asuna.interfaces.desktop.app import (  # noqa: E402
    TRAY_HIDE_TEXT,
    TRAY_HIDE_TITLE,
    avisar_primer_ocultamiento,
)
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.theme import TOKENS, build_qss  # noqa: E402


@pytest.fixture()
def window(qtbot):  # noqa: ANN201
    w = MainWindow()
    qtbot.addWidget(w)
    return w


def _tray(window):  # noqa: ANN001, ANN202
    state: dict[str, object] = {}
    tray = app_module._install_tray(
        QApplication.instance(), window, state, lambda: None
    )
    return tray, state


def _bloque_tray_menu(qss: str) -> str:
    inicio = qss.index("QMenu#trayMenu")
    fin = qss.index('"""') if '"""' in qss[inicio:] else len(qss)
    return qss[inicio:fin]


def _hex_a_rgb(color: str) -> tuple[float, float, float]:
    color = color.lstrip("#")
    return tuple(int(color[i : i + 2], 16) / 255.0 for i in (0, 2, 4))


def _luminancia(rgb: tuple[float, float, float]) -> float:
    def canal(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (canal(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contraste(hex_a: str, hex_b: str) -> float:
    la = _luminancia(_hex_a_rgb(hex_a))
    lb = _luminancia(_hex_a_rgb(hex_b))
    claro, oscuro = max(la, lb), min(la, lb)
    return (claro + 0.05) / (oscuro + 0.05)


class BandejaFalsa:
    """Backend doblado: registra las solicitudes; jamás muestra nada."""

    def __init__(self, *, falla: bool = False) -> None:
        self.mensajes: list[tuple[str, str]] = []
        self._falla = falla

    def showMessage(self, titulo: str, texto: str) -> None:  # noqa: N802
        if self._falla:
            raise RuntimeError("backend sin soporte sintético")
        self.mensajes.append((titulo, texto))


class TestMenuLegible:
    def test_identificador_y_nombre_accesible(self, qtbot, window) -> None:
        tray, _state = _tray(window)
        menu = tray.contextMenu()
        assert menu.objectName() == "trayMenu"
        assert menu.accessibleName() == "Menú de Shoko"

    def test_qss_limitado_a_trayMenu(self) -> None:
        qss = build_qss()
        assert "QMenu#trayMenu" in qss
        # Ninguna regla global de QMenu: solo el menú de la bandeja.
        for encabezado in re.findall(r"QMenu[^{]*\{", qss):
            assert "#trayMenu" in encabezado, encabezado

    def test_fondo_y_texto_distintos_con_contraste_suficiente(self) -> None:
        # Estados OPERABLES (normal y seleccionado): AA real >= 4.5 con
        # text_primary sobre bg_surface/bg_raised. Los items DESHABILITADOS
        # están exentos de 1.4.3 por WCAG (controles inactivos); aun así se
        # exige perceptibilidad clara (>= 3.0) con el token Brasa existente
        # (text_disabled/bg_surface mide 4.4998:1 — el diseño lo calibró a AA
        # y la fórmula estricta lo deja una diezmilésima por debajo).
        assert TOKENS["bg_surface"] != TOKENS["text_primary"]
        assert _contraste(TOKENS["text_primary"], TOKENS["bg_surface"]) >= 4.5
        assert _contraste(TOKENS["text_primary"], TOKENS["bg_raised"]) >= 4.5
        assert _contraste(TOKENS["text_disabled"], TOKENS["bg_surface"]) >= 3.0

    def test_reglas_explicitas_de_cada_estado(self) -> None:
        bloque = _bloque_tray_menu(build_qss())
        assert f"background-color: {TOKENS['bg_surface']}" in bloque
        assert f"color: {TOKENS['text_primary']}" in bloque
        assert TOKENS["line_strong"] in bloque          # borde del popup
        assert "QMenu#trayMenu::item {" in bloque
        assert "background: transparent" in bloque
        assert "QMenu#trayMenu::item:selected {" in bloque
        assert f"background-color: {TOKENS['bg_raised']}" in bloque
        assert "QMenu#trayMenu::item:disabled {" in bloque
        assert f"color: {TOKENS['text_disabled']}" in bloque
        assert "QMenu#trayMenu::separator {" in bloque
        assert TOKENS["line"] in bloque
        assert "border-radius" in bloque                # esquinas Brasa

    def test_sin_colores_nuevos(self) -> None:
        # Todo color del bloque es un token Brasa existente (o transparent).
        bloque = _bloque_tray_menu(build_qss())
        valores = set(TOKENS.values())
        for color in re.findall(r"#[0-9A-Fa-f]{6}|rgba?\([^)]*\)", bloque):
            assert color in valores, color

    def test_items_de_al_menos_32px_y_textos_exactos(self, qtbot) -> None:
        # Menú REAL con el QSS real: cada acción ocupa >= 32 px de alto y los
        # textos se conservan byte a byte.
        menu = QMenu()
        menu.setObjectName("trayMenu")
        menu.setStyleSheet(build_qss())
        qtbot.addWidget(menu)
        abrir = menu.addAction("Abrir Shoko")
        menu.addSeparator()
        cerrar = menu.addAction("Cerrar Shoko")
        menu.adjustSize()
        assert menu.actionGeometry(abrir).height() >= 32
        assert menu.actionGeometry(cerrar).height() >= 32
        assert [a.text() for a in menu.actions() if a.text()] == [
            "Abrir Shoko", "Cerrar Shoko",
        ]

    def test_acciones_reales_textos_y_conexiones(self, qtbot, window) -> None:
        recibido: list[str] = []
        state: dict[str, object] = {}
        tray = app_module._install_tray(
            QApplication.instance(), window, state,
            lambda: recibido.append("cerrar"),
        )
        acciones = [a for a in tray.contextMenu().actions() if a.text()]
        assert [a.text() for a in acciones] == [
            "Abrir Shoko", "Reducir movimiento (esta sesión)", "Mostrar avatar",
            "Modo compañía · flotante", "Cerrar Shoko",
        ]
        separadores = [
            a for a in tray.contextMenu().actions() if a.isSeparator()
        ]
        assert len(separadores) == 1
        # Avatar añade una acción, pero el cierre conserva su consumidor exacto.
        assert acciones[2] is window.avatar_action
        assert acciones[3] is window.companion_action
        acciones[4].trigger()
        assert recibido == ["cerrar"]     # «Cerrar ASUNA» → callback exacto
        window.hide()
        acciones[0].trigger()             # «Abrir ASUNA» → showNormal
        assert window.isVisible()


class TestPrimerOcultamiento:
    def test_primera_vez_avisa_con_titulo_y_texto_exactos(self) -> None:
        bandeja = BandejaFalsa()
        state: dict[str, object] = {}
        assert avisar_primer_ocultamiento(state, bandeja) is True
        assert bandeja.mensajes == [(TRAY_HIDE_TITLE, TRAY_HIDE_TEXT)]
        assert TRAY_HIDE_TITLE == "Shoko"
        assert TRAY_HIDE_TEXT == (
            "Sigo aquí en la bandeja. Para cerrar Shoko, haz clic derecho "
            "en este icono y elige «Cerrar Shoko»."
        )

    def test_repeticiones_no_avisan(self) -> None:
        bandeja = BandejaFalsa()
        state: dict[str, object] = {}
        avisar_primer_ocultamiento(state, bandeja)
        assert avisar_primer_ocultamiento(state, bandeja) is False
        assert avisar_primer_ocultamiento(state, bandeja) is False
        assert len(bandeja.mensajes) == 1

    def test_fallo_del_backend_degrada_sin_romper_y_sin_reintentar(self) -> None:
        rota = BandejaFalsa(falla=True)
        state: dict[str, object] = {}
        assert avisar_primer_ocultamiento(state, rota) is True  # no propaga
        # La intención quedó marcada ANTES del backend: jamás se reintenta.
        sana = BandejaFalsa()
        assert avisar_primer_ocultamiento(state, sana) is False
        assert sana.mensajes == []

    def test_sin_bandeja_marca_la_intencion_sin_romper(self) -> None:
        state: dict[str, object] = {}
        assert avisar_primer_ocultamiento(state, None) is True
        assert avisar_primer_ocultamiento(state, None) is False

    def test_estructural_hide_avisa_y_quit_no(self) -> None:
        # En run_desktop: la rama "hide" de on_close pide el aviso DESPUÉS de
        # ocultar; on_quit (cierre real desde la QAction) ejecuta UNA limpieza
        # y jamás toca el aviso.
        import inspect

        fuente = inspect.getsource(app_module.run_desktop)
        pos_hide = fuente.index('if decision == "hide":')
        pos_ocultar = fuente.index("window.hide()", pos_hide)
        pos_aviso = fuente.index("avisar_primer_ocultamiento(", pos_ocultar)
        pos_else = fuente.index("on_quit()", pos_aviso)
        assert pos_hide < pos_ocultar < pos_aviso < pos_else
        pos_onquit = fuente.index("def on_quit()")
        cuerpo_onquit = fuente[
            pos_onquit : fuente.index("def ", pos_onquit + 10)
        ]
        assert "avisar_primer_ocultamiento" not in cuerpo_onquit
        assert "spawn(_shutdown_and_quit())" in cuerpo_onquit

    def test_tooltip_exacto(self, qtbot, window) -> None:
        tray, _state = _tray(window)
        assert (
            tray.toolTip() == f"Shoko {__version__} · clic derecho para cerrar"
        )


class TestHitosIntactos:
    def test_los_hitos_del_cierre_no_cambian(self) -> None:
        # El aviso y el QSS no tocan la maquinaria demostrada del cierre: los
        # marcadores del diagnóstico siguen presentes en sus cuatro módulos
        # (la suite de test_desktop_cierre_hitos verifica además el ORDEN
        # completo con lifecycle, AppContext y Database reales).
        from pathlib import Path

        import asuna.app as modulo_app
        import asuna.interfaces.desktop.lifecycle as modulo_lifecycle
        import asuna.storage.db as modulo_db

        fuente_desktop = Path(app_module.__file__).read_text(encoding="utf-8")
        assert 'hito("ui.entrada")' in fuente_desktop
        assert 'hito("permiso_definitivo.inicio")' in fuente_desktop
        assert 'hito("app_quit.fin")' in fuente_desktop
        fuente_lifecycle = Path(modulo_lifecycle.__file__).read_text(
            encoding="utf-8"
        )
        assert 'hito("lifecycle.shutdown.entrada")' in fuente_lifecycle
        assert 'hito("mutex.liberacion.fin")' in fuente_lifecycle
        fuente_core = Path(modulo_app.__file__).read_text(encoding="utf-8")
        assert 'hito("appcontext.db.inicio")' in fuente_core
        fuente_db = Path(modulo_db.__file__).read_text(encoding="utf-8")
        assert 'hito("db.executor.shutdown_fin")' in fuente_db
