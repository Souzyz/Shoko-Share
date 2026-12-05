"""Pruebas del sistema de icono Windows de ASUNA (C10.6, commit 1).

Cubren: hashes byte-idénticos de los maestros aprobados, dimensiones y alpha
real de todos los derivados, ausencia de fringe verde/chroma, supervivencia
de la identidad a 16 px (silueta circular, bloque ember, punto cobre), y la
estructura REAL del `.ico` multiframe leída del archivo (no basta con la
extensión). También la reproducibilidad del pipeline y la ausencia de rutas
privadas en la nota de procedencia y el generador.
"""

from __future__ import annotations

import hashlib
import importlib.util
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MASTERS = REPO / "packaging" / "iconos"
ASSETS = REPO / "src" / "asuna" / "interfaces" / "desktop" / "assets"

# Hashes EXACTOS de los tres retratos P6 aprobados por el usuario y Pixel. Si alguno
# cambia, el asset dejó de ser el aprobado: la suite debe fallar.
APPROVED_HASHES = {
    "asuna_icono_normal_1254.png": (
        "839a14936588b666254ffddffd358cf437244716abe36e24888faa29c6dabdaa"
    ),
    "asuna_icono_atencion_1254.png": (
        "819257ded202befa4ecdf1104c154131f4808e6d8b38d46bc16e2b13aba66928"
    ),
    "asuna_icono_sin_conexion_1254.png": (
        "4faa5b23894adf40e29da9d8c055e42148f27890270350ce014ef01ae2a62d15"
    ),
}


