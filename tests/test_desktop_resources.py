"""Pruebas del cargador de recursos y del icono de aplicación (C10.6, commit 2).

Cubren: resolución PURA dev/congelado, independencia del CWD, rutas con
espacios y Unicode, errores tipados sin rutas privadas, catálogo completo
contra el paquete real, QIcon multirresolución, icono de ventana establecido
y conmutado SOLO por la señal honesta existente (`set_ember`), e icono real
de la bandeja.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from asuna.interfaces.desktop import resources
from asuna.interfaces.desktop.resources import (
    CATALOG,
    ICON_ICO,
    ICON_SIZES,
    ResourceError,
    assets_dir,
    icon_png_name,
    load_app_icon,
    resolve_assets_dir,
    resource_path,
    state_png_name,
)

REPO = Path(__file__).resolve().parents[1]


class TestResolucionPura:
    def test_desarrollo_ancla_al_modulo(self, tmp_path: Path) -> None:
        module_dir = tmp_path / "pkg"
        resolved = resolve_assets_dir(
            frozen=False, bundle_root=None, module_dir=module_dir
        )
        assert resolved == module_dir / "assets"

    def test_congelado_ancla_al_bundle_con_ruta_de_paquete(
        self, tmp_path: Path
    ) -> None:
        bundle = tmp_path / "onedir" / "_internal"
        resolved = resolve_assets_dir(
            frozen=True, bundle_root=bundle, module_dir=tmp_path / "otro"
        )
        assert resolved == (
            bundle / "asuna" / "interfaces" / "desktop" / "assets"
        )

    def test_congelado_sin_bundle_cae_al_modulo(self, tmp_path: Path) -> None:
        module_dir = tmp_path / "pkg"
        resolved = resolve_assets_dir(
            frozen=True, bundle_root=None, module_dir=module_dir
        )
        assert resolved == module_dir / "assets"

    def test_independiente_del_cwd(self, tmp_path: Path, monkeypatch) -> None:
        before = assets_dir()
        monkeypatch.chdir(tmp_path)
        assert assets_dir() == before
        assert before.is_dir()

    def test_bundle_root_viene_del_contrato_de_locations(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        # El detalle _MEIPASS vive SOLO en config.locations (mismo contrato
        # que sys.frozen); assets_dir lo recibe ya resuelto.
        import sys

        from asuna.config.locations import frozen_bundle_root

        assert frozen_bundle_root() is None  # suite: no congelada
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
        assert frozen_bundle_root() == tmp_path


class TestCatalogo:
    def test_todo_el_catalogo_existe_en_el_paquete(self) -> None:
        for name in sorted(CATALOG):
            path = resource_path(name)
            assert path.is_file()

    def test_catalogo_cubre_ico_nueve_tamanos_y_estados(self) -> None:
        assert ICON_ICO in CATALOG
        assert {icon_png_name(s) for s in ICON_SIZES} <= CATALOG
        assert {state_png_name(s) for s in ("atencion", "sin_conexion")} <= CATALOG
        assert len(CATALOG) == 12

    def test_nombre_desconocido_rechazado_sin_rutas(self) -> None:
        with pytest.raises(ResourceError) as exc:
            resource_path("iconos/../../secreto.png")
        message = str(exc.value)
        assert "secreto.png" in message
        assert "\\" not in message and ":" not in message.replace(
            "ASUNA:", ""
        )

    def test_recurso_ausente_error_seguro_sin_ruta_absoluta(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ResourceError) as exc:
            resource_path(ICON_ICO, base=tmp_path)
        message = str(exc.value)
        assert ICON_ICO in message
        assert str(tmp_path) not in message
        assert "\\" not in message

    def test_base_con_espacios_y_unicode(self, tmp_path: Path) -> None:
        base = tmp_path / "ruta con espacios ñá 日本"
        (base / "iconos").mkdir(parents=True)
        shutil.copy(
            resource_path(icon_png_name(16)), base / "iconos"
        )
        resolved = resource_path(icon_png_name(16), base=base)
        assert resolved.is_file()
        assert " " in str(resolved)


class TestIconoAplicacion:
    def test_icono_normal_multirresolucion(self, qtbot) -> None:
        # qtbot garantiza una QApplication viva: availableSizes carga pixmaps.
        icon = load_app_icon("normal")
        assert not icon.isNull()
        sizes = {s.width() for s in icon.availableSizes()}
        assert {256, 128, 64, 48, 40, 32, 24, 20, 16} <= sizes

    def test_iconos_de_estado(self, qtbot) -> None:
        for state in ("atencion", "sin_conexion"):
            icon = load_app_icon(state)
            assert not icon.isNull()
            assert 256 in {s.width() for s in icon.availableSizes()}

    def test_estado_desconocido_rechazado(self) -> None:
        with pytest.raises(ResourceError):
            load_app_icon("triste")

    def test_importar_resources_no_arrastra_qt(self, tmp_path: Path) -> None:
        # La CLI de consola importa este módulo sin pagar PySide6: solo
        # `load_app_icon` lo importa de forma perezosa.
        code = (
            "import sys\n"
            "import asuna.interfaces.desktop.resources\n"
            "sys.exit(1 if any(m.startswith('PySide6') for m in sys.modules)"
            " else 0)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr


class TestVentanaYBandeja:
    def test_icono_de_ventana_establecido(self, qtbot) -> None:
        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        assert not window.windowIcon().isNull()
        assert 256 in {s.width() for s in window.windowIcon().availableSizes()}

    def test_set_ember_conmuta_el_icono_por_la_senal_honesta(self, qtbot) -> None:
        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        normal_key = window.windowIcon().cacheKey()
        window.set_ember("sin_conexion")
        offline_key = window.windowIcon().cacheKey()
        assert offline_key != normal_key
        window.set_ember("atencion")
        atencion_key = window.windowIcon().cacheKey()
        assert atencion_key not in (normal_key, offline_key)
        window.set_ember("serena")
        assert window.windowIcon().cacheKey() != offline_key
        assert window._icon_state == "normal"

    def test_estados_sin_mapa_no_cambian_el_icono(self, qtbot) -> None:
        # pensando/pausada siguen mostrando el icono normal (sin churn:
        # el QIcon solo se reconstruye cuando el estado mapeado cambia).
        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        normal_key = window.windowIcon().cacheKey()
        window.set_ember("pensando")
        assert window.windowIcon().cacheKey() == normal_key
        window.set_ember("pausada")
        assert window.windowIcon().cacheKey() == normal_key

    def test_icono_de_bandeja_es_el_real(self, qtbot) -> None:
        from asuna.interfaces.desktop.app import _tray_icon

        icon = _tray_icon()
        assert not icon.isNull()
        assert 256 in {s.width() for s in icon.availableSizes()}

    def test_fallo_de_assets_no_tumba_la_ventana(self, qtbot, monkeypatch) -> None:
        from asuna.interfaces.desktop import main_window as mw

        def _broken(state="normal", *, base=None):  # noqa: ANN001, ANN202
            raise ResourceError("Falta el recurso empaquetado: asuna.ico")

        monkeypatch.setattr(mw, "load_app_icon", _broken)
        window = mw.MainWindow()
        qtbot.addWidget(window)
        window.set_ember("sin_conexion")  # tampoco revienta al conmutar
        assert window._icon_state == ""


class TestSinRutasPrivadas:
    def test_modulos_nuevos_sin_rutas_personales(self) -> None:
        for relative in (
            "src/asuna/interfaces/desktop/resources.py",
            "src/asuna/interfaces/desktop/launcher.py",
        ):
            text = (REPO / relative).read_text(encoding="utf-8").lower()
            assert "c:\\users" not in text and "usuario-ejemplo" not in text
