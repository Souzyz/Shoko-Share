"""UI-2 · cabecera de contexto de Conversación (dirección A · «Hilo cálido»).

La cabecera PRESENTA estado; no crea otra máquina de confirmación ni toca
envío, persistencia, reservas ni cierre. Aquí se fija:

- el indicador de propuesta sigue a la propuesta REAL del snapshot, también al
  confirmar, rechazar, fallar o cambiar de sesión;
- el proveedor y su disponibilidad salen de la MISMA llamada que alimenta el
  riel, sin nombres codificados y conservando el «—» cuando el estado es
  desconocido;
- la brasa es el resumen técnico que ya calculaba el binder, etiquetado por lo
  que hace y no como un ánimo;
- entrar en Conversación retira del riel lo que la cabecera ya muestra, y
  salir lo restaura — con la regla de plegado intacta.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QFrame, QLabel  # noqa: E402

from asuna.interfaces.desktop import fake_facade  # noqa: E402

from asuna.interfaces.desktop.controllers.conversation import (  # noqa: E402
    ConfirmationView,
    ConversationSnapshot,
    ConversationState,
    SessionItemView,
    TurnView,
)
from asuna.interfaces.desktop.conversation_binder import (  # noqa: E402
    ConversationBinder,
)
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.views.conversation import (  # noqa: E402
    SESSIONS_HIDE_BELOW,
    ConversationView,
)
from asuna.interfaces.desktop.widgets import metricas  # noqa: E402
from asuna.interfaces.desktop.widgets.ember import EmberIndicator  # noqa: E402
from asuna.interfaces.desktop.widgets.nav_rail import NavRail  # noqa: E402

_LARGO = (
    "Te resumo lo que me contaste del turno nuevo, porque son varias cosas: "
    "entras a las seis tres días por semana, duermes mal las primeras horas y "
    "a media tarde se te cae la concentración, sobre todo los martes."
) * 3


def _snap(**kw) -> ConversationSnapshot:  # noqa: ANN003
    base = dict(
        estado=ConversationState.READY,
        sesiones=(SessionItemView("s1", "Conversación del 21 de julio", 2, True),),
        session_activa="s1",
        turnos=(),
        confirmacion=None,
        disponibilidad="disponible",
        puede_enviar=True,
        pensando=False,
        aviso=None,
    )
    base.update(kw)
    return ConversationSnapshot(**base)


def _confirmacion(**kw) -> ConfirmationView:  # noqa: ANN003
    return ConfirmationView(lineas=("Voy a guardar:", "«algo ficticio»"), **kw)


def _pendiente(vista: ConversationView) -> QLabel:
    etiqueta = vista.findChild(QLabel, "conversationPending")
    assert etiqueta is not None, "la cabecera no tiene indicador de propuesta"
    return etiqueta


def _hay_tarjeta(vista: ConversationView) -> bool:
    """La tarjeta de confirmación REAL montada en el hilo, no el indicador."""
    tarjeta = vista.findChild(QFrame, "confirmCard")
    return tarjeta is not None and tarjeta.isVisible()


def _asentar(veces: int = 5) -> None:
    for _ in range(veces):
        QApplication.processEvents()


def _texto_recortado(etiqueta: QLabel) -> bool:
    """El texto NO cabe en el espacio de contenido que el layout le concedió.

    Hace falta porque `isVisibleTo`, `visibleRegion` y la contención dentro de
    la ventana pueden estar las tres bien mientras Qt pinta media palabra: la
    caja del QLabel entra entera, su TEXTO no. `contentsRect()` ya descuenta el
    relleno y el borde que pone el QSS, y `text()` es lo que se pinta —si el
    widget elide, aquí se mide la versión elidida—."""
    return (etiqueta.fontMetrics().horizontalAdvance(etiqueta.text())
            > etiqueta.contentsRect().width())


def _piezas_de_texto(ventana: MainWindow) -> dict:
    vista = ventana.conversation
    return {
        "sesiones": vista._toggle,                       # noqa: SLF001
        "título": vista.findChild(QLabel, "surfaceTitle"),
        "propuesta pendiente": vista.findChild(QLabel, "conversationPending"),
        "proveedor": vista.findChild(QLabel, "providerChip"),
    }


def _recortes(ventana: MainWindow) -> list[str]:
    """Rótulos de la cabecera a los que el layout dio menos de lo que piden.

    Se mide contra lo que CADA widget pide, no contra un número de píxeles:
    la suite corre con el plugin `offscreen`, que en Windows no resuelve las
    fuentes y devuelve métricas casi del doble que las reales. Un umbral fijo
    aquí mediría el entorno, no el producto. La legibilidad con la fuente de
    verdad se comprueba aparte, en `qa/ui2_escalas.py`, con plataforma nativa.

    Un widget que declara un ancho máximo (el chip de proveedor: 208 px) pide
    como mucho ese máximo; que su texto no quepa dentro es asunto suyo —su
    propia elisión— y no de esta cabecera."""
    malos = []
    for nombre, w in _piezas_de_texto(ventana).items():
        if w is None or not w.isVisibleTo(ventana):
            continue
        pide = w.sizeHint().width()
        tope = w.maximumWidth()
        concedido = w.width()
        if concedido < min(pide, tope):
            malos.append(f"{nombre}: el layout le dio {concedido} px de los "
                         f"{min(pide, tope)} que pide")
        elif _texto_recortado(w):  # el tope no exime al texto realmente pintado
            malos.append(f"{nombre}: el texto no cabe en "
                         f"{w.contentsRect().width()} px")
    return sorted(malos)


def _cajas_fuera(ventana: MainWindow) -> list[str]:
    """Lo que la comprobación ANTIGUA miraba: caja visible, sin recorte de un
    ancestro y dentro de la ventana. Se conserva para poder demostrar que
    pasaba mientras el texto se cortaba."""
    marco = QRect(0, 0, ventana.width(), ventana.height())
    malas = []
    for nombre, w in _piezas_de_texto(ventana).items():
        if w is None:
            malas.append(nombre + ": no existe")
            continue
        if not w.isVisibleTo(ventana):
            continue      # qué se ve y qué no lo fijan otras pruebas
        region = w.visibleRegion()
        if region.isEmpty() or region.boundingRect().size() != w.rect().size():
            malas.append(nombre)
            continue
        if not marco.contains(QRect(w.mapTo(ventana, QPoint(0, 0)), w.size())):
            malas.append(nombre)
    return sorted(malas)


def _ventana(qtbot, ancho: int = 900, alto: int = 600, *,  # noqa: ANN001
             proveedor: str = "local", disponibilidad: str = "no_disponible",
             propuesta: bool = True) -> MainWindow:
    """La misma receta con la que se reprodujo el defecto: tamaño, proveedor,
    instantánea ficticia y eventos procesados."""
    ventana = MainWindow()
    qtbot.addWidget(ventana)
    ventana.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    ventana.resize(ancho, alto)
    ventana.set_provider(proveedor, disponibilidad)
    ventana.show()
    instantanea = (
        _snap(estado=ConversationState.PENDING_CONFIRMATION,
              confirmacion=_confirmacion(), disponibilidad=disponibilidad)
        if propuesta else _snap(disponibilidad=disponibilidad)
    )
    ventana.show_conversation(instantanea)
    _asentar()
    return ventana


def _pulsar_sesiones(ventana: MainWindow) -> None:
    """El botón REAL, no `_toggle_panel()`: el defecto aparece por la vía que
    usa una persona."""
    boton = ventana.conversation._toggle          # noqa: SLF001
    assert boton.isVisibleTo(ventana), "«Sesiones» no está disponible aquí"
    boton.click()
    _asentar()


class TestIndicadorDePropuesta:
    """Sigue a la propuesta real; nunca la deduce del historial."""

    def test_sin_propuesta_no_se_muestra(self, qtbot) -> None:  # noqa: ANN001
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.render(_snap())
        assert not _pendiente(vista).isVisibleTo(vista)

    def test_con_propuesta_se_muestra_sin_prometer_cantidades(self, qtbot) -> None:  # noqa: ANN001
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.render(_snap(estado=ConversationState.PENDING_CONFIRMATION,
                           confirmacion=_confirmacion()))
        etiqueta = _pendiente(vista)
        assert etiqueta.isVisibleTo(vista)
        assert etiqueta.text() == "Propuesta pendiente"
        # Nada de números: la reserva admite una, pero el conteo no se afirma.
        assert not any(c.isdigit() for c in etiqueta.text())

    @pytest.mark.parametrize("despues", [
        # Confirmada: el turno queda escrito en el hilo.
        dict(turnos=(TurnView(rol="assistant", texto="Lo guardo."),)),
        # Rechazada: ni turno nuevo ni aviso, la propuesta simplemente se va.
        dict(),
    ], ids=["confirmada", "rechazada"])
    def test_al_resolverse_desaparece(self, qtbot, despues: dict) -> None:  # noqa: ANN001
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.render(_snap(estado=ConversationState.PENDING_CONFIRMATION,
                           confirmacion=_confirmacion()))
        assert _pendiente(vista).isVisibleTo(vista)
        # El controlador emite un snapshot SIN confirmación en los dos casos,
        # y el hilo NO conserva la tarjeta.
        vista.render(_snap(**despues))
        assert not _pendiente(vista).isVisibleTo(vista)
        assert vista.findChild(QFrame, "confirmCard") is None

    def test_una_operacion_que_falla_no_deja_el_indicador_colgado(self, qtbot) -> None:  # noqa: ANN001
        """Si la resolución falla, el controlador mantiene la propuesta y un
        aviso: el indicador sigue puesto porque la propuesta SIGUE ahí."""
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.render(_snap(estado=ConversationState.PENDING_CONFIRMATION,
                           confirmacion=_confirmacion(procesando=True,
                                                      puede_confirmar=False),
                           aviso="No pude completar la operación."))
        assert _pendiente(vista).isVisibleTo(vista)
        # Y cuando el fallo termina retirando la propuesta, se va con ella.
        vista.render(_snap(aviso="No pude completar la operación."))
        assert not _pendiente(vista).isVisibleTo(vista)

    def test_cambiar_de_sesion_no_arrastra_la_propuesta_de_otra(self, qtbot) -> None:  # noqa: ANN001
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.render(_snap(estado=ConversationState.PENDING_CONFIRMATION,
                           confirmacion=_confirmacion()))
        otra = (SessionItemView("s2", "Conversación del 20 de julio", 4, True),)
        vista.render(_snap(sesiones=otra, session_activa="s2"))
        assert not _pendiente(vista).isVisibleTo(vista)

    def test_ocultar_y_volver_conserva_el_indicador(self, qtbot) -> None:  # noqa: ANN001
        """REGRESIÓN (revisión independiente). Ocultar la vista NO purga el
        hilo: la tarjeta sigue montada. Apagar el indicador al ocultar dejaba
        la cabecera negando una propuesta que seguía en pantalla, porque nadie
        vuelve a renderizar al regresar."""
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vista.show()
        vista.render(_snap(estado=ConversationState.PENDING_CONFIRMATION,
                           confirmacion=_confirmacion()))
        assert _pendiente(vista).isVisible()
        vista.hide()
        assert not _pendiente(vista).isVisible()   # nada se ve con el padre oculto
        vista.show()
        QApplication.processEvents()
        assert _hay_tarjeta(vista), "el hilo conserva la tarjeta al volver"
        assert _pendiente(vista).isVisible()

    def test_cambiar_de_superficie_y_volver_no_apaga_el_indicador(self, qtbot) -> None:  # noqa: ANN001
        """REGRESIÓN (revisión independiente). `QStackedWidget` oculta la vista
        anterior en cada cambio de superficie y `show_conversation_view` NO
        re-renderiza: al volver, la cabecera y el hilo no pueden contradecirse."""
        ventana = MainWindow()
        qtbot.addWidget(ventana)
        ventana.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        ventana.resize(1366, 768)
        ventana.show()
        ventana.show_conversation(
            _snap(estado=ConversationState.PENDING_CONFIRMATION,
                  confirmacion=_confirmacion())
        )
        assert _pendiente(ventana.conversation).isVisible()
        ventana.show_memory(fake_facade.memoria_inventario())
        ventana.show_conversation_view()
        QApplication.processEvents()
        assert _hay_tarjeta(ventana.conversation)
        assert _pendiente(ventana.conversation).isVisible()

    def test_es_informativo_y_no_una_accion(self, qtbot) -> None:  # noqa: ANN001
        vista = ConversationView()
        qtbot.addWidget(vista)
        etiqueta = _pendiente(vista)
        assert isinstance(etiqueta, QLabel)      # no es un botón
        assert etiqueta.accessibleName() == "Propuesta pendiente"
        assert "esperando tu respuesta" in etiqueta.toolTip()
        assert "nada se ha guardado" in etiqueta.toolTip().lower()


class TestProveedorYDisponibilidad:
    """El nombre no se codifica: viene de la configuración real."""

    @pytest.mark.parametrize("proveedor, esperado", [
        ("local", "Local"), ("nube", "Nube"), ("openai", "Openai"),
    ])
    def test_el_nombre_es_el_configurado(self, qtbot, proveedor, esperado) -> None:  # noqa: ANN001
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.set_provider(proveedor, "disponible")
        chip = vista.findChild(QLabel, "providerChip")
        assert chip is not None and chip.text().startswith(esperado)

    @pytest.mark.parametrize("disponibilidad, etiqueta", [
        ("disponible", "disponible"),
        ("sin_conexion", "sin conexión"),
        ("no_disponible", "no disponible"),
        ("desconocida", "—"),
    ])
    def test_la_incertidumbre_se_conserva(self, qtbot, disponibilidad, etiqueta) -> None:  # noqa: ANN001
        """«desconocida» no se traduce a «disponible»: el contrato no lo sabe
        y la cabecera tampoco lo inventa."""
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.set_provider("local", disponibilidad)
        chip = vista.findChild(QLabel, "providerChip")
        assert chip.accessibleName().endswith(etiqueta)  # UI-6: texto puede elidirse


class TestBrasaComoSenalTecnica:
    def test_la_cabecera_muestra_el_estado_que_reparte_la_ventana(self, qtbot) -> None:  # noqa: ANN001
        ventana = MainWindow()
        qtbot.addWidget(ventana)
        ventana.set_ember("sin_conexion")
        assert ventana.conversation._ember._state == "sin_conexion"  # noqa: SLF001

    def test_no_se_le_atribuye_un_animo(self, qtbot) -> None:  # noqa: ANN001
        vista = ConversationView()
        qtbot.addWidget(vista)
        nombre = vista._ember.accessibleName()          # noqa: SLF001
        tooltip = vista._ember.toolTip()                # noqa: SLF001
        assert "técnic" in nombre.lower()
        assert "no expresa un ánimo" in tooltip.lower()

    @pytest.mark.parametrize("estado,texto", [
        ("pensando", "pensando"),
        ("atencion", "algo espera tu respuesta"),
        ("sin_conexion", "proveedor no disponible"),
        ("pausada", "en pausa"),
        ("serena", "en reposo"),
    ])
    def test_el_estado_llega_a_quien_no_ve_el_punto(self, qtbot, estado, texto) -> None:  # noqa: ANN001
        """El nombre accesible es fijo («Estado técnico de la conversación»):
        nombra el widget, no el valor. El valor va en la descripción y en el
        tooltip, o no llega a nadie."""
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.set_ember_state(estado)
        brasa = vista._ember                                  # noqa: SLF001
        assert brasa.accessibleDescription() == texto
        assert texto in brasa.toolTip()

    def test_el_tooltip_no_promete_lo_que_el_punto_no_distingue(self, qtbot) -> None:  # noqa: ANN001
        """Premisa comprobada en el propio widget: «pensando» y «serena»
        comparten color y solo los separa la respiración, que «Reducir
        movimiento» apaga. El tooltip lo dice en vez de listar cuatro estados
        como si el punto los mostrara todos."""
        punto = EmberIndicator(18)
        qtbot.addWidget(punto)
        punto.set_state("serena")
        reposo = punto._core_color().name()                   # noqa: SLF001
        punto.set_state("pensando")
        assert punto._core_color().name() == reposo           # noqa: SLF001
        punto.set_reduce_motion(True)
        assert not punto._timer.isActive()                    # noqa: SLF001

        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.set_ember_state("pensando")
        tooltip = vista._ember.toolTip().lower()              # noqa: SLF001
        assert "reducir movimiento" in tooltip
        assert "no separa" in tooltip

    def test_un_estado_desconocido_no_deja_la_cabecera_mintiendo(self, qtbot) -> None:  # noqa: ANN001
        """`EmberIndicator.set_state` ignora lo que no conoce; la descripción
        y el tooltip tienen que ignorarlo igual, no quedarse a medias."""
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.set_ember_state("atencion")
        vista.set_ember_state("euforica")
        brasa = vista._ember                                  # noqa: SLF001
        assert brasa._state == "atencion"                     # noqa: SLF001
        assert brasa.accessibleDescription() == "algo espera tu respuesta"

    def test_el_mapeo_del_binder_no_cambia(self) -> None:
        """UI-2 etiqueta la brasa; NO toca cómo se calcula."""
        estado = ConversationBinder._ember_state              # noqa: SLF001
        assert estado(_snap(pensando=True)) == "pensando"
        assert estado(_snap(confirmacion=_confirmacion())) == "atencion"
        assert estado(_snap(disponibilidad="sin_conexion")) == "sin_conexion"
        assert estado(_snap()) == "serena"


class TestRielSinDuplicar:
    def test_en_conversacion_el_riel_no_repite_brasa_ni_proveedor(self, qtbot) -> None:  # noqa: ANN001
        ventana = MainWindow()
        qtbot.addWidget(ventana)
        ventana.show_conversation(_snap())
        assert not ventana.rail.ember.isVisibleTo(ventana.rail)
        assert not ventana.rail.chip.isVisibleTo(ventana.rail)

    def test_al_salir_se_restaura(self, qtbot) -> None:  # noqa: ANN001
        ventana = MainWindow()
        qtbot.addWidget(ventana)
        ventana.resize(1366, 768)  # outside conversation the rail follows width
        ventana.show_conversation(_snap())
        ventana.show_memory(__import__(
            "asuna.interfaces.desktop.fake_facade", fromlist=["x"]
        ).memoria_inventario())
        assert ventana.rail.ember.isVisibleTo(ventana.rail)
        assert ventana.rail.chip.isVisibleTo(ventana.rail)

    def test_el_plegado_sigue_mandando_sobre_el_chip(self, qtbot) -> None:  # noqa: ANN001
        """Fuera de Conversación y con el riel plegado, el chip sigue oculto:
        la cabecera no puede resucitarlo."""
        ventana = MainWindow()
        qtbot.addWidget(ventana)
        ventana.rail.set_collapsed(True)
        ventana.show_conversation(_snap())
        ventana.show_memory(__import__(
            "asuna.interfaces.desktop.fake_facade", fromlist=["x"]
        ).memoria_inventario())
        assert not ventana.rail.chip.isVisibleTo(ventana.rail)
        assert ventana.rail.ember.isVisibleTo(ventana.rail)

    @pytest.mark.parametrize("plegado", [False, True])
    def test_los_destinos_del_riel_no_se_mueven(self, qtbot, plegado: bool) -> None:  # noqa: ANN001
        """REGRESIÓN (revisión independiente). Al retirar brasa y chip su alto
        quedaba libre, el muelle lo absorbía y «Estado» —un destino de
        navegación, no una señal— se desplazaba al entrar en Conversación."""
        riel = NavRail()
        qtbot.addWidget(riel)
        riel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        riel.setFixedHeight(600)
        riel.show()
        riel.set_collapsed(plegado)
        riel.layout().activate()
        boton = riel._buttons["estado"]
        antes = boton.geometry()
        riel.set_senales_visibles(False)
        riel.layout().activate()
        assert boton.geometry() == antes, "«Estado» se movió al entrar"
        riel.set_senales_visibles(True)
        riel.layout().activate()
        assert boton.geometry() == antes, "«Estado» se movió al salir"

    def test_una_sola_fuente_alimenta_riel_y_cabecera(self, qtbot) -> None:  # noqa: ANN001
        ventana = MainWindow()
        qtbot.addWidget(ventana)
        ventana.set_provider("local", "no_disponible")
        chip_riel = ventana.rail.chip.accessibleName()
        chip_cab = ventana.conversation.findChild(QLabel, "providerChip").accessibleName()
        assert chip_riel == chip_cab == "Local · no disponible"


class TestVentanaEstrechaYTextoLargo:
    def test_a_900x600_nada_de_la_cabecera_queda_recortado(self, qtbot) -> None:  # noqa: ANN001
        """No basta con que el `sizeHint` sea pequeño: lo que importa es que
        cada pieza se VEA entera dentro de la ventana, con el riel plegado,
        el conmutador de sesiones presente y una propuesta en curso."""
        ventana = MainWindow()
        qtbot.addWidget(ventana)
        ventana.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        ventana.resize(900, 600)
        ventana.show()
        ventana.show_conversation(_snap(
            estado=ConversationState.PENDING_CONFIRMATION,
            confirmacion=_confirmacion()))
        ventana.resize(900, 600)
        QApplication.processEvents()

        vista = ventana.conversation
        piezas = {
            "brasa": vista._ember,                    # noqa: SLF001
            "pendiente": _pendiente(vista),
            "proveedor": vista.findChild(QLabel, "providerChip"),
            "título": vista.findChild(QLabel, "surfaceTitle"),
        }
        marco = QRect(0, 0, 900, 600)
        for nombre, w in piezas.items():
            assert w is not None and w.isVisibleTo(ventana), nombre
            region = w.visibleRegion()
            assert not region.isEmpty(), f"{nombre} no se ve"
            assert region.boundingRect().size() == w.rect().size(), (
                f"{nombre} recortado")
            en_ventana = QRect(w.mapTo(ventana, QPoint(0, 0)), w.size())
            assert marco.contains(en_ventana), f"{nombre} fuera de la ventana"

    def test_un_nombre_de_proveedor_larguisimo_no_rompe_la_cabecera(self, qtbot) -> None:  # noqa: ANN001
        """El `ProviderChip` ya elide y acota a 208 px; la cabecera lo hereda
        en vez de inventar otra regla."""
        vista = ConversationView()
        qtbot.addWidget(vista)
        vista.set_provider("un-proveedor-con-nombre-larguisimo-de-verdad",
                           "disponible")
        chip = vista.findChild(QLabel, "providerChip")
        assert chip.maximumWidth() == 208
        assert chip.text().endswith("…")
        assert "larguisimo" in chip.toolTip()

    def test_un_turno_larguisimo_no_desplaza_la_cabecera(self, qtbot) -> None:  # noqa: ANN001

        ventana = MainWindow()
        qtbot.addWidget(ventana)
        ventana.resize(900, 600)
        ventana.show_conversation(_snap())
        antes = ventana.conversation._header.height()      # noqa: SLF001
        ventana.show_conversation(_snap(
            turnos=(TurnView(rol="assistant", texto=_LARGO),)))
        assert ventana.conversation._header.height() == antes  # noqa: SLF001


class TestCabeceraConSesionesAbierto:
    """El panel de sesiones le quita a la cabecera casi un tercio del ancho.
    Reproducido por Pixel sobre `c7330c0` y aquí: con el panel abierto a
    900×600, «Conversación», «Propuesta pendiente» y el proveedor se cortaban
    a media palabra mientras todas las cajas seguían dentro de la ventana."""

    @pytest.mark.parametrize("disponibilidad", ["disponible", "no_disponible"])
    def test_al_abrir_sesiones_no_se_corta_ningun_rotulo(self, qtbot, disponibilidad) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, disponibilidad=disponibilidad)
        assert _recortes(ventana) == [] and _cajas_fuera(ventana) == []
        _pulsar_sesiones(ventana)
        assert ventana.conversation._panel.isVisible()      # noqa: SLF001
        assert _recortes(ventana) == [] and _cajas_fuera(ventana) == []

    def test_cerrado_abierto_cerrado_con_el_boton_real(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot)
        assert _recortes(ventana) == [] and _cajas_fuera(ventana) == []
        _pulsar_sesiones(ventana)
        assert _recortes(ventana) == [] and _cajas_fuera(ventana) == []
        _pulsar_sesiones(ventana)
        assert not ventana.conversation._panel.isVisible()  # noqa: SLF001
        assert _recortes(ventana) == [] and _cajas_fuera(ventana) == []

    def test_la_cabecera_decide_por_el_ancho_que_tiene(self, qtbot) -> None:  # noqa: ANN001
        """LA prueba del mecanismo, y la única que no depende de la fuente del
        entorno: se le fija el ancho a la cabecera y se mira su decisión. En
        240 px no cabe con ninguna fuente; en 1600 cabe con cualquiera.

        Hace falta porque las demás no bastan: la suite corre con `offscreen`,
        que en Windows mide casi el doble, así que allí la cabecera ya está en
        dos filas antes de tocar «Sesiones» y un `_recortes() == []` se cumple
        igual aunque nadie recoloque nada. Comprobado: quitando el filtro de
        eventos de la cabecera, las otras pruebas pasan enteras y el defecto
        original vuelve con la fuente real."""
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        cabecera = vista._header                          # noqa: SLF001
        for ancho, dos_filas in ((240, True), (1600, False), (240, True)):
            cabecera.setFixedWidth(ancho)
            _asentar()
            assert vista._cabecera_en_dos_filas is dos_filas, f"a {ancho} px"  # noqa: SLF001
            # Y no se queda más alta de la cuenta: el aire de la segunda fila
            # solo existe cuando hay segunda fila.
            assert cabecera.height() == cabecera.sizeHint().height(), f"a {ancho} px"
            # A 240 px no cabe ni en dos filas —eso es lo que fija la
            # contraprueba—, así que solo se exige legibilidad donde sobra
            # sitio. Y a 1600 la cabecera es más ancha que la ventana a
            # propósito: la contención se comprueba con anchos reales, no aquí.
            if ancho == 1600:
                assert _recortes(ventana) == []

    def test_sin_propuesta_tambien_cabe(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, propuesta=False)
        _pulsar_sesiones(ventana)
        assert not _pendiente(ventana.conversation).isVisible()
        assert _recortes(ventana) == []

    def test_la_segunda_fila_solo_aparece_cuando_hace_falta(self, qtbot) -> None:  # noqa: ANN001
        """Si la cabecera se partiera siempre, la prueba anterior pasaría sin
        que la solución sirva de nada. A 1920×1080 sobra sitio para todo en una
        sola fila; con el panel abierto a 900×600 no lo hay."""
        ancha = _ventana(qtbot, ancho=1920, alto=1080)
        assert ancha.conversation._cabecera_en_dos_filas is False  # noqa: SLF001
        estrecha = _ventana(qtbot)
        _pulsar_sesiones(estrecha)
        assert estrecha.conversation._cabecera_en_dos_filas is True  # noqa: SLF001
        assert _pendiente(estrecha.conversation).isVisible()
        assert estrecha.conversation._chip.isVisible()             # noqa: SLF001

    @pytest.mark.parametrize("ancho", [900, 999, 1000, 1001])
    def test_alrededor_del_umbral_de_sesiones(self, qtbot, ancho: int) -> None:  # noqa: ANN001
        """A ambos lados del antiguo umbral, sesiones es opcional y legible."""
        ventana = _ventana(qtbot, ancho=ancho)
        vista = ventana.conversation
        assert vista._toggle.isVisibleTo(ventana)                 # noqa: SLF001
        assert not vista._panel.isVisible()                       # noqa: SLF001
        assert _recortes(ventana) == []
        _pulsar_sesiones(ventana)
        assert _recortes(ventana) == []

    def test_cruzar_el_umbral_a_lo_ancho_no_deja_recortes(self, qtbot) -> None:  # noqa: ANN001
        """Conserva el panel abierto al redimensionar en ambos sentidos."""
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        for ancho in (940, 999, 1000, 1100, 1199, 1200, 999, 900):
            ventana.resize(ancho, 600)
            _asentar()
            assert vista._toggle.isVisibleTo(ventana)             # noqa: SLF001
            if not vista._panel.isVisible():                      # noqa: SLF001
                _pulsar_sesiones(ventana)
            assert vista._panel.isVisible()                        # noqa: SLF001
            assert _recortes(ventana) == [], f"a {ancho} px"
            assert _cajas_fuera(ventana) == [], f"a {ancho} px"

    def test_los_correctivos_anteriores_siguen_en_pie(self, qtbot) -> None:  # noqa: ANN001
        """Con el panel abierto: el indicador vuelve al regresar a Conversación
        y el riel no mueve «Estado»."""
        ventana = _ventana(qtbot)
        _pulsar_sesiones(ventana)
        estado = ventana.rail._buttons["estado"]            # noqa: SLF001
        sitio = estado.geometry()
        assert _pendiente(ventana.conversation).isVisible()
        ventana.show_memory(fake_facade.memoria_inventario())
        _asentar()
        assert ventana.rail._buttons["estado"].geometry() == sitio   # noqa: SLF001
        ventana.show_conversation_view()
        _asentar()
        assert _hay_tarjeta(ventana.conversation)
        assert _pendiente(ventana.conversation).isVisible()
        assert estado.geometry() == sitio
        assert _recortes(ventana) == []

    def _ancho_justo(self, vista) -> int:  # noqa: ANN001
        """El ancho exacto que hoy ocupa la fila del título, sin un píxel de
        sobra. Sale del propio layout, no de una fórmula copiada."""
        m = vista._header.layout().contentsMargins()          # noqa: SLF001
        return vista._fila_titulo.sizeHint().width() + m.left() + m.right()  # noqa: SLF001

    def test_al_aparecer_la_propuesta_la_cabecera_se_recoloca(self, qtbot) -> None:  # noqa: ANN001
        """El indicador no aparece por un cambio de tamaño: aparece porque
        llega una propuesta. Si `render` no recolocara, se metería en una fila
        que ya no le da sitio."""
        ventana = _ventana(qtbot, propuesta=False)
        vista = ventana.conversation
        vista._header.setFixedWidth(self._ancho_justo(vista))   # noqa: SLF001
        _asentar()
        assert vista._cabecera_en_dos_filas is False            # noqa: SLF001
        ventana.show_conversation(
            _snap(estado=ConversationState.PENDING_CONFIRMATION,
                  confirmacion=_confirmacion(), disponibilidad="no_disponible"))
        _asentar()
        assert _pendiente(vista).isVisible()
        assert vista._cabecera_en_dos_filas is True             # noqa: SLF001
        assert _recortes(ventana) == []

    def test_al_cambiar_el_proveedor_la_cabecera_se_recoloca(self, qtbot) -> None:  # noqa: ANN001
        """Otro cambio de ancho sin redimensionar nada: la disponibilidad y el
        nombre del proveedor mueven la cuenta."""
        ventana = _ventana(qtbot, proveedor="ab", disponibilidad="desconocida",
                           propuesta=False)
        vista = ventana.conversation
        vista._header.setFixedWidth(self._ancho_justo(vista))   # noqa: SLF001
        _asentar()
        assert vista._cabecera_en_dos_filas is False            # noqa: SLF001
        ventana.set_provider("proveedor-de-nombre-considerable", "sin_conexion")
        _asentar()
        assert vista._cabecera_en_dos_filas is True             # noqa: SLF001

    def test_el_aire_entre_filas_es_el_ritmo_declarado(self, qtbot) -> None:  # noqa: ANN001
        """Ni un número inventado: el hueco entre las dos filas es el mismo
        espacio de columna que usan las cinco superficies. Y cuando vuelve a
        una fila no queda aire sobrante."""
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        vista._header.setFixedWidth(240)                        # noqa: SLF001
        _asentar()
        assert vista._cabecera_en_dos_filas is True             # noqa: SLF001
        assert (vista._fila_estado.contentsMargins().top()      # noqa: SLF001
                == metricas.espacio_columna(ventana.width()))
        vista._header.setFixedWidth(1600)                       # noqa: SLF001
        _asentar()
        assert vista._cabecera_en_dos_filas is False            # noqa: SLF001
        assert vista._fila_estado.contentsMargins().top() == 0  # noqa: SLF001

    def test_contraprueba_la_comprobacion_ve_lo_que_la_geometria_no(self, qtbot) -> None:  # noqa: ANN001
        """Sin esto, la comprobación nueva podría ser otra que no detecta nada.

        Se estrecha solo el título a mano: todas las cajas siguen dentro de la
        ventana, visibles y sin recorte de ningún ancestro —la comprobación
        ANTIGUA da el visto bueno— y aun así hay palabras cortadas."""
        ventana = _ventana(qtbot)
        titulo = ventana.conversation.findChild(QLabel, "surfaceTitle")
        titulo.setFixedWidth(20)  # UI-6: aislar recorte, sin depender del mínimo del chip
        _asentar()
        assert _cajas_fuera(ventana) == [], "la comprobación antigua aprueba"
        assert _recortes(ventana), "y sin embargo hay texto cortado"
