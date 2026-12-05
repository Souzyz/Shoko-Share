"""One explicit export review; cancelled/hidden views never receive late results."""
import asyncio
import hashlib
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices

from asuna.notion.errors import NotionError
from asuna.interfaces.desktop.views.notes import NotesDialog


class NotesController:
    def __init__(self, window, facade):
        self._window, self._facade = window, facade
        self._source = None
        self._dialog = None
        self._task = None
        self._preview = None
        self._export_source = None
        self._closed = False
        window.conversation.study_result.connect(self._received)
        window.conversation.companion_snapshot.connect(self._snapshot)
        window.save_notes_action.triggered.connect(self.open)

    def _received(self, source):
        if not self._closed:
            self._source = source
            self._window.save_notes_action.setEnabled(True)

    def _snapshot(self, snapshot):
        if self._source is not None and (snapshot.session_activa != self._source.session_id or snapshot.pensando):
            self.on_hidden()

    def on_shown(self):
        pass

    def on_hidden(self):
        self._source = None
        self._window.save_notes_action.setEnabled(False)
        if self._dialog is not None:
            self._dialog.reject()

    def open(self):
        if self._closed or self._source is None or self._dialog is not None:
            return
        dialog = NotesDialog(self._source, self._window)
        self._dialog = dialog
        self._preview = self._export_source = None
        dialog.prepare_file_requested.connect(lambda folder: self._run(self._prepare(folder)))
        dialog.prepare_notion_requested.connect(lambda: self._run(self._prepare(None)))
        dialog.confirm_requested.connect(lambda: self._run(self._confirm()))
        dialog.connect_requested.connect(lambda: self._run(self._connect()))
        dialog.recover_requested.connect(lambda url: self._run(self._recover(url)))
        dialog.review_requested.connect(lambda: self._run(self._review()))
        def finished(*_):
            if self._task is not None:
                self._task.cancel()
            self._dialog = None
            self._preview = self._export_source = None
            dialog.text_edit.clear()
            dialog.title_edit.clear()
            dialog.parent_edit.clear()
            dialog.recovery.clear()
            dialog.setParent(None)
            dialog.deleteLater()
        dialog.finished.connect(finished)
        dialog.open()

    def _run(self, coro):
        if self._closed or self._dialog is None or (self._task is not None and not self._task.done()):
            coro.close()
            return
        self._task = asyncio.create_task(self._guard(coro, self._dialog))

    async def _guard(self, coro, dialog):
        dialog.set_busy(True)
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if self._dialog is dialog:
                from asuna.actions_local import ExportError
                from asuna.worker_vm import WorkerError
                dialog.status.setText(str(error) if isinstance(error, (NotionError, ExportError, WorkerError)) else
                    'No pude completar la operación. Conservé el estado para comprobarlo al reintentar.')
        finally:
            if self._dialog is dialog:
                dialog.set_busy(False)

    def _values(self):
        dialog, source = self._dialog, self._source
        if dialog is None or source is None:
            raise NotionError('Vuelve a abrir los apuntes desde la respuesta actual.')
        text = dialog.text_edit.toPlainText()
        if not text.strip():
            raise NotionError('El apunte necesita contenido antes de guardarlo.')
        digest = hashlib.sha256(source.markdown.encode()).hexdigest()
        return dialog.title_edit.text().strip(), text, f'{source.session_id}:{source.document_id}:{source.page}:{digest}'

    async def _prepare(self, folder):
        title, text, source_id = self._values()
        dialog = self._dialog
        destination = str(Path(folder).resolve()) if folder else dialog.parent_edit.text().strip()
        request = uuid5(NAMESPACE_URL, 'shoko-note:' + repr((source_id, title, text, folder is None, destination))).hex
        if folder:
            from asuna.actions_local import NotesSource
            self._export_source = NotesSource(source_id=source_id, revision=hashlib.sha256(text.encode()).hexdigest(),
                                              title=title, markdown=text)
            self._preview = await self._facade.prepare_local_note(request, self._export_source,
                Path(folder), 'Apuntes-' + request[:10] + '.md')
            existing = self._preview.status != 'prepared'
            message = ('Se comprobará el archivo del intento anterior:\n' if existing else
                       'Se guardará este contenido en:\n') + str(self._preview.path)
            dialog.confirm.setText('Comprobar archivo' if existing else 'Confirmar guardado')
        else:
            self._preview = await self._facade.prepare_notion_note(request, title=title, markdown=text,
                source_id=source_id, parent=destination or None)
            existing = self._preview.stage != 'draft'
            if existing:
                message = 'Se comprobará el apunte del intento anterior en Notion. No se enviará otra copia.'
            else:
                message = ('Se creará una página privada en Notion.' if not self._preview.parent_id else
                           'Se creará un apunte dentro de la página de Notion indicada.')
            dialog.confirm.setText('Comprobar apunte' if existing else 'Confirmar guardado')
            if not await self._facade.notion_connected():
                message += (' Conecta tu cuenta y después comprueba el apunte.' if existing else
                            ' Conecta tu cuenta y después confirma.')
        if self._dialog is dialog:
            dialog.preview_ready(message)

    async def _confirm(self):
        dialog, preview = self._dialog, self._preview
        if preview is None or self._source is None:
            return
        if self._export_source is not None:
            from asuna.actions_local import NotesSource
            title, text, source_id = self._values()
            current_source = NotesSource(source_id=source_id, revision=hashlib.sha256(text.encode()).hexdigest(),
                                         title=title, markdown=text)
            result = await self._facade.execute_local_note(preview.request_id, preview.review_token, current_source)
            if self._dialog is dialog:
                dialog.show_receipt(result.message + ('\n' + str(result.path) if result.path else ''))
                if result.status == 'ambiguous':
                    dialog.confirm.setText('Comprobar archivo')
                    dialog.confirm.show()
        else:
            result = await self._facade.publish_notion_note(preview.request_id, preview.review_token)
            if self._dialog is dialog:
                self._receipt(result)

    async def _connect(self):
        dialog = self._dialog
        dialog.status.setText('Completa la conexión en tu navegador. Puedes cerrar esta ventana para cancelar.')
        await self._facade.connect_notion(lambda url: QDesktopServices.openUrl(QUrl(url)))
        if self._dialog is dialog:
            dialog.status.setText('Notion conectado. Revisa el apunte y confirma cuando esté listo.')

    async def _review(self):
        from asuna.worker_vm import NoteCopy
        _, text, _ = self._values()
        dialog = self._dialog
        dialog.status.setText('Revisando una copia en el entorno separado… Cerrar cancela la revisión.')
        result = await self._facade.review_note_copies((NoteCopy('Apuntes.md', text),))
        if self._dialog is dialog:
            dialog.status.setText('Revisión terminada. El contenido original se conserva.')
            dialog.show_report(result.markdown)

    def _receipt(self, result):
        if result.status == 'verified':
            self._dialog.show_receipt('Apunte guardado y comprobado en Notion.\n' + result.url)
        else:
            self._dialog.show_receipt('No pude confirmar el resultado. Revisa Notion y pega el enlace del apunte '
                                     'para comprobarlo; no enviaré otra copia.', uncertain=True)
            if result.page_id:
                self._dialog.recovery.setText('https://www.notion.so/' + result.page_id.replace('-', ''))

    async def _recover(self, url):
        dialog = self._dialog
        result = await self._facade.recover_notion_note(self._preview.request_id, url)
        if self._dialog is dialog:
            self._receipt(result)

    async def aclose(self):
        self._closed = True
        self.on_hidden()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
