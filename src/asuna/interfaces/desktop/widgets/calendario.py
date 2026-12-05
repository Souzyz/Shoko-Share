"""Calendario mensual PROPIO de Brasa (selector II).

Composición propia en vez de `QCalendarWidget` (decisión justificada en el
diseño vinculante): cada día es un `QPushButton#recToggle` —el mismo patrón ya
sellado en el editor—, así controlamos nombre accesible por día, anillo de
foco, estado deshabilitado y objetivos ≥32 px, sin introducir ningún color ni
patrón visual nuevo y con el español bajo nuestro control.

Toda la aritmética vive en `widgets/fechas.py` (pura, sin Qt). Este módulo
solo pinta y enruta eventos; el «hoy» llega SIEMPRE inyectado desde el
contexto de la fachada: nunca consulta la fecha del sistema.
"""

from __future__ import annotations

from datetime import date

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.widgets.fechas import (
    COLUMNAS_REJILLA,
    DIAS_SEMANA,
    DIAS_SEMANA_COMPLETOS,
    mover_foco,
    rejilla_mensual,
    titulo_mes,
)

LADO_MINIMO = 32  # objetivo táctil mínimo del diseño


class CalendarioMensual(QWidget):
    """Rejilla 6×7 navegable. Emite `fecha_elegida` con un `datetime.date`."""

    fecha_elegida = Signal(object)
    plegar_solicitado = Signal()

    def __init__(
        self,
        *,
        hoy: date | None,
        seleccion: date | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        ancla = seleccion or hoy
        if ancla is None:
            # Sin «hoy» y sin selección no hay mes que mostrar; inventarlo sería
            # suponer una fecha. Quien construye el calendario debe tener uno.
            raise ValueError("el calendario necesita una fecha de referencia")
        self.setObjectName("calendarioMes")
        self._hoy = hoy
        self._seleccion = seleccion
        self._foco = ancla
        self._ano = self._foco.year
        self._mes = self._foco.month
        self._botones: dict[date, QPushButton] = {}

        raiz = QVBoxLayout(self)
        raiz.setContentsMargins(0, 0, 0, 0)
        raiz.setSpacing(8)

        cabecera = QHBoxLayout()
        cabecera.setSpacing(8)
        self._anterior = QPushButton("‹")
        self._anterior.setObjectName("recToggle")
        self._anterior.setFixedSize(LADO_MINIMO, LADO_MINIMO)
        self._anterior.setAccessibleName("mes anterior")
        self._anterior.clicked.connect(lambda: self._cambiar_mes(-1))
        self._titulo = QLabel(titulo_mes(self._ano, self._mes))
        self._titulo.setObjectName("meta")
        self._titulo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._siguiente = QPushButton("›")
        self._siguiente.setObjectName("recToggle")
        self._siguiente.setFixedSize(LADO_MINIMO, LADO_MINIMO)
        self._siguiente.setAccessibleName("mes siguiente")
        self._siguiente.clicked.connect(lambda: self._cambiar_mes(1))
        cabecera.addWidget(self._anterior)
        cabecera.addWidget(self._titulo, 1)
        cabecera.addWidget(self._siguiente)
        raiz.addLayout(cabecera)

        self._rejilla = QGridLayout()
        self._rejilla.setSpacing(4)
        for columna, letra in enumerate(DIAS_SEMANA):
            encabezado = QLabel(letra)
            encabezado.setObjectName("meta")
            encabezado.setAlignment(Qt.AlignmentFlag.AlignCenter)
            encabezado.setAccessibleName(DIAS_SEMANA_COMPLETOS[columna])
            self._rejilla.addWidget(encabezado, 0, columna)
        raiz.addLayout(self._rejilla)

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._pintar()

    # -- estado ------------------------------------------------------------

    def actualizar_contexto(
        self, *, hoy: date | None, seleccion: date | None
    ) -> None:
        """Nuevo «hoy» (contexto refrescado) y/o nueva selección. Con `hoy` en
        None el calendario deja de marcar pasados (§A7): ningún día se
        deshabilita con una fecha que ya no sabemos si es cierta.

        Repinta SIN tomar el foco: un refresco periódico jamás se lo quita a
        el usuario de donde lo tenga."""
        self._hoy = hoy
        self._seleccion = seleccion
        self._pintar()

    def mes_visible(self) -> tuple[int, int]:
        return (self._ano, self._mes)

    def fecha_enfocada(self) -> date:
        return self._foco

    # -- pintado -----------------------------------------------------------

    def _cambiar_mes(self, delta: int) -> None:
        # Con los botones ‹ ›, el foco se queda en el botón pulsado: mover el
        # foco a un día sería un salto que el usuario no pidió.
        tecla = "mes_siguiente" if delta > 0 else "mes_anterior"
        self._foco = mover_foco(self._foco, tecla)
        self._ano, self._mes = self._foco.year, self._foco.month
        self._pintar()

    def _pintar(self, *, enfocar: bool = False) -> None:
        for boton in self._botones.values():
            boton.setParent(None)
            boton.deleteLater()
        self._botones.clear()
        self._titulo.setText(titulo_mes(self._ano, self._mes))
        celdas = rejilla_mensual(
            self._ano, self._mes, hoy=self._hoy, seleccion=self._seleccion
        )
        for indice, celda in enumerate(celdas):
            fila = indice // COLUMNAS_REJILLA + 1  # 0 = encabezados
            columna = indice % COLUMNAS_REJILLA
            boton = QPushButton(str(celda.fecha.day))
            boton.setObjectName("recToggle")
            boton.setCheckable(True)
            boton.setMinimumSize(LADO_MINIMO, LADO_MINIMO)
            boton.setCursor(Qt.CursorShape.PointingHandCursor)
            boton.setAccessibleName(celda.nombre_accesible())
            boton.setToolTip(celda.nombre_accesible())
            boton.setEnabled(celda.seleccionable)
            boton.setChecked(celda.fecha == self._seleccion)
            # Los días del mes vecino se atenúan con el token de texto apagado
            # que ya usa el resto de la interfaz (regla en el QSS): ni un color
            # nuevo. La marca se pone SIEMPRE, también en False, para que el
            # selector del QSS sea explícito en ambos sentidos.
            boton.setProperty("relleno", not celda.del_mes)
            fecha = celda.fecha
            boton.clicked.connect(lambda _=False, f=fecha: self._elegir(f))
            self._rejilla.addWidget(boton, fila, columna)
            self._botones[fecha] = boton
        if enfocar:
            self._dar_foco()

    def _dar_foco(self) -> None:
        boton = self._botones.get(self._foco)
        if boton is not None and boton.isEnabled():
            boton.setFocus()

    def _elegir(self, fecha: date) -> None:
        self._seleccion = fecha
        self._foco = fecha
        self._pintar(enfocar=True)   # el día elegido acaba de recibir el foco
        self.fecha_elegida.emit(fecha)

    def _enfocar(self, fecha: date, *, mover_mes: bool = True) -> None:
        """Movimiento EXPLÍCITO del foco (teclado): aquí sí se toma el foco."""
        if mover_mes and (fecha.year, fecha.month) != (self._ano, self._mes):
            self._ano, self._mes = fecha.year, fecha.month
            self._foco = fecha
            self._pintar(enfocar=True)
            return
        self._foco = fecha
        self._dar_foco()

    # -- teclado -----------------------------------------------------------

    _TECLAS = {
        Qt.Key.Key_Left: "izquierda",
        Qt.Key.Key_Right: "derecha",
        Qt.Key.Key_Up: "arriba",
        Qt.Key.Key_Down: "abajo",
        Qt.Key.Key_Home: "inicio",
        Qt.Key.Key_End: "fin",
        Qt.Key.Key_PageUp: "mes_anterior",
        Qt.Key.Key_PageDown: "mes_siguiente",
    }

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        tecla = self._TECLAS.get(event.key())
        if tecla is not None:
            self._enfocar(mover_foco(self._foco, tecla))
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            if self._botones.get(self._foco, None) is not None and self._botones[
                self._foco
            ].isEnabled():
                self._elegir(self._foco)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            # Esc pliega el calendario ANTES de cancelar el editor.
            self.plegar_solicitado.emit()
            event.accept()
            return
        super().keyPressEvent(event)
