"""C8.5: vista Qt de Memoria (Brasa 2.1 · Confianza) — estructura, velos,
detalle de solo lectura, editor sin salida al portapapeles, purga verificable,
olvido honesto, estados y QSS específico."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtGui import QKeyEvent  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QTextEdit,
    QWidget,
)

from asuna.interfaces.desktop.controllers.memory import (  # noqa: E402
    AccessPromptView,
    ForgetPromptView,
    MemoryConfirmationView,
    MemoryDetailView,
    MemoryEditorView,
    MemoryGroupView,
    MemoryItemView,
    MemorySnapshot,
    MemoryState,
)
from asuna.interfaces.desktop.views.memory import (  # noqa: E402
    MemoryView,
    _MemoryEditor,
)
from asuna.interfaces.desktop.views.reminders import ElidedLine  # noqa: E402
from asuna.interfaces.presentation.refs import CandidateRef  # noqa: E402

SECRET = "CONTENIDO-PRIVADO-DE-MAX"


def cref(mid: str = "m1", sens: str = "everyday") -> CandidateRef:
    return CandidateRef(
        memory_id=mid, row_version=0, sensitivity=sens, category="cotidiano"
    )


def item(
    mid: str = "m1", *, etiqueta: str = "", protegido: bool = False,
    nivel: str = "Cotidiano", revelado: bool = False,
    revision: str | None = None,
) -> MemoryItemView:
    return MemoryItemView(
        candidate=cref(mid, "everyday" if not protegido else "private"),
        etiqueta=etiqueta, protegido=protegido, nivel=nivel,
        fecha="12 jul", revision_line=revision, revelado=revelado,
    )


def snap(**kw) -> MemorySnapshot:
    base = dict(estado=MemoryState.READY)
    base.update(kw)
    return MemorySnapshot(**base)


def detail(expira: bool = False) -> MemoryDetailView:
    return MemoryDetailView(
        memory_id="m1", contenido=SECRET,
        encabezado="Guardado el 12 de julio · Cotidiano",
        revision_line=None, expira_pronto=expira,
    )


def _labels(view) -> list[str]:  # noqa: ANN001
    out = [lbl.text() for lbl in view.findChildren(QLabel)]
    out += [w.full_text() for w in view.findChildren(ElidedLine)]
    return out


def _blob(view) -> str:  # noqa: ANN001
    return " | ".join(t for t in _labels(view) if t)


def _buttons(view) -> list[QPushButton]:  # noqa: ANN001
    return view.findChildren(QPushButton)


class TestInventory:
    def test_groups_rows_and_veils(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(
            contexto="Cuido 3 recuerdos tuyos, cifrados.",
            grupos=(
                MemoryGroupView(categoria="Cotidiano", filas=(
                    item("e1", etiqueta="Te gusta el café de olla"),
                )),
                MemoryGroupView(categoria="Salud", filas=(
                    item(
                        "hs1", protegido=True,
                        nivel="Recuerdo especialmente protegido",
                        revision="Revisar antes del 18 de octubre de 2026",
                    ),
                )),
            ),
        ))
        blob = _blob(view)
        assert "COTIDIANO · 1" in blob and "SALUD · 1" in blob
        assert "Te gusta el café de olla" in blob
        assert "Recuerdo especialmente protegido" in blob
        assert "Revisar antes del 18 de octubre de 2026" in blob
        assert "Cuido 3 recuerdos tuyos, cifrados." in blob
        # Acciones: Ver para everyday, Mostrar para velado.
        textos = [b.text() for b in _buttons(view)]
        assert "Ver" in textos and "Mostrar" in textos

    def test_row_focus_and_accessibility(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(grupos=(
            MemoryGroupView(categoria="Finanzas", filas=(
                item("p1", protegido=True, nivel="Recuerdo protegido"),
            )),
        )))
        row = next(
            w for w in view.findChildren(QFrame)
            if w.objectName() == "memoryRow"
        )
        assert row.focusPolicy() != Qt.FocusPolicy.NoFocus
        # Accesibilidad segura: SOLO el velo, jamás contenido.
        assert row.accessibleName() == "Recuerdo protegido"
        assert SECRET not in row.accessibleDescription()

    def test_reveal_signal_from_row(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        got: list[str] = []
        view.reveal_requested.connect(got.append)
        view.render(snap(grupos=(
            MemoryGroupView(categoria="Cotidiano", filas=(
                item("e7", etiqueta="algo"),
            )),
        )))
        next(b for b in _buttons(view) if b.text() == "Ver").click()
        assert got == ["e7"]


class TestDetail:
    def _snapshot(self, expira: bool = False) -> MemorySnapshot:
        return snap(
            estado=MemoryState.REVEALED,
            grupos=(MemoryGroupView(categoria="Cotidiano", filas=(
                item("m1", etiqueta="etiqueta corta", revelado=True),
            )),),
            detalle=detail(expira),
        )

    def test_detail_readonly_no_interaction(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(self._snapshot())
        contenido = next(
            lbl for lbl in view.findChildren(QLabel) if lbl.text() == SECRET
        )
        assert (
            contenido.textInteractionFlags()
            == Qt.TextInteractionFlag.NoTextInteraction
        )
        # El contenido NO se duplica en propiedades accesibles ni tooltips.
        assert contenido.accessibleDescription() == ""
        assert contenido.toolTip() == ""
        blob = _blob(view)
        assert "Guardado el 12 de julio" in blob
        assert "Se ocultará solo al salir o en un momento." in blob
        for texto in ("Corregir", "Olvidar", "Ocultar"):
            assert any(b.text() == texto for b in _buttons(view))

    def test_expira_pronto_line(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(self._snapshot(expira=True))
        assert "Se ocultará en unos segundos." in _blob(view)

    def test_detail_lives_in_shield_frame(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(self._snapshot())
        frames = [
            f for f in view.findChildren(QFrame)
            if f.objectName() == "memoryDetail"
        ]
        assert len(frames) == 1


class TestAccessCard:
    def test_copy_and_signals(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        fired: list[str] = []
        view.confirm_access_requested.connect(lambda: fired.append("si"))
        view.cancel_access_requested.connect(lambda: fired.append("no"))
        view.render(snap(
            estado=MemoryState.ACCESS_PROMPT, acceso=AccessPromptView(),
        ))
        blob = _blob(view)
        assert "Es un dato especialmente protegido. ¿Te lo muestro?" in blob
        assert "Se ocultará solo en un momento." in blob
        next(b for b in _buttons(view) if b.text() == "Sí, muéstralo").click()
        next(b for b in _buttons(view) if b.text() == "No").click()
        assert fired == ["si", "no"]


class TestEditor:
    def _render_editor(self, view, *, ocupado: bool = False, texto: str = SECRET):  # noqa: ANN001
        view.render(snap(
            estado=MemoryState.EDITING,
            editor=MemoryEditorView(contenido=texto, ocupado=ocupado),
        ))
        return next(iter(view.findChildren(_MemoryEditor)))

    def test_prefilled_and_preview_signal(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        drafts: list[str] = []
        view.preview_requested.connect(drafts.append)
        editor = self._render_editor(view)
        assert editor.toPlainText() == SECRET  # prellenado
        ev = QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Return,
            Qt.KeyboardModifier.ControlModifier,
        )
        editor.keyPressEvent(ev)  # Ctrl+Enter = Vista previa
        assert drafts == [SECRET]

    def test_escape_cancels_once(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        fired: list[bool] = []
        view.cancel_editor_requested.connect(lambda: fired.append(True))
        editor = self._render_editor(view)
        ev = QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Escape,
            Qt.KeyboardModifier.NoModifier,
        )
        editor.keyPressEvent(ev)
        assert fired == [True]

    def test_busy_disables_everything(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        editor = self._render_editor(view, ocupado=True)
        assert editor.isEnabled() is False
        preview = next(
            b for b in _buttons(view) if b.text() == "Vista previa"
        )
        assert preview.isEnabled() is False

    def test_no_clipboard_exit(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        editor = self._render_editor(view)
        clipboard = QApplication.clipboard()
        clipboard.setText("CENTINELA")
        editor.selectAll()
        for key, mods in (
            (Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier),
            (Qt.Key.Key_X, Qt.KeyboardModifier.ControlModifier),
            (Qt.Key.Key_Insert, Qt.KeyboardModifier.ControlModifier),
            (Qt.Key.Key_Delete, Qt.KeyboardModifier.ShiftModifier),
        ):
            editor.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, key, mods))
        QApplication.processEvents()
        assert clipboard.text() == "CENTINELA"       # nada salió
        assert editor.toPlainText() == SECRET        # cortar no borró
        # El MIME de selección (copiar/cortar/drag saliente) va VACÍO.
        mime = editor.createMimeDataFromSelection()
        assert mime.text() == "" and not mime.hasText()

    def test_paste_incoming_allowed(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        editor = self._render_editor(view, texto="")
        QApplication.clipboard().setText("pegado entrante")
        editor.paste()
        assert "pegado entrante" in editor.toPlainText()

    def test_counter_appears_near_limit(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        editor = self._render_editor(view, texto="x" * 1850)
        editor.insertPlainText("y")  # dispara textChanged
        blob = _blob(view)
        assert "1851/2000" in blob


class TestPurge:
    def test_purge_scrubs_everything(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(
            estado=MemoryState.REVEALED,
            grupos=(MemoryGroupView(categoria="Cotidiano", filas=(
                item("m1", etiqueta="etiqueta visible", revelado=True),
            )),),
            detalle=detail(),
        ))
        contenido = next(
            lbl for lbl in view.findChildren(QLabel) if lbl.text() == SECRET
        )
        row = next(
            w for w in view.findChildren(QFrame)
            if w.objectName() == "memoryRow"
        )
        view.purge()
        assert contenido.text() == ""
        assert row.accessibleName() == "" and row.accessibleDescription() == ""
        assert row.toolTip() == ""
        QApplication.processEvents()
        assert contenido.text() == ""
        assert row.accessibleDescription() == ""

    def test_purge_editor_kills_undo(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(
            estado=MemoryState.EDITING,
            editor=MemoryEditorView(contenido=SECRET),
        ))
        editor = next(iter(view.findChildren(_MemoryEditor)))
        editor.insertPlainText(" más texto")  # crea historial de undo
        view.purge()
        assert editor.toPlainText() == ""
        editor.undo()  # Ctrl+Z tras purgar: NO recupera nada
        assert editor.toPlainText() == ""
        QApplication.processEvents()
        assert editor.toPlainText() == ""


class TestForgetCard:
    def _snapshot(self, procesando: bool = False) -> MemorySnapshot:
        return snap(
            estado=MemoryState.FORGET_PROMPT,
            grupos=(MemoryGroupView(categoria="Cotidiano", filas=(
                item("m1", etiqueta="etiqueta", revelado=True),
            )),),
            detalle=detail(),
            olvido=ForgetPromptView(procesando=procesando),
        )

    def test_exact_honest_copy(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(self._snapshot())
        blob = _blob(view)
        assert "Voy a olvidar exactamente lo que ves arriba." in blob
        assert "Dejaré de usarlo y mencionarlo." in blob
        assert (
            "Los respaldos anteriores pueden conservar una copia cifrada "
            "hasta su rotación." in blob
        )
        assert "no quedará rastro" not in blob.lower()

    def test_danger_button_and_signals(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        fired: list[str] = []
        view.confirm_forget_requested.connect(lambda: fired.append("si"))
        view.cancel_forget_requested.connect(lambda: fired.append("no"))
        view.render(self._snapshot())
        si = next(b for b in _buttons(view) if b.text() == "Sí, olvídalo")
        assert si.objectName() == "forgetDanger"  # el ÚNICO danger de ASUNA
        si.click()
        next(b for b in _buttons(view) if b.text() == "No").click()
        assert fired == ["si", "no"]

    def test_processing_disables(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(self._snapshot(procesando=True))
        si = next(b for b in _buttons(view) if b.text() == "Sí, olvídalo")
        assert si.isEnabled() is False


class TestConfirmCard:
    def test_lines_and_signals(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        fired: list[str] = []
        view.confirm_requested.connect(lambda: fired.append("si"))
        view.reject_requested.connect(lambda: fired.append("no"))
        view.cancel_correction_requested.connect(
            lambda: fired.append("cancelar")
        )
        view.render(snap(
            estado=MemoryState.PENDING_CONFIRMATION,
            confirmacion=MemoryConfirmationView(
                lineas=("Voy a corregirlo a:", f"«{SECRET}»"),
                reforzada=True,
            ),
        ))
        blob = _blob(view)
        assert "Voy a corregirlo a:" in blob and f"«{SECRET}»" in blob
        assert "Es un dato sensible: confírmalo una vez más." in blob
        next(b for b in _buttons(view) if b.text() == "Sí").click()
        next(b for b in _buttons(view) if b.text() == "No").click()
        next(b for b in _buttons(view) if b.text() == "Cancela").click()
        # «Cancela» ≠ «No»: cancelación sin exclusión, jamás un rechazo.
        assert fired == ["si", "no", "cancelar"]


class TestStates:
    def test_empty(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap())
        blob = _blob(view)
        assert "Aún no me has pedido recordar nada." in blob
        assert "Cuando quieras, dímelo en la conversación." in blob

    def test_loading(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(cargando=True))
        assert "Un momento…" in _blob(view)

    def test_error_with_retry(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        fired: list[bool] = []
        view.reload_requested.connect(lambda: fired.append(True))
        view.render(snap(
            estado=MemoryState.ERROR, aviso="No pude abrir tu memoria.",
        ))
        assert "No pude abrir tu memoria." in _blob(view)
        next(b for b in _buttons(view) if b.text() == "Reintentar").click()
        assert fired == [True]

    def test_unavailable_block(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(estado=MemoryState.UNAVAILABLE))
        blob = _blob(view)
        assert "Tu memoria está protegida y cerrada." in blob
        assert "Sigo aquí para lo demás." in blob

    def test_no_horizontal_scroll(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        assert (
            view._scroll.horizontalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )


class TestLiveDraftAndGrant:
    async def test_draft_survives_warning_and_purges_at_60(self, qtbot) -> None:
        """Obligatoria: revelar → editor → escribir → 50 s (aviso, borrador
        intacto byte a byte) → 60 s (editor, snapshot, undo y accesibles
        purgados)."""
        from asuna.interfaces.desktop.controllers.memory import MemoryController
        from asuna.interfaces.desktop.memory_binder import MemoryBinder
        from test_desktop_memory_controller import (
            FakeClock, FakeFacade, Tracker, drain, fake_delay,
        )

        view = MemoryView()
        qtbot.addWidget(view)
        facade = FakeFacade()
        tr = Tracker()
        clock = FakeClock()
        binder = MemoryBinder(view)
        ctrl = MemoryController(
            facade, binder, tr.spawn, monotonic=clock, delay=fake_delay,
        )
        binder.attach(ctrl)
        ctrl.start()
        ctrl.on_shown()
        await drain(tr)
        ctrl.reveal("m1")
        await drain(tr)
        ctrl.begin_correction()
        editor = view._editor  # el editor VIGENTE (no restos sin deleteLater)
        editor.selectAll()
        editor.insertPlainText("borrador nuevo del usuario")  # sin Vista previa
        assert ctrl._editor_text == "borrador nuevo del usuario"  # flujo síncrono
        clock.value = 50.0
        await drain(tr)  # el vigilante re-renderiza con el aviso
        editor50 = view._editor  # editor reconstruido tras el aviso
        assert editor50.toPlainText() == "borrador nuevo del usuario"  # byte a byte
        assert "Se ocultará en unos segundos." in _blob(view)
        clock.value = 60.0
        await drain(tr)  # vence la concesión: purga total
        assert view._last is not None and view._last.editor is None
        assert editor50.toPlainText() == ""
        editor50.undo()
        assert editor50.toPlainText() == ""      # undo muerto
        assert editor50.accessibleName() == ""
        assert editor50.toolTip() == ""

    def test_editor_and_card_show_grant_line(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(
            estado=MemoryState.EDITING,
            editor=MemoryEditorView(contenido="x", expira_pronto=False),
        ))
        assert "Se ocultará solo al salir o en un momento." in _blob(view)
        view.render(snap(
            estado=MemoryState.EDITING,
            editor=MemoryEditorView(contenido="x", expira_pronto=True),
        ))
        assert "Se ocultará en unos segundos." in _blob(view)
        view.render(snap(
            estado=MemoryState.PENDING_CONFIRMATION,
            confirmacion=MemoryConfirmationView(
                lineas=("Voy a corregirlo a:",), expira_pronto=True,
            ),
        ))
        assert "Se ocultará en unos segundos." in _blob(view)


class TestEditorLimit:
    def _editor(self, view, texto: str):  # noqa: ANN001
        view.render(snap(
            estado=MemoryState.EDITING,
            editor=MemoryEditorView(contenido=texto),
        ))
        return next(iter(view.findChildren(_MemoryEditor)))

    def test_typing_blocked_at_limit(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        editor = self._editor(view, "x" * 2000)
        ev = QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_A,
            Qt.KeyboardModifier.NoModifier, "a",
        )
        editor.keyPressEvent(ev)
        assert len(editor.toPlainText()) == 2000  # no supera el tope

    def test_selection_replace_allowed_at_limit(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        editor = self._editor(view, "x" * 2000)
        editor.selectAll()
        ev = QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_A,
            Qt.KeyboardModifier.NoModifier, "a",
        )
        editor.keyPressEvent(ev)  # reemplaza la selección: sí cabe
        assert editor.toPlainText() == "a"

    def test_huge_paste_clamped_and_counter(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        editor = self._editor(view, "")
        QApplication.clipboard().setText("y" * 5000)
        editor.paste()
        assert len(editor.toPlainText()) == 2000  # pegado enorme acotado
        blob = _blob(view)
        assert "2000/2000" in blob                # contador jamás lo supera

    def test_counter_hidden_below_1800(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        self._editor(view, "x" * 1799)
        assert "/2000" not in _blob(view)

    def test_preview_delivers_exact_visible_text(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        drafts: list[str] = []
        view.preview_requested.connect(drafts.append)
        editor = self._editor(view, "")
        QApplication.clipboard().setText("y" * 5000)
        editor.paste()
        next(
            b for b in view.findChildren(QPushButton)
            if b.text() == "Vista previa"
        ).click()
        assert drafts == [editor.toPlainText()]
        assert len(drafts[0]) == 2000

    def test_max_mirrors_core(self) -> None:
        from asuna.core.memory.models import MAX_CONTENT_CHARS
        from asuna.interfaces.desktop.views.memory import _MAX_CHARS

        assert _MAX_CHARS == MAX_CONTENT_CHARS == 2000


class TestKeyboardActivation:
    def _inventory(self, view) -> None:  # noqa: ANN001
        view.render(snap(grupos=(
            MemoryGroupView(categoria="Cotidiano", filas=(
                item("e7", etiqueta="algo cotidiano"),
            )),
        )))

    def test_enter_and_return_on_row_reveal_once(self, qtbot) -> None:
        from asuna.interfaces.desktop.views.memory import _MemoryRow

        view = MemoryView()
        qtbot.addWidget(view)
        got: list[str] = []
        view.reveal_requested.connect(got.append)
        self._inventory(view)
        row = next(iter(view.findChildren(_MemoryRow)))
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            row.keyPressEvent(QKeyEvent(
                QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier
            ))
        assert got == ["e7", "e7"]  # exactamente una emisión por pulsación

    def test_button_focus_does_not_duplicate(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.show()
        got: list[str] = []
        view.reveal_requested.connect(got.append)
        self._inventory(view)
        boton = next(
            b for b in view.findChildren(QPushButton) if b.text() == "Ver"
        )
        boton.setFocus()
        qtbot.keyClick(boton, Qt.Key.Key_Return)
        assert got == ["e7"]  # una sola vez (la fila maneja; el botón no)


class TestEscapeRouter:
    def _fire_escape(self, view) -> None:  # noqa: ANN001
        view.keyPressEvent(QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Escape,
            Qt.KeyboardModifier.NoModifier,
        ))

    def test_escape_per_state_single_intent(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        fired: list[str] = []
        view.cancel_access_requested.connect(lambda: fired.append("acceso"))
        view.hide_detail_requested.connect(lambda: fired.append("ocultar"))
        view.cancel_editor_requested.connect(lambda: fired.append("editor"))
        view.cancel_correction_requested.connect(
            lambda: fired.append("cancelar")
        )
        view.reject_requested.connect(lambda: fired.append("NO"))
        view.cancel_forget_requested.connect(lambda: fired.append("olvido"))

        view.render(snap(
            estado=MemoryState.ACCESS_PROMPT, acceso=AccessPromptView(),
        ))
        self._fire_escape(view)
        view.render(snap(
            estado=MemoryState.REVEALED,
            grupos=(MemoryGroupView(categoria="Cotidiano", filas=(
                item("m1", etiqueta="x", revelado=True),
            )),),
            detalle=detail(),
        ))
        self._fire_escape(view)
        view.render(snap(
            estado=MemoryState.EDITING,
            editor=MemoryEditorView(contenido="x"),
        ))
        self._fire_escape(view)  # foco fuera del editor: ruta de la vista
        view.render(snap(
            estado=MemoryState.PENDING_CONFIRMATION,
            confirmacion=MemoryConfirmationView(lineas=("l",)),
        ))
        self._fire_escape(view)
        view.render(snap(
            estado=MemoryState.FORGET_PROMPT,
            grupos=(MemoryGroupView(categoria="Cotidiano", filas=(
                item("m1", etiqueta="x", revelado=True),
            )),),
            detalle=detail(),
            olvido=ForgetPromptView(),
        ))
        self._fire_escape(view)
        # Una intención EXACTA por estado; Escape en confirmación JAMÁS es «No».
        assert fired == ["acceso", "ocultar", "editor", "cancelar", "olvido"]


class TestFocusRestoration:
    def test_focus_map_transitions(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.show()

        def settle() -> None:
            QApplication.processEvents()

        # Acceso reforzado → «Sí, muéstralo».
        view.render(snap(
            estado=MemoryState.ACCESS_PROMPT, acceso=AccessPromptView(),
        ))
        settle()
        assert view.focusWidget() is view._built["acceso_si"]
        # Revelado → detalle (anuncio «Recuerdo mostrado», sin contenido).
        view.render(snap(
            estado=MemoryState.REVEALED,
            grupos=(MemoryGroupView(categoria="Cotidiano", filas=(
                item("m1", etiqueta="x", revelado=True),
            )),),
            detalle=detail(),
        ))
        settle()
        assert view.focusWidget() is view._built["detalle"]
        assert view._built["detalle"].accessibleName() == "Recuerdo mostrado"
        assert SECRET not in view._built["detalle"].accessibleName()
        # Editor → editor.
        view.render(snap(
            estado=MemoryState.EDITING,
            editor=MemoryEditorView(contenido="x"),
        ))
        settle()
        assert view.focusWidget() is view._editor
        # Confirmación → «Sí».
        view.render(snap(
            estado=MemoryState.PENDING_CONFIRMATION,
            confirmacion=MemoryConfirmationView(lineas=("l",)),
        ))
        settle()
        assert view.focusWidget() is view._built["confirm_si"]

    def test_focus_hints_row_group_header(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        view.show()
        inventario = dict(grupos=(
            MemoryGroupView(categoria="Cotidiano", filas=(
                item("e1", etiqueta="algo"),
            )),
        ))
        view.render(snap(**inventario))
        QApplication.processEvents()
        # Pista «fila»: vuelve a la fila de origen.
        view.render(snap(**inventario, foco="fila:e1"))
        QApplication.processEvents()
        from asuna.interfaces.desktop.views.memory import _MemoryRow

        assert isinstance(view.focusWidget(), _MemoryRow)
        assert view.focusWidget().property("memoria_fila") == "e1"
        # Pista «grupo»: título del grupo (accesible = categoría, sin contenido).
        view.render(snap(**inventario, foco="grupo:Cotidiano"))
        QApplication.processEvents()
        assert view.focusWidget() is view._group_titles["Cotidiano"]
        assert view.focusWidget().accessibleName() == "Cotidiano"
        # Grupo desaparecido: cae al encabezado «Memoria».
        view.render(snap(**inventario, foco="grupo:Salud"))
        QApplication.processEvents()
        assert view.focusWidget() is view._built["encabezado"]
        assert view.focusWidget().accessibleName() == "Memoria"

    def test_keyboard_reachability_and_targets(self, qtbot) -> None:
        from asuna.interfaces.desktop.views.memory import _MemoryRow

        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(
            estado=MemoryState.REVEALED,
            grupos=(MemoryGroupView(categoria="Cotidiano", filas=(
                item("m1", etiqueta="x", revelado=True),
            )),),
            detalle=detail(),
        ))
        # Todo alcanzable por teclado y objetivos ≥32 px.
        row = next(iter(view.findChildren(_MemoryRow)))
        assert row.focusPolicy() != Qt.FocusPolicy.NoFocus
        assert view._built["encabezado"].focusPolicy() != Qt.FocusPolicy.NoFocus
        for texto in ("Corregir", "Olvidar", "Ocultar", "Ver"):
            boton = next(
                b for b in view.findChildren(QPushButton)
                if b.text() == texto
            )
            assert boton.minimumHeight() >= 32
            assert boton.focusPolicy() != Qt.FocusPolicy.NoFocus


class TestScenes:
    def test_memory_scenes_render_via_pipeline(self, qtbot) -> None:
        from asuna.interfaces.desktop import screenshots
        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        for scene in screenshots.MEMORY_SCENES:
            screenshots._apply(scene, window)  # ninguna escena revienta
        assert len(screenshots.MEMORY_SCENES) == 12
        assert len(screenshots.SCENES) == 52

    def test_new_scene_names_exact(self) -> None:
        from asuna.interfaces.desktop import screenshots

        for nombre in ("memoria_confirmacion", "memoria_correccion_limite"):
            assert nombre in screenshots.SCENES
            assert nombre in screenshots.MEMORY_SCENES

    def test_previous_scenes_intact(self) -> None:
        """Las 30 escenas selladas siguen presentes, con sus nombres exactos y
        en su orden original (las de C8.5/C9 y las del selector solo se
        INSERTAN)."""
        from asuna.interfaces.desktop import screenshots

        nuevas = (
            "memoria_confirmacion", "memoria_correccion_limite",
            # Cobertura de estados de Desktop v1 (D5): solo INSERTADAS.
            "recordatorios_cargando", "memoria_error", "arranque_fallido",
        )
        previas = tuple(
            s for s in screenshots.SCENES
            if s not in nuevas
            and not s.startswith("estado_")
            and not s.startswith("recordatorios_editor_")
        )
        assert previas == (
            "hoy_vacio", "hoy_datos", "hoy_confirmacion", "hoy_sin_conexion",
            "conversacion_vacia", "conversacion_historial",
            "conversacion_pensando", "conversacion_confirmacion",
            "conversacion_sin_conexion",
            "recordatorios_vacio", "recordatorios_lista",
            "recordatorios_recurrente", "recordatorios_editor",
            "recordatorios_confirmacion", "recordatorios_entregado",
            "recordatorios_error", "recordatorios_offline",
            "recordatorios_largo", "recordatorios_historial",
            "memoria_vacia", "memoria_inventario",
            "memoria_cotidiano_detalle", "memoria_velo", "memoria_reforzada",
            "memoria_revelado", "memoria_correccion", "memoria_olvido",
            "memoria_stale", "memoria_protegida",
            "gate",
        )

    def test_confirmation_snapshot_and_render(self, qtbot) -> None:
        from asuna.interfaces.desktop import fake_facade

        s = fake_facade.memoria_confirmacion()
        assert s.estado is MemoryState.PENDING_CONFIRMATION
        c = s.confirmacion
        assert c is not None and c.reforzada is False
        assert c.puede_confirmar is True and c.procesando is False
        assert c.expira_pronto is True
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(s)
        # Los TRES botones finales visibles y habilitados.
        botones = {b.text(): b for b in _buttons(view)}
        for texto in ("Sí", "No", "Cancela"):
            assert texto in botones and botones[texto].isEnabled()
        blob = _blob(view)
        assert "CONFIRMACIÓN" in blob
        assert "Se ocultará en unos segundos." in blob  # aviso temporal

    def test_limit_snapshot_and_counter_render(self, qtbot) -> None:
        from asuna.interfaces.desktop import fake_facade

        s = fake_facade.memoria_correccion_limite()
        assert s.estado is MemoryState.EDITING
        assert s.editor is not None and s.editor.ocupado is False
        assert s.editor.expira_pronto is True
        assert len(s.editor.contenido) == 1800  # exactos, sin truncar
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(s)
        assert view._editor is not None
        assert view._editor.toPlainText() == s.editor.contenido
        blob = _blob(view)
        assert "1800/2000" in blob                       # contador visible
        assert "Se ocultará en unos segundos." in blob   # aviso temporal
        textos = [b.text() for b in _buttons(view)]
        assert "Vista previa" in textos and "Cancelar" in textos

    def test_new_scenes_only_fictional_data(self) -> None:
        from asuna.interfaces.desktop import fake_facade

        conf = fake_facade.memoria_confirmacion()
        lim = fake_facade.memoria_correccion_limite()
        textos = " ".join(conf.confirmacion.lineas) + " " + lim.editor.contenido
        for prohibido in (
            "@", "http", "c:\\", "/home/", "sk-", "api", "clave", "contraseña",
        ):
            assert prohibido not in textos.lower()
        # La tarjeta no expone referencias de dominio (no tiene ref alguna).
        assert not hasattr(conf.confirmacion, "ref")


class TestQss:
    def test_memory_selectors_and_gate_intact(self) -> None:
        from asuna.interfaces.desktop.theme import build_qss

        qss = build_qss()
        assert "QFrame#memoryRow:focus" in qss
        assert "QFrame#memoryDetail" in qss
        assert "QPushButton#forgetDanger" in qss
        assert "QTextEdit#memoryEditor" in qss
        # Gate y superficies previas intactas.
        assert "QLabel#gateTitle" in qss and "QLabel#gateTech" in qss
        assert "QFrame#reminderRow:focus" in qss
