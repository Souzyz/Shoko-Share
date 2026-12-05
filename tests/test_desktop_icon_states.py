"""Estados del icono sincronizados en ventana, QApplication y bandeja
(C10.6, auditoría MC2). Una ÚNICA fuente honesta: `MainWindow.set_ember`
mapea el estado y `icon_state_changed` lo relaya; la bandeja se instala una
sola vez, adopta el estado vigente aunque llegue tarde, no se recrea por
cambio y degrada fail-open con assets rotos.
"""

from __future__ import annotations

import pytest

from asuna.interfaces.desktop import app as app_module
from asuna.interfaces.desktop import resources as resources_module
from asuna.interfaces.desktop.main_window import MainWindow
from asuna.interfaces.desktop.resources import ResourceError, load_app_icon


def _pix(icon, size: int = 64):  # noqa: ANN001, ANN202
    return icon.pixmap(size, size).toImage()


def _misma_imagen(icon_a, icon_b) -> bool:  # noqa: ANN001
    return _pix(icon_a) == _pix(icon_b)


@pytest.fixture()
def window(qtbot):  # noqa: ANN201
    w = MainWindow()
    qtbot.addWidget(w)
    return w


class TestVentana:
    def test_normal_offline_normal_con_senal(self, window) -> None:
        emitidos: list[str] = []
        window.icon_state_changed.connect(emitidos.append)
        assert window.icon_state() == "normal"
        window.set_ember("sin_conexion")
        assert window.icon_state() == "sin_conexion"
        assert _misma_imagen(window.windowIcon(), load_app_icon("sin_conexion"))
        window.set_ember("serena")
        assert window.icon_state() == "normal"
        assert _misma_imagen(window.windowIcon(), load_app_icon("normal"))
        assert emitidos == ["sin_conexion", "normal"]

    def test_atencion_solo_si_una_fuente_real_la_emite(self, window) -> None:
        # No se inventa: el mapa la soporta, pero únicamente set_ember (la
        # señal honesta) puede llegar a emitirla.
        window.set_ember("atencion")
        assert window.icon_state() == "atencion"
        assert _misma_imagen(window.windowIcon(), load_app_icon("atencion"))

    def test_estados_sin_mapa_no_emiten(self, window) -> None:
        emitidos: list[str] = []
        window.icon_state_changed.connect(emitidos.append)
        window.set_ember("pensando")
        window.set_ember("pausada")
        window.set_ember("serena")
        assert emitidos == []  # todos mapean a "normal": sin cambio, sin churn


class TestQApplication:
    def test_apply_app_icon_por_estado(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        app_module._apply_app_icon(app, "sin_conexion")
        assert _misma_imagen(app.windowIcon(), load_app_icon("sin_conexion"))
        app_module._apply_app_icon(app, "normal")
        assert _misma_imagen(app.windowIcon(), load_app_icon("normal"))

    def test_run_desktop_conecta_la_senal_una_vez(self) -> None:
        # Cableado estructural: QApplication sigue icon_state_changed (la
        # misma señal honesta), conectado una sola vez por proceso.
        import inspect

        source = inspect.getsource(app_module.run_desktop)
        assert "icon_state_changed.connect" in source
        assert "_apply_app_icon(app, estado)" in source


class TestBandeja:
    def test_sigue_normal_offline_normal(self, qtbot, window) -> None:
        from PySide6.QtWidgets import QApplication

        state: dict[str, object] = {"tray": None}
        state.pop("tray")
        tray = app_module._install_tray(
            QApplication.instance(), window, state, lambda: None
        )
        assert _misma_imagen(tray.icon(), load_app_icon("normal"))
        window.set_ember("sin_conexion")
        assert _misma_imagen(tray.icon(), load_app_icon("sin_conexion"))
        window.set_ember("serena")
        assert _misma_imagen(tray.icon(), load_app_icon("normal"))

    def test_atencion_en_bandeja(self, qtbot, window) -> None:
        from PySide6.QtWidgets import QApplication

        state: dict[str, object] = {}
        tray = app_module._install_tray(
            QApplication.instance(), window, state, lambda: None
        )
        window.set_ember("atencion")
        assert _misma_imagen(tray.icon(), load_app_icon("atencion"))

    def test_bandeja_tardia_adopta_el_estado_vigente(self, qtbot, window) -> None:
        from PySide6.QtWidgets import QApplication

        window.set_ember("sin_conexion")  # ANTES de instalar la bandeja
        state: dict[str, object] = {}
        tray = app_module._install_tray(
            QApplication.instance(), window, state, lambda: None
        )
        assert _misma_imagen(tray.icon(), load_app_icon("sin_conexion"))

    def test_sin_bandeja_el_estado_no_rompe(self, window) -> None:
        window.set_ember("sin_conexion")
        window.set_ember("serena")  # sin bandeja instalada: solo la ventana

    def test_idempotente_mismo_objeto_sin_conexiones_duplicadas(
        self, qtbot, window, monkeypatch
    ) -> None:
        from PySide6.QtWidgets import QApplication

        llamadas = {"n": 0}
        real = app_module._tray_icon

        def contando(estado="normal"):  # noqa: ANN001, ANN202
            llamadas["n"] += 1
            return real(estado)

        monkeypatch.setattr(app_module, "_tray_icon", contando)
        state: dict[str, object] = {}
        app = QApplication.instance()
        tray_a = app_module._install_tray(app, window, state, lambda: None)
        tray_b = app_module._install_tray(app, window, state, lambda: None)
        assert tray_a is tray_b  # MISMO QSystemTrayIcon: jamás se recrea
        assert state["tray"] is tray_a
        assert llamadas["n"] == 1  # solo el icono inicial de la instalación
        window.set_ember("sin_conexion")
        # Un cambio de estado = UNA actualización (cero conexiones duplicadas).
        assert llamadas["n"] == 2

    def test_tooltip_reporta_la_version_de_la_fuente_unica(
        self, qtbot, window
    ) -> None:
        # Versión de la fuente única + el gesto de cierre real (MC bandeja:
        # el diagnóstico C10.7 demostró que el gesto no era descubrible).
        from PySide6.QtWidgets import QApplication

        from asuna import __version__

        state: dict[str, object] = {}
        tray = app_module._install_tray(
            QApplication.instance(), window, state, lambda: None
        )
        # Checkpoint visible Shoko: el personaje nombra la bandeja; la versión
        # sigue viniendo de la fuente única técnica.
        assert tray.toolTip() == f"Shoko {__version__} · clic derecho para cerrar"

    def test_assets_rotos_fail_open_en_bandeja(
        self, qtbot, window, monkeypatch
    ) -> None:
        from PySide6.QtWidgets import QApplication

        def roto(state="normal", *, base=None):  # noqa: ANN001, ANN202
            raise ResourceError("Falta el recurso empaquetado: asuna.ico")

        monkeypatch.setattr(resources_module, "load_app_icon", roto)
        state: dict[str, object] = {}
        tray = app_module._install_tray(
            QApplication.instance(), window, state, lambda: None
        )
        assert not tray.icon().isNull()  # pixmap neutro de degradación
        window.set_ember("sin_conexion")  # el cambio tampoco revienta
        assert not tray.icon().isNull()
