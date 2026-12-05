"""Apply changes from the personal checkout through the normal shutdown path."""
from __future__ import annotations

import ast
import asyncio
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path


def source_revision(root: Path) -> dict[str, tuple[int, int]]:
    paths = [p for p in (root / "src" / "asuna").rglob("*")
             if p.is_file() and "__pycache__" not in p.parts]
    paths.extend(p for p in (root / "packaging").glob("*.pyw") if p.is_file())
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size) for p in paths}


@dataclass
class SourceUpdate:
    root: Path
    revision: dict = field(default_factory=dict)
    requested: bool = False
    session: str | None = None

    def __post_init__(self):
        self.revision = source_revision(self.root)

    def validate(self, revision: dict) -> None:
        for name in revision:
            if revision.get(name) != self.revision.get(name) and Path(name).suffix in (".py", ".pyw"):
                ast.parse((self.root / name).read_bytes(), filename=name)
        if source_revision(self.root) != revision:
            raise RuntimeError("Source is still changing")

    def preflight(self) -> None:
        # A fresh interpreter catches broken imports before the living app closes.
        check = subprocess.run([sys.executable, "-B", "-c",
            "import sys; sys.path.insert(0, 'src'); "
            "import asuna; from pathlib import Path; assert Path(asuna.__file__).resolve().is_relative_to(Path.cwd() / 'src'); "
            "import asuna.interfaces.desktop.app; import asuna.interfaces.desktop.updates"],
            cwd=self.root, capture_output=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if check.returncode:
            raise RuntimeError("Updated application imports failed")


def idle_reason(state, view) -> str:
    if state.get("cerrando"):
        return "Shoko ya se está cerrando."
    if view.input_text().strip():
        return "Envía o guarda tu borrador antes de aplicar las mejoras."
    conversation = state.get("conversation")
    if conversation is None:
        return "Espera a que termine de abrir el chat."
    snap = conversation.current_snapshot()
    if (snap.pensando or snap.confirmando or snap.creando or snap.eliminando or snap.document_busy
            or snap.estado.value in ("initializing", "loading_session", "closing", "closed")):
        return "Espera a que termine la operación del chat."
    if snap.confirmacion is not None:
        return "Resuelve la confirmación del chat antes de aplicar las mejoras."
    voice = state.get("voice")
    if voice is not None and any(getattr(voice, name, False) for name in
                                ("_recording", "_transcribing", "_playing")):
        return "Termina el dictado o detén la voz antes de aplicar las mejoras."
    if voice is not None and any(not task.done() for task in getattr(voice, "_tasks", ())):
        return "Espera a que termine la voz antes de aplicar las mejoras."
    return ""


class UpdateController:
    def __init__(self, window, state, update, facade, spawn, close):
        from PySide6.QtCore import QTimer
        from PySide6.QtGui import QAction, QKeySequence
        from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton

        self.window, self.state, self.update = window, state, update
        self.facade, self.spawn, self.close = facade, spawn, close
        self._busy = False
        self._closed = False
        self._candidate = None
        self.banner = QFrame(window)
        self.banner.setObjectName("card")
        layout = QHBoxLayout(self.banner)
        layout.setContentsMargins(16, 10, 16, 10)
        self.label = QLabel("Hay mejoras listas para Shoko.")
        self.label.setWordWrap(True)
        layout.addWidget(self.label, 1)
        self.button = QPushButton("Aplicar y volver al chat")
        self.button.setObjectName("primary")
        self.button.setAccessibleName("Aplicar mejoras y volver al mismo chat")
        layout.addWidget(self.button)
        window.layout().insertWidget(0, self.banner)
        self.banner.hide()
        self.action = QAction("Aplicar mejoras y volver al chat", window)
        self.action.setShortcut(QKeySequence("Ctrl+Shift+U"))
        self.action.setToolTip("Carga los cambios locales de Shoko cuando no haya tareas en curso.")
        window.addAction(self.action)
        window.update_action = self.action
        self.action.triggered.connect(self.request)
        self.button.clicked.connect(self.request)
        self.timer = QTimer(window)
        self.timer.setInterval(30000)
        self.timer.timeout.connect(lambda: self.spawn(self.check()))
        self.timer.start()

    async def check(self):
        if self._busy or self._closed:
            return
        self._busy = True
        try:
            revision = await asyncio.to_thread(source_revision, self.update.root)
            if revision != self.update.revision and revision == self._candidate:
                self.label.setText("Hay mejoras listas para Shoko. Tu historial se conserva.")
                self.banner.show()
            elif revision == self.update.revision:
                self.banner.hide()
            self._candidate = revision
        except OSError:
            self._candidate = None
        finally:
            self._busy = False

    def request(self):
        if not self._busy and not self._closed:
            self._busy = True
            self.spawn(self.apply())

    async def apply(self):
        from PySide6.QtWidgets import QApplication
        self.button.setEnabled(False)
        self.action.setEnabled(False)
        self.banner.show()
        try:
            if self._closed:
                return
            if QApplication.activeModalWidget() is not None:
                self.label.setText("Termina el diálogo abierto antes de aplicar las mejoras.")
                return
            reason = idle_reason(self.state, self.window.conversation)
            if reason:
                self.label.setText(reason)
                return
            self.label.setText("Comprobando las mejoras…")
            revision = await asyncio.to_thread(source_revision, self.update.root)
            await asyncio.sleep(1)
            await asyncio.to_thread(self.update.validate, revision)
            await asyncio.to_thread(self.update.preflight)
            await asyncio.to_thread(self.update.validate, revision)
            # Recheck after yielding: a new turn or task may have started.
            if not await self.facade.hands_ready_for_update():
                self.label.setText("Termina o detén la tarea de Manos antes de aplicar las mejoras.")
                return
            reason = idle_reason(self.state, self.window.conversation)
            if reason:
                self.label.setText(reason)
                return
            self.update.session = self.state["conversation"].current_snapshot().session_activa
            self.update.requested = True
            self.label.setText("Aplicando mejoras. Vuelvo al mismo chat…")
            self.close()
        except (OSError, SyntaxError, RuntimeError, subprocess.TimeoutExpired):
            self.label.setText("Los cambios aún no están listos. Conservé tu sesión; prueba de nuevo al terminar la edición.")
        finally:
            self._busy = False
            if not self.update.requested:
                self.button.setEnabled(True)
                self.action.setEnabled(True)

    async def aclose(self):
        self._closed = True
        self.timer.stop()
