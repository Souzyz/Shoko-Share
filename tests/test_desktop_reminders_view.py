"""C7.5 — Vista Qt de Recordatorios (Brasa 2.1 «Constancia»).

Render de secciones/estados, editor estructurado, confirmación, accesibilidad y
ausencia de scroll horizontal. Offscreen; sin red.
"""

from __future__ import annotations

import pytest

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton

from asuna.interfaces.desktop import fake_facade
from asuna.interfaces.desktop.views.reminders import RemindersView
from asuna.interfaces.presentation.dtos import ReminderRecurrenceKind


def _labels(view) -> list[str]:  # noqa: ANN001
    from asuna.interfaces.desktop.views.reminders import (
        ElidedLine, TwoLineElided,
    )

    out = [lbl.text() for lbl in view.findChildren(QLabel)]
    out += [w.text() for w in view.findChildren(TwoLineElided)]
    out += [w.full_text() for w in view.findChildren(ElidedLine)]
    return out


def _blob(view) -> str:  # noqa: ANN001
    return " | ".join(_labels(view))


def _buttons(view) -> list[QPushButton]:  # noqa: ANN001
    return list(view.findChildren(QPushButton))


def _by_name(view, name: str):  # noqa: ANN001
    for b in _buttons(view):
        if b.accessibleName() == name or b.toolTip() == name:
            return b
    return None


class TestSections:
    def test_list_shows_sections(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_list())
        blob = _blob(view)
        assert "PENDIENTES" in blob and "HOY" in blob and "PRÓXIMOS" in blob
        assert "Pagar la luz" in blob and "Gimnasio" in blob

    def test_delivered_says_aviso_solicitado(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_delivered())
        blob = _blob(view)
        assert "Aviso solicitado" in blob
        # Nunca la semántica prohibida.
        assert "Aviso enviado" not in blob
        assert "Aviso mostrado" not in blob
        assert "Ya te avisé" not in blob

    def test_claimed_has_no_actions(self, qtbot) -> None:
        from asuna.interfaces.desktop.controllers.reminders import (
            ReminderItemView, RemindersSnapshot, RemindersState,
        )

        view = RemindersView()
        qtbot.addWidget(view)
        claimed = ReminderItemView(
            reminder_id="c1", row_version=1, contenido="Sacar la basura",
            cuando="hoy · 20:00", recurrencia="Una sola vez", estado="claimed",
            procesando=True,
        )
        view.render(RemindersSnapshot(
            estado=RemindersState.READY, pendientes=(claimed,),
        ))
        assert "Procesando…" in _blob(view)
        # Una fila claimed NO ofrece ninguna acción (notificación en curso).
        icons = [b for b in _buttons(view) if b.objectName() == "iconGhost"]
        assert icons == []

    def test_empty_state(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_empty())
        assert "Nada pendiente por ahora." in _blob(view)

    def test_history_toggle(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_list())
        assert any("Mostrar historial · 3" in b.text() for b in _buttons(view))


