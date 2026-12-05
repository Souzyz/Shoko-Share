"""Ruedas de hora, día del mes e intervalo (selector III).

Sustituyen a `QTimeEdit`/`QSpinBox` en el editor de Recordatorios: nunca hay que
teclear `HH:mm` ni pelear con dos flechas diminutas. Cada opción es un
`QPushButton#recToggle` —el patrón ya sellado— con nombre accesible propio,
anillo de foco y objetivo ≥32 px; ni un color ni un patrón visual nuevo.

Toda la aritmética vive en `widgets/horarios.py` (pura, sin Qt). Estos widgets
solo pintan y enrutan, y NUNCA consultan el reloj del sistema: un valor
ausente se queda ausente hasta que el usuario elija uno.

Garantía de exactitud (§3.5 y A8 del diseño vinculante): mientras no se toque
un control, `valor()` devuelve EXACTAMENTE lo que se recibió —07:37 sigue
siendo 07:37, y un intervalo de 37 minutos sigue siendo 37—.
"""

from __future__ import annotations

from datetime import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.widgets.composicion import (
    FilaFluida,
    vaciar_conservando,
)
from asuna.interfaces.desktop.widgets.horarios import (
    AJUSTE_FINO,
    DIA_MES_MAXIMO,
    DIA_MES_MINIMO,
    FRANJAS,
    VISIBLES_DIA_MES,
    ajustar_hora,
    ajustar_intervalo,
    aviso_dia_mes,
    cuarto_anterior,
    cuarto_siguiente,
    dia_mes_anterior,
    dia_mes_siguiente,
    hora_humana,
    opciones_intervalo,
    rueda_horas,
    ventana_dias_mes,
)

LADO_MINIMO = 32   # objetivo táctil mínimo del diseño
ANCHO_TEXTO = 64   # botones con texto (−5 min / +5 min)

_SIN_HORA = "Elige una franja para empezar."


def _toggle(texto: str, *, accesible: str, marcado: bool) -> QPushButton:
    boton = QPushButton(texto)
    boton.setObjectName("recToggle")
    boton.setCheckable(True)
    boton.setChecked(marcado)
    boton.setMinimumSize(LADO_MINIMO, LADO_MINIMO)
    boton.setCursor(Qt.CursorShape.PointingHandCursor)
    boton.setAccessibleName(accesible)
    boton.setToolTip(accesible)
    return boton


def _accion(texto: str, *, accesible: str, ancho: int = LADO_MINIMO) -> QPushButton:
    boton = QPushButton(texto)
    boton.setObjectName("recToggle")
    boton.setMinimumSize(ancho, LADO_MINIMO)
    boton.setCursor(Qt.CursorShape.PointingHandCursor)
    boton.setAccessibleName(accesible)
    boton.setToolTip(accesible)
    return boton


def _limpiar(layout) -> None:  # noqa: ANN001
    """Vaciado sin nada que conservar (usa el helper compartido)."""
    vaciar_conservando(layout, set())


