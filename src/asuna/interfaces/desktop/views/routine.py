"""Brasa editors and read-only rows for the local daily plan."""
from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

from PySide6.QtCore import QDate, QDateTime, Qt, Signal
from PySide6.QtGui import QColor, QIcon
from PySide6.QtWidgets import (
    QCheckBox, QDateEdit, QDateTimeEdit, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QSpinBox,
    QVBoxLayout, QWidget, QToolButton,
)

from asuna.interfaces.desktop.widgets.cards import Card, label
from asuna.interfaces.desktop.theme import TOKENS
from asuna.routine.models import RoutineDay, RoutineDraft, RoutineItem, RoutinePreferences


def button(text: str) -> QPushButton:
    result = QPushButton(text)
    result.setObjectName("ghost")
    result.setMinimumHeight(36)
    return result


def calendar_popup(field):
    field.setCalendarPopup(True)
    # Native black arrow icons ignore the dark stylesheet's foreground.
    # Text glyphs inherit the same readable foreground as the month label.
    calendar = field.calendarWidget()
    for day in (Qt.DayOfWeek.Saturday, Qt.DayOfWeek.Sunday):
        style = calendar.weekdayTextFormat(day)
        style.setForeground(QColor(TOKENS["ember"]))
        calendar.setWeekdayTextFormat(day, style)
    for name, text in (("qt_calendar_prevmonth", "‹"), ("qt_calendar_nextmonth", "›")):
        control = calendar.findChild(QToolButton, name)
        if control is not None:
            control.setArrowType(Qt.ArrowType.NoArrow)
            control.setIcon(QIcon())
            control.setText(text)


class RoutineCard(Card):
    create_requested = Signal(str)
    edit_requested = Signal(object)
    finish_requested = Signal(object, bool)
    preferences_requested = Signal()
    day_requested = Signal(object)

    def __init__(self, snapshot: RoutineDay, parent=None):
        super().__init__(parent=parent)
        self.add_title("Tu plan")
        self.body().addWidget(label(snapshot.summary, "contextLine"))
        actions = QHBoxLayout()
        self.day_edit = QDateEdit(QDate(snapshot.day.year, snapshot.day.month, snapshot.day.day))
        calendar_popup(self.day_edit)
        self.day_edit.setObjectName("chatInput")
        self.day_edit.setDisplayFormat("dd/MM/yyyy")
        self.day_edit.setMinimumWidth(152)
        self.day_edit.setAccessibleName("Día del plan")
        self.day_edit.dateChanged.connect(lambda value: self.day_requested.emit(value.toPython()))
        actions.addWidget(self.day_edit)
        for text, kind in (("Añadir tarea", "task"), ("Estudio", "study")):
            action = button(text)
            action.clicked.connect(lambda checked=False, value=kind: self.create_requested.emit(value))
            actions.addWidget(action)
        settings = button("Ajustes")
        settings.setAccessibleName("Ajustes del resumen y la iniciativa")
        settings.clicked.connect(self.preferences_requested)
        actions.addWidget(settings)
        actions.addStretch()
        self.body().addLayout(actions)
        if not snapshot.items:
            self.body().addWidget(label("Puedes añadir un pendiente o reservar un rato para estudiar.", "meta"))
        for item in snapshot.items:
            row = QWidget()
            layout = QHBoxLayout(row)
            layout.setContentsMargins(0, 8, 0, 8)
            done = QCheckBox()
            done.setObjectName("routineCheck")
            done.setMinimumSize(30, 36)
            done.setAccessibleName(("Reabrir " if item.status == "done" else "Completar ") + item.title)
            done.setToolTip("Marcar como pendiente" if item.status == "done" else "Marcar como completado")
            done.setChecked(item.status == "done")
            done.toggled.connect(lambda checked, ref=item.ref: self.finish_requested.emit(ref, checked))
            layout.addWidget(done, 0, Qt.AlignmentFlag.AlignTop)
            text = QVBoxLayout()
            text.addWidget(label(item.title, "body"))
            parts = [item.course] if item.course else []
            if item.kind == "study":
                local = item.starts_at.astimezone(ZoneInfo(snapshot.timezone))
                parts.append(f"{local:%d/%m %H:%M} · {item.minutes} min de estudio")
            elif item.due_date:
                parts.append(f"Para el {item.due_date:%d/%m}")
            else:
                parts.append("Sin fecha límite")
            if item.status == "done":
                parts.append("Completado")
            text.addWidget(label(" · ".join(parts), "meta"))
            layout.addLayout(text, 1)
            edit = button("Editar")
            edit.setAccessibleName("Editar " + item.title)
            edit.clicked.connect(lambda checked=False, ref=item.ref: self.edit_requested.emit(ref))
            layout.addWidget(edit, 0, Qt.AlignmentFlag.AlignTop)
            self.body().addWidget(row)
        if snapshot.partial:
            self.body().addWidget(label("Hay más pendientes de los que caben en esta vista. Puedes ocultar los atrasados en Ajustes.", "meta"))


