"""One opt-in daily review suggestion based on real local pending items."""
import asyncio
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from PySide6.QtCore import QObject, QEvent, QTimer, Qt
from PySide6.QtWidgets import QApplication, QWidget, QHBoxLayout, QLabel, QPushButton

from asuna.routine.models import RoutinePreferences


class DailySuggestion:
    """One presentation per local day across restarts; no reminder text stored."""
    def __init__(self, path):
        self.path = path

    def available(self, day: str) -> bool:
        try:
            if self.path.exists():
                if self.path.stat().st_size > 256:
                    return False
                value = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(value, dict) or not isinstance(value.get("day"), str):
                    return False
                # Clock rollback must not produce repeated nudges either.
                if value["day"] >= day:
                    return False
            return True
        except (OSError, ValueError, TypeError):
            return False

    def claim(self, day: str) -> bool:
        if not self.available(day):
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"day": day}), encoding="utf-8")
            temporary.replace(self.path)
            return True
        except (OSError, ValueError, TypeError):
            return False


class InitiativeController(QObject):
    def __init__(self, window, facade, data_dir, timezone, *, clock=None, monotonic=None):
        super().__init__(window)
        self.window, self.view, self.facade = window, window.conversation, facade
        self.clock = clock or (lambda: datetime.now(ZoneInfo(timezone)))
        self.monotonic = monotonic or time.monotonic
        self.allowance = DailySuggestion(data_dir / "daily-suggestion.json")
        self.last_activity = self.monotonic()
        self.snapshot = None
        self.generation = 0
        self.task = None
        self.closed = False
        self.preferences = RoutinePreferences()
        self._preferences_version = None
        self._preferences_ready = not callable(getattr(facade, "get_routine_day", None))
        self._preference_generation = 0
        self._session_override = None
        self.card = QWidget(self.view)
        layout = QHBoxLayout(self.card)
        layout.setContentsMargins(24, 4, 24, 4)
        label = QLabel("Tu plan de hoy tiene pendientes. ¿Lo repasamos?")
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(label, 1)
        self.open_button = QPushButton("Ver pendientes")
        self.dismiss_button = QPushButton("Ahora no")
        for button in (self.open_button, self.dismiss_button):
            button.setObjectName("ghost")
            button.setMinimumHeight(36)
        layout.addWidget(self.open_button)
        layout.addWidget(self.dismiss_button)
        self.view.install_suggestion_card(self.card)
        self.card.hide()
        self.open_button.clicked.connect(self.open_today)
        self.dismiss_button.clicked.connect(self.dismiss)
        window.initiative_action.setText("Sugerencias del día (esta sesión)")
        window.initiative_action.setToolTip("El ajuste de esta sesión respeta el horario y la espera de Hoy → Ajustes.")
        window.initiative_action.setEnabled(self._preferences_ready)
        window.initiative_action.toggled.connect(self.toggle)
        self.view.companion_snapshot.connect(self.on_snapshot)
        window.window_hidden.connect(self.activity)
        window.area_changed.connect(lambda _: self.activity())
        self.timer = QTimer(self)
        self.timer.setInterval(30000)
        self.timer.timeout.connect(self.poll)
        QApplication.instance().installEventFilter(self)

    def activity(self):
        self.last_activity = self.monotonic()
        self.generation += 1
        self.card.hide()

    def toggle(self, enabled):
        self._session_override = bool(enabled)
        self.activity()
        self.timer.start() if enabled else self.timer.stop()

    def _set_enabled(self, enabled):
        action = self.window.initiative_action
        blocked = action.blockSignals(True)
        try:
            action.setChecked(enabled)
        finally:
            action.blockSignals(blocked)
        self.timer.start() if enabled else self.timer.stop()

    def _apply_preferences(self, snapshot):
        if self.closed:
            return
        if snapshot.version != self._preferences_version:
            self.preferences = snapshot.values
            self._preferences_version = snapshot.version
            self._session_override = None
            self.activity()
        self._preferences_ready = True
        self.window.initiative_action.setEnabled(True)
        effective = (self.preferences.initiative_enabled if self._session_override is None
                     else self._session_override)
        self._set_enabled(effective)

    async def refresh_preferences(self):
        """Hydrate opt-in at boot and after a persistent edit in Today.

        The menu is explicitly a session override. Saving preferences resets
        that override; ordinary refreshes at the same version preserve it.
        """
        self._preference_generation += 1
        generation = self._preference_generation
        try:
            getter = getattr(self.facade, "get_routine_day", None)
            day = await getter() if getter is not None else None
            if self.closed or generation != self._preference_generation:
                return
            if day is None:
                self._preferences_ready = True
                self.window.initiative_action.setEnabled(True)
                return  # Existing reminder-only mode keeps its explicit opt-in.
            self._apply_preferences(day.preferences)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self.closed and generation == self._preference_generation:
                self._preferences_ready = False
                self._set_enabled(False)
                self.window.initiative_action.setEnabled(False)
                self.activity()

    def on_snapshot(self, snapshot):
        if self.snapshot is None or self.snapshot.session_activa != snapshot.session_activa:
            self.activity()
        self.snapshot = snapshot
        if (snapshot.pensando or snapshot.confirmacion is not None or
                snapshot.creando or snapshot.eliminando or not snapshot.puede_enviar):
            self.activity()

    def eligible(self):
        snapshot = self.snapshot
        voice = getattr(self.view, "_voice_output", None)
        return bool(not self.closed and self._preferences_ready and self.window.initiative_action.isChecked()
                    and self.window.isVisible() and not self.window.isMinimized()
                    and self.window.isActiveWindow() and self.view.isVisible()
                    and self.window.current_area() == "conversacion"
                    and snapshot and snapshot.puede_enviar and not snapshot.pensando
                    and snapshot.confirmacion is None and not self.view.input_text().strip()
                    and not (voice and (voice._playing or voice._recording or voice._transcribing))
                    and self.preferences.initiative_start_hour <= self.clock().hour < self.preferences.initiative_end_hour
                    and self.monotonic() - self.last_activity >= self.preferences.initiative_idle_minutes * 60)

    def poll(self):
        if (self.eligible() and (self.task is None or self.task.done()) and not self.card.isVisible()
                and self.allowance.available(self.clock().date().isoformat())):
            self.task = asyncio.create_task(self.check())

    async def check(self):
        generation = self.generation
        try:
            getter = getattr(self.facade, "get_routine_day", None)
            routine = await getter() if getter is not None else None
            if self.closed or generation != self.generation:
                return
            if routine is not None:
                self._apply_preferences(routine.preferences)
                pending = routine.has_pending
            else:
                today = await self.facade.get_today()
                pending = bool(today.proximos)
            if (generation == self.generation and self.eligible() and pending
                    and self.allowance.claim(self.clock().date().isoformat())):
                self.card.show()
        except Exception:
            # The next periodic read is allowed; no toast, LLM or notification retry.
            return

    def dismiss(self):
        self.activity()

    def open_today(self):
        self.activity()
        self.window._on_area("hoy")

    def eventFilter(self, watched, event):
        if event.type() in {QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel}:
            if isinstance(watched, QWidget) and watched.window() is self.window:
                # Keep the card's own buttons alive through their click event.
                if not self.card.isAncestorOf(watched):
                    self.activity()
        return False

    async def aclose(self):
        self.closed = True
        self._preference_generation += 1
        self.timer.stop()
        self.activity()
        QApplication.instance().removeEventFilter(self)
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
