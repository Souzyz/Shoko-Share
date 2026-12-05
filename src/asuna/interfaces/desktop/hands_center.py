"""Espacio nativo de Manos: preparar tareas y consultar el diario existente."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, Signal, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton, QScrollArea,
    QSplitter, QTabWidget, QVBoxLayout, QWidget, QApplication,
)

from asuna.interfaces.desktop.hands import HandsPanel, _button, _label
from asuna.interfaces.desktop.theme import prepare_document_dialog
from asuna.interfaces.presentation.hands_dtos import HandsTaskDTO


class HandsCenter(QDialog):
    """Las selecciones solo consultan; preparar una tarea lleva al chat, sin ejecutarla."""

    select_task = Signal(str)
    task_command = Signal(str, object)
    draft_requested = Signal(str)
    refresh_requested = Signal()
    popup_connection_requested = Signal(object)

    def __init__(self, parent=None, *, hotkey_label="Ctrl+Alt+Fin"):
        super().__init__(parent)
        self.setWindowTitle("Manos de Shoko")
        self.setAccessibleName("Manos de Shoko: tareas y actividad")
        self.setProperty("handsCenter", True)
        prepare_document_dialog(self)
        self.resize(940, 650)
        self.setMinimumSize(680, 480)
        self._selected: str | None = None
        self._dto: HandsTaskDTO | None = None
        self._picker = None
        self._inventory: tuple = ()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)
        header = QHBoxLayout()
        heading = QVBoxLayout()
        heading.addWidget(_label("Manos", "display"))
        heading.addWidget(_label("Tu PC, una tarea a la vez.", "contextLine"))
        header.addLayout(heading, 1)
        self.refresh_button = _button("Actualizar", "ghost", "Actualizar actividad de Manos")
        self.refresh_button.clicked.connect(self.refresh_requested.emit)
        header.addWidget(self.refresh_button)
        layout.addLayout(header)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("handsTabs")
        self.tabs.setAccessibleName("Preparar una tarea o consultar actividad")
        layout.addWidget(self.tabs, 1)
        self._build_new()
        self._build_activity(hotkey_label)
        self._build_browser()
        self.notice = _label("", "handsFeedback")
        self.notice.hide()
        layout.addWidget(self.notice)
        footer = QHBoxLayout()
        footer.addWidget(_label("Cada tarea mantiene su botón Detener mientras trabaja.", "meta"), 1)
        close = _button("Cerrar", "ghost", "Cerrar Manos sin detener una tarea")
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        layout.addLayout(footer)

    def _build_new(self):
        page = QWidget()
        form = QVBoxLayout(page)
        form.setContentsMargins(16, 18, 16, 16)
        form.setSpacing(12)
        form.addWidget(_label("¿Qué necesitas hacer?", "handsTitle"))
        form.addWidget(_label("Prepara la petición aquí. Shoko te mostrará el plan en el chat antes de empezar.", "body"))
        self.kind = QComboBox()
        self.kind.setAccessibleName("Tipo de tarea de Manos")
        for title, template in (
            ("Una tarea a mi manera", ""),
            ("Usar el navegador", "Abre mi navegador"),
            ("Abrir la calculadora", "Abre la calculadora"),
            ("Organizar una carpeta", 'Organiza los archivos de "{folder}"'),
            ("Ejecutar las pruebas de un proyecto", 'Corre las pruebas en "{folder}"'),
            ("Levantar una aplicación", 'Levanta la app de "{folder}" y comprueba que funciona'),
            ("Investigar y corregir un error", 'En el proyecto "{folder}" investiga por qué fallan las pruebas y arréglalo'),
            ("Abrir Spotify", "Abre Spotify"),
            ("Mirar una ventana de mi pantalla", "Mira mi pantalla"),
            ("Leer mi pestaña conectada", "Lee mi pestaña conectada"),
        ):
            self.kind.addItem(title, template)
        form.addWidget(self.kind)
        self.folder_row = QWidget()
        row = QHBoxLayout(self.folder_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.folder = QLineEdit()
        self.folder.setPlaceholderText("Carpeta o proyecto donde puede trabajar")
        self.folder.setAccessibleName("Carpeta elegida para esta tarea")
        self.choose = _button("Elegir carpeta…", "ghost", "Elegir la carpeta de trabajo")
        self.choose.clicked.connect(self._choose_folder)
        row.addWidget(self.folder, 1)
        row.addWidget(self.choose)
        form.addWidget(self.folder_row)
        self.request = QPlainTextEdit()
        self.request.setObjectName("handsRequest")
        self.request.setAccessibleName("Petición para Shoko")
        self.request.setPlaceholderText("Por ejemplo: abre el navegador y busca documentación de Python…")
        form.addWidget(self.request, 1)
        self.prepare = _button("Preparar en el chat", "primary", "Llevar esta petición al chat para revisarla")
        self.prepare.clicked.connect(self._prepare)
        actions = QHBoxLayout()
        actions.addStretch(1)
        actions.addWidget(self.prepare)
        form.addLayout(actions)
        self.kind.currentIndexChanged.connect(self._template)
        self.folder.textChanged.connect(self._template)
        self.request.textChanged.connect(lambda: self.prepare.setEnabled(bool(self.request.toPlainText().strip())))
        self._template()
        self.tabs.addTab(page, "Nueva tarea")

    def _template(self, *_):
        template = self.kind.currentData() or ""
        has_folder = "{folder}" in template
        self.folder_row.setVisible(has_folder)
        if template:
            self.request.setPlainText(template.format(folder=self.folder.text().strip() or "elige una carpeta"))
        self.prepare.setEnabled(bool(self.request.toPlainText().strip()))

    def _build_browser(self):
        page = QWidget()
        body = QVBoxLayout(page)
        body.setContentsMargins(20, 20, 20, 20)
        body.setSpacing(16)
        body.addWidget(_label("Tu navegador, con Shoko", "handsTitle"))
        body.addWidget(_label("Conecta una pestaña de Opera, Edge o Chrome y pide la tarea desde el chat. "
                              "Tus sesiones siguen en tu navegador.", "body"))
        self.browser_status = _label("Comprobando conexión…", "contextLine")
        self.browser_status.setAccessibleName("Estado de la conexión del navegador")
        self.browser_status.setTextFormat(Qt.TextFormat.PlainText)
        body.addWidget(self.browser_status)
        body.addWidget(_label("La primera vez", "handsTitle"))
        for line in (
            "1. Abre las extensiones de tu navegador y activa «Modo de desarrollador».",
            "2. Pulsa «Cargar descomprimida» y elige la carpeta de abajo.",
            "3. En una página web, abre «Manos de Shoko» y pulsa «Conectar esta pestaña».",
        ):
            body.addWidget(_label(line, "body"))
        folder = str(Path(__file__).resolve().parents[4] / "integrations" / "shoko_browser")
        self.browser_folder = QLineEdit(folder)
        self.browser_folder.setReadOnly(True)
        self.browser_folder.setAccessibleName("Carpeta de la extensión Manos de Shoko")
        body.addWidget(self.browser_folder)
        row = QHBoxLayout()
        copy = _button("Copiar carpeta", "ghost", "Copiar la ubicación para cargar la extensión")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(folder))
        folder_button = _button("Abrir carpeta", "ghost", "Ver la carpeta de la extensión")
        folder_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(folder)))
        refresh = _button("Comprobar conexión", "primary", "Consultar si una pestaña está conectada")
        refresh.clicked.connect(self.refresh_requested.emit)
        row.addWidget(copy); row.addWidget(folder_button); row.addStretch(1); row.addWidget(refresh)
        body.addLayout(row)
        body.addWidget(_label("Después: «Lee mi pestaña» o «Abre wikipedia.org». Puedes desconectar "
                              "desde la extensión. Al terminar una tarea, Shoko suelta el control.", "meta"))
        body.addWidget(_label("Ventanas que abra una página", "handsTitle"))
        body.addWidget(_label("Prepara esta conexión para que Shoko pueda seguir una tarea cuando una web abra otra ventana. "
                              "La conexión se comprobará con tus pestañas al iniciar la tarea.", "body"))
        self.popup_browser = QComboBox()
        self.popup_browser.setAccessibleName("Navegador para conectar ventanas nuevas")
        for label, key in (("Opera GX", "opera_gx"), ("Chrome", "chrome"), ("Edge", "edge")):
            self.popup_browser.addItem(label, key)
        body.addWidget(self.popup_browser)
        self.popup_address = QLineEdit("opera://inspect/#remote-debugging")
        self.popup_address.setReadOnly(True)
        self.popup_address.setAccessibleName("Dirección de la conexión del navegador")
        body.addWidget(self.popup_address)
        self.popup_browser.currentIndexChanged.connect(lambda _: self.popup_address.setText(
            {"opera_gx": "opera", "chrome": "chrome", "edge": "edge"}[self.popup_browser.currentData()] + "://inspect/#remote-debugging"))
        body.addWidget(_label("Abre esta dirección en ese navegador y activa «Allow remote debugging for this browser instance». "
                              "Si el navegador pide permitir la conexión, decide allí. Después guarda la conexión aquí. "
                              "Si esa opción no aparece, esta versión del navegador no ofrece esta preparación.", "body"))
        connection_row = QHBoxLayout()
        copy_address = _button("Copiar dirección", "ghost", "Copiar la dirección de preparación")
        copy_address.clicked.connect(lambda: QApplication.clipboard().setText(self.popup_address.text()))
        self.popup_save = _button("Guardar conexión", "primary", "Guardar la conexión local para las ventanas nuevas")
        self.popup_save.clicked.connect(lambda: self.popup_connection_requested.emit(self.popup_browser.currentData()))
        self.popup_forget = _button("Desconectar ventanas", "ghost", "Dejar de conectar ventanas nuevas")
        self.popup_forget.clicked.connect(lambda: self.popup_connection_requested.emit(None))
        connection_row.addWidget(copy_address); connection_row.addWidget(self.popup_save); connection_row.addWidget(self.popup_forget)
        body.addLayout(connection_row)
        self.popup_status = _label("Ventanas nuevas: sin preparar", "contextLine")
        self.popup_status.setAccessibleName("Estado de la conexión de ventanas nuevas")
        body.addWidget(self.popup_status)
        body.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(page)
        self.tabs.addTab(scroll, "Navegador")

    def show_browser_status(self, state):
        self.browser_status.setText({
            "connected": "Pestaña conectada · lista para una tarea en el chat",
            "disconnected": "Falta conectar una pestaña desde la extensión",
            "dedicated": "Modo actual: navegador independiente de Shoko",
            "unavailable": "La conexión del navegador no está disponible",
        }.get(state, "No pude comprobar la conexión. Vuelve a intentarlo."))

    def show_popup_connection(self, info):
        state = info.get("state")
        self.popup_status.setText({
            "prepared": "Conexión guardada · se comprobará al iniciar la tarea",
            "not_configured": "Ventanas nuevas: sin preparar",
            "needs_setup": "Abre el navegador y revisa la opción de conexión",
            "unavailable": "Esta preparación corresponde al modo de navegador personal",
        }.get(state, "No pude comprobar la preparación de ventanas"))
        index = self.popup_browser.findData(info.get("browser"))
        if index >= 0:
            self.popup_browser.setCurrentIndex(index)
        self.popup_forget.setEnabled(state in ("prepared", "needs_setup"))
        self.popup_save.setEnabled(state != "unavailable")

    def _choose_folder(self):
        if self._picker is not None:
            self._picker.raise_()
            return
        picker = QFileDialog(self, "Elegir carpeta de trabajo")
        prepare_document_dialog(picker)
        picker.setFileMode(QFileDialog.FileMode.Directory)
        picker.setOption(QFileDialog.Option.ShowDirsOnly, True)
        if self.folder.text().strip():
            picker.setDirectory(self.folder.text().strip())
        picker.fileSelected.connect(self.folder.setText)
        self._picker = picker
        def finished(_):
            self._picker = None
            picker.deleteLater()
        picker.finished.connect(finished)
        picker.open()

    def _prepare(self):
        if "{folder}" in (self.kind.currentData() or "") and not self.folder.text().strip():
            self.show_notice("Elige primero la carpeta o el proyecto.")
            self.folder.setFocus()
            return
        text = self.request.toPlainText().strip()
        if text:
            self.draft_requested.emit(text)

    def _build_activity(self, hotkey):
        page = QWidget()
        body = QVBoxLayout(page)
        body.setContentsMargins(0, 12, 0, 0)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setObjectName("handsActivitySplit")
        self.splitter.setHandleWidth(8)
        self.items = QListWidget()
        self.items.setObjectName("handsHistory")
        self.items.setAccessibleName("Últimas treinta tareas de Manos")
        self.items.setWordWrap(True)
        self.items.setMinimumWidth(200)
        self.items.setMaximumWidth(320)
        self.items.currentItemChanged.connect(self._select)
        self.splitter.addWidget(self.items)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        detail = QWidget()
        column = QVBoxLayout(detail)
        column.setContentsMargins(12, 0, 0, 0)
        column.setSpacing(12)
        self.empty = _label("Todavía no hay tareas.\nPrepara la primera en «Nueva tarea».", "emptyBody")
        column.addWidget(self.empty)
        self.panel = HandsPanel(hotkey, detail)
        self.panel.command.connect(lambda command: self.task_command.emit(command, self._dto))
        column.addWidget(self.panel)
        self.scope = QPlainTextEdit()
        self.scope.setObjectName("handsContext")
        self.scope.setReadOnly(True)
        self.scope.setAccessibleName("Petición original y alcance de la tarea seleccionada")
        self.scope.setMaximumHeight(145)
        self.scope.hide()
        column.addWidget(self.scope)
        column.addStretch(1)
        scroll.setWidget(detail)
        self.splitter.addWidget(scroll)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([235, 620])
        body.addWidget(self.splitter, 1)
        self.tabs.addTab(page, "Actividad")

    def show_notice(self, text: str):
        self.notice.setText(text)
        self.notice.setVisible(bool(text))

    def show_history(self, tasks: tuple[HandsTaskDTO, ...]):
        inventory = tuple((d.tarea_id, d.estado, d.titulo, d.inicio, d.fin, d.servicios) for d in tasks)
        if inventory == self._inventory:
            return
        self._inventory = inventory
        selected = self._selected
        self.items.blockSignals(True)
        self.items.clear()
        for dto in tasks:
            moment = dto.fin or dto.inicio
            try:
                when = datetime.fromisoformat(moment).astimezone().strftime("%d %b · %H:%M") if moment else ""
            except ValueError:
                when = ""
            text = f"{dto.titulo or 'Tarea en la PC'}\n{dto.estado_visible}"
            if dto.servicios:
                text += " · servidor activo"
            if when:
                text += f"\n{when}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, dto.tarea_id)
            item.setToolTip(dto.titulo)
            self.items.addItem(item)
            if dto.tarea_id == selected:
                self.items.setCurrentItem(item)
        self.items.blockSignals(False)
        if self.items.currentItem() is None and self.items.count():
            self.items.setCurrentRow(0)
        elif self.items.currentItem() is not None:
            self.select_task.emit(self.items.currentItem().data(Qt.ItemDataRole.UserRole))
        if not tasks:
            self._selected = None
            self._dto = None
            self.panel.render(None)
            self.scope.hide()
            self.empty.setText("Todavía no hay tareas.\nPrepara la primera en «Nueva tarea».")
            self.empty.show()

    def _select(self, current, _previous):
        if current is None:
            return
        self._selected = current.data(Qt.ItemDataRole.UserRole)
        self._dto = None
        self.panel.render(None)
        self.scope.hide()
        self.empty.setText("Cargando tarea…")
        self.empty.show()
        self.select_task.emit(self._selected)

    def show_task(self, dto: HandsTaskDTO | None):
        if dto is None or dto.tarea_id != self._selected:
            return
        self._dto = dto
        self.empty.hide()
        self.panel.render(dto)
        self.panel.browse.hide()
        self.panel.dismiss.hide()
        self.scope.setPlainText("\n\n".join(filter(None, (
            dto.objetivo, "\n".join(f"Carpeta: {p}" for p in dto.carpetas),
            "\n".join(f"{i}. {line}" for i, line in enumerate(dto.plan, 1)),
        ))))
        self.scope.setVisible(bool(self.scope.toPlainText()) and dto.estado != "proposed")

    def done(self, result):
        if self._picker is not None:
            self._picker.reject()
        super().done(result)