def _load_generator():
    """Importa `packaging/generar_iconos.py` por ruta (no es un paquete)."""
    spec = importlib.util.spec_from_file_location(
        "generar_iconos", REPO / "packaging" / "generar_iconos.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


GEN = _load_generator()


def _image(path: Path):
    from PySide6.QtGui import QImage

    image = QImage(str(path))
    assert not image.isNull(), f"No se pudo cargar {path.name}"
    return image.convertToFormat(QImage.Format.Format_ARGB32)


def _derived_paths() -> list[Path]:
    return [
        ASSETS / "iconos" / f"asuna_icono_normal_{s}.png" for s in GEN.ICO_SIZES
    ] + [
        ASSETS / "iconos" / "asuna_icono_atencion_256.png",
        ASSETS / "iconos" / "asuna_icono_sin_conexion_256.png",
    ]


class TestMaestros:
    def test_copias_byte_identicas_a_los_aprobados(self) -> None:
        for name, expected in APPROVED_HASHES.items():
            digest = hashlib.sha256((MASTERS / name).read_bytes()).hexdigest()
            assert digest == expected, f"{name} ya no es el asset aprobado"

    def test_maestros_1254_rgba(self) -> None:
        for name in APPROVED_HASHES:
            image = _image(MASTERS / name)
            assert image.width() == 1254 and image.height() == 1254
            assert image.hasAlphaChannel()


class TestDerivados:
    def test_los_nueve_tamanos_existen_con_dimensiones_exactas(self) -> None:
        assert GEN.ICO_SIZES == (256, 128, 64, 48, 40, 32, 24, 20, 16)
        for size in GEN.ICO_SIZES:
            image = _image(ASSETS / "iconos" / f"asuna_icono_normal_{size}.png")
            assert image.width() == size and image.height() == size
            assert image.hasAlphaChannel()

    def test_estados_256(self) -> None:
        for state in ("atencion", "sin_conexion"):
            image = _image(ASSETS / "iconos" / f"asuna_icono_{state}_256.png")
            assert image.width() == 256 and image.height() == 256
            assert image.hasAlphaChannel()

    def test_estados_distintos_entre_si_y_del_normal(self) -> None:
        datos = {
            name: (ASSETS / "iconos" / name).read_bytes()
            for name in (
                "asuna_icono_normal_256.png",
                "asuna_icono_atencion_256.png",
                "asuna_icono_sin_conexion_256.png",
            )
        }
        assert len({hashlib.sha256(d).hexdigest() for d in datos.values()}) == 3

    def test_esquinas_transparentes_sin_fondo_opaco(self) -> None:
        # Silueta circular: bloques de 2×2 en las cuatro esquinas 100%
        # transparentes en TODOS los derivados (jamás un fondo cuadrado).
        for path in _derived_paths():
            image = _image(path)
            w, h = image.width(), image.height()
            for bx, by in ((0, 0), (w - 2, 0), (0, h - 2), (w - 2, h - 2)):
                for dx in range(2):
                    for dy in range(2):
                        alpha = image.pixelColor(bx + dx, by + dy).alpha()
                        assert alpha == 0, f"{path.name} esquina opaca"

    def test_alpha_real_con_borde_antialias(self) -> None:
        # El alpha es real (ni binario ni roto): centro opaco y borde con
        # transparencias intermedias en todos los tamaños del sistema.
        for size in GEN.ICO_SIZES:
            image = _image(ASSETS / "iconos" / f"asuna_icono_normal_{size}.png")
            assert image.pixelColor(size // 2, size // 2).alpha() == 255
            semi = sum(
                1
                for y in range(size)
                for x in range(size)
                if 0 < image.pixelColor(x, y).alpha() < 255
            )
            assert semi >= 10, f"{size}px sin borde antialias real"

    def test_sin_fringe_verde_ni_chroma(self) -> None:
        # Ningún píxel visible con dominancia verde (contaminación de resample
        # o restos de chroma) en ninguno de los derivados.
        for path in _derived_paths():
            image = _image(path)
            for y in range(image.height()):
                for x in range(image.width()):
                    c = image.pixelColor(x, y)
                    if c.alpha() > 64:
                        assert not (
                            c.green() > c.red() + 30 and c.green() > c.blue() + 30
                        ), f"{path.name} píxel verde en ({x},{y})"

    def test_a_16px_sobrevive_la_identidad(self) -> None:
        # A 16 px deben sobrevivir: silueta circular (cubierta arriba),
        # contraste (centro opaco + borde transparente), bloque ember del
        # cabello y punto cobre/oro de la horquilla con presencia arriba.
        image = _image(ASSETS / "iconos" / "asuna_icono_normal_16.png")
        opaque = ember = gold = gold_top = 0
        for y in range(16):
            for x in range(16):
                c = image.pixelColor(x, y)
                if c.alpha() < 128:
                    continue
                if c.alpha() == 255:
                    opaque += 1
                r, g, b = c.red(), c.green(), c.blue()
                if r > 90 and r > g and g >= b:
                    ember += 1
                if r > 170 and g > 110 and b < 130 and r > b + 60:
                    gold += 1
                    if y < 8:
                        gold_top += 1
        assert opaque >= 80, "16px perdió el cuerpo opaco del retrato"
        assert ember >= 60, "16px perdió el bloque ember del cabello/anillo"
        assert gold >= 3, "16px perdió el punto cobre"
        assert gold_top >= 1, "16px sin punto cobre en la mitad superior"


class TestIco:
    def test_estructura_real_de_nueve_frames(self) -> None:
        data = (ASSETS / "asuna.ico").read_bytes()
        entries = GEN.parse_ico(data)
        assert len(entries) == 9
        declared = tuple(e["declared"][0] for e in entries)
        assert declared == GEN.ICO_SIZES
        for entry in entries:
            assert entry["declared"] == entry["real"], "frame no coincide"
            assert entry["bitcount"] == 32
        kinds = {e["declared"][0]: e["kind"] for e in entries}
        assert kinds[256] == "png" and kinds[128] == "png"
        assert all(kinds[s] == "bmp32" for s in GEN.ICO_SIZES if s not in (256, 128))

    def test_frames_contiguos_y_longitud_exacta(self) -> None:
        data = (ASSETS / "asuna.ico").read_bytes()
        entries = GEN.parse_ico(data)
        offset = 6 + 16 * len(entries)
        for entry in entries:
            assert entry["offset"] == offset, "frames solapados o con huecos"
            offset += entry["length"]
        assert offset == len(data), "bytes sobrantes tras el último frame"

    def test_un_png_renombrado_no_pasa_por_ico(self) -> None:
        png = (ASSETS / "iconos" / "asuna_icono_normal_256.png").read_bytes()
        with pytest.raises(ValueError):
            GEN.parse_ico(png)


class TestReproducibilidad:
    def test_regeneracion_produce_los_mismos_pixeles(self, tmp_path: Path) -> None:
        # El pipeline es determinista con el Qt fijado: regenerar en un
        # directorio limpio produce archivos con los MISMOS píxeles que los
        # committeados (se comparan píxeles, no bytes: el compresor PNG puede
        # variar entre plataformas sin cambiar la imagen).
        written = GEN.generate(assets_dir=tmp_path)
        assert len(written) == 12  # 9 normales + 2 estados + .ico
        for size in (16, 32, 256):
            fresh = _image(tmp_path / "iconos" / f"asuna_icono_normal_{size}.png")
            sealed = _image(
                ASSETS / "iconos" / f"asuna_icono_normal_{size}.png"
            )
            assert fresh.size() == sealed.size()
            for y in range(fresh.height()):
                for x in range(fresh.width()):
                    assert fresh.pixel(x, y) == sealed.pixel(x, y), (
                        f"pixel ({x},{y}) difiere a {size}px"
                    )
        entries = GEN.parse_ico((tmp_path / "asuna.ico").read_bytes())
        assert tuple(e["declared"][0] for e in entries) == GEN.ICO_SIZES


class TestProcedenciaYEmpaquetado:
    def test_procedencia_con_hashes_y_sin_rutas_privadas(self) -> None:
        text = (ASSETS / "PROCEDENCIA.md").read_text(encoding="utf-8")
        for digest in APPROVED_HASHES.values():
            assert digest.upper() in text
        lowered = text.lower()
        assert "c:\\users" not in lowered and "usuario-ejemplo" not in lowered

    def test_generador_sin_rutas_privadas(self) -> None:
        source = (REPO / "packaging" / "generar_iconos.py").read_text(
            encoding="utf-8"
        )
        lowered = source.lower()
        assert "c:\\users" not in lowered and "usuario-ejemplo" not in lowered

    def test_pyproject_empaqueta_los_assets(self) -> None:
        with open(REPO / "pyproject.toml", "rb") as handle:
            config = tomllib.load(handle)
        globs = config["tool"]["setuptools"]["package-data"][
            "asuna.interfaces.desktop"
        ]
        assert "assets/*.ico" in globs
        assert "assets/iconos/*.png" in globs
        assert "assets/*.md" in globs

    def test_assets_sin_sqlite_env_ni_datos(self) -> None:
        # La carpeta de assets solo contiene lo declarado: ni bases, ni .env,
        # ni logs. La licencia de las fuentes matemáticas es un aviso declarado.
        allowed = {".png", ".ico", ".md"}
        for path in ASSETS.rglob("*"):
            if path.is_file():
                assert path.suffix in allowed or path == ASSETS / "MATH_FONT_LICENSES.txt", f"intruso en assets: {path.name}"
