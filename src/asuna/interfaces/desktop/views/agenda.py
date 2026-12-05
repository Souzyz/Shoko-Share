"""Compact published calendar dates and an explicit private-feed connection."""
from zoneinfo import ZoneInfo

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QDialogButtonBox, QHBoxLayout, QLineEdit, QVBoxLayout

from asuna.agenda.models import AgendaDay, ERRORS
from asuna.interfaces.desktop.views.routine import _SavingDialog, button
from asuna.interfaces.desktop.widgets.cards import Card, label


class AgendaCard(Card):
    connect_requested = Signal()
    sync_requested = Signal()
    disconnect_requested = Signal()

    def __init__(self, snapshot: AgendaDay, parent=None):
        super().__init__(parent=parent)
        self.add_title("Agenda · Brightspace")
        self.body().addWidget(label(snapshot.summary, "contextLine"))
        if snapshot.last_sync is not None:
            local = snapshot.last_sync.astimezone(ZoneInfo(snapshot.timezone))
            self.body().addWidget(label(f"Última actualización: {local:%d/%m/%Y %H:%M}", "meta"))
        if snapshot.error_code:
            self.body().addWidget(label(ERRORS.get(snapshot.error_code, ERRORS["unavailable"]), "meta"))
        if snapshot.connected:
            self.body().addWidget(label("Fechas del calendario; no indican si ya entregaste una actividad.", "meta"))
            self._snapshot, self._shown = snapshot, 0
            self._events = QVBoxLayout()
            self.body().addLayout(self._events)
            self.more = button("Ver más fechas")
            self.more.clicked.connect(self._show_more)
            self.body().addWidget(self.more)
            self._show_more(3)
        actions = QHBoxLayout()
        connect = button("Cambiar calendario" if snapshot.connected else "Conectar calendario")
        connect.clicked.connect(self.connect_requested)
        actions.addWidget(connect)
        if snapshot.connected:
            sync = button("Actualizar")
            sync.clicked.connect(self.sync_requested)
            actions.addWidget(sync)
            disconnect = button("Desconectar")
            disconnect.clicked.connect(self.disconnect_requested)
            actions.addWidget(disconnect)
        actions.addStretch()
        self.body().addLayout(actions)

    def _show_more(self, count=20):
        if isinstance(count, bool):
            count = 20
        stop = min(self._shown + count, len(self._snapshot.events))
        zone = ZoneInfo(self._snapshot.timezone)
        for event in self._snapshot.events[self._shown:stop]:
            when = "Todo el día" if event.all_day else event.starts_at.astimezone(zone).strftime("%H:%M")
            self._events.addWidget(label(f"{when} · {event.title}", "body"))
            if event.location:
                self._events.addWidget(label(event.location, "meta"))
        self._shown = stop
        self.more.setText(f"Ver más fechas ({len(self._snapshot.events) - stop})")
        self.more.setVisible(stop < len(self._snapshot.events))


class AgendaConnectDialog(_SavingDialog):
    submitted = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Conectar Brightspace")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        layout.addWidget(label("En Brightspace: Calendario → Configuración → habilitar feeds. Después, Suscribirse y copiar el enlace iCal.", "body"))
        layout.addWidget(label("Shoko leerá las fechas de ese enlace y guardará una copia cifrada. No cambia ni entrega actividades. Puedes desconectarlo aquí.", "meta"))
        self.url_edit = QLineEdit()
        self.url_edit.setObjectName("chatInput")
        self.url_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.url_edit.setMaxLength(4096)
        self.url_edit.setPlaceholderText("Pega el enlace de suscripción iCal")
        self.url_edit.setAccessibleName("Enlace privado de suscripción iCal")
        layout.addWidget(self.url_edit)
        self.error = label("", "meta")
        layout.addWidget(self.error)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText("Conectar")
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("primary")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setObjectName("ghost")
        self.buttons.accepted.connect(lambda: self.submitted.emit(self.url_edit.text().strip()))
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def set_busy(self, busy):
        self._saving = busy
        self.buttons.setEnabled(not busy)
        self.url_edit.setEnabled(not busy)

    def clear_private_data(self):
        self.url_edit.clear()
        self.error.clear()