class RuedaHoras(QWidget):
    """Franjas + cuartos + ajuste fino. Emite `hora_cambiada` con un
    `datetime.time`; `valor()` puede ser None mientras no haya hora elegida."""

    hora_cambiada = Signal(object)

    def __init__(
        self, *, valor: time | None = None, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ruedaHoras")
        self._valor = valor

        raiz = QVBoxLayout(self)
        raiz.setContentsMargins(0, 0, 0, 0)
        raiz.setSpacing(6)

        self._franjas: dict[str, QPushButton] = {}
        franjas_holder = QWidget()
        self._franjas_lay = FilaFluida(franjas_holder, espacio_h=6, espacio_v=6)
        for clave, etiqueta, hora in FRANJAS:
            boton = _toggle(
                etiqueta,
                accesible=f"{etiqueta}, {hora_humana(hora)}",
                marcado=False,
            )
            boton.clicked.connect(lambda _=False, h=hora: self._elegir(h))
            self._franjas[clave] = boton
            self._franjas_lay.addWidget(boton)
        raiz.addWidget(franjas_holder)

        # Cuartos y ajuste fino COMPARTEN fila: envuelve sola si no cabe, sin
        # encoger ningún objetivo (contrato de `FilaFluida`).
        self._menos = _accion(
            f"−{AJUSTE_FINO} min",
            accesible="quitar cinco minutos",
            ancho=ANCHO_TEXTO,
        )
        self._menos.clicked.connect(lambda: self._ajustar(-AJUSTE_FINO))
        self._mas = _accion(
            f"+{AJUSTE_FINO} min",
            accesible="agregar cinco minutos",
            ancho=ANCHO_TEXTO,
        )
        self._mas.clicked.connect(lambda: self._ajustar(AJUSTE_FINO))
        self._persistentes = {self._menos, self._mas}
        rueda_holder = QWidget()
        self._rueda_lay = FilaFluida(rueda_holder, espacio_h=4, espacio_v=6)
        raiz.addWidget(rueda_holder)

        self._resumen = QLabel("")
        self._resumen.setObjectName("meta")
        raiz.addWidget(self._resumen)

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._botones: dict[time, QPushButton] = {}
        self._pintar()

    # -- estado ------------------------------------------------------------

    def valor(self) -> time | None:
        """La hora EXACTA vigente (sin redondear jamás)."""
        return self._valor

    def establecer(self, valor: time | None) -> None:
        """Cambia el valor SIN emitir (sincronización externa)."""
        self._valor = valor
        self._pintar()

    # -- pintado -----------------------------------------------------------

    def _pintar(self, *, enfocar: bool = False) -> None:
        vaciar_conservando(self._rueda_lay, self._persistentes)
        self._botones = {}
        actual = self._valor
        for clave, _etiqueta, hora in FRANJAS:
            self._franjas[clave].setChecked(actual == hora)
        hay_hora = actual is not None
        self._menos.setEnabled(hay_hora)
        self._mas.setEnabled(hay_hora)
        if not hay_hora:
            # Sin hora elegida NO se dibuja rueda alguna: centrarla exigiría un
            # «ahora» que este widget no tiene y no debe suponer.
            self._resumen.setText(_SIN_HORA)
            self._resumen.setVisible(True)
            self._colocar_ajuste_fino()
            return
        # Con hora elegida la rueda NO repite la lectura humana: el resumen del
        # editor ya dice «a las 7:30 de la noche» dos líneas más abajo, y a
        # 900×600 cada línea cuenta. La lectura sigue disponible en el nombre
        # accesible del botón vigente.
        self._resumen.setText("")
        self._resumen.setVisible(False)
        anterior = _accion("‹", accesible="cuarto de hora anterior")
        anterior.clicked.connect(
            lambda: self._elegir(cuarto_anterior(self._valor))
        )
        self._rueda_lay.addWidget(anterior)
        for opcion in rueda_horas(actual):
            boton = _toggle(
                opcion.etiqueta(),
                accesible=opcion.nombre_accesible(),
                marcado=opcion.actual,
            )
            # El valor propio (fuera de la cuadrícula) se distingue sin color
            # nuevo: es el único marcado y su nombre accesible lo dice.
            boton.setProperty("propia", opcion.propia)
            boton.clicked.connect(
                lambda _=False, v=opcion.valor: self._elegir(v, enfocar=True)
            )
            self._rueda_lay.addWidget(boton)
            self._botones[opcion.valor] = boton
        siguiente = _accion("›", accesible="cuarto de hora siguiente")
        siguiente.clicked.connect(
            lambda: self._elegir(cuarto_siguiente(self._valor))
        )
        self._rueda_lay.addWidget(siguiente)
        self._colocar_ajuste_fino()
        if enfocar:
            boton = self._botones.get(actual)
            if boton is not None:
                boton.setFocus()

    def _colocar_ajuste_fino(self) -> None:
        """Devuelve los botones ±5 min al final de la fila fluida. Sobreviven
        al repintado (no se reconstruyen), así conservan su foco."""
        for boton in (self._menos, self._mas):
            self._rueda_lay.addWidget(boton)
            boton.setVisible(True)

    def _elegir(self, valor: time, *, enfocar: bool = False) -> None:
        """`enfocar` solo cuando el cambio vino de la propia rueda (clic en un
        cuarto o teclado): repintarla destruye sus botones, y sin esto el foco
        se perdería a media navegación. Los chips y los botones ±5 min NO se
        reconstruyen, así que conservan su foco sin ayuda."""
        self._valor = valor
        self._pintar(enfocar=enfocar)
        self.hora_cambiada.emit(valor)

    def _ajustar(self, delta: int, *, enfocar: bool = False) -> None:
        if self._valor is None:
            return
        self._elegir(ajustar_hora(self._valor, delta), enfocar=enfocar)

    # -- teclado -----------------------------------------------------------

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        if self._valor is None:
            super().keyPressEvent(event)
            return
        # Shift+flecha = ajuste fino (atajo adicional; los botones ±5 min
        # siguen siendo la vía visible y accesible).
        fino = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if event.key() == Qt.Key.Key_Left:
            if fino:
                self._ajustar(-AJUSTE_FINO, enfocar=True)
            else:
                self._elegir(cuarto_anterior(self._valor), enfocar=True)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Right:
            if fino:
                self._ajustar(AJUSTE_FINO, enfocar=True)
            else:
                self._elegir(cuarto_siguiente(self._valor), enfocar=True)
            event.accept()
            return
        super().keyPressEvent(event)


class RuedaDiaMes(QWidget):
    """Rueda HORIZONTAL del día del mes: siete valores a la vista y los 31
    disponibles mediante navegación. La rejilla completa de 31 llenaba media
    pantalla y empujaba las acciones fuera del viewport a 900×600.

    29-31 siguen siendo elegibles y su nombre accesible dice que pueden
    ajustarse; el aviso solo aparece con uno de ellos seleccionado (A2/A3).
    """

    dia_cambiado = Signal(int)

    VISIBLES = VISIBLES_DIA_MES
    SALTO = VISIBLES_DIA_MES   # RePág/AvPág

    def __init__(
        self, *, valor: int | None = None, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ruedaDiaMes")
        self._valor = valor

        raiz = QVBoxLayout(self)
        raiz.setContentsMargins(0, 0, 0, 0)
        raiz.setSpacing(6)
        self._rueda_lay = QHBoxLayout()
        self._rueda_lay.setSpacing(4)
        raiz.addLayout(self._rueda_lay)
        self._aviso = QLabel("")
        self._aviso.setObjectName("meta")
        self._aviso.setWordWrap(True)
        raiz.addWidget(self._aviso)

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._botones: dict[int, QPushButton] = {}
        self._pintar()

    def valor(self) -> int | None:
        return self._valor

    def establecer(self, valor: int | None) -> None:
        self._valor = valor
        self._pintar()

    def aviso(self) -> str:
        return self._aviso.text()

    def dias_visibles(self) -> tuple[int, ...]:
        return tuple(sorted(self._botones))

    def _pintar(self, *, enfocar: bool = False) -> None:
        _limpiar(self._rueda_lay)
        self._botones = {}
        anterior = _accion("‹", accesible="día anterior")
        anterior.setEnabled(self._valor is None or self._valor > DIA_MES_MINIMO)
        anterior.clicked.connect(
            lambda: self._elegir(dia_mes_anterior(self._valor or DIA_MES_MINIMO))
        )
        self._rueda_lay.addWidget(anterior)
        self._anterior = anterior
        for opcion in ventana_dias_mes(self._valor, visibles=self.VISIBLES):
            boton = _toggle(
                opcion.etiqueta(),
                accesible=opcion.nombre_accesible(),
                marcado=opcion.actual,
            )
            boton.clicked.connect(
                lambda _=False, d=opcion.numero: self._elegir(d, enfocar=True)
            )
            self._rueda_lay.addWidget(boton)
            self._botones[opcion.numero] = boton
        siguiente = _accion("›", accesible="día siguiente")
        siguiente.setEnabled(
            self._valor is None or self._valor < DIA_MES_MAXIMO
        )
        siguiente.clicked.connect(
            lambda: self._elegir(dia_mes_siguiente(self._valor or DIA_MES_MINIMO))
        )
        self._rueda_lay.addWidget(siguiente)
        self._siguiente = siguiente
        self._rueda_lay.addStretch(1)
        texto = aviso_dia_mes(self._valor)
        self._aviso.setText(texto or "")
        self._aviso.setVisible(texto is not None)
        if enfocar:
            boton = self._botones.get(self._valor)
            if boton is not None:
                boton.setFocus()

    def _elegir(self, dia: int, *, enfocar: bool = True) -> None:
        self._valor = dia
        self._pintar(enfocar=enfocar)
        self.dia_cambiado.emit(dia)

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        if self._valor is None:
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key.Key_Left:
            self._elegir(dia_mes_anterior(self._valor))
            event.accept()
            return
        if event.key() == Qt.Key.Key_Right:
            self._elegir(dia_mes_siguiente(self._valor))
            event.accept()
            return
        if event.key() == Qt.Key.Key_PageUp:
            self._elegir(max(DIA_MES_MINIMO, self._valor - self.SALTO))
            event.accept()
            return
        if event.key() == Qt.Key.Key_PageDown:
            self._elegir(min(DIA_MES_MAXIMO, self._valor + self.SALTO))
            event.accept()
            return
        if event.key() == Qt.Key.Key_Home:
            self._elegir(DIA_MES_MINIMO)
            event.accept()
            return
        if event.key() == Qt.Key.Key_End:
            self._elegir(DIA_MES_MAXIMO)
            event.accept()
            return
        super().keyPressEvent(event)


class RuedaIntervalo(QWidget):
    """Valores frecuentes + ajuste fino. Un intervalo existente que no es
    frecuente se intercala como valor propio, sin sustituir a los demás."""

    intervalo_cambiado = Signal(int)

    def __init__(
        self, *, valor: int | None = None, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ruedaIntervalo")
        self._valor = valor

        raiz = QVBoxLayout(self)
        raiz.setContentsMargins(0, 0, 0, 0)
        raiz.setSpacing(6)
        self._menos = _accion(
            f"−{AJUSTE_FINO} min",
            accesible="quitar cinco minutos",
            ancho=ANCHO_TEXTO,
        )
        self._menos.clicked.connect(lambda: self._ajustar(-AJUSTE_FINO))
        self._mas = _accion(
            f"+{AJUSTE_FINO} min",
            accesible="agregar cinco minutos",
            ancho=ANCHO_TEXTO,
        )
        self._mas.clicked.connect(lambda: self._ajustar(AJUSTE_FINO))
        self._unidad = QLabel("minutos")
        self._unidad.setObjectName("meta")
        self._persistentes = {self._menos, self._mas, self._unidad}
        # Valores frecuentes y ajuste fino COMPARTEN fila fluida.
        rueda_holder = QWidget()
        self._rueda_lay = FilaFluida(rueda_holder, espacio_h=4, espacio_v=6)
        raiz.addWidget(rueda_holder)

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._botones: dict[int, QPushButton] = {}
        self._pintar()

    def valor(self) -> int | None:
        return self._valor

    def establecer(self, valor: int | None) -> None:
        self._valor = valor
        self._pintar()

    def _pintar(self, *, enfocar: bool = False) -> None:
        vaciar_conservando(self._rueda_lay, self._persistentes)
        self._botones = {}
        for opcion in opciones_intervalo(self._valor):
            boton = _toggle(
                opcion.etiqueta(),
                accesible=opcion.nombre_accesible(),
                marcado=opcion.actual,
            )
            boton.setProperty("propia", opcion.propia)
            boton.clicked.connect(
                lambda _=False, m=opcion.minutos: self._elegir(m, enfocar=True)
            )
            self._rueda_lay.addWidget(boton)
            self._botones[opcion.minutos] = boton
        for persistente in (self._unidad, self._menos, self._mas):
            self._rueda_lay.addWidget(persistente)
            persistente.setVisible(True)
        hay_valor = self._valor is not None
        self._menos.setEnabled(hay_valor)
        self._mas.setEnabled(hay_valor)
        if enfocar:
            boton = self._botones.get(self._valor)
            if boton is not None:
                boton.setFocus()

    def _elegir(self, minutos: int, *, enfocar: bool = False) -> None:
        self._valor = minutos
        self._pintar(enfocar=enfocar)
        self.intervalo_cambiado.emit(minutos)

    def _ajustar(self, delta: int, *, enfocar: bool = False) -> None:
        if self._valor is None:
            return
        self._elegir(ajustar_intervalo(self._valor, delta), enfocar=enfocar)

    def _vecino(self, direccion: int) -> None:
        opciones = [o.minutos for o in opciones_intervalo(self._valor)]
        if self._valor not in opciones:
            return
        indice = opciones.index(self._valor) + direccion
        if 0 <= indice < len(opciones):
            self._elegir(opciones[indice], enfocar=True)

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        if self._valor is None:
            super().keyPressEvent(event)
            return
        fino = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if event.key() == Qt.Key.Key_Left:
            if fino:
                self._ajustar(-AJUSTE_FINO, enfocar=True)
            else:
                self._vecino(-1)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Right:
            if fino:
                self._ajustar(AJUSTE_FINO, enfocar=True)
            else:
                self._vecino(1)
            event.accept()
            return
        super().keyPressEvent(event)
