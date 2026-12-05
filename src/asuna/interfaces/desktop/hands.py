"""Interfaz de Manos en el Desktop.

- Tarjeta de la tarea en la columna del chat: estado con texto (no solo
  color), paso en curso, decisión pendiente, informe, pasos y cambios.
- Indicador siempre visible mientras una tarea usa el escritorio (ventana
  flotante que no toma el foco y que Manos nunca toca: es del PID de Shoko).
- Botón Detener, acción de bandeja y atajo global (solo mientras hay tarea).
- Nada aquí ejecuta efectos: todo pasa por la fachada y el servicio.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import time
from typing import Callable

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QGuiApplication, QKeySequence, QTextOption
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget, QLineEdit,
)

from asuna.interfaces.presentation.events import EventKind
from asuna.interfaces.presentation.hands_dtos import PASO_VISIBLE, HandsTaskDTO

logger = logging.getLogger(__name__)

_HOTKEY_ID = 0x5348  # «SH»
_WM_HOTKEY = 0x0312
_MODS = {"ctrl": 0x0002, "alt": 0x0001, "shift": 0x0004, "win": 0x0008}
_MOD_NOREPEAT = 0x4000
_VK = {"end": 0x23, "home": 0x24, "pause": 0x13, "esc": 0x1B, "escape": 0x1B, "delete": 0x2E,
       "backspace": 0x08, "space": 0x20, **{f"f{i}": 0x6F + i for i in range(1, 13)}}


def parse_chord(chord: str) -> tuple[int, int] | None:
    parts = [p.strip().casefold() for p in chord.split("+") if p.strip()]
    if not parts:
        return None
    mods = 0
    for p in parts[:-1]:
        if p not in _MODS:
            return None
        mods |= _MODS[p]
    key = parts[-1]
    if key in _VK:
        vk = _VK[key]
    elif len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    else:
        return None
    return mods, vk


def chord_label(chord: str) -> str:
    names = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Mayús", "end": "Fin", "win": "Win",
             "esc": "Esc", "escape": "Esc", "home": "Inicio", "pause": "Pausa"}
    return "+".join(names.get(p.casefold(), p.upper()) for p in chord.split("+"))


class GlobalHotkey(QAbstractNativeEventFilter):
    """RegisterHotKey sobre el HWND de la ventana principal, solo mientras haya
    una tarea. Si otra aplicación ya usa el acorde, se informa (no se oculta)."""

    def __init__(self, window, chord: str, on_press: Callable[[], None]) -> None:
        super().__init__()
        self._window = window
        self._chord = parse_chord(chord)
        self._on_press = on_press
        self.registered = False
        self.failed = False

    def register(self) -> bool:
        if self.registered or os.name != "nt" or self._chord is None:
            return self.registered
        mods, vk = self._chord
        hwnd = int(self._window.winId())
        ok = bool(ctypes.windll.user32.RegisterHotKey(ctypes.c_void_p(hwnd), _HOTKEY_ID,
                                                      mods | _MOD_NOREPEAT, vk))
        self.registered = ok
        self.failed = not ok
        if ok:
            QApplication.instance().installNativeEventFilter(self)
        return ok

    def unregister(self) -> None:
        if not self.registered or os.name != "nt":
            return
        try:
            ctypes.windll.user32.UnregisterHotKey(ctypes.c_void_p(int(self._window.winId())), _HOTKEY_ID)
        finally:
            self.registered = False
            app = QApplication.instance()
            if app is not None:
                app.removeNativeEventFilter(self)

    def nativeEventFilter(self, event_type, message):  # noqa: N802 - API de Qt
        if event_type != b"windows_generic_MSG":
            return False, 0
        try:
            from ctypes import wintypes

            msg = wintypes.MSG.from_address(int(message))
            if msg.message == _WM_HOTKEY and msg.wParam == _HOTKEY_ID:
                self._on_press()
                return True, 0
        except Exception:  # noqa: BLE001
            pass
        return False, 0


def _label(text: str = "", name: str = "meta", *, wrap: bool = True) -> QLabel:
    label = QLabel(text)
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(wrap)
    return label


def _button(text: str, name: str, accessible: str) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName(name)
    button.setAccessibleName(accessible)
    button.setMinimumHeight(32)
    return button


class HandsPanel(QFrame):
    """Tarjeta de la tarea. Se oculta sin tarea que mostrar."""

    command = Signal(str)

    def __init__(self, hotkey_label: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("handsCard")
        self.setAccessibleName("Tarea de Shoko en la PC")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._task_id = None
        self._pending = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(8)
        top = QHBoxLayout()
        self.brand = _label("MANOS", "cardTitle", wrap=False)
        self.title = _label("", "handsTitle", wrap=True)
        self.title.setMinimumWidth(0)
        self.state = _label("", "handsStatus", wrap=True)
        self.state.setAccessibleName("Estado de la tarea")
        top.addWidget(self.brand)
        top.addStretch(1)
        top.addWidget(self.state)
        outer.addLayout(top)
        outer.addWidget(self.title)
        self.context = QPlainTextEdit()
        self.context.setObjectName("handsContext")
        self.context.setReadOnly(True)
        self.context.setAccessibleName("Plan y carpetas autorizadas de la tarea")
        self.context.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.context.setMaximumHeight(96)
        self.context.setMinimumHeight(54)
        self.context.hide()
        outer.addWidget(self.context)
        self.current = _label()
        self.reference = _label()
        self.reference.setAccessibleName("Última ventana observada para esta tarea")
        self.reference.setToolTip("Referencia reciente de esta conversación. Vuelvo a comprobarla antes de actuar; no es una vista en directo.")
        self.question = _label("", "statusLine")
        self.report = _label()
        self.report.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        for w in (self.current, self.reference, self.question, self.report):
            w.setMinimumWidth(0)
            outer.addWidget(w)
        self.dialog_answer = QLineEdit()
        self.dialog_answer.setObjectName("chatInput")
        self.dialog_answer.setMinimumHeight(36)
        self.dialog_answer.setAccessibleName("Respuesta al diálogo del navegador")
        self.dialog_answer.setPlaceholderText("Escribe tu respuesta para esta página")
        self.dialog_answer.setMaxLength(2000)
        self.dialog_answer.hide()
        self._question_id = ""
        outer.addWidget(self.dialog_answer)
        self.feedback = _label("", "handsFeedback")
        self.feedback.setAccessibleName("Resultado del control de la tarea")
        self.feedback.hide()
        outer.addWidget(self.feedback)
        self.steps = _label()
        self.steps.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.steps_area = QScrollArea()
        self.steps_area.setWidgetResizable(True)
        self.steps_area.setFrameShape(QFrame.Shape.NoFrame)
        self.steps_area.setMaximumHeight(128)
        self.steps_area.setWidget(self.steps)
        self.steps_area.hide()
        outer.addWidget(self.steps_area)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.primary = _button("Empezar", "primary", "Autorizar la tarea")
        self.secondary = _button("No", "ghost", "No autorizar")
        self.pause = _button("Pausar", "ghost", "Pausar la tarea")
        self.resume = _button("Reanudar", "ghost", "Reanudar la tarea")
        self.stop = _button("Detener", "ghost", f"Detener la tarea ({hotkey_label})")
        self.stop.setToolTip(f"Detiene la tarea ya. Atajo global mientras hay tarea: {hotkey_label}. "
                             "No deshace lo que ya ocurrió.")
        self.stop_services = _button("Detener servidor", "ghost", "Detener los servidores que dejó la tarea")
        self.stop_services.setToolTip("Detiene solo los procesos que esta tarea dejó en marcha. "
                                      "No deshace lo que hicieron.")
        self.toggle_steps = _button("Ver pasos", "plain", "Ver los pasos de la tarea")
        self.changes = _button("Ver cambios", "plain", "Ver los cambios de archivos de la tarea")
        self.dismiss = _button("Ocultar", "plain", "Ocultar la tarjeta de la tarea")
        self.browse = _button("Ver tareas", "plain", "Abrir Manos y las tareas recientes")
        for b in (self.primary, self.secondary, self.pause, self.resume, self.stop, self.stop_services):
            row.addWidget(b)
        row.addStretch(1)
        outer.addLayout(row)
        self._action_row = row
        detail_row = QHBoxLayout()
        detail_row.setSpacing(8)
        self.summary = _label("", "meta")
        detail_row.addWidget(self.summary, 1)
        for b in (self.toggle_steps, self.changes, self.browse, self.dismiss):
            detail_row.addWidget(b)
        outer.addLayout(detail_row)
        self._detail_row = detail_row
        self._mode = ""
        self.primary.clicked.connect(lambda: self.command.emit(self._mode_primary()))
        self.secondary.clicked.connect(lambda: self.command.emit(self._mode_secondary()))
        self.pause.clicked.connect(lambda: self.command.emit("pause"))
        self.resume.clicked.connect(lambda: self.command.emit("resume"))
        self.stop.clicked.connect(lambda: self.command.emit("stop"))
        self.stop_services.clicked.connect(lambda: self.command.emit("stop_services"))
        self.toggle_steps.clicked.connect(self._toggle_steps)
        self.changes.clicked.connect(lambda: self.command.emit("changes"))
        self.dismiss.clicked.connect(lambda: self.command.emit("dismiss"))
        self.browse.clicked.connect(lambda: self.command.emit("history"))
        self.hide()

    def set_pending(self, pending: bool) -> None:
        self._pending = pending
        self.dialog_answer.setEnabled(not pending)
        for button in (self.primary, self.secondary, self.pause, self.resume, self.stop_services):
            button.setEnabled(not pending)
        # Detener siempre sigue accesible, incluso durante una orden lenta.

    def show_feedback(self, text: str) -> None:
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        from PySide6.QtWidgets import QBoxLayout

        self._detail_row.setDirection(QBoxLayout.Direction.TopToBottom if self.width() < 440
                                     else QBoxLayout.Direction.LeftToRight)
        self._action_row.setDirection(QBoxLayout.Direction.TopToBottom if self.width() < 440
                                     else QBoxLayout.Direction.LeftToRight)

    def _mode_primary(self) -> str:
        return {"proposed": "accept", "permission": "allow", "help": "resume", "dialog": "allow"}.get(self._mode, "")

    def _mode_secondary(self) -> str:
        return {"proposed": "reject", "permission": "deny", "help": "stop", "dialog": "deny"}.get(self._mode, "")

    def _toggle_steps(self) -> None:
        visible = not self.steps_area.isVisible()
        self.steps_area.setVisible(visible)
        self.toggle_steps.setText("Ocultar pasos" if visible else "Ver pasos")

    def render(self, dto: HandsTaskDTO | None) -> None:
        if dto is None:
            self.dialog_answer.clear()
            self.hide()
            return
        when = f" · {dto.referencia_hora}" if dto.referencia_hora else ""
        self.reference.setText(f"Última observación{when}: {dto.referencia}" if dto.referencia else "")
        self.reference.setVisible(bool(dto.referencia))
        if dto.tarea_id != self._task_id:
            self._task_id = dto.tarea_id
            self.steps_area.hide()
            self.toggle_steps.setText("Ver pasos")
            self.show_feedback("")
        tone = ("attention" if dto.estado in ("proposed", "needs_intervention") else
                "danger" if dto.estado in ("failed", "uncertain") else
                "success" if dto.estado == "completed" else "neutral")
        if self.property("tone") != tone:
            self.setProperty("tone", tone)
            self.style().unpolish(self)
            self.style().polish(self)
        self.title.setText(dto.titulo or "Tarea en la PC")
        progress = f" · paso {dto.pasos_total}" if dto.activa and dto.pasos_total else ""
        self.state.setText(dto.estado_visible + progress)
        self.state.setAccessibleDescription(dto.estado_visible)
        context = [f"Carpeta: {folder}" for folder in dto.carpetas]
        context.extend(f"{i}. {line}" for i, line in enumerate(dto.plan, 1))
        text = "\n".join(context)
        if self.context.toPlainText() != text:
            self.context.setPlainText(text)
        self.context.setVisible(dto.estado == "proposed" and bool(text))
        mode_label = "Usa tu escritorio" if dto.escritorio else "Trabaja en segundo plano"
        if dto.estado == "needs_intervention":
            mode_label = "Espera tu respuesta"
        if not dto.activa and dto.estado != "proposed":
            mode_label = "Sin acciones de Manos en curso"
        counts = []
        if dto.comprobados:
            counts.append(f"{dto.comprobados} comprobado" + ("s" if dto.comprobados != 1 else ""))
        if dto.fallidos:
            counts.append(f"{dto.fallidos} con fallo o bloqueo")
        if dto.inciertos:
            counts.append(f"{dto.inciertos} sin comprobar")
        observations = sum(step.estado == "observed" for step in dto.pasos)
        if observations:
            counts.append(f"{observations} lectura" + ("s" if observations != 1 else ""))
        self.summary.setText(" · ".join(counts) if counts else mode_label)
        # El motivo solo mientras la tarea sigue viva (pausa); al terminar ya
        # va dentro del informe y repetirlo confunde.
        self.current.setText(dto.actual if dto.estado == "working" else (
            dto.motivo or "" if dto.estado == "paused" else ""))
        self.current.setVisible(bool(self.current.text()))
        mode = dto.estado if dto.estado == "proposed" else (
            dto.tipo_pregunta if dto.estado == "needs_intervention" else "")
        self._mode = mode
        if self._question_id != dto.pregunta_id or mode != "dialog":
            self.dialog_answer.clear()
        self._question_id = dto.pregunta_id
        self.dialog_answer.setVisible(mode == "dialog" and dto.respuesta_texto)
        self.question.setText(dto.pregunta if dto.estado == "needs_intervention" else (
            "¿La autorizas? Nada ocurre sin tu «sí»." if dto.estado == "proposed" else ""))
        self.question.setVisible(bool(self.question.text()))
        final = dto.estado in ("completed", "failed", "uncertain", "stopped")
        self.report.setText(dto.informe if final else "")
        self.report.setVisible(bool(self.report.text()))
        self.primary.setVisible(mode in ("proposed", "permission", "help", "dialog") and not dto.respuesta_manual)
        self.primary.setText({"proposed": "Empezar", "permission": "Permitir esta vez",
                              "help": "Continuar", "dialog": "Aceptar diálogo"}.get(mode, ""))
        self.primary.setAccessibleName(self.primary.text())
        self.secondary.setVisible(mode in ("proposed", "permission", "help", "dialog"))
        self.secondary.setText({"proposed": "No", "permission": "No permitir", "help": "Detener", "dialog": "Cancelar diálogo"}.get(mode, ""))
        self.secondary.setAccessibleName(self.secondary.text())
        self.pause.setVisible(dto.estado == "working")
        self.resume.setVisible(dto.estado == "paused")
        self.stop.setVisible(dto.activa and mode != "help")
        self.stop_services.setVisible(not dto.activa and bool(dto.servicios))
        self.dismiss.setVisible(final or dto.estado in ("rejected", "expired"))
        lines = [f"{s.seq}. {PASO_VISIBLE.get(s.estado, s.estado)} — {s.resumen or s.herramienta}"
                 + (" (modelo)" if s.decidido_por == "model" else "") for s in dto.pasos]
        self.steps.setText("\n".join(lines) or "Sin pasos todavía.")
        self.toggle_steps.setVisible(bool(dto.pasos))
        self.changes.setVisible(any(s.diff for s in dto.pasos))
        if dto.servicios:
            extra = "\n".join(f"En marcha: {s}" for s in dto.servicios)
            self.report.setText((self.report.text() + "\n" if self.report.text() else "") + extra)
            self.report.setVisible(True)
        self.set_pending(self._pending)
        self.show()


class HandsOverlay(QWidget):
    """Indicador flotante mientras una tarea usa el escritorio visible."""

    stop_requested = Signal()

    def __init__(self, hotkey_label: str) -> None:
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setObjectName("handsOverlay")
        self.setAccessibleName("Shoko está usando tu PC")
        frame = QFrame(self)
        frame.setObjectName("confirmCard")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(12, 6, 8, 6)
        self.text = _label("", "statusLine", wrap=False)
        self.stop = _button("Detener", "ghost", f"Detener la tarea ({hotkey_label})")
        self.stop.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addWidget(self.text)
        layout.addWidget(self.stop)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(frame)
        self._hotkey = hotkey_label
        self.stop.clicked.connect(self.stop_requested.emit)

    def show_state(self, dto: HandsTaskDTO, *, hotkey_ok: bool = True) -> None:
        # Solo se anuncia el atajo si de verdad quedó registrado.
        how = f"{self._hotkey} para detener" if hotkey_ok else "usa «Detener» para parar"
        self.text.setText(f"Shoko está usando tu PC · {dto.estado_visible} · {how}")
        self.adjustSize()
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.move(geo.center().x() - self.width() // 2, geo.top() + 8)
        if not self.isVisible():
            self.show()


class HandsController(QObject):
    """Une fachada ↔ tarjeta, indicador, bandeja y atajo. Sin Qt en la fachada."""

    def __init__(self, window, facade, spawn, *, hotkey: str = "ctrl+alt+end") -> None:
        super().__init__(window)
        self.window = window
        self.view = window.conversation
        self.facade = facade
        self._spawn = spawn
        self._closed = False
        self._popup_saving = False
        self._task_id: str | None = None
        self._session: str | None = None
        self._dismissed: set[str] = set()
        self._last: HandsTaskDTO | None = None
        self._generation = 0
        self._busy_commands: set[tuple[str, str | None]] = set()
        self._center = None
        self._center_generation = 0
        self._detail_generation = 0
        self._history_loaded_at = 0.0
        self._hotkey_label = chord_label(hotkey)
        label = chord_label(hotkey)
        self.panel = HandsPanel(label, self.view)
        self.view.install_suggestion_card(self.panel)
        self.overlay = HandsOverlay(label)
        self.hotkey = GlobalHotkey(window, hotkey, self._hotkey_pressed)
        self.stop_action = QAction("Detener tarea de Shoko", window)
        self.stop_action.setEnabled(False)
        self.stop_action.triggered.connect(lambda: self.command("stop"))
        window.hands_stop_action = self.stop_action
        self.panel.command.connect(self.command)
        self.overlay.stop_requested.connect(lambda: self.command("stop"))
        self._unsubscribe = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(80)
        self._timer.timeout.connect(self._refresh_now)
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(1000)
        self._status_timer.timeout.connect(self.refresh)
        self.open_action = QAction("Manos · tareas y actividad", window)
        self.open_action.setShortcut(QKeySequence("Ctrl+Shift+H"))
        self.open_action.triggered.connect(self.open_center)
        window.addAction(self.open_action)
        self.view.install_hands_entry()
        self.view.hands_requested.connect(self.open_center)
        self.observation = None
        if callable(getattr(facade, "observe_windows", None)):
            from asuna.interfaces.desktop.observation import ObservationController
            self.observation = ObservationController(window, facade, spawn)

    def start(self) -> None:
        self._unsubscribe = self.facade.events.subscribe(EventKind.HANDS_TASK_CHANGED, self._on_event)
        self.view.companion_snapshot.connect(self._on_snapshot)
        self.refresh()

    def _on_snapshot(self, snapshot) -> None:
        session = getattr(snapshot, "session_activa", None)
        if session != self._session:
            self._session = session
            self._task_id = None
            self._generation += 1  # descarta lecturas pendientes del chat anterior
            self.refresh()

    def _on_event(self, task_id) -> None:
        if isinstance(task_id, str):
            self._task_id = task_id
        self.refresh()

    def refresh(self) -> None:
        if not self._closed and not self._timer.isActive():
            self._timer.start()

    def _refresh_now(self) -> None:
        if self._closed:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Qt puede despachar el último timeout durante el cierre del bucle.
            # No crear una coroutine que nadie podrá ejecutar ni seguir sondeando.
            self._status_timer.stop()
            return
        self._generation += 1
        self._spawn(self._load(self._generation))

    async def _load(self, generation: int) -> None:
        try:
            dto = await self.facade.hands_task(self._task_id, self._session) if self._task_id else \
                await self.facade.hands_task(None, self._session)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            logger.warning("Manos: no se pudo leer la tarea (%s)", type(error).__name__)
            return
        if self._closed or generation != self._generation:
            return
        self.apply(dto)
        if self._center is not None and self._center.isVisible():
            if dto is not None and dto.tarea_id == self._center._selected:
                self._center.show_task(dto)
            await self._load_history(force=False)

    def apply(self, dto: HandsTaskDTO | None) -> None:
        if dto is not None and not dto.activa and self._session is not None \
                and dto.sesion not in (None, self._session):
            dto = None  # tarea terminada de OTRO chat: no se muestra aquí
        self._last = dto
        if dto is not None and not dto.activa and dto.tarea_id in self._dismissed:
            dto = None
        self.panel.render(dto)
        active = dto is not None and dto.activa
        if dto is not None and (dto.activa or dto.estado == "proposed" or dto.servicios):
            if not self._status_timer.isActive():
                self._status_timer.start()
        else:
            self._status_timer.stop()
        self.stop_action.setEnabled(active)
        if active:
            if not self.hotkey.registered:
                self.hotkey.register()
                setter = getattr(self.facade, "hands_ui_hotkey", None)
                if setter is not None:
                    setter(self.hotkey.registered)
        else:
            self.hotkey.unregister()
            setter = getattr(self.facade, "hands_ui_hotkey", None)
            if setter is not None:
                setter(False)
        if active and dto.escritorio:
            host = getattr(self.facade, "hands_hotkey_active", None)
            self.overlay.show_state(dto, hotkey_ok=self.hotkey.registered or bool(host and host()))
        else:
            self.overlay.hide()
        setter = getattr(self.window, "set_hands_ember", None)
        if setter is not None:
            setter(None if dto is None or not dto.activa else
                   {"working": "pensando", "paused": "pausada", "needs_intervention": "atencion"}[dto.estado])

    def _hotkey_pressed(self) -> None:
        self.command("stop")

    def command(self, command: str) -> None:
        dto = self._last
        if command == "history":
            self.open_center()
            return
        if command == "dismiss":
            if dto is not None:
                self._dismissed.add(dto.tarea_id)
            self.apply(dto)
            return
        if command == "changes":
            self._show_changes(dto)
            return
        if not command:
            return
        task_id = dto.tarea_id if dto is not None else None
        if command == "stop":
            # Parada inmediata del lado del servicio (sin esperar al bucle de la UI).
            stopper = getattr(self.facade, "hands_emergency_stop", None)
            if stopper is not None:
                stopper()
        # «Permitir»/«No permitir» responden la pregunta que se VEÍA al pulsar.
        question = dto.pregunta_id if dto is not None and command in ("allow", "deny") else None
        answer = self.panel.dialog_answer.text() if dto is not None and dto.respuesta_texto and command == "allow" else None
        self._dispatch(command, task_id, question, answer)

    def _dispatch(self, command, task_id, question=None, answer=None):
        key = (command, task_id)
        if self._closed or key in self._busy_commands:
            return
        self._busy_commands.add(key)
        self.panel.show_feedback("")
        self.panel.set_pending(True)
        if self._center is not None:
            self._center.panel.set_pending(True)
            self._center.show_notice("")
        self._spawn(self._run(command, task_id, question, answer))

    async def _run(self, command: str, task_id: str | None, question: str | None = None, answer=None) -> None:
        message = ""
        try:
            if question and answer is not None:
                result = await self.facade.hands_command(command, task_id, question, response_text=answer)
            elif question:
                result = await self.facade.hands_command(command, task_id, question)
            else:
                result = await self.facade.hands_command(command, task_id)
            if getattr(result, "value", result) != "ok":
                message = ("La tarea o la pregunta cambió. Revisa su estado actualizado antes de continuar."
                           if command in ("accept", "allow", "deny", "reject") else
                           "No se pudo aplicar esa orden. Revisa el estado actualizado e inténtalo otra vez.")
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            logger.warning("Manos: la orden no se aplicó (%s)", type(error).__name__)
            message = "No pude aplicar esa orden. Puedes intentarlo de nuevo; la tarea conserva su estado."
        finally:
            self._busy_commands.discard((command, task_id))
            if not self._closed:
                self.panel.set_pending(bool(self._busy_commands))
                self.panel.show_feedback(message)
                if self._center is not None:
                    self._center.panel.set_pending(bool(self._busy_commands))
                    self._center.show_notice(message)
        self.refresh()

    def _show_changes(self, dto=None) -> None:
        dto = dto or self._last
        if dto is None:
            return
        text = "\n\n".join(s.diff for s in dto.pasos if s.diff)
        dialog = QDialog(self.window)
        dialog.setWindowTitle("Cambios de la tarea")
        dialog.setAccessibleName("Cambios de archivos hechos por la tarea")
        from asuna.interfaces.desktop.theme import prepare_document_dialog
        prepare_document_dialog(dialog)
        layout = QVBoxLayout(dialog)
        editor = QPlainTextEdit(text)
        editor.setObjectName("handsDiff")
        editor.setAccessibleName("Diferencias de archivos, solo lectura")
        editor.setReadOnly(True)
        layout.addWidget(editor)
        close = _button("Cerrar", "ghost", "Cerrar")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.resize(900, 600)
        dialog.open()

    def open_center(self) -> None:
        if self._closed:
            return
        if self._center is None:
            from asuna.interfaces.desktop.hands_center import HandsCenter
            self._center = HandsCenter(self.window, hotkey_label=self._hotkey_label)
            self._center.select_task.connect(lambda task_id: self._spawn(self._load_detail(task_id)))
            self._center.task_command.connect(self._center_command)
            self._center.draft_requested.connect(self._prepare_draft)
            self._center.refresh_requested.connect(lambda: self._spawn(self._load_history()))
            self._center.popup_connection_requested.connect(lambda browser: self._spawn(self._save_popup_connection(browser)))
        self._center.show()
        self._center.raise_()
        self._center.activateWindow()
        if self._last is not None:
            self._center.tabs.setCurrentIndex(1)
        self._spawn(self._load_history())

    async def _load_history(self, *, force=True):
        if self._closed or self._center is None or not self._center.isVisible():
            return
        if not force and time.monotonic() - self._history_loaded_at < 1.0:
            return
        self._history_loaded_at = time.monotonic()
        self._center_generation += 1
        generation = self._center_generation
        try:
            getter = getattr(self.facade, "hands_history", None)
            tasks = await getter() if getter is not None else (() if self._last is None else (self._last,))
            browser_getter = getattr(self.facade, "hands_browser_status", None)
            browser_state = await browser_getter() if browser_getter is not None else None
            popup_getter = getattr(self.facade, "hands_popup_connection", None)
            popup_info = await popup_getter() if popup_getter is not None else None
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._closed and generation == self._center_generation:
                self._center.show_notice("No pude leer la actividad. Pulsa «Actualizar» para volver a intentarlo.")
            return
        if not self._closed and generation == self._center_generation:
            self._center.show_history(tuple(tasks))
            if browser_state is not None:
                self._center.show_browser_status(browser_state)
            if popup_info is not None and not self._popup_saving:
                self._center.show_popup_connection(popup_info)

    async def _save_popup_connection(self, browser):
        if self._closed or self._center is None or self._popup_saving:
            return
        self._popup_saving = True
        self._center_generation += 1
        forget_enabled = self._center.popup_forget.isEnabled()
        self._center.popup_save.setEnabled(False)
        self._center.popup_forget.setEnabled(False)
        self._center.popup_browser.setEnabled(False)
        try:
            info = await self.facade.hands_popup_connection(browser=browser, save=True)
            if not self._closed and self._center:
                self._center.show_popup_connection(info)
                self._center.show_notice("Conexión guardada." if browser else "Ventanas nuevas desconectadas.")
        except Exception as error:
            from asuna.hands.models import HandsError
            if not self._closed and self._center:
                self._center.show_notice(str(error) if isinstance(error, HandsError) else "No pude guardar la conexión. Vuelve a intentarlo.")
                self._center.popup_save.setEnabled(True)
                self._center.popup_forget.setEnabled(forget_enabled)
        finally:
            self._popup_saving = False
            if not self._closed and self._center:
                self._center.popup_browser.setEnabled(True)

    async def _load_detail(self, task_id):
        self._detail_generation += 1
        generation = self._detail_generation
        try:
            dto = await self.facade.hands_task(task_id, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._closed and self._center is not None:
                self._center.show_notice("No pude abrir esa tarea. Vuelve a seleccionarla o actualiza la actividad.")
            return
        if not self._closed and generation == self._detail_generation and self._center is not None:
            self._center.show_task(dto)

    def _center_command(self, command, dto):
        if dto is None:
            return
        if command == "changes":
            self._show_changes(dto)
            return
        # El historial actúa sobre la tarea seleccionada; una fila desactualizada
        # nunca debe activar la parada global de otra tarea recién iniciada.
        answer = self._center.panel.dialog_answer.text() if self._center is not None and dto.respuesta_texto and command == "allow" else None
        self._dispatch(command, dto.tarea_id, dto.pregunta_id if command in ("allow", "deny") else None, answer)

    def _prepare_draft(self, text):
        if not self.view.prepare_hands_draft(text):
            self._center.show_notice("Hay un borrador en el chat. Envíalo o guárdalo antes de preparar otra petición.")
            return
        self.window._on_area("conversacion")
        self._center.hide()
        self.window.raise_()
        self.window.activateWindow()
        self.view._input.setFocus()

    def emergency_stop(self) -> None:
        stopper = getattr(self.facade, "hands_emergency_stop", None)
        if stopper is not None:
            stopper()

    async def aclose(self) -> None:
        self._closed = True
        if self.observation is not None:
            await self.observation.aclose()
        self._timer.stop()
        self._status_timer.stop()
        if self._unsubscribe is not None:
            self._unsubscribe()
        self.hotkey.unregister()
        self.overlay.hide()
        self.overlay.deleteLater()
        self.open_action.setEnabled(False)
        if self._center is not None:
            self._center.close()
            self._center.deleteLater()
            self._center = None
