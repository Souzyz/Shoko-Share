"""Compact voice controls; the controller remains the only audio authority."""
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QHBoxLayout, QLabel, QMenu, QPushButton, QToolButton,
    QVBoxLayout, QWidget, QWidgetAction,
)


class VoiceStatus(QLabel):
    """Transient information is visible; idle help lives on the controls."""

    def setText(self, text):
        super().setText(text)
        self.setVisible(bool(text))


class VoiceBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("voiceBar")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.actions = QHBoxLayout()
        self.actions.setContentsMargins(0, 0, 0, 0)
        self.actions.setSpacing(8)
        layout.addLayout(self.actions)
        self._capture_row = QHBoxLayout()
        self._capture_row.setContentsMargins(0, 0, 0, 0)
        self._capture_row.setSpacing(8)
        self._capture_row.addStretch(1)
        layout.addLayout(self._capture_row)
        self._wrapped = False
        self._send = None
        self._attachment = None
        self._reflow_pending = False

        self.options = QToolButton()
        self.options.setObjectName("voiceOptions")
        self.options.setText("Voz")
        self.options.setMinimumHeight(36)
        self.options.setAccessibleName("Opciones de voz")
        self.options.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = QMenu(self.options)
        self.menu.setObjectName("voiceMenu")
        self.menu.setAccessibleName("Preferencias de voz")
        preferences = QWidget()
        preferences.setObjectName("voicePreferences")
        preferences_layout = QVBoxLayout(preferences)
        preferences_layout.setContentsMargins(16, 12, 16, 12)
        preferences_layout.setSpacing(12)
        self.speak = QCheckBox("Leer respuestas · Fish (nube)")
        self.speak.setObjectName("voiceRead")
        self.speak.setToolTip("Las respuestas nuevas se envían a Fish para sintetizar voz. "
                              "Pueden incluir información personal; no envía el historial ni el micrófono.")
        preferences_layout.addWidget(self.speak)
        self.interrupt = QCheckBox("Interrumpir al hablar · auriculares")
        self.interrupt.setObjectName("voiceInterrupt")
        self.interrupt.setToolTip("Escucha local solo mientras Shoko habla. Tu voz detiene la lectura; "
                                 "no transcribe ni envía nada. Usa auriculares para evitar que se escuche a sí misma.")
        preferences_layout.addWidget(self.interrupt)
        help_text = QLabel("El dictado se revisa antes de enviar.\nLa lectura de respuestas usa Fish en la nube.")
        help_text.setObjectName("meta")
        help_text.setTextFormat(Qt.TextFormat.PlainText)
        preferences_layout.addWidget(help_text)
        preferences_action = QWidgetAction(self.menu)
        preferences_action.setDefaultWidget(preferences)
        self.menu.addAction(preferences_action)
        self.options.setMenu(self.menu)
        self.menu.aboutToShow.connect(self._focus_preferences)
        self.speak.toggled.connect(self._reading_changed)

        self.record = QPushButton("Mantén para hablar")
        self.record.setObjectName("ghost")
        self.record.setMinimumHeight(36)
        self.record.setAccessibleName("Mantener pulsado para dictar; soltar para transcribir")
        self.record.setToolTip("Micrófono local. Revisa la transcripción y pulsa Enviar; nunca envía sola.")
        self.record.setAutoDefault(False)
        self.stop = QPushButton("Detener")
        self.stop.setObjectName("ghost")
        self.stop.setMinimumHeight(36)
        self.stop.setAccessibleName("Detener voz y descartar grabación")
        self.stop.setToolTip("Detener la voz, la transcripción o la grabación actual")
        self.stop.setAutoDefault(False)
        self.stop.installEventFilter(self)
        self.stop.setEnabled(False)
        self.stop.hide()
        self.actions.addWidget(self.options)
        self.actions.addStretch(1)
        self.actions.addWidget(self.stop)
        self.actions.addWidget(self.record)
        self.status = VoiceStatus()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setObjectName("statusLine")
        self.status.hide()
        layout.addWidget(self.status)

    def attach_composer(self, attachment, send):
        """Reuse the real buttons and their connections, never shadow actions."""
        self._attachment, self._send = attachment, send
        self.actions.insertWidget(0, attachment)
        self.actions.addWidget(send)
        self._schedule_reflow()

    def set_idle(self, text, *, attention=False):
        # The readable text is retained for assistive help and existing clients.
        self.status.setText(text)
        self.status.setVisible(attention)
        self.options.setToolTip(text)

    def _focus_preferences(self):
        control = self.speak if self.speak.isEnabled() else self.interrupt
        if control.isEnabled():
            QTimer.singleShot(0, control, lambda: control.setFocus(Qt.FocusReason.PopupFocusReason))

    def _reading_changed(self, enabled):
        self.options.setText("Voz · nube" if enabled else "Voz")
        self.options.setAccessibleName("Opciones de voz; lectura en la nube activada" if enabled else "Opciones de voz")
        self._schedule_reflow()

    def eventFilter(self, watched, event):
        if watched is self.stop and event.type() == QEvent.Type.EnabledChange:
            self.stop.setVisible(self.stop.isEnabled())
            self._schedule_reflow()
        return super().eventFilter(watched, event)

    def _schedule_reflow(self):
        if not self._reflow_pending:
            self._reflow_pending = True
            QTimer.singleShot(0, self, self._reflow)

    def _reflow(self):
        self._reflow_pending = False
        # Keep the complete instruction in accessibility/help at narrow widths.
        # Measure the normal labels first so resizing cannot oscillate layouts.
        self.record.setText("Mantén para hablar")
        self.options.setText("Voz · nube" if self.speak.isChecked() else "Voz")
        controls = [self._attachment, self.options, self.stop, self.record, self._send]
        visible = [w for w in controls if w is not None and not w.isHidden()]
        required = sum(w.sizeHint().width() for w in visible) + 8 * max(0, len(visible) - 1)
        wrapped = required > self.width() and self.width() > 0
        if wrapped:
            capture_width = self.record.sizeHint().width()
            if self._send is not None:
                capture_width += 8 + self._send.sizeHint().width()
            if capture_width > self.width():
                self.record.setText("Dictar")
            options = [w for w in (self._attachment, self.options, self.stop)
                       if w is not None and not w.isHidden()]
            if sum(w.sizeHint().width() for w in options) + 8 * (len(options) - 1) > self.width():
                self.options.setText("Voz")
        if wrapped == self._wrapped:
            return
        self._wrapped = wrapped
        target = self._capture_row if wrapped else self.actions
        for control in (self.record, self._send):
            if control is not None:
                self.actions.removeWidget(control)
                self._capture_row.removeWidget(control)
                target.addWidget(control)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._schedule_reflow()

    def hideEvent(self, event):
        self.menu.close()
        super().hideEvent(event)
