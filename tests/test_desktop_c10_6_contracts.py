"""Contratos cruzados de C10.6 (commit 4). Amarran entre sí las piezas que
podrían divergir en silencio: nombres de EXE vs autostart, ruta de assets del
resolvedor vs layout real del paquete, tamaños del catálogo vs generador, y
documentación sin rutas privadas.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from asuna.interfaces.desktop import resources
from asuna.interfaces.desktop.autostart import GUI_EXE_NAME
from asuna.interfaces.desktop.resources import (
    CATALOG,
    ICON_SIZES,
    ResourceError,
    resolve_assets_dir,
    resource_path,
)

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"


def _load_generator():
    spec = importlib.util.spec_from_file_location(
        "generar_iconos", REPO / "packaging" / "generar_iconos.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestContratoEjecutables:
    def test_spec_produce_el_exe_que_autostart_exige(self) -> None:
        # resolve_gui_target apunta al ASUNA.exe hermano: el spec DEBE
        # producir exactamente ese nombre (y una consola con nombre distinto).
        text = (REPO / "packaging" / "asuna.spec").read_text(encoding="utf-8")
        gui_base = GUI_EXE_NAME.removesuffix(".exe")
        assert f'name="{gui_base}"' in text
        assert 'name="asuna-consola"' in text
        assert gui_base != "asuna-consola"


class TestContratoDeRutas:
    def test_resolvedor_congelado_refleja_el_layout_real_del_paquete(
        self, tmp_path: Path
    ) -> None:
        # La ruta que el resolvedor arma bajo _MEIPASS debe ser EXACTAMENTE la
        # ruta relativa real de assets/ dentro de src (que es lo que
        # collect_data_files reproduce en el bundle). Si alguien mueve la
        # carpeta sin actualizar el resolvedor, esto revienta.
        real_assets = Path(resources.__file__).resolve().parent / "assets"
        relative = real_assets.relative_to(SRC)
        resolved = resolve_assets_dir(
            frozen=True, bundle_root=tmp_path, module_dir=tmp_path / "x"
        )
        assert resolved == tmp_path / relative

    def test_catalogo_sin_rutas_absolutas_ni_padres(self) -> None:
        for name in CATALOG:
            assert not name.startswith(("/", "\\"))
            assert ".." not in name
            assert ":" not in name

    def test_variante_con_backslash_rechazada(self) -> None:
        with pytest.raises(ResourceError):
            resource_path("iconos\\asuna_icono_normal_16.png")


class TestContratoDeTamanos:
    def test_catalogo_y_generador_comparten_los_nueve_tamanos(self) -> None:
        generator = _load_generator()
        assert tuple(ICON_SIZES) == tuple(generator.ICO_SIZES)

    def test_escalera_completa_de_windows(self) -> None:
        # Redibujos/optimizaciones para TODOS los tamaños pedidos por C10.6.
        assert set(ICON_SIZES) == {256, 128, 64, 48, 40, 32, 24, 20, 16}


class TestDocumentacion:
    def test_doc_de_empaquetado_existe_y_es_honesta(self) -> None:
        text = (REPO / "docs" / "desktop_empaquetado.md").read_text(
            encoding="utf-8"
        )
        # Honestidad multirresolución y límites vigentes documentados.
        assert "NO un redibujo manual" in text
        assert "sin push" in text.lower()
        lowered = text.lower()
        assert "c:\\users\\" not in lowered and "usuario-ejemplo" not in lowered
