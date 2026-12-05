"""Generador del sistema de icono Windows de ASUNA (C10.6).

Deriva, desde los maestros aprobados en `packaging/iconos/` (copias
byte-idénticas de los retratos P6 aprobados por el usuario y Pixel), los assets de
ejecución que viajan en el paquete (`src/asuna/interfaces/desktop/assets/`):

- `iconos/asuna_icono_normal_{256,128,64,48,40,32,24,20,16}.png`
- `iconos/asuna_icono_atencion_256.png`
- `iconos/asuna_icono_sin_conexion_256.png`
- `asuna.ico` (multiframe REAL con los nueve tamaños)

HONESTIDAD DEL PIPELINE: los tamaños se producen por REDUCCIÓN optimizada, no
por redibujo manual por resolución.

- 256–48 px: reducción suave en espacio premultiplicado (evita halos y fringe
  de mezcla con el fondo transparente).
- 40–16 px: optimización específica del rango: sobremuestreo 4×, realce leve
  de saturación y contraste (solo píxeles visibles), reducción suave y
  limpieza de alpha (los residuos casi transparentes se eliminan y los casi
  opacos se consolidan). Es una reducción optimizada; NO equivale a un
  redibujo píxel a píxel.

El `.ico` contiene frames PNG para 256 y 128 y frames BMP de 32 bits (con
máscara AND) para 64–16, el reparto clásico que Windows renderiza de forma
fiable en todas sus superficies. Sin texto, sin fondo opaco, sin chroma.

Determinista: mismas entradas + misma versión fijada de Qt (PySide6==6.11.1)
⇒ mismos píxeles. No toca la red ni rutas fuera del repositorio. Uso:

    python packaging/generar_iconos.py
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MASTERS_DIR = REPO / "packaging" / "iconos"
ASSETS_DIR = REPO / "src" / "asuna" / "interfaces" / "desktop" / "assets"

# Tamaños AUTORIZADOS del sistema multirresolución (orden del .ico: mayor a
# menor, como recomienda el formato).
ICO_SIZES = (256, 128, 64, 48, 40, 32, 24, 20, 16)

# Rango pequeño: recibe la optimización específica (sobremuestreo + realce +
# limpieza de alpha). El resto usa solo la reducción suave premultiplicada.
SMALL_SIZES = frozenset({40, 32, 24, 20, 16})

# Frames PNG dentro del .ico solo para los grandes; BMP32 clásico para ≤64.
PNG_FRAME_SIZES = frozenset({256, 128})

# Umbrales de limpieza de alpha del rango pequeño.
ALPHA_LOW = 40
ALPHA_HIGH = 215

STATES = ("normal", "atencion", "sin_conexion")


def _master_path(state: str) -> Path:
    return MASTERS_DIR / f"asuna_icono_{state}_1254.png"


def _load_master(state: str):  # noqa: ANN202 - QImage
    from PySide6.QtGui import QImage

    path = _master_path(state)
    image = QImage(str(path))
    if image.isNull():
        raise RuntimeError(f"No se pudo cargar el maestro '{state}'.")
    return image.convertToFormat(QImage.Format.Format_ARGB32)


def scale_smooth(image, size: int):  # noqa: ANN001, ANN202
    """Reducción suave en espacio PREMULTIPLICADO: la interpolación de píxeles
    parcialmente transparentes no arrastra color hacia el fondo (sin halos ni
    fringe). Devuelve ARGB32 recto."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage

    pre = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    scaled = pre.scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    return scaled.convertToFormat(QImage.Format.Format_ARGB32)


def enhance_small(image, *, saturation: float = 1.18, contrast: float = 1.06):  # noqa: ANN001, ANN202
    """Realce leve para el rango pequeño: sube saturación y contraste SOLO de
    los píxeles visibles, para que a 40–16 px sobrevivan el bloque ember del
    cabello, el anillo cobre y el punto de la horquilla. El alpha no se toca."""
    from PySide6.QtGui import QColor

    result = image.copy()
    for y in range(result.height()):
        for x in range(result.width()):
            color = result.pixelColor(x, y)
            alpha = color.alpha()
            if alpha == 0:
                continue
            h, s, v, _a = color.getHsv()
            s = min(255, round(s * saturation))
            color.setHsv(h, s, v, alpha)
            r = _contrast(color.red(), contrast)
            g = _contrast(color.green(), contrast)
            b = _contrast(color.blue(), contrast)
            result.setPixelColor(x, y, QColor(r, g, b, alpha))
    return result


def _contrast(channel: int, factor: float) -> int:
    return max(0, min(255, round(128 + (channel - 128) * factor)))


def clean_alpha(image, *, low: int = ALPHA_LOW, high: int = ALPHA_HIGH):  # noqa: ANN001, ANN202
    """Limpieza de alpha del rango pequeño: los residuos casi transparentes
    (< low) desaparecen del todo y los casi opacos (> high) se consolidan a
    255. El borde antialias intermedio se conserva."""
    from PySide6.QtGui import QColor

    result = image.copy()
    for y in range(result.height()):
        for x in range(result.width()):
            color = result.pixelColor(x, y)
            alpha = color.alpha()
            if 0 < alpha < low:
                result.setPixelColor(x, y, QColor(0, 0, 0, 0))
            elif high < alpha < 255:
                color.setAlpha(255)
                result.setPixelColor(x, y, color)
    return result


def build_size(master, size: int):  # noqa: ANN001, ANN202
    """Deriva un tamaño del sistema: reducción suave, y para el rango pequeño
    la optimización específica (sobremuestreo 4× + realce + limpieza)."""
    if size not in SMALL_SIZES:
        return scale_smooth(master, size)
    base = scale_smooth(master, size * 4)
    enhanced = enhance_small(base)
    reduced = scale_smooth(enhanced, size)
    return clean_alpha(reduced)


