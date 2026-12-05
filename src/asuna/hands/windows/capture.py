"""Captura efímera de ventanas y monitores para la ruta visual de Manos.

- Ventana: `PrintWindow(PW_RENDERFULLCONTENT)` en un DIB de 32 bits, recortada
  al marco visible (sin los bordes invisibles de DWM).
- Monitor: `BitBlt(CAPTUREBLT)` desde el DC de la pantalla.
- Reducción con `StretchBlt` + HALFTONE cuando supera `max_width`.
- PNG codificado aquí con zlib + struct (sin dependencias).

Las imágenes nunca se escriben a disco: el registro guarda solo metadatos
(id → hwnd, rectángulo, instante monotónico) para validar clics por punto.
"""

from __future__ import annotations

import ctypes
import secrets
import struct
import threading
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass

from asuna.hands.models import HandsError, Rect
from asuna.hands.windows import win32

PW_RENDERFULLCONTENT = 0x2
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
HALFTONE = 4
BI_RGB = 0
DIB_RGB_COLORS = 0
MAX_SIDE = 16384
MIN_MAX_WIDTH = 32
MAX_MAX_WIDTH = 8192
CAPTURE_TTL_S = 10.0

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


# --- PNG (puro) -----------------------------------------------------------


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def encode_png(width: int, height: int, rgb: bytes | bytearray | memoryview, *, level: int = 6) -> bytes:
    """PNG RGB de 8 bits, sin entrelazado; `rgb` son filas contiguas."""
    if width <= 0 or height <= 0:
        raise ValueError("dimensiones inválidas")
    stride = width * 3
    data = memoryview(rgb)
    if len(data) != stride * height:
        raise ValueError("tamaño de datos inconsistente")
    raw = bytearray((stride + 1) * height)
    for row in range(height):
        start = row * (stride + 1)
        raw[start] = 0  # filtro «None»
        raw[start + 1:start + 1 + stride] = data[row * stride:(row + 1) * stride]
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (_PNG_SIGNATURE + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(raw), level)) + _chunk(b"IEND", b""))


def bgra_to_rgb(bgra: bytes | bytearray | memoryview, width: int, height: int) -> bytes:
    """Convierte píxeles BGRA (DIB de 32 bits) a RGB, descartando el alfa."""
    count = width * height
    src = memoryview(bgra)[:count * 4]
    rgb = bytearray(count * 3)
    rgb[0::3] = src[2::4]
    rgb[1::3] = src[1::4]
    rgb[2::3] = src[0::4]
    return bytes(rgb)


def scaled_size(width: int, height: int, max_width: int) -> tuple[int, int]:
    if width <= max_width:
        return width, height
    new_h = max(1, round(height * max_width / width))
    return max_width, new_h


# --- Registro de capturas (solo metadatos) ------------------------------------


@dataclass(frozen=True)
class CaptureMeta:
    capture_id: str
    hwnd: int | None
    rect: Rect
    taken: float


class CaptureRegistry:
    """Metadatos de las capturas recientes; nunca guarda imágenes."""

    def __init__(self, keep: int = 32, clock=time.monotonic) -> None:
        self._items: OrderedDict[str, CaptureMeta] = OrderedDict()
        self._keep = keep
        self._clock = clock
        self._lock = threading.Lock()

    def add(self, hwnd: int | None, rect: Rect) -> CaptureMeta:
        meta = CaptureMeta("cap-" + secrets.token_hex(6), hwnd, rect, self._clock())
        with self._lock:
            self._items[meta.capture_id] = meta
            while len(self._items) > self._keep:
                self._items.popitem(last=False)
        return meta

    def get(self, capture_id: str) -> CaptureMeta | None:
        with self._lock:
            return self._items.get(capture_id)

    def validate_for_click(self, capture_id: object, hwnd: int, current: Rect,
                           ttl_s: float = CAPTURE_TTL_S) -> CaptureMeta:
        """Un clic por punto exige una captura reciente de ESTA ventana con el
        mismo rectángulo que tiene ahora; si no, `target_changed`."""
        if not isinstance(capture_id, str) or not capture_id:
            raise HandsError("invalid_args", "un clic por punto exige capture_id")
        meta = self.get(capture_id)
        if meta is None or meta.hwnd != hwnd:
            raise HandsError("target_changed", "la captura no corresponde a esta ventana")
        if self._clock() - meta.taken > ttl_s:
            raise HandsError("target_changed", "la captura es demasiado antigua",
                             detail={"reason": "stale_capture"})
        if meta.rect != current:
            raise HandsError("target_changed", "la ventana cambió desde la captura",
                             detail={"reason": "rect_changed"})
        return meta


# --- GDI (solo Windows) ---------------------------------------------------------


