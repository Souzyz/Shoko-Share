"""UI-3 · el hilo de Conversación en la dirección A «Hilo cálido».

Aquí se fija que la geometría del hilo siga el espacio REAL de que dispone, no
una cuenta reconstruida a partir del ancho de ventana. El defecto que abre este
lote: con el panel de sesiones abierto a 900×600 la tarjeta de confirmación
conservaba 640 px cuando solo había 532 visibles, porque `_thread_column_width`
daba el panel por ausente por debajo de `SESSIONS_HIDE_BELOW` y abrir el panel
no rehacía el cálculo.

Comprobar el tamaño exterior no basta: una tarjeta puede medir lo que le
mandaron y tener sus botones fuera de la parte visible. Aquí se comprueba que
las acciones existan y se vean de verdad dentro del viewport del hilo.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QFont,
    QFontMetrics,
    QTextCursor,
    QTextDocument,
    QTextOption,
)
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.controllers.conversation import (  # noqa: E402
    ConfirmationView,
    ConversationSnapshot,
    ConversationState,
    SessionItemView,
    TurnView,
)
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.widgets import metricas  # noqa: E402
from asuna.interfaces.desktop.views.conversation import (  # noqa: E402
    SESSIONS_HIDE_BELOW,
    ConversationView,
    CuerpoDeTurno,
)

_LARGO = (
    "Te resumo lo que me contaste, porque son varias cosas a la vez: entras a "
    "las seis tres días por semana, duermes mal las primeras horas, y a media "
    "tarde se te cae la concentración justo cuando más te haría falta."
)
_URL = "https://ejemplo.invalid/" + "ruta" * 35
_HEX = "a3f" + "9c4e17b2" * 8
_MULTILINEA = "Primera línea.\nSegunda línea, algo más larga que la anterior."
_CITA_LARGA = (
    "«Tu dentista es la Dra. Ríos, con consultorio en Roma Norte, y prefieres "
    "las citas de media mañana porque por la tarde sales tarde del trabajo.»"
)


def _asentar(veces: int = 6) -> None:
    for _ in range(veces):
        QApplication.processEvents()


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
    return ConfirmationView(lineas=("Voy a guardar:", _CITA_LARGA), **kw)


def _ventana(qtbot, ancho: int = 900, alto: int = 600, *,  # noqa: ANN001
             propuesta: bool = True, turnos: bool = True) -> MainWindow:
    ventana = MainWindow()
    qtbot.addWidget(ventana)
    ventana.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    ventana.resize(ancho, alto)
    ventana.set_provider("local", "disponible")
    ventana.show()
    ventana.show_conversation(_snap(
        estado=(ConversationState.PENDING_CONFIRMATION if propuesta
                else ConversationState.READY),
        confirmacion=_confirmacion() if propuesta else None,
        turnos=((TurnView(rol="user", texto=_LARGO),
                 TurnView(rol="assistant", texto=_LARGO)) if turnos else ()),
    ))
    _asentar()
    return ventana


def _pulsar_sesiones(ventana: MainWindow) -> None:
    """El botón real, sin redimensionar la ventana: es la vía por la que el
    hilo pierde 280 px de golpe."""
    boton = ventana.conversation._toggle          # noqa: SLF001
    assert boton.isVisibleTo(ventana), "«Sesiones» no está disponible aquí"
    boton.click()
    _asentar()


def _tarjeta(vista: ConversationView) -> QFrame | None:
    return vista.findChild(QFrame, "confirmCard")


def _viewport(vista: ConversationView) -> QWidget:
    return vista._scroll.viewport()               # noqa: SLF001


def _desborda(vista: ConversationView, w: QWidget) -> int:
    """Píxeles que el widget se sale del viewport del hilo por la derecha (0 si
    cabe). Horizontal a propósito: en vertical el hilo se desplaza."""
    vp = _viewport(vista)
    izquierda = w.mapTo(vp, QPoint(0, 0)).x()
    return max(0, izquierda + w.width() - vp.width())


def _al_final(vista: ConversationView) -> None:
    barra = vista._scroll.verticalScrollBar()     # noqa: SLF001
    barra.setValue(barra.maximum())
    _asentar()


def _acciones(vista: ConversationView) -> list[QPushButton]:
    tarjeta = _tarjeta(vista)
    assert tarjeta is not None, "no hay tarjeta de confirmación"
    return [b for b in tarjeta.findChildren(QPushButton)]


def _burbujas(vista: ConversationView) -> list[QFrame]:
    return [f for f in vista.findChildren(QFrame)
            if f.objectName() in ("userTurn", "asunaThread")]


class TestLaTarjetaSigueElEspacioReal:
    """REGRESIÓN. `_thread_column_width` reconstruía el ancho a partir del de
    la ventana y daba el panel por ausente por debajo de 1000; con el panel
    abierto la tarjeta se pasaba de largo."""

    def test_con_sesiones_abierto_la_tarjeta_cabe(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        assert _desborda(vista, _tarjeta(vista)) == 0
        _pulsar_sesiones(ventana)
        assert vista._panel.isVisible()           # noqa: SLF001
        assert _desborda(vista, _tarjeta(vista)) == 0

    def test_las_acciones_se_ven_de_verdad_con_sesiones_abierto(self, qtbot) -> None:  # noqa: ANN001
        """Que la tarjeta mida lo que le mandaron no dice nada de sus botones.
        Se baja el hilo hasta ella y se exigen las dos decisiones de UI-5."""
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        _pulsar_sesiones(ventana)
        _al_final(vista)
        botones = _acciones(vista)
        assert [b.text() for b in botones] == ["Sí", "No"]
        for boton in botones:
            assert boton.isVisibleTo(vista), f"«{boton.text()}» no se muestra"
            assert _desborda(vista, boton) == 0, f"«{boton.text()}» se sale"
            region = boton.visibleRegion()
            assert not region.isEmpty(), f"«{boton.text()}» no llega a pintarse"
            assert region.boundingRect().width() == boton.width(), (
                f"«{boton.text()}» se pinta a medias")

    def test_abrir_y_cerrar_sin_redimensionar_la_ventana(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        ancho_inicial = _tarjeta(vista).width()
        _pulsar_sesiones(ventana)
        estrecha = _tarjeta(vista).width()
        assert estrecha < ancho_inicial, (
            "con 280 px menos de sitio la tarjeta debería encoger")
        assert _desborda(vista, _tarjeta(vista)) == 0
        _pulsar_sesiones(ventana)
        assert not vista._panel.isVisible()       # noqa: SLF001
        assert _tarjeta(vista).width() == ancho_inicial, "no recuperó su ancho"
        assert _desborda(vista, _tarjeta(vista)) == 0

    def test_los_turnos_tampoco_se_salen(self, qtbot) -> None:  # noqa: ANN001
        """La burbuja del usuario se dimensiona con la misma cuenta que la tarjeta,
        así que se salía igual."""
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        _pulsar_sesiones(ventana)
        assert _burbujas(vista), "no hay turnos en el hilo"
        for burbuja in _burbujas(vista):
            assert _desborda(vista, burbuja) == 0, (
                f"el turno {burbuja.objectName()} se sale")

    @pytest.mark.parametrize("ancho", [900, 999, 1000, 1200, 1366, 1920])
    def test_a_cualquier_ancho_y_con_el_panel_como_toque(self, qtbot, ancho: int) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, ancho=ancho, alto=700)
        vista = ventana.conversation
        _pulsar_sesiones(ventana)
        assert vista._panel.isVisible()           # noqa: SLF001
        assert _desborda(vista, _tarjeta(vista)) == 0, f"a {ancho} px"
        for burbuja in _burbujas(vista):
            assert _desborda(vista, burbuja) == 0, f"a {ancho} px"

    def test_redimensionar_con_el_panel_abierto(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        for ancho in (900, 1000, 1199, 1200, 1279, 1280, 1000, 900):
            ventana.resize(ancho, 600)
            _asentar()
            if not vista._panel.isVisible():   # noqa: SLF001
                _pulsar_sesiones(ventana)
            assert _desborda(vista, _tarjeta(vista)) == 0, f"a {ancho} px"

    def test_contraprueba_el_desborde_se_detecta(self, qtbot) -> None:  # noqa: ANN001
        """Sin esto, `_desborda` podría devolver 0 siempre.

        Se mete en el hilo un widget ajeno más ancho que el viewport. Ajeno a
        propósito: a la tarjeta y a las burbujas el reajuste les corrige el
        ancho en cuanto se procesan eventos, así que forzarlas no demostraría
        nada."""
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        intruso = QLabel("intruso")
        ancho_forzado = _viewport(vista).width() + 200
        intruso.setFixedWidth(ancho_forzado)
        vista._thread_layout.addWidget(intruso)          # noqa: SLF001
        _asentar()
        # El rótulo nuevo de Shoko puede hacer aparecer la barra vertical al
        # asentar. El control fuerza el intruso, no un viewport inmutable.
        assert intruso.width() == ancho_forzado
        assert intruso.width() > _viewport(vista).width()
        assert _desborda(vista, intruso) > 0


class TestLasDosVoces:
    """La dirección A distingue al usuario y a Shoko por FORMA, no por color de
    texto: el usuario descansa sobre una superficie, Shoko es texto con una hebra."""

    def test_max_sobre_superficie_y_shoko_con_hebra(self, qtbot) -> None:  # noqa: ANN001
        # Importado aquí dentro, no arriba: así este archivo se colecciona
        # también sobre el árbol anterior, donde `TOKENS_UI3` todavía no
        # existe, y las regresiones de geometría se pueden clasificar allí.
        from asuna.interfaces.desktop.theme import (
            TOKENS, TOKENS_UI3, build_qss,
        )
        ventana = _ventana(qtbot, ancho=1366, alto=768, propuesta=False)
        vista = ventana.conversation
        nombres = [b.objectName() for b in _burbujas(vista)]
        assert nombres == ["userTurn", "asunaThread"]
        qss = build_qss()
        assert "QFrame#userTurn" in qss and TOKENS["bg_surface"] in qss
        # La hebra tiene nombre propio, derivado: mismo color, rol declarado.
        assert TOKENS_UI3["thread_edge"] == TOKENS["ember"]
        assert "QFrame#asunaThread" in qss
        assert f"border-left: 2px solid {TOKENS_UI3['thread_edge']}" in qss

    def test_la_hebra_es_solo_de_shoko(self, qtbot) -> None:  # noqa: ANN001
        """El gesto reconocible de la dirección A: la hebra no aparece en el
        turno del usuario ni en ninguna otra pieza del hilo."""
        ventana = _ventana(qtbot, ancho=1366, alto=768)
        vista = ventana.conversation
        con_hebra = [f.objectName() for f in vista.findChildren(QFrame)
                     if f.objectName() == "asunaThread"]
        assert con_hebra == ["asunaThread"]

    def test_max_a_la_derecha_y_shoko_a_la_izquierda(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, ancho=1366, alto=768, propuesta=False)
        vista = ventana.conversation
        col = vista._thread_col                       # noqa: SLF001
        max_, shoko = _burbujas(vista)
        assert max_.mapTo(col, QPoint(0, 0)).x() > shoko.mapTo(col, QPoint(0, 0)).x()
        assert shoko.mapTo(col, QPoint(0, 0)).x() == 0

    def test_sin_rotulos_de_voz(self, qtbot) -> None:  # noqa: ANN001
        """«MAX» y «SHOKO» son de la dirección B, que no se desarrolla. Se
        comprueba primero que hay turnos: si no, esto pasaría con el hilo
        vacío y no diría nada."""
        ventana = _ventana(qtbot, ancho=1366, alto=768, propuesta=False)
        assert len(_burbujas(ventana.conversation)) == 2
        textos = {e.text() for e in ventana.conversation.findChildren(QLabel)}
        assert "MAX" not in textos and "SHOKO" not in textos


class TestLecturaYRitmo:
    def test_el_cuerpo_del_hilo_y_sus_metricas_son_el_mismo_numero(self, qtbot) -> None:  # noqa: ANN001
        """El QSS pinta el texto y la vista calcula con él el ancho de la
        burbuja. Si se separan, la burbuja deja de corresponder al texto: con
        `_chat_fm` a 15 y el QSS a 16, un mensaje que cabía en una línea pasa a
        dos y nadie se entera.

        La versión anterior de esta prueba no medía nada: sus dos últimas
        líneas eran `assert None is None or …`, siempre ciertas. Ahora se
        comparan avances de texto reales, y se comprueba además que un píxel
        de diferencia SÍ se nota, para que la comparación no sea vacía en un
        entorno donde todos los tamaños midan igual."""
        from asuna.interfaces.desktop.theme import HILO_PX, build_qss
        assert HILO_PX == 16
        qss = build_qss()
        # El selector va por objectName, sin tipo: el cuerpo de un turno dejó
        # de ser un QLabel para poder partir cadenas sin espacios.
        assert f"#threadBody {{ font-size: {HILO_PX}px; }}" in qss
        # Y `chatBody` se queda como estaba: lo usa tambien Estado, que no es
        # de este lote.
        assert "QLabel#chatBody {{ font-size: 15px; }}".replace("{{", "{").replace("}}", "}") in qss

        def metricas_a(px: int) -> QFontMetrics:
            fuente = QFont("Segoe UI Variable")
            fuente.setPixelSize(px)
            return QFontMetrics(fuente)

        muestra = "Conversación con una frase de muestra"
        esperado = metricas_a(HILO_PX).horizontalAdvance(muestra)
        un_pixel_menos = metricas_a(HILO_PX - 1).horizontalAdvance(muestra)
        assert esperado != un_pixel_menos, "aquí un píxel no cambia nada: no hay qué comparar"
        vista = ConversationView()
        qtbot.addWidget(vista)
        assert vista._chat_fm.horizontalAdvance(muestra) == esperado  # noqa: SLF001

    @pytest.mark.parametrize("ancho,ritmo", [(900, 18), (1366, 24), (1920, 28)])
    def test_el_ritmo_del_hilo_sigue_al_rango(self, qtbot, ancho: int, ritmo: int) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, ancho=ancho, alto=700, propuesta=False)
        assert metricas.ritmo_hilo(ancho) == ritmo
        assert ventana.conversation._thread_layout.spacing() == ritmo  # noqa: SLF001

    def test_cambiar_de_rango_no_reconstruye_el_historial(self, qtbot) -> None:  # noqa: ANN001
        """El estilo se aplica sobre lo que ya está montado. Si un cambio de
        ritmo rehiciera los turnos, se perderían foco y selección y el censo
        de widgets se movería."""
        ventana = _ventana(qtbot, ancho=1920, alto=800, propuesta=False)
        vista = ventana.conversation
        antes = [id(w) for w in vista._turnos_widgets]     # noqa: SLF001
        vivos = len(vista.findChildren(QWidget))
        ventana.resize(900, 600)
        _asentar()
        assert vista._thread_layout.spacing() == 18        # noqa: SLF001
        assert [id(w) for w in vista._turnos_widgets] == antes  # noqa: SLF001
        assert len(vista.findChildren(QWidget)) == vivos

    def test_la_medida_de_lectura_no_se_pasa(self, qtbot) -> None:  # noqa: ANN001
        """A cualquier anchura, la columna del hilo se detiene en su máximo:
        una línea de 1900 px no se lee. Lo que mide de verdad es la primera
        aserción, sobre el widget; la segunda es la del cálculo, que su propio
        `min` ya garantiza y se deja como red."""
        ventana = _ventana(qtbot, ancho=1920, alto=800)
        vista = ventana.conversation
        assert vista._thread_col.width() <= 760            # noqa: SLF001
        assert vista._thread_column_width() <= 760         # noqa: SLF001

    def test_el_ancho_descuenta_la_barra_de_desplazamiento(self, qtbot) -> None:  # noqa: ANN001
        """Se pregunta al VIEWPORT, no al `QScrollArea`: cuando hay barra, esos
        píxeles no son del hilo. Con un hilo largo y sitio justo, confundirlos
        deja la tarjeta unos píxeles más ancha de lo que cabe."""
        ventana = _ventana(qtbot, alto=400, turnos=False, propuesta=True)
        vista = ventana.conversation
        largos = tuple(
            TurnView(rol=("user" if i % 2 else "assistant"), texto=_LARGO)
            for i in range(14)
        )
        ventana.show_conversation(_snap(
            estado=ConversationState.PENDING_CONFIRMATION,
            confirmacion=_confirmacion(), turnos=largos))
        _pulsar_sesiones(ventana)
        _asentar()
        scroll = vista._scroll                              # noqa: SLF001
        assert scroll.verticalScrollBar().isVisible(), "esta prueba necesita barra"
        assert scroll.viewport().width() < scroll.width(), "la barra ocupa sitio"
        margenes = vista._body_layout.contentsMargins()      # noqa: SLF001
        esperado = (scroll.viewport().width()
                    - margenes.left() - margenes.right())
        assert vista._thread_column_width() == min(760, esperado)  # noqa: SLF001
        assert _desborda(vista, _tarjeta(vista)) == 0


class TestLoQueNoDebeMoverse:
    def test_las_dos_acciones_y_sus_efectos(self, qtbot) -> None:  # noqa: ANN001
        """UI-5 autoriza dos decisiones; Memoria conserva sus tres acciones."""
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        confirmados, rechazos = [], []
        vista.confirm_requested.connect(lambda: confirmados.append(1))
        vista.reject_requested.connect(lambda: rechazos.append(1))
        tarjeta = _tarjeta(vista)
        tarjeta.si.click()
        tarjeta.no.click()
        assert confirmados == [1]
        assert rechazos == [1]

    def test_una_propuesta_no_es_una_accion_hecha(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot)
        textos = " ".join(e.text() for e in _tarjeta(ventana.conversation)
                          .findChildren(QLabel))
        assert "CONFIRMACIÓN" in textos
        assert "Voy a guardar" in textos          # futuro, no pasado
        assert "Guardado" not in textos and "He guardado" not in textos

    def test_al_abrir_sesiones_no_salta_al_final_del_hilo(self, qtbot) -> None:  # noqa: ANN001
        """Reajustar anchos no puede arrastrar la lectura al final. Si el usuario
        está leyendo más arriba, se queda donde estaba.

        El hilo se llena con turnos de sobra para que haya desplazamiento en
        cualquier entorno: con dos turnos y una ventana baja, en WSL cabía
        entero y la prueba se saltaba, que es lo mismo que no comprobar nada."""
        ventana = _ventana(qtbot, alto=400, turnos=False, propuesta=False)
        vista = ventana.conversation
        largos = tuple(
            TurnView(rol=("user" if i % 2 else "assistant"), texto=_LARGO)
            for i in range(14)
        )
        ventana.show_conversation(_snap(turnos=largos))
        _asentar()
        barra = vista._scroll.verticalScrollBar()          # noqa: SLF001
        _al_final(vista)
        assert barra.maximum() > 0, "el hilo tiene que desbordar para esta prueba"
        barra.setValue(0)
        _asentar()
        _pulsar_sesiones(ventana)
        assert barra.value() < barra.maximum(), "saltó al final del hilo"

    def test_el_foco_del_compositor_sobrevive_al_reajuste(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot)
        vista = ventana.conversation
        vista._input.setFocus()                            # noqa: SLF001
        enfocado = vista.focusWidget()
        _pulsar_sesiones(ventana)
        assert vista.focusWidget() is enfocado


def _cuerpos(vista: ConversationView) -> list[QWidget]:
    """Los cuerpos de los turnos que se ven, POR NOMBRE y no por tipo.

    Deliberado, y comprobado: si alguien devolviera el cuerpo a un `QLabel`
    —el defecto que abrió el residual, la cadena sin espacios recortada en
    silencio—, buscar por nombre lo encuentra y `_recorte` falla con «no
    expone el documento que pinta»; buscando por TIPO el bucle iteraría cero
    veces y las comprobaciones pasarían en vacío. Para el tipo concreto está
    `_cuerpos_vivos`. El recuento de `_todo_se_lee` cierra el otro lado."""
    return [w for w in vista.findChildren(QWidget)
            if w.objectName() == "threadBody" and w.isVisibleTo(vista)]


def _fuera_de_la_columna(vista: ConversationView, w: QWidget) -> int:
    """Píxeles que el widget se sale de la COLUMNA del hilo.

    Su contenedor real es la columna, que es más estrecha que el viewport del
    scroll: una pieza más ancha que su columna se recorta contra ella sin
    llegar nunca al borde de la vista, así que medir contra el viewport la
    dejaba pasar."""
    columna = vista._thread_col                    # noqa: SLF001
    izquierda = w.mapTo(columna, QPoint(0, 0)).x()
    return max(0, izquierda + w.width() - columna.width())


def _recorte(w: QWidget) -> str | None:
    """Qué se está recortando en el documento que SE PINTA.

    Mira la distribución efectiva —lo que Qt ya repartió en líneas—, no el
    tamaño del marco ni el medidor auxiliar ni un `minimumSizeHint` que
    redefine el mismo código bajo prueba. Comprobarlo por el marco fue el
    error que señaló la revisión: con la partición desactivada el marco sigue
    midiendo lo que le mandaron, el alto sigue siendo correcto y el texto se
    recorta en silencio.

    Cuatro cosas, en este orden: que ninguna línea pida más ancho del visible,
    que ninguna línea concreta lo pida, que el documento entero quepa de alto
    y que el último carácter caiga dentro. Nada de números absolutos: todo es
    el documento contra el hueco que de verdad se ve, así que la fuente falsa
    de `offscreen` no cambia el veredicto.

    Honestidad sobre las cuatro: las dos primeras son las que disparan. La de
    «cada línea» está subsumida —ninguna línea repartida mide más que
    `idealWidth`, medido en 216 casos— y la del último carácter también —solo
    cae fuera si el documento ya no cabía—. Se conservan porque el contrato
    las pide y porque dejan de estar subsumidas en cuanto alguna de las dos
    primeras cambie, no porque midan hoy algo aparte.

    Lo que NO ve: que un ANTEPASADO recorte al cuerpo. Con `offscreen`,
    `visibleRegion` devuelve el rectángulo entero del widget aunque esté fuera
    de la parte visible del hilo, así que eso se comprueba aparte, con
    `_fuera_de_la_columna`."""
    doc = getattr(w, "document", None)
    if doc is None:
        return "no expone el documento que pinta"
    doc = doc()
    # El documento se reparte en el VIEWPORT, pero el viewport no es lo que se
    # ve: `setViewportMargins` puede sacarlo fuera del widget, y entonces Qt
    # reparte a un ancho que nadie llega a ver. Se mide contra el más estrecho
    # de los tres: el viewport, el widget y lo que Qt dice que se pinta.
    # De ancho SÍ entra lo que Qt dice que se pinta; de alto NO: un turno
    # medio desplazado fuera del hilo tiene una región más baja que él y eso
    # es correcto —el hilo se desplaza en vertical—, mientras que en
    # horizontal no hay desplazamiento y recortar nunca lo es.
    region = w.visibleRegion().boundingRect()
    ancho = min(w.viewport().width(), w.width(),
                region.width() or w.width())
    alto = min(w.viewport().height(), w.height())
    doc.size()          # fuerza el reparto: sin esto las líneas aún no existen
    if doc.idealWidth() > ancho + 1:
        return (f"la línea más ancha pide {doc.idealWidth():.0f} px y solo "
                f"hay {ancho}")
    bloque = doc.begin()
    while bloque.isValid():
        distribucion = bloque.layout()
        for i in range(distribucion.lineCount()):
            natural = distribucion.lineAt(i).naturalTextWidth()
            if natural > ancho + 1:
                return f"una línea mide {natural:.0f} px y solo hay {ancho}"
        bloque = bloque.next()
    if doc.size().height() > alto + 1:
        return (f"el texto mide {doc.size().height():.0f} px de alto y solo "
                f"hay {alto}")
    cursor = w.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    final = w.cursorRect(cursor)
    if final.bottom() > alto + 1 or final.right() > ancho + 1:
        return (f"el final del texto cae en ({final.right()}, "
                f"{final.bottom()}) y el hueco es {ancho}x{alto}")
    return None


def _nada_se_sale(vista: ConversationView, nota: str = "") -> None:
    """Ninguna pieza del hilo se sale, ni del viewport ni de su COLUMNA.

    Lo segundo hay que decirlo aparte: una pieza más ancha que su columna se
    recorta contra ella y no llega al borde de la vista, así que medir solo
    contra el viewport la daba por buena."""
    piezas = _burbujas(vista) + [_tarjeta(vista)]
    assert len(piezas) == 3, f"{nota}: se esperaban dos turnos y una tarjeta"
    for pieza in piezas:
        assert _desborda(vista, pieza) == 0, (
            f"{nota}: {pieza.objectName()} se sale {_desborda(vista, pieza)} px "
            f"del hilo")
        assert _fuera_de_la_columna(vista, pieza) == 0, (
            f"{nota}: {pieza.objectName()} se sale "
            f"{_fuera_de_la_columna(vista, pieza)} px de la columna")


def _todo_se_lee(vista: ConversationView, nota: str = "") -> None:
    """Los DOS cuerpos muestran su texto entero.

    El recuento no es adorno: los bucles anteriores eran `for cuerpo in
    _cuerpos(vista)` sin más, y si el filtro dejaba de ver los cuerpos —un
    renombrado, un `hide()`— pasaban en verde sin comprobar nada."""
    cuerpos = _cuerpos(vista)
    assert len(cuerpos) == 2, f"{nota}: se esperaban dos cuerpos, hay {len(cuerpos)}"
    for cuerpo in cuerpos:
        assert _recorte(cuerpo) is None, f"{nota}: {_recorte(cuerpo)}"


def _con_textos(qtbot, *, max_: str, shoko: str, ancho: int = 900,  # noqa: ANN001
                alto: int = 600, abrir: bool = True) -> MainWindow:
    ventana = MainWindow()
    qtbot.addWidget(ventana)
    ventana.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    ventana.resize(ancho, alto)
    ventana.set_provider("local", "disponible")
    ventana.show()
    ventana.show_conversation(_snap(
        estado=ConversationState.PENDING_CONFIRMATION,
        confirmacion=_confirmacion(),
        turnos=(TurnView(rol="user", texto=max_),
                TurnView(rol="assistant", texto=shoko))))
    _asentar()
    if abrir:
        _pulsar_sesiones(ventana)
    return ventana


class TestCadenasSinEspacios:
    """REGRESIÓN. Una URL o un identificador largo no tienen dónde partirse.
    Reproducido por Pixel sobre `7a4567a`: con la URL SOLO en la respuesta de
    Shoko, la columna se planta en 760 px dentro de un viewport de 556 y los
    turnos se salen 228 px; con la URL solo en el turno del usuario, el marco cabe
    pero parte del texto no se puede leer."""

    @pytest.mark.parametrize("texto", [_URL, _HEX], ids=["url", "hexadecimal"])
    def test_solo_en_shoko_nada_se_sale_del_hilo(self, qtbot, texto: str) -> None:  # noqa: ANN001
        ventana = _con_textos(qtbot, max_="Texto breve.", shoko=texto)
        vista = ventana.conversation
        assert vista._thread_col.width() <= _viewport(vista).width()  # noqa: SLF001
        _nada_se_sale(vista)
        # Que nada se salga no dice que se lea: un cuerpo puede caber en el
        # hilo y recortar su texto dentro.
        _todo_se_lee(vista)

    @pytest.mark.parametrize("texto", [_URL, _HEX], ids=["url", "hexadecimal"])
    def test_solo_en_max_el_texto_entero_se_puede_leer(self, qtbot, texto: str) -> None:  # noqa: ANN001
        ventana = _con_textos(qtbot, max_=texto, shoko="Texto breve.")
        vista = ventana.conversation
        _todo_se_lee(vista)
        _nada_se_sale(vista)

    def test_en_los_dos_a_la_vez(self, qtbot) -> None:  # noqa: ANN001
        ventana = _con_textos(qtbot, max_=_URL, shoko=_HEX)
        vista = ventana.conversation
        assert vista._thread_col.width() <= _viewport(vista).width()  # noqa: SLF001
        _nada_se_sale(vista)
        _todo_se_lee(vista)

    @pytest.mark.parametrize("texto,nombre", [(_LARGO, "prosa"),
                                              (_MULTILINEA, "saltos de línea")])
    def test_control_la_prosa_normal_se_comporta_igual(self, qtbot, texto, nombre) -> None:  # noqa: ANN001
        """CONTROL: esto ya funcionaba y tiene que seguir funcionando."""
        ventana = _con_textos(qtbot, max_=texto, shoko=texto)
        vista = ventana.conversation
        _nada_se_sale(vista, nombre)
        _todo_se_lee(vista, nombre)

    def test_abrir_y_cerrar_el_panel_con_una_url_dentro(self, qtbot) -> None:  # noqa: ANN001
        """Sin redimensionar la ventana: el ancho cambia dos veces y el texto
        tiene que seguir cabiendo en los dos estados."""
        ventana = _con_textos(qtbot, max_="Texto breve.", shoko=_URL, abrir=False)
        vista = ventana.conversation
        for _ in range(2):
            _nada_se_sale(vista)
            _todo_se_lee(vista)
            _pulsar_sesiones(ventana)
        assert not vista._panel.isVisible()          # noqa: SLF001

    def test_el_texto_no_se_toca(self, qtbot) -> None:  # noqa: ANN001
        """Ni un carácter invisible, ni un salto artificial. Con un dato ASCII
        las tres caras dicen lo mismo: el dato, lo que se pinta y lo que se
        copia. Mirar solo `text()` comprobaría que el dato llegó al
        constructor, no que se vea."""
        ventana = _con_textos(qtbot, max_=_URL, shoko=_HEX)
        cuerpos = _cuerpos_vivos(ventana.conversation)
        assert {c.text() for c in cuerpos} == {_URL, _HEX}
        for cuerpo in cuerpos:
            assert cuerpo.toPlainText() == cuerpo.text()
            cuerpo.selectAll()
            assert cuerpo.createMimeDataFromSelection().text() == cuerpo.text()

    def test_sigue_sin_desplazamiento_horizontal(self, qtbot) -> None:  # noqa: ANN001
        """El problema no se esconde detrás de una barra."""
        ventana = _con_textos(qtbot, max_=_URL, shoko=_URL)
        vista = ventana.conversation
        assert (vista._scroll.horizontalScrollBarPolicy()      # noqa: SLF001
                == Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for cuerpo in _cuerpos(vista):
            barra = getattr(cuerpo, "horizontalScrollBar", None)
            if barra is not None:
                assert not barra().isVisible()


class TestLaProporcionEsSobreLaColumnaReal:
    """La dirección A dice 82 % DE LA COLUMNA. Se calculaba sobre el espacio
    anterior a los muelles, que es mayor: en los rangos estrechos la burbuja
    salía al 90 %."""

    @pytest.mark.parametrize("ancho,abrir", [(900, False), (900, True),
                                             (1000, False), (1366, False)])
    def test_la_burbuja_no_pasa_del_82_por_ciento(self, qtbot, ancho, abrir) -> None:  # noqa: ANN001
        ventana = _con_textos(qtbot, max_=_LARGO, shoko="Texto breve.",
                              ancho=ancho, alto=700, abrir=abrir)
        vista = ventana.conversation
        columna = vista._thread_col.width()                     # noqa: SLF001
        burbuja = _burbujas(vista)[0].width()
        assert burbuja <= int(0.82 * columna) + 1, (
            f"a {ancho}px la burbuja es {burbuja} de una columna de {columna} "
            f"({burbuja / columna:.3f})")

    def test_un_mensaje_breve_conserva_su_ancho_natural(self, qtbot) -> None:  # noqa: ANN001
        """El tope es un TOPE: una frase corta no se estira hasta el 82 %."""
        ventana = _con_textos(qtbot, max_="Vale.", shoko="Texto breve.",
                              ancho=1366, alto=700, abrir=False)
        vista = ventana.conversation
        burbuja = _burbujas(vista)[0]
        assert burbuja.width() < int(0.5 * vista._thread_col.width())  # noqa: SLF001

    def test_el_tope_absoluto_de_592_sigue_mandando(self, qtbot) -> None:  # noqa: ANN001
        ventana = _con_textos(qtbot, max_=_LARGO * 3, shoko="Texto breve.",
                              ancho=1920, alto=900, abrir=False)
        vista = ventana.conversation
        cuerpo = [c for c in _cuerpos(vista)][0]
        assert cuerpo.width() <= 592


# ---------------------------------------------------------------------------
# El cuerpo nuevo: qué se pinta, qué se retiene y qué se copia
# ---------------------------------------------------------------------------

_MARCADOR = "MARCADOR-FICTICIO-DEL-HILO"
_SOBREVIVE = "ESTE-TURNO-SE-QUEDA"
# Datos que Qt NO representa igual que como llegaron. Medido, no supuesto:
# `toPlainText()` cambia el espacio duro por uno normal, y un salto de línea
# —venga como venga— se guarda como separador de párrafo, así que `\r\n` vuelve
# como `\n`. DENTRO del bloque, en cambio, Qt conserva el carácter tal cual: el
# espacio duro sigue siendo espacio duro en el documento.
_FIDELIDAD = {
    "normal": "un texto corriente",
    "espacio_duro": "importe: 1\u00a0000",
    "crlf": "uno\r\ndos",
    "cr": "uno\rdos",
    "tabulador": "col1\tcol2",
    "mezcla": "1\u00a0000\r\nfin",
    "invisibles": "a\u00adb\u200bc",
    # Fuera del BMP: para Qt ocupan DOS posiciones y para Python UNA.
    "emoji": "Te espero en el parque \U0001F333 a las seis",
    "emoji_y_espacio_duro": "\U0001F600 importe: 1\u00a0000 euros",
    "emoji_y_salto": "A\U0001F600B\r\nfin",
}
_SIN_SALTOS = {k: v for k, v in _FIDELIDAD.items()
               if not any(c in v for c in "\r\n")}


def _es_valido(objeto) -> bool:  # noqa: ANN001
    """¿Existe todavía el objeto C++? Distinguirlo importa: comprobar la purga
    después de destruir no comprueba la purga."""
    import shiboken6

    return shiboken6.isValid(objeto)


def _cuerpos_vivos(vista: ConversationView) -> list[CuerpoDeTurno]:
    """Los cuerpos de turno REALES, con referencia fuerte para poder mirarlos
    después de que el hilo los suelte y antes de que Qt los destruya."""
    return list(vista.findChildren(CuerpoDeTurno))


def _lineas_pintadas(cuerpo: CuerpoDeTurno) -> int:
    doc = cuerpo.document()
    doc.size()          # fuerza el reparto: sin esto las líneas aún no existen
    total = 0
    bloque = doc.begin()
    while bloque.isValid():
        total += bloque.layout().lineCount()
        bloque = bloque.next()
    return total


def _copias_con(cuerpo: CuerpoDeTurno, marca: str) -> dict:
    """Dónde queda `marca` dentro del widget: el DATO, lo que se ve, y CUÁNTOS
    documentos Qt del widget la contienen. Con el turno vivo son dos —el que
    se pinta y el que mide—; el defecto era que el segundo sobrevivía."""
    return {
        "dato": marca in cuerpo.text(),
        "visible": marca in cuerpo.toPlainText(),
        "documentos_qt": sum(marca in d.toPlainText()
                             for d in cuerpo.findChildren(QTextDocument)),
    }


def _sin_copias(cuerpo: CuerpoDeTurno, marca: str) -> None:
    donde = _copias_con(cuerpo, marca)
    assert donde == {"dato": False, "visible": False, "documentos_qt": 0}, donde


def _con_marcador(cuerpo: CuerpoDeTurno, marca: str) -> None:
    donde = _copias_con(cuerpo, marca)
    assert donde == {"dato": True, "visible": True, "documentos_qt": 2}, donde


def _ventana_con_turnos(qtbot, turnos, **kw) -> MainWindow:  # noqa: ANN001
    ventana = MainWindow()
    qtbot.addWidget(ventana)
    ventana.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    ventana.resize(900, 600)
    ventana.set_provider("local", "disponible")
    ventana.show()
    ventana.show_conversation(_snap(turnos=turnos, **kw))
    _asentar()
    return ventana


def _revisar_del_arnes():  # noqa: ANN201
    """El comprobador de `qa/ui3_hilo.py`, tal cual, sin ejecutar sus escenas
    ni guardar capturas. Se extrae por AST igual que hizo la revisión, así que
    lo que aquí se prueba es el arnés de verdad y no una copia paralela."""
    import ast
    import importlib.util
    from pathlib import Path

    ruta = Path(__file__).resolve().parents[1] / "qa" / "ui3_hilo.py"
    spec = importlib.util.spec_from_file_location("qa_ui3_arnes", ruta)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    arbol = ast.parse(modulo._HIJO)                       # noqa: SLF001
    funcs = [n for n in arbol.body if isinstance(n, ast.FunctionDef)
             and n.name in ("asentar", "desborda", "revisar")]
    espacio = dict(app=QApplication.instance(), QApplication=QApplication,
                   QPoint=QPoint, QFrame=QFrame, QLabel=QLabel,
                   QPushButton=QPushButton)
    exec(compile(ast.Module(body=funcs, type_ignores=[]),   # noqa: S102
                 str(ruta), "exec"), espacio)
    return espacio["revisar"]


class TestPurgaSincronicaDelCuerpo:
    """REGRESIÓN (revisión de Pixel). El contrato de Desktop es purgar el
    contenido ANTES de destruir: retirar del layout y esperar a `DeferredDelete`
    no vale. El cuerpo nuevo lo cumplía a medias —el documento visible quedaba
    vacío, el de medición no—, y al conservar el dato original hay una copia
    más que vaciar.

    Se comprueba por las tres rutas reales y SIN procesar `DeferredDelete`.
    Cada caso lleva su control positivo: si el marcador no estaba antes, la
    prueba no distingue una purga de un montaje mal hecho."""

    def test_cambio_de_sesion(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana_con_turnos(qtbot, (
            TurnView(rol="user", texto="Texto breve."),
            TurnView(rol="assistant", texto=_MARCADOR)))
        cuerpos = _cuerpos_vivos(ventana.conversation)
        assert len(cuerpos) == 2
        _con_marcador(cuerpos[1], _MARCADOR)
        otra = SessionItemView("s2", "Otra conversación", 0, True)
        ventana.show_conversation(_snap(sesiones=(otra,), session_activa="s2",
                                        turnos=()))
        assert all(_es_valido(c) for c in cuerpos)
        for cuerpo in cuerpos:
            _sin_copias(cuerpo, _MARCADOR)

    def test_retirada_de_un_turno(self, qtbot) -> None:  # noqa: ANN001
        """Render incremental: la misma sesión con un turno menos. El que sale
        pasa por `_destruir`, que es una ruta distinta de rehacer la escena, y
        los que se quedan NO pueden purgarse."""
        turnos = (TurnView(rol="assistant", texto=_MARCADOR),
                  TurnView(rol="user", texto=_SOBREVIVE),
                  TurnView(rol="assistant", texto="Y una respuesta."))
        ventana = _ventana_con_turnos(qtbot, turnos)
        cuerpos = _cuerpos_vivos(ventana.conversation)
        assert len(cuerpos) == 3
        _con_marcador(cuerpos[0], _MARCADOR)
        ventana.show_conversation(_snap(turnos=turnos[1:]))
        assert _es_valido(cuerpos[0])
        _sin_copias(cuerpos[0], _MARCADOR)
        _con_marcador(cuerpos[1], _SOBREVIVE)      # el que se queda, intacto

    def test_cierre_de_la_conversacion(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana_con_turnos(qtbot, (
            TurnView(rol="assistant", texto=_MARCADOR),))
        cuerpos = _cuerpos_vivos(ventana.conversation)
        _con_marcador(cuerpos[0], _MARCADOR)
        ventana.show_conversation(_snap(estado=ConversationState.CLOSED,
                                        turnos=(), puede_enviar=False))
        assert all(_es_valido(c) for c in cuerpos)
        for cuerpo in cuerpos:
            _sin_copias(cuerpo, _MARCADOR)

    def test_la_purga_ocurre_antes_de_la_destruccion(self, qtbot) -> None:  # noqa: ANN001
        """Si el vaciado solo llegase al destruir, esta prueba no distinguiría
        nada: se exige que el objeto Qt EXISTA y ya esté vacío, y solo después
        se cursa la destrucción."""
        ventana = _ventana_con_turnos(qtbot, (
            TurnView(rol="assistant", texto=_MARCADOR),))
        cuerpos = _cuerpos_vivos(ventana.conversation)
        ventana.show_conversation(_snap(estado=ConversationState.CLOSED,
                                        turnos=(), puede_enviar=False))
        assert all(_es_valido(c) for c in cuerpos), (
            "Qt ya los destruyó: esto no comprueba la purga sincrónica")
        for cuerpo in cuerpos:
            _sin_copias(cuerpo, _MARCADOR)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not any(_es_valido(c) for c in cuerpos)

    def test_purgar_vacia_las_tres_copias(self, qtbot) -> None:  # noqa: ANN001
        """Unidad, sin hilo: el contrato del widget por sí mismo."""
        cuerpo = CuerpoDeTurno(_MARCADOR)
        qtbot.addWidget(cuerpo)
        _con_marcador(cuerpo, _MARCADOR)
        cuerpo.purgar()
        _sin_copias(cuerpo, _MARCADOR)

    def test_el_mecanismo_existente_lo_arrastra(self, qtbot) -> None:  # noqa: ANN001
        """`_scrub_widget` es el único punto de purga de la vista: el cuerpo
        tiene que quedar limpio POR ÉL, como hijo y como raíz, sin que cada
        sitio lo llame aparte."""
        from asuna.interfaces.desktop.views.conversation import _scrub_widget

        contenedor = QWidget()
        qtbot.addWidget(contenedor)
        caja = QVBoxLayout(contenedor)
        cuerpo = CuerpoDeTurno(_MARCADOR)
        caja.addWidget(cuerpo)
        _scrub_widget(contenedor)
        _sin_copias(cuerpo, _MARCADOR)

        suelto = CuerpoDeTurno(_MARCADOR)
        qtbot.addWidget(suelto)
        _scrub_widget(suelto)
        _sin_copias(suelto, _MARCADOR)


class TestElTextoQueSePinta:
    """REGRESIÓN (revisión de Pixel). Las comprobaciones de «se lee entero»
    miraban el marco y un `minimumSizeHint` que este mismo widget devuelve
    siempre a 1. Desactivar la partición dejaba las diez pruebas en verde con
    la URL pidiendo 1186 px dentro de 440. Aquí se mira la distribución
    efectiva del documento que se pinta, y dos contrapruebas exigen que se
    note."""

    def test_la_url_se_reparte_en_lineas_de_verdad(self, qtbot) -> None:  # noqa: ANN001
        ventana = _con_textos(qtbot, max_=_URL, shoko="Texto breve.")
        cuerpo = _cuerpos_vivos(ventana.conversation)[0]
        assert _recorte(cuerpo) is None, f"{_recorte(cuerpo)}"
        assert _lineas_pintadas(cuerpo) > 1, (
            "si cabe en una línea, esta prueba no comprueba la partición")

    def test_el_final_del_texto_es_alcanzable(self, qtbot) -> None:  # noqa: ANN001
        ventana = _con_textos(qtbot, max_=_URL, shoko=_HEX)
        for cuerpo in _cuerpos_vivos(ventana.conversation):
            assert _recorte(cuerpo) is None, f"{_recorte(cuerpo)}"
            assert cuerpo.toPlainText() == cuerpo.text()

    def test_contraprueba_sin_particion(self, qtbot) -> None:  # noqa: ANN001
        """CONTRAPRUEBA. Con la partición desactivada la comprobación TIENE que
        fallar, y por el recorte real: el mensaje nombra el ancho que falta."""
        ventana = _con_textos(qtbot, max_=_URL, shoko="Texto breve.")
        cuerpo = _cuerpos_vivos(ventana.conversation)[0]
        assert _recorte(cuerpo) is None
        cuerpo.setWordWrapMode(QTextOption.WrapMode.NoWrap)
        _asentar()
        fallo = _recorte(cuerpo)
        assert fallo is not None, "la comprobación no detecta el recorte"
        assert "línea" in fallo and "px" in fallo, fallo
        assert _lineas_pintadas(cuerpo) == 1

    def test_contraprueba_altura_insuficiente(self, qtbot) -> None:  # noqa: ANN001
        """CONTRAPRUEBA. Si el marco no le da alto al documento, el final del
        texto queda fuera aunque cada línea quepa de ancho."""
        ventana = _con_textos(qtbot, max_=_LARGO, shoko="Texto breve.")
        cuerpo = _cuerpos_vivos(ventana.conversation)[0]
        assert _recorte(cuerpo) is None
        assert _lineas_pintadas(cuerpo) > 1
        cuerpo.setFixedHeight(max(1, cuerpo.height() // 2))
        _asentar()
        fallo = _recorte(cuerpo)
        assert fallo is not None, "la comprobación no detecta el corte de abajo"
        assert "alto" in fallo or "final" in fallo, fallo

    def test_contraprueba_el_reparto_fuera_de_lo_visible(self, qtbot) -> None:  # noqa: ANN001
        """CONTRAPRUEBA (revisión adversarial). Si el viewport se sale del
        widget, Qt reparte el documento a un ancho que nadie llega a ver y
        todas las líneas «caben». Medir contra el viewport a secas daba por
        bueno un recorte de más de la mitad del texto."""
        ventana = _con_textos(qtbot, max_=_URL, shoko="Texto breve.")
        cuerpo = _cuerpos(ventana.conversation)[0]
        assert _recorte(cuerpo) is None
        cuerpo.setViewportMargins(0, 0, -400, 0)
        _asentar()
        fallo = _recorte(cuerpo)
        assert fallo is not None, "no ve el reparto fuera de lo visible"
        assert "px" in fallo, fallo

    def test_contraprueba_una_pieza_mas_ancha_que_su_columna(self, qtbot) -> None:  # noqa: ANN001
        """CONTRAPRUEBA (revisión adversarial). Una pieza más ancha que la
        columna se recorta CONTRA ELLA y nunca llega al borde de la vista: el
        desborde medido contra el viewport decía 0 y no se enteraba nadie."""
        ventana = _con_textos(qtbot, max_=_LARGO, shoko="Texto breve.")
        vista = ventana.conversation
        _nada_se_sale(vista)
        burbuja = _burbujas(vista)[0]
        burbuja.setFixedWidth(vista._thread_col.width() + 60)   # noqa: SLF001
        _asentar()
        assert _desborda(vista, burbuja) == 0, (
            "para que esta contraprueba valga, el viewport NO debe verlo")
        assert _fuera_de_la_columna(vista, burbuja) > 0, (
            "la comprobación de la columna tampoco lo ve")

    def test_el_arnes_nativo_ve_el_recorte_del_cuerpo(self, qtbot) -> None:  # noqa: ANN001
        """El `revisar` de `qa/ui3_hilo.py` recorría `QLabel`; el cuerpo es un
        `QTextEdit` y se lo saltaba entero. Se ejecuta el arnés REAL contra la
        misma mutación de la revisión."""
        revisar = _revisar_del_arnes()
        ventana = _con_textos(qtbot, max_="Texto breve.", shoko=_URL,
                              abrir=False)
        vista = ventana.conversation
        antes = [f for f in revisar(vista) if "threadBody" in f]
        assert antes == [], f"control sucio: {antes}"
        for cuerpo in _cuerpos_vivos(vista):
            cuerpo.setWordWrapMode(QTextOption.WrapMode.NoWrap)
        _asentar()
        despues = [f for f in revisar(vista) if "threadBody" in f]
        assert despues, "el arnés nativo no ve el recorte del cuerpo nuevo"


class TestDatoRepresentacionYCopia:
    """REGRESIÓN (revisión de Pixel). `text()` devolvía `toPlainText()`, que
    normaliza: el espacio duro salía como espacio normal y el `\\r\\n` como
    `\\n`. El contrato pide dato original y copia exacta, así que son tres
    cosas distintas: el DATO que llegó, la REPRESENTACIÓN que Qt pinta y la
    COPIA que se lleval usuario. Ninguna se arregla tocando el dato."""

    @pytest.mark.parametrize("dato", list(_FIDELIDAD.values()),
                             ids=list(_FIDELIDAD))
    def test_el_dato_vuelve_intacto(self, qtbot, dato: str) -> None:  # noqa: ANN001
        cuerpo = CuerpoDeTurno(dato)
        qtbot.addWidget(cuerpo)
        assert cuerpo.text() == dato

    @pytest.mark.parametrize("dato", list(_FIDELIDAD.values()),
                             ids=list(_FIDELIDAD))
    def test_la_copia_completa_es_el_dato(self, qtbot, dato: str) -> None:  # noqa: ANN001
        """Sin tocar el portapapeles: se pide el MIME de la selección, que es
        exactamente lo que Qt pondría en él."""
        cuerpo = CuerpoDeTurno(dato)
        qtbot.addWidget(cuerpo)
        cuerpo.selectAll()
        assert cuerpo.createMimeDataFromSelection().text() == dato

    @pytest.mark.parametrize("dato", list(_SIN_SALTOS.values()),
                             ids=list(_SIN_SALTOS))
    def test_seleccion_parcial_sin_saltos(self, qtbot, dato: str) -> None:  # noqa: ANN001
        """Sin saltos, cada posición del documento se corresponde con un punto
        exacto del dato: se exige el trozo EXACTO, no «algo parecido».

        Las posiciones son de Qt, o sea UNIDADES UTF-16, y no caracteres de
        Python: un emoji ocupa dos. El trozo esperado se calcula aquí
        codificando a UTF-16 —una implementación distinta de la del producto, a
        propósito— para que la prueba no repita el mismo error. Se recorren
        solo las posiciones entre caracteres: Qt no deja el cursor en mitad de
        un par subrogado."""
        cuerpo = CuerpoDeTurno(dato)
        qtbot.addWidget(cuerpo)
        crudo = dato.encode("utf-16-le")
        total = cuerpo.document().characterCount() - 1
        assert total == len(crudo) // 2, (
            f"el documento mide {total} y el dato {len(crudo) // 2} unidades")
        validas, unidad = [], 0
        for caracter in dato:
            validas.append(unidad)
            unidad += 2 if ord(caracter) > 0xFFFF else 1
        validas.append(unidad)
        for desde in validas:
            for hasta in [p for p in validas if p >= desde]:
                cursor = cuerpo.textCursor()
                cursor.setPosition(desde)
                cursor.setPosition(hasta, QTextCursor.MoveMode.KeepAnchor)
                cuerpo.setTextCursor(cursor)
                copiado = cuerpo.createMimeDataFromSelection().text()
                esperado = crudo[2 * desde:2 * hasta].decode("utf-16-le")
                assert copiado == esperado, (
                    f"[{desde},{hasta}] copió {copiado!r}, esperaba {esperado!r}")

    def test_una_posicion_de_qt_no_es_un_caracter_de_python(self, qtbot) -> None:  # noqa: ANN001
        """REGRESIÓN. Qt cuenta el documento en unidades UTF-16 y Python en
        puntos de código. Sumar una escala a la otra desplazaba la copia un
        carácter por cada emoji, y el último trozo salía VACÍO."""
        cuerpo = CuerpoDeTurno("A\U0001F600B")
        qtbot.addWidget(cuerpo)
        assert len(cuerpo.text()) == 3
        assert cuerpo.document().characterCount() - 1 == 4
        cursor = cuerpo.textCursor()
        cursor.setPosition(3)
        cursor.setPosition(4, QTextCursor.MoveMode.KeepAnchor)
        cuerpo.setTextCursor(cursor)
        assert cuerpo.createMimeDataFromSelection().text() == "B"

    def test_la_ultima_palabra_despues_de_un_emoji(self, qtbot) -> None:  # noqa: ANN001
        """REGRESIÓN, tal y como se reprodujo: marcar la última palabra con
        Ctrl+Mayús+Izquierda copiaba «eis» en vez de «seis»."""
        cuerpo = CuerpoDeTurno("Te espero en el parque \U0001F333 a las seis")
        qtbot.addWidget(cuerpo)
        cursor = cuerpo.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.movePosition(QTextCursor.MoveOperation.PreviousWord,
                            QTextCursor.MoveMode.KeepAnchor)
        cuerpo.setTextCursor(cursor)
        assert cursor.selection().toPlainText() == "seis"          # lo marcado
        assert cuerpo.createMimeDataFromSelection().text() == "seis"   # lo copiado

    def test_un_importe_marcado_despues_de_un_emoji(self, qtbot) -> None:  # noqa: ANN001
        """Los dos defectos a la vez: el espacio duro y el desfase del emoji."""
        dato = "\U0001F600 importe: 1\u00a0000 euros"
        cuerpo = CuerpoDeTurno(dato)
        qtbot.addWidget(cuerpo)
        crudo = dato.encode("utf-16-le")
        importe = "1\u00a0000"
        desde = crudo.index(importe.encode("utf-16-le")) // 2
        cursor = cuerpo.textCursor()
        cursor.setPosition(desde)
        cursor.setPosition(desde + len(importe), QTextCursor.MoveMode.KeepAnchor)
        cuerpo.setTextCursor(cursor)
        assert cuerpo.createMimeDataFromSelection().text() == importe
        assert cursor.selection().toPlainText() != importe   # Qt lo normaliza

    def test_si_qt_parte_por_donde_no_sabemos_el_guarda_salta(self, qtbot) -> None:  # noqa: ANN001
        """El límite declarado, ejercitado. `U+FDD0` parte bloque en Qt y la
        expresión de saltos no lo conoce: el guarda tiene que verlo y degradar
        a la copia normalizada de Qt, que es preferible a una desplazada."""
        cuerpo = CuerpoDeTurno("a\ufdd0b")
        qtbot.addWidget(cuerpo)
        assert cuerpo._fiel is False                        # noqa: SLF001
        cuerpo.selectAll()
        assert cuerpo.createMimeDataFromSelection().text() == "a\nb"

    def test_el_guarda_mira_posiciones_y_no_solo_texto(self, qtbot, monkeypatch) -> None:  # noqa: ANN001
        """Con un emoji, el texto de los bloques cuadra y el recuento también:
        lo que fallaba era la aritmética, y el guarda anterior no la miraba.
        Aquí se le desalinea a propósito y se exige que lo vea, porque de eso
        depende que la copia degrade a la de Qt en vez de salir desplazada."""
        cuerpo = CuerpoDeTurno("A\U0001F600B\r\nfin")
        qtbot.addWidget(cuerpo)
        assert cuerpo._fiel is True                         # noqa: SLF001
        cuerpo.selectAll()
        assert cuerpo.createMimeDataFromSelection().text() == "A\U0001F600B\r\nfin"
        monkeypatch.setattr(CuerpoDeTurno, "_indice", lambda self, p: p)
        assert cuerpo._comprobar_correspondencia() is False  # noqa: SLF001
        monkeypatch.undo()
        assert cuerpo._comprobar_correspondencia() is True   # noqa: SLF001

    @pytest.mark.parametrize("dato,desde,hasta,esperado", [
        ("uno\r\ndos", 2, 5, "o\r\nd"),        # cruza el salto entero
        ("uno\r\ndos", 3, 4, "\r\n"),          # solo el salto
        ("uno\r\ndos", 0, 7, "uno\r\ndos"),    # todo
        ("uno\rdos", 3, 4, "\r"),              # retorno suelto
        ("1\u00a0000\r\nfin", 0, 7, "1\u00a0000\r\nf"),
    ], ids=["cruza", "solo_el_salto", "todo", "cr_suelto", "mezcla"])
    def test_seleccion_parcial_cruzando_un_salto(self, qtbot, dato,  # noqa: ANN001
                                                 desde, hasta, esperado) -> None:
        """Un salto ocupa UN carácter en el documento y dos en el dato cuando
        vino como `\\r\\n`: la copia devuelve el del dato, no el de Qt.

        Ojo con las posiciones: son del DOCUMENTO, que es más corto. En
        «uno\\r\\ndos» —ocho caracteres de dato— la última posición
        válida es la 7, y la 3 es justo el separador de párrafo."""
        cuerpo = CuerpoDeTurno(dato)
        qtbot.addWidget(cuerpo)
        cursor = cuerpo.textCursor()
        cursor.setPosition(desde)
        cursor.setPosition(hasta, QTextCursor.MoveMode.KeepAnchor)
        cuerpo.setTextCursor(cursor)
        assert cuerpo.createMimeDataFromSelection().text() == esperado

    def test_la_copia_no_lleva_html(self, qtbot) -> None:  # noqa: ANN001
        """El contrato de la vista es PlainText de punta a punta; la copia por
        defecto de un QTextEdit lleva también `text/html`."""
        cuerpo = CuerpoDeTurno("un texto <b>corriente</b>")
        qtbot.addWidget(cuerpo)
        cuerpo.selectAll()
        mime = cuerpo.createMimeDataFromSelection()
        assert not mime.hasHtml()
        assert mime.text() == "un texto <b>corriente</b>"

    def test_al_documento_no_se_le_añade_nada(self, qtbot) -> None:  # noqa: ANN001
        """Ni guiones blandos, ni espacios de ancho cero, ni saltos de más: el
        documento tiene los mismos caracteres que el dato, con la única
        diferencia de que un salto real se guarda como separador de párrafo."""
        for nombre, dato in _FIDELIDAD.items():
            cuerpo = CuerpoDeTurno(dato)
            qtbot.addWidget(cuerpo)
            crudo = cuerpo.document().toRawText()
            esperado = dato.replace("\r\n", "\u2029").replace("\r", "\u2029")
            esperado = esperado.replace("\n", "\u2029")
            assert crudo == esperado, f"{nombre}: el documento dice {crudo!r}"

    @pytest.mark.parametrize("dato", ["importe: 1\u00a0000", "uno\r\ndos"],
                             ids=["espacio_duro", "crlf"])
    def test_la_representacion_no_es_el_dato_y_se_declara(self, qtbot, dato) -> None:  # noqa: ANN001
        """Lo que Qt pinta SÍ difiere del dato en estos dos casos. No se
        esconde: se declara aparte, y es la representación —no el dato— la que
        mide el ancho natural de la burbuja."""
        cuerpo = CuerpoDeTurno(dato)
        qtbot.addWidget(cuerpo)
        assert cuerpo.representacion_pintada() == cuerpo.toPlainText()
        assert cuerpo.representacion_pintada() != dato
        assert cuerpo.text() == dato

    def test_purgar_borra_tambien_el_dato(self, qtbot) -> None:  # noqa: ANN001
        """La copia nueva del original entra en la purga sincrónica."""
        cuerpo = CuerpoDeTurno(_MARCADOR + " y algo más")
        qtbot.addWidget(cuerpo)
        cuerpo.selectAll()
        cuerpo.purgar()
        assert cuerpo.text() == ""
        assert cuerpo.createMimeDataFromSelection().text() == ""
        _sin_copias(cuerpo, _MARCADOR)

    def test_un_dato_con_salto_se_pinta_en_dos_parrafos(self, qtbot) -> None:  # noqa: ANN001
        """Control de que la fidelidad no rompe lo visible."""
        ventana = _con_textos(qtbot, max_="uno\r\ndos", shoko="Texto breve.")
        cuerpo = _cuerpos_vivos(ventana.conversation)[0]
        assert cuerpo.document().blockCount() == 2
        assert _recorte(cuerpo) is None
