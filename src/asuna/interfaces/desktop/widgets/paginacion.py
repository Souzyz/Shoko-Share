"""Bloque «Cargar más» compartido por Memoria y Recordatorios (consolidación
pre-voz). Accesible por ratón y teclado (Espacio y Enter), objetivo ≥ 32 px,
nombre accesible con la cantidad a la vista y la restante. Estados: página
adicional disponible, cargando (el botón conserva el foco y cambia de texto;
el controlador ignora un segundo clic), error de página (aviso sereno; las
filas cargadas siguen) y final (solo cuando hubo más de una página). Un
inventario de una sola página no cambia de aspecto. Sin contenido: conteos."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from asuna.interfaces.desktop.controllers.paginacion import PaginacionView
from asuna.interfaces.desktop.widgets import metricas
from asuna.interfaces.desktop.widgets.cards import label, make_banner

TEXTO_CARGAR_MAS = "Cargar más"
TEXTO_CARGANDO = "Cargando…"


class BotonCargarMas(QPushButton):
    """Fuera de un QDialog un QPushButton solo se activa con Espacio; aquí
    Enter/Return también cuentan (teclado completo, como las filas)."""

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.isEnabled():
                self.click()
            return
        super().keyPressEvent(event)


def nombre_accesible(p: PaginacionView, sustantivo: str) -> str:
    """Anuncio para el lector de pantalla: cantidad a la vista y restante."""
    if p.cargando:
        return f"Cargando más {sustantivo}"
    return (
        f"Cargar más {sustantivo}. {p.cargados} de {p.total} a la vista, "
        f"{p.restantes} por cargar."
    )


def bloque_cargar_mas(
    p: PaginacionView,
    *,
    sustantivo: str,
    on_click,  # noqa: ANN001
    texto_final: str,
) -> tuple[QWidget | None, BotonCargarMas | None]:
    """Devuelve (bloque, botón). Sin nada que mostrar → (None, None)."""
    if not (p.hay_mas or p.aviso or p.cargando or p.paginas > 1):
        return None, None
    holder = QWidget()
    holder.setObjectName("paginacion")
    lay = QVBoxLayout(holder)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(8)
    if p.aviso:
        lay.addWidget(make_banner(p.aviso))
    boton: BotonCargarMas | None = None
    if p.hay_mas or p.cargando:
        fila = QHBoxLayout()
        fila.setContentsMargins(0, 0, 0, 0)
        fila.setSpacing(12)
        boton = BotonCargarMas(
            TEXTO_CARGANDO if p.cargando else TEXTO_CARGAR_MAS
        )
        boton.setObjectName("ghost")
        boton.setMinimumHeight(metricas.OBJETIVO_MINIMO)
        boton.setMinimumWidth(96)
        boton.setCursor(Qt.CursorShape.PointingHandCursor)
        # Cargando: sigue habilitado para CONSERVAR el foco (el controlador
        # ignora la intención repetida); en editor/tarjeta queda deshabilitado.
        boton.setEnabled(p.puede_cargar or p.cargando)
        boton.setAccessibleName(nombre_accesible(p, sustantivo))
        boton.setProperty("cargar_mas", True)
        boton.clicked.connect(on_click)
        fila.addWidget(boton, 0, Qt.AlignmentFlag.AlignVCenter)
        conteo = label(f"{p.cargados} de {p.total}", "meta", wrap=False)
        fila.addWidget(conteo, 0, Qt.AlignmentFlag.AlignVCenter)
        fila.addStretch(1)
        lay.addLayout(fila)
    else:
        lay.addWidget(label(texto_final, "meta", wrap=False))
    return holder, boton
