"""PV-12 (auditoría pre-voz, A5): `make_icon` rasteriza una sola vez por
(nombre, color, tamaño). Defecto medido sobre `dfa74b8`: cada fila de
Recordatorios pide cuatro iconos y una página de 50 filas rasterizaba 200
pixmaps en cada render. Los píxeles no cambian: el icono cacheado es byte a
byte igual a uno rasterizado de nuevo."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QBuffer, QIODevice  # noqa: E402

from asuna.interfaces.desktop import icons  # noqa: E402


def _png(icon, size: int) -> bytes:  # noqa: ANN001
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    icon.pixmap(size, size).save(buffer, "PNG")
    return bytes(buffer.data())


class TestCache:
    def test_mismo_objeto_por_clave_y_distinto_por_color(self, qtbot) -> None:  # noqa: ANN001
        a = icons.make_icon("completar", "#A99FA8", 18)
        b = icons.make_icon("completar", "#A99FA8", 18)
        c = icons.make_icon("completar", "#D9A441", 18)
        d = icons.make_icon("completar", "#A99FA8", 20)
        assert a is b
        assert a is not c and a is not d

    def test_pixeles_identicos_a_una_rasterizacion_nueva(self, qtbot) -> None:  # noqa: ANN001
        cacheado = icons.make_icon("posponer", "#A99FA8", 18)
        fresco = icons._icono_cacheado.__wrapped__("posponer", "#A99FA8", 18)
        assert _png(cacheado, 18) == _png(fresco, 18)

    def test_una_pagina_de_filas_no_rasteriza_por_fila(self, qtbot, monkeypatch) -> None:  # noqa: ANN001
        icons._icono_cacheado.cache_clear()
        llamadas = {"n": 0}
        original = icons._icono_cacheado.__wrapped__

        def contar(name, color, size):  # noqa: ANN001, ANN202
            llamadas["n"] += 1
            return original(name, color, size)

        monkeypatch.setattr(icons, "_icono_cacheado", __import__("functools").lru_cache(maxsize=256)(contar))
        for _ in range(50):
            for nombre in ("completar", "posponer", "editar", "cancelar"):
                icons.make_icon(nombre, "#A99FA8", 18)
        assert llamadas["n"] == 4  # cuatro rasterizaciones, no doscientas
