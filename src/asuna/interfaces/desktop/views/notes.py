"""Review the exact note before selecting a local folder or publishing to Notion."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QVBoxLayout,
)


class NotesDialog(QDialog):
    prepare_file_requested = Signal(str)
    prepare_notion_requested = Signal()
    confirm_requested = Signal()
    connect_requested = Signal()
    recover_requested = Signal(str)
    review_requested = Signal()

    def __init__(self, source, parent=None):
        super().__init__(parent)
        self.setObjectName('notesDialog')
        self.setWindowTitle('Guardar apuntes')
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(660, 550)
        self._picker = None
        self._report = None
        self._busy = False
        self._locked = False
        layout = QVBoxLayout(self)
        hint = QLabel('Revisa el contenido y el destino antes de guardarlo.')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.title_edit = QLineEdit(f'Apuntes · página {source.page}')
        self.title_edit.setObjectName('chatInput')
        self.title_edit.setMaxLength(160)
        self.title_edit.setAccessibleName('Título de los apuntes')
        layout.addWidget(self.title_edit)
        self.text_edit = QPlainTextEdit(source.markdown)
        self.text_edit.setObjectName('studySource')
        self.text_edit.setAccessibleName('Contenido del apunte que se guardará')
        layout.addWidget(self.text_edit, 1)
        self.review = self._button('Revisar estructura de los apuntes')
        self.review.setToolTip('Analiza una copia en el entorno separado de Shoko. No envía el apunte a internet ni cambia su contenido.')
        self.review.clicked.connect(self.review_requested.emit)
        layout.addWidget(self.review)
        self.destination = QComboBox()
        self.destination.setObjectName('studyChoice')
        self.destination.addItems(['Archivo en mi PC', 'Notion'])
        self.destination.setAccessibleName('Destino de los apuntes')
        layout.addWidget(self.destination)
        self.parent_edit = QLineEdit()
        self.parent_edit.setObjectName('chatInput')
        self.parent_edit.setPlaceholderText('Página de Notion (opcional; vacío crea una página privada)')
        self.parent_edit.setAccessibleName('Enlace de la página de Notion donde guardar el apunte')
        self.parent_edit.hide()
        layout.addWidget(self.parent_edit)
        self.status = QLabel('Se guardará un archivo Markdown nuevo en la carpeta que elijas.')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setObjectName('statusLine')
        layout.addWidget(self.status)
        self.recovery = QLineEdit()
        self.recovery.setObjectName('chatInput')
        self.recovery.setPlaceholderText('Enlace del apunte creado en Notion')
        self.recovery.setAccessibleName('Enlace para comprobar un envío sin confirmación')
        self.recovery.hide()
        layout.addWidget(self.recovery)
        row = QHBoxLayout()
        self.connect = self._button('Conectar Notion')
        self.connect.clicked.connect(self.connect_requested.emit)
        self.connect.hide()
        row.addWidget(self.connect)
        row.addStretch(1)
        self.close_button = self._button('Cerrar')
        self.close_button.clicked.connect(self.reject)
        row.addWidget(self.close_button)
        self.prepare = self._button('Elegir carpeta…')
        self.prepare.clicked.connect(self._prepare)
        row.addWidget(self.prepare)
        self.confirm = self._button('Confirmar guardado')
        self.confirm.clicked.connect(self._confirm)
        self.confirm.hide()
        row.addWidget(self.confirm)
        layout.addLayout(row)
        self.destination.currentIndexChanged.connect(self._destination)

    @staticmethod
    def _button(text):
        button = QPushButton(text)
        button.setObjectName('studyButton')
        button.setMinimumHeight(34)
        button.setAutoDefault(False)
        return button

    def _destination(self, index):
        notion = index == 1
        self.parent_edit.setVisible(notion)
        self.connect.setVisible(notion)
        self.prepare.setText('Revisar destino' if notion else 'Elegir carpeta…')
        self.status.setText('El apunte revisado se enviará a tu espacio de Notion.' if notion else
                            'Se guardará un archivo Markdown nuevo en la carpeta que elijas.')

    def _prepare(self):
        if self.destination.currentIndex() == 1:
            self.prepare_notion_requested.emit()
            return
        picker = QFileDialog(self, 'Carpeta para los apuntes')
        from asuna.interfaces.desktop.theme import prepare_document_dialog
        prepare_document_dialog(picker)
        picker.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        picker.setFileMode(QFileDialog.FileMode.Directory)
        picker.setOption(QFileDialog.Option.ShowDirsOnly, True)
        self._picker = picker
        picker.fileSelected.connect(self.prepare_file_requested.emit)
        def finished(*_):
            self._picker = None
            picker.setParent(None)
            picker.deleteLater()
        picker.finished.connect(finished)
        picker.open()

    def _confirm(self):
        if self.recovery.isVisible():
            self.recover_requested.emit(self.recovery.text().strip())
        else:
            self.confirm_requested.emit()

    def freeze(self, frozen):
        self.title_edit.setReadOnly(frozen)
        self.text_edit.setReadOnly(frozen)
        self.parent_edit.setReadOnly(frozen)
        self.destination.setEnabled(not frozen)

    def set_busy(self, busy):
        self._busy = busy
        for button in (self.prepare, self.confirm, self.connect, self.review):
            button.setEnabled(not busy)
        self.freeze(busy or self._locked)

    def preview_ready(self, message):
        self._locked = True
        self.prepare.hide()
        self.confirm.show()
        self.freeze(True)
        self.status.setText(message)

    def show_receipt(self, message, *, uncertain=False):
        self._locked = True
        self.status.setText(message)
        self.prepare.hide()
        self.confirm.setVisible(uncertain)
        self.confirm.setText('Comprobar enlace' if uncertain else 'Confirmar guardado')
        self.recovery.setVisible(uncertain)
        self.freeze(True)

    def done(self, result):
        if self._picker is not None:
            self._picker.reject()
        if self._report is not None:
            self._report.reject()
        super().done(result)

    def show_report(self, markdown):
        dialog = QDialog(self)
        dialog.setObjectName('notesDialog')
        dialog.setWindowTitle('Revisión de los apuntes')
        dialog.resize(620, 480)
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit(markdown)
        text.setObjectName('studySource')
        text.setReadOnly(True)
        text.setAccessibleName('Informe de revisión de la copia de los apuntes')
        layout.addWidget(text)
        close = self._button('Cerrar informe')
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        self._report = dialog
        def finished(*_):
            text.clear()
            self._report = None
            dialog.setParent(None)
            dialog.deleteLater()
        dialog.finished.connect(finished)
        dialog.open()