def _save_png(image, path: Path) -> None:  # noqa: ANN001
    path.parent.mkdir(parents=True, exist_ok=True)
    if not image.save(str(path), "PNG"):
        raise RuntimeError(f"No se pudo escribir {path.name}.")


# ---------------------------------------------------------------------------
# Escritura y lectura del .ico (multiframe REAL, verificable por parseo).
# ---------------------------------------------------------------------------


def _bmp32_frame(image) -> bytes:  # noqa: ANN001
    """Frame BMP clásico de icono: BITMAPINFOHEADER con altura doble
    (XOR + máscara AND), filas BGRA de abajo hacia arriba y máscara AND a
    cero (el alpha de 32 bits gobierna la transparencia)."""
    width = image.width()
    height = image.height()
    xor_rows = bytearray()
    for y in range(height - 1, -1, -1):
        for x in range(width):
            argb = image.pixel(x, y)
            alpha = (argb >> 24) & 0xFF
            red = (argb >> 16) & 0xFF
            green = (argb >> 8) & 0xFF
            blue = argb & 0xFF
            xor_rows += bytes((blue, green, red, alpha))
    and_stride = ((width + 31) // 32) * 4
    and_mask = bytes(and_stride * height)
    header = struct.pack(
        "<IiiHHIIiiII",
        40,  # biSize
        width,
        height * 2,  # XOR + AND
        1,  # biPlanes
        32,  # biBitCount
        0,  # biCompression = BI_RGB
        len(xor_rows) + len(and_mask),
        0,
        0,
        0,
        0,
    )
    return header + bytes(xor_rows) + and_mask


def write_ico(path: Path, frames: list[tuple[int, bytes]]) -> None:
    """Escribe un .ico multiframe real. `frames` = [(tamaño, datos)] donde los
    datos son PNG completo o frame BMP32 ya montado."""
    count = len(frames)
    header = struct.pack("<HHH", 0, 1, count)
    directory = bytearray()
    blobs = bytearray()
    offset = 6 + 16 * count
    for size, data in frames:
        byte_dim = 0 if size >= 256 else size
        directory += struct.pack(
            "<BBBBHHII",
            byte_dim,
            byte_dim,
            0,  # sin paleta
            0,  # reservado
            1,  # planos
            32,  # bits por píxel
            len(data),
            offset,
        )
        blobs += data
        offset += len(data)
    path.write_bytes(header + bytes(directory) + bytes(blobs))


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def parse_ico(data: bytes) -> list[dict]:
    """Parsea un .ico REAL leyendo directorio y frames; cada entrada informa el
    tamaño declarado, el tipo de frame y las dimensiones reales del contenido.
    Usado por las pruebas: cambiar la extensión no basta."""
    reserved, image_type, count = struct.unpack_from("<HHH", data, 0)
    if reserved != 0 or image_type != 1:
        raise ValueError("No es un archivo .ico de iconos.")
    entries = []
    for index in range(count):
        (
            width,
            height,
            _colors,
            _reserved,
            planes,
            bitcount,
            length,
            offset,
        ) = struct.unpack_from("<BBBBHHII", data, 6 + 16 * index)
        frame = data[offset : offset + length]
        if len(frame) != length:
            raise ValueError("Frame truncado en el .ico.")
        declared = 256 if width == 0 else width
        declared_h = 256 if height == 0 else height
        if frame.startswith(_PNG_SIGNATURE):
            real_w, real_h = struct.unpack(">II", frame[16:24])
            kind = "png"
        else:
            (bi_size, real_w, double_h) = struct.unpack_from("<Iii", frame, 0)
            if bi_size != 40:
                raise ValueError("Frame BMP con cabecera inesperada.")
            real_h = double_h // 2
            kind = "bmp32"
        entries.append(
            {
                "declared": (declared, declared_h),
                "real": (real_w, real_h),
                "kind": kind,
                "planes": planes,
                "bitcount": bitcount,
                "offset": offset,
                "length": length,
            }
        )
    return entries


# ---------------------------------------------------------------------------
# Generación completa.
# ---------------------------------------------------------------------------


def generate(assets_dir: Path | None = None) -> list[Path]:
    """Genera TODOS los derivados en `assets_dir` (por defecto, los assets del
    paquete). Devuelve las rutas escritas."""
    from PySide6.QtGui import QImage

    target = assets_dir if assets_dir is not None else ASSETS_DIR
    written: list[Path] = []

    normal = _load_master("normal")
    derived: dict[int, Path] = {}
    for size in ICO_SIZES:
        image = build_size(normal, size)
        path = target / "iconos" / f"asuna_icono_normal_{size}.png"
        _save_png(image, path)
        derived[size] = path
        written.append(path)

    for state in ("atencion", "sin_conexion"):
        image = scale_smooth(_load_master(state), 256)
        path = target / "iconos" / f"asuna_icono_{state}_256.png"
        _save_png(image, path)
        written.append(path)

    frames: list[tuple[int, bytes]] = []
    for size in ICO_SIZES:
        if size in PNG_FRAME_SIZES:
            frames.append((size, derived[size].read_bytes()))
        else:
            image = QImage(str(derived[size])).convertToFormat(
                QImage.Format.Format_ARGB32
            )
            frames.append((size, _bmp32_frame(image)))
    ico_path = target / "asuna.ico"
    write_ico(ico_path, frames)
    written.append(ico_path)
    return written


if __name__ == "__main__":
    paths = generate()
    for item in paths:
        print(item.relative_to(REPO))
    sys.exit(0)