class TestEditor:
    def test_weekly_editor_fields(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_editor())
        blob = _blob(view)
        assert "NUEVO RECORDATORIO" in blob
        # La zona viene del contexto tipado, en tono meta y sin coletilla.
        assert "America/Mexico_City" in blob
        assert "solo lectura" not in blob
        # Toggles de recurrencia presentes.
        recs = [b.text() for b in _buttons(view) if b.objectName() == "recToggle"]
        assert "Cada semana" in recs

    def test_preview_emits_structured_draft(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        drafts = []
        view.preview_requested.connect(drafts.append)
        view.render(fake_facade.reminders_editor())
        preview = next(b for b in _buttons(view) if b.text() == "Vista previa")
        preview.click()
        assert len(drafts) == 1
        d = drafts[0]
        assert d.contenido == "Gimnasio"
        assert d.recurrencia == ReminderRecurrenceKind.WEEKLY
        assert set(d.dias_semana) == {0, 3}
        assert d.hora is not None and d.hora.hour == 19

    def test_cancel_editor_emits(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        fired = []
        view.cancel_editor_requested.connect(lambda: fired.append(True))
        view.render(fake_facade.reminders_editor())
        cancelar = next(b for b in _buttons(view) if b.text() == "Cancelar")
        cancelar.click()
        assert fired == [True]


class TestConfirmation:
    def test_confirmation_card(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_confirmation())
        blob = _blob(view)
        assert "CONFIRMACIÓN" in blob
        assert "Voy a agendar:" in blob
        assert "«Pagar la renta»" in blob
        # Confirmación responsive: no supera 640.
        from PySide6.QtWidgets import QFrame
        cards = [f for f in view.findChildren(QFrame) if f.objectName() == "confirmCard"]
        assert cards and cards[0].maximumWidth() <= 640

    def test_confirm_and_reject_emit(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        ok, no = [], []
        view.confirm_requested.connect(lambda: ok.append(True))
        view.reject_requested.connect(lambda: no.append(True))
        view.render(fake_facade.reminders_confirmation())
        si = next(b for b in _buttons(view) if b.text() == "Sí")
        si.click()
        rej = next(b for b in _buttons(view) if b.text() == "No")
        rej.click()
        assert ok == [True] and no == [True]


class TestStatesAndCopy:
    def test_error_retry_emits_reload(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        fired = []
        view.reload_requested.connect(lambda: fired.append(True))
        from asuna.interfaces.desktop.controllers.reminders import (
            RemindersSnapshot, RemindersState,
        )
        view.render(RemindersSnapshot(estado=RemindersState.ERROR))
        assert "No pude cargar tus recordatorios." in _blob(view)
        retry = next(b for b in _buttons(view) if b.text() == "Reintentar")
        retry.click()
        assert fired == [True]

    def test_offline_copy(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_offline())
        blob = _blob(view)
        assert "No puedo conversar por ahora." in blob
        assert "Tus recordatorios viven en esta computadora y siguen en marcha." in blob
        # Sigue funcional: la lista aparece bajo el banner.
        assert "Llamar a mamá" in blob


class TestInteractionsAndA11y:
    def test_snooze_expands_inline(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_delivered())
        posponer = _by_name(view, "Posponer")
        assert posponer is not None
        posponer.click()  # expande la fila
        blob = _blob(view)
        assert "Posponer:" in blob
        assert any(b.text() == "10 min" for b in _buttons(view))

    def test_cancel_expands_inline(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_delivered())
        cancelar = _by_name(view, "Cancelar recordatorio")
        assert cancelar is not None
        cancelar.click()
        assert "¿Cancelo este recordatorio?" in _blob(view)

    def test_icon_buttons_36_and_named(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_list())
        icons = [b for b in _buttons(view) if b.objectName() == "iconGhost"]
        assert icons
        for b in icons:
            assert b.maximumWidth() == 36 and b.maximumHeight() == 36
            assert b.accessibleName()  # nombre accesible presente

    def test_no_horizontal_scrollbar(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        assert (
            view._scroll.horizontalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

    def test_narrow_render_no_crash(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.resize(900, 600)
        view.render(fake_facade.reminders_list())
        view.render(fake_facade.reminders_confirmation())
        assert (
            view._scroll.horizontalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )


class TestPurge:
    def test_purge_scrubs_content_synchronously(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        from asuna.interfaces.desktop.views.reminders import TwoLineElided

        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_list())
        held = [
            w for w in view.findChildren(TwoLineElided)
            if w.text() in ("Pagar la luz", "Gimnasio", "Regar las plantas")
        ]
        assert held
        view.purge()
        # Vacíos de INMEDIATO (síncrono, antes de deleteLater).
        for w in held:
            assert w.text() == ""
        QApplication.processEvents()
        # Siguen vacíos tras procesar eventos (no se destruyeron en la purga).
        for w in held:
            assert w.text() == ""
        assert view._last is None and view._expanded is None

    def test_purge_clears_accessibility_and_tooltips(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication, QFrame, QWidget

        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_list())
        rows = [
            w for w in view.findChildren(QFrame)
            if w.objectName() == "reminderRow"
        ]
        assert rows and any(r.accessibleDescription() for r in rows)
        view.purge()
        # Sincrónicamente, ANTES de deleteLater: sin contenido ni horario.
        for r in rows:
            assert r.accessibleDescription() == ""
            assert r.accessibleName() == ""   # llevaba horario personal
            assert r.toolTip() == ""
        QApplication.processEvents()
        for r in rows:
            assert r.accessibleDescription() == ""
            assert r.accessibleName() == ""
        # Ningún descendiente conserva tooltips derivados de datos.
        for w in view.findChildren(QWidget):
            assert w.toolTip() == ""

    def test_purge_clears_editor_input(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication, QLineEdit

        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_editor())
        held = [le for le in view.findChildren(QLineEdit) if le.text() == "Gimnasio"]
        assert held
        view.purge()
        for le in held:
            assert le.text() == ""
        QApplication.processEvents()
        for le in held:
            assert le.text() == ""


class TestElisionAndHistory:
    def test_two_line_widget_stores_full_no_tooltip(self, qtbot) -> None:
        from asuna.interfaces.desktop.views.reminders import TwoLineElided

        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_largo())
        longs = [w for w in view.findChildren(TwoLineElided) if len(w.text()) > 80]
        assert longs  # el contenido largo se conserva completo (elide al pintar)
        for w in longs:
            assert w.toolTip() == ""  # jamás tooltip de contenido
            assert w.sizeHint().height() > 0  # widget de dos líneas

    def test_recurrence_uses_elided_line(self, qtbot) -> None:
        from asuna.interfaces.desktop.views.reminders import ElidedLine

        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_largo())
        recs = [
            e for e in view.findChildren(ElidedLine)
            if e.full_text().startswith("Cada lunes")
        ]
        assert recs  # recurrencia larga en una ElidedLine (tooltip si se trunca)

    def test_history_content_has_no_tooltip(self, qtbot) -> None:
        from asuna.interfaces.desktop.views.reminders import ElidedLine

        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_historial())
        # El contenido del historial es sensible: ElidedLine sin tooltip jamás.
        content = [
            e for e in view.findChildren(ElidedLine)
            if e.full_text() and e._allow_tooltip is False
        ]
        assert content
        for e in content:
            assert e.toolTip() == ""

    def test_history_shows_updated_date_and_cap_note(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_historial())
        blob = _blob(view)
        assert "HISTORIAL" in blob
        assert "24 jul, 09:12" in blob      # fecha REAL de actualización
        assert "Completado" in blob and "Cancelado" in blob
        assert "No se pudo avisar" in blob
        assert "Se muestran los 50 más recientes." in blob  # total 57 > 50

    def test_cuando_width_responsive(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.resize(1400, 800)
        assert view._cuando_width() == 112
        view.resize(900, 600)
        assert view._cuando_width() == 96

    def test_long_scenes_render_without_crash(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.resize(1920, 1080)
        view.render(fake_facade.reminders_largo())
        view.resize(900, 600)
        view.render(fake_facade.reminders_largo())
        view.render(fake_facade.reminders_historial())
        assert view is not None


class TestEditorBusyAndKeys:
    def test_busy_disables_all_editor_controls(self, qtbot) -> None:
        from asuna.interfaces.desktop.controllers.reminders import (
            ReminderEditorView, RemindersSnapshot, RemindersState,
        )

        view = RemindersView()
        qtbot.addWidget(view)
        view.render(RemindersSnapshot(
            estado=RemindersState.EDITING, ocupado=True,
            editor=ReminderEditorView(
                modo="crear", contenido="Gimnasio", recurrencia="weekly",
            ),
        ))
        from PySide6.QtWidgets import QLineEdit
        content = next(
            le for le in view.findChildren(QLineEdit)
            if le.objectName() == "chatInput"
        )
        assert content.isEnabled() is False  # deshabilitado por el editor busy
        recs = [b for b in _buttons(view) if b.objectName() == "recToggle"]
        assert recs and all(not b.isEnabled() for b in recs)

    def test_enter_emits_preview(self, qtbot) -> None:
        from PySide6.QtWidgets import QLineEdit

        view = RemindersView()
        qtbot.addWidget(view)
        drafts = []
        view.preview_requested.connect(drafts.append)
        view.render(fake_facade.reminders_editor())
        content = next(
            le for le in view.findChildren(QLineEdit)
            if le.objectName() == "chatInput"
        )
        content.returnPressed.emit()  # Enter en el contenido
        assert len(drafts) == 1

    def test_escape_cancels_once(self, qtbot) -> None:
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QKeyEvent
        from asuna.interfaces.desktop.views.reminders import _ReminderEditor

        view = RemindersView()
        qtbot.addWidget(view)
        fired = []
        view.cancel_editor_requested.connect(lambda: fired.append(True))
        view.render(fake_facade.reminders_editor())
        editor = next(iter(view.findChildren(_ReminderEditor)))
        ev = QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier
        )
        editor.keyPressEvent(ev)
        assert fired == [True]  # una sola vez


class TestAccessibility:
    def test_day_toggles_full_names(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_editor())
        day_buttons = [
            b for b in _buttons(view)
            if b.objectName() == "recToggle" and b.text() in list("LMXJVSD")
        ]
        assert day_buttons
        names = {b.accessibleName() for b in day_buttons}
        assert "lunes" in names and "jueves" in names and "domingo" in names

    def test_row_has_accessible_description(self, qtbot) -> None:
        from PySide6.QtWidgets import QWidget

        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_list())
        described = [
            w for w in view.findChildren(QWidget)
            if w.accessibleDescription() == "Pagar la luz"
        ]
        assert described  # la fila expone el contenido al lector de pantalla

    def test_min_interactive_sizes(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_editor())
        toggles = [b for b in _buttons(view) if b.objectName() == "recToggle"]
        assert toggles
        for b in toggles:
            assert b.minimumHeight() >= 32  # objetivo mínimo 32 px

    def test_new_button_accessible_name(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_empty())
        nuevo = next(
            b for b in _buttons(view) if "Nuevo recordatorio" in b.text()
        )
        assert nuevo.accessibleName() == "Nuevo recordatorio"


class TestRowFocus:
    def test_row_focusable_with_visible_focus_style(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication, QFrame

        from asuna.interfaces.desktop.theme import build_qss

        view = RemindersView()
        qtbot.addWidget(view)
        view.show()
        view.render(fake_facade.reminders_list())
        row = next(
            w for w in view.findChildren(QFrame)
            if w.objectName() == "reminderRow"
        )
        assert row.focusPolicy() != Qt.FocusPolicy.NoFocus  # navegable por teclado
        row.setFocus()
        QApplication.processEvents()
        assert row.hasFocus()
        # Estado visual de foco activado: regla Brasa con borde reservado.
        qss = build_qss()
        assert "QFrame#reminderRow:focus" in qss
        assert "QFrame#reminderRow {" in qss  # borde transparente en reposo

    def test_focus_returns_to_new_after_editor_closes(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        view = RemindersView()
        qtbot.addWidget(view)
        view.show()
        view.render(fake_facade.reminders_editor())
        view.render(fake_facade.reminders_list())
        QApplication.processEvents()  # aplica el setFocus diferido del render
        # Al cerrar el editor, el foco vuelve a «Nuevo recordatorio».
        assert view.focusWidget() is view._new_button


class TestHistoryDate:
    def test_history_missing_updated_shows_dash(self, qtbot) -> None:
        from asuna.interfaces.desktop.controllers.reminders import (
            ReminderItemView, RemindersSnapshot, RemindersState,
        )

        view = RemindersView()
        qtbot.addWidget(view)
        terminado = ReminderItemView(
            reminder_id="t1", row_version=1, contenido="Pagar el gas",
            cuando="mañana · 10:00", recurrencia="", estado="completed",
            actualizado="",  # inconsistencia: falta la fecha de actualización
        )
        activo = ReminderItemView(
            reminder_id="h1", row_version=1, contenido="Llamar a mamá",
            cuando="hoy · 17:00", recurrencia="Una sola vez", estado="scheduled",
        )
        view.render(RemindersSnapshot(
            estado=RemindersState.READY, hoy=(activo,),
            historial=(terminado,), historial_total=1, mostrar_historial=True,
        ))
        blob = _blob(view)
        assert "—" in blob                    # ausencia segura
        assert "mañana · 10:00" not in blob   # jamás la fecha programada original


class TestNewButtonGating:
    def test_new_button_disabled_when_cannot_create(self, qtbot) -> None:
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(fake_facade.reminders_editor())  # puede_crear False
        nuevo = next(
            b for b in _buttons(view) if "Nuevo recordatorio" in b.text()
        )
        assert nuevo.isEnabled() is False
