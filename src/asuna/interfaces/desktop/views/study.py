"""Study desk: metadata first, page text on demand, no service or file reads."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QInputDialog, QLabel, QMessageBox,
    QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)


class StudyDesk(QWidget):
    visibility_changed = Signal(bool)
    close_requested = Signal()
    create_requested = Signal(str)
    space_requested = Signal(object)
    add_requested = Signal(str)
    remove_requested = Signal(str)
    page_requested = Signal(str, int)
    question_requested = Signal(str, str, int)
    cancel_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('studyDesk')
        self.setMinimumWidth(320)
        self._documents = ()
        self._page = None
        self._ready = False
        self._busy = False
        self._dialogs = []
        self._interaction_revision = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        heading = QHBoxLayout()
        title = QLabel('Mesa de estudio')
        title.setObjectName('surfaceTitle')
        heading.addWidget(title, 1)
        self.back = self._button('Volver', 'Volver a la conversación')
        self.back.clicked.connect(self.close_requested.emit)
        heading.addWidget(self.back)
        layout.addLayout(heading)
        self.spaces = QComboBox()
        self.spaces.setObjectName('studyChoice')
        self.spaces.setAccessibleName('Materia de esta conversación')
        self.spaces.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.spaces.setMinimumContentsLength(12)
        space_row = QHBoxLayout()
        space_row.addWidget(self.spaces, 1)
        self.new = self._button('+ Materia', 'Crear una materia')
        self.new.clicked.connect(self._create)
        space_row.addWidget(self.new)
        layout.addLayout(space_row)
        self.spaces.activated.connect(lambda index: self.space_requested.emit(self.spaces.itemData(index)))
        self.documents = QComboBox()
        self.documents.setObjectName('studyChoice')
        self.documents.setAccessibleName('Documento a consultar')
        self.documents.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.documents.setMinimumContentsLength(12)
        self.documents.activated.connect(self._choose_document)
        layout.addWidget(self.documents)
        document_actions = QHBoxLayout()
        self.add = self._button('+ PDF', 'Añadir PDF a la materia')
        self.add.clicked.connect(self._add)
        self.remove = self._button('Quitar', 'Quitar el documento de la materia')
        self.remove.clicked.connect(self._remove)
        self.cancel = self._button('Cancelar', 'Cancelar la carga de documentos')
        self.cancel.clicked.connect(self.cancel_requested.emit)
        self.cancel.hide()
        document_actions.addWidget(self.add)
        document_actions.addWidget(self.remove)
        document_actions.addStretch(1)
        document_actions.addWidget(self.cancel)
        layout.addLayout(document_actions)
        page_row = QHBoxLayout()
        self.previous = self._button('‹', 'Página anterior')
        self.next = self._button('›', 'Página siguiente')
        self.number = QSpinBox()
        self.number.setObjectName('chatInput')
        self.number.setAccessibleName('Número de página del PDF')
        self.number.setKeyboardTracking(False)
        self.number.setRange(1, 1)
        self.total = QLabel('Sin documento')
        self.total.setObjectName('meta')
        self.previous.clicked.connect(lambda: self.number.setValue(self.number.value() - 1))
        self.next.clicked.connect(lambda: self.number.setValue(self.number.value() + 1))
        self.number.valueChanged.connect(self._request_page)
        page_row.addWidget(QLabel('Página'))
        page_row.addWidget(self.number)
        page_row.addWidget(self.total, 1)
        page_row.addWidget(self.previous)
        page_row.addWidget(self.next)
        layout.addLayout(page_row)
        self.notice = QLabel('Elige o crea una materia para reunir sus PDFs.')
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setObjectName('meta')
        layout.addWidget(self.notice)
        self.source = QPlainTextEdit()
        self.source.setObjectName('studySource')
        self.source.setReadOnly(True)
        self.source.setAccessibleName('Texto extraído de la página seleccionada')
        self.source.setPlaceholderText('El contenido de la página aparecerá aquí.')
        layout.addWidget(self.source, 1)
        task_row = QHBoxLayout()
        task_row.setSpacing(6)
        self.tasks = []
        for kind, label in (('explain', 'Explicar'), ('notes', 'Apuntes'), ('practice', 'Práctica'), ('review', 'Repaso')):
            button = self._button(label, f'{label} sobre la página seleccionada')
            button.clicked.connect(lambda checked=False, task=kind: self._ask(task))
            task_row.addWidget(button)
            self.tasks.append(button)
        layout.addLayout(task_row)
        self.set_state(ready=False, busy=False)

    @staticmethod
    def _button(text, accessible):
        button = QPushButton(text)
        button.setObjectName('studyButton')
        button.setMinimumHeight(34)
        button.setAccessibleName(accessible)
        button.setAutoDefault(False)
        return button

    def _create(self):
        dialog = QInputDialog(self)
        dialog.setWindowTitle('Nueva materia')
        dialog.setLabelText('Nombre de la materia:')
        dialog.setOkButtonText('Crear')
        dialog.setCancelButtonText('Cancelar')
        dialog.resize(430, 150)
        revision = self._interaction_revision
        dialog.textValueSelected.connect(lambda name: self.create_requested.emit(name.strip())
            if name.strip() and revision == self._interaction_revision else None)
        self._open_dialog(dialog)

    def _open_dialog(self, dialog):
        from asuna.interfaces.desktop.theme import prepare_document_dialog
        prepare_document_dialog(dialog)
        self._dialogs.append(dialog)
        def finished(*_):
            if dialog in self._dialogs:
                self._dialogs.remove(dialog)
            dialog.setParent(None)
            dialog.deleteLater()
        dialog.finished.connect(finished)
        dialog.open()

    def _add(self):
        picker = QFileDialog(self, 'Añadir PDF a la materia')
        picker.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        picker.setFileMode(QFileDialog.FileMode.ExistingFile)
        picker.setNameFilter('Documentos PDF (*.pdf)')
        picker.setLabelText(QFileDialog.DialogLabel.Accept, 'Abrir')
        picker.setLabelText(QFileDialog.DialogLabel.Reject, 'Cancelar')
        picker.setLabelText(QFileDialog.DialogLabel.LookIn, 'Carpeta:')
        picker.setLabelText(QFileDialog.DialogLabel.FileName, 'Archivo:')
        picker.setLabelText(QFileDialog.DialogLabel.FileType, 'Tipo:')
        revision = self._interaction_revision
        picker.fileSelected.connect(lambda path: self.add_requested.emit(path)
            if revision == self._interaction_revision else None)
        self._open_dialog(picker)

    def _remove(self):
        document_id = self.documents.currentData()
        if not document_id:
            return
        question = QMessageBox(self)
        question.setWindowTitle('Quitar documento')
        question.setTextFormat(Qt.TextFormat.PlainText)
        question.setText('¿Quitar este documento de la materia? Las conversaciones anteriores se conservan.')
        question.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        question.button(QMessageBox.StandardButton.Yes).setText('Quitar')
        question.button(QMessageBox.StandardButton.No).setText('Conservar')
        question.setDefaultButton(QMessageBox.StandardButton.No)
        revision = self._interaction_revision
        question.finished.connect(lambda result: self.remove_requested.emit(document_id)
            if result == QMessageBox.StandardButton.Yes and revision == self._interaction_revision else None)
        self._open_dialog(question)

    def render_inventory(self, spaces, current_space, documents):
        selected_id = self.documents.currentData()
        self.spaces.blockSignals(True)
        self.spaces.clear()
        self.spaces.addItem('Sin materia · PDF de este chat', None)
        for space in spaces:
            self.spaces.addItem(space.name, space.id)
        self.spaces.setCurrentIndex(max(0, self.spaces.findData(current_space.id if current_space else None)))
        self.spaces.blockSignals(False)
        self.documents.blockSignals(True)
        self.documents.clear()
        self._documents = documents
        for document in documents:
            self.documents.addItem(document.name, document.id)
        self.documents.setCurrentIndex(max(0, self.documents.findData(selected_id)))
        self.documents.setToolTip(self.documents.currentText())
        self.documents.blockSignals(False)
        self._choose_document(self.documents.currentIndex())
        self.set_state(ready=self._ready, busy=self._busy)

    def _choose_document(self, index):
        self._page = None
        self.source.clear()
        document = self._documents[index] if 0 <= index < len(self._documents) else None
        self.number.blockSignals(True)
        self.number.setRange(1, document.pages if document else 1)
        self.number.setValue(1)
        self.number.blockSignals(False)
        self.total.setText(f'de {document.pages}' if document else 'Sin documento')
        self.documents.setToolTip(document.name if document else '')
        self._request_page()
        self.set_state(ready=self._ready, busy=self._busy)

    def _request_page(self):
        self._page = None
        self.source.clear()
        document_id = self.documents.currentData()
        self.set_state(ready=self._ready, busy=self._busy)
        if document_id:
            self.notice.setText('Leyendo página…')
            self.page_requested.emit(document_id, self.number.value())

    def render_page(self, page):
        if page.document_id != self.documents.currentData() or page.page != self.number.value():
            return
        self._page = page
        self.source.setPlainText(page.text)
        labels = {'text': 'Texto extraído del PDF. La vista conserva el contenido, no su diseño.',
                  'ocr': 'Texto reconocido por OCR. Revisa nombres, cifras y fórmulas: puede contener errores.',
                  'unreadable': 'No se pudo leer esta página. No se usará como fuente para una respuesta.'}
        self.notice.setText(labels[page.method])
        self.set_state(ready=self._ready, busy=self._busy)

    def set_state(self, *, ready, busy):
        self._ready, self._busy = ready, busy
        writable = ready and not busy
        self.new.setEnabled(writable)
        self.spaces.setEnabled(writable)
        self.add.setEnabled(writable and self.spaces.currentData() is not None)
        self.remove.setEnabled(writable and self.documents.currentData() is not None)
        self.cancel.setVisible(busy)
        self.documents.setEnabled(not busy and bool(self._documents))
        self.number.setEnabled(not busy and bool(self._documents))
        self.previous.setEnabled(not busy and self.number.value() > 1)
        self.next.setEnabled(not busy and self.number.value() < self.number.maximum())
        for button in self.tasks:
            button.setEnabled(writable and self._page is not None and bool(self._page.text.strip()))

    def _ask(self, kind):
        if self._ready and not self._busy and self._page is not None and self._page.text.strip():
            self.question_requested.emit(kind, self._page.document_id, self._page.page)

    def clear_private(self):
        self._interaction_revision += 1
        for dialog in list(self._dialogs):
            dialog.reject()
        self._page = None
        self._documents = ()
        self.source.clear()
        self.spaces.clear()
        self.documents.clear()
        self.notice.setText('Elige o crea una materia para reunir sus PDFs.')
        self.total.setText('Sin documento')
        self.set_state(ready=False, busy=False)

    def showEvent(self, event):
        super().showEvent(event)
        self.visibility_changed.emit(True)

    def hideEvent(self, event):
        self.clear_private()
        self.visibility_changed.emit(False)
        super().hideEvent(event)