def _dib(a, hdc, width: int, height: int):
    info = win32.BITMAPINFO()
    header = info.bmiHeader
    header.biSize = ctypes.sizeof(win32.BITMAPINFOHEADER)
    header.biWidth = width
    header.biHeight = -height  # de arriba abajo
    header.biPlanes = 1
    header.biBitCount = 32
    header.biCompression = BI_RGB
    bits = ctypes.c_void_p()
    bmp = a.CreateDIBSection(hdc, ctypes.byref(info), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
    if not bmp or not bits.value:
        raise HandsError("internal", "no se pudo reservar la imagen")
    return bmp, bits.value


def _grab(source_w: int, source_h: int, fill, crop: Rect, max_width: int,
          size: tuple[int, int] | None = None) -> tuple[bytes, int, int]:
    """Llena un DIB con `fill(mem_dc)`, recorta `crop` y lo lleva a `size`
    (por defecto, el tamaño del recorte), reducido si supera `max_width`."""
    a = win32.api()
    if not (0 < source_w <= MAX_SIDE and 0 < source_h <= MAX_SIDE):
        raise HandsError("unsupported", "tamaño de captura fuera de rango")
    if crop.width <= 0 or crop.height <= 0:
        raise HandsError("unsupported", "zona de captura vacía")
    base_w, base_h = size if size is not None else (crop.width, crop.height)
    if not (0 < base_w <= MAX_SIDE and 0 < base_h <= MAX_SIDE):
        raise HandsError("unsupported", "tamaño de captura fuera de rango")
    out_w, out_h = scaled_size(base_w, base_h, max_width)
    screen_dc = a.GetDC(None)
    if not screen_dc:
        raise HandsError("internal", "sin contexto de pantalla")
    src_dc = dst_dc = src_bmp = dst_bmp = None
    src_old = dst_old = None
    try:
        src_dc = a.CreateCompatibleDC(screen_dc)
        dst_dc = a.CreateCompatibleDC(screen_dc)
        if not src_dc or not dst_dc:
            raise HandsError("internal", "sin contexto de memoria")
        src_bmp, _src_bits = _dib(a, screen_dc, source_w, source_h)
        src_old = a.SelectObject(src_dc, src_bmp)
        if not fill(src_dc):
            raise HandsError("unsupported", "la ventana no se pudo capturar")
        dst_bmp, dst_bits = _dib(a, screen_dc, out_w, out_h)
        dst_old = a.SelectObject(dst_dc, dst_bmp)
        if (out_w, out_h) == (crop.width, crop.height):
            ok = a.BitBlt(dst_dc, 0, 0, out_w, out_h, src_dc, crop.left, crop.top, SRCCOPY)
        else:
            a.SetStretchBltMode(dst_dc, HALFTONE)
            a.SetBrushOrgEx(dst_dc, 0, 0, None)
            ok = a.StretchBlt(dst_dc, 0, 0, out_w, out_h, src_dc, crop.left, crop.top,
                              crop.width, crop.height, SRCCOPY)
        if not ok:
            raise HandsError("internal", "no se pudo copiar la imagen")
        a.GdiFlush()
        raw = ctypes.string_at(dst_bits, out_w * out_h * 4)
    finally:
        if dst_dc:
            if dst_old:
                a.SelectObject(dst_dc, dst_old)
            a.DeleteDC(dst_dc)
        if src_dc:
            if src_old:
                a.SelectObject(src_dc, src_old)
            a.DeleteDC(src_dc)
        if dst_bmp:
            a.DeleteObject(dst_bmp)
        if src_bmp:
            a.DeleteObject(src_bmp)
        a.ReleaseDC(None, screen_dc)
    return encode_png(out_w, out_h, bgra_to_rgb(raw, out_w, out_h)), out_w, out_h


def frame_crop(window: Rect, frame: Rect, scale: float = 1.0) -> Rect:
    """Recorte del marco visible dentro del dibujo de la ventana.

    `scale` < 1 corresponde a una ventana sin conciencia de DPI por monitor
    en un monitor escalado: `PrintWindow` la dibuja a tamaño lógico, así que
    el recorte (en píxeles del dibujo) se escala igual."""
    crop = Rect(frame.left - window.left, frame.top - window.top,
                frame.right - window.left, frame.bottom - window.top)
    crop = Rect(max(0, crop.left), max(0, crop.top), min(window.width, crop.right),
                min(window.height, crop.bottom))
    if scale == 1.0:
        return crop
    limit_w, limit_h = max(1, round(window.width * scale)), max(1, round(window.height * scale))
    left, top = min(round(crop.left * scale), limit_w - 1), min(round(crop.top * scale), limit_h - 1)
    right = min(max(left + 1, round(crop.right * scale)), limit_w)
    bottom = min(max(top + 1, round(crop.bottom * scale)), limit_h)
    return Rect(left, top, right, bottom)


def capture_window(hwnd: int, max_width: int) -> tuple[Rect, bytes, int, int]:
    """Captura el marco visible de `hwnd`. Devuelve (marco, png, ancho, alto).

    La imagen siempre tiene el tamaño físico del marco (o menos, si supera
    `max_width`), también para ventanas virtualizadas por DPI: su dibujo
    lógico se estira al tamaño con el que Windows las muestra."""
    a = win32.api()
    if win32.is_minimized(hwnd):
        raise HandsError("unsupported", "la ventana está minimizada", detail={"reason": "minimized"})
    window = win32.window_rect(hwnd)
    frame = win32.frame_rect(hwnd)
    if window is None or frame is None:
        raise HandsError("target_gone", "la ventana ya no existe")
    scale = win32.logical_render_scale(win32.window_dpi_awareness(hwnd), win32.window_dpi(hwnd),
                                       win32.monitor_dpi(win32.monitor_from_window(hwnd)))
    crop = frame_crop(window, frame, scale)
    base = frame_crop(window, frame)

    def fill(mem_dc) -> bool:
        return bool(a.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT))

    png, width, height = _grab(window.width, window.height, fill, crop, max_width,
                               size=(base.width, base.height))
    return frame, png, width, height


def capture_rect(rect: Rect, max_width: int) -> tuple[bytes, int, int]:
    """Captura una zona del escritorio virtual (p. ej. un monitor completo)."""
    a = win32.api()

    def fill(mem_dc) -> bool:
        screen_dc = a.GetDC(None)
        try:
            return bool(a.BitBlt(mem_dc, 0, 0, rect.width, rect.height, screen_dc, rect.left, rect.top,
                                 SRCCOPY | CAPTUREBLT))
        finally:
            a.ReleaseDC(None, screen_dc)

    return _grab(rect.width, rect.height, fill, Rect(0, 0, rect.width, rect.height), max_width)