class _SavingDialog(QDialog):
    _saving = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setObjectName("root")

    def reject(self):
        # A local write already submitted cannot honestly be called cancelled.
        # Completion/error unlocks the dialog; shutdown cancels the coroutine.
        if not self._saving:
            super().reject()


class RoutineEditor(_SavingDialog):
    saved = Signal(object)
    remove_requested = Signal()

    def __init__(self, snapshot: RoutineDay, *, kind="task", item: RoutineItem | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Editar pendiente" if item else "Bloque de estudio" if kind == "study" else "Nueva tarea")
        self.setMinimumWidth(420)
        self.kind = item.kind if item else kind
        self._zone = ZoneInfo(snapshot.timezone)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.title_edit = QLineEdit(item.title if item else "")
        self.title_edit.setMaxLength(240)
        self.title_edit.setAccessibleName("Título del pendiente")
        form.addRow("Título", self.title_edit)
        self.course_edit = QLineEdit(item.course if item else "")
        self.course_edit.setMaxLength(160)
        form.addRow("Materia (opcional)", self.course_edit)
        self.notes_edit = QPlainTextEdit(item.notes if item else "")
        self.notes_edit.setObjectName("studySource")
        self.notes_edit.setMaximumHeight(94)
        self.notes_edit.setAccessibleName("Notas del pendiente")
        form.addRow("Notas", self.notes_edit)
        chosen = item.due_date if item and item.due_date else snapshot.day
        self.date_edit = QDateEdit(QDate(chosen.year, chosen.month, chosen.day))
        calendar_popup(self.date_edit)
        self.date_edit.setDisplayFormat("dd/MM/yyyy")
        self.no_date = QCheckBox("Sin fecha límite")
        self.no_date.setObjectName("routineCheck")
        self.no_date.setChecked(bool(item and item.due_date is None))
        self.no_date.toggled.connect(lambda checked: self.date_edit.setEnabled(not checked))
        self.date_edit.setEnabled(not self.no_date.isChecked())
        local = (item.starts_at.astimezone(self._zone) if item and item.starts_at else
                 datetime.combine(snapshot.day, time(17, 0), self._zone))
        self.start_edit = QDateTimeEdit(QDateTime(local.replace(tzinfo=None)))
        calendar_popup(self.start_edit)
        self.start_edit.setDisplayFormat("dd/MM/yyyy HH:mm")
        self.minutes_edit = QSpinBox()
        self.minutes_edit.setRange(5, 240)
        self.minutes_edit.setSuffix(" min")
        self.minutes_edit.setValue(item.minutes if item else snapshot.preferences.values.default_study_minutes)
        for field in (self.title_edit, self.course_edit, self.date_edit, self.start_edit, self.minutes_edit):
            field.setObjectName("chatInput")
        if self.kind == "study":
            form.addRow("Inicio", self.start_edit)
            form.addRow("Duración", self.minutes_edit)
        else:
            form.addRow("Fecha límite", self.date_edit)
            form.addRow("", self.no_date)
        layout.addLayout(form)
        self.error = label("", "meta")
        layout.addWidget(self.error)
        if item:
            self.remove_button = button("Eliminar pendiente")
            self.remove_button.clicked.connect(self.remove_requested)
            layout.addWidget(self.remove_button)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText("Guardar")
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("primary")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setObjectName("ghost")
        self.buttons.accepted.connect(self._submit)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.title_edit.setFocus()

    def _submit(self):
        try:
            starts = self.start_edit.dateTime().toPython().replace(tzinfo=self._zone) if self.kind == "study" else None
            draft = RoutineDraft(kind=self.kind, title=self.title_edit.text(), course=self.course_edit.text(),
                notes=self.notes_edit.toPlainText(), due_date=(None if self.kind == "study" or self.no_date.isChecked()
                else self.date_edit.date().toPython()), starts_at=starts, minutes=self.minutes_edit.value())
        except ValueError:
            self.error.setText("Revisa el título, la fecha y la duración antes de guardar.")
            return
        self.saved.emit(draft)

    def set_busy(self, busy: bool):
        self._saving = busy
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(not busy)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setEnabled(not busy)
        if hasattr(self, "remove_button"):
            self.remove_button.setEnabled(not busy)

    def clear_private_data(self):
        self.title_edit.clear()
        self.course_edit.clear()
        self.notes_edit.clear()
        self.error.clear()


class RoutinePreferencesEditor(_SavingDialog):
    saved = Signal(object)

    def __init__(self, values: RoutinePreferences, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Tu resumen del día")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        self.overdue = QCheckBox("Incluir pendientes de días anteriores")
        self.overdue.setChecked(values.include_overdue)
        self.completed = QCheckBox("Mostrar completados")
        self.completed.setChecked(values.show_completed)
        self.initiative = QCheckBox("Shoko puede proponer repasar el día")
        self.initiative.setChecked(values.initiative_enabled)
        for control in (self.overdue, self.completed, self.initiative):
            control.setObjectName("routineCheck")
            layout.addWidget(control)
        form = QFormLayout()
        self.minutes = QSpinBox()
        self.minutes.setRange(5, 240)
        self.minutes.setValue(values.default_study_minutes)
        self.minutes.setSuffix(" min")
        form.addRow("Bloque de estudio habitual", self.minutes)
        self.start, self.end, self.idle = QSpinBox(), QSpinBox(), QSpinBox()
        self.start.setRange(0, 23)
        self.end.setRange(1, 24)
        self.idle.setRange(1, 120)
        self.start.setValue(values.initiative_start_hour)
        self.end.setValue(values.initiative_end_hour)
        self.idle.setValue(values.initiative_idle_minutes)
        self.start.setSuffix(":00")
        self.end.setSuffix(":00")
        self.idle.setSuffix(" min sin actividad")
        for field in (self.minutes, self.start, self.end, self.idle):
            field.setObjectName("chatInput")
        form.addRow("Puede sugerir desde", self.start)
        form.addRow("Hasta", self.end)
        form.addRow("Espera al menos", self.idle)
        layout.addLayout(form)
        layout.addWidget(label("Como máximo una sugerencia al día. Puedes descartarla y seguir con lo tuyo.", "meta"))
        self.error = label("", "meta")
        layout.addWidget(self.error)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText("Guardar")
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("primary")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setObjectName("ghost")
        self.buttons.accepted.connect(self._submit)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def _submit(self):
        try:
            values = RoutinePreferences(include_overdue=self.overdue.isChecked(), show_completed=self.completed.isChecked(),
                initiative_enabled=self.initiative.isChecked(), default_study_minutes=self.minutes.value(),
                initiative_start_hour=self.start.value(), initiative_end_hour=self.end.value(),
                initiative_idle_minutes=self.idle.value())
        except ValueError:
            self.error.setText("La hora de fin debe ser posterior a la de inicio.")
            return
        self.saved.emit(values)

    def set_busy(self, busy: bool):
        self._saving = busy
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(not busy)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setEnabled(not busy)
