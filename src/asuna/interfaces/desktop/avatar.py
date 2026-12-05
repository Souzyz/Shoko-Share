"""Avatar opcional y local. Solo DTO visual; nunca texto, memoria o autoridad.

QLocalSocket/QProcess no bloquean Qt. Un proceso propio, un envío en vuelo,
sin cola de estados viejos. La lectura de presencia es una proyección pura.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from collections.abc import Callable

from PySide6.QtCore import QObject, QProcess, QTimer, Signal
from PySide6.QtNetwork import QLocalSocket

from asuna.interfaces.desktop import motion
from asuna.interfaces.presentation.dtos import PresenceDTO
from asuna.core.avatar import AvatarActivity, AvatarCommand, AvatarGesture, AvatarReceipt, AvatarStatus


def configured_avatar() -> Path | None:
    """Opt-in explícito. Sin buscar ejecutables ni activar instalaciones ajenas."""
    raw = os.environ.get("ASUNA_AVATAR_EXE", "")
    if not raw:
        return None
    path = Path(raw)
    try:
        return path if path.is_absolute() and path.suffix.lower() == ".exe" and path.is_file() else None
    except (OSError, ValueError):
        return None


def visual_packet(presence: PresenceDTO, reduced: bool) -> dict:
    if not isinstance(presence, PresenceDTO) or type(reduced) is not bool:
        raise ValueError("estado visual inválido")
    # Revalidar incluso un model_construct: la frontera no confía en el tipo solo.
    p = PresenceDTO.model_validate(presence.model_dump())
    return {"command": "sync", "modo": p.modo.value, "intensidad": p.intensidad,
            "expresion_facial": p.expresion_facial.value, "reduced_motion": reduced}


def read_endpoint(path: Path, pid: int, *, protocol: int = 2) -> tuple[str, str]:
    with path.open("rb") as stream:
        raw = stream.read(1025)
    if len(raw) > 1024:
        raise ValueError("endpoint demasiado grande")
    value = json.loads(raw)
    if (type(value) is not dict or type(value.get("version")) is not int or value.get("version") != protocol
            or type(value.get("pipe")) is not str
            or not re.fullmatch(r"ShokoStudio-[A-F0-9]{16}-" + str(pid), value["pipe"])
            or type(value.get("session")) is not str
            or not re.fullmatch(r"[a-f0-9]{32}", value["session"])):
        raise ValueError("endpoint inválido")
    return value["pipe"], value["session"]


class AvatarCompanion(QObject):
    """Dueño de su hijo, no de Shoko Studio abierto manualmente por el usuario.

    Muestrea el estado confirmado cada segundo, sin escribir el motor. Si el
    avatar falla no se reinicia solo; el usuario puede volver a abrirlo. Cierre acotado.
    """
    running_changed = Signal(bool)
    status_changed = Signal(str)
    synced = Signal()  # acuse sin contenido, útil también para QA real

    def __init__(self, executable: Path, presence: Callable[[], PresenceDTO], parent=None, *, host=None):
        super().__init__(parent)
        self.executable = executable
        self.presence = presence
        self.host = host
        self._dock_host = host
        self._floating_host = None
        self._display_controller = None
        self._requested_host = None
        self._restart_requested = False
        self.process = QProcess(self)
        self.process.setStandardOutputFile(QProcess.nullDevice())
        self.process.setStandardErrorFile(QProcess.nullDevice())
        self.process.finished.connect(self._finished)
        self.process.errorOccurred.connect(self._process_error)
        self.socket = self._new_socket()
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._tick)
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.timeout.connect(self._timeout)
        self._temp = None
        self._endpoint = None
        self._session = ""
        self._sequence = 0
        self._packet = b""
        self._reply = bytearray()
        self._busy = False
        self._stopping = False
        self._closed = False
        self._started_at = 0.0
        self._protocol = 2  # compatibilidad: v2 solo presencia, nunca gestos
        self._state: AvatarStatus | None = None
        self._state_at = 0.0
        self._result: asyncio.Future | None = None
        self._command: AvatarCommand | None = None
        self._last_gesture_at = -100.0
        self._pending_gesture: tuple[AvatarGesture, float] | None = None
        self._activity = AvatarActivity.IDLE
        self._context_generation = 0
        self._sent_context = 0
        self._context_dirty = False
        self._speech_level = 0.0
        self._speech_dirty = False
        self.gesture_timer = QTimer(self)
        self.gesture_timer.setInterval(50)
        self.gesture_timer.timeout.connect(self._flush_gesture)
        motion.changes().connect(self._motion_changed)

    def _new_socket(self) -> QLocalSocket:
        # Una conexión por paquete también en Qt, no solo en el servidor.
        # La sonda nativa perdió escrituras al reutilizar el socket inmediatamente
        # tras abort(); conexiones nuevas lo evitan sin repetir ningún paquete.
        socket = QLocalSocket(self)
        socket.setReadBufferSize(2048)
        socket.connected.connect(lambda: self._connected() if self.socket is socket else None)
        socket.readyRead.connect(lambda: self._read() if self.socket is socket else None)
        socket.errorOccurred.connect(lambda error: self._socket_error(error) if self.socket is socket else None)
        return socket

    def snapshot(self) -> AvatarStatus | None:
        if self.running and self._protocol >= 3 and time.monotonic() - self._state_at <= 3:
            return self._state
        return None

    async def execute(self, command: AvatarCommand) -> AvatarReceipt:
        self.cancel_automatic()  # la orden del usuario gana al acompañamiento
        if not isinstance(command, AvatarCommand):
            return AvatarReceipt(outcome="rejected")
        if self._protocol < 3 or not self.running or self._stopping or self._closed:
            return AvatarReceipt(outcome="unavailable")
        # Dar salida al heartbeat, sin cola de órdenes ni espera indefinida.
        until = time.monotonic() + .4
        while self._busy and time.monotonic() < until:
            await asyncio.sleep(.01)
        if self._busy:
            return AvatarReceipt(outcome="busy")
        if not self.running or self._stopping or self._closed or self._endpoint is None:
            return AvatarReceipt(outcome="unavailable")
        result = asyncio.get_running_loop().create_future()
        self._result, self._command = result, command
        payload = ({"command": "gesture", "gesture": command.value, "automatic": False}
                   if command.value in AvatarGesture._value2member_map_
                   else {"command": command.value})
        self._send(payload)
        try:
            return await result
        except asyncio.CancelledError:
            # Puede haberse aplicado: no retractación, ni reenvío ni éxito supuesto.
            self._state = None
            self._reset_socket()
            raise

    def play_automatic(self, gesture: AvatarGesture) -> None:
        self.cancel_automatic()
        state = self.snapshot()
        if (not isinstance(gesture, AvatarGesture) or state is None
                or self._stopping or self._closed or self._activity is AvatarActivity.PROCESSING
                or state.paused or state.reduced_motion
                or not state.gestures_enabled or state.gesture is not None
                or time.monotonic() - self._last_gesture_at < 4):
            return
        # Un único gesto del turno visible, no una cola. Esperar el heartbeat
        # no es reenviar: aún no ha salido ningún comando de actuación.
        self._pending_gesture = (gesture, time.monotonic() + 2)
        self.gesture_timer.start()
        self._flush_gesture()

    def cancel_automatic(self) -> None:
        self._pending_gesture = None
        self.gesture_timer.stop()

    def invalidate_context(self) -> None:
        """Retira también la actuación automática enviada, al próximo acuse v4.

        No retracta cuadros ya dibujados. La versión v3 solo retira lo pendiente.
        Jamás incluye un id de sesión de conversación ni texto en el puente.
        """
        self.cancel_automatic()
        self._activity = AvatarActivity.IDLE
        self._speech_level = 0.0
        self._context_generation += 1
        self._context_dirty = True
        if self._protocol >= 4:
            self._tick()

    def set_activity(self, activity: AvatarActivity) -> None:
        if not isinstance(activity, AvatarActivity):
            raise ValueError("actividad de avatar inválida")
        if activity is self._activity:
            return
        self.cancel_automatic()
        self._context_generation += 1
        self._context_dirty = True
        self._activity = activity
        if self._protocol >= 4:
            self._tick()

    def set_speech_level(self, level: float) -> None:
        """v5: amplitude from device-processed PCM; never text or a mood.

        Latest value only. Legacy Players stay usable, without invented lip sync.
        Changed speech flushes after an in-flight receipt, without changing the
        body-acting context: a breath must not cancel an automatic gesture.
        """
        if type(level) not in (int, float) or not math.isfinite(level) or not 0 <= level <= 1:
            raise ValueError("nivel de voz inválido")
        if self._protocol < 5 or self._closed or self._stopping:
            return
        previous = self._speech_level
        self._speech_level = float(level)
        if level != previous:
            self._speech_dirty = True
        if level != 0 or previous != 0:
            self._tick()

    def _flush_gesture(self) -> None:
        pending = self._pending_gesture
        if pending is None:
            return
        gesture, expires = pending
        if time.monotonic() >= expires or self._closed or self._stopping:
            self.cancel_automatic()
            return
        if self._protocol >= 4 and self._context_dirty:
            return  # aún no hay estado del contexto nuevo que pueda vetarlo
        state = self.snapshot()
        if (time.monotonic() >= expires or state is None or self._closed or self._stopping
                or state.paused or state.reduced_motion or motion.reduced_motion()
                or not state.gestures_enabled or state.gesture is not None):
            self.cancel_automatic()
            return
        if self._busy:
            return
        self.cancel_automatic()
        self._last_gesture_at = time.monotonic()
        self._send({"command": "gesture", "gesture": gesture.value, "automatic": True})

    @property
    def running(self) -> bool:
        return self.process.state() != QProcess.ProcessState.NotRunning

    def set_floating(self, enabled: bool) -> None:
        if self._closed or self._floating_host is None:
            return
        desired = self._floating_host if enabled else self._dock_host
        self.set_host(desired)

    def set_host(self, desired) -> None:
        """Switch presentation only after the one owned child has stopped."""
        if self._closed:
            return
        if desired is self.host and not self._stopping:
            if not self.running:
                self.start()
            return
        self._requested_host = desired
        self._restart_requested = True
        self.invalidate_context()
        if self.running:
            self.stop(preserve_restart=True)
        else:
            self._restart_presentation()

    def _restart_presentation(self) -> None:
        if not self._restart_requested or self._closed or self.running:
            return
        self.host = self._requested_host
        self._requested_host = None
        self._restart_requested = False
        self.start()

    def start(self) -> None:
        if self.running or self._closed:
            return
        self._speech_level = 0.0
        self._speech_dirty = False
        self._stopping = False
        self.cancel_automatic()
        self._endpoint = None
        self._session = ""
        self._sequence = 0
        self._state = None
        self._protocol = 2
        self._last_gesture_at = -100.0
        self._started_at = time.monotonic()
        try:
            self._temp = tempfile.TemporaryDirectory(prefix="asuna-avatar-")
        except OSError:
            self.running_changed.emit(False)
            self.status_changed.emit("No se pudo preparar el avatar")
            return
        self.process.setProgram(str(self.executable))
        self.process.setWorkingDirectory(str(self.executable.parent))
        arguments = [
            "--companion", "--bridge-dir", self._temp.name,
            "--parent-pid", str(os.getpid()), "-screen-fullscreen", "0",
            "-screen-width", "480", "-screen-height", "700",
            "-logFile", str(Path(self._temp.name) / "avatar.log"),
        ]
        if self.host is not None:
            arguments.extend(self.host.launch_arguments())
        self.process.setArguments(arguments)
        self.process.start()
        # Windows puede emitir FailedToStart SINCRÓNICAMENTE desde start().
        # No resucitar el estado/timer que ese callback acaba de retirar.
        if self.running:
            self.running_changed.emit(True)
            self.status_changed.emit("Avatar iniciando")
            self.timer.start()

    def _motion_changed(self, _value: bool) -> None:
        if _value:
            self.cancel_automatic()
        self._tick()

    def _tick(self) -> None:
        if not self.running or self._busy or self._stopping or self._closed:
            return
        if self.host is not None:
            try:
                embedded = self.host.attach(int(self.process.processId()))
            except (OSError, RuntimeError):
                embedded = False
            if not embedded and time.monotonic() - self._started_at > 30:
                self.status_changed.emit("No se pudo integrar el avatar")
                self.stop()
                return
        if self._endpoint is None:
            try:
                endpoint = Path(self._temp.name) / "bridge.json"
                for protocol in (5, 4, 3, 2):
                    try:
                        self._endpoint, self._session = read_endpoint(
                            endpoint, int(self.process.processId()), protocol=protocol)
                        self._protocol = protocol
                        break
                    except ValueError:
                        if protocol == 2:
                            raise
            except (OSError, ValueError, TypeError):
                if time.monotonic() - self._started_at > 30:
                    self.status_changed.emit("Avatar no disponible; puedes volver a abrirlo")
                    self.stop()
                return
        try:
            payload = visual_packet(self.presence(), motion.reduced_motion())
        except Exception:  # cosmético; sin texto de excepción, sin bloquear chat
            self.status_changed.emit("Presencia visual no disponible")
            return
        self._send(payload)

    def _send(self, payload: dict) -> None:
        if self._busy or self._endpoint is None:
            return
        self._sequence += 1
        self._sent_context = self._context_generation
        if self._protocol >= 4:
            payload = {**payload, "context": self._sent_context, "activity": self._activity.value}
        if self._protocol >= 5:
            payload = {**payload, "speech_level": self._speech_level}
            self._speech_dirty = False  # captured; later changes remain dirty
        self._packet = (json.dumps({"version": self._protocol, "session": self._session,
            "sequence": self._sequence, "expires_unix_ms": int(time.time()*1000)+2000,
            **payload}, separators=(",", ":")) + "\n").encode("utf-8")
        self._reply.clear()
        self._busy = True
        self.deadline.start(2500)
        self.socket.connectToServer(self._endpoint)

    def _connected(self) -> None:
        self.socket.write(self._packet)

    def _read(self) -> None:
        self._reply.extend(bytes(self.socket.readAll()))
        if len(self._reply) > (1024 if self._protocol >= 3 else 128):
            self._timeout()
        elif b"\n" in self._reply:
            try:
                response = json.loads(self._reply)
                receipt = None
                if self._protocol >= 3:
                    if (type(response) is not dict
                            or set(response) != {"accepted", "sequence", "session", "state"}
                            or type(response["accepted"]) is not bool
                            or type(response["sequence"]) is not int
                            or response["sequence"] != self._sequence
                            or response["session"] != self._session):
                        raise ValueError("acuse de otro comando o inválido")
                    if self._protocol >= 4 and (type(response['state']) is not dict
                                                or 'activity' not in response['state']):
                        raise ValueError("actividad ausente")
                    state = AvatarStatus.model_validate(response["state"])
                    accepted = response["accepted"]
                    if accepted and not self._consistent_result(state):
                        raise ValueError("acuse contradictorio")
                    if self._protocol < 4 or self._sent_context == self._context_generation:
                        self._state, self._state_at = state, time.monotonic()
                        if accepted:
                            self._context_dirty = False
                    else:
                        self._state = None
                    receipt = AvatarReceipt(outcome="applied" if accepted else "rejected", state=state)
                else:
                    accepted = type(response) is dict and set(response) == {"accepted"} and response["accepted"] is True
            except (ValueError, UnicodeError):
                accepted = False
                receipt = None
                self._state = None
            self._reset_socket(receipt)
            if accepted:
                self.status_changed.emit("Avatar conectado")
                self.synced.emit()
            elif receipt is not None:
                self.status_changed.emit("Avatar conectado · orden no aplicada")
            else:
                self.status_changed.emit("Avatar sin sincronizar")
            if accepted and self._protocol >= 4 and (self._context_dirty or self._speech_dirty):
                QTimer.singleShot(0, self._tick)

    def _consistent_result(self, state: AvatarStatus) -> bool:
        if self._command is None:
            return True
        c = self._command
        if c.value in AvatarGesture._value2member_map_:
            return state.gesture is not None and state.gesture.value == c.value
        if c is AvatarCommand.PAUSAR:
            return state.paused and state.gesture is None
        if c is AvatarCommand.REANUDAR:
            return not state.paused
        if c in {AvatarCommand.ACTIVAR, AvatarCommand.DESACTIVAR}:
            return state.gestures_enabled == (c is AvatarCommand.ACTIVAR)
        return True

    def _reset_socket(self, receipt: AvatarReceipt | None = None) -> None:
        self.deadline.stop()
        self._busy = False
        self._packet = b""
        previous = self.socket
        self.socket = self._new_socket()
        previous.abort()
        previous.deleteLater()
        result, self._result, self._command = self._result, None, None
        if result is not None and not result.done():
            result.set_result(receipt or AvatarReceipt(outcome="unknown"))

    def _socket_error(self, _error) -> None:
        if self._busy:
            self._timeout()

    def _timeout(self) -> None:
        self.cancel_automatic()
        self._state = None
        self._reset_socket()
        self.status_changed.emit("Avatar sin conexión local")

    def stop(self, *, preserve_restart: bool = False) -> None:
        if not preserve_restart:
            self._restart_requested = False
            self._requested_host = None
        if self._floating_host is not None:
            self._floating_host.panel.hide()
            self._floating_host.embedded_changed.emit(False)
        if self._display_controller is not None and not preserve_restart:
            self._display_controller.window.hide()
        self.cancel_automatic()
        if not self.running:
            return
        self._stopping = True
        self.timer.stop()
        self._reset_socket()
        self._send({"command": "shutdown"})
        # WM_CLOSE después del acuse; fallback solo contra este QProcess.
        QTimer.singleShot(500, self._terminate_if_stopping)
        QTimer.singleShot(2500, self._kill_if_stopping)

    def _terminate_if_stopping(self) -> None:
        if self._stopping and self.running:
            self.process.terminate()

    def _kill_if_stopping(self) -> None:
        if self._stopping and self.running:
            self.process.kill()

    def _process_error(self, error) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._finished()
            self.status_changed.emit("No se pudo abrir el avatar")

    def _finished(self, *_args) -> None:
        self.cancel_automatic()
        self._state = None
        self.timer.stop()
        self._reset_socket()
        self._endpoint = None
        if self.host is not None:
            self.host.reset()
        if self._temp is not None:
            try:
                self._temp.cleanup()
            except OSError:
                pass  # su directorio efímero, nunca borrar una ruta descubierta
            self._temp = None
        self.running_changed.emit(False)
        self.status_changed.emit("Avatar cerrado")
        if self._restart_requested and not self._closed:
            QTimer.singleShot(0, self._restart_presentation)

    async def aclose(self) -> None:
        self._closed = True
        if self._display_controller is not None:
            self._display_controller.close()
        self.stop()
        until = time.monotonic() + 3
        while self.running and time.monotonic() < until:
            await asyncio.sleep(.05)
        if self.running:
            self.process.kill()
            until = time.monotonic() + 1
            while self.running and time.monotonic() < until:
                await asyncio.sleep(.05)
            if self.running:
                raise RuntimeError("avatar no terminó dentro del límite")


def attach_avatar(window, facade, *, executable: Path | None = None,
                  display_settings=None, screen_source=None):
    """Consumidor productivo; solo se llama tras el boot/mutex y fuera del Gate."""
    path = executable if executable is not None else configured_avatar()
    window.avatar_action.setEnabled(path is not None)
    if path is None:
        window.avatar_action.setText("Avatar no configurado")
        return None
    host = getattr(window, 'avatar_host', None)
    if host is not None and not host.supported():
        host = None
    companion = AvatarCompanion(path, facade.get_presence, window, host=host)
    facade.bind_avatar(companion)
    window.conversation.avatar_gesture_requested.connect(companion.play_automatic)
    window.conversation.avatar_context_changed.connect(companion.invalidate_context)
    window.conversation.avatar_activity_requested.connect(companion.set_activity)
    if host is not None:
        host.embedded_changed.connect(facade.set_avatar_integrated)
    def visibility_requested(value):
        if value:
            if companion._display_controller is not None:
                companion._display_controller.prepare_start()
            companion.start()
        else:
            companion.stop()
    window.avatar_action.toggled.connect(visibility_requested)
    def update_checked(value):
        from PySide6.QtCore import QSignalBlocker
        # Reflejar un proceso terminado NO es otra intención del usuario de ocultar.
        blocker = QSignalBlocker(window.avatar_action)
        window.avatar_action.setChecked(value)
    companion.running_changed.connect(update_checked)
    companion.status_changed.connect(window.avatar_action.setToolTip)
    from asuna.interfaces.desktop.floating_avatar import FloatingAvatarHost, supports_floating
    action = getattr(window, 'companion_action', None)
    if action is not None and FloatingAvatarHost.supported() and supports_floating(path):
        floating = FloatingAvatarHost(screen_source=screen_source,
            preferred_target=lambda:(companion._display_controller.target
                if companion._display_controller is not None else 'auto-arzopa'))
        companion._floating_host = floating
        action.setEnabled(True)
        panel = floating.panel
        panel.dock.connect(lambda: action.setChecked(False))
        panel.dismiss.connect(companion.stop)
        def show_chat():
            window.showNormal(); window._on_area('conversacion')
            window.raise_(); window.activateWindow()
        def change_mode(value):
            if value and companion._display_controller is not None:
                companion._display_controller.leave_for_other_mode()
            if not value:
                show_chat()
            companion.set_floating(value)
        action.toggled.connect(change_mode)
        panel.open_chat.connect(show_chat)
        window.conversation.companion_snapshot.connect(panel.render)
        floating.embedded_changed.connect(window.conversation.set_companion_visible)
        floating.embedded_changed.connect(facade.set_avatar_integrated)
    from asuna.interfaces.desktop.dedicated_display import DisplayController, supports_dedicated
    display_action = getattr(window, 'display_action', None)
    if display_action is not None and host is not None and supports_dedicated(path):
        display = DisplayController(window, companion, settings=display_settings, source=screen_source)
        companion._display_controller = display
        display.window.host.embedded_changed.connect(facade.set_avatar_integrated)
        display_action.setEnabled(True)
        display_action.triggered.connect(display.open_settings)
        display.prepare_start()
    companion.start()
    return companion
