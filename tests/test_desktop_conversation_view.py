"""C6.3 (commit 1) — Vista Qt de conversación DIRIGIDA por snapshot (offscreen).

Verifican que la vista muestra `ConversationSnapshot`, emite intenciones, usa
PlainText, conserva el borrador ante renders por evento, no duplica señales y
respeta los flags. Sin dominio, sin red.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtGui import QTextCursor  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QWidget,
    QApplication,
    QLabel,
    QPushButton,
    QTextEdit,
)

from asuna.interfaces.desktop.controllers.conversation import (  # noqa: E402
    ConfirmationView,
    ConversationSnapshot,
    ConversationState,
    SessionItemView,
    TurnView,
)
from asuna.interfaces.desktop import fake_facade, screenshots  # noqa: E402
from asuna.interfaces.desktop.widgets import metricas  # noqa: E402
from asuna.interfaces.desktop.views.conversation import (  # noqa: E402
    ConversationView,
    should_autoscroll,
)


def _snap(
    *,
    estado=ConversationState.READY,
    sesiones=None,
    session_activa="A",
    turnos=(),
    confirmacion=None,
    disponibilidad="disponible",
    puede_enviar=True,
    pensando=False,
    aviso=None,
    confirmando=False,
    creando=False,
) -> ConversationSnapshot:
    if sesiones is None:
        sesiones = (
            SessionItemView(session_id="A", titulo="Conv A", turnos=0, activa=True),
        )
    return ConversationSnapshot(
        estado=estado, sesiones=sesiones, session_activa=session_activa,
        turnos=turnos, confirmacion=confirmacion, disponibilidad=disponibilidad,
        puede_enviar=puede_enviar, pensando=pensando, aviso=aviso,
        confirmando=confirmando, creando=creando,
    )


def _labels(widget) -> list[str]:
    # UI-3: el cuerpo de un turno ya no es un QLabel —un QLabel no parte
    # cadenas sin espacios y las recorta—, así que el texto visible del hilo
    # se recoge también de los cuerpos. Del cuerpo se lee lo que PINTA, no su
    # `text()`: ese devuelve el dato que se le entregó, y comprobar con él que
    # «el turno aparece en el hilo» dejaría la prueba verde con el hilo vacío.
    textos = [lbl.text() for lbl in widget.findChildren(QLabel)]
    textos += [c.toPlainText() for c in widget.findChildren(QWidget)
               if c.objectName() == "threadBody"]
    return textos


def _rows(view) -> list[QPushButton]:
    return [
        b for b in view.findChildren(QPushButton)
        if b.objectName() == "sessionRow"
    ]


class TestRender:
    def test_empty_shows_presence(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap())
        assert "Cuéntame." in _labels(view)
        assert view._input.isEnabled() is True

    def test_history_shows_turns(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(turnos=(
            TurnView(rol="user", texto="hola ASUNA"),
            TurnView(rol="assistant", texto="Aquí estoy, el usuario."),
        )))
        blob = " ".join(_labels(view))
        assert "hola ASUNA" in blob and "Aquí estoy, el usuario." in blob

    def test_plaintext_not_interpreted(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        raw = "<b>negrita</b> http://x.test **markdown**"
        view.render(_snap(turnos=(TurnView(rol="assistant", texto=raw),)))
        # UI-3: el cuerpo de un turno es un QTextEdit de solo lectura, no un
        # QLabel. La garantía es la misma y se comprueba mejor: el texto se
        # conserva literal y el HTML aparece ESCAPADO en el documento, o sea
        # que no se interpretó; y los enlaces no son activables.
        cuerpos = [c for c in view.findChildren(QWidget)
                   if c.objectName() == "threadBody" and c.text() == raw]
        assert cuerpos, "el texto crudo debe mostrarse tal cual"
        cuerpo = cuerpos[0]
        assert "&lt;b&gt;" in cuerpo.toHtml()
        assert "<b>negrita</b>" not in cuerpo.toHtml()
        flags = cuerpo.textInteractionFlags()
        assert not (flags & Qt.TextInteractionFlag.LinksAccessibleByMouse)

    def test_not_saved_note(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(turnos=(
            TurnView(rol="assistant", texto="sin internet", guardado=False),
        )))
        assert "No guardado" in _labels(view)

    def test_offline_banner(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(disponibilidad="sin_conexion", turnos=()))
        blob = " ".join(_labels(view))
        assert "no puedo conectar con el proveedor" in blob.lower()
        assert "Cuéntame." not in blob  # no invita a hablar offline

    def test_thinking(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(pensando=True, puede_enviar=False))
        assert "Pensando…" in _labels(view)          # indicador en el hilo
        assert view._input.placeholderText() == ""    # placeholder mudo


class TestActiveRow:
    def test_single_active_visual_row(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(sesiones=(
            SessionItemView(session_id="A", titulo="A", turnos=1, activa=False),
            SessionItemView(session_id="B", titulo="B", turnos=2, activa=True),
        ), session_activa="B"))
        actives = [r for r in _rows(view) if r.property("active") == "true"]
        assert len(actives) == 1

    def test_click_emits_session_id(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(sesiones=(
            SessionItemView(session_id="A", titulo="A", turnos=1, activa=True),
            SessionItemView(session_id="B", titulo="B", turnos=2, activa=False),
        )))
        got: list[str] = []
        view.session_selected.connect(got.append)
        rows = _rows(view)
        qtbot.mouseClick(rows[1], Qt.MouseButton.LeftButton)
        assert got == ["B"]

    def test_new_button_respects_creando(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(creando=True))
        assert view._new_button.isEnabled() is False
        view.render(_snap(creando=False))
        assert view._new_button.isEnabled() is True


class TestInput:
    def test_enter_sends(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap())
        sent: list[str] = []
        view.send_requested.connect(sent.append)
        view._input.setPlainText("hola")
        qtbot.keyClick(view._input, Qt.Key.Key_Return)
        assert sent == ["hola"]

    def test_shift_enter_adds_line(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap())
        sent: list[str] = []
        view.send_requested.connect(sent.append)
        view._input.setPlainText("linea1")
        view._input.moveCursor(QTextCursor.MoveOperation.End)
        qtbot.keyClick(
            view._input, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier
        )
        assert sent == []  # no envía
        assert "\n" in view._input.toPlainText()  # inserta salto

    def test_empty_does_not_send(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap())
        sent: list[str] = []
        view.send_requested.connect(sent.append)
        view._input.setPlainText("   ")
        qtbot.keyClick(view._input, Qt.Key.Key_Return)
        assert sent == []

    def test_render_by_event_preserves_draft(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(session_activa="A"))
        view._input.setPlainText("borrador en curso")
        # Render por evento (misma sesión): el borrador se conserva.
        view.render(_snap(session_activa="A", disponibilidad="sin_conexion"))
        assert view._input.toPlainText() == "borrador en curso"

    def test_session_change_clears_draft(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(session_activa="A"))
        view._input.setPlainText("borrador de A")
        view.render(_snap(
            session_activa="B",
            sesiones=(SessionItemView(session_id="B", titulo="B", turnos=0, activa=True),),
        ))
        assert view._input.toPlainText() == ""

    def test_no_duplicate_send_after_multiple_renders(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap())
        view.render(_snap())
        view.render(_snap())  # varios renders no duplican conexiones
        sent: list[str] = []
        view.send_requested.connect(sent.append)
        view._input.setPlainText("x")
        qtbot.keyClick(view._input, Qt.Key.Key_Return)
        assert sent == ["x"]  # exactamente una vez


class TestConfirmation:
    def _card_snap(self, **kw):
        return _snap(
            estado=ConversationState.PENDING_CONFIRMATION,
            turnos=(TurnView(rol="user", texto="recuerda algo"),),
            confirmacion=ConfirmationView(
                lineas=("Voy a guardar:", "«algo»"), **kw
            ),
        )

    def test_confirm_and_reject_signals(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(self._card_snap(puede_confirmar=True))
        confirmed: list[int] = []
        rejected: list[int] = []
        view.confirm_requested.connect(lambda: confirmed.append(1))
        view.reject_requested.connect(lambda: rejected.append(1))
        cards = [
            b for b in view.findChildren(QPushButton) if b.text() in ("Sí", "No", "Cancela")
        ]
        by_text = {b.text(): b for b in cards}
        qtbot.mouseClick(by_text["Sí"], Qt.MouseButton.LeftButton)
        qtbot.mouseClick(by_text["No"], Qt.MouseButton.LeftButton)
        assert confirmed == [1]         # Sí -> confirmar
        assert rejected == [1]          # UI-5: No es la única acción de rechazo

    def test_buttons_disabled_when_cannot_confirm(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(self._card_snap(puede_confirmar=False, procesando=True))
        buttons = [
            b for b in view.findChildren(QPushButton)
            if b.text() in ("Sí", "No", "Cancela")
        ]
        assert buttons and all(not b.isEnabled() for b in buttons)

    def test_placeholder_never_suggests_yes_no_to_model(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(self._card_snap(puede_confirmar=True))
        ph = view._input.placeholderText()
        assert "botones" in ph or "ajuste" in ph
        assert "sí" not in ph.lower() or "escribe" in ph.lower()


class TestClose:
    def test_closed_purges_draft_same_session(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(session_activa="A"))
        view._input.setPlainText("BORRADOR PRIVADO")
        # CLOSED con la MISMA sesión activa: el borrador se purga igual.
        view.render(_snap(
            estado=ConversationState.CLOSED, session_activa="A",
            puede_enviar=False,
        ))
        assert view._input.toPlainText() == ""
        assert view._input.isEnabled() is False

    def test_closed_purges_thread_and_confirmation(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(
            estado=ConversationState.PENDING_CONFIRMATION, session_activa="A",
            turnos=(TurnView(rol="assistant", texto="SECRETO-EN-HILO"),),
            confirmacion=ConfirmationView(lineas=("«SECRETO-CARD»",)),
        ))
        view._input.setPlainText("BORRADOR PRIVADO")
        # El controlador CLOSED entrega hilo/confirmación ya purgados.
        view.render(_snap(
            estado=ConversationState.CLOSED, session_activa="A",
            turnos=(), confirmacion=None, puede_enviar=False,
        ))
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        for lbl in view.findChildren(QLabel):
            assert "SECRETO-EN-HILO" not in lbl.text()
            assert "SECRETO-CARD" not in lbl.text()
        for te in view.findChildren(QTextEdit):
            assert "SECRETO" not in te.toPlainText()
            assert "BORRADOR" not in te.toPlainText()


class TestFakeScenes:
    """Cobertura visual C6.4: escenas ficticias `conversacion_historial` y
    `conversacion_pensando`."""

    def test_scene_names_and_count(self) -> None:
        assert "conversacion_historial" in screenshots.SCENES
        assert "conversacion_pensando" in screenshots.SCENES
        # 10 Hoy/Conversación + 10 Recordatorios + 12 Memoria + 11 Estado.
        assert len(screenshots.SCENES) == 52

    def test_history_snapshot(self) -> None:
        snap = fake_facade.conversation_history()
        assert snap.estado is ConversationState.READY
        assert 8 <= len(snap.turnos) <= 12
        roles = {t.rol for t in snap.turnos}
        assert roles == {"user", "assistant"}
        assert all(t.guardado for t in snap.turnos)  # todo persistido
        assert snap.confirmacion is None
        assert snap.disponibilidad == "disponible"
        assert snap.puede_enviar is True
        assert snap.pensando is False
        # Un turno suficientemente largo para probar wrapping.
        assert max(len(t.texto) for t in snap.turnos) > 200

    def test_thinking_snapshot(self) -> None:
        snap = fake_facade.conversation_thinking()
        assert snap.estado is ConversationState.SENDING
        assert snap.pensando is True
        assert snap.puede_enviar is False
        assert snap.confirmacion is None
        assert snap.disponibilidad == "disponible"
        # `guardado=False` ÚNICAMENTE en el último turno optimista (del usuario).
        no_guardados = [t for t in snap.turnos if not t.guardado]
        assert len(no_guardados) == 1
        assert snap.turnos[-1].guardado is False
        assert snap.turnos[-1].rol == "user"
        assert all(t.guardado for t in snap.turnos[:-1])  # historial persistido

    def test_scenes_carry_no_refs(self) -> None:
        # Los snapshots no llevan confirmación ⇒ ninguna PendingActionRef; los
        # tipos (ConversationSnapshot/TurnView/SessionItemView) no cargan refs.
        for snap in (
            fake_facade.conversation_history(),
            fake_facade.conversation_thinking(),
        ):
            assert snap.confirmacion is None
            assert not hasattr(snap, "ref")

    def test_history_renders_long_turn(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(fake_facade.conversation_history())
        blob = " ".join(_labels(view))
        assert "no que te persiga" in blob   # el turno largo se muestra
        assert "Pensando…" not in blob

    def test_thinking_renders_indicator_and_disables_input(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(fake_facade.conversation_thinking())
        assert "Pensando…" in _labels(view)
        assert view._input.isEnabled() is False  # compositor deshabilitado
        assert "picnic el domingo" in " ".join(_labels(view))  # turno optimista


class TestBrasa21P0:
    """C6.4 V-1 (Brasa 2.1): anchos naturales, presencia 360, confirmación
    responsive y scrollbar Brasa."""

    def test_short_bubble_fits_one_line(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.resize(1400, 800)
        texto = "Hola, ¿cómo amaneciste?"
        # Cabe sin llegar al tope → una sola línea (no se recorta ni colapsa).
        assert view._natural_text_width(texto) < view._bubble_text_cap()
        assert view._natural_text_width(texto) > 20

    def test_long_bubble_capped(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.resize(1400, 800)
        largo = "palabra " * 60
        assert view._natural_text_width(largo) == view._bubble_text_cap()

    def test_explicit_newlines_use_longest_line(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.resize(1400, 800)
        # El ancho es el de la línea MÁS ancha (no la suma): respeta los saltos.
        assert (
            view._natural_text_width("z\nzzzzzzzz")
            == view._natural_text_width("zzzzzzzz")
        )

    def test_presence_block_is_360(self, qtbot) -> None:
        from asuna.interfaces.desktop.views.conversation import _presence

        block = _presence()
        qtbot.addWidget(block)
        assert block.maximumWidth() == 360 and block.minimumWidth() == 360

    def test_confirmation_fixed_and_bounded(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.resize(1400, 800)
        view.render(_snap(
            estado=ConversationState.PENDING_CONFIRMATION,
            turnos=(TurnView(rol="user", texto="recuerda algo"),),
            confirmacion=ConfirmationView(lineas=(
                "Voy a guardar:",
                "«Tu dentista es la Dra. Ríos, consultorio en Roma Norte.»",
                "Se guardará cifrado; solo tú podrás consultarlo.",
            )),
        ))
        card = view._confirm_card
        assert card is not None
        # Ancho FIJO (definido), ≤640 y ≤ ancho del hilo − 32.
        assert card.minimumWidth() == card.maximumWidth()
        assert card.maximumWidth() <= 640
        assert card.maximumWidth() <= view._thread_column_width() - 32
        # La cita COMPLETA está presente (etiqueta con el `»` de cierre).
        quotes = [
            lbl.text() for lbl in view.findChildren(QLabel)
            if "Roma Norte" in lbl.text()
        ]
        assert quotes and quotes[0].rstrip().endswith("»")

    def test_confirmation_clamps_on_narrow(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.resize(600, 500)  # hilo estrecho: la tarjeta se acota al viewport
        view.render(_snap(
            estado=ConversationState.PENDING_CONFIRMATION,
            confirmacion=ConfirmationView(lineas=("Voy a guardar:", "«algo»")),
        ))
        card = view._confirm_card
        assert card.maximumWidth() <= view._thread_column_width() - 32
        assert card.maximumWidth() < 640  # se recortó al ancho útil

    def test_today_confirmation_responsive(self, qtbot) -> None:
        from asuna.interfaces.desktop.views.today import TodayView
        from PySide6.QtWidgets import QFrame

        view = TodayView()
        qtbot.addWidget(view)
        view.resize(1400, 800)
        view.render(fake_facade.today_with_confirmation())
        cards = [
            f for f in view.findChildren(QFrame)
            if f.objectName() == "confirmCard"
        ]
        assert cards and cards[0].maximumWidth() <= 640
        assert cards[0].minimumWidth() == cards[0].maximumWidth()

    def test_scrollbar_brasa_and_gate_untouched(self) -> None:
        from asuna.interfaces.desktop.theme import build_qss

        qss = build_qss()
        assert "QScrollBar:vertical" in qss and "width: 8px" in qss
        assert "border-radius: 4px" in qss  # manija
        # Sin flechas/botones.
        assert "QScrollBar::add-line:vertical" in qss and "height: 0px" in qss
        # Gate intacto (las reglas del Gate siguen presentes).
        assert "QLabel#gateTitle" in qss and "QLabel#gateTech" in qss


class TestBrasa21P1:
    """C6.4 V-2: anclaje inferior, pensando en formación y offline con presencia."""

    def test_content_anchored_from_bottom(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(turnos=(TurnView(rol="user", texto="hola"),)))
        # Sin banner: el primer ítem es un stretch (ancla el contenido al fondo).
        first = view._thread_layout.itemAt(0)
        assert first.spacerItem() is not None
        # y el turno viene después del stretch.
        assert view._thread_layout.itemAt(1).widget() is not None

    def test_empty_keeps_optical_center(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap())  # vacío
        lay = view._thread_layout
        assert lay.itemAt(0).spacerItem() is not None    # stretch(2)
        assert lay.itemAt(1).widget() is not None         # presencia
        assert lay.itemAt(2).spacerItem() is not None     # stretch(3)
        assert "Cuéntame." in _labels(view)

    def test_thinking_is_turn_in_formation(self, qtbot) -> None:
        from PySide6.QtWidgets import QFrame

        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(pensando=True, puede_enviar=False))
        assert "Pensando…" in _labels(view)
        # va en una hebra de ASUNA (filete ember), no como texto suelto.
        frames = [
            f for f in view.findChildren(QFrame)
            if f.objectName() == "asunaThread"
        ]
        assert frames
        # placeholder mudo mientras piensa (una sola señal en el hilo).
        assert view._input.placeholderText() == ""

    def test_presence_copy_single_line(self, qtbot) -> None:
        from asuna.interfaces.desktop.views.conversation import _presence

        block = _presence()
        qtbot.addWidget(block)
        priv = [
            lbl for lbl in block.findChildren(QLabel)
            # Cloud voice makes the former blanket privacy claim untrue.
            if lbl.text() == "Escribe cuando quieras."
        ]
        assert priv and priv[0].wordWrap() is False  # una sola línea (K3)

    def test_offline_empty_shows_hollow_presence(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(disponibilidad="sin_conexion", turnos=()))
        blob = " ".join(_labels(view))
        assert "no puedo conectar con el proveedor" in blob.lower()  # banner arriba
        assert "Sigo aquí." in blob            # presencia hueca centrada
        assert "Cuéntame." not in blob         # no invita a hablar offline


class TestBrasa21P2:
    """C6.4 V-3: sesiones, compositor y P2 aprobado."""

    def test_new_button_and_composer_sizing(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        assert view._new_button.objectName() == "sessionsNew"
        assert view._new_button.minimumHeight() == 36
        assert not view._new_button.icon().isNull()  # icono propio
        assert view._input.minimumHeight() == 56       # input 56
        assert view._send_button.minimumHeight() == 36  # Enviar 36
        assert view._send_button.minimumWidth() == 76
        # UI-3: el ritmo del hilo dejó de ser un 14 fijo y pasó a ser el
        # de `metricas.ritmo_hilo` por rango. Una vista recién creada aún
        # no tiene ancho, así que le toca el compacto.
        assert view._thread_layout.spacing() == metricas.ritmo_hilo(view.width())
        assert view._thread_layout.spacing() == 18

    def test_unsaved_note_has_dot(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(turnos=(
            TurnView(rol="assistant", texto="sin internet", guardado=False),
        )))
        assert "No guardado" in _labels(view)
        dots = [
            lbl for lbl in view.findChildren(QLabel)
            if lbl.maximumWidth() == 6 and lbl.maximumHeight() == 6
        ]
        assert dots  # punto gris de 6px

    def test_confirm_buttons_sizing(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(
            estado=ConversationState.PENDING_CONFIRMATION,
            confirmacion=ConfirmationView(lineas=("Voy a guardar:", "«algo»")),
        ))
        card = view._confirm_card
        assert card.si.minimumHeight() >= 32 and card.no.minimumHeight() >= 32
        assert card.si.minimumWidth() >= 64 and card.no.minimumWidth() >= 64

    def test_session_title_single_line(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(_snap(sesiones=(
            SessionItemView(
                session_id="A",
                titulo="Conversación del 21 de julio, 10:32",
                turnos=6, activa=True,
            ),
        )))
        titles = [
            lbl for lbl in view.findChildren(QLabel)
            if lbl.objectName() == "sessionTitle"
        ]
        assert titles
        assert titles[0].wordWrap() is False  # una sola línea (con elisión)

    def test_session_title_reelides_on_resize(self, qtbot) -> None:
        from PySide6.QtCore import QSize
        from PySide6.QtGui import QResizeEvent

        view = ConversationView()
        qtbot.addWidget(view)
        long_title = "Conversación del 21 de julio a las 10:32 · nota larga"
        view.resize(1920, 1080)
        view.render(_snap(sesiones=(
            SessionItemView(
                session_id="A", titulo=long_title, turnos=6, activa=True,
            ),
        )))

        def title() -> QLabel:
            return next(
                lbl for lbl in view.findChildren(QLabel)
                if lbl.objectName() == "sessionTitle"
            )

        # A 1920: elisión al ancho disponible (224 px).
        assert title().text() == view._title_fm.elidedText(
            long_title, Qt.TextElideMode.ElideRight, view._session_title_width()
        )

        # Estrechar a 1100: el resize re-elide al nuevo ancho (160 px). Marco la
        # etiqueta con un centinela para probar el recálculo con independencia de
        # las métricas de fuente del entorno headless.
        title().setText("__CENTINELA__")
        view.resize(1100, 800)
        view.resizeEvent(QResizeEvent(QSize(1100, 800), QSize(1920, 1080)))
        narrow = view._session_title_width()
        lbl = title()
        assert lbl.text() != "__CENTINELA__"           # el resize la recalculó
        assert lbl.text() == view._title_fm.elidedText(
            long_title, Qt.TextElideMode.ElideRight, narrow
        )
        assert view._title_fm.horizontalAdvance(lbl.text()) <= narrow
        assert lbl.wordWrap() is False                 # siempre una línea
        assert lbl.toolTip() == ""                     # sin exposición por tooltip

        # Ampliar de vuelta a 1920: recupera la versión adecuada al nuevo ancho.
        title().setText("__CENTINELA2__")
        view.resize(1920, 1080)
        view.resizeEvent(QResizeEvent(QSize(1920, 1080), QSize(1100, 800)))
        lbl = title()
        assert lbl.text() != "__CENTINELA2__"
        assert lbl.text() == view._title_fm.elidedText(
            long_title, Qt.TextElideMode.ElideRight, view._session_title_width()
        )

        # No se duplican filas ni etiquetas por los reflujos.
        titles = [
            l for l in view.findChildren(QLabel)
            if l.objectName() == "sessionTitle"
        ]
        assert len(titles) == 1

    def test_reminder_icon_buttons_36(self, qtbot) -> None:
        from asuna.interfaces.desktop.widgets.cards import icon_button

        b = icon_button("completar", "Completar")
        qtbot.addWidget(b)
        assert b.maximumWidth() == 36 and b.maximumHeight() == 36

    def test_chip_elides_long_name(self, qtbot) -> None:
        from asuna.interfaces.desktop.widgets.cards import ProviderChip

        chip = ProviderChip()
        qtbot.addWidget(chip)
        chip.set_state("nube", "disponible")
        assert chip.text() == "Nube · disponible"      # corto: sin elisión
        assert chip.maximumWidth() == 208
        chip.set_state("proveedor-con-un-nombre-larguisimo", "disponible")
        assert chip.text().endswith("…")                # largo: elidido
        assert "disponible" not in chip.text()

    def test_qss_v3_and_gate_untouched(self) -> None:
        from asuna.interfaces.desktop.theme import build_qss

        qss = build_qss()
        assert "QPushButton#sessionsNew" in qss
        assert "border-left: 2px solid" in qss          # barra de fila activa
        assert "QTextEdit#chatInput" in qss and "border-radius: 12px" in qss
        # Gate intacto (sus reglas siguen presentes).
        assert "QLabel#gateTitle" in qss and "QLabel#gateTech" in qss


class TestScroll:
    def test_no_horizontal_scrollbar(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        assert (
            view._scroll.horizontalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

    def test_autoscroll_decision(self) -> None:
        assert should_autoscroll(True, False) is True    # cerca del fondo
        assert should_autoscroll(False, True) is True     # sesión nueva
        assert should_autoscroll(False, False) is False   # leyendo arriba
